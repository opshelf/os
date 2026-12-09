"""Driver for the SJ-101D Modbus RTU weighing module behind the shelf's scale.

The module sits on the shared RS-485 bus (`SharedModbusController`) under its own unit
id. It reports a signed 32-bit weight split over two holding registers, the decimal
position and a status word, and takes tare and two-point calibration (empty pan, then a
reference weight) as single-register writes. Register addresses and status bits below
come from the module's datasheet.
"""

from __future__ import annotations

import asyncio
import logging
from enum import IntEnum
from typing import Any

from pydantic import BaseModel

from hardware.controller import SharedModbusController


class ScaleRegister(IntEnum):
    """Holding-register addresses of the weighing module.

    A `_HI`/`_LO` pair is one signed 32-bit value, high word first. Weight (0-1), decimal
    position (2) and status (3) are read together as one sample. `TARE`, `CAL_ZERO` and
    `CAL_WEIGHT` are commands: writing 1 triggers them. Registers 11-20 drive the limit
    outputs (manual §3.3, §5.4): an `OutputMode` per output, the hysteresis, whether outputs
    switch in real time or only once the weight is stable, and the two limits, in display
    counts (no decimal point).
    """

    WEIGHT_HI = 0
    DECIMAL_POSITION = 2
    STATUS = 3
    TARE = 4
    BUZZER_MODE = 11
    RELAY_MODE = 12
    OC1_MODE = 13
    OC2_MODE = 14
    HYSTERESIS = 15
    OUTPUT_TIMING = 16
    UPPER_LIMIT_HI = 17
    UPPER_LIMIT_LO = 18
    LOWER_LIMIT_HI = 19
    LOWER_LIMIT_LO = 20
    FULL_SCALE_HI = 25
    FULL_SCALE_LO = 26
    CAL_WEIGHT_HI = 27
    CAL_WEIGHT_LO = 28
    PRECISION = 29
    DIVISION = 30
    CAL_ZERO = 31
    CAL_WEIGHT = 32
    CAL_STATUS = 33


class OutputMode(IntEnum):
    """When a limit output (relay, OC1, OC2, buzzer: registers 11-14) is active."""

    OFF = 0
    ABOVE_UPPER = 1
    BETWEEN = 2
    BELOW_LOWER = 3
    OUTSIDE = 4


class OutputTiming(IntEnum):
    """Register 16: whether the limit outputs switch at once or wait for a stable weight."""

    REALTIME = 0
    WHEN_STABLE = 1


class ScaleCalibrationStatus(IntEnum):
    """Bits of the calibration status register (`ScaleRegister.CAL_STATUS`)."""

    ZERO_OK = 0x04
    WEIGHT_OK = 0x08


# A steady empty pan has nothing to settle, so this many consecutive stable zero
# reads end the wait early with no measurement (None) instead of the full timeout.
STABLE_ZERO_CONFIRM_READS = 3


class ScaleStatusFlags(BaseModel):
    """The decoded status register: bit 0 stable, bit 1 zero, bit 2 overload, bit 4 valid."""

    stable: bool
    zero: bool
    overload: bool
    valid: bool
    raw: int


class ScaleRawRegisters(BaseModel):
    """The four registers one weight sample was decoded from, as read."""

    weight_hi: int
    weight_lo: int
    decimals: int
    status: int


class ScaleReading(BaseModel):
    """One weight sample: weight, decimal position and status read in a single request.

    `weight` is signed and already scaled by `decimal_position`, in the unit the module
    was calibrated in.
    """

    weight: float
    decimal_position: int
    status: ScaleStatusFlags
    raw_registers: ScaleRawRegisters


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
    ):
        """Bind the scale to the shared bus controller and its Modbus unit id."""
        self.modbus_controller = modbus_controller
        self.scale_id = scale_id

    async def _read_block(self, start: int, count: int) -> tuple[int, ...] | None:
        """Read `count` consecutive registers in one Modbus request (function 03).

        One request keeps both halves of a 32-bit value from the same sample and keeps
        polling under the module's 10-commands-a-second limit. The controller already
        retries and reconnects, so a failure here is final.
        """
        try:
            regs = await self.modbus_controller.read_holding_register_block(self.scale_id, start, count)
        except Exception as exc:
            LOG.warning(
                "Scale register read failed",
                extra={"unit_id": self.scale_id, "start_address": start, "count": count},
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
        kg = raw * (10 ** (-int(decimals)))

        return ScaleReading(
            weight=kg,
            decimal_position=int(decimals),
            status=self._interpret_status(status_raw),
            raw_registers=ScaleRawRegisters(
                weight_hi=hi,
                weight_lo=lo,
                decimals=decimals,
                status=status_raw,
            ),
        )

    async def tare(self) -> bool:
        """Zero the scale at its current load; False when the command could not be sent."""
        try:
            await self.modbus_controller.write_single_register(self.scale_id, ScaleRegister.TARE, 1)
            LOG.debug("Scale tare command sent", extra={"unit_id": self.scale_id})

            return True
        except Exception as exc:
            LOG.warning(
                "Scale tare failed",
                extra={"unit_id": self.scale_id},
                exc_info=exc,
            )
            return False

    async def wait_for_stable_weight(
        self,
        timeout: float = 2.0,
        poll_interval: float = 0.05,
    ) -> float | None:
        """Poll until the scale settles and return the settled weight.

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
            weight = data.weight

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
            await self.modbus_controller.write_single_register(self.scale_id, addr, value)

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

    async def get_calibration_status(self) -> dict[str, Any]:
        """Read which calibration points the module has accepted.

        Returns `zero_ok`, `weight_ok` and the `raw` register. Raises `RuntimeError` when
        the read fails.
        """
        v = await self._read_one(ScaleRegister.CAL_STATUS)

        if v is None:
            LOG.error(
                "Failed to read calibration status",
                extra={"unit_id": self.scale_id},
            )

            raise RuntimeError("Failed to read calibration status register")

        return {
            "zero_ok": bool(v & ScaleCalibrationStatus.ZERO_OK),
            "weight_ok": bool(v & ScaleCalibrationStatus.WEIGHT_OK),
            "raw": v,
        }

    async def get_calibration_params(self) -> dict[str, Any]:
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

        full_scale_hi, full_scale_lo, cal_weight_hi, cal_weight_lo, precision, division = regs

        return {
            "full_scale": self._to_int32_signed(full_scale_hi, full_scale_lo),
            "calibration_weight": self._to_int32_signed(cal_weight_hi, cal_weight_lo),
            "precision": precision,
            "division": division,
        }

    async def set_calibration_params(
        self,
        full_scale: int,
        calibration_weight: int,
        precision: int = 1,
        division: int = 1,
    ) -> bool:
        """Write the calibration settings that `calibrate_zero`/`calibrate_weight` use.

        `full_scale` is the scale's capacity and `calibration_weight` the reference weight
        placed for `calibrate_weight`, both in the module's integer units. Writes stop at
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
                "division": division,
                "success": ok,
            },
        )

        return ok

    async def calibrate_zero(self, timeout: float = 5.0) -> dict[str, Any]:
        """Record the empty-pan zero point and wait up to `timeout` for the module to accept it.

        The scale must be empty and steady. Returns `success` with the calibration `status`;
        on failure also a fault `code` and an operator `error` sentence.
        """
        ok = await self._write_one(ScaleRegister.CAL_ZERO, 1)

        if ok is False:
            LOG.warning(
                "Failed to trigger zero calibration",
                extra={"unit_id": self.scale_id},
            )

            return {
                "success": False,
                "code": "scale_zero_command_failed",
                "error": "The scale did not take the zero calibration command. Check its cable, then calibrate again.",
            }

        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout

        while loop.time() < deadline:
            await asyncio.sleep(0.2)
            status = await self.get_calibration_status()

            if status["zero_ok"] is True:
                return {"success": True, "status": status}

        LOG.warning(
            "Zero calibration timed out",
            extra={"unit_id": self.scale_id, "timeout_s": timeout},
        )

        return {
            "success": False,
            "code": "scale_zero_timeout",
            "error": "The scale zero calibration did not finish in time. Check that the scale is empty and steady, then calibrate again.",
            "status": await self.get_calibration_status(),
        }

    async def calibrate_weight(self, timeout: float = 5.0) -> dict[str, Any]:
        """Record the reference-weight span point and wait up to `timeout` for the module to accept it.

        Run after `calibrate_zero`, with only the weight set by `set_calibration_params` on
        the scale. Returns `success` with the calibration `status`; on failure also a fault
        `code` and an operator `error` sentence.
        """
        ok = await self._write_one(ScaleRegister.CAL_WEIGHT, 1)

        if ok is False:
            LOG.warning(
                "Failed to trigger weight calibration",
                extra={"unit_id": self.scale_id},
            )

            return {
                "success": False,
                "code": "scale_weight_command_failed",
                "error": "The scale did not take the weight calibration command. Check its cable, then calibrate again.",
            }

        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout

        while loop.time() < deadline:
            await asyncio.sleep(0.2)
            status = await self.get_calibration_status()

            if status["weight_ok"] is True:
                return {"success": True, "status": status}

        LOG.warning(
            "Weight calibration timed out",
            extra={"unit_id": self.scale_id, "timeout_s": timeout},
        )

        return {
            "success": False,
            "code": "scale_weight_timeout",
            "error": "The scale weight calibration did not finish in time. Check that only the reference weight is on the scale, then calibrate again.",
            "status": await self.get_calibration_status(),
        }
