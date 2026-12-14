"""Tray clear check: the API half. Grabs post-retract frames from the tool camera, scores them with
openshelf_os.tray_clear, saves evidence for tuning and tells the Tool whether to stop."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from openshelf_os import tray_clear
from openshelf_os.runtime_state import RuntimeStatePaths
from openshelf_os.tool import TRAY_CLEAR_CHECK_TIMEOUT_S
from openshelf_os_server.core.camera import (
    DecodedFrame,
    ToolCameraStreamManager,
    camera_registry,
    start_camera_stream_by_id,
)
from openshelf_os_server.core.init_progress import FAILED, READY, get_init_tracker
from openshelf_os_server.core.logging_config import get_logger
from openshelf_os_server.settings import get_root_config, update_root_config

logger = get_logger(__name__)

TOOL_CAMERA_ID = "tool"
# In shadow, a second look this long after the retract shows whether settle_s outlasts the
# camera's latency: a verdict that changes between the two frames means the first was too early.
_SHADOW_LATE_LOOK_S = 1.5
# The edge is learned from this many post-place frames: the view the check judges, with each
# cell's background above the edge, not the idle tool's.
LEARN_FRAMES = 9
# Place checks in a row that cannot judge a frame before the check reports itself inactive.
INACTIVE_AFTER = 3
HEALTH_COMPONENT = "tray_check"
# A place check that outlives this is counted as unknown here. It must end before the Tool's own
# TRAY_CLEAR_CHECK_TIMEOUT_S cancels the hook, which would skip _track_place_outcome.
PLACE_CHECK_BUDGET_S = TRAY_CLEAR_CHECK_TIMEOUT_S - 2.0


@dataclass
class TrayClearOutcome:
    verdict: tray_clear.Verdict
    enforce: bool
    details: dict[str, Any] = field(default_factory=dict)
    # The judged frame, for learning the shelf lip from clear places.
    gray: Optional[np.ndarray] = field(default=None, repr=False)


@dataclass
class _LastCheck:
    gray: np.ndarray
    score: tray_clear.TrayClearScore
    details: dict[str, Any]


_last_check: Optional[_LastCheck] = None
_lease_task: Optional[asyncio.Task] = None
_background: set[asyncio.Task] = set()
_learning: deque[np.ndarray] = deque(maxlen=LEARN_FRAMES)
# Clear post-place frames for learning the shelf lip on a machine whose edge is calibrated.
_lip_learning: deque[np.ndarray] = deque(maxlen=LEARN_FRAMES)
# Fits of a full window in a row that were rejected; see _learn_platform.
_failed_fits = 0
_unknown_streak = 0
_inactive = False
# Reporting an unregistered component would register it as one that degrades the robot.
_registered = False


def check_config() -> Any:
    return get_root_config().robot.tool.tray_clear_check


# Most platform bins a cell's first clear place may take out of its judgement; a first place
# showing more is noted with none and the cell stays fully judged, so a tray end catching the edge
# is never learned as background. Only an enforced lip learns more, into cell_lip_bins.
MAX_CELL_WEAK_BINS = 4
_NEUTRAL_REASONS = ("learning",)
# With the lip enforced, health reports the platform as lost once over this share of cells, out
# of at least PARTIAL_MIN_CELLS, leave it too few bins: more than a cabinet's own shelves explain
# (a third on LB4a-6), the mark of a knocked camera or a stale edge. The lip still guards them.
PARTIAL_SHARE = 0.5
PARTIAL_MIN_CELLS = 10
# A second unconfirmed place confirms a cell's background only when its failing bins match the
# first one's this closely (Jaccard index): a background repeats, a tray does not.
PENDING_MATCH = 0.7
# A waiting cell older than this many places is forgotten: what it saw may be long gone.
PENDING_MAX_AGE = 50
# A cell's first platform bins, from a place the lip read clear but the platform did not, until a
# second such place confirms which of them are the cell's own background.
_cell_pending: dict[str, tuple[set[int], int]] = {}
_place_seq = 0


def _pose() -> dict[str, float]:
    parameters = get_root_config().robot.tool.parameters
    return {
        "ROTATION_FRONT": float(parameters.ROTATION_FRONT),
        "ROTATION_BACK": float(parameters.ROTATION_BACK),
    }


def _sync_pose(cfg: Any) -> Any:
    """Edges learned at another tool rotation do not fit this one's picture: forget them so they
    are learned again. Edges stored before poses were recorded take on the current pose."""
    learned = (
        is_calibrated(cfg)
        or tray_clear.lip_calibrated(cfg)
        or bool(cfg.cell_weak_bins)
        or bool(cfg.cell_lip_bins)
    )
    if learned is False:
        return cfg
    pose = _pose()
    if not cfg.learned_pose:

        def adopt(draft: Any) -> None:
            draft.robot.tool.tray_clear_check.learned_pose = pose

        update_root_config(adopt)
        return check_config()
    if cfg.learned_pose == pose:
        return cfg
    logger.warning("tray_clear_pose_changed", learned=cfg.learned_pose, pose=pose)
    forget_calibration()
    return check_config()


def is_calibrated(cfg: Any) -> bool:
    """A calibration for another bin count (config edited since) counts as none."""
    return len(cfg.edge_rows) == cfg.bins and len(cfg.edge_contrast) == cfg.bins


def _report_health() -> None:
    tracker = get_init_tracker()
    if _registered is False or _inactive is True:
        return
    # Read live: a caller's cfg can predate a calibration saved while the check was inactive.
    cfg = check_config()
    if is_calibrated(cfg) is True:
        cells = len(set(cfg.cell_weak_bins) | set(cfg.cell_lip_bins))
        unjudged = _unjudged_cells(cfg)
        if (
            cfg.shelf_lip_check == "enforce"
            and cells >= PARTIAL_MIN_CELLS
            and unjudged > PARTIAL_SHARE * cells
        ):
            tracker.report(
                HEALTH_COMPONENT,
                FAILED,
                code="tray_clear_partial",
                params={"unjudged": unjudged, "cells": cells},
            )
        else:
            tracker.report(HEALTH_COMPONENT, READY)
    else:
        tracker.report(
            HEALTH_COMPONENT,
            "configuring",
            code="tray_clear_learning",
            params={"count": len(_learning), "total": LEARN_FRAMES},
        )


def register_health() -> None:
    """Show the check among the robot's components while it is on. It never degrades the robot:
    the check fails open, so the component is where an inactive check becomes visible."""
    global _registered
    cfg = check_config()
    if cfg.mode == "off" or _registered is True:
        return
    get_init_tracker().register_components([HEALTH_COMPONENT], degrade=False)
    _registered = True
    _report_health()


def _track_place_outcome(outcome: "TrayClearOutcome", cfg: Any) -> None:
    """Count place checks in a row that could not judge a frame; a run of them means the camera,
    stream or calibration is broken and the check is silently not protecting anything."""
    global _unknown_streak, _inactive
    # A learning place read its frame: the camera works, there is just nothing to judge it by.
    # A learning place, or one at a cell whose platform is not judged yet, read its frame: the
    # camera works, there is just nothing to judge that part by.
    if (
        outcome.verdict != "unknown"
        or outcome.details.get("reason") in _NEUTRAL_REASONS
    ):
        _unknown_streak = 0
        if _inactive is True:
            _inactive = False
            logger.info("tray_clear_check_active_again")
            _report_health()
        return
    _unknown_streak += 1
    if _unknown_streak < INACTIVE_AFTER or _inactive is True:
        return
    _inactive = True
    reason = str(outcome.details.get("reason") or "unknown")
    if _registered is False:
        logger.error(
            "tray_clear_check_inactive",
            reason=reason,
            places=_unknown_streak,
            mode=cfg.mode,
        )
        return
    # ERROR files a Sentry issue once per episode; the component shows it on the machine.
    logger.error(
        "tray_clear_check_inactive",
        reason=reason,
        places=_unknown_streak,
        mode=cfg.mode,
    )
    get_init_tracker().report(HEALTH_COMPONENT, FAILED, code="tray_clear_inactive")


def _lip_mode(cfg: Any, source: str) -> str:
    """How the shelf lip counts for a check: only post-place frames show it (the idle tool looks
    elsewhere), and only once it is learned."""
    if source not in ("place", "late_look") or tray_clear.lip_calibrated(cfg) is False:
        return "off"
    return cfg.shelf_lip_check


def _would_stop(result: tray_clear.TrayClearScore, lip_mode: str) -> bool:
    """Whether this blocked result stops the robot once the check is enforced: a lip trip only
    with the lip enforced too. Independent of the check's mode, so shadow chooses as enforce."""
    return result.reason != "lip_interrupted" or lip_mode == "enforce"


def _stops(cfg: Any, result: tray_clear.TrayClearScore, lip_mode: str) -> bool:
    return cfg.mode == "enforce" and _would_stop(result, lip_mode)


def _ignore(cfg: Any, cell: Optional[str], lip_mode: str) -> frozenset[int]:
    """The platform bins left out at this cell: its first place's in every lip mode, and those
    only an enforced lip taught while the lip stays enforced to cover them."""
    if cell is None:
        return frozenset()
    bins = set(cfg.cell_weak_bins.get(cell, ()))
    if lip_mode == "enforce":
        bins |= set(cfg.cell_lip_bins.get(cell, ()))
    return frozenset(bins)


def evidence_dir() -> Path:
    return RuntimeStatePaths.current().config_path.parent / "tray_clear_check"


def last_check() -> Optional[_LastCheck]:
    return _last_check


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _hold_camera_lease() -> None:
    try:
        await start_camera_stream_by_id(TOOL_CAMERA_ID, background=True)
        logger.info("tray_clear_camera_lease_taken")
    except Exception as exc:
        logger.warning("tray_clear_camera_lease_failed", exc_info=exc)


def tool_camera() -> Optional[ToolCameraStreamManager]:
    """The tool camera manager, looked up per check: cameras register after the robot starts.
    Without a running ring (crash recorder off) the first check takes a background lease and
    returns None; later checks find the ring fed."""
    global _lease_task
    manager = camera_registry.get(TOOL_CAMERA_ID)
    if not isinstance(manager, ToolCameraStreamManager):
        return None
    if manager.is_running is False:
        if _lease_task is None or _lease_task.done():
            _lease_task = asyncio.get_running_loop().create_task(_hold_camera_lease())
        return None
    return manager


async def grab(after: float, cfg: Any) -> Optional[DecodedFrame]:
    manager = tool_camera()
    if manager is None:
        return None
    return await manager.decode_gray_after(after, cfg.frame_timeout_s)


def _save_evidence(
    gray: np.ndarray, details: dict[str, Any], max_saved: int
) -> Optional[str]:
    directory = evidence_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    name = f"{stamp}_{details.get('verdict', 'unknown')}"
    # Lossless, so a frame can be re-scored offline with other thresholds.
    cv2.imwrite(str(directory / f"{name}.png"), gray)
    (directory / f"{name}.json").write_text(json.dumps(details, default=str, indent=1))
    frames = sorted(directory.glob("*.png"))
    for old in frames[: max(0, len(frames) - max_saved)]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
    return name


def _record(
    gray: np.ndarray,
    score: tray_clear.TrayClearScore,
    details: dict[str, Any],
    cfg: Any,
) -> None:
    global _last_check
    _last_check = _LastCheck(gray=gray, score=score, details=details)
    if cfg.save_frames == "off" or cfg.max_saved_frames == 0:
        return
    if cfg.save_frames == "trips" and details["verdict"] == "clear":
        return
    _spawn(_save_evidence_async(gray, dict(details), cfg.max_saved_frames))


async def _save_evidence_async(
    gray: np.ndarray, details: dict[str, Any], max_saved: int
) -> None:
    try:
        name = await asyncio.to_thread(_save_evidence, gray, details, max_saved)
        logger.info("tray_clear_evidence_saved", evidence=name)
    except Exception as exc:
        logger.warning("tray_clear_evidence_save_failed", exc_info=exc)


async def check_now(
    *,
    after: Optional[float] = None,
    source: str = "manual",
    phase: Optional[str] = None,
    shelf_lip: bool = False,
    cell: Optional[str] = None,
) -> TrayClearOutcome:
    """Judge the first frame received after `after` (default: now). Never raises for a camera or
    scoring problem: those return `unknown`."""
    cfg = check_config()
    started = time.monotonic()
    after = started if after is None else after
    lip_mode = _lip_mode(cfg, "place" if shelf_lip is True else source)
    ignore = _ignore(cfg, cell, lip_mode)
    details: dict[str, Any] = {"source": source, "phase": phase, "mode": cfg.mode}
    try:
        frame = await grab(after, cfg)
        if frame is None:
            details.update(
                verdict="unknown",
                reason="no_frame",
                wait_ms=round((time.monotonic() - started) * 1000),
            )
            logger.warning("tray_clear_check", **details)
            return TrayClearOutcome("unknown", cfg.mode == "enforce", details)
        shown, final = (
            frame,
            tray_clear.judge(frame.gray, cfg, lip=lip_mode, ignore=ignore),
        )
        looks = [final.verdict]
        # Two looks must agree to stop: fingers or motion blur in one frame are not a tray. A
        # second look that cannot be taken makes the result unknown.
        if final.verdict == "blocked":
            second = await grab(frame.arrival + cfg.confirm_delay_s, cfg)
            if second is None:
                looks.append("unknown")
                final = tray_clear.TrayClearScore(
                    "unknown",
                    "no_confirming_frame",
                    final.coverage,
                    final.longest_gap,
                    final.bins_ok,
                    final.bins_used,
                    final.bin_rows,
                    final.bin_contrast,
                )
            else:
                second_score = tray_clear.judge(
                    second.gray, cfg, lip=lip_mode, ignore=ignore
                )
                looks.append(second_score.verdict)
                first_stops = _would_stop(final, lip_mode)
                second_stops = _would_stop(second_score, lip_mode)
                if second_score.verdict != "blocked":
                    # The lip losing the tray in the second look does not clear a platform that
                    # still blocks: an unconfirmed second look keeps a stopping first one.
                    if not (
                        first_stops and second_score.reason == "platform_unconfirmed"
                    ):
                        shown, final = second, second_score
                elif first_stops and not second_stops:
                    # Both looks blocked, but the platform block went away in the second look
                    # and only a shadow lip still blocks: the stop was the platform's alone.
                    shown, final = second, second_score
        details.update(final.summary())
        details.update(
            frame_age_ms=round((shown.arrival - after) * 1000),
            decode_ms=round(shown.decode_ms, 1),
            access_units=shown.access_units,
            looks=looks,
            wait_ms=round((time.monotonic() - started) * 1000),
            frame_shape=list(shown.gray.shape),
        )
    except Exception as exc:
        details.update(
            verdict="unknown",
            reason="error",
            wait_ms=round((time.monotonic() - started) * 1000),
        )
        logger.warning("tray_clear_check_failed", exc_info=exc, **details)
        return TrayClearOutcome("unknown", cfg.mode == "enforce", details)

    log = logger.warning if final.verdict != "clear" else logger.info
    log("tray_clear_check", **details)
    if final.reason == "lip_interrupted" and lip_mode == "shadow":
        logger.warning("shelf_lip_would_trip", **details)
    _record(shown.gray, final, details, cfg)
    return TrayClearOutcome(
        final.verdict, _stops(cfg, final, lip_mode), details, shown.gray
    )


async def _shadow_late_look(
    after: float, first: TrayClearOutcome, phase: Optional[str], cell: Optional[str]
) -> None:
    cfg = check_config()
    try:
        frame = await grab(after + _SHADOW_LATE_LOOK_S, cfg)
        if frame is None:
            return
        result = tray_clear.judge(
            frame.gray,
            cfg,
            lip=_lip_mode(cfg, "late_look"),
            ignore=_ignore(cfg, cell, _lip_mode(cfg, "late_look")),
        )
        if result.verdict != first.verdict:
            details = {
                "phase": phase,
                "first": first.details,
                "late": result.summary(),
                "verdict": f"late_{result.verdict}",
            }
            logger.warning("tray_clear_late_look_disagrees", **details)
            _record(
                frame.gray,
                result,
                {
                    **result.summary(),
                    "source": "late_look",
                    "phase": phase,
                    "first_verdict": first.verdict,
                },
                cfg,
            )
    except Exception as exc:
        logger.warning("tray_clear_late_look_failed", exc_info=exc)


async def check_after_place(
    retracted_at: float, phase: Optional[str], cell: Optional[str] = None
) -> Optional[TrayClearOutcome]:
    """Tool.place's post-retract hook. None when the check is off.

    One frame per place: the platform edge and the shelf lip judge it as far as each is learned,
    and it feeds whichever of them is still learning. Each learns on its own, so a platform edge
    a machine's cells keep from learning never holds up the lip, or the other way round."""
    cfg = check_config()
    if cfg.mode == "off":
        return None
    # Switched on by a config write that did not restart the API.
    register_health()
    cfg = _sync_pose(cfg)
    after = retracted_at + cfg.settle_s
    started = time.monotonic()
    try:
        outcome = await asyncio.wait_for(
            check_now(after=after, source="place", phase=phase, cell=cell),
            PLACE_CHECK_BUDGET_S,
        )
    except asyncio.TimeoutError:
        # The Tool abandons the check at TRAY_CLEAR_CHECK_TIMEOUT_S and drops it; ending first
        # lets the place count toward the inactive report.
        details = {
            "source": "place",
            "phase": phase,
            "mode": cfg.mode,
            "verdict": "unknown",
            "reason": "timeout",
            "wait_ms": round((time.monotonic() - started) * 1000),
        }
        logger.warning("tray_clear_check", **details)
        outcome = TrayClearOutcome("unknown", cfg.mode == "enforce", details)
    global _place_seq
    _place_seq += 1
    learning = is_calibrated(cfg) is False
    # A frame that tripped either check, in either look, never teaches either one.
    teaches = outcome.verdict != "blocked" and "blocked" not in (
        outcome.details.get("looks") or ()
    )
    if cfg.shelf_lip_check != "enforce":
        _cell_pending.clear()
    if cell is not None and outcome.verdict == "blocked":
        _cell_pending.pop(cell, None)
    if learning is False and cell is not None and outcome.verdict != "blocked":
        _note_cell(cell, outcome, cfg, teaches)
    if outcome.gray is not None and teaches:
        if learning:
            await _learn_platform(outcome, cfg)
        if cfg.shelf_lip_check != "off" and tray_clear.lip_calibrated(cfg) is False:
            await _learn_lip(outcome.gray, cfg)
    _track_place_outcome(outcome, cfg)
    if cfg.mode == "shadow" and learning is False:
        if outcome.verdict == "blocked":
            logger.warning("tray_left_on_tool_would_trip", **outcome.details)
        _spawn(_shadow_late_look(retracted_at, outcome, phase, cell))
    # Mode, lip mode and the cells' backgrounds all feed health; re-read them every place.
    _report_health()
    return outcome


def _note_cell(cell: str, outcome: TrayClearOutcome, cfg: Any, unblocked: bool) -> None:
    """Learn the platform bins a cell's own background hides (a shelf peg behind the edge, the
    lit cabinet below on an irregularly spaced shelf, ambient light), never a tray.

    A cell's first clear place notes its failing bins, or none when it shows more than
    MAX_CELL_WEAK_BINS, and the cell keeps that in every lip mode. Only an enforced lip, which
    judged a place the platform blocked as clear, teaches more (into cell_lip_bins, applied while
    it stays enforced): such a place, with no tray in either look, waits for a second one whose
    failing bins match it, and those join the cell's background. A clean place, a blocked one, a
    lip no longer enforced or PENDING_MAX_AGE places drop a waiting one."""
    bad = {int(b) for b in outcome.details.get("bad_bins") or []}
    if outcome.details.get("reason") != "platform_unconfirmed":
        _cell_pending.pop(cell, None)
        if outcome.verdict != "clear" or cell in cfg.cell_weak_bins:
            return
        weak = sorted(bad) if len(bad) <= MAX_CELL_WEAK_BINS else []

        def note(draft: Any) -> None:
            draft.robot.tool.tray_clear_check.cell_weak_bins = {
                **draft.robot.tool.tray_clear_check.cell_weak_bins,
                cell: weak,
            }

        update_root_config(note)
        if weak:
            logger.info("tray_clear_cell_weak_bins", cell=cell, bins=weak)
        return
    lip = outcome.details.get("lip") or {}
    if (
        unblocked is False
        or cfg.shelf_lip_check != "enforce"
        or lip.get("verdict") != "clear"
    ):
        return
    waiting = _cell_pending.get(cell)
    if (
        waiting is None
        or _place_seq - waiting[1] > PENDING_MAX_AGE
        or len(waiting[0] | bad) == 0
        or len(waiting[0] & bad) / len(waiting[0] | bad) < PENDING_MATCH
    ):
        _cell_pending[cell] = (bad, _place_seq)
        return
    del _cell_pending[cell]
    extra = sorted(
        (set(cfg.cell_lip_bins.get(cell, ())) | (waiting[0] & bad))
        - set(cfg.cell_weak_bins.get(cell, ()))
    )

    def learn(draft: Any) -> None:
        draft.robot.tool.tray_clear_check.cell_lip_bins = {
            **draft.robot.tool.tray_clear_check.cell_lip_bins,
            cell: extra,
        }

    update_root_config(learn)
    logger.info("tray_clear_cell_lip_bins", cell=cell, bins=extra)


def _unjudged_cells(cfg: Any) -> int:
    """Cells whose own background leaves the platform too few bins to judge."""
    if is_calibrated(cfg) is False:
        return 0
    usable = [
        i
        for i, contrast in enumerate(cfg.edge_contrast)
        if contrast >= 2 * cfg.min_contrast
    ]
    least = max(4, cfg.bins // 2)
    cells = set(cfg.cell_weak_bins) | set(cfg.cell_lip_bins)
    return sum(
        1
        for cell in cells
        if len(
            set(usable)
            - set(cfg.cell_weak_bins.get(cell, ()))
            - set(cfg.cell_lip_bins.get(cell, ()))
        )
        < least
    )


async def _fit_and_save(
    frames: list[np.ndarray], cfg: Any, source: str
) -> dict[str, Any]:
    """Fit the edge to `frames` and store it, only when every frame then scores clear: frames
    that disagree (a tray or hand in some, the tool moving) give per-bin medians that fit none."""
    result = await asyncio.to_thread(tray_clear.calibrate, frames, cfg)
    if result is None:
        return {"calibrated": False, "reason": "no_edge", "frames": len(frames)}
    rows, contrast = result
    candidate = cfg.model_copy(update={"edge_rows": rows, "edge_contrast": contrast})
    scores = [tray_clear.score(gray, candidate) for gray in frames]
    coverage = [round(s.coverage, 3) for s in scores]
    verdicts = [s.verdict for s in scores]
    if any(verdict != "clear" for verdict in verdicts):
        logger.warning(
            "tray_clear_calibration_rejected",
            source=source,
            coverage=coverage,
            verdicts=verdicts,
        )
        return {
            "calibrated": False,
            "reason": "frames_disagree",
            "frames": len(frames),
            "coverage": coverage,
            "verdicts": verdicts,
        }

    pose = _pose()

    def apply(draft: Any) -> None:
        draft.robot.tool.tray_clear_check.edge_rows = rows
        draft.robot.tool.tray_clear_check.edge_contrast = contrast
        # Cells' weak bins were taken against the edge being replaced.
        draft.robot.tool.tray_clear_check.cell_weak_bins = {}
        draft.robot.tool.tray_clear_check.cell_lip_bins = {}
        draft.robot.tool.tray_clear_check.learned_pose = pose

    update_root_config(apply)
    _cell_pending.clear()
    cfg = check_config()
    logger.info(
        "tray_clear_calibrated",
        source=source,
        edge_rows=rows,
        edge_contrast=contrast,
        coverage=coverage,
    )
    _record(frames[-1], scores[-1], {**scores[-1].summary(), "source": source}, cfg)
    _report_health()
    return {
        "calibrated": True,
        "frames": len(frames),
        "edge_rows": rows,
        "edge_contrast": contrast,
        "coverage": coverage,
        "verdicts": verdicts,
    }


async def _fit_lip(
    frames: list[np.ndarray], cfg: Any, source: str
) -> Optional[dict[str, list[float]]]:
    """The shelf lip fitted to post-place `frames`, or None when they show no lip or do not all
    score clear against it (a tray standing proud of its cell in one of them)."""
    fields = await asyncio.to_thread(tray_clear.calibrate_lip, frames, cfg)
    if fields is None:
        logger.warning("tray_clear_lip_not_learned", source=source, reason="no_lip")
        return None
    candidate = cfg.model_copy(update=fields)
    scores = [tray_clear.score_lip(gray, candidate) for gray in frames]
    if any(score.verdict != "clear" for score in scores):
        logger.warning(
            "tray_clear_lip_not_learned",
            source=source,
            reason="frames_disagree",
            coverage=[round(score.coverage, 3) for score in scores],
        )
        return None
    return fields


async def _learn_lip(gray: np.ndarray, cfg: Any) -> None:
    """On a machine whose edge is calibrated, learn the shelf lip from clear post-place frames;
    the edge keeps protecting places meanwhile."""
    _lip_learning.append(gray)
    if len(_lip_learning) < LEARN_FRAMES:
        return
    try:
        fields = await _fit_lip(list(_lip_learning), cfg, "learn")
    except Exception as exc:
        logger.warning("tray_clear_lip_learn_failed", exc_info=exc)
        return
    if fields is None:
        return

    pose = _pose()

    def apply(draft: Any) -> None:
        for key, value in fields.items():
            setattr(draft.robot.tool.tray_clear_check, key, value)
        draft.robot.tool.tray_clear_check.learned_pose = pose

    update_root_config(apply)
    _lip_learning.clear()
    logger.info("tray_clear_lip_learned", **fields)


async def _learn_platform(outcome: TrayClearOutcome, cfg: Any) -> None:
    """Before the edge is calibrated, keep each post-place frame and fit the edge once the last
    LEARN_FRAMES of them agree. A frame with a tray on the tool fails the fit's own check, and the
    window slides past it. Marks the outcome as learning: nothing can be judged against the edge
    yet, and the place never stops the robot on it."""
    global _failed_fits
    _learning.append(outcome.gray)
    details = outcome.details
    details.update(
        # A full window of rejected fits means the edge cannot be learned from these frames (a
        # covered or misaimed camera, or cells too unlike each other): from then on learning
        # places count toward the inactive report, instead of reading as a camera that just has
        # nothing to judge by yet.
        reason="learning" if _failed_fits < LEARN_FRAMES else "learning_stuck",
        learned=len(_learning),
    )
    if len(_learning) == LEARN_FRAMES:
        try:
            result = await _fit_and_save(list(_learning), cfg, "learn")
        except Exception as exc:
            logger.warning("tray_clear_learn_failed", exc_info=exc)
            result = {"calibrated": False, "reason": "error"}
        details["calibration"] = (
            result.get("reason", "saved") if result["calibrated"] is False else "saved"
        )
        if result["calibrated"] is True:
            _learning.clear()
            _failed_fits = 0
            details["reason"] = "learning"
        else:
            _failed_fits += 1
    _report_health()


def forget_calibration() -> None:
    """Drop the stored edge and lip so the next LEARN_FRAMES places learn them again."""

    def apply(draft: Any) -> None:
        draft.robot.tool.tray_clear_check.edge_rows = []
        draft.robot.tool.tray_clear_check.edge_contrast = []
        for key in tray_clear.LIP_FIELDS:
            setattr(draft.robot.tool.tray_clear_check, key, [])
        draft.robot.tool.tray_clear_check.cell_weak_bins = {}
        draft.robot.tool.tray_clear_check.cell_lip_bins = {}
        draft.robot.tool.tray_clear_check.learned_pose = {}

    global _failed_fits
    update_root_config(apply)
    _learning.clear()
    _lip_learning.clear()
    _cell_pending.clear()
    _failed_fits = 0
    logger.info("tray_clear_calibration_forgotten")
    _report_health()


async def calibrate(frame_count: int = 9, spacing_s: float = 0.25) -> dict[str, Any]:
    """Measure the empty tool's edge from frames taken now and store it in the config. The
    operator confirms the tool is empty and retracted; no axis moves."""
    cfg = check_config()
    frames: list[np.ndarray] = []
    after = time.monotonic()
    for _ in range(frame_count):
        frame = await grab(after, cfg)
        if frame is None:
            break
        frames.append(frame.gray)
        after = frame.arrival + spacing_s
    if len(frames) < max(3, frame_count // 2):
        return {"calibrated": False, "reason": "no_frames", "frames": len(frames)}
    global _failed_fits
    result = await _fit_and_save(frames, cfg, "calibrate")
    if result["calibrated"] is True:
        _learning.clear()
        _failed_fits = 0
    return result


def annotated_jpeg(check: _LastCheck) -> bytes:
    image = tray_clear.annotate(check.gray, check_config(), check.score)
    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if ok is False:
        raise RuntimeError("JPEG encode failed")
    return buffer.tobytes()
