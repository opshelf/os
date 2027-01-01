"""Calibration must not replace a working edge with one its own frames contradict: a hand or tray
in some of the nine frames gives medians that fit none of them. A machine without a calibration
learns one from its first shelf places, and a check that cannot judge frames must say so instead
of silently letting every place through."""

from collections import deque
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from openshelf_os.config.models import TrayClearCheck
from openshelf_os_server.core import tray_clear
from openshelf_os_server.core.init_progress import RobotInitTracker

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
def camera(monkeypatch, tmp_path):
    monkeypatch.setattr(
        tray_clear, "_bare_platform_path", lambda: tmp_path / "platform.png"
    )
    saved = []
    tracker = RobotInitTracker()
    state = SimpleNamespace(
        frames=[], cfg=TrayClearCheck(), saved=saved, tracker=tracker
    )

    async def grab(after, cfg):
        if not state.frames:
            return None
        return SimpleNamespace(
            gray=state.frames.pop(0), arrival=after, decode_ms=1.0, access_units=1
        )

    monkeypatch.setattr(tray_clear, "get_init_tracker", lambda: tracker)
    monkeypatch.setattr(tray_clear, "_learning", deque(maxlen=tray_clear.LEARN_FRAMES))
    monkeypatch.setattr(tray_clear, "_unknown_streak", 0)
    monkeypatch.setattr(tray_clear, "_inactive", False)
    monkeypatch.setattr(tray_clear, "_registered", False)
    monkeypatch.setattr(tray_clear, "_failed_fits", 0)
    errors = []
    monkeypatch.setattr(
        tray_clear.logger, "error", lambda event, **kw: errors.append(event)
    )
    state.errors = errors
    monkeypatch.setattr(tray_clear, "_spawn", lambda coro: coro.close())

    def update(apply):
        check = SimpleNamespace(**state.cfg.model_dump())
        apply(
            SimpleNamespace(
                robot=SimpleNamespace(tool=SimpleNamespace(tray_clear_check=check))
            )
        )
        changed = {
            key: value
            for key, value in vars(check).items()
            if value != getattr(state.cfg, key)
        }
        if changed:
            saved.append(changed)
            state.cfg = state.cfg.model_copy(update=changed)

    state.pose = {"ROTATION_FRONT": 180.0, "ROTATION_BACK": 0.0}
    monkeypatch.setattr(tray_clear, "_pose", lambda: dict(state.pose))

    monkeypatch.setattr(tray_clear, "grab", grab)
    monkeypatch.setattr(tray_clear, "check_config", lambda: state.cfg)
    monkeypatch.setattr(tray_clear, "update_root_config", update)
    monkeypatch.setattr(tray_clear, "_record", lambda *args: None)
    return state


@pytest.mark.asyncio
async def test_frames_that_disagree_leave_the_stored_calibration_alone(camera):
    camera.frames = [empty_tool() for _ in range(5)] + [
        tray_over_edge() for _ in range(4)
    ]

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


def health(camera) -> tuple[str, str | None]:
    component = next(
        c
        for c in camera.tracker.snapshot()["components"]
        if c["component"] == "tray_check"
    )
    return component["phase"], component["code"]


async def place(camera, frame):
    camera.frames = [frame] if frame is not None else []
    return await tray_clear.check_after_place(0.0, "place")


@pytest.mark.asyncio
async def test_an_uncalibrated_machine_learns_the_edge_from_its_first_places_then_judges(
    camera,
):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    assert health(camera) == ("configuring", "tray_clear_learning")

    for index in range(tray_clear.LEARN_FRAMES):
        outcome = await place(camera, empty_tool())
        # Nothing to judge against yet: learning places never stop the robot.
        assert outcome.verdict == "unknown"
        assert outcome.details["reason"] == "learning"
        if index < tray_clear.LEARN_FRAMES - 1:
            component = next(
                c
                for c in camera.tracker.snapshot()["components"]
                if c["component"] == "tray_check"
            )
            assert component["params"] == {
                "count": index + 1,
                "total": tray_clear.LEARN_FRAMES,
            }
    assert len(camera.saved) == 1
    assert health(camera) == ("ready", None)

    assert (await place(camera, empty_tool())).verdict == "clear"
    camera.frames = [tray_over_edge(), tray_over_edge()]
    assert (await tray_clear.check_after_place(0.0, "place")).verdict == "blocked"


@pytest.mark.asyncio
async def test_a_tray_left_on_the_tool_while_learning_is_kept_out_of_the_edge(camera):
    camera.cfg = TrayClearCheck(mode="shadow")
    tray_clear.register_health()

    await place(camera, tray_over_edge())
    for _ in range(tray_clear.LEARN_FRAMES - 1):
        await place(camera, empty_tool())
    # The nine frames disagree, so nothing is saved; the window slides past the tray.
    assert camera.saved == []

    await place(camera, empty_tool())
    assert len(camera.saved) == 1
    assert (await place(camera, empty_tool())).verdict == "clear"


@pytest.mark.asyncio
async def test_a_check_that_cannot_judge_frames_reports_itself_inactive_and_recovers(
    camera,
):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for _ in range(tray_clear.LEARN_FRAMES):
        await place(camera, empty_tool())
    assert health(camera) == ("ready", None)

    for _ in range(tray_clear.INACTIVE_AFTER - 1):
        assert (await place(camera, None)).verdict == "unknown"
    assert health(camera) == ("ready", None)
    await place(camera, None)
    assert health(camera) == ("failed", "tray_clear_inactive")
    # One Sentry issue per episode, however long the outage lasts.
    for _ in range(5):
        await place(camera, None)
    assert camera.errors == ["tray_clear_check_inactive"]
    # The robot itself is not degraded: the check fails open by design.
    assert camera.tracker.failed_components(degrading_only=True) == []

    assert (await place(camera, empty_tool())).verdict == "clear"
    assert health(camera) == ("ready", None)


@pytest.mark.asyncio
async def test_a_fit_saved_by_the_place_that_ends_an_inactive_episode_shows_ready(
    camera,
):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for _ in range(tray_clear.LEARN_FRAMES - 1):
        await place(camera, empty_tool())
    for _ in range(tray_clear.INACTIVE_AFTER):
        await place(camera, None)
    assert health(camera) == ("failed", "tray_clear_inactive")

    await place(camera, empty_tool())

    assert len(camera.saved) == 1
    assert health(camera) == ("ready", None)


@pytest.mark.asyncio
async def test_a_camera_with_no_frames_while_learning_is_inactive_too(camera):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()

    for _ in range(tray_clear.INACTIVE_AFTER):
        await place(camera, None)

    assert health(camera) == ("failed", "tray_clear_inactive")


@pytest.mark.asyncio
async def test_forgetting_the_calibration_relearns_it_from_the_next_places(camera):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for _ in range(tray_clear.LEARN_FRAMES):
        await place(camera, empty_tool())

    tray_clear.forget_calibration()

    assert camera.cfg.edge_rows == []
    assert camera.cfg.edge_contrast == []
    assert health(camera) == ("configuring", "tray_clear_learning")
    assert (await place(camera, empty_tool())).details["reason"] == "learning"


@pytest.mark.asyncio
async def test_a_check_that_is_off_neither_learns_nor_shows_a_component(camera):
    tray_clear.register_health()

    assert await place(camera, empty_tool()) is None
    assert camera.tracker.snapshot()["components"] == []


@pytest.mark.asyncio
async def test_a_camera_that_never_shows_the_edge_while_learning_reports_itself_inactive(
    camera,
):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    covered = np.full((HEIGHT, WIDTH), 40, np.uint8)

    places = 0
    while health(camera)[0] != "failed" and places < 40:
        await place(camera, covered)
        places += 1

    assert health(camera) == ("failed", "tray_clear_inactive")
    # Not before a whole window of fits failed: a tray on the tool for one place must not alarm.
    assert places > 2 * tray_clear.LEARN_FRAMES
    assert camera.errors == ["tray_clear_check_inactive"]


@pytest.mark.asyncio
async def test_a_calibration_for_another_bin_count_is_relearned(camera):
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for _ in range(tray_clear.LEARN_FRAMES):
        await place(camera, empty_tool())

    camera.cfg = camera.cfg.model_copy(update={"bins": 12})

    assert (await place(camera, empty_tool())).details["reason"] == "learning"


@pytest.mark.asyncio
async def test_a_check_switched_on_without_a_restart_shows_its_component(camera):
    tray_clear.register_health()
    camera.cfg = TrayClearCheck(mode="shadow")

    await place(camera, empty_tool())

    assert health(camera) == ("configuring", "tray_clear_learning")


def calibrated(camera) -> None:
    from openshelf_os import tray_clear as scorer

    rows, contrast = scorer.calibrate([empty_tool()], TrayClearCheck())
    camera.cfg = TrayClearCheck(mode="enforce", edge_rows=rows, edge_contrast=contrast)


@pytest.mark.asyncio
async def test_a_blocked_look_overturned_by_a_clear_second_look_is_clear(camera):
    calibrated(camera)
    camera.frames = [tray_over_edge(), empty_tool()]

    outcome = await tray_clear.check_after_place(0.0, "place")

    assert outcome.verdict == "clear"
    assert outcome.details["looks"] == ["blocked", "clear"]


@pytest.mark.asyncio
async def test_a_blocked_look_with_no_second_look_is_unknown_never_blocked(camera):
    calibrated(camera)
    camera.frames = [tray_over_edge()]

    outcome = await tray_clear.check_after_place(0.0, "place")

    assert outcome.verdict == "unknown"
    assert outcome.details["looks"] == ["blocked", "unknown"]


@pytest.mark.asyncio
async def test_place_checks_that_hang_past_the_budget_count_toward_the_inactive_report(
    camera, monkeypatch
):
    import asyncio

    calibrated(camera)
    tray_clear.register_health()
    assert health(camera) == ("ready", None)
    monkeypatch.setattr(tray_clear, "PLACE_CHECK_BUDGET_S", 0.05)

    async def hung_grab(after, cfg):
        await asyncio.Event().wait()

    monkeypatch.setattr(tray_clear, "grab", hung_grab)

    for _ in range(tray_clear.INACTIVE_AFTER):
        outcome = await tray_clear.check_after_place(0.0, "place")
        assert outcome.verdict == "unknown"
        assert outcome.details["reason"] == "timeout"

    assert health(camera) == ("failed", "tray_clear_inactive")
    assert camera.errors == ["tray_clear_check_inactive"]


def shelf_view(seed: int, proud: bool = False, bright_gap: bool = False) -> np.ndarray:
    """A post-place frame with the shelf's bright front lip above the platform edge; `proud`
    stands the placed tray partway out of its cell, its face over the lip, short of the platform."""
    frame = empty_tool().astype(np.float64)
    lip = int(0.69 * HEIGHT)
    frame[int(0.15 * HEIGHT) : lip - 4, :] = 40.0
    frame[int(0.20 * HEIGHT) : lip - 4, int(0.36 * WIDTH) : int(0.64 * WIDTH)] = 115.0
    frame[lip - 4 : lip + 5, :] = 175.0
    frame[lip + 5 : int(0.80 * HEIGHT), :] = 30.0
    if bright_gap:
        # lb4a-3: behind some cells a white panel fills the gap above the platform edge, which
        # turns the edge's dark-to-bright step around.
        frame[int(0.80 * HEIGHT) : int(0.86 * HEIGHT), :] = 230.0
    if proud:
        frame[int(0.20 * HEIGHT) : lip + 40, int(0.38 * WIDTH) : int(0.66 * WIDTH)] = (
            120.0
        )
    rng = np.random.default_rng(seed)
    return np.clip(frame + rng.normal(0, 4, frame.shape), 0, 255).astype(np.uint8)


@pytest.mark.asyncio
async def test_a_calibrated_machine_learns_the_shelf_lip_and_stops_on_it_only_when_enforced(
    camera, monkeypatch
):
    """LB4a-9 runs with its edge already learned: after an upgrade it must learn the lip from its
    next clear places while the edge keeps protecting, then stop for a tray standing proud of its
    cell only once the lip is enforced."""
    monkeypatch.setattr(
        tray_clear, "_lip_learning", deque(maxlen=tray_clear.LEARN_FRAMES)
    )
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    # The edge alone: an older calibration without the lip, as on a machine before the upgrade.
    camera.cfg = camera.cfg.model_copy(
        update={key: [] for key in tray_clear.tray_clear.LIP_FIELDS}
    )

    for seed in range(tray_clear.LEARN_FRAMES):
        assert (await place(camera, shelf_view(100 + seed))).verdict == "clear"
    assert tray_clear.tray_clear.lip_calibrated(camera.cfg)

    camera.frames = [shelf_view(200, proud=True), shelf_view(201, proud=True)]
    shadow = await tray_clear.check_after_place(0.0, "place")
    assert (shadow.verdict, shadow.details["reason"], shadow.enforce) == (
        "blocked",
        "lip_interrupted",
        False,
    )

    camera.cfg = camera.cfg.model_copy(update={"shelf_lip_check": "enforce"})
    camera.frames = [shelf_view(202, proud=True), shelf_view(203, proud=True)]
    enforced = await tray_clear.check_after_place(0.0, "place")
    assert (enforced.verdict, enforced.enforce) == ("blocked", True)


@pytest.mark.asyncio
async def test_a_platform_stop_overturned_by_a_second_look_tripping_only_a_shadow_lip_does_not_stop(
    camera, monkeypatch
):
    """Before the lip, a second look with a clear platform overruled the first look's platform
    stop. A second look tripped only by the lip in shadow must still overrule it, and log the lip
    trip it would have been."""
    monkeypatch.setattr(
        tray_clear, "_lip_learning", deque(maxlen=tray_clear.LEARN_FRAMES)
    )
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for seed in range(2 * tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    assert tray_clear.is_calibrated(camera.cfg)
    assert tray_clear.tray_clear.lip_calibrated(camera.cfg)
    assert camera.cfg.shelf_lip_check == "shadow"
    warnings = []
    monkeypatch.setattr(
        tray_clear.logger, "warning", lambda event, **kw: warnings.append(event)
    )
    over_platform = shelf_view(400)
    over_platform[int(0.55 * HEIGHT) : int(0.93 * HEIGHT), :] = 70

    camera.frames = [over_platform, shelf_view(401, proud=True)]
    outcome = await tray_clear.check_after_place(0.0, "place")

    assert outcome.details["looks"] == ["blocked", "blocked"]
    assert (outcome.verdict, outcome.details["reason"], outcome.enforce) == (
        "blocked",
        "lip_interrupted",
        False,
    )
    assert "shelf_lip_would_trip" in warnings


@pytest.mark.asyncio
async def test_the_lip_learns_and_stops_a_tray_where_the_cells_keep_the_platform_from_learning(
    camera, monkeypatch
):
    """lb4a-3: the gap behind the platform edge is dark at some cells and bright at others, so no
    one platform edge fits a window and it never learns. The lip must still learn from the same
    places and catch a tray standing proud of its cell."""
    monkeypatch.setattr(
        tray_clear, "_lip_learning", deque(maxlen=tray_clear.LEARN_FRAMES)
    )
    camera.cfg = TrayClearCheck(mode="enforce", shelf_lip_check="enforce")
    tray_clear.register_health()

    for seed in range(2 * tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed, bright_gap=seed % 3 == 0))

    assert tray_clear.is_calibrated(camera.cfg) is False
    assert tray_clear.tray_clear.lip_calibrated(camera.cfg)
    camera.frames = [shelf_view(300, proud=True), shelf_view(301, proud=True)]
    outcome = await tray_clear.check_after_place(0.0, "place")
    assert (outcome.verdict, outcome.details["reason"], outcome.enforce) == (
        "blocked",
        "lip_interrupted",
        True,
    )


@pytest.mark.asyncio
async def test_turning_the_tool_relearns_the_edges_learned_at_the_old_pose(camera):
    """LB4a-9: ROTATION_FRONT/BACK went from 180/0 to 181/1, and the lip learned at the old angle
    tripped on a seated tray. Edges learned at another pose must be learned again."""
    camera.cfg = TrayClearCheck(mode="enforce")
    tray_clear.register_health()
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    assert tray_clear.is_calibrated(camera.cfg)
    assert camera.cfg.learned_pose == {"ROTATION_FRONT": 180.0, "ROTATION_BACK": 0.0}

    camera.pose = {"ROTATION_FRONT": 181.0, "ROTATION_BACK": 1.0}
    outcome = await place(camera, shelf_view(50))

    assert outcome.details["reason"] == "learning"
    assert camera.cfg.lip_bottom_rows == []
    assert health(camera) == ("configuring", "tray_clear_learning")


def pegged(frame: np.ndarray, bins: list[int]) -> np.ndarray:
    """Bright shelf pegs standing just above the platform edge in these platform bins (LB4a-9
    F:3 to F:5): the gap above the edge turns bright there and its step turns around."""
    out = frame.copy()
    edges = np.linspace(0.27 * WIDTH, 0.76 * WIDTH, 25).astype(int)
    for b in bins:
        out[int(0.80 * HEIGHT) : int(0.86 * HEIGHT), edges[b] : edges[b + 1]] = 220
    return out


@pytest.mark.asyncio
async def test_a_cells_own_pegs_stop_counting_after_its_first_place_but_a_tray_still_blocks(
    camera,
):
    """LB4a-9 F:3:0 at 13:00:04: two pegged bins and two weak ones took the platform coverage
    under the line on a seated tray. After a clean first place at that cell its pegs are its own
    background; a tray on the platform there still blocks."""
    camera.cfg = TrayClearCheck(mode="enforce", shelf_lip_check="off")
    tray_clear.register_health()
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    cell = "0:314:36"

    camera.frames = [pegged(shelf_view(60), [7, 17])]
    assert (await tray_clear.check_after_place(0.0, "place", cell)).verdict == "clear"
    assert camera.cfg.cell_weak_bins[cell] == [7, 17]

    camera.frames = [pegged(shelf_view(61), [5, 7, 11, 17])] * 2
    assert (await tray_clear.check_after_place(0.0, "place", cell)).verdict == "clear"
    camera.frames = [pegged(shelf_view(62), [5, 7, 11, 17])] * 2
    assert (
        await tray_clear.check_after_place(0.0, "place", "0:500:36")
    ).verdict == "blocked"

    tray = shelf_view(63)
    tray[int(0.55 * HEIGHT) : int(0.93 * HEIGHT), :] = 70
    camera.frames = [tray, tray]
    assert (await tray_clear.check_after_place(0.0, "place", cell)).verdict == "blocked"


@pytest.mark.asyncio
async def test_a_first_place_hiding_many_bins_is_not_learned_as_the_cells_background(
    camera,
):
    """LB4a-9 runs at min_coverage 0.75, where a place hiding 6 platform bins still reads clear: a
    tray end just catching the edge. Taking those as the cell's background would let the next
    tray there through."""
    camera.cfg = TrayClearCheck(
        mode="enforce", shelf_lip_check="off", min_coverage=0.75
    )
    tray_clear.register_health()
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    cell = "0:314:36"

    camera.frames = [pegged(shelf_view(70), [3, 6, 9, 12, 15, 18])]
    assert (await tray_clear.check_after_place(0.0, "place", cell)).verdict == "clear"

    camera.frames = [pegged(shelf_view(71), [3, 6, 9, 12, 15, 18, 21])] * 2
    assert (await tray_clear.check_after_place(0.0, "place", cell)).verdict == "blocked"


@pytest.mark.asyncio
async def test_the_lip_overrules_a_hidden_edge_only_when_most_looks_agree(
    camera, monkeypatch
):
    """LB4a-6 F:4:4: the trays one shelf below hide the platform edge while the placed tray is
    home. One smeared frame must not stop the robot, nor one clear-looking frame clear a tray."""
    for name in ("_lip_learning", "_platform_learning"):
        monkeypatch.setattr(tray_clear, name, deque(maxlen=tray_clear.LEARN_FRAMES))
    scratches = cv2.GaussianBlur(
        np.random.default_rng(99).normal(0, 60, (HEIGHT, WIDTH)), (0, 0), 2
    )
    camera.cfg = TrayClearCheck(mode="enforce", shelf_lip_check="enforce")
    tray_clear.register_health()

    def view(seed: int, proud: bool = False) -> np.ndarray:
        frame = shelf_view(seed, proud=proud).astype(np.float64)
        frame[int(0.88 * HEIGHT) :] += scratches[int(0.88 * HEIGHT) :]
        return np.clip(frame, 0, 255).astype(np.uint8)

    def hidden(seed: int, proud: bool = False) -> np.ndarray:
        frame = view(seed, proud=proud)
        frame[int(0.80 * HEIGHT) : int(0.88 * HEIGHT), :] = 150
        return frame

    async def looks(*frames) -> tuple:
        camera.frames = list(frames)
        outcome = await tray_clear.check_after_place(0.0, "place", "0:748:689")
        return outcome.verdict, outcome.details["reason"], outcome.enforce

    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, view(seed))
    assert tray_clear.bare_platform() is None
    assert (await looks(hidden(500), hidden(501)))[0] == "blocked"

    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, view(600 + seed))
    assert tray_clear.bare_platform() is not None

    assert (await looks(hidden(502), hidden(503)))[:2] == ("clear", "edge_overruled")
    # The hidden edge is not noted as this cell's normal look.
    assert camera.cfg.cell_weak_bins == {}
    assert (await looks(hidden(504), hidden(505, proud=True)))[::2] == ("blocked", True)
    assert (await looks(hidden(506, proud=True), hidden(507)))[::2] == ("blocked", True)
    assert (await looks(hidden(508)))[0] == "unknown"

    # LB4a-6 B:4:0: the camera's second frame came blocky and lost the lip.
    for first, second in ((False, True), (True, False)):
        pair = (hidden(509, proud=first), hidden(510, proud=second))
        assert (await looks(*pair, hidden(511)))[:2] == ("clear", "edge_overruled")
        assert (await looks(*pair, hidden(512, proud=True)))[::2] == ("blocked", True)
        assert (await looks(*pair, np.zeros_like(pair[0])))[::2] == ("blocked", True)

    # A stored picture that still fits is kept over further clear places.
    fitting = tray_clear.bare_platform()
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, view(700 + seed))
    assert np.array_equal(tray_clear.bare_platform(), fitting)

    # One of another shape (the edge or region changed) never matches: it is replaced after
    # LEARN_FRAMES clear places, strips of the old shape still collected included.
    cv2.imwrite(str(tray_clear._bare_platform_path()), fitting[:, :-10])
    tray_clear._platform_learning.append(fitting[:, :-10])
    warned = []
    monkeypatch.setattr(
        tray_clear.logger, "warning", lambda event, **kw: warned.append(event)
    )
    assert (await looks(hidden(520), hidden(521)))[0] == "blocked"
    for seed in range(tray_clear.LEARN_FRAMES):
        await place(camera, view(800 + seed))
    assert tray_clear.bare_platform().shape == fitting.shape
    assert "tray_clear_platform_learn_failed" not in warned
    assert (await looks(hidden(522), hidden(523)))[:2] == ("clear", "edge_overruled")

    tray_clear.forget_calibration()
    assert tray_clear.bare_platform() is None


@pytest.mark.asyncio
async def test_the_bare_platform_is_learned_only_with_the_lip_enforced(camera):
    camera.cfg = TrayClearCheck(mode="enforce", shelf_lip_check="shadow")
    for seed in range(3 * tray_clear.LEARN_FRAMES):
        await place(camera, shelf_view(seed))
    assert is_learned(camera)
    assert tray_clear.bare_platform() is None


def is_learned(camera) -> bool:
    return bool(camera.cfg.edge_rows and camera.cfg.lip_top_rows)
