"""Driver for the SJ-101D Modbus RTU weighing module behind the shelf's scale.

The module sits on the shared RS-485 bus (`SharedModbusController`) under its own unit
id. It reports a signed 32-bit weight split over two holding registers, the decimal
position and a status word, and takes a zero command and two-point calibration (empty pan, then a
reference weight) as single-register writes. Register addresses, status bits and the
reading models are in `hardware.scale.scale_configs`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator

from hardware.controller import SharedModbusController
from hardware.scale.scale_configs import (
    MIN_REQUEST_INTERVAL_S,
    STABLE_ZERO_CONFIRM_READS,
    CalibrationCommand,
    ScaleCalibrationErrorCode,
    ScaleCalibrationParams,
    ScaleCalibrationResult,
    ScaleCalibrationState,
    ScaleCalibrationStatus,
    ScaleDivision,
    ScaleRawRegisters,
    ScaleReading,
    ScaleRegister,
    ScaleStatusFlags,
)

LOG = logging.getLogger(__name__).getChild("scale")


class Scale:
    """One weighing module on the shared Modbus bus.

    Reads return `None` or raise `RuntimeError` on a bus failure, after the controller's
    own retries; writes return False. Weights are in the unit the module was calibrated in.
    """

    def __init__(
        self,
        modbus_controller: SharedModbusController,
        scale_id: int = 1,
        min_request_interval_s: float = MIN_REQUEST_INTERVAL_S,
    ):
        """Bind the scale to the shared bus controller and its Modbus unit id.

        Every request this driver sends goes through one lock and starts at least
        `min_request_interval_s` after the previous one, so concurrent callers (a status
        poll, a weigh, a calibration) can neither overlap nor exceed the module's rate limit.
        """
        self.modbus_controller = modbus_controller
        self.scale_id = scale_id
        self._min_request_interval_s = min_request_interval_s
        self._request_lock = asyncio.Lock()
        self._last_request_started: float | None = None

    @contextlib.asynccontextmanager
    async def _request(self) -> AsyncIterator[None]:
        """Hold the scale for one request, starting it no sooner than the spacing allows.

        Held per request, not per operation, so a long weigh does not block other callers
        between its reads.
        """
        async with self._request_lock:
            if self._last_request_started is not None:
                wait_s = (
                    self._last_request_started
                    + self._min_request_interval_s
                    - time.monotonic()
                )
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            self._last_request_started = time.monotonic()
            yield

    async def _read_block(self, start: int, count: int) -> tuple[int, ...] | None:
        """Read `count` consecutive registers in one Modbus request (function 03).

        One request keeps both halves of a 32-bit value from the same sample and keeps
        polling under the module's 10-commands-a-second limit. The controller already
        retries and reconnects, so a failure here is final.
        """
        try:
            async with self._request():
                regs = await self.modbus_controller.read_holding_register_block(
                    self.scale_id, start, count
                )
        except Exception as exc:
            LOG.warning(
                "Scale register read failed",
                extra={
                    "unit_id": self.scale_id,
                    "start_address": start,
                    "count": count,
                },
                exc_info=exc,
            )
            return None

        return tuple(int(v) & 0xFFFF for v in regs)

    async def _read_one(self, addr: int) -> int | None:
        """Read one holding register; None when the read fails."""
        regs = await self._read_block(addr, 1)
        return None if regs is None else regs[0]

    @staticmethod
    def _to_int32_signed(hi: int, lo: int) -> int:
        """Join a high and a low 16-bit register into a signed (two's complement) 32-bit int."""
        raw = ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)
        return raw - 0x1_0000_0000 if (raw & 0x8000_0000) else raw

    @staticmethod
    def _interpret_status(v: int) -> ScaleStatusFlags:
        """Decode the status register into its stable, zero, overload and valid flags.

        Bit 0 is stable, bit 1 zero, bit 2 overload and bit 4 valid; `raw` keeps the word.
        """
        return ScaleStatusFlags(
            stable=bool(v & (1 << 0)),
            zero=bool(v & (1 << 1)),
            overload=bool(v & (1 << 2)),
            valid=bool(v & (1 << 4)),
            raw=v & 0xFFFF,
        )

    async def read_weight_data(self) -> ScaleReading:
        """Read weight, decimal position and status together, as one sample.

        Raises `RuntimeError` when the read fails.
        """
        regs = await self._read_block(ScaleRegister.WEIGHT_HI, 4)

        if not regs:
            LOG.error(
                "Failed to read weight registers",
                extra={"unit_id": self.scale_id},
            )

            raise RuntimeError("Failed to read weight registers")

        hi, lo, decimals, status_raw = regs
        raw = self._to_int32_signed(hi, lo)
        weight = raw * (10 ** (-int(decimals)))

        return ScaleReading(
            weight=weight,
            decimal_position=int(decimals),
            status=self._interpret_status(status_raw),
            raw_registers=ScaleRawRegisters(
                weight_hi=hi,
                weight_lo=lo,
                decimals=decimals,
                status=status_raw,
            ),
        )

    async def zero(self) -> bool:
        """Zero the scale at its current load; False when the command could not be sent.

        This is the module's zero command (the manual's 置零, register 4), not a stored tare:
        the module has no tare offset. Unlike `calibrate_zero`, it does not change the
        power-on zero.
        """
        ok = await self._write_one(ScaleRegister.ZERO, 1)
        if ok is True:
            LOG.debug("Scale zero command sent", extra={"unit_id": self.scale_id})

        return ok

    async def wait_for_stable_weight(
        self,
        timeout: float = 2.0,
        poll_interval: float = 0.1,
    ) -> float | None:
        """Poll until the scale settles and return the settled weight (absolute value).

        Returns the first stable non-zero weight, or 0 when the scale settles at zero after
        having moved (the load was taken off). A scale that stays stable at zero for
        `STABLE_ZERO_CONFIRM_READS` polls ends the wait early with None: nothing changed.
        On timeout, returns the average of the unstable non-zero samples when there are at
        least three, otherwise None. Raises `RuntimeError` when a read fails.
        """
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        saw_unstable = False
        stable_zero_reads = 0
        collected_weights: list[float] = []

        while loop.time() < deadline:
            # One request per poll: the status and the weight come from the same sample.
            data = await self.read_weight_data()
            weight = data.absolute_weight

            if data.status.stable is False:
                saw_unstable = True

                if weight > 0:
                    collected_weights.append(weight)

                LOG.debug(
                    "Scale detected unstable state",
                    extra={"unit_id": self.scale_id, "weight": weight},
                )
            else:
                if weight > 0:
                    LOG.debug(
                        "Scale reached stable reading",
                        extra={"unit_id": self.scale_id, "weight_grams": weight},
                    )

                    return weight

                if saw_unstable is True:
                    LOG.debug(
                        "Scale stable at zero after instability",
                        extra={"unit_id": self.scale_id, "weight_grams": weight},
                    )

                    return weight

                stable_zero_reads += 1
                if stable_zero_reads >= STABLE_ZERO_CONFIRM_READS:
                    LOG.debug(
                        "Scale steady at zero, ending wait with no measurement",
                        extra={"unit_id": self.scale_id},
                    )

                    return None

            await asyncio.sleep(poll_interval)

        if len(collected_weights) >= 3:
            avg_weight = sum(collected_weights) / len(collected_weights)

            LOG.warning(
                "Scale stability timeout, using averaged weight",
                extra={
                    "unit_id": self.scale_id,
                    "timeout_s": timeout,
                    "samples": len(collected_weights),
                    "avg_weight_grams": avg_weight,
                },
            )

            return avg_weight

        LOG.warning(
            "Scale stability wait timed out",
            extra={
                "unit_id": self.scale_id,
                "timeout_s": timeout,
                "poll_interval_s": poll_interval,
                "saw_unstable": saw_unstable,
                "samples_collected": len(collected_weights),
            },
        )

        return None

    async def _write_one(self, addr: int, value: int) -> bool:
        """Write one holding register (function 06); False when the write fails."""
        try:
            async with self._request():
                await self.modbus_controller.write_single_register(
                    self.scale_id, addr, value
                )

            return True
        except Exception as exc:
            LOG.warning(
                "Scale register write failed",
                extra={
                    "unit_id": self.scale_id,
                    "address": addr,
                    "value": value,
                    "error": str(exc),
                },
                exc_info=True,
            )

            return False

    async def get_calibration_status(self) -> ScaleCalibrationState:
        """Read whether a calibration is running or failed and which points the module accepted.

        Returns the `ScaleCalibrationStatus` bits decoded, with the `raw` register. Raises `RuntimeError` when
        the read fails.
        """
        v = await self._read_one(ScaleRegister.CAL_STATUS)

        if v is None:
            LOG.error(
                "Failed to read calibration status",
                extra={"unit_id": self.scale_id},
            )

            raise RuntimeError("Failed to read calibration status register")

        return ScaleCalibrationState(
            calibrating=bool(v & ScaleCalibrationStatus.CALIBRATING),
            failed=bool(v & ScaleCalibrationStatus.FAILED),
            zero_ok=bool(v & ScaleCalibrationStatus.ZERO_OK),
            weight_ok=bool(v & ScaleCalibrationStatus.WEIGHT_OK),
            raw=v,
        )

    async def get_calibration_params(self) -> ScaleCalibrationParams:
        """Read the full scale, calibration weight, precision and division settings.

        Raises `RuntimeError` when the read fails.
        """
        # Full scale, calibration weight, precision and division sit in registers 25-30.
        regs = await self._read_block(ScaleRegister.FULL_SCALE_HI, 6)

        if regs is None:
            LOG.error(
                "Failed to read calibration parameters",
                extra={"unit_id": self.scale_id},
            )

            raise RuntimeError("Failed to read calibration parameters")

        (
            full_scale_hi,
            full_scale_lo,
            cal_weight_hi,
            cal_weight_lo,
            precision,
            division,
        ) = regs

        return ScaleCalibrationParams(
            full_scale=self._to_int32_signed(full_scale_hi, full_scale_lo),
            calibration_weight=self._to_int32_signed(cal_weight_hi, cal_weight_lo),
            precision=precision,
            division=division,
        )

    async def set_calibration_params(
        self,
        full_scale: int,
        calibration_weight: int,
        precision: int = 1,
        division: ScaleDivision = ScaleDivision.ONE,
    ) -> bool:
        """Write the calibration settings that `calibrate_zero`/`calibrate_weight` use.

        `full_scale` is the scale's capacity and `calibration_weight` the reference weight
        placed for `calibrate_weight`, both in display counts without the decimal point
        (100.00 kg at `precision` 2 is 10000). `precision` is the number of decimals (0-3)
        and `division` the step code, not the step. Writes stop at
        the first failure, which can leave earlier registers already changed; returns
        whether every write succeeded.
        """
        full_scale_hi = (full_scale >> 16) & 0xFFFF
        full_scale_lo = full_scale & 0xFFFF
        cal_weight_hi = (calibration_weight >> 16) & 0xFFFF
        cal_weight_lo = calibration_weight & 0xFFFF

        ok = True
        ok = ok and await self._write_one(ScaleRegister.FULL_SCALE_HI, full_scale_hi)
        ok = ok and await self._write_one(ScaleRegister.FULL_SCALE_LO, full_scale_lo)
        ok = ok and await self._write_one(ScaleRegister.CAL_WEIGHT_HI, cal_weight_hi)
        ok = ok and await self._write_one(ScaleRegister.CAL_WEIGHT_LO, cal_weight_lo)
        ok = ok and await self._write_one(ScaleRegister.PRECISION, precision)
        ok = ok and await self._write_one(ScaleRegister.DIVISION, division)

        LOG.info(
            "Scale calibration parameters updated",
            extra={
                "unit_id": self.scale_id,
                "full_scale": full_scale,
                "calibration_weight": calibration_weight,
                "precision": precision,
                "division": division.name,
                "success": ok,
            },
        )

        return ok

    async def calibrate_zero(self, timeout: float = 5.0) -> ScaleCalibrationResult:
        """Record the empty-pan zero point and wait up to `timeout` for the module to accept it.

        The scale must be empty and steady. The module also saves this point as its
        power-on zero. Returns `success` with the calibration `status`; on failure also a
        fault `code` and an operator `error` sentence.
        """
        return await self._calibrate(
            ScaleRegister.CAL_ZERO,
            ScaleCalibrationStatus.ZERO_OK,
            timeout,
            command_failed=(
                ScaleCalibrationErrorCode.ZERO_COMMAND_FAILED,
                "The scale did not take the zero calibration command. Check its cable, then calibrate again.",
            ),
            rejected=(
                ScaleCalibrationErrorCode.ZERO_FAILED,
                "The scale rejected the zero calibration. Check that the scale is empty and steady, then calibrate again.",
            ),
            timed_out=(
                ScaleCalibrationErrorCode.ZERO_TIMEOUT,
                "The scale zero calibration did not finish in time. Check that the scale is empty and steady, then calibrate again.",
            ),
        )

    async def calibrate_weight(self, timeout: float = 5.0) -> ScaleCalibrationResult:
        """Record the reference-weight span point and wait up to `timeout` for the module to accept it.

        Run after a successful `calibrate_zero`, with only the weight set by
        `set_calibration_params` on the scale. Returns `success` with the calibration
        `status`; on failure also a fault `code` and an operator `error` sentence.
        """
        return await self._calibrate(
            ScaleRegister.CAL_WEIGHT,
            ScaleCalibrationStatus.WEIGHT_OK,
            timeout,
            command_failed=(
                ScaleCalibrationErrorCode.WEIGHT_COMMAND_FAILED,
                "The scale did not take the weight calibration command. Check its cable, then calibrate again.",
            ),
            rejected=(
                ScaleCalibrationErrorCode.WEIGHT_FAILED,
                "Failed weight calibration. Check that the zero calibration succeeded and only the reference weight is on the scale, then calibrate again.",
            ),
            timed_out=(
                ScaleCalibrationErrorCode.WEIGHT_TIMEOUT,
                "The scale weight calibration did not finish in time. Check that only the reference weight is on the scale, then calibrate again.",
            ),
        )

    async def _calibrate(
        self,
        register: ScaleRegister,
        ok_bit: ScaleCalibrationStatus,
        timeout: float,
        *,
        command_failed: tuple[ScaleCalibrationErrorCode, str],
        rejected: tuple[ScaleCalibrationErrorCode, str],
        timed_out: tuple[ScaleCalibrationErrorCode, str],
    ) -> ScaleCalibrationResult:
        """Start one calibration (`CalibrationCommand.WAIT_STABLE`) and poll its status bits.

        A status read while the module still reports `CALIBRATING` is not trusted: the OK
        and FAILED bits of an earlier calibration can still be set then. Once it is done,
        the OK bit means success and FAILED means the module rejected the point; neither
        before `timeout` is a timeout.
        """
        if await self._write_one(register, CalibrationCommand.WAIT_STABLE) is False:
            LOG.warning(
                "Failed to trigger %s calibration",
                register.name,
                extra={"unit_id": self.scale_id},
            )
            code, error = command_failed
            return ScaleCalibrationResult(success=False, code=code, error=error)

        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout

        while loop.time() < deadline:
            await asyncio.sleep(0.2)
            status = await self.get_calibration_status()

            if status.calibrating is True:
                continue

            if status.raw & ok_bit:
                return ScaleCalibrationResult(success=True, status=status)

            if status.failed is True:
                LOG.warning(
                    "Scale rejected %s calibration",
                    register.name,
                    extra={"unit_id": self.scale_id, "calibration_status": status.raw},
                )
                code, error = rejected
                return ScaleCalibrationResult(
                    success=False, code=code, error=error, status=status
                )

        LOG.warning(
            "%s calibration timed out",
            register.name,
            extra={"unit_id": self.scale_id, "timeout_s": timeout},
        )
        code, error = timed_out
        return ScaleCalibrationResult(
            success=False,
            code=code,
            error=error,
            status=await self.get_calibration_status(),
        )
