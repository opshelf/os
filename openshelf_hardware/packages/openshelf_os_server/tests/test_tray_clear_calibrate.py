"""Calibration must not replace a working edge with one its own frames contradict: a hand or tray
in some of the nine frames gives medians that fit none of them."""

from types import SimpleNamespace

import numpy as np
import pytest

from openshelf_os.config.models import TrayClearCheck
from openshelf_os_server.core import tray_clear

HEIGHT, WIDTH = 576, 704


def empty_tool() -> np.ndarray:
    rng = np.random.default_rng(3)
    frame = np.full((HEIGHT, WIDTH), 30.0)
    frame[int(0.86 * HEIGHT) :, :] = 150.0
    return np.clip(frame + rng.normal(0, 4, frame.shape), 0, 255).astype(np.uint8)


def tray_over_edge() -> np.ndarray:
    frame = empty_tool()
    frame[int(0.55 * HEIGHT) : int(0.93 * HEIGHT), :] = 70
    return frame


@pytest.fixture
def camera(monkeypatch):
    saved = []
    state = SimpleNamespace(frames=[], cfg=TrayClearCheck(), saved=saved)

    async def grab(after, cfg):
        if not state.frames:
            return None
        return SimpleNamespace(gray=state.frames.pop(0), arrival=after, decode_ms=1.0, access_units=1)

    def update(apply):
        draft = SimpleNamespace(robot=SimpleNamespace(tool=SimpleNamespace(tray_clear_check=SimpleNamespace())))
        apply(draft)
        saved.append(vars(draft.robot.tool.tray_clear_check))
        state.cfg = state.cfg.model_copy(update=saved[-1])

    monkeypatch.setattr(tray_clear, "grab", grab)
    monkeypatch.setattr(tray_clear, "check_config", lambda: state.cfg)
    monkeypatch.setattr(tray_clear, "update_root_config", update)
    monkeypatch.setattr(tray_clear, "_record", lambda *args: None)
    return state


@pytest.mark.asyncio
async def test_frames_that_disagree_leave_the_stored_calibration_alone(camera):
    camera.frames = [empty_tool() for _ in range(5)] + [tray_over_edge() for _ in range(4)]

    result = await tray_clear.calibrate(spacing_s=0)

    assert result["calibrated"] is False
    assert result["reason"] == "frames_disagree"
    assert camera.saved == []


@pytest.mark.asyncio
async def test_agreeing_empty_tool_frames_are_saved(camera):
    camera.frames = [empty_tool() for _ in range(9)]

    result = await tray_clear.calibrate(spacing_s=0)

    assert result["calibrated"] is True
    assert set(result["verdicts"]) == {"clear"}
    assert len(camera.saved) == 1
