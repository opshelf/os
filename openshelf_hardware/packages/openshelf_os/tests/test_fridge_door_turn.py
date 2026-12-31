"""The back of the tool swings through the closed fridge door: no turn or home may run behind it."""

import logging
from types import SimpleNamespace

import pytest

import openshelf_os.fridge as fridge_module
from openshelf_os.config.motor_models import RotateLoc, RotatePosition
from openshelf_os.exceptions import FridgeSafetyError, MovementError, RotationClearanceError
from openshelf_os.fridge import DemoFridge
from openshelf_os.robot.core import Robot
from openshelf_os.storage import StorageModuleCellLocation, StorageModuleSide
from openshelf_os.tool import Tool

CLOSED, OPEN_LEFT, OPEN_RIGHT = 443.0, 890.0, 2.5


class RigMotor:
    """An axis that runs its motion guard like the real motor and records where it goes."""

    def __init__(self, name, events, position=0.0, homed=True, lim=950.0, on_move=None):
        self.name, self.events, self.position, self.homed = name, events, position, homed
        self.on_move = on_move
        self.guard = None
        self._params = SimpleNamespace(
            lower_lim=0.0, lim=lim, rpm=100, rotation_safe_stage_extension_enabled=False
        )

    @property
    def _is_homed(self):
        return self.homed

    def is_homed(self):
        return self.homed

    def read_home_limit(self):
        return self.position == 0.0 if self.name == "rotate" else None

    def set_motion_guard(self, guard):
        self.guard = guard

    async def get_position(self):
        # An unhomed drive reads 0 wherever the axis stands.
        return self.position if self.homed else 0.0

    async def move_to_position(self, target, **_kwargs):
        if self.guard is not None:
            await self.guard(target)
        await self._go(target)

    async def home(self, provisional=False):
        if self.guard is not None and (provisional is False or self.homed):
            await self.guard(None)
        await self._go(0.0)
        self.homed = True

    async def _go(self, target):
        if self.on_move is not None:
            self.on_move(target)
        self.events.append((self.name, target))
        self.position = target


@pytest.fixture
def rig(monkeypatch):
    events: list[tuple[str, float]] = []
    state = SimpleNamespace(events=events, stall_turn=False)

    def turn(_target):
        door, x = state.door.position, state.x.position
        clear = (door == OPEN_RIGHT and x <= 301) or (door == OPEN_LEFT and x >= 562)
        assert clear, f"tool turned into the fridge door: door={door} x={x}"
        if state.stall_turn:
            state.rotate.position, state.rotate.homed = 131.0, False
            raise MovementError("stalled")

    state.x = RigMotor("x", events, 75.0)
    state.rotate = RigMotor("rotate", events, 0.0, lim=190.0)
    state.door = RigMotor("door", events, CLOSED, lim=900.0)
    monkeypatch.setattr(fridge_module, "Motor", lambda *_a, **_k: state.door)

    async def no_fault(_exc):
        return None

    tool = Tool.__new__(Tool)
    tool._mx, tool._mr = state.x, state.rotate
    tool._ms, tool._mg = RigMotor("stage", events), RigMotor("z", events)
    tool._logger = logging.getLogger("test_fridge_door_turn")
    tool._params = SimpleNamespace(
        parameters=SimpleNamespace(ROTATION_FRONT=180.0, ROTATION_BACK=0.0),
        motors=SimpleNamespace(by_name=lambda _name: SimpleNamespace(rotate_loc=RotateLoc.NEITHER)),
    )
    tool._handle_fault = no_fault
    fridge = DemoFridge(
        None,
        SimpleNamespace(
            motor=SimpleNamespace(enabled=True, limit_switches_enabled=False, rpm=100, lower_lim=0.0, lim=900.0),
            enabled=True,
            door_positions_mm=SimpleNamespace(open_left=OPEN_LEFT, closed=CLOSED, open_right=OPEN_RIGHT),
        ),
        is_fully_retracted=tool.is_fully_retracted,
        is_rotated_back=tool.is_rotated_back,
        is_tool_straight=tool.is_straight,
        x_axis_middle_mm=tool.x_axis_travel_middle_mm,
    )
    fridge._is_closed = True
    tool.set_fridge(fridge)
    state.rotate.on_move = lambda target: turn(target) if state.rotate.position != target else None
    state.tool, state.fridge = tool, fridge
    return state


@pytest.mark.parametrize(
    ("x_mm", "turn_x_mm", "open_mm"),
    [(190.0, 190.0, OPEN_RIGHT), (400.0, 300.5, OPEN_RIGHT), (500.0, 563.0, OPEN_LEFT)],
)
async def test_turn_opens_the_door_beside_the_tool_and_closes_it_after(rig, x_mm, turn_x_mm, open_mm):
    rig.x.position = x_mm

    await rig.tool.rotate_to_position(RotatePosition.FRONT)

    turned = rig.events.index(("rotate", 180.0))
    assert rig.events[turned - 1] == ("door", open_mm)
    assert rig.events[turned + 1] == ("door", CLOSED)
    assert ("x", turn_x_mm) in rig.events[:turned] or x_mm == turn_x_mm
    assert rig.x.position == x_mm


async def test_rotate_motor_refuses_a_turn_or_home_behind_the_closed_door(rig):
    with pytest.raises(RotationClearanceError):
        await rig.rotate.move_to_position(180.0)
    rig.rotate.position = 180.0
    with pytest.raises(RotationClearanceError):
        await rig.rotate.home()

    assert rig.events == []


async def test_home_from_an_unknown_angle_after_a_power_cycle_opens_the_door_first(rig):
    rig.rotate.position, rig.rotate.homed = 160.0, False
    rig.door.homed = rig.x.homed = False
    rig.fridge._is_closed = False

    await rig.tool._home_rotate_sequence()

    turned = rig.events.index(("rotate", 0.0))
    assert rig.events[:turned][-3:] == [("door", 0.0), ("door", OPEN_RIGHT), ("x", 75.0)]
    assert rig.door.position == CLOSED


async def test_home_with_the_tool_already_back_leaves_the_door_closed(rig):
    await rig.tool._home_rotate_sequence()

    assert not [event for event in rig.events if event[0] == "door"]


async def test_door_stays_open_on_a_tool_stopped_mid_turn(rig):
    rig.stall_turn = True
    with pytest.raises(MovementError):
        await rig.tool.rotate_to_position(RotatePosition.FRONT)

    for close in (rig.fridge.close_door, rig.fridge.home_door):
        with pytest.raises(FridgeSafetyError):
            await close()
    assert rig.door.position == OPEN_RIGHT


async def test_fridge_pick_turns_to_the_front_before_the_door_closes(rig):
    async def pick(_coord, *, before_approach, after_retract, **_kwargs):
        await before_approach()
        await after_retract()

    rig.x.position = 190.0
    rig.tool.pick = pick
    robot = Robot.__new__(Robot)
    robot._tool, robot._fridge, robot._operation_context = rig.tool, rig.fridge, {}
    robot._logger = rig.tool._logger
    location = StorageModuleCellLocation(side=StorageModuleSide.BACK, shelf_idx=3, cell_idx=0)

    await robot._access_storage_cell(
        "pick", SimpleNamespace(x=190.0), location, loaded=True, front_next_x_mm=800.0
    )

    assert rig.events == [("door", OPEN_RIGHT), ("rotate", 180.0), ("door", CLOSED)]
