from unittest.mock import AsyncMock, Mock

import pytest
from hardware.scale.scale import Scale
from hardware.scale.scale_configs import (
    STABLE_ZERO_CONFIRM_READS,
    ScaleRawRegisters,
    ScaleReading,
    ScaleStatusFlags,
)


def _reading(stable: bool, weight: float) -> ScaleReading:
    status = int(stable) | (1 << 4)
    return ScaleReading(
        weight=weight,
        decimal_position=0,
        status=ScaleStatusFlags(stable=stable, zero=weight == 0, overload=False, valid=True, raw=status),
        raw_registers=ScaleRawRegisters(weight_hi=0, weight_lo=0, decimals=0, status=status),
    )


def _scale(samples: list[tuple[bool, float]]) -> Scale:
    """A scale whose `read_weight_data` returns one `(stable, weight)` sample per poll."""
    scale = Scale(Mock())
    scale.read_weight_data = AsyncMock(side_effect=[_reading(stable, weight) for stable, weight in samples])

    return scale


@pytest.mark.asyncio
async def test_steady_zero_ends_the_wait_early_with_no_measurement():
    scale = _scale([(True, 0.0)] * STABLE_ZERO_CONFIRM_READS)

    assert await scale.wait_for_stable_weight(timeout=5.0, poll_interval=0) is None
    assert scale.read_weight_data.await_count == STABLE_ZERO_CONFIRM_READS


@pytest.mark.asyncio
async def test_stable_positive_weight_is_returned():
    scale = _scale([(True, 12.5)])

    assert await scale.wait_for_stable_weight(timeout=5.0, poll_interval=0) == 12.5


@pytest.mark.asyncio
async def test_stable_zero_after_instability_still_returns_zero():
    scale = _scale([(False, 0.0), (True, 0.0)])

    assert await scale.wait_for_stable_weight(timeout=5.0, poll_interval=0) == 0.0
