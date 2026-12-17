"""X and Y never travel while the cherry picker's gripper may hang into a rack, Z never lowers while
they travel, and a failed axis does not leave the other one travelling. Real Motors on a simulated drive bus."""

import asyncio

import pytest
from hardware.exceptions import ModbusError, MotorError
from hardware.motors.motor import MotorStatus
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.models import CherryPickerMotorConfig
from openshelf_os.exceptions import MovementError

X, Y, Z = 1, 3, 4
TRIGGER, STATUS, ALARM = 0x6002, 0x1003, 0x2203
MODE, POSITION_HIGH, POSITION_LOW, ENCODER_HIGH = 0x6200, 0x6201, 0x6202, 0x602C
START, SET_ZERO, STOP = 0x10, 0x21, 0x40
COMPLETE, FAULT = 1 << 5, 1 << 0
STEPS = 4


class Bus:
    """Three drives that cover each move in STEPS position reads; a homing seek ends at -1000."""

    def __init__(self) -> None:
        self.registers = {unit: {} for unit in (X, Y, Z)}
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


@pytest.fixture
def picker(bus, tmp_path, monkeypatch) -> CherryPicker:
    monkeypatch.setattr(
        "hardware.motors.motor.MOTION_FAULT_DUMP_DIR", tmp_path / "motion_faults"
    )
    return CherryPicker(
        bus,
        [
            axis("cp_x", X, 1, 40, 225),
            axis("cp_y", Y, 1, 80, 170),
            axis("cp_z", Z, 0, 4, 120),
        ],
    )


async def test_home_raises_z_before_x_and_y_then_the_gantry_moves(picker, bus):
    await picker.home()
    assert bus.started() == [Z, Y, X]

    await picker.move_xy(100, 80)
    assert (bus.position[X], bus.position[Y]) == (25000, 10000)


async def test_x_and_y_stay_put_when_z_fails_to_home(picker, bus):
    bus.faulted.add(Z)
    with pytest.raises(MotorError):
        await picker.home()
    assert bus.started() == [Z]


async def test_x_and_y_are_refused_while_z_is_down(picker, bus):
    await picker.home()
    await picker.z.move_to_position(20)
    bus.triggers.clear()

    for motion in (
        picker.move_xy(100, 80),
        picker.x.move_to_position(100),
        picker.y.home(),
    ):
        with pytest.raises(MovementError, match="not up"):
            await motion
    assert bus.started() == []


@pytest.mark.parametrize("target", [(226, 80), (100, -1), (float("nan"), 80)])
async def test_a_target_outside_travel_moves_neither_axis(picker, bus, target):
    await picker.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="outside"):
        await picker.move_xy(*target)
    assert bus.started() == []


async def test_an_unhomed_axis_moves_neither_axis(picker, bus):
    await picker.z.home()
    await picker.y.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="cp_x is not homed"):
        await picker.move_xy(100, 80)
    assert bus.started() == []


async def test_a_faulted_axis_stops_the_other(picker, bus):
    await picker.home()
    bus.triggers.clear()
    bus.faulted.add(X)
    with pytest.raises(MotorError):
        await picker.move_xy(100, 160)
    assert sorted(bus.started()) == [X, Y]
    assert (Y, STOP) in bus.triggers
    assert bus.position[Y] < 20000


async def test_initialize_writes_every_peak_current_before_anything_moves(picker, bus):
    at_first_start: list[dict] = []
    write = bus.write_single_register

    async def record(unit, address, value, **kwargs) -> None:
        if (address, value) == (TRIGGER, START) and not at_first_start:
            at_first_start.append({u: r.get(0x0191) for u, r in bus.registers.items()})
        await write(unit, address, value, **kwargs)

    bus.write_single_register = record
    await picker.initialize()
    assert at_first_start == [{X: 10, Y: 10, Z: 10}]
    assert bus.started() == [Z, Y, X]


async def test_nothing_moves_when_a_drive_does_not_answer_initialize(picker, bus):
    bus.silent.add(X)
    with pytest.raises(MotorError):
        await picker.initialize()
    assert bus.started() == []


async def test_z_is_refused_before_homing_and_outside_travel(picker, bus):
    for motion in (picker.move_z(20), picker.z.move_to_position(20)):
        with pytest.raises(MovementError, match="not homed"):
            await motion
    await picker.home()
    bus.triggers.clear()
    with pytest.raises(MovementError, match="outside"):
        await picker.move_z(121)
    assert bus.started() == []

    await picker.move_z(20)
    assert bus.position[Z] == 50000


async def test_z_is_refused_while_x_and_y_move(picker, bus):
    await picker.home()
    bus.triggers.clear()
    travel = asyncio.create_task(picker.move_xy(100, 80))
    while picker.x._status is not MotorStatus.MOVING:
        await asyncio.sleep(0)

    with pytest.raises(MovementError, match="already moving"):
        await picker.move_z(20)
    with pytest.raises(MovementError, match="X or Y is moving"):
        await picker.z.move_to_position(20)

    await travel
    assert sorted(bus.started()) == [X, Y]


async def test_x_and_y_are_refused_while_z_starts_down(picker, bus):
    await picker.home()
    bus.triggers.clear()
    # Still at 0 mm: only the motion says the gripper is on its way down.
    picker.z._status = MotorStatus.MOVING
    with pytest.raises(MovementError, match="Z is moving"):
        await picker.x.move_to_position(100)
    assert bus.started() == []
