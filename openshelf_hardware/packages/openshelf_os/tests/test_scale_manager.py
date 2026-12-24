"""The scale manager's status cache and background poll."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import Mock

import pytest
from hardware.scale.scale_configs import (
    ScaleCalibrationResult,
    ScaleRawRegisters,
    ScaleReading,
    ScaleStatusFlags,
)
from openshelf_os.iobox import scale_manager as scale_manager_module
from openshelf_os.iobox.scale_manager import SCALE_STATUS_FRESH_SECONDS, ScaleManager


def _reading(weight: float, *, stable: bool = True) -> ScaleReading:
    status = int(stable) | (1 << 4)
    return ScaleReading(
        weight=weight,
        decimal_position=0,
        status=ScaleStatusFlags(stable=stable, zero=weight == 0, overload=False, valid=True, raw=status),
        raw_registers=ScaleRawRegisters(weight_hi=0, weight_lo=0, decimals=0, status=status),
    )


class FakeScale:
    """Stands in for the `Scale` driver: each read takes the next sample, an exception raises."""

    def __init__(self, samples: list[ScaleReading | Exception]) -> None:
        self.samples = list(samples)
        self.reads = 0
        self.hold_read: asyncio.Event | None = None
        self.read_started = asyncio.Event()

    async def read_weight_data(self) -> ScaleReading:
        self.reads += 1
        self.read_started.set()
        sample = self.samples.pop(0) if self.samples else None
        if self.hold_read is not None:
            await self.hold_read.wait()
        if sample is None:
            # Out of samples: park the poll until the test stops it.
            await asyncio.Event().wait()
        if isinstance(sample, Exception):
            raise sample
        return sample

    async def zero(self) -> bool:
        return True

    async def calibrate_zero(self, timeout: float = 5.0) -> ScaleCalibrationResult:
        return ScaleCalibrationResult(success=True)


@pytest.fixture
def clock(monkeypatch):
    """A controllable `time.monotonic` for the manager's cache age."""
    now = [1000.0]
    monkeypatch.setattr(scale_manager_module.time, "monotonic", lambda: now[0])
    return now


def _manager(samples: list[ScaleReading | Exception]) -> tuple[ScaleManager, FakeScale]:
    manager = ScaleManager(Mock())
    fake = FakeScale(samples)
    manager._scale = fake
    return manager, fake


# ---------------------------------------------------------------- #
#  cached_status
# ---------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_fresh_stable_poll_is_served_until_it_is_too_old(clock):
    manager, _ = _manager([_reading(12.0)])
    assert manager.cached_status() is None

    await manager._refresh_status()
    cached = manager.cached_status()
    assert cached is not None and cached.weight_grams == 12.0 and cached.occupied is True

    clock[0] += SCALE_STATUS_FRESH_SECONDS + 0.1
    assert manager.cached_status() is None


@pytest.mark.asyncio
async def test_a_zero_or_calibration_invalidates_the_cached_status_until_the_next_poll(clock):
    manager, _ = _manager([_reading(12.0), _reading(0.0), _reading(12.0)])

    await manager._refresh_status()
    await manager.zero()
    assert manager.cached_status() is None

    await manager._refresh_status()
    assert manager.cached_status() is not None

    await manager.calibrate_zero()
    assert manager.cached_status() is None

    await manager._refresh_status()
    assert manager.cached_status() is not None


@pytest.mark.asyncio
async def test_a_poll_that_spans_a_zero_is_not_served(clock):
    manager, fake = _manager([_reading(12.0)])
    fake.hold_read = asyncio.Event()

    poll = asyncio.create_task(manager._refresh_status())
    await fake.read_started.wait()
    await manager.zero()
    fake.hold_read.set()
    await poll

    assert manager.status is not None and manager.status.weight_grams == 12.0
    assert manager.cached_status() is None


@pytest.mark.asyncio
async def test_a_failed_read_is_published_but_not_served(clock):
    manager, _ = _manager([_reading(12.0), RuntimeError("bus down")])

    await manager._refresh_status()
    await manager._refresh_status()

    assert manager.status is not None and manager.status.available is False
    assert manager.status.error_code == "scale_unreadable"
    assert manager.cached_status() is None


# ---------------------------------------------------------------- #
#  Polling
# ---------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_an_unstable_reading_keeps_the_last_stable_status(clock):
    manager, _ = _manager([_reading(12.0), _reading(30.0, stable=False)])

    await manager._refresh_status()
    assert await manager._refresh_status() is False

    assert manager.status is not None and manager.status.weight_grams == 12.0


@pytest.mark.asyncio
async def test_a_failing_scale_is_logged_once_until_it_recovers(clock, caplog):
    manager, _ = _manager([RuntimeError("down"), RuntimeError("down"), _reading(12.0), RuntimeError("down")])

    with caplog.at_level(logging.WARNING):
        for _ in range(4):
            await manager._refresh_status()

    assert [r.getMessage() for r in caplog.records].count("Scale read failed") == 2


@pytest.mark.asyncio
async def test_only_a_published_change_reports_a_change(clock):
    manager, _ = _manager([_reading(10.0), _reading(10.3), _reading(12.0), RuntimeError("down")])

    assert await manager._refresh_status() is True
    assert await manager._refresh_status() is False  # under the 1 g publish step
    assert await manager._refresh_status() is True
    assert await manager._refresh_status() is True  # the scale went unavailable


@pytest.mark.asyncio
async def test_the_poll_calls_on_change_only_for_changes_and_restarting_replaces_it(clock, monkeypatch):
    monkeypatch.setattr(scale_manager_module, "SCALE_POLL_INTERVAL_SECONDS", 0)
    manager, fake = _manager([_reading(10.0), _reading(10.2), _reading(12.0)])
    changes = 0

    async def on_change() -> None:
        nonlocal changes
        changes += 1

    await manager.start(on_change=on_change)
    first_task = manager._poll_task
    while fake.reads < 4:
        await asyncio.sleep(0)
    assert changes == 2

    await manager.start(on_change=on_change)
    assert first_task is not None and first_task.cancelled() is True
    assert manager._poll_task is not first_task

    await manager.stop()
    assert manager._poll_task is None


# ---------------------------------------------------------------- #
#  zero_if_empty
# ---------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("weight", "outcome", "zeroed"),
    [
        # Zeroing a load would hide it from the IO box guards.
        (120.0, "occupied", False),
        # A negative reading only means less than at the last zero: an item may still be in
        # the box (500 g zeroed, 200 g now in it reads -300), and zeroing would hide it.
        (-300.0, "occupied", False),
    ],
)
async def test_zero_if_empty_never_zeroes_a_load_of_either_sign(weight, outcome, zeroed):
    manager, fake = _manager([_reading(weight)])
    zero_calls = 0

    async def zero() -> bool:
        nonlocal zero_calls
        zero_calls += 1
        return True

    fake.zero = zero

    assert await manager.zero_if_empty(timeout_s=1.0) == outcome
    assert (zero_calls == 1) is zeroed


@pytest.mark.asyncio
async def test_zero_if_empty_never_zeroes_during_a_calibration():
    # A zero written mid-calibration would shift the point the module is recording.
    manager, fake = _manager([_reading(0.0)])
    started = asyncio.Event()
    finish = asyncio.Event()
    zero_calls = 0

    async def calibrate_zero(timeout: float = 5.0) -> ScaleCalibrationResult:
        started.set()
        await finish.wait()
        return ScaleCalibrationResult(success=True)

    async def zero() -> bool:
        nonlocal zero_calls
        zero_calls += 1
        return True

    fake.calibrate_zero = calibrate_zero
    fake.zero = zero
    calibration = asyncio.create_task(manager.calibrate_zero())
    await started.wait()

    assert await manager.zero_if_empty(timeout_s=1.0) == "busy"
    assert zero_calls == 0

    finish.set()
    await calibration


# ---------------------------------------------------------------- #
#  Whole trays
# ---------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_left_tray_is_gone_once_the_scale_reads_empty(clock):
    manager, _ = _manager(
        [_reading(900.0), _reading(0.0, stable=False), _reading(20.0), RuntimeError("down"), _reading(0.0), _reading(20.0)]
    )
    manager.set_tray_left(True)
    held = []
    for _ in range(6):
        await manager._refresh_status()
        held.append((manager.holds_tray, manager.status.holds_tray))

    # The tray swapped for an item between two readings still counts; an unread box is for the operator.
    assert held == [(True, True), (True, True), (True, True), (False, False), (False, False), (False, False)]
