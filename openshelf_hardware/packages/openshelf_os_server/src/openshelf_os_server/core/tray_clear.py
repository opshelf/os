"""Tray clear check: the API half. Grabs post-retract frames from the tool camera, scores them with
openshelf_os.tray_clear, saves evidence for tuning and tells the Tool whether to stop."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from openshelf_os import tray_clear
from openshelf_os.runtime_state import RuntimeStatePaths
from openshelf_os_server.core.camera import (
    DecodedFrame,
    ToolCameraStreamManager,
    camera_registry,
    start_camera_stream_by_id,
)
from openshelf_os_server.core.logging_config import get_logger
from openshelf_os_server.settings import get_root_config, update_root_config

logger = get_logger(__name__)

TOOL_CAMERA_ID = "tool"
# In shadow, a second look this long after the retract shows whether settle_s outlasts the
# camera's latency: a verdict that changes between the two frames means the first was too early.
_SHADOW_LATE_LOOK_S = 1.5


@dataclass
class TrayClearOutcome:
    verdict: tray_clear.Verdict
    enforce: bool
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class _LastCheck:
    gray: np.ndarray
    score: tray_clear.TrayClearScore
    details: dict[str, Any]


_last_check: Optional[_LastCheck] = None
_lease_task: Optional[asyncio.Task] = None
_background: set[asyncio.Task] = set()


def check_config() -> Any:
    return get_root_config().robot.tool.tray_clear_check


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
    _spawn(_save_evidence_async(gray, details, cfg.max_saved_frames))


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
) -> TrayClearOutcome:
    """Judge the first frame received after `after` (default: now). Never raises for a camera or
    scoring problem: those return `unknown`."""
    cfg = check_config()
    started = time.monotonic()
    after = started if after is None else after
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
        shown, final = frame, tray_clear.score(frame.gray, cfg)
        looks = [final.verdict]
        # Two looks must agree to stop: fingers or motion blur in one frame are not a tray. A
        # second look that cannot be taken makes the result unknown.
        if final.verdict == "blocked" and cfg.confirm_delay_s > 0:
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
                second_score = tray_clear.score(second.gray, cfg)
                looks.append(second_score.verdict)
                if second_score.verdict != "blocked":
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
    _record(shown.gray, final, details, cfg)
    return TrayClearOutcome(final.verdict, cfg.mode == "enforce", details)


async def _shadow_late_look(
    after: float, first: TrayClearOutcome, phase: Optional[str]
) -> None:
    cfg = check_config()
    try:
        frame = await grab(after + _SHADOW_LATE_LOOK_S, cfg)
        if frame is None:
            return
        result = tray_clear.score(frame.gray, cfg)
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
    retracted_at: float, phase: Optional[str]
) -> Optional[TrayClearOutcome]:
    """Tool.place's post-retract hook. None when the check is off."""
    cfg = check_config()
    if cfg.mode == "off":
        return None
    outcome = await check_now(
        after=retracted_at + cfg.settle_s, source="place", phase=phase
    )
    if cfg.mode == "shadow":
        if outcome.verdict == "blocked":
            logger.warning("tray_left_on_tool_would_trip", **outcome.details)
        _spawn(_shadow_late_look(retracted_at, outcome, phase))
    return outcome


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
    result = await asyncio.to_thread(tray_clear.calibrate, frames, cfg)
    if result is None:
        return {"calibrated": False, "reason": "no_edge", "frames": len(frames)}
    rows, contrast = result
    # The calibration must pass its own frames before it replaces the stored one: frames that
    # disagree (a tray or hand in some, the tool moving) give per-bin medians that fit none.
    candidate = cfg.model_copy(update={"edge_rows": rows, "edge_contrast": contrast})
    scores = [tray_clear.score(gray, candidate) for gray in frames]
    coverage = [round(s.coverage, 3) for s in scores]
    verdicts = [s.verdict for s in scores]
    if any(verdict != "clear" for verdict in verdicts):
        logger.warning(
            "tray_clear_calibration_rejected", coverage=coverage, verdicts=verdicts
        )
        return {
            "calibrated": False,
            "reason": "frames_disagree",
            "frames": len(frames),
            "coverage": coverage,
            "verdicts": verdicts,
        }

    def apply(draft: Any) -> None:
        draft.robot.tool.tray_clear_check.edge_rows = rows
        draft.robot.tool.tray_clear_check.edge_contrast = contrast

    update_root_config(apply)
    cfg = check_config()
    logger.info(
        "tray_clear_calibrated",
        edge_rows=rows,
        edge_contrast=contrast,
        coverage=coverage,
    )
    _record(
        frames[-1], scores[-1], {**scores[-1].summary(), "source": "calibrate"}, cfg
    )
    return {
        "calibrated": True,
        "frames": len(frames),
        "edge_rows": rows,
        "edge_contrast": contrast,
        "coverage": coverage,
        "verdicts": verdicts,
    }


def annotated_jpeg(check: _LastCheck) -> bytes:
    image = tray_clear.annotate(check.gray, check_config(), check.score)
    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if ok is False:
        raise RuntimeError("JPEG encode failed")
    return buffer.tobytes()
