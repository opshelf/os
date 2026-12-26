"""Config models, enums and dataclasses for the cherry picker's motors, and the names and ids
that identify them."""

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, Field, model_validator

from openshelf_os.config.laser_models import LaserConfig
from openshelf_os.config.motor_models import Motor as MotorConfig

if TYPE_CHECKING:
    # Only for the annotation: flying.py imports the LB4A robot, which imports the cherry picker.
    from openshelf_os.laser_calibration.flying import FlyingScanSample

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
    UNKNOWN_SLOT = "cherry_picker_unknown_slot"  # no slot with that id on the shelf
    EMPTY_SLOT = "cherry_picker_empty_slot"  # the slot holds no labware
    UNKNOWN_WELL = "cherry_picker_unknown_well"  # a well name the slot's labware does not have
    UNKNOWN_LABWARE = "cherry_picker_unknown_labware"  # no labware definition with that name
    SLOT_FULL = "cherry_picker_slot_full"  # labware asked into a slot that already holds some
    NO_HOME = "cherry_picker_no_home"  # a home asked of the revolute, which has none
    # Save Calibration asked before both the gantry and the laser positions were set
    LASER_CALIBRATION_INCOMPLETE = "cherry_picker_laser_calibration_incomplete"
    LASER_NOT_FITTED = "cherry_picker_laser_not_fitted"  # the config leaves the laser off
    # The tube gripper's drive latched an alarm (an open pushed into its stop): it ignores
    # every command until a home restarts it
    GRIPPER_ALARM = "cherry_picker_gripper_alarm"
    # A laser sweep that would outlast the flying scan's per-line cap at the asked feed
    SWEEP_TOO_LONG = "cherry_picker_sweep_too_long"
    # Save asked before every sweep line found its edge, with at least two dividers, the same
    # number on each divider line
    SHELF_CALIBRATION_INCOMPLETE = "cherry_picker_shelf_calibration_incomplete"
    SLOT_OCCUPIED = "cherry_picker_slot_occupied"  # a slot the new layout drops holds labware
    WELL_EMPTY = "cherry_picker_well_empty"  # a pick from a well its occupancy grid marks empty
    WELL_OCCUPIED = "cherry_picker_well_occupied"  # a place into a well marked occupied
    LABWARE_EMPTY = "cherry_picker_labware_empty"  # a pick of the next tube, with none left
    LABWARE_FULL = "cherry_picker_labware_full"  # a place into the next empty well, with none
    RACK_DOCKED = "cherry_picker_rack_docked"  # hand edits to a docked rack's labware
    # a motion asked while the robot's tool is at or above the cherry picker's shelf
    TOOL_AT_SHELF = "cherry_picker_tool_at_shelf"
    # a motion asked while the robot's tool Y is not known (not homed), so it may be in the way
    TOOL_POSITION_UNKNOWN = "cherry_picker_tool_position_unknown"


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
    """Modbus unit id of each axis drive on the cherry picker's motor bus. X is 2, not its
    factory 1: the laser keeps 1, since it does not hold a changed id across a power cycle."""

    X = 2
    Y = 3
    Z = 4


class CherryPickerMotorConfig(MotorConfig):
    """A cherry picker axis: the shared motor settings under the cherry picker's names. The id
    is whatever the drive's DIP switches are set to (CherryPickerMotorId holds the defaults),
    so a robot whose drives are still on older ids keeps starting."""

    motor_name: CherryPickerMotorName  # type: ignore[assignment]
    motor_id: int = Field(ge=1, le=247, description="Modbus unit id, as set on the drive.")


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
    # where the last grip stalled: on a tube, or the closed stop with nothing in the jaws;
    # no measured stroke position, so no percent target can be taken from it
    TUBE = "tube"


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


# ── Laser ────────────────────────────────────────────────────────────────────────────────────
# Range and readings of the laser distance sensor beside the tube gripper (laser.py), and its
# calibration against the gantry.


@dataclass(frozen=True)
class LaserRange:
    """The distances the NA-W9308 measures, in mm. A reading outside them, 0 included (no
    return), saw nothing."""

    minimum_mm: float = 60.0
    maximum_mm: float = 140.0


@dataclass(frozen=True)
class LaserReading:
    """One laser distance, and whether it is a real return within the sensor's range."""

    distance_mm: float
    in_range: bool


class GantryLaserCal(BaseModel):
    """One laser calibration in progress: the gantry's X, Y, Z with the tube gripper touching a
    mark, and its X, Y, Z with the laser over the same mark plus the laser's distance reading
    there, in mm. Each is None until set; laser_offset() needs all three."""

    gantry: tuple[float, float, float] | None = Field(
        default=None, description="gantry X, Y, Z with the tube gripper over the mark, in mm"
    )
    laser: tuple[float, float, float] | None = Field(
        default=None, description="gantry X, Y, Z with the laser over the mark, in mm"
    )
    laser_reading_mm: float | None = Field(
        default=None,
        description="the laser's distance reading when the laser side was set, in mm; null when "
        "none was taken",
    )

    def laser_offset(self) -> tuple[float, float, float]:
        """Where the laser sits in the gantry's frame, in mm: in X and Y the gantry side minus
        the laser side; in Z the gantry side's Z minus the laser reading (gantry Z and the
        reading both grow downward). The laser is mounted at a fixed height, off the Z axis,
        so the laser side's Z plays no part. A surface the laser reads at distance r with the
        gantry at (x, y) is then touched by the gripper at (x, y, r) plus this offset, at any
        gantry Z.

        For example: the gripper touches the mark at Z 75, and the laser reads 90 over it, so
        the Z offset is 75 - 90 = -15. Later, a reading of 65 puts the surface at
        65 - 15 = Z 50.

        Raises ValueError unless both sides and the reading are set."""
        if self.gantry is None or self.laser is None or self.laser_reading_mm is None:
            raise ValueError("Set the gantry and the laser positions, with a laser reading, first")
        laser_x, laser_y, _laser_z = self.laser
        gantry_x, gantry_y, gantry_z = self.gantry
        return (
            gantry_x - laser_x,
            gantry_y - laser_y,
            gantry_z - self.laser_reading_mm,
        )


@dataclass(frozen=True)
class LaserSweep:
    """One laser sweep (CherryPickerGantry.sweep): `axis` flown from `start_mm` to `end_mm` at
    `rpm` with the other of X and Y held at `fixed_mm`, the laser read all the way.

    Each sample is a laser reading and the encoder position read just after it. A sample's
    `depth_mm` is None where the laser saw nothing in range (off the shelf, say): those are
    kept, since a step out of range is an edge too. `depth_position_mm` is where the beam was
    for that reading: the encoder position less velocity x `capture_latency_s` (and any extra
    bus delay before the encoder read). The samples run past `start_mm` and `end_mm` by the
    lead-in and lead-out the axis needs to reach a steady feed."""

    axis: CherryPickerMotorName
    fixed_mm: float
    start_mm: float
    end_mm: float
    rpm: int
    capture_latency_s: float
    samples: list["FlyingScanSample"]
    dropped_slow_reads: int  # reads whose encoder answered too late to place their depth
    failed_reads: int  # moving reads that failed (a garbled or missing reply) and were skipped
    duration_s: float  # the flight alone, without the moves before it or the home after


def default_laser_config() -> LaserConfig:
    """The cherry picker's NA-W9308, off until fitted: its factory id 1 on the cherry picker's
    bus (an id set on it does not survive a power cycle, so X's drive moved to 2), distance in
    input registers 0-1, 0.01 mm counts in the low word."""
    return LaserConfig(device_id=1, read_function_code=4)


# ─────────────────────────────────────────────────────────────────────────────────────────────

# ── Shelf calibration ────────────────────────────────────────────────────────────────────────
# What the laser sweeps over the shelf found (shelf_detection.py), and the shelf they put
# together. Positions are gantry X or Y, which is also the laser's frame.


@dataclass(frozen=True)
class ShelfDetection:
    """How sweeps over the shelf are read. Untuned: chosen before any real trace was taken."""

    # A surface this much nearer than the one before it is a new surface (shelf, divider)
    min_step_mm: float = 3.0
    # Readings in a row a new surface needs before it counts, so one stray read is not an edge
    confirm_samples: int = 3
    divider_width_mm: float = 9.0
    divider_width_tolerance_mm: float = 3.0
    # Sweep lines that differ by more than this are reported as disagreeing
    agreement_tolerance_mm: float = 2.0
    expected_pitch_mm: float = 105.0


SHELF_DETECTION = ShelfDetection()


@dataclass(frozen=True)
class ShelfEdgeLine:
    """One Y sweep from the open side towards the shelf, at gantry X `x_mm`: the Y where the
    laser first met the shelf (None when it did not), and the shelf's reading past it."""

    x_mm: float
    edge_y_mm: float | None
    surface_mm: float | None
    sweep: LaserSweep


@dataclass(frozen=True)
class SlotDivider:
    """One divider crossed by an X sweep from high X to low. `rising_mm` is the face the
    sweep met it by (its higher-X face, where the reading drops); `falling_mm` the face it left
    by (its lower-X face, where the surface falls away and the reading increases), which is
    where the next slot starts. Either is None when the sweep began or ended on the divider. The
    width is only judged when both faces stand next to shelf floor (`width_checked`): a face
    next to nothing in range is placed only to the nearest reading."""

    falling_mm: float | None
    rising_mm: float | None
    width_checked: bool

    @property
    def width_mm(self) -> float | None:
        """Distance between the faces, in mm; None unless both were found."""
        if self.falling_mm is None or self.rising_mm is None:
            return None
        return self.rising_mm - self.falling_mm


@dataclass(frozen=True)
class DividerLine:
    """One X sweep from high X to low at gantry Y `y_mm`: the shelf floor's reading, and the
    dividers in the order the sweep met them (highest X first)."""

    y_mm: float
    floor_mm: float | None
    dividers: list[SlotDivider]
    sweep: LaserSweep


@dataclass(frozen=True)
class ShelfFit:
    """The shelf the sweep lines put together, in the laser's frame (gantry X, Y).

    The shelf's Y axis runs along its front edge, the line fitted through the edge lines'
    points: nominally the gantry's -X, turned `rotation_deg` about Z, positive turning the
    shelf's +Y from the gantry's -X towards its -Y (the front edge's Y falls as X falls). That
    is (-cos, -sin) of it in gantry X, Y, and `rotation` is that turn as a 2D rotation matrix in the
    gantry's X, Y; the shelf's frame is it applied to the nominal one (SHELF_TO_LASER). The
    origin (`x_mm`, `y_mm`) is where the first divider's falling face meets the front edge.
    Slot n starts `(n - 1) * pitch_mm` along the shelf's Y. The rest says how well the lines
    agree, for the operator to judge."""

    x_mm: float
    y_mm: float
    rotation_deg: float
    rotation: list[list[float]]  # [[cos, -sin], [sin, cos]] of rotation_deg
    num_slots: int
    pitch_mm: float
    # Each divider's falling face against the even pitch, highest X first, in mm
    residuals_mm: list[float]
    # The shelf floor's laser reading: the shelf's Z in the laser's frame, where its floor is
    floor_mm: float
    edge_residual_mm: float  # farthest an edge line's point lies from the fitted front edge
    line_spread_mm: float  # largest disagreement between divider lines on one face
    # The first divider's angle off the shelf's X axis (square to the front edge); None with
    # fewer than two divider lines at different Y
    divider_skew_deg: float | None
    widths_ok: bool  # every judged divider within its width tolerance


@dataclass
class ShelfCal:
    """One shelf calibration in progress: each sweep line's result by line number. Kept until
    the API restarts; a line run again replaces its result."""

    edge_lines: dict[int, ShelfEdgeLine] = field(default_factory=dict)
    divider_lines: dict[int, DividerLine] = field(default_factory=dict)


# ─────────────────────────────────────────────────────────────────────────────────────────────


# ── Cherry picker ────────────────────────────────────────────────────────────────────────────
# The whole cherry picker as it appears in config.json (robot.cherry_picker).


# dr, mpr, rpm, home_rpm, accel and lim are cherrypicker_app.py's; Ip and ret_rpm (which the
# script never set) are the LB4A's x_axis values for X and Y and its Z_axis values for Z. The
# script marks Z's mechanics as unconfirmed, lim especially.
DEFAULT_GANTRY_MOTORS = [
    CherryPickerMotorConfig(
        motor_name=CherryPickerMotorName.X, motor_id=CherryPickerMotorId.X, Ip=36, dr=1,
        mpr=40.0, rpm=400, ret_rpm=64, home_rpm=100, accel=1000, lim=600,
    ),
    CherryPickerMotorConfig(
        motor_name=CherryPickerMotorName.Y, motor_id=CherryPickerMotorId.Y, Ip=36, dr=1,
        mpr=80.0, rpm=100, ret_rpm=64, home_rpm=50, accel=2000, lim=200,
    ),
    CherryPickerMotorConfig(
        motor_name=CherryPickerMotorName.Z, motor_id=CherryPickerMotorId.Z, Ip=16, dr=0,
        mpr=2, rpm=1400, ret_rpm=500, home_rpm=400, accel=500, lim=125,
    ),
]


class CherryPickerConfig(BaseModel):
    """robot.cherry_picker in config.json: whether the cherry picker is fitted, and every one of
    its motors. Off by default, so a config without the section loads as before. Its bus is
    robot.bus.cherry_picker, with the robot's other buses."""

    enabled: bool = False
    # The Z-up guard: X and Y move or home, and the tube gripper homes, only while Z is homed and
    # up, so the gripper is never dragged through the racks. Turn off only for bench work with
    # nothing under the gripper; Z still refuses to move while X or Y travel.
    z_guard_enabled: bool = True
    # The gantry axes (cp_x, cp_y, cp_z); required once enabled. A plain default (pydantic copies
    # it per instance) so the JSON schema carries it and the dev UI config page lists the axes.
    motors: list[CherryPickerMotorConfig] = Field(default=DEFAULT_GANTRY_MOTORS)
    tube_gripper: TubeGripperConfig = Field(default_factory=TubeGripperConfig)
    revolute: RevoluteConfig = Field(default_factory=RevoluteConfig)
    # The laser distance sensor on the cherry picker's bus; off unless enabled.
    laser: LaserConfig = Field(default_factory=default_laser_config)
    # The front-module shelf the cherry picker works over, set from the API
    # (PUT /api/cherry-picker/shelf-assignment): its cells hold docked trays, not storage. None
    # until assigned; ignored while the cherry picker is disabled.
    # Slot 1 sits over the shelf's first cell, and the cells count up with the slots.
    shelf_idx: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_motors(self) -> Self:
        """Refuse a config the cherry picker cannot start with: a motor in `motors` that is not
        a gantry axis, an axis listed twice, two motors (or an enabled laser and a motor)
        sharing a bus id, or (when enabled) a gantry axis missing or disabled. Robot checks the bus (robot.bus.cherry_picker)."""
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
        if self.laser.enabled:
            ids.append(self.laser.device_id)
        shared = sorted({unit for unit in ids if ids.count(unit) > 1})
        if shared:
            raise ValueError(
                f"cherry picker motors share bus ids: {', '.join(map(str, shared))}"
            )

        if self.enabled:
            enabled = {motor.motor_name for motor in self.motors if motor.enabled}
            missing = [name.value for name in axes if name not in enabled]
            if missing:
                raise ValueError(
                    "an enabled cherry picker needs these gantry motors enabled: "
                    + ", ".join(missing)
                )
        return self


# ─────────────────────────────────────────────────────────────────────────────────────────────
