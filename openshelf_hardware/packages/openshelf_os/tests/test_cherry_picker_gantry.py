"""X and Y never travel while the cherry picker's gripper may hang into a rack, Z never lowers while
they travel, and a failed axis does not leave the other one travelling. Real Motors on a simulated drive bus."""

import asyncio

import pytest
from hardware.exceptions import ModbusError, MotorError
from hardware.motors.motor import MotorStatus
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.gantry import CherryPickerGantry
from openshelf_os.cherry_picker.models import (
    CherryPickerConfig,
    CherryPickerMotorConfig,
)
from openshelf_os.exceptions import MovementError

X, Y, Z = 1, 3, 4
REVOLUTE, TUBE_GRIPPER = 5, 6
TRIGGER, STATUS, ALARM = 0x6002, 0x1003, 0x2203
MODE, POSITION_HIGH, POSITION_LOW, ENCODER_HIGH = 0x6200, 0x6201, 0x6202, 0x602C
START, SET_ZERO, STOP = 0x10, 0x21, 0x40
COMPLETE, FAULT = 1 << 5, 1 << 0
STEPS = 4


class Bus:
    """Three drives that cover each move in STEPS position reads; a homing seek ends at -1000."""

    def __init__(self) -> None:
        self.registers = {unit: {} for unit in (X, Y, Z, REVOLUTE, TUBE_GRIPPER)}
        self.position = dict.fromkeys((X, Y, Z), 5000)
        self.path: dict[int, list[int]] = {unit: [] for unit in (X, Y, Z)}
        self.triggers: list[tuple[int, int]] = []
        self.faulted: set[int] = set()
        self.silent: set[int] = set()

    def is_unit_busy(self, _unit) -> bool:
        return False

    async def write_single_register(self, unit, address, value, **_kwargs) -> None:
        if unit in self.silent:
            raise ModbusError(f"No response from unit {unit}")
        registers = self.registers[unit]
        registers[address] = value
        if address != TRIGGER:
            return
        self.triggers.append((unit, value))
        if value == START:
            start = self.position[unit]
            target = (
                (registers[POSITION_HIGH] << 16) | registers[POSITION_LOW]
                if (registers[MODE] == 1)
                else -1000
            )
            self.path[unit] = [
                start + (target - start) * step // STEPS for step in range(1, STEPS + 1)
            ]
        elif value == STOP:
            self.path[unit] = []
        elif value == SET_ZERO:
            self.position[unit] = 0

    async def read_holding_register_block(self, unit, address, count=1, **_kwargs):
        if address == ENCODER_HIGH:
            if self.path[unit] and unit not in self.faulted:
                self.position[unit] = self.path[unit].pop(0)
            raw = self.position[unit] & 0xFFFFFFFF
            return (raw >> 16, raw & 0xFFFF)
        return (0,) * count

    async def read_holding_registers(self, unit, address, count=1) -> int:
        if address == STATUS:
            if unit in self.faulted and self.path[unit]:
                return FAULT
            return 0 if self.path[unit] else COMPLETE
        return 0

    def started(self) -> list[int]:
        return [unit for unit, value in self.triggers if value == START]


def axis(name: str, unit: int, dr: int, mpr: float, lim: float):
    return CherryPickerMotorConfig.model_validate(
        {
            "motor_name": name,
            "motor_id": unit,
            "Ip": 10,
            "dr": dr,
            "mpr": mpr,
            "rpm": 100,
            "ret_rpm": 50,
            "accel": 1000,
            "lim": lim,
        }
    )


@pytest.fixture
def bus() -> Bus:
    return Bus()


def axes():
    return [
        axis("cp_x", X, 1, 40, 225),
        axis("cp_y", Y, 1, 80, 170),
        axis("cp_z", Z, 0, 4, 120),
    ]


@pytest.fixture(autouse=True)
def motion_faults_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hardware.motors.motor.MOTION_FAULT_DUMP_DIR", tmp_path / "motion_faults"
    )


@pytest.fixture
def gantry(bus) -> CherryPickerGantry:
    return CherryPickerGantry(bus, axes())


async def test_home_raises_z_before_x_and_y_then_the_gantry_moves(gantry, bus):
    await gantry.home()
    assert bus.started() == [Z, Y, X]

    await gantry.move_xy(100, 80)
    assert (bus.position[X], bus.position[Y]) == (25000, 10000)


async def test_x_and_y_stay_put_when_z_fails_to_home(gantry, bus):
    bus.faulted.add(Z)
    with pytest.raises(MotorError):
        await gantry.home()
    assert bus.started() == [Z]


async def test_x_and_y_are_refused_while_z_is_down(gantry, bus):
    await gantry.home()
    await gantry.z.move_to_position(20)
    bus.triggers.clear()

    for motion in (
        gantry.move_xy(100, 80),
        gantry.x.move_to_position(100),
        gantry.y.home(),
    ):
        with pytest.raises(MovementError, match="not up"):
            await motion
    assert bus.started() == []


@pytest.mark.parametrize("target", [(226, 80), (100, -1), (float("nan"), 80)])
async def test_a_target_outside_travel_moves_neither_axis(gantry, bus, target):
    await gantry.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="outside"):
        await gantry.move_xy(*target)
    assert bus.started() == []


async def test_an_unhomed_axis_moves_neither_axis(gantry, bus):
    await gantry.z.home()
    await gantry.y.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="cp_x is not homed"):
        await gantry.move_xy(100, 80)
    assert bus.started() == []


async def test_a_faulted_axis_stops_the_other(gantry, bus):
    await gantry.home()
    bus.triggers.clear()
    bus.faulted.add(X)
    with pytest.raises(MotorError):
        await gantry.move_xy(100, 160)
    assert sorted(bus.started()) == [X, Y]
    assert (Y, STOP) in bus.triggers
    assert bus.position[Y] < 20000


async def test_initialize_writes_every_peak_current_before_anything_moves(gantry, bus):
    at_first_start: list[dict] = []
    write = bus.write_single_register

    async def record(unit, address, value, **kwargs) -> None:
        if (address, value) == (TRIGGER, START) and not at_first_start:
            at_first_start.append({u: bus.registers[u].get(0x0191) for u in (X, Y, Z)})
        await write(unit, address, value, **kwargs)

    bus.write_single_register = record
    await gantry.initialize()
    assert at_first_start == [{X: 10, Y: 10, Z: 10}]
    assert bus.started() == [Z, Y, X]


async def test_nothing_moves_when_a_drive_does_not_answer_initialize(gantry, bus):
    bus.silent.add(X)
    with pytest.raises(MotorError):
        await gantry.initialize()
    assert bus.started() == []


async def test_z_is_refused_before_homing_and_outside_travel(gantry, bus):
    for motion in (gantry.move_z(20), gantry.z.move_to_position(20)):
        with pytest.raises(MovementError, match="not homed"):
            await motion
    await gantry.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="outside"):
        await gantry.move_z(121)
    assert bus.started() == []

    await gantry.move_z(20)
    assert bus.position[Z] == 50000


async def test_z_is_refused_while_x_and_y_move(gantry, bus):
    await gantry.home()
    bus.triggers.clear()
    travel = asyncio.create_task(gantry.move_xy(100, 80))
    while gantry.x._status is not MotorStatus.MOVING:
        await asyncio.sleep(0)

    with pytest.raises(MovementError, match="already moving"):
        await gantry.move_z(20)
    with pytest.raises(MovementError, match="X or Y is moving"):
        await gantry.z.move_to_position(20)

    await travel
    assert sorted(bus.started()) == [X, Y]


async def test_x_and_y_are_refused_while_z_starts_down(gantry, bus):
    await gantry.home()
    bus.triggers.clear()
    # Still at 0 mm: only the motion says the gripper is on its way down.
    gantry.z._status = MotorStatus.MOVING
    with pytest.raises(MovementError, match="Z is moving"):
        await gantry.x.move_to_position(100)
    assert bus.started() == []


async def test_the_tube_gripper_stays_still_when_the_gantry_fails_to_home(bus):
    # The jaws crash open and closed while homing; with Z still down in a rack they would hit
    # the neighbouring tubes.
    bus.faulted.add(Z)
    config = CherryPickerConfig(
        enabled=True, bus={"port": "/dev/ttyUSB0", "baudrate": 115200}, motors=axes()
    )
    picker = CherryPicker(bus, config)

    with pytest.raises(MotorError):
        await picker.home()
    assert bus.registers[TUBE_GRIPPER] == {}
