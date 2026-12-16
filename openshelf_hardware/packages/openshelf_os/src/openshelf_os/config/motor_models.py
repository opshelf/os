from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Any, Iterator, List, Literal, Optional, Union, overload

from pydantic import BaseModel, Field, RootModel, field_validator, model_validator


class MotorName(StrEnum):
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


def _positive(v: Union[int, float], name: str) -> Union[int, float]:
    if v <= 0:
        raise ValueError(f"{name} must be > 0")
    return v


class Motor(BaseModel):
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
    Ip: int = Field(..., ge=0)
    # Y only: peak current (0.1 A) for moves that go down, including the homing seek. Lifting
    # stays at Ip. None runs every move at Ip. 30 measured on lb4a-9 with 5 kg (2026-11-23):
    # descent clean down to 2.0 A, lift stalled at 2.5 A.
    descent_Ip: Optional[int] = Field(default=None, gt=0)
    rpm: int = Field(..., gt=0)
    dr: Literal[0, 1]
    mpr: float = Field(..., gt=0)
    accel: int = Field(..., gt=0)
    ret_rpm: int = Field(..., gt=0)
    home_rpm: Optional[int] = Field(default=None, gt=0)
    # Peak current (0.1 A) for the homing seek, at most Ip. A seek that misses its switch runs
    # into the hard stop at this current: lb4a-9's rotate flag broke repeatedly at full Ip.
    # None seeks at Ip (Y: at descent_Ip).
    home_Ip: Optional[int] = Field(default=None, gt=0)
    # Speed to find the switch when homing starts off it without an approach (position lost,
    # e.g. a drive power cycle); the axis then backs off and takes the final stop at home_rpm.
    # The flag still takes one stop at this speed. None seeks the whole way at home_rpm.
    home_fast_rpm: Optional[int] = Field(default=None, gt=0)
    # How far from zero a homed axis may read and still count as home. Compliant axes such
    # as the IO door spring back off their stop (lb4a-3 read 0.496 mm); the door's closed
    # check accepts that instead of re-homing.
    home_zero_tolerance_mm: float = Field(default=0.25, gt=0)
    lim: Union[int, float] = Field(..., gt=0)
    lower_lim: Union[int, float] = Field(default=0, ge=0)
    phys_at_zero: Optional[Union[int, float]] = Field(default=None)
    phys_at_max: Optional[Union[int, float]] = Field(default=None)
    position_reg_high: int = Field(default=0x602C)
    position_reg_low: int = Field(default=0x602D)
    status_reg: int = Field(default=0x1003)
    status_fault_bit: Optional[int] = Field(default=0)
    status_complete_bit: int = Field(default=5)
    brake_output_function: Optional[Literal[0x24, 0xA4]] = Field(default=None)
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
        return v.strip() if isinstance(v, str) else v

    @field_validator("lim")
    @classmethod
    def _lim_positive(cls, v):
        return _positive(v, "lim")

    @model_validator(mode="after")
    def _validate_descent_current(self) -> "Motor":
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
    def _validate_home_current(self) -> "Motor":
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
    def _validate_physical_endpoints(self) -> "Motor":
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
    def _validate_y_axis_controller_profile(self) -> "Motor":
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
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim

        return p0 + (logical / self.lim) * (pm - p0)

    def physical_to_logical(self, physical: float) -> float:
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim

        return (physical - p0) / (pm - p0) * self.lim

    def logical_to_physical_delta(self, logical_delta: float) -> float:
        p0 = self.phys_at_zero if self.phys_at_zero is not None else 0
        pm = self.phys_at_max if self.phys_at_max is not None else self.lim
        scale = (pm - p0) / self.lim

        return logical_delta * scale


class Motors(RootModel[List[Motor]]):
    def __iter__(self) -> Iterator[Motor]:  # type: ignore[override]
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    @overload
    def __getitem__(self, index: int) -> Motor: ...

    @overload
    def __getitem__(self, index: slice) -> List[Motor]: ...

    def __getitem__(self, index: int | slice) -> Motor | List[Motor]:
        return self.root[index]

    def by_name(self, name: MotorName) -> Motor:
        for m in self.root:
            if m.motor_name == name:
                return m
        raise KeyError(f"Motor with name '{name}' not found")
