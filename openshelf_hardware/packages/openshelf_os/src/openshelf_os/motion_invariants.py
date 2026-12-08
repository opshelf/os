"""Physical invariants watched while the tool moves, and the one trip path they share.

A monitor that sees its invariant broken sets the TripLatch. Every tool axis consults the latch
through Motor.set_abort_check: at move entry, each wait-loop iteration and before a safety resume.
An axis that finds it set stops (position kept) and raises the latch's exception, which travels
up to the worker as a crash. In shadow mode a monitor only logs what it would have stopped.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from hardware.servo import GripState, Servo

from openshelf_os.exceptions import (
    GRIP_DROPPED_CODE,
    GRIP_IO_BOX_FAILED_CODE,
    GripVerificationError,
    MotionInvariantError,
)

MOTION_BUS_UNRESPONSIVE_CODE = "motion_bus_unresponsive"
AXIS_MOVED_UNEXPECTEDLY_CODE = "axis_moved_unexpectedly"
IO_BOX_NOT_CLEAR_CODE = "io_box_not_clear"
IO_BOX_UNEXPECTED_CHANGE_CODE = "io_box_unexpected_change"

# The IO box guards' occupancy threshold: anything lighter reads as empty.
IO_BOX_OCCUPIED_THRESHOLD_GRAMS = 5.0
# About a second of the 0.1-0.2 s door poll failing while the tool is in the IO box.
IO_DOOR_READ_FAILURE_STREAK = 5

CARRY_SAMPLE_PERIOD_S = 0.1
CARRY_READ_TIMEOUT_S = 0.1
# Two samples: one MOVING or no-contact reading under acceleration is not a lost tray.
CARRY_LOSS_STREAK = 2
# About a second of a silent gripper; read errors alone are no evidence the tray is gone.
CARRY_READ_FAILURE_STREAK = 5
CARRY_SAMPLE_HISTORY = 6


def report_invariant(
    latch: Optional["TripLatch"],
    *,
    mode: str,
    code: str,
    message: str,
    axes: tuple[str, ...],
    details: dict,
    logger: logging.Logger,
) -> None:
    """The one trip path: enforce latches a MotionInvariantError every tool axis stops on; shadow
    logs `<code>_would_trip` with what it saw and lets motion go on."""
    extra = {"code": code, "axes": list(axes), **details}
    if mode == "enforce" and latch is not None:
        logger.error(f"{code}_tripped", extra=extra)
        samples = (dict(details),)
        latch.trip(lambda: MotionInvariantError(message, code=code, axes=axes, samples=samples))
    elif mode != "off":
        logger.warning(f"{code}_would_trip", extra=extra)


class TripLatch:
    """Holds the first trip until a gripper command or a home/recover clears it, so every axis
    of the flow, and its next move, stops on it."""

    def __init__(self) -> None:
        self._make_error: Optional[Callable[[], BaseException]] = None

    @property
    def tripped(self) -> bool:
        return self._make_error is not None

    def trip(self, make_error: Callable[[], BaseException]) -> None:
        if self._make_error is None:
            self._make_error = make_error

    def check(self) -> Optional[BaseException]:
        """A fresh exception per caller: sibling axes each raise their own."""
        return None if self._make_error is None else self._make_error()

    def clear(self) -> None:
        self._make_error = None


class CarryGuard:
    """While the tool carries a confirmed-gripped tray and no gripper command runs, the gripper
    keeps reporting it. Armed after a grip passes its check; disarmed by any finger command."""

    def __init__(
        self,
        servo: Servo,
        latch: TripLatch,
        *,
        mode: str,
        phase: Callable[[], Optional[str]],
        in_io_box: Callable[[], bool],
        moving_axes: Callable[[], tuple[str, ...]],
        logger: logging.Logger,
    ) -> None:
        self._servo = servo
        self._latch = latch
        self.mode = mode
        self._phase = phase
        self._in_io_box = in_io_box
        self._moving_axes = moving_axes
        self._logger = logger
        self._task: Optional[asyncio.Task[None]] = None
        self._armed_at_phase: Optional[str] = None
        self._samples: list[str] = []
        self._sample_count = 0
        self._failed_reads = 0
        self._read_latency_sum = 0.0
        self._read_latency_max = 0.0
        self._armed_at = 0.0

    @property
    def is_armed(self) -> bool:
        return self._task is not None and self._task.done() is False

    def arm(self, label: str) -> None:
        if self.mode == "off":
            return
        self.disarm()
        self._armed_at_phase = self._phase() or label
        self._samples = []
        self._sample_count = 0
        self._failed_reads = 0
        self._read_latency_sum = 0.0
        self._read_latency_max = 0.0
        self._armed_at = time.monotonic()
        self._task = asyncio.get_running_loop().create_task(self._watch(), name="carry-guard")

    def disarm(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        if task.done() is False:
            task.cancel()
        self._log_summary()

    def _log_summary(self) -> None:
        count = self._sample_count
        self._logger.info(
            "grip_watch_carry",
            extra={
                "mode": self.mode,
                "armed_phase": self._armed_at_phase,
                "duration_s": round(time.monotonic() - self._armed_at, 3),
                "samples": self._sample_count,
                "failed_reads": self._failed_reads,
                "read_ms_max": round(self._read_latency_max * 1000, 1) if count else None,
                "read_ms_mean": round(self._read_latency_sum / count * 1000, 1) if count else None,
            },
        )

    async def _watch(self) -> None:
        lost_streak = 0
        failure_streak = 0
        while True:
            started = time.monotonic()
            try:
                state = await self._servo.read_state_bounded(CARRY_READ_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._failed_reads += 1
                failure_streak += 1
                self._remember(f"read failed: {exc}")
                if failure_streak >= CARRY_READ_FAILURE_STREAK:
                    self._trip_bus_unresponsive(failure_streak)
                    return
            else:
                latency = time.monotonic() - started
                self._read_latency_sum += latency
                self._read_latency_max = max(self._read_latency_max, latency)
                self._sample_count += 1
                failure_streak = 0
                self._remember(str(state))
                if state.activated is False:
                    self._trip_grip_lost(state)
                    return
                lost_streak = 0 if state.gripped else lost_streak + 1
                if lost_streak >= CARRY_LOSS_STREAK:
                    self._trip_grip_lost(state)
                    return
            await asyncio.sleep(CARRY_SAMPLE_PERIOD_S)

    def _remember(self, sample: str) -> None:
        self._samples.append(sample)
        if len(self._samples) > CARRY_SAMPLE_HISTORY:
            del self._samples[0]

    def _trip_grip_lost(self, state: GripState) -> None:
        phase = self._phase() or self._armed_at_phase
        failure_code = GRIP_IO_BOX_FAILED_CODE if self._in_io_box() else GRIP_DROPPED_CODE
        message = f"Grip lost in motion during {phase}: {state}"
        self._trip(
            "grip_lost",
            phase,
            lambda: GripVerificationError(message, failure_code=failure_code),
            failure_code=failure_code,
        )

    def _trip_bus_unresponsive(self, failures: int) -> None:
        phase = self._phase() or self._armed_at_phase
        axes = self._moving_axes()
        samples = tuple(self._samples)
        message = f"Gripper stopped answering during {phase} ({failures} reads)"
        self._trip(
            "gripper_unresponsive",
            phase,
            lambda: MotionInvariantError(message, code=MOTION_BUS_UNRESPONSIVE_CODE, axes=axes, samples=samples),
            failure_code=MOTION_BUS_UNRESPONSIVE_CODE,
        )

    def _trip(
        self,
        kind: str,
        phase: Optional[str],
        make_error: Callable[[], BaseException],
        *,
        failure_code: str,
    ) -> None:
        extra = {
            "kind": kind,
            "phase": phase,
            "armed_phase": self._armed_at_phase,
            "failure_code": failure_code,
            "samples": list(self._samples),
            "in_io_box": self._in_io_box(),
        }
        if self.mode == "enforce":
            self._logger.error("grip_watch_tripped", extra=extra)
            self._latch.trip(make_error)
        else:
            self._logger.warning("grip_watch_would_trip", extra=extra)
        # A trip disarms the watch: one carry trips once.
        self._task = None
        self._log_summary()
