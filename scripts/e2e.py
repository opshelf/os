#!/usr/bin/env python3
"""End-to-end regression gate: drive the core robot behavior on a development-mode machine.

The os repo has no CI: a branch is tested on a dev Pi, merged locally and pushed. This script
is that test. It runs from the Mac against one explicitly named device, over the provision
`remote` helper (an ssh tunnel to the device API plus a few read-only shell reads), and stops
at the first unexpected state. Stdlib only.

Suites (every suite starts and ends with a full Home):
  smoke  one store/retrieve cycle and one quick cell test
  full   --cycles store/retrieve cycles, one tray delivery and return (when the device has a
         tray configured, or --bin), one quick cell test
  soak   --soak-cycles store/retrieve cycles (or --soak-minutes), reporting cycle count,
         failures and timing drift

A store/retrieve cycle is the server-side cycle test (POST /api/calibration/cycle-test,
mode retrieve_store) on one cell: it creates a test item (barcode 999900...), retrieves the
cell's tray to the IO box and stores it back, then deletes its items and restores the cell.

Before any motion (read-only): the device answers as the named device, runs development mode
(the device's .mode file and GET /api/system/mode), and is idle and safe: not crashed or
emergency-stopped, no tray on the tool, no active or bypassed safety source, nothing queued,
no cycle test or tray workflow open, no leftover test items, and the IO box empty on the
scale. Needs-home alone is fine; Home is step one. Then it asks for the device name to be
typed (or --confirm <device>), because everything after that, including a deploy (a source
change reloads the API, which homes), moves the machine.

After every step: the command succeeded; the robot is not crashed, needs no home and holds
nothing; the queue is empty; no failed command or safety event entered the robot event log
(GET /api/robot/events/log, by sequence cursor); the inventory (items, their cell locations,
trays and their contents) equals the snapshot taken before the run, with no test items left;
the API log window (docker logs since the step began, device clock) has no ERROR/CRITICAL
line, traceback or shadow-mode `*_would_trip`; and openshelf_hardware/data/motion_faults has
no new dump. The status stream overlays database occupancy onto the robot grid, so it cannot
show a database/robot mismatch; the inventory snapshot diff is the inventory check.

Timings (server-reported where the API reports them) are compared with
~/.scratch/opshelf-e2e/<device>/baseline.json: a step is a regression when it is slower than
the baseline by more than --tolerance (relative) and --tolerance-floor-s (absolute). A
passing run writes missing baseline keys; --update-baseline rewrites them all. Every run's
report goes to ~/.scratch/opshelf-e2e/<device>/runs/.

On a failure it aborts a running cycle test (so its inventory restore runs), reports the
robot state and stops. It never homes after a crash, emergency stop, tray on the tool or
safety trip; a person checks the machine first. Ctrl-C does the same.

Remote stop: once the device name is confirmed it opens the device's remote stop socket
(scripts/remote_stop.py) and arms it before anything moves: Space or Esc stops all motion at once,
and a dropped connection or a hung script stops the robot after --deadman-ms. It is a software
stop for a supervisor watching remotely, not an emergency stop, and never replaces the person at
the machine. After a remote stop the run ends without homing. The device must run an os with
/api/robot/remote-stop/ws (with --deploy it is armed once the deploy lands); --no-remote-stop
runs without it.

Deploy (--deploy BRANCH[@SHA]): the branch must be pushed to origin. The device checkout
(clean, or refused) is switched to origin/BRANCH, sync:dev runs, and the script waits for the
API to come back on that commit (git HEAD on the device and release_sha from
GET /api/system/info).

Exit codes: 0 passed, 1 failed, 2 passed with a timing regression, 3 refused before motion.

Examples:
  scripts/e2e.py lb4a-9 --dry-run --suite full
  scripts/e2e.py lb4a-9 --preflight            # read-only checks, no motion
  scripts/e2e.py lb4a-9 --suite smoke
  scripts/e2e.py lb4a-9 --suite full --deploy my-branch@1a2b3c4 --cell F:0:2
  scripts/e2e.py lb4a-9 --suite soak --soak-cycles 200
  scripts/e2e.py local --api http://127.0.0.1:8000 --email developer@opshelf.com --pin 1111
      (a local mock-mode API: exercises the flow; Home, safety, IO box and device logs are
      reported SKIPPED because mock mode has none of them)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from remote_stop import RemoteStop, RemoteStopped

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path.home() / ".scratch" / "opshelf-e2e"
DEVICE_BASE = "/opt/opshelf/repos/openshelf_os"
API_CONTAINER = "openshelf_os-api-1"
TEST_BARCODE_PREFIX = "999900"
IO_BOX_EMPTY_MAX_G = 5.0
REQUEST_TIMEOUT_S = 30.0
GET_RETRY_S = 60.0
HOME_TIMEOUT_S = 300.0
CYCLE_TEST_TIMEOUT_S = 600.0
BIN_STEP_TIMEOUT_S = 300.0
DEPLOY_TIMEOUT_S = 900.0
CYCLE_TERMINAL = {"completed", "failed", "cancelled"}
LOG_MARK = "@@E2E@@"

# Shadow-mode invariants log `<code>_would_trip`; in normal operation none may fire.
LOG_PATTERNS = (
    ("would_trip", re.compile(r"_would_trip\b")),
    ("traceback", re.compile(r"Traceback \(most recent call last\)")),
)
LOG_ERROR_LEVELS = {"ERROR", "CRITICAL"}
# Device-side prefilter (grep -E) for the lines parse_log_window can flag.
LOG_DEVICE_FILTER = r'(ERROR|CRITICAL)|Traceback \(most recent call last\)|_would_trip'


class StepFailed(Exception):
    pass


class Refused(Exception):
    pass


# -- pure helpers (unit-checked) ----------------------------------------------


def parse_log_window(text: str, ignore: list[re.Pattern[str]] | None = None) -> dict[str, Any]:
    """Findings in a docker log window: error-level lines, tracebacks, shadow would-trips.

    Lines are structlog JSON (`levelname`) or plain text (uvicorn, tracebacks). A window with
    NUL bytes is reported unreadable, not clean: docker's json log breaks that way after an
    unclean restart and then drops lines.
    """
    ignore = ignore or []
    findings: list[dict[str, str]] = []
    lines = text.splitlines()
    for line in lines:
        if not line.strip() or any(p.search(line) for p in ignore):
            continue
        level = None
        message = line
        start = line.find("{")
        if start != -1:
            try:
                record = json.loads(line[start:])
            except ValueError:
                record = None
            if isinstance(record, dict):
                level = str(record.get("levelname") or record.get("level") or "").upper() or None
                message = str(record.get("message") or record.get("event") or line)
        else:
            match = re.match(r"^\s*(?:\S+\s+)?(ERROR|CRITICAL)[:\s]", line)
            if match:
                level = match.group(1)
        if level in LOG_ERROR_LEVELS:
            findings.append({"kind": "error", "line": message[:300]})
            continue
        for kind, pattern in LOG_PATTERNS:
            if pattern.search(line):
                findings.append({"kind": kind, "line": message[:300]})
                break
    return {"lines": len(lines), "unreadable": "\x00" in text, "findings": findings}


def log_problems(probe: dict[str, Any], parsed: dict[str, Any], require_lines: bool) -> list[str]:
    """Fail closed: an unreadable, failed or (for a step that ran commands) empty window is a finding."""
    problems = []
    if probe["log_rc"] not in (0, -1):
        problems.append(f"docker logs exited {probe['log_rc']}: {probe['logs'].strip()[:200]}")
    if probe["log_nul"]:
        problems.append(f"API log window is unreadable ({probe['log_nul']} NUL bytes in the docker log)")
    if require_lines and probe["log_rc"] == 0 and probe["log_lines"] == 0:
        problems.append("API log window is empty although the step ran commands (unreadable docker log?)")
    for finding in parsed["findings"][:10]:
        problems.append(f"API log {finding['kind']}: {finding['line']}")
    if len(parsed["findings"]) > 10:
        problems.append(f"... and {len(parsed['findings']) - 10} more log findings")
    return problems


def compare_timings(
    current: dict[str, float], baseline: dict[str, Any], tolerance: float, floor_s: float
) -> list[dict[str, Any]]:
    """Steps slower than baseline by more than tolerance (relative) and floor_s (absolute)."""
    rows = []
    for key, value in sorted(current.items()):
        entry = baseline.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("seconds"), (int, float)):
            rows.append({"key": key, "seconds": round(value, 2), "baseline": None, "status": "new"})
            continue
        base = float(entry["seconds"])
        delta = value - base
        regressed = value > base * (1 + tolerance) and delta > floor_s
        rows.append({
            "key": key,
            "seconds": round(value, 2),
            "baseline": round(base, 2),
            "delta_pct": round(100 * delta / base, 1) if base > 0 else None,
            "status": "regression" if regressed else "ok",
        })
    return rows


def merge_baseline(
    baseline: dict[str, Any], current: dict[str, float], sha: Optional[str], overwrite: bool
) -> tuple[dict[str, Any], list[str]]:
    merged = dict(baseline)
    written = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for key, value in current.items():
        if overwrite or key not in merged:
            merged[key] = {"seconds": round(value, 2), "sha": sha, "recorded_at": now}
            written.append(key)
    return merged, written


def drift(samples: list[float]) -> dict[str, Any]:
    """Soak timing drift: first vs last quarter means and a least-squares slope per cycle."""
    if len(samples) < 4:
        return {"cycles": len(samples), "note": "too few cycles for drift"}
    quarter = max(1, len(samples) // 4)
    # Medians: a cycle queued behind the worker's periodic full home is an outlier, not drift.
    first = statistics.median(samples[:quarter])
    last = statistics.median(samples[-quarter:])
    xs = range(len(samples))
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(samples)
    denominator = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, samples)) / denominator
    return {
        "cycles": len(samples),
        "first_quarter_median_s": round(first, 2),
        "last_quarter_median_s": round(last, 2),
        "drift_pct": round(100 * (last - first) / first, 1) if first > 0 else None,
        "slope_s_per_cycle": round(slope, 4),
        "min_s": round(min(samples), 2),
        "median_s": round(statistics.median(samples), 2),
        "max_s": round(max(samples), 2),
    }


def inventory_key(items: list[dict[str, Any]], bins: list[dict[str, Any]]) -> dict[str, Any]:
    """The inventory state a run must leave unchanged: item cells and tray state, not weights."""
    item_cells = {
        str(item["barcode"]): sorted(
            f"{loc['side']}:{loc['shelf_idx']}:{loc['cell_idx']}" for loc in item.get("locations") or []
        )
        for item in items
    }
    trays = {
        str(tray.get("barcode")): {
            "status": tray.get("status"),
            "items": sorted(
                str(entry.get("barcode") or entry.get("item_id") or entry.get("id"))
                for entry in (tray.get("items") or tray.get("contents") or [])
                if isinstance(entry, dict)
            ),
        }
        for tray in bins
    }
    return {"items": item_cells, "bins": trays}


def diff_inventory(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    problems = []
    for section in ("items", "bins"):
        a, b = before[section], after[section]
        for key in sorted(set(a) | set(b)):
            if key not in b:
                problems.append(f"{section[:-1]} {key} disappeared (was {a[key]})")
            elif key not in a:
                problems.append(f"{section[:-1]} {key} appeared ({b[key]})")
            elif a[key] != b[key]:
                problems.append(f"{section[:-1]} {key} changed: {a[key]} -> {b[key]}")
    leftovers = [key for key in after["items"] if key.startswith(TEST_BARCODE_PREFIX)]
    if leftovers:
        problems.append(f"test items left behind: {', '.join(sorted(leftovers))}")
    return problems


def status_problems(status: dict[str, Any], allow_needs_home: bool = False) -> list[str]:
    """Robot status states a run may not start from or pass through."""
    problems = []
    if status.get("is_crashed"):
        problems.append(f"robot is crashed ({status.get('crash_code') or 'no code'})")
    if status.get("is_emergency_stopped") or status.get("is_emergency_stop_active"):
        problems.append("emergency stop is active")
    if status.get("needs_home") and not allow_needs_home:
        problems.append(f"robot needs home (axes: {status.get('needs_home_axes') or 'all'})")
    if status.get("tray_on_tool"):
        problems.append("a tray is on the tool")
    if status.get("current_command") or status.get("queue_length"):
        current = status.get("current_command") or {}
        problems.append(f"robot is busy (running {current.get('command') if isinstance(current, dict) else current},"
                        f" {status.get('queue_length') or 0} queued)")
    return problems


def safety_problems(safety: Any) -> list[str]:
    if not isinstance(safety, dict) or "active" not in safety:
        return ["status carries no safety state"]
    problems = []
    if safety.get("active") or safety.get("active_sources"):
        problems.append(f"safety source active: {safety.get('active_sources')}")
    if safety.get("motion_blocked"):
        problems.append("safety holds motion (motion_blocked)")
    if safety.get("awaiting_ack"):
        problems.append("a safety trip awaits acknowledgement")
    if safety.get("bypassed") or any((safety.get("component_bypasses") or {}).values()):
        problems.append("a safety bypass is on")
    return problems


def event_problems(events: list[dict[str, Any]]) -> list[str]:
    problems = []
    for row in events:
        payload = row.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if payload.get("message") == "failed" or payload.get("fault_code"):
            problems.append(
                f"event {row.get('seq')}: {payload.get('command')} failed "
                f"code={payload.get('code')} fault={payload.get('fault_code')} ref={payload.get('correlation_id')}"
            )
        elif payload.get("kind") == "safety_state":
            safety = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
            if safety.get("active") or safety.get("awaiting_ack") or safety.get("motion_blocked"):
                problems.append(f"event {row.get('seq')}: safety tripped {safety.get('active_sources')}")
    return problems


def parse_cell(value: str) -> str:
    parts = value.upper().split(":")
    if len(parts) != 3 or parts[0] not in ("F", "B") or not all(p.isdigit() for p in parts[1:]):
        raise argparse.ArgumentTypeError("expected SIDE:SHELF:CELL, e.g. F:0:2")
    return ":".join(parts)


# -- transport ----------------------------------------------------------------


class Api:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"Content-Type": "application/json"}
        # Armed before motion: every request first checks it, so a remote stop ends any loop.
        self.remote_stop: Optional[RemoteStop] = None

    def login(self, email: str, pin: str) -> None:
        token = self.request("POST", "/api/auth/login/json", {"email": email, "pin": pin})["access_token"]
        self.headers["Authorization"] = f"Bearer {token}"

    def request(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201)) -> Any:
        if self.remote_stop is not None:
            self.remote_stop.check()
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=self.headers)
        deadline = time.monotonic() + GET_RETRY_S
        while True:
            try:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
                    status, raw = response.status, response.read()
                break
            except urllib.error.HTTPError as exc:
                status, raw = exc.code, exc.read()
                break
            except OSError:
                # Reads ride out a tunnel reconnect; a write is never resent (it may have landed).
                if method != "GET" or time.monotonic() > deadline:
                    raise
                time.sleep(3)
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = raw.decode(errors="replace")
        if status not in ok:
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise ApiError(status, method, path, detail)
        return payload

    def get(self, path: str, ok: tuple[int, ...] = (200,)) -> Any:
        return self.request("GET", path, ok=ok)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body if body is not None else {})

    def status(self, timeout_s: float = 20.0) -> dict[str, Any]:
        """First robot status frame from the SSE stream (init_progress frames skipped)."""
        deadline = time.monotonic() + GET_RETRY_S
        while True:
            try:
                return self._status(timeout_s)
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(3)

    def _status(self, timeout_s: float) -> dict[str, Any]:
        if self.remote_stop is not None:
            self.remote_stop.check()
        request = urllib.request.Request(self.base_url + "/api/robot/status", headers=self.headers)
        deadline = time.monotonic() + timeout_s
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            event, data = None, []
            while time.monotonic() < deadline:
                line = response.readline().decode(errors="replace")
                if line == "":
                    break
                line = line.rstrip("\r\n")
                if line == "":
                    if data and event in (None, "message"):
                        return json.loads("\n".join(data))
                    event, data = None, []
                elif line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
        raise StepFailed("the robot status stream sent no status (worker not ready?)")


class ApiError(Exception):
    def __init__(self, status: int, method: str, path: str, detail: Any) -> None:
        super().__init__(f"{method} {path} -> {status}: {detail}")
        self.status = status
        self.detail = detail


class Device:
    """Shell access through the provision remote helper; None-safe for a local API."""

    def __init__(self, remote: Path, name: str) -> None:
        self.remote = remote
        self.name = name
        self.tunnel: Optional[subprocess.Popen[str]] = None

    def run(self, command: str, timeout_s: float = 60.0) -> str:
        result = subprocess.run(
            [str(self.remote), self.name, "-t", command], capture_output=True, text=True, timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise StepFailed(f"remote command failed ({result.returncode}): {result.stderr.strip()[-400:]}")
        return result.stdout

    def predefined(self, name: str, timeout_s: float = 60.0) -> str:
        result = subprocess.run(
            [str(self.remote), self.name, "-c", name], capture_output=True, text=True, timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise StepFailed(f"remote -c {name} failed: {result.stderr.strip()[-400:]}")
        return result.stdout

    def resolve(self) -> str:
        result = subprocess.run(
            [str(self.remote), "resolve", self.name], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise Refused(f"cannot resolve device {self.name!r}: {result.stderr.strip()}")
        return result.stdout.strip()

    def open_tunnel(self) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.tunnel = subprocess.Popen(
            [str(self.remote), self.name, "-f", f"{port}:8000"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if self.tunnel.poll() is not None:
                raise Refused(f"tunnel to {self.name} exited: {self.tunnel.stdout.read() if self.tunnel.stdout else ''}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/info", timeout=5).read()
                return port
            except OSError:
                time.sleep(1)
        output = ""
        if self.tunnel is not None:
            os.killpg(self.tunnel.pid, signal.SIGTERM)
            output, _ = self.tunnel.communicate(timeout=10)
            self.tunnel = None
        reason = " | ".join(dict.fromkeys(line.strip() for line in (output or "").splitlines() if line.strip()))[-400:]
        raise Refused(f"tunnel to {self.name} did not come up: {reason or 'no output'}")

    def close_tunnel(self) -> None:
        if self.tunnel is not None and self.tunnel.poll() is None:
            try:
                os.killpg(self.tunnel.pid, signal.SIGTERM)
                self.tunnel.wait(timeout=5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                os.killpg(self.tunnel.pid, signal.SIGKILL)
        self.tunnel = None

    def probe(self, since_epoch: Optional[int]) -> dict[str, Any]:
        """One ssh round trip: device clock, checkout, mode, motion fault dumps, API log window.

        The window is filtered on the device (a step's log can be large), so it also reports
        docker's exit status, the window's total line count and its NUL bytes: a corrupted json
        log makes `docker logs` return little or nothing, which must not read as clean.
        """
        logs = "echo -1 0 0"
        if since_epoch is not None:
            logs = (
                f"f=$(mktemp); docker logs --since {since_epoch} {API_CONTAINER} >\"$f\" 2>&1; rc=$?;"
                f" echo \"$rc $(wc -l <\"$f\") $(tr -cd '\\000' <\"$f\" | wc -c)\"; printf '\\n{LOG_MARK}%s\\n' logs;"
                f" grep -aE '{LOG_DEVICE_FILTER}' \"$f\" | tr -d '\\000' | tail -n 500; rm -f \"$f\""
            )
        command = (
            f"cd {DEVICE_BASE} && printf '\\n{LOG_MARK}%s\\n' date && date -u +%s"
            f" && printf '\\n{LOG_MARK}%s\\n' head && git rev-parse HEAD && git rev-parse --abbrev-ref HEAD"
            f" && printf '\\n{LOG_MARK}%s\\n' dirty && git status --porcelain --untracked-files=no | wc -l"
            f" && printf '\\n{LOG_MARK}%s\\n' mode && cat openshelf_hardware/data/.mode"
            f" && printf '\\n{LOG_MARK}%s\\n' faults && (ls -1 openshelf_hardware/data/motion_faults 2>/dev/null || true)"
            f" && printf '\\n{LOG_MARK}%s\\n' logstat && {{ {logs}; }}"
        )
        sections: dict[str, str] = {}
        current = None
        for line in self.run(command, timeout_s=90).splitlines(keepends=True):
            if line.startswith(LOG_MARK):
                current = line[len(LOG_MARK):].strip()
                sections[current] = ""
            elif current is not None:
                sections[current] += line
        head = sections.get("head", "").split()
        rc, lines, nul = (int(x) for x in sections["logstat"].split()[:3])
        return {
            "log_rc": rc,
            "log_lines": lines,
            "log_nul": nul,
            "epoch": int(sections["date"].strip()),
            "sha": head[0] if head else None,
            "branch": head[1] if len(head) > 1 else None,
            "dirty": int(sections.get("dirty", "0").strip() or 0),
            "mode": sections.get("mode", "").strip(),
            "faults": sorted(line for line in sections.get("faults", "").splitlines() if line.strip()),
            "logs": sections.get("logs", ""),
        }


# -- the run --------------------------------------------------------------------


class Run:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.local = args.api is not None
        self.device = None if self.local else Device(Path(args.remote), args.device)
        self.api: Optional[Api] = None
        self.mock = False
        self.report: dict[str, Any] = {
            "device": args.device, "suite": args.suite, "started_at": now_iso(), "steps": [], "result": None,
        }
        self.timings: dict[str, list[float]] = {}
        self.inventory: Optional[dict[str, Any]] = None
        self.event_seq = 0
        self.faults: list[str] = []
        self.device_epoch: Optional[int] = None
        self.ignore = [re.compile(p) for p in args.log_ignore]
        self.sha: Optional[str] = None
        self.cells: list[str] = []
        self.bin: Optional[dict[str, Any]] = None
        # The run id of the cycle test this run started: abort only that one, never another session's.
        self.cycle_run_id: Optional[str] = None
        self.error_queue: set[str] = set()
        self.expected_sha: Optional[str] = None
        self.moved = False
        self.homed_after_failure = False
        self.remote_stop: Optional[RemoteStop] = None

    # -- output
    def say(self, line: str) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {line}", flush=True)

    def record(self, name: str, outcome: str, seconds: Optional[float] = None, **extra: Any) -> None:
        self.report["steps"].append({"step": name, "outcome": outcome, "seconds": seconds, **extra})
        timing = f" {seconds:.1f}s" if seconds is not None else ""
        self.say(f"{outcome:<8} {name}{timing}" + (f"  {extra.get('note')}" if extra.get("note") else ""))

    def time(self, key: str, seconds: float) -> None:
        self.timings.setdefault(key, []).append(seconds)

    # -- plan
    def plan(self) -> list[tuple[str, Callable[[], None]]]:
        args = self.args
        steps: list[tuple[str, Callable[[], None]]] = [("home", self.home)]
        cell = lambda i: self.cells[i % len(self.cells)] if self.cells else "<first enabled cell>"  # noqa: E731
        if args.suite == "smoke":
            steps.append((f"cycle 1/1 {cell(0)}", lambda: self.cycle(0)))
        elif args.suite == "full":
            for i in range(args.cycles):
                steps.append((f"cycle {i + 1}/{args.cycles} {cell(i)}", lambda i=i: self.cycle(i)))
            steps.append(("tray delivery and return", self.bin_round_trip))
        else:
            steps.append(("soak", self.soak))
        steps.append((f"quick cell test {cell(0)}", self.quick))
        steps.append(("final home", lambda: self.home(final=True)))
        return steps

    def print_plan(self) -> None:
        args = self.args
        target = f"local API {args.api}" if self.local else f"device {args.device} via {args.remote}"
        print(f"e2e plan: suite={args.suite} on {target}")
        if not self.local and not Path(args.remote).exists():
            print(f"  warning: remote helper not found at {args.remote} (set --remote or OPSHELF_REMOTE)")
        if args.deploy:
            print(f"  deploy {args.deploy}: device checkout -> origin/<branch>, sync:dev, wait for the API on that commit")
        print("  preflight (read-only): identity, development mode, idle and safe, IO box empty, inventory snapshot")
        print(f"  confirm: type the device name{' (given by --confirm)' if args.confirm else ''}")
        for name, _ in self.plan():
            print(f"  step: {name}")
        if args.suite == "soak":
            limit = f"{args.soak_minutes} min" if args.soak_minutes else f"{args.soak_cycles} cycles"
            print(f"    soak: store/retrieve cycles over {', '.join(self.cells) or 'the first enabled cell'} for {limit}")
        print("  after each step: command result, status, event log, inventory diff, API log window, motion_faults")
        print(f"  baseline: {self.baseline_path()} (tolerance {args.tolerance:.0%}, floor {args.tolerance_floor_s}s)")

    def baseline_path(self) -> Path:
        return Path(self.args.out_dir) / self.args.device / "baseline.json"

    # -- connection, preflight, deploy
    def connect(self) -> None:
        args = self.args
        if self.local:
            self.api = Api(args.api)
        else:
            assert self.device is not None
            expected_id = self.device.resolve()
            port = self.device.open_tunnel()
            self.api = Api(f"http://127.0.0.1:{port}")
            info = self.api.get("/api/system/info")
            if info.get("device_id") != expected_id:
                raise Refused(f"API answers as {info.get('device_id')}, expected {expected_id} for {args.device}")
            self.report["device_id"] = expected_id
        if args.email:
            self.api.login(args.email, args.pin)

    def preflight(self) -> None:
        assert self.api is not None
        api = self.api
        problems: list[str] = []
        mode = api.get("/api/system/mode").get("mode")
        self.mock = mode == "mock"
        if self.local:
            if mode not in ("development", "mock"):
                raise Refused(f"local API runs {mode} mode; only development or mock is allowed")
        else:
            assert self.device is not None
            if mode != "development":
                raise Refused(f"device runs {mode!r} mode; e2e runs only in development mode")
            probe = self.device.probe(None)
            if probe["mode"] != "development":
                raise Refused(f"device .mode file says {probe['mode']!r}, not development")
            self.device_epoch = probe["epoch"]
            self.faults = probe["faults"]
            self.sha = probe["sha"]
            self.report.update(device_sha=probe["sha"], device_branch=probe["branch"], device_dirty=probe["dirty"])
            info = api.get("/api/system/info")
            self.report["release_sha"] = info.get("release_sha")
            self.say(f"device {self.args.device}: {probe['branch']} @ {str(probe['sha'])[:12]}"
                     f"{' (dirty)' if probe['dirty'] else ''}, release {str(info.get('release_sha'))[:12]},"
                     f" {len(probe['faults'])} motion fault dump(s)")
            if probe["dirty"]:
                problems.append(f"device checkout has {probe['dirty']} uncommitted change(s); it runs no known commit")
            if self.expected_sha and not self.args.deploy and probe["sha"] != self.expected_sha:
                problems.append(f"device runs {str(probe['sha'])[:12]}, expected {self.expected_sha[:12]}"
                                " (--deploy it, --expect another ref, or --any-sha)")
        status = api.status()
        self.error_queue = {json.dumps(e, sort_keys=True) for e in status.get("error_queue") or []}
        problems += status_problems(status, allow_needs_home=True)
        if self.mock:
            self.record("safety and IO box preflight", "SKIPPED", note="mock mode has no safety inputs or scale")
        else:
            safety = (status.get("robot_status") or {}).get("safety")
            problems += safety_problems(safety)
            if isinstance(safety, dict):
                self.report["preflight_safety"] = {k: safety.get(k) for k in (
                    "active", "active_sources", "motion_blocked", "awaiting_ack", "bypassed", "component_bypasses")}
            self.report["preflight_needs_home"] = status.get("needs_home")
            try:
                weight = float(api.get("/api/robot/debug/scale")["weight_grams"])
                self.report["preflight_io_box_grams"] = weight
                if weight > IO_BOX_EMPTY_MAX_G:
                    problems.append(f"IO box is not empty ({weight:.0f} g on the scale)")
            except ApiError as exc:
                problems.append(f"cannot read the IO box scale ({exc})")
        cycle = api.get("/api/calibration/cycle-test")
        if cycle.get("state") in ("running", "paused"):
            problems.append(f"a cycle test is {cycle['state']}")
        for path in ("/api/storage/bin-workflows/active", "/api/storage/bin-workflows/interrupted"):
            workflows = api.get(path).get("workflows") or []
            if workflows:
                problems.append(f"{len(workflows)} tray workflow(s) open ({path.rsplit('/', 1)[-1]})")
        self.inventory = self.snapshot_inventory()
        leftovers = [b for b in self.inventory["items"] if b.startswith(TEST_BARCODE_PREFIX)]
        if leftovers:
            problems.append(f"test items from an earlier run exist: {', '.join(leftovers[:5])}")
        self.event_seq = api.get("/api/robot/events/log?limit=1&since=0").get("latest_seq", 0)
        if problems:
            raise Refused("preflight: " + "; ".join(problems))
        self.choose_targets()
        self.record("preflight", "PASS", note=f"{len(self.inventory['items'])} items, {len(self.inventory['bins'])} trays,"
                    f" cells {', '.join(self.cells)}" + (f", tray {self.bin['barcode']}" if self.bin else ""))

    def choose_targets(self) -> None:
        assert self.api is not None
        if self.args.cell:
            self.cells = list(self.args.cell)
        else:
            grid = self.api.get("/api/storage/grid")
            homes = {
                (b["home_location"]["side"], b["home_location"]["shelf_idx"], b["home_location"]["cell_idx"])
                for b in self.api.get("/api/storage/bins").get("bins") or [] if isinstance(b.get("home_location"), dict)
            }
            for side, key in (("F", "front_module"), ("B", "back_module")):
                for shelf in grid.get(key) or []:
                    for cell in shelf.get("cells") or []:
                        dims = cell.get("dimensions") or {}
                        status = str(cell.get("status") or "").lower()
                        if cell.get("deleted") or status in ("disabled", "maintenance", "deleted"):
                            continue
                        if not all((dims.get(axis) or 0) > 0 for axis in ("width", "height", "length")):
                            continue
                        if (key, shelf.get("shelf_idx"), cell.get("cell_idx")) in homes:
                            continue
                        if not self.cells:
                            self.cells.append(f"{side}:{shelf.get('shelf_idx')}:{cell.get('cell_idx')}")
            if not self.cells:
                raise Refused("no enabled, sized storage cell to cycle; pass --cell")
        bins = [b for b in self.api.get("/api/storage/bins").get("bins") or [] if b.get("status") == "at_home"]
        if self.args.bin:
            self.bin = next((b for b in bins if b.get("barcode") == self.args.bin), None)
            if self.bin is None:
                raise Refused(f"tray {self.args.bin} is not configured or not at home")
        elif bins:
            self.bin = bins[0]

    def resolve_expected(self) -> None:
        """The commit the device must run: --deploy's SHA or local branch tip, else local --expect."""
        if self.local or self.args.any_sha:
            return
        if self.args.deploy:
            branch, _, want = self.args.deploy.partition("@")
            if want:
                return
            ref = branch
        else:
            ref = self.args.expect
        result = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
                                capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            self.expected_sha = result.stdout.strip()
            self.report["expected_sha"] = self.expected_sha
        elif not self.args.deploy:
            raise Refused(f"cannot resolve --expect {ref!r} in {REPO_ROOT}")

    def confirm(self) -> None:
        if self.local and self.mock:
            return
        if self.args.confirm is not None:
            if self.args.confirm != self.args.device:
                raise Refused(f"--confirm {self.args.confirm!r} does not match device {self.args.device!r}")
            return
        if not sys.stdin.isatty():
            raise Refused("motion needs confirmation: run in a terminal or pass --confirm <device>")
        print(f"\nThe next steps MOVE {self.args.device}. Someone must be at the machine with the e-stop in reach.")
        typed = input(f"Type the device name ({self.args.device}) to continue: ").strip()
        if typed != self.args.device:
            raise Refused("confirmation did not match; nothing moved")

    def arm_remote_stop(self, *, before_deploy: bool = False) -> None:
        if self.args.no_remote_stop or self.remote_stop is not None or (self.local and self.mock):
            return
        assert self.api is not None
        token = self.api.headers.get("Authorization", "").removeprefix("Bearer ") or None
        guard = RemoteStop(self.api.base_url, token, deadman_ms=self.args.deadman_ms)
        try:
            guard.start()
        except OSError as exc:
            if before_deploy:
                self.say(f"remote stop unavailable before the deploy ({exc}); arming it once the deploy lands")
                return
            raise Refused(
                f"remote stop unavailable ({exc}); the device needs /api/robot/remote-stop/ws, or pass --no-remote-stop"
            ) from exc
        guard.arm()
        self.remote_stop = guard
        self.api.remote_stop = guard

    def release_remote_stop(self) -> None:
        guard = self.remote_stop
        if guard is None:
            return
        if self.api is not None:
            self.api.remote_stop = None
        guard.close()
        self.report["remote_stop"] = {
            "stopped": guard.stop_reason,
            "unsupervised_gaps_s": [round(gap, 1) for gap in guard.unsupervised_gaps],
        }
        self.remote_stop = None

    def deploy(self) -> None:
        assert self.device is not None and self.api is not None
        branch, _, want = self.args.deploy.partition("@")
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or (want and not re.fullmatch(r"[0-9a-fA-F]{7,40}", want)):
            raise Refused(f"invalid --deploy {self.args.deploy!r}; expected BRANCH or BRANCH@SHA")
        q = shlex.quote(branch)
        refspec = shlex.quote(f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        try:
            out = self.device.run(
            f"cd {DEVICE_BASE} && {{ test -z \"$(git status --porcelain --untracked-files=no)\" || "
            f"{{ echo 'device checkout is dirty' >&2; exit 9; }}; }} && git fetch -q origin {refspec} && git rev-parse origin/{q}",
            timeout_s=120,
            )
        except StepFailed as exc:
            raise Refused(f"deploy: {exc}") from exc
        sha = out.strip().splitlines()[-1]
        expected = want.lower() if want else self.expected_sha
        if expected and not sha.startswith(expected):
            raise Refused(f"origin/{branch} is at {sha[:12]}, expected {expected[:12]}; push the branch first")
        if self.sha == sha:
            self.record("deploy", "PASS", note=f"device already on {sha[:12]}")
            return
        self.say(f"deploying {branch} @ {sha[:12]} (the API restarts and homes)")
        started = time.monotonic()
        self.moved = True
        self.device.run(f"cd {DEVICE_BASE} && git checkout -q -B {q} origin/{q} && git branch -q -u origin/{q}")
        # The API reloads on the source change and runs startup homing; let it finish before
        # sync:dev stops the stack.
        time.sleep(15)
        self.wait_idle("startup homing after the checkout")
        self.device.predefined("sync:dev")
        deadline = time.monotonic() + DEPLOY_TIMEOUT_S
        while True:
            time.sleep(10)
            if time.monotonic() > deadline:
                raise StepFailed(f"deploy did not finish in {DEPLOY_TIMEOUT_S:.0f}s; see ./remote {self.args.device} -c sync:log")
            done = self.device.run("flock -n /var/log/opshelf/sync.lock true && echo free || echo busy").strip()
            if done.endswith("free"):
                try:
                    info = self.api.get("/api/system/info")
                    self.api.status(timeout_s=10)
                except (OSError, ApiError, StepFailed):
                    continue
                head = self.device.probe(None)["sha"]
                if info.get("release_sha") == sha and head == sha:
                    self.wait_idle("startup homing after sync:dev")
                    break
                raise StepFailed(f"after sync:dev the device runs {str(head)[:12]} (release {info.get('release_sha')}), not {sha[:12]}")
        self.sha = sha
        self.record("deploy", "PASS", time.monotonic() - started, note=f"{branch} @ {sha[:12]}")

    def wait_idle(self, why: str, timeout_s: float = HOME_TIMEOUT_S) -> None:
        """Wait until the robot reports no command running or queued (twice in a row)."""
        assert self.api is not None
        deadline = time.monotonic() + timeout_s
        idle = 0
        while time.monotonic() < deadline:
            try:
                status = self.api.status(timeout_s=10)
                busy = bool(status.get("current_command") or status.get("queue_length"))
            except (OSError, ApiError, StepFailed):
                busy = True
            idle = 0 if busy else idle + 1
            if idle >= 2:
                return
            time.sleep(3)
        raise StepFailed(f"robot still busy after {timeout_s:.0f}s ({why})")

    # -- inventory and checks
    def snapshot_inventory(self) -> dict[str, Any]:
        assert self.api is not None
        items: list[dict[str, Any]] = []
        skip = 0
        while True:
            page = self.api.get(f"/api/storage/items?skip={skip}&limit=500")
            items += page.get("items") or []
            skip += len(page.get("items") or [])
            if not page.get("items") or skip >= int(page.get("total") or 0):
                break
        bins = self.api.get("/api/storage/bins").get("bins") or []
        return inventory_key(items, bins)

    def check(self, step: str, step_started_epoch: Optional[int], require_lines: bool = True) -> None:
        """Every post-step invariant; raises StepFailed with all problems found."""
        assert self.api is not None and self.inventory is not None
        problems: list[str] = []
        status = self.api.status()
        problems += status_problems(status)
        if not self.mock:
            problems += safety_problems((status.get("robot_status") or {}).get("safety"))
        new_errors = [e for e in status.get("error_queue") or [] if json.dumps(e, sort_keys=True) not in self.error_queue]
        if new_errors:
            problems.append(f"new robot error_queue entries: {json.dumps(new_errors)[:400]}")
        events: list[dict[str, Any]] = []
        while True:
            page = self.api.get(f"/api/robot/events/log?since={self.event_seq}&limit=1000")
            events += page.get("events") or []
            if page.get("next_since", self.event_seq) == self.event_seq:
                break
            self.event_seq = page["next_since"]
        problems += event_problems(events)
        problems += diff_inventory(self.inventory, self.snapshot_inventory())
        if self.device is not None and not self.args.no_device_checks:
            probe = self.device.probe(step_started_epoch)
            new_faults = sorted(set(probe["faults"]) - set(self.faults))
            if new_faults:
                problems.append(f"new motion fault dump(s): {', '.join(new_faults)}")
                self.faults = probe["faults"]
            problems += log_problems(probe, parse_log_window(probe["logs"], self.ignore), require_lines)
            self.device_epoch = probe["epoch"]
        if problems:
            raise StepFailed(f"{step}: " + "; ".join(problems))

    def run_step(self, name: str, action: Callable[[], None]) -> None:
        epoch = self.device_epoch
        action()
        self.check(name, epoch)

    # -- steps
    def command(self, payload: dict[str, Any], timeout_s: float) -> tuple[dict[str, Any], float]:
        assert self.api is not None
        accepted = self.api.post("/api/robot/commands", payload)
        command_id = accepted["command_id"]
        started = time.monotonic()
        running_at: Optional[float] = None
        while time.monotonic() - started < timeout_s:
            row = self.api.get(f"/api/robot/commands/{command_id}")
            if running_at is None and row["status"] != "queued":
                running_at = time.monotonic()
            if row["status"] in ("succeeded", "failed"):
                return row, time.monotonic() - (running_at or started)
            time.sleep(0.5)
        raise StepFailed(f"{payload['command']} {command_id} had no result in {timeout_s:.0f}s")

    def home(self, final: bool = False) -> None:
        name = "final home" if final else "home"
        if self.mock:
            self.record(name, "SKIPPED", note="mock mode has no home command")
            return
        row, seconds = self.command({"command": "home"}, HOME_TIMEOUT_S)
        if row["status"] != "succeeded":
            result = row.get("result") or {}
            raise StepFailed(f"{name} failed: code={result.get('code')} fault={result.get('fault_code')} {result.get('error')}")
        self.time("home", seconds)
        self.record(name, "PASS", seconds)

    def cycle_test(self, mode: str, cell: str) -> dict[str, Any]:
        assert self.api is not None
        try:
            self.cycle_run_id = self.api.post("/api/calibration/cycle-test", {"mode": mode, "target": cell}).get("run_id")
        except ApiError as exc:
            raise StepFailed(f"cycle test ({mode} {cell}) refused: {exc}") from exc
        deadline = time.monotonic() + CYCLE_TEST_TIMEOUT_S
        while time.monotonic() < deadline:
            snapshot = self.api.get("/api/calibration/cycle-test")
            if snapshot.get("state") in CYCLE_TERMINAL:
                break
            time.sleep(1)
        else:
            self.abort_cycle_test()
            raise StepFailed(f"cycle test ({mode} {cell}) did not finish in {CYCLE_TEST_TIMEOUT_S:.0f}s")
        results = snapshot.get("results") or []
        if snapshot.get("state") != "completed" or len(results) != 1 or not results[0].get("passed"):
            result = results[0] if results else {}
            tail = " | ".join((snapshot.get("log") or [])[-6:])
            raise StepFailed(
                f"cycle test ({mode} {cell}) {snapshot.get('state')}: "
                f"{result.get('code') or snapshot.get('code')} {result.get('error') or snapshot.get('error') or snapshot.get('hardware_fault') or ''}"
                f" ref={result.get('correlation_id') or snapshot.get('correlation_id')} log: {tail}"
            )
        return results[0]

    def cycle(self, index: int, label: Optional[str] = None) -> float:
        cell = self.cells[index % len(self.cells)]
        result = self.cycle_test("retrieve_store", cell)
        seconds = float(result.get("duration_s") or 0.0)
        self.time(f"cycle[{cell}]", seconds)
        self.record(label or f"cycle {cell}", "PASS", seconds)
        return seconds

    def quick(self) -> None:
        cell = self.cells[0]
        if self.mock:
            self.record(f"quick cell test {cell}", "SKIPPED", note="mock mode has no calibration pick/place")
            return
        result = self.cycle_test("quick", cell)
        seconds = float(result.get("duration_s") or 0.0)
        self.time(f"quick[{cell}]", seconds)
        self.record(f"quick cell test {cell}", "PASS", seconds)

    def wait_workflow(
        self, workflow_id: str, barcode: str, done: Callable[[Optional[dict[str, Any]], Optional[str]], bool], what: str
    ) -> None:
        """Poll until done(workflow or None once it left the active list, tray status)."""
        assert self.api is not None
        deadline = time.monotonic() + BIN_STEP_TIMEOUT_S
        while time.monotonic() < deadline:
            active = {w["id"]: w for w in self.api.get("/api/storage/bin-workflows/active").get("workflows") or []}
            workflow = active.get(workflow_id)
            if workflow is not None and workflow.get("state") in ("failed", "cancelled"):
                raise StepFailed(f"tray {what} {workflow['state']}: {workflow.get('error')}")
            tray_status = self.bin_status(barcode)
            if done(workflow, tray_status):
                return
            if workflow is None:
                # Failed and cancelled workflows leave the active list.
                raise StepFailed(f"tray {what} workflow ended unfinished (tray {barcode} is {tray_status})")
            problems = status_problems(self.api.status(), allow_needs_home=False)
            problems = [p for p in problems if not p.startswith("robot is busy") and p != "a tray is on the tool"]
            if problems:
                raise StepFailed(f"tray {what}: {'; '.join(problems)}")
            time.sleep(1)
        raise StepFailed(f"tray {what} did not finish in {BIN_STEP_TIMEOUT_S:.0f}s")

    def bin_status(self, barcode: str) -> Optional[str]:
        assert self.api is not None
        for tray in self.api.get("/api/storage/bins").get("bins") or []:
            if tray.get("barcode") == barcode:
                return tray.get("status")
        return None

    def bin_round_trip(self) -> None:
        assert self.api is not None
        if self.bin is None:
            self.record("tray delivery and return", "SKIPPED", note="no tray configured at home on this device")
            return
        barcode = str(self.bin["barcode"])
        started = time.monotonic()
        try:
            response = self.api.post("/api/storage/bin-workflows", {"operation": "retrieve", "barcode": barcode})
        except ApiError as exc:
            raise StepFailed(f"tray {barcode} delivery refused: {exc}") from exc
        workflow = response.get("workflow") or {}
        if response.get("storage_mode") != "bin" or not workflow.get("id"):
            raise StepFailed(f"tray {barcode} delivery started no workflow: {response}")
        self.wait_workflow(workflow["id"], barcode, lambda w, _: w is not None and w.get("state") == "awaiting_operator", "delivery")
        deliver_s = time.monotonic() - started
        self.time(f"bin_deliver[{barcode}]", deliver_s)
        self.record(f"tray {barcode} delivered", "PASS", deliver_s)
        self.api.post(f"/api/storage/bin-workflows/{workflow['id']}/close", {})
        returned = self.api.post("/api/storage/bin-workflows/returns", {"barcode": barcode})["workflow"]
        contents = [entry["id"] for entry in returned.get("contents") or []]
        started = time.monotonic()
        self.api.post(f"/api/storage/bin-workflows/{returned['id']}/store", {"confirmed_item_ids": contents})
        self.wait_workflow(returned["id"], barcode, lambda w, tray: w is None and tray == "at_home", "return")
        return_s = time.monotonic() - started
        self.time(f"bin_return[{barcode}]", return_s)
        self.record(f"tray {barcode} returned", "PASS", return_s)

    def soak(self) -> None:
        args = self.args
        samples: list[float] = []
        started = time.monotonic()
        failure: Optional[str] = None
        index = 0
        try:
            while True:
                if args.soak_minutes and time.monotonic() - started >= args.soak_minutes * 60:
                    break
                if not args.soak_minutes and index >= args.soak_cycles:
                    break
                epoch = self.device_epoch
                samples.append(self.cycle(index, label=f"soak cycle {index + 1} {self.cells[index % len(self.cells)]}"))
                index += 1
                if index % args.soak_check_every == 0:
                    self.check(f"soak cycle {index}", epoch)
        except StepFailed as exc:
            failure = str(exc)
            raise
        finally:
            self.report["soak"] = {**drift(samples), "failures": 1 if failure else 0, "failure": failure,
                                   "elapsed_min": round((time.monotonic() - started) / 60, 1)}
            self.say(f"soak: {json.dumps(self.report['soak'])}")

    # -- failure handling
    def abort_cycle_test(self) -> None:
        if self.api is None or self.cycle_run_id is None:
            return
        try:
            snapshot = self.api.get("/api/calibration/cycle-test")
            if snapshot.get("run_id") != self.cycle_run_id or snapshot.get("state") not in ("running", "paused"):
                return
            self.say("aborting the running cycle test so it restores its cells")
            self.api.post("/api/calibration/cycle-test/abort")
            deadline = time.monotonic() + CYCLE_TEST_TIMEOUT_S
            while time.monotonic() < deadline:
                if self.api.get("/api/calibration/cycle-test").get("state") in CYCLE_TERMINAL:
                    return
                time.sleep(2)
            self.say("cycle test did not stop; check the dev UI")
        except Exception as exc:  # noqa: BLE001 - reporting path
            self.say(f"could not abort the cycle test: {exc}")

    def home_if_clean(self) -> None:
        """After a failure that left the robot healthy (a log, event or inventory finding), home it.

        Never after a crash, emergency stop, lost position, tray on the tool, safety trip or an
        open tray workflow: a person checks the machine first.
        """
        if self.api is None or self.mock:
            return
        try:
            status = self.api.status()
            problems = status_problems(status) + safety_problems((status.get("robot_status") or {}).get("safety"))
            if self.api.get("/api/storage/bin-workflows/active").get("workflows"):
                problems.append("a tray workflow is open")
            if self.api.get("/api/calibration/cycle-test").get("state") in ("running", "paused"):
                problems.append("a cycle test is still running")
            if problems:
                self.say(f"not homing: {'; '.join(problems)}")
                return
            self.say("robot state is clean; homing before exit")
            self.home(final=True)
            self.homed_after_failure = True
        except Exception as exc:  # noqa: BLE001 - reporting path
            self.say(f"homing after the failure did not complete: {exc}")

    def ambient_logs(self) -> None:
        """Preflight only: the ERROR / would-trip rate already present before this run."""
        if self.device is None or self.device_epoch is None:
            return
        minutes = self.args.log_lookback_min
        probe = self.device.probe(self.device_epoch - int(minutes * 60))
        parsed = parse_log_window(probe["logs"], self.ignore)
        counts: dict[str, int] = {}
        top: dict[str, int] = {}
        for finding in parsed["findings"]:
            counts[finding["kind"]] = counts.get(finding["kind"], 0) + 1
            top[finding["line"][:120]] = top.get(finding["line"][:120], 0) + 1
        self.report["ambient_logs"] = {
            "minutes": minutes, "docker_rc": probe["log_rc"], "lines": probe["log_lines"], "nul_bytes": probe["log_nul"],
            "counts": counts, "top": sorted(top.items(), key=lambda kv: -kv[1])[:10],
        }
        self.say(f"API log, last {minutes:g} min: {probe['log_lines']} lines, docker rc {probe['log_rc']},"
                 f" {probe['log_nul']} NUL bytes, findings {counts or 'none'}")
        for line, count in self.report["ambient_logs"]["top"]:
            self.say(f"  {count:>4}x {line}")

    def end_state(self) -> dict[str, Any]:
        if self.api is None:
            return {}
        state: dict[str, Any] = {}
        try:
            status = self.api.status()
            state = {key: status.get(key) for key in (
                "is_crashed", "crash_code", "crash_reason", "needs_home", "needs_home_axes", "needs_home_reason",
                "is_emergency_stopped", "tray_on_tool", "queue_length")}
            state["safety"] = (status.get("robot_status") or {}).get("safety")
            state["open_tray_workflows"] = self.api.get("/api/storage/bin-workflows/active").get("workflows")
            items = self.snapshot_inventory()["items"]
            state["test_items_left"] = sorted(b for b in items if b.startswith(TEST_BARCODE_PREFIX))
        except Exception as exc:  # noqa: BLE001 - reporting path
            state["error"] = str(exc)
        return state

    # -- baseline
    def finish_timings(self, passed: bool) -> list[dict[str, Any]]:
        current = {key: statistics.median(values) for key, values in self.timings.items()}
        path = self.baseline_path()
        baseline = json.loads(path.read_text()) if path.exists() else {}
        steps = baseline.get(self.args.suite, {})
        rows = compare_timings(current, steps, self.args.tolerance, self.args.tolerance_floor_s)
        if passed:
            merged, written = merge_baseline(steps, current, self.sha, self.args.update_baseline)
            if written:
                baseline[self.args.suite] = merged
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(baseline, indent=2) + "\n")
                self.say(f"baseline: wrote {', '.join(written)} to {path}")
        return rows

    def execute(self) -> int:
        args = self.args
        code = 0
        try:
            self.resolve_expected()
            self.connect()
            self.preflight()
            if args.preflight:
                self.ambient_logs()
                self.check("preflight", self.device_epoch, require_lines=False)
                self.report["result"] = "preflight passed"
                return 0
            self.confirm()
            self.arm_remote_stop(before_deploy=bool(args.deploy))
            if args.deploy:
                if self.device is None:
                    raise Refused("--deploy needs a device, not --api")
                self.deploy()
                self.preflight()
                self.arm_remote_stop()
            for name, action in self.plan():
                self.moved = True
                self.run_step(name, action)
            self.report["result"] = "passed"
        except Refused as exc:
            self.say(f"REFUSED: {exc}")
            self.report["result"] = f"refused: {exc}"
            code = 1 if self.moved else 3
        except RemoteStopped as exc:
            # Nothing may move now; only reads and the cycle test's inventory restore (no motion).
            self.say(f"REMOTE STOPPED ({exc}): not homing; a person checks the machine before anything moves")
            self.report["result"] = f"remote stopped: {exc}"
            code = 1
            if self.api is not None:
                self.api.remote_stop = None
            self.abort_cycle_test()
        except (StepFailed, ApiError, OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            reason = "interrupted" if isinstance(exc, KeyboardInterrupt) else str(exc)
            self.say(f"FAIL: {reason}")
            self.report["result"] = f"failed: {reason}"
            code = 1 if self.moved else 3
            self.abort_cycle_test()
            if self.moved and not isinstance(exc, KeyboardInterrupt):
                self.home_if_clean()
        finally:
            if self.report["result"] not in (None, "preflight passed") and self.api is not None and self.moved:
                self.report["end_state"] = self.end_state()
                if code:
                    self.say(f"end state: {json.dumps(self.report['end_state'])}")
                    if not self.homed_after_failure:
                        self.say("the robot was left as it is; inspect it before homing")
            rows = self.finish_timings(code == 0) if self.moved else []
            self.report["timings"] = rows
            for row in rows:
                pct = "" if row.get("delta_pct") is None else f", {row['delta_pct']:+}%"
                versus = "no baseline" if row["baseline"] is None else f"baseline {row['baseline']}s{pct}"
                self.say(f"timing {row['status']:<10} {row['key']}: {row['seconds']}s ({versus})")
            if code == 0 and any(r["status"] == "regression" for r in rows):
                code = 2
                self.report["result"] = "passed with timing regression"
            # Release supervision before the tunnel goes, or the dropped socket stops the robot.
            self.release_remote_stop()
            self.report["finished_at"] = now_iso()
            self.write_report()
            if self.device is not None:
                self.device.close_tunnel()
        return code

    def write_report(self) -> None:
        runs = Path(self.args.out_dir) / self.args.device / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        path = runs / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{self.args.suite}.json"
        path.write_text(json.dumps(self.report, indent=2) + "\n")
        self.say(f"result: {self.report['result']} (report {path})")


def default_remote() -> str:
    """The provision repo sits next to the os checkout; from a worktree, next to the main one."""
    candidates = [REPO_ROOT.parent / "provision" / "remote"]
    try:
        common = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        if common:
            candidates.append(Path(common).parent.parent / "provision" / "remote")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return str(next((c for c in candidates if c.exists()), candidates[0]))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("device", help="device id or alias, as ./remote takes it (a label with --api)")
    parser.add_argument("--suite", choices=("smoke", "full", "soak"), default="smoke")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and exit; touches nothing")
    parser.add_argument("--preflight", action="store_true", help="run the read-only checks and exit; no motion")
    parser.add_argument("--confirm", metavar="DEVICE", help="skip the typed confirmation; must equal the device")
    parser.add_argument("--deploy", metavar="BRANCH[@SHA]", help="switch the device to pushed origin/BRANCH and sync:dev first")
    parser.add_argument("--expect", default="HEAD", metavar="REF",
                        help="local git ref the device must run (default HEAD of this checkout)")
    parser.add_argument("--any-sha", action="store_true", help="accept whatever commit the device runs")
    parser.add_argument("--log-lookback-min", type=float, default=30.0,
                        help="--preflight: scan this much API log history for ambient errors (default 30)")
    parser.add_argument("--cycles", type=int, default=5, help="store/retrieve cycles in the full suite (default 5)")
    parser.add_argument("--cell", action="append", type=parse_cell, help="SIDE:SHELF:CELL to cycle (repeatable; default the first enabled cell)")
    parser.add_argument("--bin", help="tray barcode for the delivery and return (default the first tray at home)")
    parser.add_argument("--soak-cycles", type=int, default=50)
    parser.add_argument("--soak-minutes", type=float, help="soak for this long instead of --soak-cycles")
    parser.add_argument("--soak-check-every", type=int, default=5, help="full post-step checks every N soak cycles (default 5)")
    parser.add_argument("--tolerance", type=float, default=0.15, help="relative slowdown flagged as a regression (default 0.15)")
    parser.add_argument("--tolerance-floor-s", type=float, default=2.0, help="ignore slowdowns smaller than this (default 2 s)")
    parser.add_argument("--update-baseline", action="store_true", help="overwrite baseline timings with this passing run")
    parser.add_argument("--log-ignore", action="append", default=[], metavar="REGEX", help="ignore API log lines matching REGEX")
    parser.add_argument("--no-device-checks", action="store_true", help="skip the ssh log and motion_faults checks per step")
    parser.add_argument("--remote", default=os.environ.get("OPSHELF_REMOTE") or default_remote(), help="provision remote helper")
    parser.add_argument("--out-dir", default=str(SCRATCH), help=f"baseline and report directory (default {SCRATCH})")
    parser.add_argument("--no-remote-stop", action="store_true", help="run without the remote stop (devices without /api/robot/remote-stop/ws)")
    parser.add_argument("--deadman-ms", type=int, default=1500, help="remote stop dead-man window: no heartbeat for this long stops the robot")
    parser.add_argument("--api", help="talk to this API URL directly instead of a device (local development or mock API)")
    parser.add_argument("--email", help="sign in as this user (needed by an authenticated API, e.g. mock mode)")
    parser.add_argument("--pin", default=os.environ.get("OPSHELF_PIN"), help="PIN for --email (or OPSHELF_PIN)")
    args = parser.parse_args(argv)
    if args.cycles < 1 or args.soak_cycles < 1 or args.soak_check_every < 1:
        parser.error("cycle counts must be at least 1")
    if args.email and not args.pin:
        parser.error("--email needs --pin or OPSHELF_PIN")
    return args


def main() -> int:
    args = parse_args()
    run = Run(args)
    if args.cell:
        run.cells = list(args.cell)
    if args.dry_run:
        run.print_plan()
        return 0

    def interrupt(signum: int, frame: Any) -> None:
        # Once: a second signal during the abort must not cut the restore wait short.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    return run.execute()


if __name__ == "__main__":
    sys.exit(main())
