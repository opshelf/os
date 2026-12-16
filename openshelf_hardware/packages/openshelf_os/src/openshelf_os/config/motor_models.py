"""Config models for the motors in config.json, and the names and ids that identify them."""

from collections.abc import Iterator
from enum import IntEnum, StrEnum
from typing import Any, Literal, Self, overload

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_validator,
    model_validator,
)

from openshelf_os.exceptions import ConfigError


class MotorName(StrEnum):
    """The motor_name of each axis in config.json."""

    X_AXIS = "x_axis"
    Y_AXIS = "y_axis"
    Z_AXIS = "z_axis"
    STAGE = "stage"
    ROTATE = "rotate"
    DOOR = "door"
    FRIDGE_DOOR = "fridge_door"


class MotorId(IntEnum):
    """Modbus unit id of each drive on the motor bus."""

    Y_AXIS = 2
    STAGE = 3
    ROTATE = 4
    X_AXIS = 5
    GRIPPER = 9
    FRIDGE_DOOR = 20
    Z_AXIS = 30
    DOOR = 31


class RotatePosition(StrEnum):
    """The way the tool is turned: its ROTATION_FRONT or ROTATION_BACK angle."""

    FRONT = "front"
    BACK = "back"


class RotateLoc(StrEnum):
    """The end of the X rotation window every turn happens at: near is low X, far is high X, and
    either is whichever of the two makes X travel least. None turns anywhere in the window."""

    NEAR = "near"
    FAR = "far"
    EITHER = "either"
    NONE = "none"


class XRotation(BaseModel):
    """Where on X the tool may turn: it only clears the gantry uprights while X is at least
    `offset_mm` from both ends of its travel."""

    model_config = ConfigDict(frozen=True)

    lower_lim_mm: float
    lim_mm: float
    offset_mm: float = 75.0
    # The clearance move lands on the range edge; encoder reads settle a few hundredths either side.
    tolerance_mm: float = 1.0

    @model_validator(mode="after")
    def _validate_travel(self) -> Self:
        """Refuse a travel too short to leave the offset at both ends.

        Raises ConfigError, which pydantic passes through rather than wrapping in a
        ValidationError, so callers see the same error as for any other bad config.
        """
        if self.lim_mm - self.lower_lim_mm < 2 * self.offset_mm:
            raise ConfigError(
                f"X travel {self.lower_lim_mm:g}-{self.lim_mm:g}mm is too short to rotate "
                f"{self.offset_mm:g}mm from each end"
            )
        return self

    def shortest_trip_loc(
        self, x_mm: float, rotate_loc: RotateLoc, next_x_mm: float | None = None
    ) -> RotateLoc:
        """Settle EITHER as NEAR or FAR, whichever makes X travel least from `x_mm` to the turn
        and on to `next_x_mm`; any other rotate_loc is returned as it is.

        Without `next_x_mm` X comes back to `x_mm`, so the closer end wins. Equal trips also go
        to the closer end, then to NEAR.
        """
        if rotate_loc != RotateLoc.EITHER:
            return rotate_loc
        end_x_mm = x_mm if next_x_mm is None else next_x_mm

        def trip(loc: RotateLoc) -> tuple[float, float]:
            turn_x_mm, _ = self.rotation_range(loc)
            to_turn_mm = abs(x_mm - turn_x_mm)
            # Rounded so that float noise does not decide between equal trips.
            return round(to_turn_mm + abs(end_x_mm - turn_x_mm), 3), to_turn_mm

        return min((RotateLoc.NEAR, RotateLoc.FAR), key=trip)

    def rotation_range(self, rotate_loc: RotateLoc) -> tuple[float, float]:
        """The (min, max) X a turn may start at: the whole window for NONE, or only its near
        (low X) or far (high X) edge. EITHER has no single range: pass it through
        shortest_trip_loc."""
        if rotate_loc == RotateLoc.EITHER:
            raise ValueError("rotate_loc 'either' has no single range; use shortest_trip_loc first")
        near_mm = self.lower_lim_mm + self.offset_mm
        far_mm = self.lim_mm - self.offset_mm
        if rotate_loc == RotateLoc.NEAR:
            return near_mm, near_mm
        if rotate_loc == RotateLoc.FAR:
            return far_mm, far_mm
        return near_mm, far_mm

    def can_rotate_at_x(self, x_mm: float, rotate_loc: RotateLoc) -> bool:
        """Whether `x_mm` is inside the range for `rotate_loc`, give or take the tolerance."""
        min_mm, max_mm = self.rotation_range(self.shortest_trip_loc(x_mm, rotate_loc))
        return min_mm - self.tolerance_mm <= x_mm <= max_mm + self.tolerance_mm


class Motor(BaseModel):
    """One motor's entry in config.json: its drive settings, travel limits and homing.

    Positions and limits are in mm, or degrees on rotate. Logical positions run from 0 to `lim`
    and are what the rest of the code uses; physical positions are the drive's own, and
    `phys_at_zero` and `phys_at_max` map one onto the other.
    """

    motor_name: MotorName
    motor_id: MotorId
    enabled: bool = Field(default=True)
    # Machines are built with and without the axis limit switches. When false the
    # motor's home limit input is never read and homing does not require it to
    # engage. Left true, a missing switch reads not engaged and blocks
    # initialization.
    limit_switches_enabled: bool = Field(default=True)
    rotation_safe_stage_extension_enabled: bool = Field(default=False)
    rotation_safe_stage_extension_mm: float = Field(default=8.5, ge=0)
    # Rotate only, and required there: X moves to this end of the rotation window before every
    # turn; "either" picks the end that makes X travel least. "none" turns anywhere in the window, moving X only when it is outside.
    rotate_loc: RotateLoc | None = Field(default=None)
    Ip: int = Field(..., ge=0)
    # Y only: peak current (0.1 A) for moves that go down, including the homing seek. Lifting
    # stays at Ip. None runs every move at Ip. 30 measured on lb4a-9 with 5 kg (2026-11-23):
    # descent clean down to 2.0 A, lift stalled at 2.5 A.
    descent_Ip: int | None = Field(default=None, gt=0)
    rpm: int = Field(..., gt=0)
    dr: Literal[0, 1]
    mpr: float = Field(..., gt=0)
    accel: int = Field(..., gt=0)
    ret_rpm: int = Field(..., gt=0)
    home_rpm: int | None = Field(default=None, gt=0)
    # Peak current (0.1 A) for the homing seek, at most Ip. A seek that misses its switch runs
    # into the hard stop at this current: lb4a-9's rotate flag broke repeatedly at full Ip.
    # None seeks at Ip (Y: at descent_Ip).
    home_Ip: int | None = Field(default=None, gt=0)
    # Speed to find the switch when homing starts off it without an approach (position lost,
    # e.g. a drive power cycle); the axis then backs off and takes the final stop at home_rpm.
    # The flag still takes one stop at this speed. None seeks the whole way at home_rpm.
    home_fast_rpm: int | None = Field(default=None, gt=0)
    # How far from zero a homed axis may read and still count as home. Compliant axes such
    # as the IO door spring back off their stop (lb4a-3 read 0.496 mm); the door's closed
    # check accepts that instead of re-homing.
    home_zero_tolerance_mm: float = Field(default=0.25, gt=0)
    lim: int | float = Field(..., gt=0)
    lower_lim: int | float = Field(default=0, ge=0)
    phys_at_zero: int | float | None = Field(default=None)
    phys_at_max: int | float | None = Field(default=None)
    position_reg_high: int = Field(default=0x602C)
    position_reg_low: int = Field(default=0x602D)
    status_reg: int = Field(default=0x1003)
    status_fault_bit: int | None = Field(default=0)
    status_complete_bit: int = Field(default=5)
    brake_output_function: Literal[0x24, 0xA4] | None = Field(default=None)
    brake_release_delay_ms: int = Field(default=250, ge=0, le=1500)
    brake_engagement_delay_ms: int = Field(default=250, ge=0, le=1500)
    brake_engagement_speed_threshold: int = Field(default=10, ge=0, le=500)
    control_mode: Literal[0, 2] = Field(default=2)
    ppr: int = Field(default=10000, ge=200, le=100000)
    encoder_resolution_cpr: int = Field(default=4000, ge=200, le=20000)
    max_following_error: int = Field(default=4000, ge=100, le=65535)
    stall_timeout_s: float = Field(default=5.0, gt=0)

    @field_validator("motor_name", mode="before")
    @classmethod
    def _strip_name(cls, v: Any) -> Any:
        """Drop whitespace around the name before it is matched to a MotorName."""
        return v.strip() if isinstance(v, str) else v

    @field_validator("lim")
    @classmethod
    def _lim_positive(cls, v: int | float) -> int | float:
        """Reject a travel limit of zero or less."""
        if v <= 0:
            raise ValueError("lim must be > 0")
        return v

    @model_validator(mode="after")
    def _validate_rotate_loc(self) -> Self:
        """Require rotate_loc on the rotate motor and refuse it on any other."""
        if self.motor_name == MotorName.ROTATE:
            if self.rotate_loc is None:
                raise ValueError(
                    f"Motor '{self.motor_name}': rotate_loc is required; set near, far, either or none"
                )
        elif self.rotate_loc is not None:
            raise ValueError(
                f"Motor '{self.motor_name}': rotate_loc is only supported on rotate"
            )
        return self

    @model_validator(mode="after")
    def _validate_descent_current(self) -> Self:
        """Allow descent_Ip only on Y, and never above Ip."""
        if self.descent_Ip is None:
            return self
        if self.motor_name != MotorName.Y_AXIS:
            raise ValueError(
                f"Motor '{self.motor_name}': descent_Ip is only supported on y_axis"
            )
        if self.descent_Ip > self.Ip:
            raise ValueError(
                f"Motor '{self.motor_name}': descent_Ip ({self.descent_Ip}) cannot exceed Ip ({self.Ip})"
            )
        return self

    @model_validator(mode="after")
    def _validate_home_current(self) -> Self:
        """Keep home_Ip at or below Ip, and home_fast_rpm off Y and above the final homing speed."""
        if self.home_Ip is not None and self.home_Ip > self.Ip:
            raise ValueError(
                f"Motor '{self.motor_name}': home_Ip ({self.home_Ip}) cannot exceed Ip ({self.Ip})"
            )
        if self.home_fast_rpm is not None:
            # Y homes with a following-error trip and a settle lift that the two-stage seek skips.
            if self.motor_name == MotorName.Y_AXIS:
                raise ValueError(
                    "Motor 'y_axis': home_fast_rpm is not supported on y_axis"
                )
            final_rpm = self.home_rpm or self.ret_rpm
            if self.home_fast_rpm <= final_rpm:
                raise ValueError(
                    f"Motor '{self.motor_name}': home_fast_rpm ({self.home_fast_rpm}) must exceed "
                    f"the final homing speed ({final_rpm})"
                )
        return self

    @model_validator(mode="after")
    def _validate_physical_endpoints(self) -> Self:
        """Check that the physical endpoints differ and lie between 0 and `lim`.

        phys_at_zero may be the larger one: the drive then counts down as the axis moves out.
        """
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim

        if p0 == pm:
            raise ValueError(
                f"Motor '{self.motor_name}': phys_at_zero ({p0}) and phys_at_max ({pm}) "
                "cannot be equal"
            )

        phys_min = min(p0, pm)
        phys_max = max(p0, pm)

        if phys_min < 0:
            raise ValueError(
                f"Motor '{self.motor_name}': physical endpoints must be >= 0, "
                f"got phys_at_zero={p0}, phys_at_max={pm}"
            )

        if phys_max > self.lim:
            raise ValueError(
                f"Motor '{self.motor_name}': physical endpoints must be <= lim ({self.lim}), "
                f"got phys_at_zero={p0}, phys_at_max={pm}"
            )

        return self

    @model_validator(mode="after")
    def _validate_y_axis_controller_profile(self) -> Self:
        """Hold Y to the one drive profile its motor and gearing were specified for."""
        if self.motor_name != MotorName.Y_AXIS:
            return self

        required_profile = {
            "Ip": 60,
            "control_mode": 2,
            "ppr": 10000,
            "encoder_resolution_cpr": 4000,
            "brake_output_function": 0x24,
            "brake_release_delay_ms": 250,
            "brake_engagement_delay_ms": 250,
            "brake_engagement_speed_threshold": 10,
        }
        mismatches = [
            f"{field}={getattr(self, field)} (expected {expected})"
            for field, expected in required_profile.items()
            if getattr(self, field) != expected
        ]
        if mismatches:
            raise ValueError(
                "Y-axis controller profile does not match the supplied 6.0 A, "
                "1000-PPR motor data and application gearing: " + ", ".join(mismatches)
            )

        return self

    def logical_to_physical(self, logical: float) -> float:
        """Convert an axis position to the drive's position."""
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim

        return p0 + (logical / self.lim) * (pm - p0)

    def physical_to_logical(self, physical: float) -> float:
        """Convert a drive position to the axis position."""
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim

        return (physical - p0) / (pm - p0) * self.lim

    def logical_to_physical_delta(self, logical_delta: float) -> float:
        """Convert a distance, not a position; the sign flips when the mapping is inverted."""
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim
        scale = (pm - p0) / self.lim

        return logical_delta * scale


class Motors(RootModel[list[Motor]]):
    """The motors list in config.json, in file order."""

    def __iter__(self) -> Iterator[Motor]:  # type: ignore[override]
        """Iterate over the motors, not over the model's fields as pydantic does by default."""
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    @overload
    def __getitem__(self, index: int) -> Motor: ...

    @overload
    def __getitem__(self, index: slice) -> list[Motor]: ...

    def __getitem__(self, index: int | slice) -> Motor | list[Motor]:
        return self.root[index]

    def by_name(self, name: MotorName) -> Motor:
        """The motor called `name`; raises KeyError when the config has none."""
        for m in self.root:
            if m.motor_name == name:
                return m
        raise KeyError(f"Motor with name '{name}' not found")
