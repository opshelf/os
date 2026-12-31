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


def shelf_frame(lip_y: float = 0.69, seed: int = 2) -> np.ndarray:
    """A post-place view: trays standing on the shelf, the shelf's bright front lip, its dark front
    below and the platform edge at the bottom."""
    frame = empty_tool_frame().astype(np.float64)
    rng = np.random.default_rng(seed)
    lip = int(lip_y * HEIGHT)
    frame[int(0.15 * HEIGHT) : lip - 4, :] = 40.0
    for x0 in (0.05, 0.36, 0.67):
        a, b = int(x0 * WIDTH), int((x0 + 0.28) * WIDTH)
        frame[int(0.20 * HEIGHT) : lip - 4, a:b] = 115.0
    frame[lip - 4 : lip + 5, :] = 175.0
    frame[lip + 5 : int(0.80 * HEIGHT), :] = 30.0
    return np.clip(frame + rng.normal(0, 4, frame.shape), 0, 255).astype(np.uint8)


@pytest.fixture
def shelf():
    frames = [shelf_frame(seed=s) for s in range(9)]
    cfg = TrayClearCheck()
    rows, contrast = tray_clear.calibrate(frames, cfg)
    cfg = cfg.model_copy(update={"edge_rows": rows, "edge_contrast": contrast})
    lip = tray_clear.calibrate_lip(frames, cfg)
    assert lip is not None
    return cfg.model_copy(update=lip)


def test_a_tray_standing_proud_of_its_cell_blocks_on_the_lip_alone(shelf):
    """LB4a-9 B7:0: the tray came partway out of its cell, short of the platform, and the next
    gantry move hit it. Its face hangs over the shelf lip while the platform edge stays clear."""
    frame = shelf_frame(seed=20)
    lip = int(0.69 * HEIGHT)
    frame[int(0.20 * HEIGHT) : lip + 40, int(0.38 * WIDTH) : int(0.66 * WIDTH)] = 120

    assert tray_clear.score(frame, shelf).verdict == "clear"
    result = tray_clear.judge(frame, shelf, lip="enforce")
    assert result.verdict == "blocked"
    assert result.reason == "lip_interrupted"


def test_the_lip_passes_on_a_shelf_lower_in_the_picture_with_a_label_and_an_empty_cell(
    shelf,
):
    frame = shelf_frame(lip_y=0.69 + 12 / HEIGHT, seed=21)
    lip = int(0.69 * HEIGHT) + 12
    # A cell label on the lip hides its bottom edge; an empty cell behind it hides the top edge.
    frame[lip - 4 : lip + 14, int(0.72 * WIDTH) : int(0.76 * WIDTH)] = 200
    frame[int(0.20 * HEIGHT) : lip - 4, int(0.22 * WIDTH) : int(0.33 * WIDTH)] = 150

    assert tray_clear.judge(frame, shelf, lip="enforce").verdict == "clear"


def test_a_tray_a_few_millimetres_out_blocks_though_its_lower_edge_passes_for_the_lip(
    shelf,
):
    """LB4a-6 bench: 3 to 12 mm out, the tray's face hides the lip and ends about where the lip's
    bottom edge was."""
    frame = shelf_frame(seed=22)
    lip = int(0.69 * HEIGHT)
    frame[int(0.20 * HEIGHT) : lip + 5, int(0.34 * WIDTH) : int(0.72 * WIDTH)] = 120

    result = tray_clear.judge(frame, shelf, lip="enforce")
    assert (result.verdict, result.reason) == ("blocked", "lip_interrupted")


def hidden_edge(frame: np.ndarray) -> np.ndarray:
    """LB4a-6 F:4:4: the trays one shelf below stand behind the platform edge, as bright as it."""
    out = frame.copy()
    out[int(0.80 * HEIGHT) : int(0.88 * HEIGHT), :] = 150
    return out


def test_a_lip_in_full_view_overrules_a_hidden_edge_only_when_enforced_over_an_empty_platform(
    shelf,
):
    frame = hidden_edge(shelf_frame(seed=23))
    learned = shelf.model_copy(
        update={
            "platform_surface": tray_clear.platform_surface(shelf_frame(seed=1), shelf)
        }
    )
    assert tray_clear.score(frame, learned).verdict == "blocked"

    result = tray_clear.judge(frame, learned, lip="enforce")
    assert (result.verdict, result.reason) == ("clear", tray_clear.EDGE_OVERRULED)
    assert tray_clear.judge(frame, learned, lip="shadow").verdict == "blocked"
    assert tray_clear.judge(frame, shelf, lip="enforce").verdict == "blocked"

    lying_flat = frame.copy()
    lying_flat[int(0.86 * HEIGHT) :, int(0.45 * WIDTH) : int(0.55 * WIDTH)] = 60
    assert tray_clear.judge(lying_flat, learned, lip="enforce").verdict == "blocked"

    on_the_tool = with_tray(frame, 0.34, 0.72, 0.95)
    assert tray_clear.judge(on_the_tool, learned, lip="enforce").verdict == "blocked"
