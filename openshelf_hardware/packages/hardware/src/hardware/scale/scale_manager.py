"""Higher-level scale operations on top of the SJ-101D driver.

`ScaleManager` is the only owner of the `Scale` driver: the IO box, the robot and the
worker go through it, never through `Scale` directly. It also owns the request gate that
serializes and paces every Modbus request to the module, whoever asked for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Iterator

from hardware.controller import SharedModbusController
from hardware.scale.scale import Scale
from hardware.scale.scale_configs import (
    ScaleCalibrationParams,
    ScaleCalibrationResult,
    ScaleCalibrationState,
    ScaleDivision,
    ScaleReading,
)

LOG = logging.getLogger(__name__).getChild("scale")

# The V101 firmware takes at most 10 commands a second (V1.04: 20, with at least 50 ms
# between them), so requests start at least this far apart to suit either.
MIN_REQUEST_INTERVAL_S = 0.1


class ScaleManager:
    """The IO box scale as weighing, reading, zeroing and calibration operations.

    Every Modbus request the driver sends passes through one gate: a lock, so requests
    from the status poll, a weigh and a calibration never overlap, and a minimum spacing
    (`MIN_REQUEST_INTERVAL_S`) between their starts. The gate is held per request, not
    per operation, so a 15 s weigh does not block the status poll between its reads.
    """

    def __init__(
        self,
        controller: SharedModbusController,
        unit_id: int = 1,
        min_request_interval_s: float = MIN_REQUEST_INTERVAL_S,
    ) -> None:
        """Create the driver on `controller` under Modbus `unit_id`."""
        self._lock = asyncio.Lock()
        self._min_request_interval_s = min_request_interval_s
        self._last_request_started: float | None = None
        self._bus_ready = True
        self._generation = 0
        self._scale = Scale(controller, unit_id, request_gate=self._request_gate)

    @contextlib.asynccontextmanager
    async def _request_gate(self) -> AsyncIterator[None]:
        """Hold the scale for one request, starting it no sooner than the spacing allows."""
        async with self._lock:
            if self._last_request_started is not None:
                wait_s = self._last_request_started + self._min_request_interval_s - time.monotonic()
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            self._last_request_started = time.monotonic()
            yield

    @contextlib.contextmanager
    def _changes_readings(self) -> Iterator[None]:
        """Advance `generation` when an operation that changes readings starts and ends."""
        self._generation += 1
        try:
            yield
        finally:
            self._generation += 1

    @property
    def generation(self) -> int:
        """A counter that changes whenever a zero or calibration starts or ends.

        Callers that cache readings note it before their read and keep the cached value
        only while it is unchanged: a reading from an older generation may predate a zero
        or calibration, whatever the order of the read and the operation.
        """
        return self._generation

    def set_bus_ready(self, ready: bool) -> None:
        """Record whether the scale's bus connected at startup."""
        self._bus_ready = ready

    @property
    def ready(self) -> bool:
        """Whether the scale's bus is connected, so weighing can be attempted."""
        return self._bus_ready

    async def weigh_settled(self, timeout: float = 15.0, poll_interval: float = 0.1) -> float | None:
        """Wait for the load to settle and return its absolute weight.

        Returns None when nothing changed on a steady empty pan or the wait timed out
        without enough samples (see `Scale.wait_for_stable_weight`). Raises `RuntimeError`
        when the bus is not ready or a read fails.
        """
        if self._bus_ready is False:
            raise RuntimeError("Scale bus is not available")

        start = time.monotonic()
        weight = await self._scale.wait_for_stable_weight(timeout=timeout, poll_interval=poll_interval)
        elapsed_s = round(time.monotonic() - start, 3)

        if weight is None:
            LOG.info("Scale returned no measurement", extra={"elapsed_s": elapsed_s, "timeout_s": timeout})
        else:
            LOG.info("Scale stabilized", extra={"elapsed_s": elapsed_s, "weight_grams": weight})

        return weight

    async def read(self) -> ScaleReading:
        """Read one sample; use `absolute_weight` for how much is on the pan.

        Raises `RuntimeError` when the read fails.
        """
        return await self._scale.read_weight_data()

    async def zero(self) -> bool:
        """Zero the scale at its current load; False when the command could not be sent."""
        with self._changes_readings():
            return await self._scale.zero()

    async def calibration_status(self) -> ScaleCalibrationState:
        """Read the calibration status bits. Raises `RuntimeError` when the read fails."""
        return await self._scale.get_calibration_status()

    async def calibration_params(self) -> ScaleCalibrationParams:
        """Read the calibration settings. Raises `RuntimeError` when the read fails."""
        return await self._scale.get_calibration_params()

    async def set_calibration_params(
        self,
        full_scale: int,
        calibration_weight: int,
        precision: int = 1,
        division: ScaleDivision = ScaleDivision.ONE,
    ) -> bool:
        """Write the calibration settings; see `Scale.set_calibration_params`."""
        with self._changes_readings():
            return await self._scale.set_calibration_params(
                full_scale=full_scale,
                calibration_weight=calibration_weight,
                precision=precision,
                division=division,
            )

    async def calibrate_zero(self, timeout: float = 5.0) -> ScaleCalibrationResult:
        """Calibrate the empty-pan zero point; see `Scale.calibrate_zero`."""
        with self._changes_readings():
            return await self._scale.calibrate_zero(timeout=timeout)

    async def calibrate_weight(self, timeout: float = 5.0) -> ScaleCalibrationResult:
        """Calibrate the reference-weight point; see `Scale.calibrate_weight`."""
        with self._changes_readings():
            return await self._scale.calibrate_weight(timeout=timeout)
