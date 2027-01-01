"""The tool camera's post-place check must see a tray resting on the platform, wherever its end
lands, and must pass the empty tool under changed light."""

import cv2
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
    # The platform's own scratches, the same in every frame.
    scratches = cv2.GaussianBlur(
        np.random.default_rng(99).normal(0, 60, frame.shape), (0, 0), 2
    )
    frame[int(0.885 * HEIGHT) :] += scratches[int(0.885 * HEIGHT) :]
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


def test_a_pale_trays_lip_passes_beside_a_brighter_one(shelf):
    """LB4a-9: beside a pale tray the lip can show two to three times its learned strength, which
    must not raise what the bins at the tray have to show."""
    frame = shelf_frame(seed=24).astype(np.float64)
    lip = int(0.69 * HEIGHT)
    judged = slice(int(0.34 * WIDTH), int(0.72 * WIDTH))
    frame[int(0.20 * HEIGHT) : lip - 4, :] = 15
    frame[lip - 4 : lip + 5, :] = 250
    frame[lip - 4 : lip + 5, judged] = 175
    frame[int(0.20 * HEIGHT) : lip - 4, judged] = 175 - 0.8 * (175 - 115)
    result = tray_clear.judge(frame.astype(np.uint8), shelf, lip="enforce")
    assert result.verdict == "clear"
    assert result.lip.top_share > tray_clear.LIP_TOP_SHARE


def test_a_lip_27_px_from_its_learned_height_is_still_found(shelf):
    """LB4a-9's top shelf stands 20 px off, more from other calibrations."""
    frame = shelf_frame(lip_y=0.69 - 27 / HEIGHT, seed=25)
    assert tray_clear.judge(frame, shelf, lip="enforce").verdict == "clear"


def bare_platform(cfg: TrayClearCheck) -> np.ndarray:
    return np.median(
        [tray_clear.platform_strip(shelf_frame(seed=s), cfg) for s in range(9)], axis=0
    ).astype(np.uint8)


@pytest.mark.parametrize("light", [1.0, 0.6, 1.4])
def test_an_enforced_lip_in_full_view_overrules_a_hidden_edge_over_the_bare_platform(
    shelf, light
):
    frame = hidden_edge(shelf_frame(seed=23))
    frame = np.clip(frame * light, 0, 255).astype(np.uint8)
    bare = bare_platform(shelf)
    assert tray_clear.score(frame, shelf).verdict == "blocked"

    result = tray_clear.judge(frame, shelf, lip="enforce", bare=bare)
    assert (result.verdict, result.reason) == ("clear", tray_clear.EDGE_OVERRULED)
    assert tray_clear.judge(frame, shelf, lip="shadow", bare=bare).verdict == "blocked"
    assert tray_clear.judge(frame, shelf, lip="enforce").verdict == "blocked"


def test_the_lip_overrules_with_a_shelf_end_behind_one_side_but_not_with_half_of_it_hidden(
    shelf,
):
    bare = bare_platform(shelf)
    lip = int(0.69 * HEIGHT)

    def hidden_from(x0: float) -> tray_clear.TrayClearScore:
        """The lip's top edge lost from x0 to the judged bins' right end, its bottom edge in view."""
        frame = hidden_edge(shelf_frame(seed=27))
        columns = slice(int(x0 * WIDTH), int(0.72 * WIDTH))
        frame[int(0.20 * HEIGHT) : lip - 4, columns] = 175
        return tray_clear.judge(frame, shelf, lip="enforce", bare=bare)

    side = hidden_from(0.655)
    assert (side.verdict, side.lip.top_share) == ("clear", 0.875)
    most = hidden_from(0.575)
    assert (most.verdict, most.lip.verdict) == ("blocked", "clear")


@pytest.mark.parametrize(
    ("x0", "x1", "y0", "brightness", "y1"),
    [
        # A short tray, all of it below the lip.
        (0.27, 0.76, 0.75, 120, None),
        # A flat item as bright as the platform, on all of it, half of it or a narrow part.
        (0.27, 0.76, 0.84, 150, None),
        (0.27, 0.52, 0.84, 150, None),
        (0.42, 0.60, 0.84, 150, None),
        # One narrow enough to spare all tiles but one, told by its brightness.
        (0.43, 0.50, 0.84, 60, None),
        # One whose front end stops about 40 px below the edge, part way down the strip.
        (0.27, 0.76, 0.84, 120, 0.925),
    ],
)
def test_a_lip_in_full_view_does_not_overrule_an_edge_covered_from_below_the_lip(
    shelf, x0, x1, y0, brightness, y1
):
    frame = hidden_edge(shelf_frame(seed=26))
    rows, columns = (
        slice(int(y0 * HEIGHT), None if y1 is None else int(y1 * HEIGHT)),
        slice(int(x0 * WIDTH), int(x1 * WIDTH)),
    )
    noise = np.random.default_rng(3).normal(0, 4, frame[rows, columns].shape)
    frame[rows, columns] = brightness + noise

    result = tray_clear.judge(frame, shelf, lip="enforce", bare=bare_platform(shelf))
    assert result.verdict == "blocked"
    assert result.lip.top_share == 1.0
