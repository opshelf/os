"""Grip event records (motion log kind "grip") for studying the physics of gripping and calibration.

Tracking only: no verdict, motion order or failure depends on anything here, and every failure
here is swallowed. The only bus reads are the bounded hold snapshots of a pick grip and a place
release and the bounded gripper samples during a pick or place retract. With robot.telemetry off
(motion_log.ENABLED) a GripEvent reads nothing and writes nothing; check() still runs its verdict.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from hardware.motors import motion_log
from hardware.motors.servo import GripObject, GripState

from openshelf_os.correlation import correlation_id_var

logger = logging.getLogger(__name__)

HOLD_AXES = (("x", "_mx"), ("z", "_mg"))
CACHED_AXES = (("x", "_mx"), ("y", "_my"), ("z", "_mg"), ("s", "_ms"), ("r", "_mr"))
RETRACT_SAMPLE_PERIOD_S = 0.1
RETRACT_SAMPLE_TIMEOUT_S = 0.05
# Reads attempted, answered or not; a gripper that stops answering is left alone after a few.
RETRACT_SAMPLE_MAX = 40
RETRACT_SAMPLE_MAX_FAILURES = 3
# A stop waits out the sample in flight (one bounded read plus a port lock wait) before cancelling.
RETRACT_SAMPLER_STOP_TIMEOUT_S = 0.2
# Dense samples over the first RETRACT_DENSE_WINDOW_MM of z travel, where magnet breakaway and a
# finger catching the tray would show (the 100 ms samples come every ~13.5 mm of z). They start
# once z's move trigger is written, so they never interleave with its setup writes. The window
# also ends after RETRACT_DENSE_MAX samples or RETRACT_DENSE_MAX_S, so a z that never moves does
# not keep the bus busy. Shares the failure budget with the 100 ms samples.
RETRACT_DENSE_PERIOD_S = 0.02
RETRACT_DENSE_TIMEOUT_S = 0.03
RETRACT_DENSE_WINDOW_MM = 20.0
RETRACT_DENSE_MAX = 40
RETRACT_DENSE_MAX_S = 1.0
RETRACT_TRIGGER_POLL_S = 0.005
# A z without a trigger time (not a Motor): dense samples start at once.
_NO_TRIGGER = object()
Z_EXTENSION_PARAMS = {"pick": "Z_EXTENSION_PICK", "place": "Z_EXTENSION_PLACE"}
# Per-cell pick-grip width baseline: median of the last GRIP_BASELINE_WINDOW passed grips. A grip
# GRIP_BASELINE_WARN_COUNTS or more off it, once the cell has GRIP_BASELINE_MIN_PRIOR, is logged:
# that rule caught the 3 lb4a-9 back-cell-0 slips with no false alarm in 668 visits (2026-12-13).
GRIP_BASELINE_WINDOW = 10
GRIP_BASELINE_MIN_PRIOR = 3
GRIP_BASELINE_WARN_COUNTS = 2
GRIP_BASELINE_MAX_CELLS = 1024


def _num(value: Any, digits: int = 3) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(value, digits)


def _state_fields(state: GripState) -> dict[str, Any]:
    return {
        "obj": state.obj.name,
        "pos": state.position,
        "cu": state.current,
        "drop": int(state.dropped),
        "act": int(state.activated),
        "flt": state.fault,
        "reseated": True if state.reseated else None,
    }


def trace_fields(trace: Any, prefix: str = "") -> dict[str, Any]:
    """Summary and samples of a servo FingerTrace. Onset is the first non-MOVING sample after
    the first MOVING one, the contact or arrival the command returned on."""
    samples = list(trace.samples)
    moving = next((i for i, s in enumerate(samples) if s[1] == GripObject.MOVING), None)
    onset = (
        None
        if moving is None
        else next((s for s in samples[moving:] if s[1] != GripObject.MOVING), None)
    )
    fields: dict[str, Any] = {
        "cmd": trace.command,
        "cmd_at": round(trace.written_at, 4),
        "stale": int(trace.stale_exit),
        "t_mv": None if moving is None else samples[moving][0],
        "t_on": None if onset is None else onset[0],
        "p_on": None if onset is None else onset[2],
        "p_end": samples[-1][2] if samples else None,
        "t_end": samples[-1][0] if samples else None,
        "cu_max": max((s[3] for s in samples), default=None),
        "tr": [list(s) for s in samples],
    }
    return {prefix + key: value for key, value in fields.items()}


def safe_open_fields(trace: Any) -> dict[str, Any]:
    """Where the fingers stopped on the pick's safe open, before they entered the window."""
    if getattr(trace, "command", None) != "safe_open":
        return {}
    try:
        fields = trace_fields(trace, prefix="so_")
    except Exception:
        logger.debug("safe open trace unreadable", exc_info=True)
        return {}
    return {
        key: fields[key] for key in ("so_t_end", "so_p_end", "so_cu_max", "so_stale")
    }


def tray_clear_fields(outcome: Any) -> dict[str, Any] | None:
    if outcome is None:
        return None
    details = getattr(outcome, "details", None)
    details = details if isinstance(details, dict) else {}
    fields = {
        "v": getattr(outcome, "verdict", None),
        "enf": getattr(outcome, "enforce", None),
        "cov": details.get("coverage"),
        "gap": details.get("longest_gap"),
        "reason": details.get("reason"),
        "age_ms": details.get("frame_age_ms"),
        "looks": details.get("looks"),
    }
    return {key: value for key, value in fields.items() if value is not None}


async def _hold_snapshot(motor: Any, *, position: bool) -> dict[str, float] | None:
    read = getattr(motor, "read_hold_snapshot", None)
    if read is None:
        return None
    try:
        snapshot = await read(position=position)
    except Exception:
        logger.debug("hold snapshot failed", exc_info=True)
        return None
    return snapshot if isinstance(snapshot, dict) else None


class GripBaselines:
    """Recent pick-grip contact positions per cell, in memory. Finger counts are not comparable
    across gripper activations, so a new activation starts every cell afresh."""

    def __init__(self) -> None:
        self._cells: dict[str, deque[int]] = {}
        self._epoch: Any = None

    def observe(
        self, key: str, position: int, epoch: Any, *, keep: bool
    ) -> dict[str, Any]:
        if epoch != self._epoch:
            self._cells.clear()
            self._epoch = epoch
        prior = self._cells.get(key)
        fields: dict[str, Any] = {"nb": 0 if prior is None else len(prior)}
        if prior:
            base = statistics.median(prior)
            fields["base"] = round(base, 1)
            fields["dev"] = round(position - base, 1)
        if keep is True:
            if prior is None:
                if len(self._cells) >= GRIP_BASELINE_MAX_CELLS:
                    self._cells.pop(next(iter(self._cells)))
                prior = self._cells[key] = deque(maxlen=GRIP_BASELINE_WINDOW)
            prior.append(position)
        return fields


def _baseline_key(fields: dict[str, Any]) -> str | None:
    cell = fields.get("cell")
    if isinstance(cell, str):
        return cell
    target = fields.get("tgt")
    if not isinstance(target, dict) or None in (target.get("x"), target.get("y")):
        return None
    return f"{target['x']:.1f}/{target['y']:.1f}/{target.get('s')}"


class _Series:
    """Gripper samples [t_ms, obj, pos, cu, drop, z, stage] of one sampler phase. t_ms (from
    rs_at) is when the gripper read completed; z and stage are the positions their own wait
    loops last cached (z every ~40 ms), not read with the sample, so consecutive rows can repeat
    a z. For z at a row, join rs_at + t_ms to the mono of z's `sample` records."""

    def __init__(self) -> None:
        self.samples: list[list[Any]] = []
        self.failures = 0
        self.skipped = 0

    def fields(self, key: str) -> dict[str, Any]:
        if not self.samples and not self.failures:
            return {}
        return {
            key: self.samples,
            f"{key}_fail": self.failures or None,
            f"{key}_skip": self.skipped or None,
        }


class GripEvent:
    """One grip record. Built before the reads it describes, so a failure still writes it."""

    def __init__(
        self,
        tool: Any,
        label: str,
        *,
        op: str | None = None,
        coordinate: Any = None,
        loaded: bool | None = None,
        stage_extension_mm: float | None = None,
        hold: bool = False,
        baseline: bool = False,
    ) -> None:
        self.tool = tool
        self.label = label
        self.phase: str | None = None
        self.op = op
        self.coordinate = coordinate
        self.loaded = loaded
        self.stage_extension_mm = stage_extension_mm
        self.enabled = motion_log.ENABLED
        self.hold = hold and self.enabled
        self.baseline = baseline
        self.created_at = time.monotonic()
        self.extra: dict[str, Any] = {}
        self._hold_before: dict[str, dict[str, float] | None] = {}
        self._cached_before: dict[str, float | None] = {}
        self._hold_s = 0.0
        self.coarse = _Series()
        self.dense = _Series()
        self._failures_in_a_row = 0

    async def hold_before(self) -> None:
        """Following error of x and z just before the finger command (one read each)."""
        if self.hold is False:
            return
        started = time.monotonic()
        try:
            for axis, attr in HOLD_AXES:
                motor = getattr(self.tool, attr, None)
                if motor is None:
                    continue
                self._cached_before[axis] = _num(_cached_position(motor))
                self._hold_before[axis] = await _hold_snapshot(motor, position=False)
        except Exception:
            logger.debug("hold snapshot failed", exc_info=True)
        self._hold_s += time.monotonic() - started

    async def hold_after(self) -> None:
        """Following error and actual position of x and z once the fingers stopped (two reads
        each), skipped for an axis whose first read failed."""
        if self.hold is False:
            return
        started = time.monotonic()
        try:
            for axis, attr in HOLD_AXES:
                before = self._hold_before.get(axis)
                if before is None:
                    continue
                after = await _hold_snapshot(
                    getattr(self.tool, attr, None), position=True
                )
                if after is None:
                    continue
                cached = self._cached_before.get(axis)
                self.extra.update(
                    {
                        f"fe_{axis}0": before["fe"],
                        f"fe_{axis}1": after["fe"],
                        f"dfb_{axis}": round(after["fb"] - before["fb"], 4),
                        f"{axis}1": after["pos"],
                        f"d{axis}": None
                        if cached is None
                        else round(after["pos"] - cached, 3),
                    }
                )
        except Exception:
            logger.debug("hold snapshot failed", exc_info=True)
        self._hold_s += time.monotonic() - started
        self.extra["hold_ms"] = round(self._hold_s * 1000, 1)

    def check(self, state: GripState, verify: Callable[[GripState], None]) -> None:
        """Run an existing verdict and record it, before any exception propagates."""
        try:
            verify(state)
        except Exception as exc:
            self.emit(state, exc)
            raise
        self.emit(state)

    def emit(
        self,
        state: GripState | None = None,
        exc: BaseException | None = None,
        **extra: Any,
    ) -> None:
        if self.enabled is False:
            return
        try:
            fields = self._fields(state, exc)
            if self.baseline is True:
                fields.update(self._baseline_fields(fields, state, exc))
            motion_log.MOTION_LOG.write("grip", **fields, **extra)
        except Exception:
            logger.debug("grip record failed", exc_info=True)

    def _baseline_fields(
        self,
        fields: dict[str, Any],
        state: GripState | None,
        exc: BaseException | None,
    ) -> dict[str, Any]:
        """Where this grip stopped against the cell's recent grips; only a passed grip joins
        them. Tracking only: a grip off its baseline is logged, never failed."""
        try:
            if not isinstance(state, GripState) or state.obj not in (
                GripObject.INNER,
                GripObject.OUTER,
            ):
                return {}
            key = _baseline_key(fields)
            if key is None:
                return {}
            baselines = getattr(self.tool, "_grip_baselines", None)
            if not isinstance(baselines, GripBaselines):
                baselines = GripBaselines()
                self.tool._grip_baselines = baselines
            result = baselines.observe(
                key,
                state.position,
                fields.get("acts"),
                keep=exc is None and state.gripped,
            )
            if (
                result["nb"] >= GRIP_BASELINE_MIN_PRIOR
                and abs(result["dev"]) >= GRIP_BASELINE_WARN_COUNTS
            ):
                logger.warning(
                    "grip off cell baseline: cell=%s pos=0x%02X base=%.1f dev=%+.1f nb=%d",
                    key,
                    state.position,
                    result["base"],
                    result["dev"],
                    result["nb"],
                    extra={"cell": key, "cid": fields.get("cid")},
                )
            return result
        except Exception:
            logger.debug("grip baseline failed", exc_info=True)
            return {}

    def _fields(
        self, state: GripState | None, exc: BaseException | None
    ) -> dict[str, Any]:
        tool = self.tool
        gs = getattr(tool, "_gs", None)
        fields: dict[str, Any] = {
            "lbl": self.label,
            "chk": self.phase if self.phase != self.label else None,
            "op": self.op,
            "ok": exc is None,
            "code": getattr(exc, "failure_code", None),
            "err": None if exc is None else type(exc).__name__,
            "det": 0
            if getattr(tool, "is_grip_detection_enabled", True) is False
            else None,
            "ld": self.loaded,
            "op_pos": getattr(gs, "open_position", None),
            "gf": getattr(gs, "grip_force", None),
            "acts": getattr(gs, "activation_count", None),
            "act_at": _num(getattr(gs, "activated_at", None), 4),
            "cid": correlation_id_var.get(),
        }
        if isinstance(state, GripState):
            fields.update(_state_fields(state))
        trace = getattr(gs, "last_trace", None)
        written_at = getattr(trace, "written_at", None)
        if isinstance(written_at, float) and written_at >= self.created_at:
            fields.update(trace_fields(trace))
        fields.update(self._context_fields())
        fields["ax"] = {
            axis: _num(_cached_position(getattr(tool, attr, None)))
            for axis, attr in CACHED_AXES
            if getattr(tool, attr, None) is not None
        }
        fields["zt"], fields["st"] = self._targets()
        fields.update(self.dense.fields("rd"))
        fields.update(self.coarse.fields("rs"))
        fields.update(self.extra)
        return fields

    def _context_fields(self) -> dict[str, Any]:
        provider = getattr(self.tool, "_operation_context_provider", None)
        context = provider() if provider is not None else {}
        if not isinstance(context, dict):
            context = {}
        phase = context.get("phase")
        if phase is None:
            phase_provider = getattr(self.tool, "_phase_provider", None)
            phase = phase_provider() if phase_provider is not None else None
        fields: dict[str, Any] = {"command": context.get("command"), "phase": phase}
        cell = context.get("target_cell")
        if isinstance(cell, dict):
            side = str(cell.get("side") or "?")[:1].upper()
            fields["cell"] = f"{side}:{cell.get('shelf_idx')}:{cell.get('cell_idx')}"
        coordinate = self.coordinate
        if coordinate is None:
            coordinate = context.get("target_coordinate")
        get = (
            coordinate.get
            if isinstance(coordinate, dict)
            else lambda key: getattr(coordinate, key, None)
        )
        if coordinate is not None:
            fields["tgt"] = {
                "x": _num(get("x")),
                "y": _num(get("y")),
                "s": get("s"),
                "zo": _num(get("z_offset")),
            }
        return fields

    def _targets(self) -> tuple[float | None, float | None]:
        """z and stage extension targets: computed from the parameters for a shelf pick or
        place, else the last commanded target of each motor."""
        tool = self.tool
        z_target = getattr(getattr(tool, "_mg", None), "_move_target_position", None)
        stage_target = getattr(
            getattr(tool, "_ms", None), "_move_target_position", None
        )
        parameters = getattr(getattr(tool, "_params", None), "parameters", None)
        z_param = Z_EXTENSION_PARAMS.get(self.op or "")
        if z_param is not None and parameters is not None:
            base = getattr(parameters, z_param, None)
            offset = getattr(self.coordinate, "z_offset", 0.0)
            if _num(base) is not None and _num(offset) is not None:
                z_target = base + offset
            if self.stage_extension_mm is not None:
                stage_target = self.stage_extension_mm
            else:
                side = getattr(self.coordinate, "s", 0)
                stage_target = getattr(
                    parameters,
                    "STAGE_EXTENSION_SHELF_FRONT"
                    if side == 0
                    else "STAGE_EXTENSION_SHELF_BACK",
                    stage_target,
                )
        return _num(z_target), _num(stage_target)

    @property
    def samples(self) -> list[list[Any]]:
        return self.coarse.samples

    @property
    def sample_failures(self) -> int:
        return self.coarse.failures

    @property
    def samples_skipped(self) -> int:
        return self.coarse.skipped

    @contextlib.asynccontextmanager
    async def sampling_gripper(self, *, dense: bool = True, coarse: bool = True):
        """Sample the gripper while the body runs: every RETRACT_DENSE_PERIOD_S over the first
        RETRACT_DENSE_WINDOW_MM of z travel (`dense`), then every RETRACT_SAMPLE_PERIOD_S
        (`coarse`) until the body ends. A failing body writes the record with its exception
        before it propagates."""
        if self.enabled is False:
            yield
            return
        stop = asyncio.Event()
        task: asyncio.Task[None] | None = None
        with contextlib.suppress(Exception):
            # z before the body starts it: a cached position read later may already have moved.
            z = getattr(self.tool, "_mg", None)
            z_start = _num(_cached_position(z))
            task = asyncio.ensure_future(
                self._sample(
                    stop,
                    z_start if dense else None,
                    coarse,
                    getattr(z, "_move_triggered_at", _NO_TRIGGER),
                )
            )
        try:
            yield
        except asyncio.CancelledError:
            if task is not None:
                task.cancel()
            raise
        except Exception as exc:
            await self._stop_sampler(task, stop)
            self.emit(exc=exc)
            raise
        await self._stop_sampler(task, stop)

    async def _stop_sampler(
        self, task: asyncio.Task[None] | None, stop: asyncio.Event
    ) -> None:
        if task is None:
            return
        stop.set()
        with contextlib.suppress(Exception):
            await asyncio.wait({task}, timeout=RETRACT_SAMPLER_STOP_TIMEOUT_S)
        if not task.done():
            task.cancel()

    async def _sample(
        self,
        stop: asyncio.Event,
        z_start: float | None,
        coarse: bool,
        z_triggered_at: Any = None,
    ) -> None:
        tool = self.tool
        read = getattr(getattr(tool, "_gs", None), "read_state_bounded", None)
        if read is None:
            return
        z = getattr(tool, "_mg", None)
        started = time.monotonic()
        self.extra["rs_at"] = round(started, 4)
        if z_start is not None:
            if z_triggered_at is None or isinstance(z_triggered_at, float):
                # Until z's trigger lands: its move setup holds the shared port until then.
                while (
                    getattr(z, "_move_triggered_at", z_triggered_at) == z_triggered_at
                    and not stop.is_set()
                    and time.monotonic() - started < RETRACT_DENSE_MAX_S
                ):
                    await asyncio.sleep(RETRACT_TRIGGER_POLL_S)

            def left_window() -> bool:
                position = _cached_position(z)
                return (
                    time.monotonic() - started >= RETRACT_DENSE_MAX_S
                    or not isinstance(position, (int, float))
                    or abs(position - z_start) >= RETRACT_DENSE_WINDOW_MM
                )

            await self._sample_series(
                stop,
                read,
                started,
                self.dense,
                period=RETRACT_DENSE_PERIOD_S,
                timeout=RETRACT_DENSE_TIMEOUT_S,
                cap=RETRACT_DENSE_MAX,
                done=left_window,
            )
        if coarse:
            await self._sample_series(
                stop,
                read,
                started,
                self.coarse,
                period=RETRACT_SAMPLE_PERIOD_S,
                timeout=RETRACT_SAMPLE_TIMEOUT_S,
                cap=RETRACT_SAMPLE_MAX,
            )

    async def _sample_series(
        self,
        stop: asyncio.Event,
        read: Callable[[float], Any],
        started: float,
        series: _Series,
        *,
        period: float,
        timeout: float,
        cap: int,
        done: Callable[[], bool] | None = None,
    ) -> None:
        tool = self.tool
        z = getattr(tool, "_mg", None)
        stage = getattr(tool, "_ms", None)
        next_at = time.monotonic() + period
        while (
            len(series.samples) + series.failures < cap
            and self._failures_in_a_row < RETRACT_SAMPLE_MAX_FAILURES
            and not stop.is_set()
            and (done is None or done() is False)
        ):
            delay = next_at - time.monotonic()
            if delay > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), delay)
            if stop.is_set():
                return
            try:
                state = await read(timeout)
                series.samples.append(
                    [
                        round((time.monotonic() - started) * 1000),
                        int(state.obj),
                        state.position,
                        state.current,
                        int(state.dropped),
                        _num(_cached_position(z)),
                        _num(_cached_position(stage)),
                    ]
                )
                self._failures_in_a_row = 0
            except Exception:
                logger.debug("retract gripper sample failed", exc_info=True)
                series.failures += 1
                self._failures_in_a_row += 1
            next_at += period
            overrun = time.monotonic() - next_at
            if overrun > 0:
                # A slow read covered the next tick(s): skip them instead of reading back to back.
                skipped = int(overrun / period) + 1
                series.skipped += skipped
                next_at += skipped * period


def _cached_position(motor: Any) -> Any:
    """Motor.position_mm() without the call, so a test double never hands back a coroutine."""
    return getattr(motor, "_cur_pos", None)
