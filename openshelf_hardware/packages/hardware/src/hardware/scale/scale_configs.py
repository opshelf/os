"""Register map, enums, constants and reading models of the SJ-101D weighing module.

Shared by the driver (`hardware.scale.scale`) and by callers that pass readings around
without talking to the scale. Register addresses and values follow the SJ-101D_X manual
V1.04 (firmware version 104, `ScaleRegister.FIRMWARE_VERSION`); the V101 firmware uses
different calibration status bits and has no `WORD_ORDER` register.
"""

from __future__ import annotations

from enum import IntEnum, StrEnum

from pydantic import BaseModel, Field


class ScaleRegister(IntEnum):
    """Holding-register addresses of the weighing module.

    A `_HI`/`_LO` pair is one signed 32-bit value, high word first while `WORD_ORDER` is
    `WordOrder.ABCD`. Weight (0-1), decimal position (2) and status (3) are read together
    as one sample. `ZERO`, `APPLY_COMM_SETTINGS`, `CAL_ZERO` and `CAL_WEIGHT` are commands
    triggered by a write (`CalibrationCommand` for the two calibrations). Registers 5-10
    set zeroing and filtering. Registers 11-20 drive the limit outputs (manual §3.3, §5.4):
    an `OutputMode` per output, the hysteresis, whether outputs switch in real time or only
    once the weight is stable, and the two limits, in display counts (no decimal point).
    Registers 21-23 take effect only after a write to `APPLY_COMM_SETTINGS`.
    """

    WEIGHT_HI = 0
    DECIMAL_POSITION = 2
    STATUS = 3
    ZERO = 4
    ZERO_TRACKING = 5
    POWER_ON_ZERO = 6
    FILTER_SPEED = 7
    STABILIZATION_TIME = 8
    FILTER_AMPLITUDE = 9
    SAMPLE_RATE = 10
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
    BAUD_RATE = 21
    PARITY = 22
    DEVICE_ADDRESS = 23
    APPLY_COMM_SETTINGS = 24
    FULL_SCALE_HI = 25
    FULL_SCALE_LO = 26
    CAL_WEIGHT_HI = 27
    CAL_WEIGHT_LO = 28
    PRECISION = 29
    DIVISION = 30
    CAL_ZERO = 31
    CAL_WEIGHT = 32
    CAL_STATUS = 33
    WORD_ORDER = 34
    FIRMWARE_VERSION = 50


class ZeroTracking(IntEnum):
    """Register 5: how far from zero a stable weight is tracked back to zero, in divisions (e).

    While the weight is stable inside this range the module re-zeroes itself every 2 s.
    """

    E0_5 = 0
    E1_0 = 1
    E1_5 = 2
    E2_0 = 3
    E2_5 = 4
    E3_0 = 5
    E5_0 = 6


class PowerOnZero(IntEnum):
    """Register 6: whether the module zeroes whatever is on the pan when it powers on.

    `ZERO` zeroes at power-on even if the weight is not stable. `KEEP` starts from the zero
    point of the last manual zero.
    """

    ZERO = 0
    KEEP = 1


class FilterSpeed(IntEnum):
    """Registers 7 (filter speed) and 8 (stabilization time)."""

    FAST = 0
    MEDIUM = 1
    SLOW = 2


class FilterAmplitude(IntEnum):
    """Register 9: filter amplitude."""

    LOW = 0
    MEDIUM = 1
    HIGH = 2


class SampleRate(IntEnum):
    """Register 10: samples a second."""

    HZ_10 = 0
    HZ_40 = 1


class OutputMode(IntEnum):
    """When a limit output (buzzer, relay, OC1, OC2: registers 11-14) is active.

    `BELOW_LOWER_UNTIL_UPPER` is valid for the relay (register 12) only: the output turns
    on below the lower limit and off above the upper limit.
    """

    OFF = 0
    ABOVE_UPPER = 1
    BETWEEN = 2
    BELOW_LOWER = 3
    OUTSIDE = 4
    BELOW_LOWER_UNTIL_UPPER = 5


class OutputTiming(IntEnum):
    """Register 16: whether the limit outputs switch at once or wait for a stable weight."""

    REALTIME = 0
    WHEN_STABLE = 1


class BaudRate(IntEnum):
    """Register 21: serial baud rate."""

    B9600 = 0
    B14400 = 1
    B19200 = 2
    B38400 = 3
    B115200 = 4


class Parity(IntEnum):
    """Register 22: serial parity."""

    NONE = 0
    ODD = 1
    EVEN = 2


class ScaleDivision(IntEnum):
    """Register 30: the division (graduation) step, written as a code, not as the step.

    `ONE` is a step of 1, `TWO` of 2 and `FIVE` of 5 display counts.
    """

    ONE = 0
    TWO = 1
    FIVE = 2


class CalibrationCommand(IntEnum):
    """Values written to `CAL_ZERO` (31) or `CAL_WEIGHT` (32) to start a calibration.

    `WAIT_STABLE` waits for a stable reading before recording the point; `IMMEDIATE`
    records it at once. A weight calibration normally needs a successful zero calibration
    first and a load above the zero point; the two `WEIGHT_WITHOUT_ZERO` values (register
    32 only) calibrate the weight point without it. The manual gives both 0x101 and 0x111
    for that; by the pattern of the other values, 0x111 also skips the stability wait.
    """

    WAIT_STABLE = 0x01
    IMMEDIATE = 0x11
    WEIGHT_WITHOUT_ZERO = 0x101
    WEIGHT_WITHOUT_ZERO_IMMEDIATE = 0x111


class ScaleCalibrationStatus(IntEnum):
    """Bits of the calibration status register (`ScaleRegister.CAL_STATUS`), firmware V1.04.

    The bits combine: both points calibrated reads 0x0C.
    """

    CALIBRATING = 0x01
    FAILED = 0x02
    ZERO_OK = 0x04
    WEIGHT_OK = 0x08


class WordOrder(IntEnum):
    """Register 34: word order of every 32-bit value. The driver assumes `ABCD`."""

    ABCD = 0
    CDAB = 1


# A steady empty pan has nothing to settle, so this many consecutive stable zero
# reads end the wait early with no measurement (None) instead of the full timeout.
STABLE_ZERO_CONFIRM_READS = 3

# The V101 firmware takes at most 10 commands a second (V1.04: 20, with at least 50 ms
# between them), so the driver starts requests at least this far apart to suit either.
MIN_REQUEST_INTERVAL_S = 0.1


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

    @property
    def absolute_weight(self) -> float:
        """The weight without its sign: what occupancy checks and weighing use.

        A load reads negative when the module's zero sits above the empty pan, so callers
        that ask how much is on the scale use the magnitude, not the signed `weight`.
        """
        return abs(self.weight)


class ScaleCalibrationState(BaseModel):
    """The decoded calibration status register (`ScaleCalibrationStatus` bits)."""

    calibrating: bool
    failed: bool
    zero_ok: bool
    weight_ok: bool
    raw: int


class ScaleCalibrationParams(BaseModel):
    """The calibration settings in registers 25-30.

    `full_scale` and `calibration_weight` are display counts with the decimal point
    removed, in the unit the scale is calibrated in: 100.00 kg at precision 2 is 10000.
    """

    full_scale: int = Field(description="Scale range in display counts, without the decimal point (100.00 at precision 2 is 10000)")
    calibration_weight: int = Field(description="Reference weight in display counts, without the decimal point")
    precision: int = Field(description="Decimal places shown, 0-3")
    division: int = Field(description="Division step code (`ScaleDivision`): 0 is a step of 1, 1 a step of 2, 2 a step of 5. Read as stored, so a module set outside 0-2 still reads")


class ScaleCalibrationErrorCode(StrEnum):
    """Why a zero or weight calibration failed.

    These are our own fault codes, not the module's: the SJ-101D reports only the
    calibration status bits (`ScaleCalibrationStatus`). The values are the API error codes
    the server and the dev UI translate (`CODE_MESSAGES` in `openshelf_os_server.errors`),
    so they must not change.
    """

    ZERO_COMMAND_FAILED = "scale_zero_command_failed"
    ZERO_FAILED = "scale_zero_failed"
    ZERO_TIMEOUT = "scale_zero_timeout"
    WEIGHT_COMMAND_FAILED = "scale_weight_command_failed"
    WEIGHT_FAILED = "scale_weight_failed"
    WEIGHT_TIMEOUT = "scale_weight_timeout"


class ScaleCalibrationResult(BaseModel):
    """Outcome of a zero or weight calibration.

    On success, `status` is the calibration state that confirmed it. On failure, `code` is
    the fault code and `error` the operator sentence; `status` is set when the module
    reported the failure or the wait timed out, not when the command could not be sent.
    """

    success: bool
    error: str | None = None
    code: ScaleCalibrationErrorCode | None = None
    status: ScaleCalibrationState | None = None
