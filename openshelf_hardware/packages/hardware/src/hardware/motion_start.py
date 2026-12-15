"""Space out motion starts so drives do not add their acceleration peaks on the 24 V input.

Each start draws acceleration current through the control board's one 24 V input (pcb-ctrl
J12), and several axes starting in the same instant add their peaks. A worn contact on that
path that sags under the summed peak is a suspect in the lb4a-9 power cuts (2026-12), so every
motion-start write (a motor's trigger, the gripper's preset commands) goes through start_slot().

Two holds:
  - Every start, from any source, lands at least MIN_START_GAP_S after the previous start's
    write returned. Concurrent starts queue in arrival order.
  - A start on one of RAMP_HOLD_MOTORS (the heavy axes) also waits until every *other* one of
    them has finished its acceleration ramp, but no longer than MAX_RAMP_HOLD_S after that
    motor started. Ramp time comes from the move's rpm and acceleration (ramp_time_s); a start
    that does not know it (homing) counts as a full MAX_RAMP_HOLD_S. Drive current, and the
    power drawn from the bus, is highest late in the ramp, so this keeps those peaks from
    stacking. A motor that stops early still holds the others until its ramp time is up.
    A start waiting on a ramp does not hold the queue: other sources keep starting.

Stops never pass through here: a stop must never wait behind a start.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import weakref
from collections.abc import AsyncGenerator

MIN_START_GAP_S = 0.010
# Motors whose acceleration ramps must not overlap each other.
RAMP_HOLD_MOTORS = frozenset({"x_axis", "y_axis", "z_axis", "door"})
# The longest a ramp holds the other RAMP_HOLD_MOTORS, from the moment it started.
MAX_RAMP_HOLD_S = 0.300

LOG = logging.getLogger(__name__)

# One lock per event loop: an asyncio.Lock binds to the loop that first waits on it.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
# time.monotonic() when the last start's write returned (or failed), None before the first.
_last_start: float | None = None
# Per RAMP_HOLD_MOTORS source: time.monotonic() until which its ramp holds the others.
_ramp_until: dict[str, float] = {}


def ramp_time_s(rpm: float, accel_ms_per_krpm: float) -> float:
    """Seconds a drive takes to reach `rpm` at an acceleration given in ms per 1000 rpm."""
    return max(0.0, float(accel_ms_per_krpm) * float(rpm) / 1_000_000.0)


def reset() -> None:
    """Forget every recorded start; for tests."""
    global _last_start
    _last_start = None
    _ramp_until.clear()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _locks[loop] = lock
    return lock


def _ramps_clear_at(source: str) -> float:
    """When every other ramp-hold motor's ramp ends (0.0 if none is ramping)."""
    return max(
        (until for other, until in _ramp_until.items() if other != source), default=0.0
    )


async def _sleep_until(deadline: float) -> None:
    # asyncio may wake a timer a clock tick early; loop until the deadline has passed.
    while (remaining := deadline - time.monotonic()) > 0:
        await asyncio.sleep(remaining)


async def _wait_for_other_ramps(ramp_source: str) -> None:
    """Sleep, without the lock, until no other ramp-hold motor is accelerating."""
    clear_at = _ramps_clear_at(ramp_source)
    held_s = clear_at - time.monotonic()
    if held_s > 0:
        LOG.debug(
            "Motion start held for another axis's acceleration ramp",
            extra={"source": ramp_source, "held_ms": round(held_s * 1000, 1)},
        )
        await _sleep_until(clear_at)


@contextlib.asynccontextmanager
async def _queue_turn(ramp_source: str | None) -> AsyncGenerator[None, None]:
    """Hold the start queue's lock, taken only once no other ramp-hold motor is accelerating.

    The ramp wait happens without the lock, so other sources keep starting meanwhile. Another
    ramp-hold motor can take the lock and start during that wait: then the lock goes back and
    the wait repeats for the new ramp, rather than holding the queue up for it.
    """
    lock = _lock()
    while True:
        if ramp_source is not None:
            await _wait_for_other_ramps(ramp_source)
        await lock.acquire()
        if ramp_source is None or _ramps_clear_at(ramp_source) <= time.monotonic():
            break
        lock.release()
    try:
        yield
    finally:
        lock.release()


async def _wait_for_start_gap(source: str | None) -> None:
    """Sleep until MIN_START_GAP_S has passed since the last start; call with the lock held."""
    if _last_start is None:
        return
    gap_until = _last_start + MIN_START_GAP_S
    held_s = gap_until - time.monotonic()
    if held_s > 0:
        LOG.debug(
            "Motion start held for the start gap",
            extra={"source": source, "held_ms": round(held_s * 1000, 1)},
        )
        await _sleep_until(gap_until)


@contextlib.asynccontextmanager
async def start_slot(
    source: str | None, ramp_s: float | None = None
) -> AsyncGenerator[None, None]:
    """Hold until this start may go, then run the start write.

    Wrap only the write that starts motion. The slot is held until that write returns, so the
    next start is sent at least MIN_START_GAP_S after this one reached the drive. A write that
    raises still counts as a start: it may have landed. `ramp_s` is this move's acceleration
    time (ramp_time_s), used only when `source` is in RAMP_HOLD_MOTORS; None means unknown.
    """
    global _last_start
    ramp_source = source if source in RAMP_HOLD_MOTORS else None
    async with _queue_turn(ramp_source):
        await _wait_for_start_gap(source)
        try:
            yield
        finally:
            _last_start = time.monotonic()
            if ramp_source is not None:
                hold_s = (
                    MAX_RAMP_HOLD_S if ramp_s is None else min(ramp_s, MAX_RAMP_HOLD_S)
                )
                _ramp_until[ramp_source] = _last_start + hold_s
