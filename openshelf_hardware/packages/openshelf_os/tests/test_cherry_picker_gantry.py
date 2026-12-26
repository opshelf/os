"""X and Y never travel while the cherry picker's gripper may hang into a rack, Z never lowers while
they travel, and a failed axis does not leave the other one travelling. Real Motors on a simulated drive bus."""

import asyncio

import pytest
from hardware.exceptions import ModbusError, MotorError
from hardware.motors.motor import MotorStatus
from openshelf_os.cherry_picker.assemblies.subassembly_manager import SubassemblyManager
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.hardware.gantry import CherryPickerGantry
from openshelf_os.cherry_picker.models import (
    CherryPickerConfig,
    CherryPickerMotorConfig,
    CherryPickerMotorName,
    RefusalCode,
)
from openshelf_os.exceptions import MovementError
from openshelf_os.laser_calibration.flying import find_depth_threshold_crossings

X, Y, Z = 1, 3, 4
REVOLUTE, TUBE_GRIPPER = 5, 6
TRIGGER, STATUS, ALARM = 0x6002, 0x1003, 0x2203
MODE, POSITION_HIGH, POSITION_LOW, ENCODER_HIGH = 0x6200, 0x6201, 0x6202, 0x602C
START, SET_ZERO, STOP = 0x10, 0x21, 0x40
COMPLETE, FAULT = 1 << 5, 1 << 0
STEPS = 4


class Bus:
    """Three drives that cover each move in STEPS position reads, or in steps of `step_pulses`
    once that is set; a homing seek ends at -1000."""

    def __init__(self) -> None:
        self.registers = {unit: {} for unit in (X, Y, Z, REVOLUTE, TUBE_GRIPPER)}
        self.position = dict.fromkeys((X, Y, Z), 5000)
        self.path: dict[int, list[int]] = {unit: [] for unit in (X, Y, Z)}
        self.triggers: list[tuple[int, int]] = []
        self.faulted: set[int] = set()
        self.silent: set[int] = set()
        self.step_pulses: int | None = None
        # pulses a drive stops past each move's target, by unit, as a real axis settles
        self.overshoot: dict[int, int] = {}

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
            steps = STEPS
            if self.step_pulses is not None:
                steps = max(STEPS, abs(target - start) // self.step_pulses)
            self.path[unit] = [
                start + (target - start) * step // steps for step in range(1, steps + 1)
            ]
            self.path[unit][-1] += self.overshoot.get(unit, 0)
        elif value == STOP:
            self.path[unit] = []
        elif value == SET_ZERO:
            self.position[unit] = 0

    async def read_holding_register_block(self, unit, address, count=1, **_kwargs):
        if unit in self.silent:
            raise ModbusError(f"No response from unit {unit}")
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
    # A CherryPicker saves its shelf on first load: keep that out of the source tree.
    monkeypatch.setattr(
        "openshelf_os.cherry_picker.cherry_picker.SubassemblyManager",
        lambda: SubassemblyManager(tmp_path / "calibrated"),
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
    config = CherryPickerConfig(enabled=True, motors=axes())
    picker = CherryPicker(bus, config)

    with pytest.raises(MotorError):
        await picker.home()
    assert bus.registers[TUBE_GRIPPER] == {}


async def test_the_tube_gripper_does_not_home_with_z_lowered(bus):
    # The jaws crash open and closed while homing; lowered into a rack they would hit the
    # neighbouring tubes.
    picker = cherry_picker(bus)
    await picker.gantry.home()
    await picker.move_motor(CherryPickerMotorName.Z, 50)

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.home_motor(CherryPickerMotorName.TUBE_GRIPPER)
    assert refusal.value.code is RefusalCode.Z_NOT_UP
    assert bus.registers[TUBE_GRIPPER] == {}


def cherry_picker(bus: Bus) -> CherryPicker:
    config = CherryPickerConfig(enabled=True, motors=axes())
    return CherryPicker(bus, config)


async def test_a_jog_past_travel_is_refused_not_shortened(bus):
    picker = cherry_picker(bus)
    await picker.gantry.home()
    await picker.move_motor(CherryPickerMotorName.X, 220)
    bus.triggers.clear()

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.jog_motor(CherryPickerMotorName.X, 10)
    assert refusal.value.code is RefusalCode.OUT_OF_RANGE
    assert bus.started() == []


async def test_a_second_motor_is_refused_while_one_moves(bus):
    picker = cherry_picker(bus)
    await picker.gantry.home()
    move = asyncio.create_task(picker.move_motor(CherryPickerMotorName.X, 100))
    await asyncio.sleep(0)

    # the revolute is outside the gantry's own lock, so only the cherry picker's refuses it
    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.jog_motor(CherryPickerMotorName.REVOLUTE, 5)
    assert refusal.value.code is RefusalCode.BUSY
    await move
    assert bus.registers[REVOLUTE] == {}


async def test_a_drive_that_does_not_answer_reads_as_not_connected(bus):
    picker = cherry_picker(bus)
    bus.client = type("Client", (), {"connected": True})()
    bus.silent.add(X)

    readings = {reading.name: reading for reading in await picker.read_motors()}

    assert readings[CherryPickerMotorName.X].connected is False
    assert readings[CherryPickerMotorName.X].position is None
    assert readings[CherryPickerMotorName.Y].connected is True
    assert readings[CherryPickerMotorName.Y].homed is False


async def test_safe_move_raises_z_before_x_and_y_then_lowers_it(gantry, bus):
    await gantry.home()
    await gantry.z.move_to_position(20)
    bus.triggers.clear()

    await gantry.safe_move(100, 80, 30)

    started = bus.started()
    assert started[0] == Z and started[-1] == Z
    assert sorted(started[1:-1]) == [X, Y]
    assert (bus.position[X], bus.position[Y], bus.position[Z]) == (25000, 10000, 75000)


async def test_safe_move_goes_on_when_z_stops_just_past_safe_z(gantry, bus):
    # lb4a-3 stopped Z a few hundredths of a mm short of SAFE_Z_MM on the way up, and the Z-up
    # rule then refused the X and Y move of every cherry pick.
    await gantry.home()
    await gantry.z.move_to_position(20)
    bus.overshoot[Z] = 25  # 0.01 mm lower than commanded

    await gantry.safe_move(100, 80, 30)

    assert (bus.position[X], bus.position[Y]) == (25000, 10000)


async def test_safe_move_with_only_z_moves_only_z(gantry, bus):
    # X and Y left out are not commanded, so there is no reason to raise Z first.
    await gantry.home()
    bus.triggers.clear()

    await gantry.safe_move(z_mm=30)

    assert bus.started() == [Z]
    assert (bus.position[X], bus.position[Z]) == (0, 75000)


async def test_safe_move_over_where_x_and_y_already_are_moves_only_z(gantry, bus):
    # A pick or place over the well the gripper is above: no X or Y travel, so no trip up to
    # safe Z and back.
    await gantry.home()
    await gantry.move_xy(100, 80)
    await gantry.z.move_to_position(20)
    bus.triggers.clear()

    await gantry.safe_move(100, 80, 30)

    assert bus.started() == [Z]
    assert (bus.position[X], bus.position[Y], bus.position[Z]) == (25000, 10000, 75000)


async def test_safe_move_without_z_brings_z_back_to_where_it_was(gantry, bus):
    # X still only moves with Z up, so Z rises and returns rather than staying raised.
    await gantry.home()
    await gantry.z.move_to_position(20)
    bus.triggers.clear()

    await gantry.safe_move(x_mm=100)

    assert bus.started() == [Z, X, Z]
    assert (bus.position[X], bus.position[Y], bus.position[Z]) == (25000, 0, 50000)


async def test_safe_move_to_a_z_outside_travel_moves_nothing(gantry, bus):
    await gantry.home()
    bus.triggers.clear()

    with pytest.raises(CherryPickerRefusal) as refusal:
        await gantry.safe_move(100, 80, 121)
    assert refusal.value.code is RefusalCode.OUT_OF_RANGE
    assert bus.started() == []


async def test_place_with_an_unhomed_gripper_moves_nothing(bus):
    picker = cherry_picker(bus)
    await picker.gantry.home()
    bus.triggers.clear()

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.place(100, 80, 30)
    assert refusal.value.code is RefusalCode.NOT_HOMED
    assert bus.started() == []


async def test_picking_from_an_empty_slot_moves_nothing(bus):
    # With no labware there is no tube top to stop at: refuse before Z goes down.
    picker = cherry_picker(bus)
    await picker.gantry.home()
    bus.triggers.clear()

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.pick_tube(1, "A1")
    assert refusal.value.code is RefusalCode.EMPTY_SLOT
    assert bus.started() == []


async def test_cherry_pick_with_an_unhomed_gripper_moves_nothing(bus):
    # The place needs a homed gripper; finding out after the pick would strand the tube in
    # the jaws.
    picker = cherry_picker(bus)
    picker.subassembly_manager.add_labware("labware_24well", slot_id=1)
    await picker.gantry.home()
    bus.triggers.clear()

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.cherry_pick(1, "A1", 1, "B2")
    assert refusal.value.code is RefusalCode.NOT_HOMED
    assert bus.started() == []


async def test_picks_and_places_keep_the_occupancy_grid_and_refuse_against_it(bus, monkeypatch):
    # A pick from a well marked empty, or a place into one marked occupied, would grab at air
    # or drive a tube into another: refused before anything moves. A finished pick marks its
    # well empty and a place marks its well occupied, saved with the shelf. The drives under
    # _pick and _place are stubbed: only the bookkeeping around them is under test.
    picker = cherry_picker(bus)
    manager = picker.subassembly_manager
    manager.add_labware("labware_24well", slot_id=1)  # every well starts occupied
    moves: list[str] = []

    async def grip():
        moves.append("pick")

    async def release():
        moves.append("place")

    async def still(*_args, **_kwargs):
        pass

    monkeypatch.setattr(picker, "_require_tube_gripper_homed", lambda: None)
    monkeypatch.setattr(picker.tube_gripper, "calc_open_pos", lambda _diameter_mm: 0.0)
    monkeypatch.setattr(picker.tube_gripper, "open_to", still)
    monkeypatch.setattr(picker.tube_gripper, "grip", grip)
    monkeypatch.setattr(picker.tube_gripper, "release", release)
    monkeypatch.setattr(picker, "_move_motor", still)
    monkeypatch.setattr(picker.gantry, "safe_move", still)
    monkeypatch.setattr(picker.gantry, "move_z", still)

    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.place_tube(1, "A1")
    assert refusal.value.code is RefusalCode.WELL_OCCUPIED

    await picker.pick_tube(1, "A1")
    assert not manager.is_well_occupied(1, "A1")
    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.pick_tube(1, "A1")
    assert refusal.value.code is RefusalCode.WELL_EMPTY
    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.cherry_pick(1, "B2", 1, "B3")  # B3 still holds its tube
    assert refusal.value.code is RefusalCode.WELL_OCCUPIED
    assert moves == ["pick"]

    await picker.cherry_pick(1, "B2", 1, "A1")

    assert moves == ["pick", "pick", "place"]
    reloaded = SubassemblyManager(manager.calibrated_dir, manager.defaults_dir)
    assert reloaded.is_well_occupied(1, "A1") and not reloaded.is_well_occupied(1, "B2")


async def test_a_move_without_the_z_guard_is_the_only_one_that_skips_it(bus):
    # The laser calibration tab moves X and Y with the gripper lowered over its mark; the next
    # command must be guarded again.
    picker = cherry_picker(bus)
    await picker.gantry.home()
    await picker.move_motor(CherryPickerMotorName.Z, 50)

    await picker.move_motor(CherryPickerMotorName.X, 100, z_guard=False)

    assert bus.position[X] == 25000
    with pytest.raises(CherryPickerRefusal) as refusal:
        await picker.move_motor(CherryPickerMotorName.X, 120)
    assert refusal.value.code is RefusalCode.Z_NOT_UP


X_PULSES_PER_MM = 250


def shelf_profile(bus: Bus):
    """A laser reader over a shelf seen along X: nothing in range past X 190 (off the shelf),
    a 9 mm divider standing 10 mm proud from X 111 to 120, the shelf floor at 100 elsewhere."""

    async def read_depth(_timeout_s):
        x_mm = bus.position[X] / X_PULSES_PER_MM
        if x_mm > 190:
            return None
        return 90.0 if 111 <= x_mm <= 120 else 100.0

    return read_depth


async def test_a_sweep_raises_z_places_each_edge_where_the_laser_crossed_it_then_homes(gantry, bus):
    await gantry.home()
    await gantry.move_xy(203, 50)
    await gantry.z.move_to_position(20)  # lowered: the sweep raises it before X or Y moves
    bus.step_pulses = X_PULSES_PER_MM // 2
    profile = shelf_profile(bus)
    garbled = iter([ModbusError("A garbled reply")])  # one bad frame on the bus, off the shelf

    async def read_depth(timeout_s):
        if bus.position[X] < 150 * X_PULSES_PER_MM and (error := next(garbled, None)):
            raise error
        return await profile(timeout_s)

    sweep = await gantry.sweep(
        CherryPickerMotorName.X, 200, 20, 50, read_depth, capture_latency_s=0.0
    )

    crossings = find_depth_threshold_crossings(samples=sweep.samples, threshold_mm=95)
    assert [(c.is_rising, c.position_mm) for c in crossings] == [
        (False, pytest.approx(120, abs=1)),
        (True, pytest.approx(111, abs=1)),
    ]
    assert any(sample.depth_mm is None for sample in sweep.samples)  # the off-shelf stretch
    assert sweep.failed_reads == 1  # skipped, not the end of the sweep
    assert sweep.samples[-1].position_mm == pytest.approx(20)
    assert bus.position == {X: 0, Y: 0, Z: 0}  # homed after
    await gantry.move_z(5)  # and the gantry is free


async def test_a_sweep_that_fails_or_is_stopped_part_way_raises_and_frees_the_gantry(gantry, bus):
    await gantry.home()
    await gantry.move_xy(203, 50)
    bus.step_pulses = X_PULSES_PER_MM // 2
    profile = shelf_profile(bus)
    # Reads that keep failing (the bus is down, not noisy), then the operator's Stop.
    outcomes = iter([ModbusError("No response from the laser")] * 3 + ["stop"])

    async def read_depth(timeout_s):
        if bus.position[X] < 100 * X_PULSES_PER_MM and (outcome := next(outcomes, None)):
            if outcome == "stop":
                await gantry.stop()  # the operator's Stop, while the sweep runs
            else:
                raise outcome
        return await profile(timeout_s)

    for raised in (TimeoutError, MotorError):  # a failed read; a stop, which must not pass as done
        with pytest.raises(raised):
            await gantry.sweep(
                CherryPickerMotorName.X, 200, 20, 50, read_depth, capture_latency_s=0.0
            )
        assert (X, STOP) in bus.triggers
        assert bus.position[X] > 20 * X_PULSES_PER_MM
        assert gantry.x._pending_motion is None  # a safety resume cannot fly the sweep again
        bus.triggers.clear()
        bus.step_pulses = None
        await gantry.home()  # the gantry takes the next motion (a stopped axis needs a home)
        await gantry.move_xy(203, 50)
        bus.step_pulses = X_PULSES_PER_MM // 2


async def test_moving_to_a_slot_raises_z_and_returns_it_over_the_slot_origin(bus):
    # Slot 2 starts one pitch (115) along the shelf's Y, which is the gantry's -X: with the
    # shelf's origin at gantry (200, 30), its origin is at (85, 30). Z rises for the X and Y
    # move, then comes back to its starting height, not to the origin's Z, which is the
    # shelf's frame rather than a height to stop at.
    picker = cherry_picker(bus)
    await picker.gantry.home()
    picker.subassembly_manager.shelf.x, picker.subassembly_manager.shelf.y = 200.0, 30.0
    await picker.move_motor(CherryPickerMotorName.Z, 20)
    bus.triggers.clear()

    assert await picker.move_to_slot(2) == pytest.approx((85.0, 30.0))
    started = bus.started()
    assert started[0] == Z and started[-1] == Z
    assert bus.position == {X: 85 * X_PULSES_PER_MM, Y: 30 * 125, Z: 20 * 2500}
