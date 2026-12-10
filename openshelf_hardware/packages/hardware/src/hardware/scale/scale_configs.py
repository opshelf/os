"""Register map, enums, constants and reading models of the SJ-101D weighing module.

Shared by the driver (`hardware.scale.scale`) and by callers that pass readings around
without talking to the scale.
"""

from __future__ import annotations

from enum import IntEnum, StrEnum

from pydantic import BaseModel, Field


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


class ScaleCalibrationState(BaseModel):
    """The decoded calibration status register: which calibration points the module accepted."""

    zero_ok: bool
    weight_ok: bool
    raw: int


class ScaleCalibrationParams(BaseModel):
    """The calibration settings in registers 25-30."""

    full_scale: int = Field(description="Scale range in grams")
    calibration_weight: int = Field(description="Known calibration weight in grams")
    precision: int
    division: int


class ScaleCalibrationErrorCode(StrEnum):
    """Why a zero or weight calibration failed.

    These are our own fault codes, not the module's: the SJ-101D reports only the
    calibration status bits (`ScaleCalibrationStatus`). The values are the API error codes
    the server and the dev UI translate (`CODE_MESSAGES` in `openshelf_os_server.errors`),
    so they must not change.
    """

    ZERO_COMMAND_FAILED = "scale_zero_command_failed"
    ZERO_TIMEOUT = "scale_zero_timeout"
    WEIGHT_COMMAND_FAILED = "scale_weight_command_failed"
    WEIGHT_TIMEOUT = "scale_weight_timeout"


class ScaleCalibrationResult(BaseModel):
    """Outcome of a zero or weight calibration.

    On success, `status` is the calibration state that confirmed it. On failure, `code` is
    the fault code and `error` the operator sentence; `status` is set only after a timeout.
    """

    success: bool
    error: str | None = None
    code: ScaleCalibrationErrorCode | None = None
    status: ScaleCalibrationState | None = None
