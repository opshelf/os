import json
import os

from hardware.motion_log import MotionLog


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

