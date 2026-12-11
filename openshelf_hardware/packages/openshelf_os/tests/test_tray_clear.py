"""The tool camera's post-place check must see a tray resting on the platform, wherever its end
lands, and must pass the empty tool under changed light."""

import numpy as np
import pytest

from openshelf_os import tray_clear
from openshelf_os.config.models import TrayClearCheck

HEIGHT, WIDTH = 576, 704


def empty_tool_frame() -> np.ndarray:
    rng = np.random.default_rng(1)
    frame = np.full((HEIGHT, WIDTH), 30.0)
    columns = np.arange(WIDTH)
    # The lens bends the platform edge: lower at the sides than in the middle.
    edge = (0.855 * HEIGHT + 12 * ((columns - WIDTH / 2) / (WIDTH / 2)) ** 2).astype(
        int
    )
    for x in columns:
        frame[edge[x] :, x] = 150.0
    return np.clip(frame + rng.normal(0, 4, frame.shape), 0, 255).astype(np.uint8)


def with_tray(frame: np.ndarray, x0: float, x1: float, end_y: float) -> np.ndarray:
    """A dark, striped tray face (layer lines) over the frame from the shelf down to end_y."""
    out = frame.copy()
    rows = np.arange(int(0.55 * HEIGHT), int(end_y * HEIGHT))
    face = 60 + 15 * ((rows // 3) % 2)
    out[rows[0] : rows[-1] + 1, int(x0 * WIDTH) : int(x1 * WIDTH)] = face[:, None]
    return out


@pytest.fixture
def calibrated():
    frame = empty_tool_frame()
    rows, contrast = tray_clear.calibrate([frame], TrayClearCheck())
    return frame, TrayClearCheck(edge_rows=rows, edge_contrast=contrast)


@pytest.mark.parametrize("light", [1.0, 0.45, 1.6])
def test_empty_tool_passes_in_dim_and_bright_light(calibrated, light):
    frame, cfg = calibrated
    lit = np.clip(frame * light, 0, 255).astype(np.uint8)
    assert tray_clear.score(lit, cfg).verdict == "clear"


@pytest.mark.parametrize(
    ("x0", "x1", "end_y"),
    [
        # The whole tray, its end just past the edge: its own step sits lower.
        (0.20, 0.80, 0.87),
        (0.20, 0.80, 0.95),  # pulled far onto the platform
        (0.62, 0.80, 0.90),  # one side caught
        (0.48, 0.58, 0.90),  # a narrow corner
    ],
)
def test_tray_on_the_platform_blocks(calibrated, x0, x1, end_y):
    frame, cfg = calibrated
    assert tray_clear.score(with_tray(frame, x0, x1, end_y), cfg).verdict == "blocked"


def test_blind_or_uncalibrated_camera_is_unknown_not_clear(calibrated):
    frame, cfg = calibrated
    assert tray_clear.score(np.zeros_like(frame), cfg).verdict == "unknown"
    assert tray_clear.score(frame, TrayClearCheck()).verdict == "unknown"


def test_confirm_delay_must_be_positive():
    with pytest.raises(ValueError):
        TrayClearCheck(confirm_delay_s=0)
