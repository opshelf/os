"""Machines are built with and without their axis limit switches fitted."""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List
from unittest.mock import AsyncMock

import pytest

import openshelf_os.common as c
from hardware.exceptions import MotorLimitError
from hardware.motor import Motor
from openshelf_os.tool import _create_motor_if_enabled as create_tool_motor

TOOL_PARAMETERS = {
    "IDLE_POSITION": [0, 0],
    "PICKUP_POSITION_L": [0, 0],
    "PICKUP_POSITION_H": [0, 0],
    "PICKUP_POSITION_MULTI_ITEM": [0, 0],
    "SCAN_POSITION": [0, 0],
    "STAGE_EXTENSION_IO_BOX": 1,
    "STAGE_EXTENSION_IO_BOX_MULTI_ITEM": 1,
    "STAGE_NUDGE": 1,
    "STAGE_EXTENSION_SHELF_FRONT": 1,
    "STAGE_EXTENSION_SHELF_BACK": 1,
    "Z_EXTENSION_PICK": 1,
    "Z_EXTENSION_PLACE": 1,
    "Z_EXTENSION_IO": 1,
    "Z_EXTENSION_IO_MULTI_ITEM": 1,
    "Z_MOVE_RPM": 1,
    "Z_MOVE_ACCEL": 1,
    "ROTATION_FRONT": 0,
    "ROTATION_BACK": 0,
}

DEFAULT_LIMIT_PINS = (
    "x_lim_min",
    "y_lim_min",
    "z_lim_min",
    "s_lim_min",
    "r_lim_min",
    "io_lim_min",
    "x_lim_minunsafe",
    "x_lim_maxunsafe",
)


class LimitInput:
    """A switch that never engages, which is what an unfitted input reads."""

    def __init__(self, name: str) -> None:
        self.name = name

    def read(self) -> bool:
        return False


class FakeGpio:
    def __init__(self, pins: Iterable[str] = DEFAULT_LIMIT_PINS) -> None:
        self.pins = set(pins)
        self.requested: List[str] = []

    def has_pin(self, name: str) -> bool:
        return name in self.pins

    def input(self, name: str) -> LimitInput:
        self.requested.append(name)
        return LimitInput(name)


def motor_entry(name: str, motor_id: int, **overrides: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "motor_name": name,
        "motor_id": motor_id,
        "Ip": 30,
        "rpm": 100,
        "dr": 0,
        "mpr": 1.0,
        "accel": 100,
        "ret_rpm": 100,
        "lim": 100,
    }
    entry.update(overrides)
    return entry


@pytest.mark.asyncio
async def test_homing_a_motor_with_a_switch_still_requires_it_to_engage() -> None:
    motors = c.Motors.model_validate([motor_entry("stage", 3)])
    gpio = FakeGpio(pins=["s_lim_min"])

    motor = create_tool_motor(
        AsyncMock(), motors, "stage", None, logging.getLogger("test"), gpio, home_limit_pin="s_lim_min"
    )

    assert isinstance(motor, Motor)
    with pytest.raises(MotorLimitError, match="s_lim_min"):
        await motor._verify_home_limit_engaged()


def test_only_the_io_door_holds_its_drive_through_the_homing_trip() -> None:
    # The door homes at the end of every IO cycle while Z carries a tray; its trip hold keeps
    # that home off the shared bus. Tool axes trip up to ~1 s after their switches, past the
    # door's hold, and home only when nothing is carried.
    from types import SimpleNamespace

    from openshelf_os.iobox.door import DOOR_HOME_TRIP_HOLD_S
    from openshelf_os.iobox.iobox import IOBox

    motors = c.Motors.model_validate([motor_entry("door", 31), motor_entry("stage", 3)])
    gpio = FakeGpio()
    iobox = IOBox(AsyncMock(), AsyncMock(), SimpleNamespace(motors=motors, scale=SimpleNamespace(enabled=False), curtain=None), gpio=gpio)
    stage = create_tool_motor(
        AsyncMock(), motors, "stage", None, logging.getLogger("test"), gpio, home_limit_pin="s_lim_min"
    )

    assert iobox.door.motor._home_trip_hold_s == DOOR_HOME_TRIP_HOLD_S
    assert "io_lim_min" in gpio.requested
    assert stage._home_trip_hold_s is None
