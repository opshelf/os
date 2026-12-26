import json
import logging
import os
import time
from types import SimpleNamespace

from hardware.motors import motion_log
from hardware.motors.motion_log import MotionLog


def _records(directory):
    return [
        json.loads(line)
        for path in sorted(directory.glob("motion-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


def test_records_reach_disk_with_boot_and_kind(tmp_path):
    log = MotionLog(tmp_path)
    log.write("sample", motor_id=2, following_error_mm=0.4, bus_voltage_v=None)
    log.write("probe", motor_id=5)
    log.close()

    records = _records(tmp_path)
    assert [r["kind"] for r in records] == ["sample", "probe"]
    assert records[0]["motor_id"] == 2 and records[0]["following_error_mm"] == 0.4
    assert "bus_voltage_v" not in records[0]
    assert all(r["boot"] == log.boot_id and "mono" in r for r in records)


def test_prune_keeps_this_boot_and_drops_the_oldest_other_boot(tmp_path):
    log = MotionLog(tmp_path, max_bytes=1500)
    old = tmp_path / "motion-2026041319-deadbeef.jsonl"
    newer = tmp_path / "motion-2026121119-deadbeef.jsonl"
    current = tmp_path / f"motion-2026041320-{log.boot_id[:8]}.jsonl"
    for index, path in enumerate((old, newer, current)):
        path.write_text("x" * 1000)
        os.utime(path, (1000 + index, 1000 + index))
    log.write("sample", motor_id=2)
    log.close()

    assert not old.exists()
    assert current.exists()


def test_prune_caps_one_long_boot_and_keeps_the_open_file(tmp_path):
    log = MotionLog(tmp_path, max_bytes=2500)
    earlier = [
        tmp_path / f"motion-20260413{hour:02d}-{log.boot_id[:8]}.jsonl"
        for hour in range(10, 15)
    ]
    for index, path in enumerate(earlier):
        path.write_text("x" * 1000)
        os.utime(path, (1000 + index, 1000 + index))
    log.write("sample", motor_id=2)
    log.close()

    files = list(tmp_path.glob("motion-*.jsonl"))
    assert sum(path.stat().st_size for path in files) <= log.max_bytes
    opened = [path for path in files if path not in earlier]
    assert len(opened) == 1
    assert json.loads(opened[0].read_text())["kind"] == "sample"
    assert [path.exists() for path in earlier] == [False, False, False, True, True]


def test_formatted_lines_land_under_their_own_prefix(tmp_path):
    # The API log shares this writer: its files must not count against, or prune, motion files.
    motion = tmp_path / "motion-2026041319-deadbeef.jsonl"
    motion.write_text("x" * 1000)
    log = MotionLog(tmp_path, max_bytes=100, prefix="api")
    log.write_line('{"message": "Motor move started"}')
    log.close()

    (written,) = tmp_path.glob("api-*.jsonl")
    assert written.read_text() == '{"message": "Motor move started"}\n'
    assert written.name.endswith(f"-{log.boot_id[:8]}.jsonl")
    assert motion.exists()


def test_a_log_storm_within_one_hour_stays_under_the_cap(tmp_path):
    # One hourly file would grow without bound; parts of a chunk each let prune keep the cap.
    log = MotionLog(tmp_path, max_bytes=1600, prefix="api")
    chunk = log.max_bytes // 16
    lines = [f"line {index:04d} " + "x" * 30 for index in range(400)]
    for line in lines:
        log.write_line(line)
    log.close()

    files = sorted(tmp_path.glob("api-*.jsonl"))
    assert len(files) > 1
    assert sum(path.stat().st_size for path in files) <= log.max_bytes + chunk
    assert max(path.stat().st_size for path in files) <= chunk
    kept = "".join(path.read_text() for path in sorted(files, key=lambda p: p.stat().st_mtime_ns))
    assert kept.splitlines()[-1] == lines[-1]


def test_a_restart_in_the_same_hour_resumes_the_latest_part(tmp_path):
    first = MotionLog(tmp_path, max_bytes=1600, prefix="api")
    for index in range(10):
        first.write_line(f"first {index} " + "x" * 30)
    first.close()
    before = {path.name: path.stat().st_size for path in tmp_path.glob("api-*.jsonl")}

    second = MotionLog(tmp_path, max_bytes=1600, prefix="api")
    second.write_line("second")
    second.close()
    after = {path.name: path.stat().st_size for path in tmp_path.glob("api-*.jsonl")}

    assert len(before) > 1
    (grown,) = [name for name in after if after[name] != before.get(name)]
    assert before.get(grown, 0) + len("second\n") == after[grown]
    assert all(size <= 100 for size in after.values())


class _FlakyDisk:
    """Makes fsync fail on demand and skips the writer's 1 s back-off, counting each failure."""

    def __init__(self, monkeypatch):
        self.failing = False
        self.failures = 0
        monkeypatch.setattr(motion_log, "os", SimpleNamespace(fsync=self._fsync))
        monkeypatch.setattr(
            motion_log,
            "time",
            SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None),
        )

    def _fsync(self, _fd):
        if self.failing:
            self.failures += 1
            raise OSError(28, "No space left on device")

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            assert time.monotonic() < deadline
            time.sleep(0.005)


def _messages(caplog, text):
    return [r for r in caplog.records if r.getMessage() == text]


def test_a_failing_disk_warns_once_per_streak(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="hardware.motors.motion_log")
    disk = _FlakyDisk(monkeypatch)
    disk.failing = True
    log = MotionLog(tmp_path, fsync_interval_s=0)
    for index in range(3):
        log.write_line(f"line {index}")
    disk.wait(lambda: disk.failures == 3)
    log.close()

    assert len(_messages(caplog, "Motion log write failed")) == 1


def test_a_new_failure_after_recovery_warns_again(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="hardware.motors.motion_log")
    disk = _FlakyDisk(monkeypatch)
    disk.failing = True
    log = MotionLog(tmp_path, fsync_interval_s=0)
    log.write_line("first")
    log.write_line("second")
    disk.wait(lambda: disk.failures == 2)

    disk.failing = False
    log.write_line("healthy")
    disk.wait(lambda: _messages(caplog, "Motion log write recovered"))
    assert _messages(caplog, "Motion log write recovered")[0].lost == 2

    disk.failing = True
    log.write_line("again")
    disk.wait(lambda: disk.failures == 3)
    log.close()

    assert len(_messages(caplog, "Motion log write failed")) == 2
