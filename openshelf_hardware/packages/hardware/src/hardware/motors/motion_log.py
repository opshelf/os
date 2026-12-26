"""Append-only JSONL log of drive telemetry that survives a hard power cut.

The flight recorder keeps its samples in RAM and writes them only on a software fault, so a
power cut loses them. Every record here goes to a writer thread that fsyncs at most
FSYNC_INTERVAL_S after it was queued, so a cut loses at most that much. One file per boot and
UTC hour (split into MAX_BYTES/16 parts) under data/motion_log; past MAX_BYTES the oldest files
go, earlier boots' first.

Off unless robot.telemetry.enabled: ENABLED is set once at startup, before the motors and the
gripper are built, and gates every telemetry-only drive read as well as the writes here.
write_line() is not gated: the API log reuses this writer for its persistent copy.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MOTION_LOG_DIR = Path(os.getenv("OPENSHELF_DATA_DIR", "data")) / "motion_log"
MAX_BYTES = 2 * 1024**3
FSYNC_INTERVAL_S = 0.25
QUEUE_MAX = 20000
ENABLED = False

_logger = logging.getLogger(__name__)


def _read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def _find_undervoltage_alarm() -> Path | None:
    # Pi 5 firmware exposes its 5 V under-voltage flag as the rpi_volt hwmon alarm.
    for hwmon in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            if (hwmon / "name").read_text().strip() == "rpi_volt":
                return hwmon / "in0_lcrit_alarm"
        except OSError:
            continue
    return None


class MotionLog:
    def __init__(
        self,
        directory: Path = MOTION_LOG_DIR,
        *,
        max_bytes: int = MAX_BYTES,
        prefix: str = "motion",
        fsync_interval_s: float = FSYNC_INTERVAL_S,
    ) -> None:
        self.directory = directory
        self.max_bytes = max_bytes
        self.prefix = prefix
        self.fsync_interval_s = fsync_interval_s
        self.boot_id = _read_boot_id()
        self.dropped = 0
        self._queue: queue.Queue[dict[str, Any] | str | None] = queue.Queue(QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._undervoltage_path = _find_undervoltage_alarm()

    def pi_undervoltage(self) -> bool | None:
        if self._undervoltage_path is None:
            return None
        try:
            return self._undervoltage_path.read_text().strip() != "0"
        except OSError:
            return None

    def write(self, kind: str, **fields: Any) -> None:
        if ENABLED is False:
            return
        record = {
            "t": datetime.now(UTC).isoformat(timespec="microseconds"),
            "mono": round(time.monotonic(), 4),
            "boot": self.boot_id,
            "kind": kind,
        }
        record.update(
            (key, value) for key, value in fields.items() if value is not None
        )
        self._put(record)

    def write_line(self, line: str) -> None:
        """Queue one already formatted line (no trailing newline)."""
        self._put(line)

    def _put(self, record: dict[str, Any] | str) -> None:
        if self._thread is None:
            with self._start_lock:
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._run, name="motion-log", daemon=True
                    )
                    self._thread.start()
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1

    def close(self, timeout: float = 2.0) -> None:
        thread = self._thread
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout)
        self._thread = None

    def _run(self) -> None:
        handle = None
        open_hour = None
        part = size = 0
        chunk = max(self.max_bytes // 16, 1)
        dirty = False
        last_sync = 0.0
        lost: int | None = None  # records failed in the current failure streak; None while healthy
        while True:
            try:
                record = self._queue.get(timeout=self.fsync_interval_s)
            except queue.Empty:
                record = {}
            flushed = False
            try:
                if record is None:
                    if handle is not None:
                        handle.flush()
                        os.fsync(handle.fileno())
                        handle.close()
                    return
                if record:
                    stamp = (
                        record["t"]
                        if isinstance(record, dict)
                        else datetime.now(UTC).isoformat()
                    )
                    data = (
                        record
                        if isinstance(record, str)
                        else json.dumps(record, default=str, separators=(",", ":"))
                    ) + "\n"
                    wrote = len(data.encode())
                    hour = stamp[:13].replace("-", "")
                    # Parts of one hour keep every file under a chunk, so the open file cannot
                    # outgrow the cap between hourly rotations (a log storm).
                    if hour != open_hour or (size and size + wrote > chunk):
                        if handle is not None:
                            handle.flush()
                            os.fsync(handle.fileno())
                            handle.close()
                            handle = None
                        part = part + 1 if hour == open_hour else 0
                        self.directory.mkdir(parents=True, exist_ok=True)
                        while True:
                            name = f"{self.prefix}-{hour}{f'.{part}' if part else ''}-{self.boot_id[:8]}.jsonl"
                            try:
                                size = (self.directory / name).stat().st_size
                            except FileNotFoundError:
                                size = 0
                            if size == 0 or size + wrote <= chunk:
                                break
                            part += 1  # a restart in this hour resumes at the first part with room
                        # Held open across records and closed at rotation, so no context manager.
                        handle = open(self.directory / name, "a", encoding="utf-8")  # noqa: SIM115
                        open_hour = hour
                        self._prune(keep=name)
                    handle.write(data)
                    size += wrote
                    dirty = True
                    # Hand each batch to the kernel at once, so a crashed or killed process
                    # loses nothing; only a power cut is bounded by the fsync interval.
                    if self._queue.empty():
                        handle.flush()
                        flushed = True
                now = time.monotonic()
                if (
                    dirty
                    and handle is not None
                    and (not record or now - last_sync >= self.fsync_interval_s)
                ):
                    handle.flush()
                    os.fsync(handle.fileno())
                    last_sync = now
                    dirty = False
                    flushed = True
                if flushed and lost is not None:
                    _logger.info("Motion log write recovered", extra={"lost": lost})
                    lost = None
            except Exception:
                # Warn once per streak: the API log feeds this writer, so a full or unwritable
                # disk would otherwise print a traceback every second and flush the docker tail.
                if lost is None:
                    _logger.warning("Motion log write failed", exc_info=True)
                    lost = 0
                if record:
                    lost += 1
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()
                handle = None
                open_hour = None
                dirty = False
                time.sleep(1.0)

    def _prune(self, keep: str) -> None:
        # Wall time is wrong until chrony steps it (no RTC battery), so order by mtime, and spend
        # earlier boots before this one's: a file named for the boot-time clock would otherwise
        # sort oldest. One long boot still stays under the cap; only the open file is never deleted.
        files = []
        for path in self.directory.glob(f"{self.prefix}-*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _, size, _ in files)
        current_boot = f"-{self.boot_id[:8]}.jsonl"
        files.sort(key=lambda f: (f[2].name.endswith(current_boot), f[0]))
        for _, size, path in files:
            if total <= self.max_bytes:
                break
            if path.name == keep:
                continue
            try:
                path.unlink()
                total -= size
            except OSError:
                continue


MOTION_LOG = MotionLog()
