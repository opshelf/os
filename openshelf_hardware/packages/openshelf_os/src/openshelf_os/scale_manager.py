"""The IO box scale as the rest of the machine sees it.

`ScaleManager` is the only owner of the `Scale` driver: the IO box, the robot and the
worker go through it, never through `Scale` directly. A machine without a scale gets a
`DisabledScaleManager` instead, so callers that only poll, read the status or weigh need no
`None` checks. It weighs, reads, zeroes and
calibrates the scale, polls it in the background, and keeps the latest stable status for
the occupancy checks. The driver itself serializes and paces the Modbus requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime

import sentry_sdk
from hardware.controller import SharedModbusController
from hardware.scale.scale import Scale
from hardware.scale.scale_configs import (
    ScaleCalibrationParams,
    ScaleCalibrationResult,
    ScaleCalibrationState,
    ScaleDivision,
    ScaleReading,
)
from pydantic import BaseModel

LOG = logging.getLogger(__name__).getChild("scale")

# The IO box guards' occupancy threshold: anything lighter reads as empty.
SCALE_OCCUPIED_THRESHOLD_GRAMS = 5.0
SCALE_POLL_INTERVAL_SECONDS = 1.0
SCALE_STATUS_FRESH_SECONDS = 3.0
SCALE_WEIGHT_PUBLISH_DELTA_GRAMS = 1.0
# How long an item put in the IO box gets to settle on the pan, and how often it is read.
IO_BOX_WEIGH_TIMEOUT_SECONDS = 15.0
IO_BOX_WEIGH_POLL_SECONDS = 0.1
# How long a scan's scale zero waits for a stable reading before giving up.
SCALE_ZERO_ON_SCAN_TIMEOUT_SECONDS = 2.0


class ScaleStatus(BaseModel):
    """The scale part of the robot status, and what the occupancy checks read."""

    enabled: bool = True
    available: bool = False
    weight_grams: float | None = None
    stable: bool = False
    valid: bool = False
    overload: bool = False
    zero: bool = False
    occupied: bool = False
    # A whole tray was left in the IO box and the scale has not read empty since.
    holds_tray: bool = False
    threshold_grams: float = 5.0
    decimal_position: int | None = None
    updated_at: str | None = None
    error: str | None = None
    error_code: str | None = None


class ScaleManager:
    """Weighing, reading, zeroing, calibration and status polling for the IO box scale.

    The background poll (`start`/`stop`) reads the scale every `SCALE_POLL_INTERVAL_SECONDS`
    and keeps the latest stable status with the time and the reading generation it was
    taken at. A zero or calibration advances the generation when it starts and ends, so a
    status read before or during one is never served from `cached_status`.
    """

    enabled = True

    def __init__(self, controller: SharedModbusController, unit_id: int = 1) -> None:
        """Create the driver on `controller` under Modbus `unit_id`."""
        self._scale = Scale(controller, unit_id)
        self._bus_ready = True
        self._generation = 0
        # Zeroes and calibrations running now; `zero_if_empty` stays out of their way.
        self._readings_changing = 0
        self._tray_left = False
        self._status: ScaleStatus | None = None
        self._status_monotonic: float | None = None
        self._status_generation: int | None = None
        self._last_published_key: str | None = None
        self._poll_task: asyncio.Task | None = None
        self._on_change: Callable[[], Awaitable[None]] | None = None

    # ------------------------------------------------------------------ #
    #  Readiness
    # ------------------------------------------------------------------ #

    def set_bus_ready(self, ready: bool) -> None:
        """Record whether the scale's bus connected at startup."""
        self._bus_ready = ready

    @property
    def ready(self) -> bool:
        """Whether the scale's bus is connected, so weighing can be attempted."""
        return self._bus_ready

    # ------------------------------------------------------------------ #
    #  Weighing and reading
    # ------------------------------------------------------------------ #

    async def weigh_settled(
        self,
        timeout: float = IO_BOX_WEIGH_TIMEOUT_SECONDS,
        poll_interval: float = IO_BOX_WEIGH_POLL_SECONDS,
    ) -> float | None:
        """Wait for the load to settle and return its absolute weight.

        Returns None when nothing changed on a steady empty pan or the wait timed out
        without enough samples (see `Scale.wait_for_stable_weight`). Raises `RuntimeError`
        when the bus is not ready or a read fails.
        """
        if self._bus_ready is False:
            raise RuntimeError("Scale bus is not available")

        start = time.monotonic()
        weight = await self._scale.wait_for_stable_weight(
            timeout=timeout, poll_interval=poll_interval
        )
        elapsed_s = round(time.monotonic() - start, 3)

        if weight is None:
            LOG.info(
                "Scale returned no measurement",
                extra={"elapsed_s": elapsed_s, "timeout_s": timeout},
            )
        else:
            LOG.info(
                "Scale stabilized",
                extra={"elapsed_s": elapsed_s, "weight_grams": weight},
            )

        return weight

    async def weigh_load(self) -> float | None:
        """Weigh what was put in the IO box; None when empty, unsettled or unreadable.

        A failed weigh never fails the store or retrieve that asked for it: the error is
        logged and reported, and the weight is unknown.
        """
        start = time.monotonic()

        try:
            return await self.weigh_settled()
        except Exception as exc:
            elapsed_s = time.monotonic() - start
            LOG.error(
                "Scale read failed after %.3fs: %s",
                elapsed_s,
                exc,
                extra={"elapsed_s": round(elapsed_s, 3)},
                exc_info=exc,
            )
            sentry_sdk.capture_exception(exc)
            return None

    async def read_settled(self, timeout_s: float) -> tuple[float | None, float]:
        """Read until the scale reports a stable sample; (absolute weight, seconds waited).

        For the IO box guards, which must not mistake an unread box for an empty one: raises
        `RuntimeError` when the bus is not ready or a read fails, and `TimeoutError` when no
        stable sample arrives within `timeout_s`.
        """
        data, waited = await self._read_stable(timeout_s)
        return data.absolute_weight, waited

    async def _read_stable(self, timeout_s: float) -> tuple[ScaleReading, float]:
        """The first stable sample and the seconds waited for it; raises as `read_settled` does."""
        if self._bus_ready is False:
            raise RuntimeError("Scale bus is not available")

        started = time.monotonic()
        while True:
            data = await self.read()
            waited = time.monotonic() - started
            if data.status.stable is True:
                return data, waited
            if waited >= timeout_s:
                raise TimeoutError(f"Scale did not settle within {timeout_s:.1f}s")
            await asyncio.sleep(IO_BOX_WEIGH_POLL_SECONDS)

    async def zero_if_empty(self, timeout_s: float) -> str:
        """Zero the scale when it settles reading empty, before the next item goes in.

        Zeroes only when the stable absolute weight is at most the occupancy threshold, the
        same reading the IO box guards use. Anything beyond it is left alone, either sign: a
        positive load is a real item, and a negative reading only says there is less on the pan
        than at the last zero, not that the pan is empty, so zeroing it could hide an item the
        guards currently block on. A person clears that case. Never raises; returns what happened:
        `zeroed`, `occupied`, `unsettled`, `busy` (a zero or calibration is already running)
        or `failed`. Callers decide how loudly to report an outcome.
        """
        if self._readings_changing > 0:
            LOG.info("Scale zero skipped: a zero or calibration is running")
            return "busy"

        try:
            data, _ = await self._read_stable(timeout_s)
        except TimeoutError:
            LOG.info(
                "Scale zero skipped: the scale did not settle",
                extra={"timeout_s": timeout_s},
            )
            return "unsettled"
        except Exception as exc:
            LOG.warning("Scale zero skipped: the scale could not be read", exc_info=exc)
            return "failed"

        if data.absolute_weight > SCALE_OCCUPIED_THRESHOLD_GRAMS:
            LOG.info(
                "Scale zero skipped: the IO box reads a load",
                extra={"weight_grams": data.weight},
            )
            return "occupied"

        try:
            sent = await self.zero()
        except Exception as exc:
            LOG.warning(
                "Scale zero command failed",
                extra={"weight_grams": data.weight},
                exc_info=exc,
            )
            return "failed"
        if sent is not True:
            LOG.warning(
                "Scale zero command was not accepted",
                extra={"weight_grams": data.weight},
            )
            return "failed"

        LOG.info(
            "Scale zeroed on an empty IO box",
            extra={"weight_before_grams": data.weight},
        )
        return "zeroed"

    async def read(self) -> ScaleReading:
        """Read one sample; use `absolute_weight` for how much is on the pan.

        Raises `RuntimeError` when the read fails.
        """
        return await self._scale.read_weight_data()

    # ------------------------------------------------------------------ #
    #  Zero and calibration
    # ------------------------------------------------------------------ #

    @contextlib.contextmanager
    def _changes_readings(self) -> Iterator[None]:
        """Advance the reading generation when an operation that changes readings starts and ends."""
        self._generation += 1
        self._readings_changing += 1
        try:
            yield
        finally:
            self._readings_changing -= 1
            self._generation += 1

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

    # ------------------------------------------------------------------ #
    #  Whole trays
    # ------------------------------------------------------------------ #

    def set_tray_left(self, is_left: bool) -> None:
        """Record that a whole tray was left in the IO box, or that the robot collected it.

        The first stable empty reading also ends it: then a person took the tray.
        """
        self._tray_left = is_left

    @property
    def holds_tray(self) -> bool:
        """Whether the IO box may still hold a whole tray, so nothing else can be brought there.

        False while the scale cannot be read: nothing would ever end it, and the operator
        confirms what is in the box then.
        """
        return self._tray_left and (self._status is None or self._status.error is None)

    # ------------------------------------------------------------------ #
    #  Status polling and cache
    # ------------------------------------------------------------------ #

    @property
    def status(self) -> ScaleStatus | None:
        """The latest polled status, stable reading or read failure; None before the first poll."""
        return self._status

    def cached_status(
        self, max_age_s: float = SCALE_STATUS_FRESH_SECONDS
    ) -> ScaleStatus | None:
        """The latest stable status if it is usable for an occupancy check, else None.

        None when nothing was polled yet, the sample is older than `max_age_s`, a zero or
        calibration started or ended since it, or the last poll failed. Callers then read
        the scale directly.
        """
        if self._status is None or self._status_monotonic is None:
            return None

        if time.monotonic() - self._status_monotonic > max_age_s:
            return None

        if self._status_generation != self._generation:
            return None

        if (
            self._status.available is False
            or self._status.stable is False
            or self._status.weight_grams is None
        ):
            return None

        return self._status

    def cached_status_age_s(self) -> float | None:
        """Seconds since the cached status was sampled, for guard logs."""
        if self._status_monotonic is None:
            return None
        return time.monotonic() - self._status_monotonic

    async def start(
        self, on_change: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Start the background poll; `on_change` is awaited when the published status changes."""
        await self.stop()
        self._on_change = on_change
        self._poll_task = asyncio.create_task(self._poll(), name="scale-status-poll")

    async def stop(self) -> None:
        """Stop the background poll, if it runs."""
        task, self._poll_task = self._poll_task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _poll(self) -> None:
        """Refresh the status every `SCALE_POLL_INTERVAL_SECONDS` until cancelled by `stop`.

        A failed tick is logged and the loop keeps going; `on_change` runs only when the
        published status changed.
        """
        while True:
            try:
                changed = await self._refresh_status()
                if changed is True and self._on_change is not None:
                    await self._on_change()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Scale poll failed: %s", exc, exc_info=exc)

            await asyncio.sleep(SCALE_POLL_INTERVAL_SECONDS)

    async def _refresh_status(self) -> bool:
        """Poll once and cache a stable reading or a read failure; True when the published status changed."""
        try:
            generation = self._generation
            data = await self.read()
            status = self._status_from_reading(data)
            if status.stable is False:
                return False
            if status.occupied is False:
                self._tray_left = False
            status.holds_tray = self._tray_left
            self._status_generation = generation
        except Exception as exc:
            # Polled every tick: log the failure when the scale goes down, not on every read.
            if self._status is None or self._status.error is None:
                LOG.warning("Scale read failed", exc_info=exc)
            status = self._error_status()

        self._status = status
        self._status_monotonic = time.monotonic()

        key = self._publish_key(status)
        if key == self._last_published_key:
            return False

        self._last_published_key = key
        return True

    @staticmethod
    def _status_from_reading(data: ScaleReading) -> ScaleStatus:
        """Build the published status from one reading, with occupancy from its absolute weight."""
        weight_grams = data.absolute_weight

        return ScaleStatus(
            enabled=True,
            available=True,
            weight_grams=weight_grams,
            stable=data.status.stable,
            valid=data.status.valid,
            overload=data.status.overload,
            zero=data.status.zero,
            occupied=weight_grams > SCALE_OCCUPIED_THRESHOLD_GRAMS,
            threshold_grams=SCALE_OCCUPIED_THRESHOLD_GRAMS,
            decimal_position=data.decimal_position,
            updated_at=datetime.now(UTC).isoformat(),
        )

    @staticmethod
    def _error_status() -> ScaleStatus:
        """Build the published status for a failed read: unavailable, not occupied, with operator copy."""
        return ScaleStatus(
            enabled=True,
            available=False,
            occupied=False,
            threshold_grams=SCALE_OCCUPIED_THRESHOLD_GRAMS,
            updated_at=datetime.now(UTC).isoformat(),
            error="Could not read the scale. Check its cable.",
            error_code="scale_unreadable",
        )

    @staticmethod
    def _publish_key(status: ScaleStatus) -> str:
        """The status as clients see it, with the weight bucketed so small drift does not republish."""
        payload = status.model_dump(mode="json")
        payload.pop("updated_at", None)

        weight_grams = status.weight_grams
        payload.pop("weight_grams", None)
        payload["weight_bucket"] = (
            None
            if weight_grams is None
            else round(weight_grams / SCALE_WEIGHT_PUBLISH_DELTA_GRAMS)
        )

        return json.dumps(payload, sort_keys=True)


class DisabledScaleManager:
    """Stands in for `ScaleManager` on a machine without a scale (`robot.io.scale.enabled` false).

    It has the parts callers use without knowing whether the scale exists: the status is
    always disabled, nothing is cached, the poll does nothing, and weighing returns None.
    It has no read, zero or calibration: `Robot.scale` raises `ConfigError` for those.
    """

    enabled = False
    holds_tray = False

    def set_tray_left(self, is_left: bool) -> None:
        """Nothing to record: without a scale nothing would tell that the tray is gone."""

    @property
    def status(self) -> ScaleStatus:
        """The disabled status, so clients show the scale as absent."""
        return ScaleStatus(
            enabled=False, threshold_grams=SCALE_OCCUPIED_THRESHOLD_GRAMS
        )

    def cached_status(
        self, max_age_s: float = SCALE_STATUS_FRESH_SECONDS
    ) -> ScaleStatus | None:
        """Always None: there is no scale reading for an occupancy check."""
        return None

    def cached_status_age_s(self) -> float | None:
        """Always None: nothing is cached."""
        return None

    async def start(
        self, on_change: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """No poll to start."""

    async def stop(self) -> None:
        """No poll to stop."""

    async def weigh_load(self) -> float | None:
        """Always None: the weight is unknown without a scale."""
        return None

    async def read_settled(self, timeout_s: float) -> tuple[float | None, float]:
        """(None, 0.0): nothing to read, which the IO box guards skip rather than refuse."""
        return None, 0.0

    async def zero_if_empty(self, timeout_s: float) -> str:
        """`no_scale`: there is nothing to zero."""
        return "no_scale"
