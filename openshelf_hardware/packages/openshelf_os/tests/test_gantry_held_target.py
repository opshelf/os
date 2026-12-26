"""A gantry axis whose drive already holds the commanded pulse target is not re-commanded: the
drive would get zero pulses and the move would only wait out a no-op (lb4a-9, 2026-12-13: 278 of
668 places re-commanded x 0.1-0.18 mm short of the cell, ~0.7 s each, and x never moved). An
axis whose drive lost that frame (y parks between moves) still moves."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hardware.motors.motor import Motor, MotorStatus
from openshelf_os.common import AxisCoordinate
from openshelf_os.tool import Tool

X, Y = 5, 2
TRIGGER, POSITION_HIGH, POSITION_LOW, ENABLE, STATUS = (
    0x6002,
    0x6201,
    0x6202,
    0x000F,
    0x1003,
)
SO2_FUNCTION = 0x0159


def words(value: int) -> tuple[int, int]:
    value &= 0xFFFFFFFF
    return value >> 16, value & 0xFFFF


class Drive:
    """A closed-loop drive: a trigger sends (setpoint - command) pulses; the axis then settles
    `shortfall_mm` short of the setpoint on a positive move. A disabled drive takes up its
    command from where the axis stands, as the CL2B does."""

    def __init__(self, position_mm: float, shortfall_mm: float, enabled: bool) -> None:
        self.command = round(position_mm * 125)
        self.actual = self.command
        self.setpoint = self.command
        self.shortfall = round(shortfall_mm * 125)
        self.enabled = enabled
        self.pulses: list[int] = []
        self.path: list[int] = []

    def trigger(self) -> None:
        pulses = self.setpoint - self.command
        self.pulses.append(pulses)
        self.command = self.setpoint
        end = self.command - (self.shortfall if pulses > 0 else 0)
        if pulses == 0:
            end = self.actual
        self.path = [(self.actual + end) // 2, end, end]


class GantryBus:
    def __init__(self) -> None:
        self.drives = {
            X: Drive(400.0, shortfall_mm=0.13, enabled=True),
            Y: Drive(300.0, shortfall_mm=0.11, enabled=False),
        }

    def is_unit_busy(self, _unit) -> bool:
        return False

    async def write_single_register(self, unit, address, value, **_kwargs) -> None:
        drive = self.drives[unit]
        if address == POSITION_HIGH:
            drive.setpoint = (value << 16) | (drive.setpoint & 0xFFFF)
        elif address == POSITION_LOW:
            drive.setpoint = (drive.setpoint & ~0xFFFF) | value
        elif address == ENABLE:
            if value == 0:
                drive.command = drive.actual
            drive.enabled = bool(value)
        elif address == TRIGGER and value == 0x10:
            drive.trigger()

    def _read(self, unit, address) -> int:
        drive = self.drives[unit]
        if address == STATUS:
            return (1 << 5 if not drive.path else 0) | (1 << 1 if drive.enabled else 0)
        if address == SO2_FUNCTION:
            return 0x24
        return 0

    def _position(self, unit) -> tuple[int, int]:
        drive = self.drives[unit]
        if drive.path:
            drive.actual = drive.path.pop(0)
        return words(drive.actual)

    async def read_holding_registers(self, unit, address, count=1, **_kwargs):
        return self._read(unit, address)

    async def read_holding_register_block(self, unit, address, count=1, **_kwargs):
        if address == 0x602C:
            return self._position(unit)
        return tuple(self._read(unit, address + i) for i in range(count))


def gantry_params(motor_id: int, name: str, **extra) -> SimpleNamespace:
    return SimpleNamespace(
        motor_id=motor_id,
        motor_name=name,
        lim=1000.0,
        lower_lim=0.0,
        mpr=80.0,
        ppr=10000,
        rpm=300,
        accel=100,
        Ip=16,
        dr=0,
        status_reg=STATUS,
        status_complete_bit=5,
        status_fault_bit=None,
        physical_to_logical=lambda physical: physical,
        logical_to_physical=lambda logical: logical,
        **extra,
    )


def gantry_tool(bus: GantryBus) -> Tool:
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("openshelf_os.tool")
    tool._mx = Motor(bus, gantry_params(X, "x_axis"))
    tool._my = Motor(
        bus,
        gantry_params(
            Y,
            "y_axis",
            brake_output_function=0x24,
            brake_release_delay_ms=0,
            brake_engagement_delay_ms=0,
        ),
    )
    for motor, drive in ((tool._mx, bus.drives[X]), (tool._my, bus.drives[Y])):
        motor._is_homed = True
        motor._status = MotorStatus.STOPPED
        motor._cur_pos = drive.actual / 125
    tool._ensure_retracted = AsyncMock()
    tool._handle_fault = AsyncMock()
    return tool


@pytest.mark.asyncio
async def test_a_place_after_a_pick_in_the_same_cell_does_not_recommand_x_but_still_corrects_y(
    caplog,
):
    bus = GantryBus()
    tool = gantry_tool(bus)
    cell = AxisCoordinate(900.0, 600.0, 0, 0.0)

    await tool.move(cell)
    # Both stop short: x is left 0.13 mm off, y 0.11 mm, each past the 0.1 mm settle tolerance.
    assert bus.drives[X].pulses == [62500] and bus.drives[Y].pulses == [37500]
    assert tool._mx._cur_pos == pytest.approx(899.872)

    with caplog.at_level(logging.DEBUG, logger="openshelf_os.tool"):
        await tool.move(cell)

    # x holds its setpoint, so it is left alone; y parked in between, so its drive took up the
    # standing position and the re-move sends the 0.11 mm it is short.
    assert bus.drives[X].pulses == [62500]
    assert bus.drives[Y].pulses == [37500, 14]
    assert tool._my._cur_pos == pytest.approx(599.888, abs=0.01)
    (skip,) = [r for r in caplog.records if "holds its commanded pulse" in r.message]
    assert skip.levelno == logging.DEBUG and skip.axis == "x_axis"


@pytest.mark.asyncio
async def test_x_is_recommanded_once_its_drive_could_have_lost_the_setpoint():
    bus = GantryBus()
    tool = gantry_tool(bus)
    cell = AxisCoordinate(900.0, 300.0, 0, 0.0)
    await tool.move(cell)
    assert tool._mx.holds_pulse_target(900.0) is True

    await tool._mx.stop()
    assert tool._mx.holds_pulse_target(900.0) is False
    await tool.move(cell)

    assert bus.drives[X].pulses == [62500, 0]


@pytest.mark.asyncio
async def test_a_new_cell_is_always_commanded():
    bus = GantryBus()
    tool = gantry_tool(bus)
    await tool.move(AxisCoordinate(900.0, 300.0, 0, 0.0))

    await tool.move(AxisCoordinate(900.2, 300.0, 0, 0.0))

    assert bus.drives[X].pulses == [62500, 25]


@pytest.mark.parametrize(
    "reset",
    [
        lambda motor: motor.invalidate_position(),
        lambda motor: motor.set_fault(),
        lambda motor: setattr(motor, "_cur_pos", 899.0),
    ],
    ids=["position_invalidated", "faulted", "found_far_off"],
)
@pytest.mark.asyncio
async def test_the_held_target_is_forgotten_with_the_axis_frame(reset):
    bus = GantryBus()
    tool = gantry_tool(bus)
    await tool.move(AxisCoordinate(900.0, 300.0, 0, 0.0))
    assert tool._mx.holds_pulse_target(900.0) is True

    reset(tool._mx)

    assert tool._mx.holds_pulse_target(900.0) is False


@pytest.mark.parametrize(
    "reset",
    ["clear_alarm", "move_config", "disable", "_set_zero_position"],
)
@pytest.mark.asyncio
async def test_the_held_target_is_forgotten_after_any_drive_command(reset):
    bus = GantryBus()
    tool = gantry_tool(bus)
    await tool.move(AxisCoordinate(900.0, 300.0, 0, 0.0))

    await getattr(tool._mx, reset)()

    assert tool._mx.holds_pulse_target(900.0) is False


@pytest.mark.asyncio
async def test_y_held_energised_between_moves_still_gets_its_re_move():
    bus = GantryBus()
    tool = gantry_tool(bus)
    cell = AxisCoordinate(900.0, 600.0, 0, 0.0)

    async with tool._my.hold_enabled():
        await tool.move(cell)
        assert tool._my.holds_pulse_target(600.0) is False
        await tool.move(cell)

    # Inside the hold the drive kept its setpoint, so the re-move is sent and is zero pulses:
    # exactly as before this change.
    assert bus.drives[Y].pulses == [37500, 0]
