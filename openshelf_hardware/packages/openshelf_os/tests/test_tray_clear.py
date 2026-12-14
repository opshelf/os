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


PLATFORM = {
    "clear": ("clear", "edge_continuous"),
    "blocked": ("blocked", "edge_interrupted"),
    "too_weak": ("unknown", "calibration_too_weak"),
    "not_calibrated": ("unknown", "not_calibrated"),
}
SHELF = {
    "clear": ("clear", "lip_continuous"),
    "blocked": ("blocked", "lip_interrupted"),
    "unknown": ("unknown", "lip_not_found"),
}


def expected(lip: str, platform: str, shelf: str, surface: bool) -> tuple[str, str]:
    """An enforced lip that reads the place clear clears it, a platform block only while the
    platform's surface still looks empty; everything else decides as before the lip could clear
    anything: the platform first, then a lip trip."""
    if lip == "enforce" and shelf == "clear":
        if platform == "blocked":
            return ("clear", "platform_unconfirmed") if surface else PLATFORM["blocked"]
        if platform in ("too_weak", "not_calibrated"):
            return ("clear", "lip_continuous")
        return PLATFORM[platform]
    if lip == "off" or platform == "blocked":
        return PLATFORM[platform]
    if shelf == "blocked":
        return SHELF["blocked"]
    if lip == "enforce" and platform == "clear" and shelf == "unknown":
        return SHELF["unknown"]
    return PLATFORM[platform]


@pytest.mark.parametrize("lip", ["off", "shadow", "enforce"])
@pytest.mark.parametrize("platform", list(PLATFORM))
@pytest.mark.parametrize("shelf", list(SHELF))
@pytest.mark.parametrize("surface", [True, False])
def test_judge_decides_every_combination_of_platform_lip_and_lip_mode(
    monkeypatch, lip, platform, shelf, surface
):
    """The decision table of what stops a place, the safety core of the check."""
    monkeypatch.setattr(
        tray_clear,
        "score",
        lambda gray, cfg, ignore=frozenset(): tray_clear.TrayClearScore(
            *PLATFORM[platform]
        ),
    )
    monkeypatch.setattr(
        tray_clear,
        "score_lip",
        lambda gray, cfg: tray_clear.TrayClearScore(*SHELF[shelf]),
    )

    monkeypatch.setattr(tray_clear, "surface_matches", lambda gray, cfg: surface)

    result = tray_clear.judge(np.zeros((4, 4), np.uint8), TrayClearCheck(), lip=lip)

    assert (result.verdict, result.reason) == expected(lip, platform, shelf, surface)
