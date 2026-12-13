"""The durable latch that says a tray may be on the tool across restarts and power cuts."""

import json

import pytest
from openshelf_os_server.core import tray_latch


@pytest.fixture
def latch(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSHELF_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tray_latch, "_written", None)
    return tmp_path / "tray_on_tool.json"


def test_a_missing_latch_means_no_tray(latch):
    assert tray_latch.read() is False


def test_an_unreadable_latch_may_hide_a_tray(latch):
    latch.write_text("{not json")
    assert tray_latch.read() is True
    latch.write_text("[]")
    assert tray_latch.read() is True


def test_the_latch_round_trips_and_is_not_mode_suffixed(latch):
    (latch.parent / ".mode").write_text("development")
    assert tray_latch.read() is False
    tray_latch.write(True)
    assert json.loads(latch.read_text()) == {"may_hold_tray": True}
    assert tray_latch.read() is True
    tray_latch.write(False)
    assert tray_latch.read() is False


def test_a_failed_write_never_raises_and_is_retried(latch, monkeypatch):
    write = tray_latch.write_json_file_atomically

    def fail(_path, _data):
        raise OSError("read-only file system")

    monkeypatch.setattr(tray_latch, "write_json_file_atomically", fail)
    tray_latch.write(True)
    monkeypatch.setattr(tray_latch, "write_json_file_atomically", write)
    tray_latch.write(True)
    assert tray_latch.read() is True
