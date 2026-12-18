"""Config models, enums and dataclasses for the cherry picker's motors, and the names and ids
that identify them."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Self

from pydantic import BaseModel, Field, model_validator

from openshelf_os.config.bus_models import ModbusBusConfig
from openshelf_os.config.motor_models import Motor as MotorConfig

# ── All motors ───────────────────────────────────────────────────────────────────────────────
# Names, units, refusal codes and readings shared by every cherry picker motor.


class CherryPickerMotorName(StrEnum):
    """The name of each cherry picker motor: in config, logs and the motion start slot.

    Kept apart from MotorName: Motor gives "y_axis" the LB4A lift's 6 A current, brake and
    parking, and this Y is a horizontal gantry axis.
    """

    X = "cp_x"
    Y = "cp_y"
    Z = "cp_z"
    TUBE_GRIPPER = "cp_tube_gripper"
    REVOLUTE = "cp_revolute"


class MotorUnit(StrEnum):
    """The unit a motor's position is set and read in."""

    MM = "mm"  # gantry axes: distance from home
    PERCENT = "percent"  # tube gripper: share of the measured stroke, 0 open, 100 closed
    DEGREES = "degrees"  # revolute: angle from where its drive powered up


class RefusalCode(StrEnum):
    """Why the cherry picker refused a motion before anything moved. Each is also an API error
    code with its own operator sentence."""

    BUSY = "cherry_picker_busy"  # another cherry picker motion is running
    NOT_HOMED = "cherry_picker_not_homed"
    OUT_OF_RANGE = "cherry_picker_out_of_range"
    Z_NOT_UP = "cherry_picker_z_not_up"  # X or Y asked to move with the gripper lowered
    AXIS_MOVING = "cherry_picker_axis_moving"  # Z asked to move while X or Y travel, or back


@dataclass(frozen=True)
class MotorReading:
    """One motor's state for display: whether its drive answered and where it is."""

    name: CherryPickerMotorName
    unit: MotorUnit
    connected: bool  # the drive answered a position read
    position: float | None  # in `unit`; None when unread or not yet meaningful (unhomed gripper)
    homed: bool | None  # None for the revolute, which has no home
    minimum: float  # travel a move may target, in `unit`
    maximum: float


# ─────────────────────────────────────────────────────────────────────────────────────────────

# ── Gantry (X, Y, Z) ─────────────────────────────────────────────────────────────────────────
# Ids and config for the gantry axes (gantry.py).


class CherryPickerMotorId(IntEnum):
    """Modbus unit id of each axis drive on the cherry picker's motor bus."""

    X = 1
    Y = 3
    Z = 4


class CherryPickerMotorConfig(MotorConfig):
    """A cherry picker axis: the shared motor settings under the cherry picker's names and ids."""

    motor_name: CherryPickerMotorName  # type: ignore[assignment]
    motor_id: CherryPickerMotorId  # type: ignore[assignment]


# ─────────────────────────────────────────────────────────────────────────────────────────────

# ── Tube gripper ─────────────────────────────────────────────────────────────────────────────
# Config, enums and dataclasses for the tube gripper (tube_gripper.py).


class TubeGripperConfig(BaseModel):
    """The tube gripper's drive (an IC42 integrated stepper) and its grip settings."""

    motor_id: int = 6
    open_offset_pulses: int = Field(500, ge=0, le=0x3FFF)  # backed off the open stop
    close_offset_pulses: int = Field(0, ge=0, le=0x3FFF)  # backed off the stall; 0: closed is 0
    grip_force_pct: int = Field(100, ge=0, le=100)
    jog_rpm: float = Field(100.0, gt=0)


class ZeroRef(StrEnum):
    """What the tube gripper's position 0 means: set by the last collision-home crash."""

    OPEN = "open"
    CLOSED = "closed"


class JawDirection(IntEnum):
    """Collision-home direction bit that drives the jaws open or closed (confirmed on this
    unit)."""

    OPEN = 0
    CLOSE = 1


@dataclass(frozen=True)
class GripperPulses:
    """Pulse thresholds the tube gripper judges its moves by."""

    min_stroke: int = 200  # a crash that moves less than this did not move the jaws
    short_open: int = 200  # an open ending further than this from its target pushes on a stop
    stuck_move: int = 50  # a move of more than this that went no further than this is stuck


@dataclass(frozen=True)
class PercentMove:
    """The result of a tube gripper percent move, in encoder pulses."""

    start: int
    target: int
    final: int | None  # last position read; None if no read succeeded
    settled: bool  # False if it never settled and torque was cut


# ─────────────────────────────────────────────────────────────────────────────────────────────


# ── Revolute joint ───────────────────────────────────────────────────────────────────────────
# Config for the revolute joint that turns the tube gripper (revolute.py).


class RevoluteConfig(BaseModel):
    """The revolute's drive (an IC42 integrated stepper), which turns the tube gripper."""

    motor_id: int = 5
    speed_rpm: float = Field(100.0, gt=0)
    # Angles a move may target, from the power-up position. The script's positions spanned one
    # turn (0 and 12000 counts); widen only once the gripper's cabling is known to allow it.
    min_degrees: float = 0.0
    max_degrees: float = 360.0


# ─────────────────────────────────────────────────────────────────────────────────────────────


# ── Cherry picker ────────────────────────────────────────────────────────────────────────────
# The whole cherry picker as it appears in config.json (robot.cherry_picker).


class CherryPickerConfig(BaseModel):
    """robot.cherry_picker in config.json: whether the cherry picker is fitted, and every one of
    its motors. Off by default, so a config without the section loads as before."""

    enabled: bool = False
    # The RS-485 bus every cherry picker motor is on (the script ran it at 115200 baud, 8N1);
    # required once enabled. Not the LB4A's motor bus: Y (3) and Z (4) share its stage and
    # rotate ids.
    bus: ModbusBusConfig | None = None
    # The gantry axes (cp_x, cp_y, cp_z); required once enabled.
    motors: list[CherryPickerMotorConfig] = Field(default_factory=list)
    tube_gripper: TubeGripperConfig = Field(default_factory=TubeGripperConfig)
    revolute: RevoluteConfig = Field(default_factory=RevoluteConfig)

    @model_validator(mode="after")
    def _validate_motors(self) -> Self:
        """Refuse a config the cherry picker cannot start with: a motor in `motors` that is not
        a gantry axis, an axis listed twice, two motors sharing a bus id, or (when enabled) no
        bus or a gantry axis missing or disabled."""
        axes = (CherryPickerMotorName.X, CherryPickerMotorName.Y, CherryPickerMotorName.Z)
        names = [motor.motor_name for motor in self.motors]
        strays = sorted({name.value for name in names if name not in axes})
        if strays:
            raise ValueError(
                f"cherry picker motors holds gantry axes only, not: {', '.join(strays)}"
            )
        repeated = sorted({name.value for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"cherry picker motors listed more than once: {', '.join(repeated)}")

        ids = [int(motor.motor_id) for motor in self.motors]
        ids += [self.tube_gripper.motor_id, self.revolute.motor_id]
        shared = sorted({unit for unit in ids if ids.count(unit) > 1})
        if shared:
            raise ValueError(
                f"cherry picker motors share bus ids: {', '.join(map(str, shared))}"
            )

        if self.enabled:
            if self.bus is None:
                raise ValueError("an enabled cherry picker needs its bus configured")
            enabled = {motor.motor_name for motor in self.motors if motor.enabled}
            missing = [name.value for name in axes if name not in enabled]
            if missing:
                raise ValueError(
                    "an enabled cherry picker needs these gantry motors enabled: "
                    + ", ".join(missing)
                )
        return self

    def require_bus_apart_from(self, ports: Mapping[str, Sequence[str]]) -> None:
        """Raise ValueError if the bus is on a port another bus uses. `ports` maps each other
        bus's name to every port it may open (the robot config supplies the LB4A's motor,
        scale and laser buses). The ids clash with the LB4A's (Y and Z with the stage and
        rotate), so on a shared bus one command would reach two drives. Nothing to check while
        disabled."""
        if not self.enabled or self.bus is None:
            return
        for name, candidates in ports.items():
            if self.bus.port in candidates:
                raise ValueError(
                    f"the cherry picker bus cannot use the {name} bus port {self.bus.port}"
                )


# ─────────────────────────────────────────────────────────────────────────────────────────────
