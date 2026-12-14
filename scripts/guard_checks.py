#!/usr/bin/env python3
"""Check the motion-state-invariant guards on a development machine through its API and remote commands.

Automates the part of the manual test plan for the motion state invariants that needs nobody at
the machine: injected motor crashes, the crashed-robot motion rules, an API restart mid-command,
the IO door clearance guard, the latched-alarm refusal, the tray-on-tool reset refusal, a power
rail cut, and a shadow-mode cycle-test run whose logs give the data for the guard thresholds.
Stdlib only; run it from a laptop. It reaches the machine through the provision repo's `remote`
helper: a port forward for the API, and remote commands for the git sha, the container logs and
the API kill. Development mode only (the API answers unauthenticated there; --token otherwise).

Without --confirm-motion it only prints the plan and reads the machine (nothing moves). With
--confirm-motion <device> every check runs, and the machine moves: homing after every config save
and every reset, gantry moves, a stage extension at IDLE_POSITION, the IO door, the IO box test.
Run it only with someone at the machine, hand on the emergency stop, the cabinet and IO box empty.

Remote stop: before anything moves it opens the device's remote stop socket (scripts/remote_stop.py)
and keeps it open: Space or Esc stops all motion at once. A dropped connection does not stop the
robot. It is a software stop for a supervisor watching remotely, not an
emergency stop, and never replaces the person at the machine. After a remote stop nothing moves
again: no restore, no reset; the person at the machine checks it, then run --restore-only.
Ctrl-C keeps its meaning (restore and reset). The device must run an os with
/api/robot/remote-stop/ws; --no-remote-stop runs without it.

Safety envelope: one named device; development mode and the expected os sha are verified first;
before every check the robot must be idle, homed, not crashed, with no tray on the tool, no active
or bypassed safety source, the IO door closed and the IO box scale reading empty, else the run
aborts. Whatever happens, the original robot config section is saved to --output before the first
change and restored at the end, and the robot is reset (released, homed, crash cleared); the
report says plainly when either could not be done. --restore-only <output dir> repeats that end
step from a saved run.

Verdicts: PASS (the guard did what the test plan expects), FAIL (it did not), DIVERGES (the code
does something else than the test plan, as traced in the source; the check asserts what the code
does and says why), INCONCLUSIVE (the fault could not be staged), SKIPPED, ERROR.

Examples:
  scripts/guard_checks.py --device lb4a-9 --remote ../provision/remote --expected-sha cf3b5405
  scripts/guard_checks.py --device lb4a-9 --remote ../provision/remote --expected-sha cf3b5405 \\
      --confirm-motion lb4a-9 --phase faults --output ~/guard-runs/lb4a-9
  scripts/guard_checks.py --device lb4a-9 --remote ../provision/remote --expected-sha cf3b5405 \\
      --confirm-motion lb4a-9 --phase shadow --cycle-loops 3 --cycle-target B
  scripts/guard_checks.py --device lb4a-9 --remote ../provision/remote --restore-only ~/guard-runs/lb4a-9
"""

from __future__ import annotations

import argparse
import copy
import http.client
import json
import os
import shlex
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from remote_stop import RemoteStop, RemoteStopped

DEVICE_REPO = "/opt/opshelf/repos/openshelf_os"
DEVICE_API = "http://localhost:8000"
TOOL_AXES = ("x_axis", "y_axis", "z_axis", "stage", "rotate")
INVARIANT_KEYS = ("position_continuity", "bus_liveness", "io_door_position", "io_box_clear_before_extend", "io_box_outcome")
IO_BOX_EMPTY_MAX_G = 5.0  # IO_BOX_OCCUPIED_THRESHOLD_GRAMS
SERVICE_RESTARTED_MID_MOTION = "The service restarted while the robot was running a command. Check the robot, then reset it."
IO_TEST_Y_TRANSFER_LOG = "calibration iobox test y transfer"
LOG_PATTERN = "_would_trip|_tripped|grip_watch_carry|io_box_check|Motion complete|Position continuity|Motion flight recorder"
REQUEST_TIMEOUT_S = 30.0
COMMAND_TIMEOUT_S = 240.0
A7_MOVES = 6  # back-and-forth moves queued for the A7 restart checks, longer than the graceful drain
BOOT_TIMEOUT_S = 300.0
VERDICTS = ("PASS", "FAIL", "DIVERGES", "INCONCLUSIVE", "SKIPPED", "ERROR")

FAULT_CHECKS = ("crash_queue", "a1_io_transfer", "crashed_motion", "a7_kill", "a7_graceful", "door_guard", "latched_alarm", "tray_reset", "rail_continuity")


class Abort(Exception):
	"""The machine is not in a state the run may continue from."""


class ShaMismatch(Abort):
	"""The device runs another os commit than --expected-sha."""


# ---------------------------------------------------------------------------------------------
# Pure helpers (no I/O)
# ---------------------------------------------------------------------------------------------


def error_code(body: Any) -> Optional[str]:
	detail = body.get("detail") if isinstance(body, dict) else None
	if isinstance(detail, dict):
		code = detail.get("code")
		return code if isinstance(code, str) else None
	return None


def parse_sse(lines) -> Any:
	"""Yield (event, data) per SSE frame from an iterable of text lines (without newlines)."""
	event: Optional[str] = None
	data: list[str] = []
	for raw in lines:
		line = raw.rstrip("\r")
		if line == "":
			if data:
				yield event, "\n".join(data)
			event, data = None, []
			continue
		if line.startswith(":"):
			continue
		key, _, value = line.partition(":")
		value = value[1:] if value.startswith(" ") else value
		if key == "event":
			event = value
		elif key == "data":
			data.append(value)
	if data:
		yield event, "\n".join(data)


def sha_matches(running: Optional[str], expected: str) -> bool:
	if not running or not expected:
		return False
	running, expected = running.strip().lower(), expected.strip().lower()
	return len(expected) >= 7 and running.startswith(expected)


def axis_homed(status: dict, axis: str) -> Optional[bool]:
	rs = status.get("robot_status") or {}
	group = "gantry" if axis in ("x_axis", "y_axis") else "tool"
	payload = (rs.get(group) or {}).get(axis) or (rs.get("motors") or {}).get(axis)
	if not isinstance(payload, dict) or "homed" not in payload:
		return None
	return bool(payload.get("homed"))


def axis_position(status: dict, axis: str) -> Optional[float]:
	rs = status.get("robot_status") or {}
	group = "gantry" if axis in ("x_axis", "y_axis") else "tool"
	payload = (rs.get(group) or {}).get(axis) or (rs.get("motors") or {}).get(axis)
	if not isinstance(payload, dict) or payload.get("position") is None:
		return None
	return float(payload["position"])


def idle_state_problems(status: Optional[dict], scale_g: Optional[float], cycle_state: Optional[str]) -> list[str]:
	"""Why the machine is not in the state every check starts from; empty when it is."""
	if not status:
		return ["robot status unavailable (worker not ready)"]
	problems: list[str] = []
	if status.get("is_crashed"):
		problems.append(f"robot crashed: {status.get('crash_reason')!r}")
	if status.get("needs_home"):
		problems.append(f"needs home: {status.get('needs_home_axes')}")
	if status.get("is_emergency_stopped") or status.get("is_emergency_stop_active"):
		problems.append("emergency stop active")
	if status.get("tray_on_tool"):
		problems.append("tray on tool")
	if status.get("current_command") or (status.get("queue_length") or 0) > 0:
		problems.append(f"robot busy: current={status.get('current_command')!r} queue={status.get('queue_length')}")
	rs = status.get("robot_status") or {}
	safety = rs.get("safety") or status.get("safety") or {}
	if safety.get("active") or safety.get("motion_blocked") or safety.get("awaiting_ack"):
		problems.append(f"safety source active or unacknowledged: {safety.get('active_sources')}")
	if safety.get("bypassed") or any((safety.get("component_bypasses") or {}).values()):
		problems.append("a safety bypass is on")
	if rs.get("io_door_open") is True:
		problems.append("IO door open")
	if scale_g is None:
		problems.append("IO box scale unreadable: cannot verify the box is empty")
	elif scale_g > IO_BOX_EMPTY_MAX_G:
		problems.append(f"IO box not empty: {scale_g:.1f} g")
	if cycle_state in ("running", "paused"):
		problems.append(f"cycle test {cycle_state}")
	return problems


def with_invariant_modes(robot: dict, modes: dict[str, str], carry_guard: Optional[str]) -> dict:
	"""A copy of the robot config section with the given motion_invariants modes and carry guard."""
	data = copy.deepcopy(robot)
	tool = data.setdefault("tool", {})
	invariants = tool.get("motion_invariants") or {}
	invariants.update(modes)
	tool["motion_invariants"] = invariants
	if carry_guard is not None:
		tool.setdefault("gripper", {})["carry_guard"] = carry_guard
	return data


def _pct(values: list[float], q: float) -> Optional[float]:
	if not values:
		return None
	ordered = sorted(values)
	return round(ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))], 3)


def _stats(values: list[float]) -> dict:
	if not values:
		return {"n": 0}
	return {"n": len(values), "mean": round(statistics.fmean(values), 3), "p95": _pct(values, 0.95), "max": round(max(values), 3)}


def parse_log_line(line: str) -> Optional[dict]:
	"""A container log line (optionally prefixed with a docker timestamp) as its JSON record."""
	start = line.find("{")
	if start < 0:
		return None
	try:
		record = json.loads(line[start:])
	except ValueError:
		return None
	return record if isinstance(record, dict) else None


def summarize_logs(lines) -> dict:
	"""Threshold data from the API log: would-trip counts, carry read latency, IO box settle,
	motor loop period and idle position differences."""
	would_trip: dict[str, int] = {}
	tripped: dict[str, int] = {}
	would_trip_samples: dict[str, list[dict]] = {}
	carry_read_max: list[float] = []
	carry_read_mean: list[float] = []
	carry = {"n": 0, "failed_reads": 0, "samples": 0}
	settle: dict[str, list[float]] = {}
	unsettled = 0
	occupied_checks = 0
	loop_ms: dict[str, list[float]] = {}
	jump_mm: dict[str, list[float]] = {}
	for line in lines:
		record = parse_log_line(line)
		if record is None:
			continue
		message = str(record.get("message") or record.get("event") or "")
		if message.endswith("_would_trip"):
			code = message[: -len("_would_trip")]
			would_trip[code] = would_trip.get(code, 0) + 1
			sample = {k: v for k, v in record.items() if k not in ("message", "service", "environment", "device_id", "name", "levelname", "timestamp")}
			would_trip_samples.setdefault(code, [])
			if len(would_trip_samples[code]) < 5:
				would_trip_samples[code].append(sample)
		elif message.endswith("_tripped"):
			code = message[: -len("_tripped")]
			tripped[code] = tripped.get(code, 0) + 1
		elif message == "grip_watch_carry":
			carry["n"] += 1
			carry["failed_reads"] += int(record.get("failed_reads") or 0)
			carry["samples"] += int(record.get("samples") or 0)
			if record.get("read_ms_max") is not None:
				carry_read_max.append(float(record["read_ms_max"]))
			if record.get("read_ms_mean") is not None:
				carry_read_mean.append(float(record["read_ms_mean"]))
		elif message == "io_box_check" and record.get("settle_s") is not None:
			settle.setdefault(str(record.get("check")), []).append(float(record["settle_s"]))
			occupied_checks += 1 if record.get("occupied") else 0
		elif message.startswith("io_box_check unsettled"):
			unsettled += 1
		elif message == "Motion complete" and record.get("loop_period_ms") is not None and not record.get("homing"):
			loop_ms.setdefault(str(record.get("motor_id")), []).append(float(record["loop_period_ms"]))
		elif message == "Position continuity" and record.get("actual_mm") is not None and record.get("cached_mm") is not None:
			jump_mm.setdefault(str(record.get("motor_id")), []).append(abs(float(record["actual_mm"]) - float(record["cached_mm"])))
	summary = {
		"would_trip": would_trip,
		"would_trip_samples": would_trip_samples,
		"tripped": tripped,
		"grip_watch_carry": {**carry, "read_ms_max": _stats(carry_read_max), "read_ms_mean": _stats(carry_read_mean)},
		"io_box_check_settle_s": {check: _stats(values) for check, values in settle.items()},
		"io_box_check_unsettled": unsettled,
		"io_box_check_occupied": occupied_checks,
		"motor_loop_period_ms": {motor: _stats(values) for motor, values in loop_ms.items()},
		"idle_position_jump_mm": {motor: _stats(values) for motor, values in jump_mm.items()},
	}
	summary["suggestions"] = threshold_suggestions(summary)
	return summary


def threshold_suggestions(summary: dict) -> list[str]:
	"""Candidate thresholds from the measured maxima, with the margin spelled out. Data, not a decision."""
	out: list[str] = []
	jumps = [s["max"] for s in summary["idle_position_jump_mm"].values() if s.get("n")]
	if jumps:
		out.append(f"position_jump_mm: largest idle difference {max(jumps):.3f} mm; 3x margin -> {max(2.0, 3 * max(jumps)):.2f} mm (default 2.0)")
	settle_max = [s["max"] for s in summary["io_box_check_settle_s"].values() if s.get("n")]
	if settle_max:
		out.append(f"io_box_settle_timeout_s: slowest settle {max(settle_max):.3f} s; 2x margin -> {max(3.0, 2 * max(settle_max)):.2f} s (default 3.0)")
	if summary["io_box_check_unsettled"]:
		out.append(f"io_box_check unsettled at the end of the motion {summary['io_box_check_unsettled']}x: the scale needs longer than the extend")
	read_max = summary["grip_watch_carry"]["read_ms_max"]
	if read_max.get("n"):
		out.append(f"carry guard: gripper read max {read_max['max']} ms over {read_max['n']} carries (plan bound: well under 100 ms)")
	if summary["would_trip"]:
		out.append("would-trip lines present: " + ", ".join(f"{k}={v}" for k, v in sorted(summary["would_trip"].items())) + "; inspect the samples before enforcing")
	else:
		out.append("no would-trip lines")
	return out


# ---------------------------------------------------------------------------------------------
# I/O: API, remote, logs
# ---------------------------------------------------------------------------------------------


@dataclass
class Response:
	status: int
	body: Any

	@property
	def code(self) -> Optional[str]:
		return error_code(self.body)

	def __str__(self) -> str:
		return f"{self.status} {self.code or ''}".strip()


class Api:
	def __init__(self, base_url: str, token: Optional[str]):
		self.base_url = base_url.rstrip("/")
		self.headers = {"Content-Type": "application/json"}
		if token:
			self.headers["Authorization"] = f"Bearer {token}"
		# Armed before motion: every request first checks it, so a remote stop ends any loop.
		self.remote_stop: Optional[RemoteStop] = None

	def call(self, method: str, path: str, body: Any = None, query: Optional[dict] = None, timeout: float = REQUEST_TIMEOUT_S) -> Response:
		if self.remote_stop is not None:
			self.remote_stop.check()
		url = self.base_url + path
		if query:
			url += "?" + urllib.parse.urlencode({k: str(v).lower() if isinstance(v, bool) else v for k, v in query.items()})
		data = None if body is None else json.dumps(body).encode()
		request = urllib.request.Request(url, data=data, method=method, headers=self.headers)
		try:
			with urllib.request.urlopen(request, timeout=timeout) as response:
				return Response(response.status, _json_or_text(response.read()))
		except urllib.error.HTTPError as exc:
			return Response(exc.code, _json_or_text(exc.read()))
		except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
			# Tunnel stall, API restarting: status 0. A POST may still have reached the machine.
			return Response(0, {"transport_error": f"{type(exc).__name__}: {exc}"})

	def get(self, path: str, **kw) -> Response:
		return self.call("GET", path, **kw)

	def post(self, path: str, body: Any = None, **kw) -> Response:
		return self.call("POST", path, body, **kw)

	def alive(self) -> bool:
		return self.get("/api/health", timeout=5).status in (200, 503)

	def status(self, timeout: float = 15.0) -> Optional[dict]:
		"""The first robot status frame of a fresh SSE subscription (the worker sends a forced
		refresh on subscribe); None while only init frames arrive."""
		request = urllib.request.Request(self.base_url + "/api/robot/status", headers=self.headers)
		deadline = time.monotonic() + timeout
		try:
			with urllib.request.urlopen(request, timeout=timeout) as response:
				def lines():
					while time.monotonic() < deadline:
						raw = response.readline()
						if not raw:
							return
						yield raw.decode(errors="replace").rstrip("\n")
				for event, data in parse_sse(lines()):
					if event is None:
						try:
							payload = json.loads(data)
						except ValueError:
							continue
						if isinstance(payload, dict) and "is_crashed" in payload:
							return payload
		except (OSError, urllib.error.URLError, http.client.HTTPException):
			return None
		return None


def _json_or_text(raw: bytes) -> Any:
	try:
		return json.loads(raw or b"{}")
	except ValueError:
		return raw.decode(errors="replace")


class Remote:
	"""The provision repo's `remote` helper for one device; None-safe: without it remote steps skip."""

	def __init__(self, path: Optional[str], device: Optional[str]):
		self.path = path
		self.device = device
		self.container: Optional[str] = None

	@property
	def available(self) -> bool:
		return bool(self.path and self.device)

	def run(self, command: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
		if not self.available:
			raise Abort("remote helper not configured (--remote and --device)")
		return subprocess.run([self.path, self.device, "-t", command], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

	def out(self, command: str, timeout: float = 60.0) -> str:
		result = self.run(command, timeout)
		if result.returncode != 0:
			raise Abort(f"remote command failed ({result.returncode}): {command}\n{result.stderr.strip()}")
		return result.stdout.strip()

	def spawn(self, args: list[str], stdout) -> subprocess.Popen:
		if not self.available:
			raise Abort("remote helper not configured (--remote and --device)")
		return subprocess.Popen([self.path, self.device, *args], stdout=stdout, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)

	def api_container(self) -> str:
		if self.container is None:
			names = self.out("docker ps --format '{{.Names}}'").split()
			matches = [n for n in names if n.endswith("-api-1") or n.endswith("_api_1") or n == "api"]
			if len(matches) != 1:
				raise Abort(f"cannot identify the api container among {names}")
			self.container = matches[0]
		return self.container

	def container_started_at(self) -> str:
		return self.out(f"docker inspect -f '{{{{.State.StartedAt}}}}' {self.api_container()}")


class LogTap:
	"""Streams the API container log, filtered on the device, to a local file; reattaches with
	--since after a restart ends the stream, so a long run survives log rotation and restarts."""

	def __init__(self, remote: Remote, path: Path, pattern: str = LOG_PATTERN):
		self.remote, self.path, self.pattern = remote, path, pattern
		self._stop = threading.Event()
		self._proc: Optional[subprocess.Popen] = None
		self._thread: Optional[threading.Thread] = None
		# Zoned: docker reads a bare timestamp in the device's local time zone.
		self._since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
		self._seen: set[str] = set()

	def start(self) -> None:
		self._thread = threading.Thread(target=self._loop, daemon=True)
		self._thread.start()

	def _loop(self) -> None:
		with self.path.open("a", encoding="utf-8") as sink:
			while not self._stop.is_set():
				try:
					container = self.remote.api_container()
				except (Abort, OSError, subprocess.SubprocessError):
					self._stop.wait(5.0)
					continue
				command = (
					f"docker logs -t -f --since {self._since} {container} 2>&1 | grep --line-buffered -E {shlex.quote(self.pattern)}"
				)
				self._proc = subprocess.Popen(
					[self.remote.path, self.remote.device, "-t", command], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
					stdin=subprocess.DEVNULL, text=True,
				)
				assert self._proc.stdout is not None
				for line in self._proc.stdout:
					if line in self._seen:
						continue
					self._seen.add(line)
					stamp = line.split(" ", 1)[0]
					if stamp[:4].isdigit():
						self._since = stamp
					sink.write(line)
					sink.flush()
				self._proc.wait()
				self._stop.wait(3.0)

	def stop(self) -> None:
		self._stop.set()
		if self._proc is not None and self._proc.poll() is None:
			self._proc.terminate()
		if self._thread is not None:
			self._thread.join(timeout=10)

	def lines(self) -> list[str]:
		return self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []


# ---------------------------------------------------------------------------------------------
# Run context, checks
# ---------------------------------------------------------------------------------------------


@dataclass
class CheckResult:
	name: str
	guards: str
	verdict: str = "PASS"
	assertions: list[dict] = field(default_factory=list)
	notes: list[str] = field(default_factory=list)

	def expect(self, ok: bool, label: str, observed: Any) -> bool:
		self.assertions.append({"ok": bool(ok), "label": label, "observed": observed})
		if not ok and self.verdict in ("PASS", "DIVERGES"):
			self.verdict = "FAIL"
		print(f"    [{'ok' if ok else 'XX'}] {label}: {observed}")
		return bool(ok)

	def diverges(self, note: str) -> None:
		if self.verdict == "PASS":
			self.verdict = "DIVERGES"
		self.notes.append(note)
		print(f"    [!!] diverges from the test plan: {note}")

	def note(self, text: str) -> None:
		self.notes.append(text)
		print(f"    note: {text}")


class Run:
	def __init__(self, args: argparse.Namespace, api: Api, remote: Remote, out: Path):
		self.args, self.api, self.remote, self.out = args, api, remote, out
		self.results: list[CheckResult] = []
		self.original_robot: Optional[dict] = None
		self.config_changed = False
		self.gripped = False
		self.restore_problems: list[str] = []
		self.log_tap: Optional[LogTap] = None

	# --- state -----------------------------------------------------------------------------

	def status(self) -> dict:
		status = self.api.status()
		if status is None:
			raise Abort("robot status unavailable")
		return status

	def scale_g(self) -> Optional[float]:
		response = self.api.get("/api/robot/debug/scale")
		if response.status != 200 or not isinstance(response.body, dict):
			return None
		value = response.body.get("weight_grams")
		return float(value) if isinstance(value, (int, float)) else None

	def cycle_state(self) -> Optional[str]:
		response = self.api.get("/api/calibration/cycle-test")
		return response.body.get("state") if response.status == 200 and isinstance(response.body, dict) else None

	def require_idle(self, label: str) -> dict:
		status = self.api.status()
		problems = idle_state_problems(status, self.scale_g(), self.cycle_state())
		if problems:
			raise Abort(f"before {label}: " + "; ".join(problems))
		assert status is not None
		return status

	# --- commands --------------------------------------------------------------------------

	def submit(self, command: dict) -> Response:
		return self.api.post("/api/robot/commands", command)

	def wait_command(self, command_id: str, timeout: float = COMMAND_TIMEOUT_S) -> dict:
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			response = self.api.get(f"/api/robot/commands/{command_id}")
			if response.status == 200 and isinstance(response.body, dict) and response.body.get("status") in ("succeeded", "failed"):
				return response.body
			time.sleep(0.5)
		raise Abort(f"command {command_id} did not finish within {timeout:.0f} s")

	def wait_running(self, command_id: str, timeout: float = 30.0) -> Optional[dict]:
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			response = self.api.get(f"/api/robot/commands/{command_id}")
			if response.status == 200 and isinstance(response.body, dict) and response.body.get("status") != "queued":
				return response.body
			time.sleep(0.1)
		return None

	def run_command(self, command: dict, timeout: float = COMMAND_TIMEOUT_S) -> dict:
		response = self.submit(command)
		if response.status != 200:
			raise Abort(f"{command.get('command')} refused: {response} {response.body}")
		return self.wait_command(response.body["command_id"], timeout)

	# --- config and restarts ---------------------------------------------------------------

	def read_robot_section(self) -> tuple[str, dict]:
		response = self.api.get("/api/system/config", query={"section": "robot"})
		if response.status != 200:
			raise Abort(f"cannot read the robot config section: {response}")
		return response.body["revision"], response.body["data"]

	def save_original_config(self) -> None:
		if self.original_robot is not None:
			return
		_, data = self.read_robot_section()
		self.original_robot = data
		path = self.out / "original-robot-config.json"
		path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
		print(f"  saved the original robot config section to {path}")

	def put_robot_section(self, data: dict, label: str, reset_after: bool = True) -> None:
		revision, current = self.read_robot_section()
		if current == data:
			print(f"  config already {label}; no save")
			return
		before = self.remote.container_started_at() if self.remote.available else None
		for _ in range(10):
			response = self.api.call("PUT", "/api/system/config", {"section": "robot", "revision": revision, "data": data})
			if response.status != 409 or response.code == "config_changed":
				break
			print(f"  config save ({label}) refused while busy ({response}); retrying")
			time.sleep(5.0)
		if response.status != 200:
			raise Abort(f"config save ({label}) refused: {response} {response.body}")
		self.config_changed = True
		print(f"  config saved ({label}); the API restarts and the robot homes on boot")
		self.wait_restart(before)
		problems = self.reset_robot(f"after saving {label}") if reset_after else []
		if problems:
			raise Abort(f"after the restart ({label}): " + "; ".join(problems))

	def wait_restart(self, started_before: Optional[str]) -> None:
		"""Wait for the API process to come back and the robot to be ready; proof of the restart
		is a new container start time (remote) or an observed outage (local)."""
		deadline = time.monotonic() + BOOT_TIMEOUT_S
		saw_outage = False
		while time.monotonic() < deadline:
			if not self.api.alive():
				saw_outage = True
			elif saw_outage or started_before is not None:
				if started_before is None or self.remote.container_started_at() != started_before:
					break
			time.sleep(1.0)
		else:
			raise Abort("the API did not restart (process kept running?)")
		self.wait_ready()

	def wait_ready(self) -> dict:
		"""The worker publishes status only after the boot (and its home) finished."""
		deadline = time.monotonic() + BOOT_TIMEOUT_S
		while time.monotonic() < deadline:
			status = self.api.status(timeout=5)
			if status is not None and not status.get("current_command") and not (status.get("queue_length") or 0):
				motors = self.api.get("/api/robot/debug/motors").body
				if not isinstance(motors, dict) or motors.get("init_phase") != "initializing":
					return status
			time.sleep(2.0)
		raise Abort(f"robot not ready {BOOT_TIMEOUT_S:.0f} s after the restart")

	# --- reset -----------------------------------------------------------------------------

	def reset_robot(self, label: str) -> list[str]:
		"""Release, home what needs it, clear the crash. Returns what is still wrong."""
		status = self.api.status()
		if status is None:
			return ["status unavailable"]
		if self.gripped:
			# Only the script's own empty grip is released; a tray found on the tool may be real.
			response = self.api.post("/api/robot/gripper", query={"state": "release"})
			print(f"  reset ({label}): release the script's empty grip -> {response}")
			self.gripped = response.status != 200
		status = self.api.status() or status
		if status.get("tray_on_tool"):
			return ["the gripper reports a tray on the tool: take it off by hand, release, then home (the script does not release or home under a tray)"]
		for attempt in range(2):
			status = self.api.status() or {}
			if not status.get("is_crashed") and not status.get("needs_home"):
				break
			# Homing only the needs-home axes is safe only with the tool retracted and the door closed;
			# otherwise a full home (Z and stage first, then rotate/X, Y, door) withdraws the tool.
			tool_out = (status.get("robot_status") or {}).get("io_door_open") is True or any(
				(axis_position(status, a) or 0.0) > 5.0 for a in ("stage", "z_axis")
			)
			if attempt == 0 and status.get("needs_home") and status.get("needs_home_axes") and not tool_out:
				command = {"command": "home", "axes": list(status["needs_home_axes"])}
			elif attempt == 0 and status.get("is_crashed") and not status.get("needs_home"):
				command = {"command": "recover"}
			else:
				command = {"command": "home"}
			try:
				result = self.run_command(command)
				print(f"  reset ({label}): {command} -> {result.get('status')} {(result.get('result') or {}).get('code') or ''}")
			except Abort as exc:
				print(f"  reset ({label}): {command} -> {exc}")
		status = self.api.status() or {}
		problems = []
		if status.get("is_crashed"):
			problems.append(f"still crashed: {status.get('crash_reason')!r}")
		if status.get("needs_home"):
			problems.append(f"still needs home: {status.get('needs_home_axes')}")
		if status.get("tray_on_tool"):
			problems.append("tray still on tool")
		return problems

	def settle_before_restore(self, timeout: float = 900.0) -> None:
		"""A config save is refused while a cycle test or command runs: abort the cycle test (it
		finishes the cell in progress, so no item is left mid-transfer) and wait for the worker."""
		deadline = time.monotonic() + timeout
		if self.cycle_state() in ("running", "paused"):
			print(f"  aborting the cycle test: {self.api.post('/api/calibration/cycle-test/abort')}")
		while time.monotonic() < deadline:
			status = self.api.status(timeout=5)
			idle = status is not None and not status.get("current_command") and not (status.get("queue_length") or 0)
			if idle and self.cycle_state() not in ("running", "paused"):
				return
			time.sleep(3.0)
		raise Abort(f"robot still busy {timeout:.0f} s after the abort")

	def finish(self) -> None:
		"""Always: restore the config and leave the robot homed and not crashed."""
		print("\n== restore ==")
		try:
			self.settle_before_restore()
		except Exception as exc:  # keep going: the restore below reports what it cannot do
			self.restore_problems.append(f"could not bring the robot to rest: {exc}")
		if self.config_changed and self.original_robot is not None:
			try:
				self.put_robot_section(self.original_robot, "restored to the original", reset_after=False)
				_, now = self.read_robot_section()
				if now != self.original_robot:
					self.restore_problems.append("robot config section differs from the saved original after the restore")
			except Exception as exc:
				self.restore_problems.append(f"config restore failed: {exc}; saved original at {self.out / 'original-robot-config.json'}")
		try:
			self.restore_problems += self.reset_robot("final")
		except Exception as exc:
			self.restore_problems.append(f"final reset failed: {exc}")
		if self.restore_problems:
			print("  COULD NOT LEAVE THE MACHINE CLEAN:\n    " + "\n    ".join(self.restore_problems))
		else:
			print("  config restored (or never changed); robot homed, not crashed, no tray on tool")


# --- fault checks -------------------------------------------------------------------------------


def _params(run: Run) -> dict:
	_, robot = run.read_robot_section()
	return (robot.get("tool") or {}).get("parameters") or {}


def _far_point(run: Run, status: dict) -> dict:
	"""IDLE_POSITION or SCAN_POSITION, whichever is farther in Y from where the gantry stands, so
	the move runs long enough to fault and Y is moving."""
	params = _params(run)
	y_now = axis_position(status, "y_axis") or 0.0
	candidates = [params[k] for k in ("IDLE_POSITION", "SCAN_POSITION") if isinstance(params.get(k), list)]
	if run.args.far_point:
		candidates = [[float(v) for v in run.args.far_point.split(",")]]
	if not candidates:
		raise Abort("no IDLE_POSITION/SCAN_POSITION in the config and no --far-point")
	x, y = max(candidates, key=lambda p: abs(float(p[1]) - y_now))
	return {"x": float(x), "y": float(y)}


def check_crash_queue(run: Run) -> CheckResult:
	result = CheckResult("crash_queue", "A2 queue discard + admission, crash path of a simulated motor fault during a command (not the A1 IO-transfer leak)")
	status = run.require_idle(result.name)
	start = {"x": axis_position(status, "x_axis"), "y": axis_position(status, "y_axis")}
	if None in start.values():
		raise Abort(f"gantry position unknown: {start}")
	target = _far_point(run, status)
	first = run.submit({"command": "move", "coordinate": target})
	second = run.submit({"command": "move", "coordinate": start})
	if first.status != 200 or second.status != 200:
		result.verdict = "ERROR"
		result.note(f"moves not admitted: {first} / {second}")
		return result
	running = run.wait_running(first.body["command_id"])
	crash = run.api.post("/api/robot/debug/motors/y_axis/crash")
	result.expect(crash.status == 200, "inject y_axis crash while the first move runs", f"{crash}; first was {running and running.get('status')}")
	first_done = run.wait_command(first.body["command_id"])
	second_done = run.wait_command(second.body["command_id"])
	first_result = first_done.get("result") or {}
	second_result = second_done.get("result") or {}
	if first_done["status"] == "failed":
		result.expect(bool(first_result.get("code")), "first move failed with a code", {k: first_result.get(k) for k in ("code", "fault_code")})
	else:
		result.note("first move finished before the fault reached a moving Y; the queue rule is still tested")
	result.expect(second_done["status"] == "failed" and second_result.get("code") == "home_required", "queued move discarded with home_required", {"status": second_done["status"], "code": second_result.get("code")})
	status = run.status()
	result.expect(status.get("is_crashed") is True, "robot crashed", status.get("crash_reason"))
	result.expect("y_axis" in (status.get("needs_home_axes") or []), "needs home includes y_axis", status.get("needs_home_axes"))
	result.expect((status.get("queue_length") or 0) == 0, "queue empty", status.get("queue_length"))
	admission = run.submit({"command": "move", "coordinate": start})
	result.expect(admission.status == 409 and admission.code in ("home_required", "reset_required"), "new move refused at admission", str(admission))
	return result


def check_a1_io_transfer(run: Run) -> CheckResult:
	result = CheckResult("a1_io_transfer", "A1: a Y drive fault in the IO box transfer becomes a motion failure with needs-home Y, not a plain failure (calibration IO box test)")
	if not run.remote.available:
		result.verdict = "SKIPPED"
		result.note("needs the remote helper for the on-device trigger")
		return result
	run.require_idle(result.name)
	container = run.remote.api_container()
	trigger = (
		f"timeout 90 sh -c \"docker logs -f --since 1s {container} 2>&1 | grep -m1 -F '{IO_TEST_Y_TRANSFER_LOG}' >/dev/null\""
		f" && sleep {run.args.a1_delay_s} && curl -s -o /dev/null -w '%{{http_code}}' -X POST {DEVICE_API}/api/robot/debug/motors/y_axis/crash"
	)
	trigger_log = (run.out / "a1-trigger.log").open("w")
	proc = run.remote.spawn(["-t", trigger], trigger_log)
	time.sleep(3.0)
	response = run.api.post("/api/calibration/iobox/test", query={"with_gripper": False}, timeout=180)
	try:
		proc.wait(timeout=30)
	except subprocess.TimeoutExpired:
		proc.terminate()
	trigger_log.close()
	fired = (run.out / "a1-trigger.log").read_text().strip().endswith("200")
	if not fired:
		result.verdict = "INCONCLUSIVE"
		result.note(f"the crash trigger did not fire during the Y transfer; IO box test answered {response}")
		return result
	if response.status == 200:
		result.verdict = "INCONCLUSIVE"
		result.note("the crash landed after the Y transfer (the test finished); lower --a1-delay-s")
		return result
	result.expect(response.status == 409, "IO box test answers 409 (a classified motion failure), not 500", str(response))
	result.expect(bool(response.code) and response.code != "internal_error", "with a fault code", response.code)
	status = run.status()
	result.expect("y_axis" in (status.get("needs_home_axes") or []), "needs home includes y_axis", status.get("needs_home_axes"))
	result.expect(status.get("is_crashed") is True, "robot crashed", status.get("crash_reason"))
	return result


def check_crashed_motion(run: Run) -> CheckResult:
	result = CheckResult("crashed_motion", "A3/D6: manual and debug motion refused with robot_crashed while crashed, allowed with allow_crashed; gripper release, motor home, door home stay open")
	status = run.require_idle(result.name)
	x0 = axis_position(status, "x_axis")
	if x0 is None:
		raise Abort("x position unknown")
	crash = run.api.post("/api/robot/debug/motors/y_axis/crash")
	result.expect(crash.status == 200, "inject y_axis crash (idle)", str(crash))
	jog = x0 + run.args.jog_mm
	refused = run.api.post("/api/robot/debug/motors/x_axis/move", {"position_mm": jog})
	result.expect(refused.status == 409 and refused.code == "robot_crashed", "x move without allow_crashed refused", str(refused))
	door = run.api.post("/api/robot/debug/door", query={"action": "open"})
	result.expect(door.status == 409 and door.code == "robot_crashed", "door open without allow_crashed refused", str(door))
	grip = run.api.post("/api/robot/gripper", query={"state": "grip"})
	result.expect(grip.status == 409 and grip.code == "robot_crashed", "gripper grip refused", str(grip))
	moved = axis_position(run.status(), "x_axis")
	result.expect(moved is not None and x0 is not None and abs(moved - x0) < 0.5, "x did not move", f"{x0} -> {moved}")
	release = run.api.post("/api/robot/gripper", query={"state": "release"})
	result.expect(release.status == 200, "gripper release allowed while crashed", str(release))
	allowed = run.api.post("/api/robot/debug/motors/x_axis/move", {"position_mm": jog, "allow_crashed": True}, timeout=60)
	result.expect(allowed.status == 200, "x move with allow_crashed allowed", str(allowed))
	back = run.api.post("/api/robot/debug/motors/x_axis/move", {"position_mm": x0, "allow_crashed": True}, timeout=60)
	result.expect(back.status == 200, "x move back with allow_crashed", str(back))
	faulted = run.api.post("/api/robot/debug/motors/y_axis/move", {"position_mm": axis_position(status, "y_axis") or 0.0, "allow_crashed": True}, timeout=60)
	result.expect(faulted.status in (409, 503), "the crashed motor itself still refuses (ensure_not_faulted)", str(faulted))
	door_home = run.api.post("/api/robot/debug/door", query={"action": "home"}, timeout=90)
	result.expect(door_home.status == 200, "door home allowed while crashed", str(door_home))
	home = run.api.post("/api/robot/debug/motors/y_axis/home", timeout=120)
	result.expect(home.status == 200, "y_axis motor home allowed while crashed", str(home))
	status = run.status()
	result.expect(not status.get("is_crashed") and not status.get("needs_home"), "motor home cleared the injected crash", {k: status.get(k) for k in ("is_crashed", "needs_home_axes")})
	return result


def _a7(run: Run, name: str, graceful: bool) -> CheckResult:
	how = "graceful stop (compose stop, the test plan's ./scripts/stop)" if graceful else "SIGKILL (crash, OOM, power-loss stand-in)"
	result = CheckResult(name, f"A7/D5: an API restart mid-command boots crashed with no auto-home; restart by {how}")
	if not run.remote.available:
		result.verdict = "SKIPPED"
		result.note("needs the remote helper to restart the API container")
		return result
	status = run.require_idle(name)
	target = _far_point(run, status)
	start = {"x": axis_position(status, "x_axis"), "y": axis_position(status, "y_axis")}
	if None in start.values():
		raise Abort(f"gantry position unknown: {start}")
	container = run.remote.api_container()
	stop = f"docker kill -s KILL {container}" if graceful is False else (
		f"cd {DEVICE_REPO} && docker compose -f docker-compose.yml -f docker-compose.dev.yml -f docker-compose.hardware.yml stop api"
	)
	# Submitted on the device, not from here: the remote helper's connection setup outlasts a short
	# move, so a watcher started after a laptop-side submit only ever saw it finished. Several moves
	# back and forth, because a graceful stop lets uvicorn drain for timeout_graceful_shutdown (5 s)
	# before the worker shuts down, and a single move finishes inside that window.
	submits = []
	for coordinate in [target, start] * (A7_MOVES // 2):
		body = json.dumps({"command": "move", "coordinate": coordinate})
		submits.append(
			f"curl -s -X POST -H 'Content-Type: application/json' -d {shlex.quote(body)} {DEVICE_API}/api/robot/commands"
			" | sed -n 's/.*\"command_id\": *\"\\([^\"]*\\)\".*/\\1/p'"
		)
	submit = "ids=; " + " ".join(f"ids=\"$ids $({one})\";" for one in submits)
	wait_running = f"until curl -s {DEVICE_API}/api/robot/commands/$id | grep -q '\"status\":\"running\"'; do sleep 0.05; done"
	restart = (
		f"{submit} set -- $ids; id=${{1:-}}; echo command_ids=$(echo $ids | tr ' ' ,); "
		f"[ $# -eq {A7_MOVES} ] || {{ echo submit-failed; exit 0; }}; export id; "
		f"timeout 60 sh -c {shlex.quote(wait_running)} || {{ echo never-running; exit 0; }}; "
		f"{stop} >/dev/null && echo stopped && cd {DEVICE_REPO} && mode=$(cat openshelf_hardware/data/.mode) && "
		f"[ \"$mode\" = development ] && ./scripts/start --mode \"$mode\" --hardware --detached >/dev/null 2>&1 && echo started"
	)
	before = run.remote.container_started_at()
	output = run.remote.run(restart, timeout=240)
	result.note(f"device: {output.stdout.strip().replace(chr(10), ' ')} {output.stderr.strip()[-200:]}")
	command_ids = next((line.split("=", 1)[1].strip().split(",") for line in output.stdout.splitlines() if line.startswith("command_ids=")), [])
	if "submit-failed" in output.stdout or not command_ids:
		result.verdict = "ERROR"
		result.note("moves not admitted on the device")
		return result
	if "never-running" in output.stdout:
		result.verdict = "INCONCLUSIVE"
		result.note("the move never showed running within 60 s; nothing was stopped")
		return result
	if "stopped" not in output.stdout:
		result.verdict = "ERROR"
		result.note("the API was not stopped")
		return result
	run.wait_restart(before)
	status = run.status()
	rows = [run.api.get(f"/api/robot/commands/{command_id}").body for command_id in command_ids]
	codes = [((row.get("result") or {}).get("code") if isinstance(row, dict) else None) for row in rows]
	result.note(f"move results in order: {codes}")
	# The first move that did not succeed is the one the stop interrupted; the rest were queued.
	row_code = next((code for code in codes if code is not None), None)
	if row_code is None:
		result.verdict = "INCONCLUSIVE"
		result.note("every move finished before the worker stopped; nothing was interrupted mid-motion")
		return result
	homed = {axis: axis_homed(status, axis) for axis in TOOL_AXES}
	booted_crashed = status.get("is_crashed") is True and status.get("crash_reason") == SERVICE_RESTARTED_MID_MOTION
	result.expect(row_code == "service_restarted", "interrupted command failed with service_restarted", row_code)
	result.expect(booted_crashed, "boots crashed with the restart reason", status.get("crash_reason"))
	result.expect(set(TOOL_AXES) <= set(status.get("needs_home_axes") or []), "every tool axis needs home", status.get("needs_home_axes"))
	result.expect(all(v is False for v in homed.values() if v is not None), "no axis homed on boot (no auto-home)", homed)
	return result


def check_a7_kill(run: Run) -> CheckResult:
	return _a7(run, "a7_kill", graceful=False)


def check_a7_graceful(run: Run) -> CheckResult:
	return _a7(run, "a7_graceful", graceful=True)


def check_door_guard(run: Run) -> CheckResult:
	result = CheckResult("door_guard", "B2: IO door move/home refused with io_door_tool_not_retracted while the stage is extended, debug door route and per-motor door home")
	run.require_idle(result.name)
	idle = run.run_command({"command": "idle"})
	if not result.expect(idle["status"] == "succeeded", "gantry to IDLE_POSITION before extending the stage", idle["status"]):
		return result
	extend = run.api.post("/api/robot/debug/motors/stage/move", {"position_mm": run.args.stage_extend_mm}, timeout=60)
	if not result.expect(extend.status == 200, f"extend the stage to {run.args.stage_extend_mm} mm at IDLE_POSITION", str(extend)):
		return result
	try:
		for action in ("close", "open"):
			door = run.api.post("/api/robot/debug/door", query={"action": action}, timeout=60)
			result.expect(door.status == 409 and door.code == "io_door_tool_not_retracted", f"door {action} refused", str(door))
		home = run.api.post("/api/robot/debug/motors/door/home", timeout=60)
		result.expect(home.status == 409 and home.code == "io_door_tool_not_retracted", "per-motor door home refused", str(home))
		status = run.status()
		result.expect(status.get("is_crashed") is not True and not status.get("needs_home"), "refusal left no crash and no needs-home", {k: status.get(k) for k in ("is_crashed", "needs_home_axes")})
	finally:
		retract = run.api.post("/api/robot/debug/motors/stage/move", {"position_mm": 0.0}, timeout=60)
		result.expect(retract.status == 200, "retract the stage", str(retract))
	door_home = run.api.post("/api/robot/debug/door", query={"action": "home"}, timeout=90)
	result.expect(door_home.status == 200, "door home allowed once retracted", str(door_home))
	return result


def check_latched_alarm(run: Run) -> CheckResult:
	result = CheckResult("latched_alarm", "B5: the calibration IO box test refuses on a latched alarm and moves nothing")
	status = run.require_idle(result.name)
	positions = {axis: axis_position(status, axis) for axis in TOOL_AXES}
	crash = run.api.post("/api/robot/debug/motors/x_axis/crash")
	result.expect(crash.status == 200, "latch a simulated x_axis fault", str(crash))
	response = run.api.post("/api/calibration/iobox/test", query={"with_gripper": False}, timeout=60)
	result.expect(response.status == 409, "IO box test refused with 409", str(response))
	after = run.status()
	moved = {axis: (positions[axis], axis_position(after, axis)) for axis in TOOL_AXES}
	result.expect(all(a is None or b is None or abs(a - b) < 0.5 for a, b in moved.values()), "no axis moved", moved)
	result.expect(after.get("robot_status", {}).get("io_door_open") is not True, "IO door not opened", after.get("robot_status", {}).get("io_door_open"))
	if response.code == "motor_alarm_latched":
		return result
	if response.code == "home_required_calibration":
		result.diverges(
			"an injected crash also marks the axis needs-home, and /iobox/test runs _ensure_ready (409 "
			"home_required_calibration) before _refuse_latched_alarms; no API-only state has a faulted motor "
			"without needs-home, so motor_alarm_latched needs a real drive alarm"
		)
		return result
	result.expect(False, "refusal code", response.code)
	return result


def check_tray_reset(run: Run) -> CheckResult:
	result = CheckResult("tray_reset", "D3a/Phase 5: Recover and Initialize refuse with tray_on_tool while the tool may hold a tray, fingers untouched")
	run.require_idle(result.name)
	_, robot = run.read_robot_section()
	detection = ((robot.get("tool") or {}).get("gripper") or {}).get("object_detection_enabled", True)
	grip = run.api.post("/api/robot/gripper", query={"state": "grip"}, timeout=30)
	run.gripped = grip.status == 200
	result.expect(grip.status == 200, "empty grip", str(grip))
	crash = run.api.post("/api/robot/debug/motors/x_axis/crash")
	result.expect(crash.status == 200, "inject x_axis crash", str(crash))
	commands = [{"command": "recover", "axes": ["x_axis"]}, {"command": "initialize"}] if not detection else [{"command": "recover", "axes": ["x_axis"]}]
	detection_refused = False
	for command in commands:
		response = run.submit(command)
		if response.status == 200:
			done = run.wait_command(response.body["command_id"])
			outcome = {"at": "command", "status": done["status"], "code": (done.get("result") or {}).get("code")}
		else:
			outcome = {"at": "admission", "status": response.status, "code": response.code}
		if not detection:
			result.expect(outcome["code"] == "tray_on_tool", f"{command['command']} refused with tray_on_tool (detection off: the last grip command decides)", outcome)
		else:
			result.note(f"{command['command']} with detection on: {outcome}")
			detection_refused = outcome["code"] == "tray_on_tool"
	if not detection:
		status = run.status()
		result.expect(status.get("is_crashed") is True and "x_axis" in (status.get("needs_home_axes") or []), "crash and needs-home unchanged by the refusals", {k: status.get(k) for k in ("is_crashed", "needs_home_axes")})
	elif not detection_refused:
		result.diverges(
			"object_detection_enabled is on: the empty grip read no object, so Servo.holding cleared on the "
			"post-grip refresh and Recover ran; the tray_on_tool refusal needs a real tray (or detection off)"
		)
	return result


def check_rail_continuity(run: Run) -> CheckResult:
	result = CheckResult("rail_continuity", "Phase 3.1: position_continuity enforce after a power-rail cut while idle")
	rail = run.args.power_rail
	if not rail:
		result.verdict = "SKIPPED"
		result.note("no --power-rail given")
		return result
	run.require_idle(result.name)
	rails = run.api.get("/api/robot/debug/power").body.get("rails", [])
	spec = next((r for r in rails if r.get("rail") == rail), None)
	if spec is None:
		result.verdict = "ERROR"
		result.note(f"rail {rail} not on this board: {[r.get('rail') for r in rails]}")
		return result
	result.note(f"rail {rail} feeds {spec.get('supplies')!r}, axes {spec.get('axes')}, gripper {spec.get('gripper')}")
	cycle = run.api.post(f"/api/robot/debug/power/{rail}/cycle", timeout=120)
	result.expect(cycle.status == 200, "power cycle the rail", str(cycle))
	axes = (cycle.body or {}).get("axes_needing_home", []) if isinstance(cycle.body, dict) else []
	status = run.status()
	result.expect(set(axes) <= set(status.get("needs_home_axes") or []), "cut axes need home", status.get("needs_home_axes"))
	result.expect(all(axis_homed(status, a) is not True for a in axes), "cut axes report unhomed", {a: axis_homed(status, a) for a in axes})
	result.diverges(
		"POST /debug/power/{rail}/cycle marks the cut axes unhomed (_is_homed=False, _cur_pos=None) before the cut, "
		"and _check_position_continuity skips unhomed axes, so axis_moved_unexpectedly cannot fire through this "
		"route. The debug move does not consult needs-home or the unhomed flag, so a move now would run on the "
		"re-zeroed encoder; the script does not send it. Staging the guard needs a cut the OS does not know about."
	)
	if axes:
		done = run.run_command({"command": "home", "axes": axes})
		result.expect(done["status"] == "succeeded", "home the cut axes", done["status"])
	after = run.status()
	if "x_axis" in TOOL_AXES and axis_homed(after, "x_axis"):
		x0 = axis_position(after, "x_axis") or 0.0
		jog = run.api.post("/api/robot/debug/motors/x_axis/move", {"position_mm": x0 + run.args.jog_mm}, timeout=60)
		back = run.api.post("/api/robot/debug/motors/x_axis/move", {"position_mm": x0}, timeout=60)
		result.expect(jog.status == 200 and back.status == 200, "no false trip on normal x moves under enforce", f"{jog} / {back}")
	return result


MOTION = {
	"crash_queue": "gantry move to the IDLE/SCAN point farther in Y, Y crash injected mid-move, reset homes Y",
	"a1_io_transfer": "calibration IO box test (door opens, tool extends into the box, Y lifts), Y crash injected in the lift, full home",
	"crashed_motion": "Y crash injected idle; X jogs --jog-mm and back with allow_crashed; door home; Y motor home",
	"a7_kill": "gantry move, API container SIGKILLed mid-move and restarted; boots crashed; full home",
	"a7_graceful": "gantry move, API stopped with compose stop mid-move and restarted; boot may auto-home; reset",
	"door_guard": "gantry to IDLE_POSITION, stage extends --stage-extend-mm there, refused door moves, stage retracts, door home",
	"latched_alarm": "X crash injected idle; IO box test must refuse before moving; X home",
	"tray_reset": "empty gripper grip, X crash injected, Recover/Initialize sent (detection on: Recover runs: release, withdraw, home X)",
	"rail_continuity": "power rail cut and restored, cut axes homed, X jogs --jog-mm and back under position_continuity=enforce",
}

CHECKS: dict[str, Callable[[Run], CheckResult]] = {
	"crash_queue": check_crash_queue,
	"a1_io_transfer": check_a1_io_transfer,
	"crashed_motion": check_crashed_motion,
	"a7_kill": check_a7_kill,
	"a7_graceful": check_a7_graceful,
	"door_guard": check_door_guard,
	"latched_alarm": check_latched_alarm,
	"tray_reset": check_tray_reset,
	"rail_continuity": check_rail_continuity,
}


# --- phases ---------------------------------------------------------------------------------------


def preflight(run: Run, facts: dict) -> dict:
	"""Read-only: mode, sha, readiness, collected into `facts`. Raises Abort when the run must not
	start: at once on a non-development API, otherwise after every fact is read."""
	args = run.args
	if not args.expected_sha:
		raise Abort("--expected-sha is required")
	health = run.api.get("/api/health")
	facts["health"] = health.body
	mode = health.body.get("mode") if isinstance(health.body, dict) else None
	if mode != "development":
		raise Abort(f"API mode is {mode!r}; guard checks run only in development mode")
	info = run.api.get("/api/system/info").body
	facts["system_info"] = info
	if args.device and isinstance(info, dict):
		alias = info.get("device_alias")
		if alias and alias != args.device and not (info.get("device_id") or "").startswith(args.device):
			raise Abort(f"the API answers as {alias!r}, not {args.device!r}")
	if run.remote.available:
		device_mode = run.remote.out(f"cat {DEVICE_REPO}/openshelf_hardware/data/.mode")
		head = run.remote.out(f"git -C {DEVICE_REPO} rev-parse HEAD")
		dirty = run.remote.out(f"git -C {DEVICE_REPO} status --porcelain --untracked-files=no | head -5")
		facts.update(device_mode=device_mode, checkout_head=head, checkout_dirty=dirty)
		facts["api_container"] = run.remote.api_container()
		facts["container_started_at"] = run.remote.container_started_at()
		sample = run.remote.run(f"docker logs --tail 3000 {facts['api_container']} 2>&1 | grep -E {shlex.quote(LOG_PATTERN)} | tail -1").stdout.strip()
		record = parse_log_line(sample)
		facts["log_sample"] = {k: record.get(k) for k in ("message", "motor_id", "loop_period_ms", "levelname")} if record else f"none parsed from {sample[:120]!r}"
		if device_mode != "development":
			raise Abort(f"device .mode is {device_mode!r}")
		running = head
	else:
		running = info.get("release_sha") if isinstance(info, dict) else None
		facts["note"] = "no remote helper: sha from release_sha, which dev checkouts may not update"
	facts["running_sha"] = running
	status = run.api.status()
	facts["idle_problems"] = idle_state_problems(status, run.scale_g(), run.cycle_state())
	if status is not None:
		facts["carry_guard_status"] = (status.get("robot_status") or {}).get("carry_guard")
	if facts.get("checkout_dirty"):
		raise Abort(f"device checkout has local changes: {facts['checkout_dirty']}")
	if not sha_matches(running, args.expected_sha):
		raise ShaMismatch(f"device runs {running!r}, expected {args.expected_sha!r} (--deploy runs sync:dev)")
	return facts


def deploy(run: Run) -> None:
	print("== deploy: sync:dev ==")
	before = run.remote.out(f"git -C {DEVICE_REPO} rev-parse HEAD")
	result = subprocess.run([run.remote.path, run.remote.device, "-c", "sync:dev"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
	print("  " + result.stdout.strip().replace("\n", "\n  "))
	deadline = time.monotonic() + 900
	while time.monotonic() < deadline:
		time.sleep(10)
		try:
			head = run.remote.out(f"git -C {DEVICE_REPO} rev-parse HEAD")
		except Abort:
			continue
		if head == before:
			continue
		if not sha_matches(head, run.args.expected_sha):
			raise Abort(f"sync:dev moved the device to {head}, not {run.args.expected_sha} (main moved on? pass the new sha)")
		if run.api.alive():
			run.wait_ready()
			return
	raise Abort("sync:dev did not change the device checkout within 15 minutes")


def fault_phase(run: Run, checks: list[str]) -> None:
	print("\n== fault-injection checks ==")
	for name in checks:
		print(f"\n-- {name}")
		if name == "rail_continuity" and run.args.power_rail:
			run.save_original_config()
			run.put_robot_section(with_invariant_modes(run.original_robot or {}, {"position_continuity": "enforce"}, None), "position_continuity=enforce")
		try:
			result = CHECKS[name](run)
		except Abort:
			raise
		except Exception as exc:  # a check bug must not skip the restore
			result = CheckResult(name, "", "ERROR", notes=[f"{type(exc).__name__}: {exc}"])
			print(f"    ERROR {type(exc).__name__}: {exc}")
		run.results.append(result)
		if name == "rail_continuity" and run.config_changed and run.original_robot is not None:
			run.put_robot_section(run.original_robot, "back to the original after rail_continuity")
		problems = run.reset_robot(name)
		if problems:
			raise Abort(f"after {name}: " + "; ".join(problems))


def shadow_phase(run: Run) -> dict:
	print("\n== shadow data collection ==")
	run.save_original_config()
	_, robot = run.read_robot_section()
	detection = ((robot.get("tool") or {}).get("gripper") or {}).get("object_detection_enabled", True)
	run.put_robot_section(
		with_invariant_modes(run.original_robot or {}, {k: "shadow" for k in INVARIANT_KEYS}, "shadow" if detection else None),
		"every motion invariant and the carry guard in shadow",
	)
	status = run.require_idle("the cycle test")
	carry_status = (status.get("robot_status") or {}).get("carry_guard")
	first_line = len(run.log_tap.lines()) if run.log_tap else 0
	config: dict[str, Any] = {"mode": run.args.cycle_mode, "loop": run.args.cycle_loops}
	if run.args.cycle_target:
		config["target"] = run.args.cycle_target
	response = run.api.post("/api/calibration/cycle-test", config)
	if response.status != 200:
		raise Abort(f"cycle test refused: {response} {response.body}")
	print(f"  cycle test started: {config}")
	snapshot: dict = response.body
	try:
		while snapshot.get("state") not in ("completed", "failed", "cancelled", "idle"):
			time.sleep(10)
			polled = run.api.get("/api/calibration/cycle-test")
			if polled.status != 200 or not isinstance(polled.body, dict):
				print(f"  cycle test poll failed ({polled}); retrying")
				continue
			snapshot = polled.body
			print(f"  loop {snapshot.get('loop')} cycles {snapshot.get('cycles')} failures {snapshot.get('failures')} current {snapshot.get('current')}")
	except KeyboardInterrupt:
		run.api.post("/api/calibration/cycle-test/abort")
		raise
	(run.out / "cycle-test.json").write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
	time.sleep(5)  # let the log tap catch the tail
	summary = summarize_logs(run.log_tap.lines()[first_line:] if run.log_tap else [])
	if run.log_tap is None:
		summary["note"] = "no remote helper: no logs collected"
	summary["cycle_test"] = {k: snapshot.get(k) for k in ("state", "loops_passed", "cycles", "failures", "cycle_avg_s", "code", "error")}
	summary["carry_guard"] = "shadow" if detection else "unavailable (object_detection_enabled is off)"
	moves = sum(v.get("n", 0) for v in summary["motor_loop_period_ms"].values())
	invalid = []
	if moves == 0:
		invalid.append("no 'Motion complete' records: the log tap collected nothing (LOG_LEVEL above INFO, docker logs empty or the tap failed)")
	if detection and carry_status != "shadow":
		invalid.append(f"status reported carry_guard {carry_status!r} after the restart, not 'shadow'")
	if detection and (snapshot.get("cycles") or 0) > 0 and summary["grip_watch_carry"]["n"] == 0:
		invalid.append("no grip_watch_carry lines although cycles ran")
	summary["valid"] = not invalid
	summary["invalid_reasons"] = invalid
	if invalid:
		summary["suggestions"] = ["SHADOW DATA INVALID: " + "; ".join(invalid)]
	(run.out / "shadow-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
	return summary


def print_plan(args: argparse.Namespace, checks: list[str]) -> None:
	print("\n== plan (nothing below has run) ==")
	print(f"  device {args.device}, expected os sha {args.expected_sha}, output {args.output}")
	if args.deploy:
		print("  deploy: remote -c sync:dev, wait for the sha (the API reloads and homes)")
	if args.phase in ("faults", "all"):
		if "rail_continuity" in checks and args.power_rail:
			print("  config: position_continuity=enforce (save restarts the API, boot homes)")
		for name in checks:
			print(f"  check {name}: {MOTION[name]}; then reset (release, home what needs it)")
	if args.phase in ("shadow", "all"):
		print(f"  config: every motion invariant + carry guard -> shadow (restart, boot home)")
		print(f"  cycle test: mode {args.cycle_mode}, loops {args.cycle_loops}, target {args.cycle_target or 'all enabled cells'}")
		print("  pull logs (streamed during the run), summarize would-trips, carry read latency, IO box settle, loop period")
	print("  restore: original robot config section (restart, boot home), final reset")


def main(argv: Optional[list[str]] = None) -> int:
	args = parse_args(argv)
	out = Path(args.output).expanduser()
	out.mkdir(parents=True, exist_ok=True)
	forward: Optional[subprocess.Popen] = None
	remote = Remote(args.remote, args.device)
	api_url = args.api_url
	if api_url is None:
		if not remote.available:
			print("error: --remote is required unless --api-url is given", file=sys.stderr)
			return 2
		if _port_open(args.local_port):
			print(f"error: localhost:{args.local_port} is already in use; pick --local-port", file=sys.stderr)
			return 2
		forward = remote.spawn(["-f", f"{args.local_port}:8000"], subprocess.DEVNULL)
		api_url = f"http://127.0.0.1:{args.local_port}"
		for _ in range(30):
			if _port_open(args.local_port):
				break
			time.sleep(1)
	api = Api(api_url, args.token)
	run = Run(args, api, remote, out)
	report: dict[str, Any] = {"device": args.device, "started_at": datetime.now(timezone.utc).isoformat(), "api_url": api_url}
	exit_code = 0
	remote_stop: Optional[RemoteStop] = None
	try:
		if args.restore_only:
			if args.confirm_motion != args.device:
				print("error: --restore-only saves config (API restart, boot home) and homes; add --confirm-motion <device>", file=sys.stderr)
				return 2
			mode = (api.get("/api/health").body or {}).get("mode")
			if mode != "development":
				raise Abort(f"API mode is {mode!r}; refusing")
			saved = Path(args.restore_only).expanduser() / "original-robot-config.json"
			run.original_robot = json.loads(saved.read_text(encoding="utf-8"))
			(out / "original-robot-config.json").write_text(saved.read_text(encoding="utf-8"), encoding="utf-8")
			run.config_changed = True
			run.finish()
			return 1 if run.restore_problems else 0
		checks = [c.strip() for c in args.checks.split(",") if c.strip()] if args.checks else [c for c in FAULT_CHECKS if c != "rail_continuity" or args.power_rail]
		unknown = [c for c in checks if c not in CHECKS]
		if unknown:
			print(f"error: unknown checks {unknown}; known: {', '.join(CHECKS)}", file=sys.stderr)
			return 2
		print("== preflight (read-only) ==")
		facts: dict[str, Any] = {}
		report["preflight"] = facts
		try:
			preflight(run, facts)
		except ShaMismatch:
			if not (args.deploy and args.confirm_motion == args.device):
				raise
			deploy(run)
			facts.clear()
			preflight(run, facts)
		finally:
			for key, value in facts.items():
				print(f"  {key}: {value}")
		print_plan(args, checks)
		if args.confirm_motion != args.device:
			print("\nDry run: pass --confirm-motion <device> (with someone at the machine) to run the plan.")
			return 0
		if facts["idle_problems"]:
			raise Abort("machine not idle: " + "; ".join(facts["idle_problems"]))
		if args.no_remote_stop:
			print("\nWARNING: running without the remote stop (--no-remote-stop)")
		else:
			remote_stop = RemoteStop(api_url, args.token)
			try:
				remote_stop.start()
			except OSError as exc:
				remote_stop = None
				raise Abort(f"remote stop unavailable ({exc}); the device needs /api/robot/remote-stop/ws, or pass --no-remote-stop") from exc
			api.remote_stop = remote_stop
		remote_stopped = False
		if remote.available:
			run.log_tap = LogTap(remote, out / "api-log.jsonl")
			run.log_tap.start()
		try:
			if args.phase in ("faults", "all"):
				fault_phase(run, checks)
			if args.phase in ("shadow", "all"):
				report["shadow"] = shadow_phase(run)
		except Abort as exc:
			report["aborted"] = str(exc)
			print(f"\nABORTED: {exc}")
			exit_code = 1
		except RemoteStopped as exc:
			remote_stopped = True
			report["aborted"] = str(exc)
			exit_code = 1
		except KeyboardInterrupt:
			report["aborted"] = "interrupted"
			print("\nINTERRUPTED")
			exit_code = 1
		except Exception as exc:
			report["aborted"] = f"{type(exc).__name__}: {exc}"
			print(f"\nERROR: {type(exc).__name__}: {exc}")
			exit_code = 1
		finally:
			if not remote_stopped:
				try:
					run.finish()
				except RemoteStopped as exc:
					remote_stopped = True
					report["aborted"] = f"{exc} during the restore"
			if remote_stopped:
				run.restore_problems.append(
					f"REMOTE STOPPED: nothing restored or reset. A person checks the machine, then run "
					f"--restore-only {out} --confirm-motion {args.device}"
				)
				print("\n" + run.restore_problems[-1])
			if run.log_tap:
				run.log_tap.stop()
	except Exception as exc:
		report["aborted"] = f"{type(exc).__name__}: {exc}"
		print(f"\nABORTED: {exc}")
		exit_code = 1
	finally:
		if remote_stop is not None:
			remote_stop.close()
			report["remote_stop"] = {"stopped": remote_stop.stop_reason}
		if forward is not None:
			forward.terminate()
	report["checks"] = [r.__dict__ for r in run.results]
	report["restore_problems"] = run.restore_problems
	(out / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
	if run.results or "shadow" in report:
		print("\n== summary ==")
		for r in run.results:
			print(f"  {r.verdict:<12} {r.name:<16} {r.guards}")
			for n in r.notes:
				print(f"               {n}")
		if "shadow" in report:
			for line in report["shadow"]["suggestions"]:
				print(f"  shadow: {line}")
	print(f"\nreport: {out / 'report.json'}")
	if any(r.verdict in ("FAIL", "ERROR") for r in run.results) or run.restore_problems:
		exit_code = 1
	return exit_code


def _port_open(port: int) -> bool:
	with socket.socket() as s:
		s.settimeout(0.5)
		return s.connect_ex(("127.0.0.1", port)) == 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--device", required=True, help="Device alias or id prefix, as the remote helper takes it")
	parser.add_argument("--remote", default=os.environ.get("OPSHELF_REMOTE"), help="Path to provision/remote (env OPSHELF_REMOTE)")
	parser.add_argument("--api-url", default=None, help="Talk to this API instead of forwarding the device's port 8000")
	parser.add_argument("--local-port", type=int, default=18000, help="Local end of the port forward (not 8000)")
	parser.add_argument("--token", default=os.environ.get("OPSHELF_TOKEN"), help="Bearer token (env OPSHELF_TOKEN); development mode needs none")
	parser.add_argument("--expected-sha", default=None, help="os commit the device must run (prefix, at least 7 characters)")
	parser.add_argument("--deploy", action="store_true", help="On a sha mismatch run remote -c sync:dev and wait (needs --confirm-motion)")
	parser.add_argument("--confirm-motion", default=None, help="Repeat the device name to let the machine move; omitted, the run is a dry run")
	parser.add_argument("--phase", choices=("faults", "shadow", "all"), default="all")
	parser.add_argument("--checks", default=None, help=f"Comma-separated fault checks (default all but rail_continuity): {', '.join(FAULT_CHECKS)}")
	parser.add_argument("--power-rail", default=None, help="Rail for rail_continuity (see GET /api/robot/debug/power); on V24 boards pwr_out0 drops every tool drive")
	parser.add_argument("--stage-extend-mm", type=float, default=15.0, help="Stage extension for door_guard (over the retracted limit)")
	parser.add_argument("--jog-mm", type=float, default=10.0, help="X jog for crashed_motion and rail_continuity")
	parser.add_argument("--far-point", default=None, help="X,Y target for the moves in crash_queue and a7 (default IDLE/SCAN position farther in Y)")
	parser.add_argument("--a1-delay-s", type=float, default=0.3, help="Delay from the Y transfer log line to the injected crash")
	parser.add_argument("--cycle-mode", default="retrieve_store", choices=("retrieve_store", "store_retrieve", "store_only", "retrieve_only", "quick"))
	parser.add_argument("--cycle-loops", type=int, default=1, help="Cycle test loops over the target cells")
	parser.add_argument("--cycle-target", default=None, help="Cycle test target: SIDE, SHELF, SIDE:SHELF, ... (default every enabled cell)")
	parser.add_argument("--output", default=None, help="Run directory (report, saved config, logs); default guard-checks-<device>-<time>")
	parser.add_argument("--no-remote-stop", action="store_true", help="Run without the remote stop (devices without /api/robot/remote-stop/ws)")
	parser.add_argument("--restore-only", default=None, help="Restore the config saved in this run directory and reset the robot")
	args = parser.parse_args(argv)
	if args.cycle_loops < 1:
		parser.error("--cycle-loops must be at least 1 (the API reads 0 as run until aborted)")
	if args.output is None:
		args.output = f"guard-checks-{args.device}-{datetime.now().strftime('%Y%m%dT%H%M%S')}"
	return args


if __name__ == "__main__":
	sys.exit(main())
