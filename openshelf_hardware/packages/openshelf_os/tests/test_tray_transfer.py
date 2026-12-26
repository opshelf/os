"""A tray return must hold the tray at grip and after retract."""
import contextlib
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from hardware.motors.servo import GripState

from openshelf_os.exceptions import GRIP_IO_BOX_FAILED_CODE
from openshelf_os.common import AxisCoordinate
from openshelf_os.config.models import MotionInvariants
from openshelf_os.exceptions import GripperError, GripVerificationError
from openshelf_os.robot.core import Robot
from openshelf_os.scale_manager import ScaleManager
from openshelf_os.tool import Tool, require_grip, require_release


def build_robot():
    robot = Robot.__new__(Robot)
    robot._operation_context = {}
    operations = Mock()
    tool = SimpleNamespace(**{name: AsyncMock() for name in (
        'pick', 'place', 'rotate_to_position', 'move', 'extend_IO_multi_item',
        'retract_empty', 'retract', 'clear_alarms', 'release', 'io_box_y_transfer',
    )})
    tool.get_param = AsyncMock(return_value=(100, 200))
    tool._carry_guard = None
    tool.grip_tray = lambda phase, **kwargs: Tool.grip_tray(tool, phase, **kwargs)
    tool.carrying_in_io_box = contextlib.nullcontext
    tool.is_grip_detection_enabled = True
    gripped = GripState(0x71, 0x9000, 0x90, 0x40)
    tool._gs = SimpleNamespace(
        open=AsyncMock(return_value=gripped), close=AsyncMock(), read_state=AsyncMock(return_value=gripped),
    )
    io = SimpleNamespace(**{name: AsyncMock() for name in ('open_door', 'close_door', 'home_door', 'ensure_door_homed')})
    io.door_held_for_tool = lambda *_a, **_k: contextlib.nullcontext()
    io.release_door_hold = lambda: None
    for name, method in vars(tool).items():
        if isinstance(method, AsyncMock):
            operations.attach_mock(method, name)
    for name, method in vars(io).items():
        operations.attach_mock(method, name)
    operations.attach_mock(tool._gs.open, 'grip')
    robot._tool = tool
    robot._io = io
    io.scale = ScaleManager(Mock())
    return robot, operations


@pytest.mark.asyncio
@pytest.mark.parametrize(('grip_obj', 'retract_obj', 'match'), [
    (0xF1, 0x71, 'Bin grip failed: No grip on bin grip'),
    (0x71, 0xF1, 'No grip on bin retract'),
])
async def test_return_tray_requires_grip_before_and_after_retract(grip_obj, retract_obj, match):
    robot, ops = build_robot()
    robot._tool._gs.open.return_value = GripState(grip_obj, 0, 0, 0)
    robot._tool._gs.read_state.return_value = GripState(retract_obj, 0, 0, 0)
    with pytest.raises(GripperError, match=match) as raised:
        await robot.return_tray(AxisCoordinate(10, 20))
    # The tray is in the IO box here, so the door has to home with the tool.
    assert raised.value.failure_code == GRIP_IO_BOX_FAILED_CODE
    assert call.close_door() not in ops.mock_calls
    robot._tool.place.assert_not_awaited()


@pytest.mark.parametrize(('position', 'is_held'), [(0x18, True), (0x99, False)])
def test_grip_check_rejects_contact_far_short_of_the_open_target(position, is_held):
    """lb4a-3 reads INNER at 0x18 on a tray wall and also at 0x99 with the fingers caught on nothing."""
    state = GripState(0x71, 0, position, 0x80, open_position=0x10)
    if is_held:
        require_grip(state, 'grip')
    else:
        with pytest.raises(GripVerificationError, match='No grip on grip'):
            require_grip(state, 'grip')


@pytest.mark.asyncio
@pytest.mark.parametrize('cycle', ('deliver_tray', 'return_tray'))
async def test_tray_cycle_homes_a_pending_door_before_any_motion(cycle):
    # A door home cut short by a failed cycle leaves the drive in homing mode; the next
    # tray cycle has to finish that home before it moves the tool or opens the door.
    robot, ops = build_robot()
    await getattr(robot, cycle)(AxisCoordinate(10, 20))
    hardware_calls = [c for c in ops.mock_calls if c[0] != 'get_param']
    assert hardware_calls[0] == call.ensure_door_homed()


@pytest.mark.asyncio
async def test_the_io_box_holds_a_delivered_tray_until_the_robot_collects_it():
    robot, _ = build_robot()
    robot._tool._gs.close.return_value = GripState(0xF1, 0, 0xFD, 0)
    await robot.deliver_tray(AxisCoordinate(10, 20))
    assert robot.scale_manager.holds_tray is True
    await robot.return_tray(AxisCoordinate(10, 20))
    assert robot.scale_manager.holds_tray is False


TOUCHING = GripState(0x71, 0, 0x90, 0x40)
EMPTY = GripState(0xF1, 0, 0x20, 0x01)


@pytest.mark.asyncio
async def test_place_does_not_withdraw_while_the_gripper_still_touches_the_tray():
    from openshelf_os.exceptions import GRIP_RELEASE_FAILED_CODE
    from openshelf_os.tool import Tool

    tool = Tool.__new__(Tool)
    tool.is_grip_detection_enabled = True
    tool._gs = SimpleNamespace(close=AsyncMock(return_value=TOUCHING), read_state=AsyncMock(return_value=TOUCHING))
    for name in ('move', 'rotate_to_position', 'extend', 'retract_empty', '_handle_fault'):
        setattr(tool, name, AsyncMock())

    with pytest.raises(GripVerificationError) as raised:
        await tool.place(AxisCoordinate(10, 20))

    assert raised.value.failure_code == GRIP_RELEASE_FAILED_CODE
    # Withdrawing now would drag the tray out of its cell.
    tool.retract_empty.assert_not_awaited()


@pytest.mark.parametrize(('status', 'position', 'is_holding'), [
    (0xB1, 0xFA, False),  # lb4a-5: fingers stall on their own end stop, drive reports OUTER
    (0xB1, 0xFC, False),
    (0xF1, 0xFD, False),  # clean release
    (0xB1, 0x90, True),   # caught on the tray mid-retract
    (0x71, 0x20, True),   # still splayed in the tray
])
def test_release_check_ignores_a_stall_at_the_retracted_end(status, position, is_holding):
    state = GripState(status, 0, position, 0x83)
    assert state.holding is is_holding
    if is_holding:
        with pytest.raises(GripVerificationError, match='Still holding after place release'):
            require_release(state, 'place release')
    else:
        require_release(state, 'place release')


@pytest.mark.asyncio
async def test_deliver_tray_stops_in_the_io_box_when_the_release_leaves_contact():
    from openshelf_os.exceptions import GRIP_RELEASE_FAILED_CODE
    from openshelf_os.tool import Tool

    robot, ops = build_robot()
    robot._tool.release = lambda phase: Tool.release(robot._tool, phase)
    robot._tool._gs.close.return_value = TOUCHING

    with pytest.raises(GripperError) as raised:
        await robot.deliver_tray(AxisCoordinate(10, 20))

    assert raised.value.failure_code == GRIP_RELEASE_FAILED_CODE
    robot._tool.retract_empty.assert_not_awaited()
    assert call.close_door() not in ops.mock_calls
    assert robot.scale_manager.holds_tray is True


@pytest.mark.asyncio
async def test_deliver_tray_lost_on_the_way_stops_before_the_door_opens():
    from openshelf_os.exceptions import GRIP_DROPPED_CODE

    robot, ops = build_robot()
    robot._tool._gs.read_state.return_value = EMPTY

    with pytest.raises(GripperError) as raised:
        await robot.deliver_tray(AxisCoordinate(10, 20))

    assert raised.value.failure_code == GRIP_DROPPED_CODE
    assert call.open_door() not in ops.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize('cycle', ('io_place', 'io_pick'))
async def test_io_cycle_left_without_its_tray_stops_before_the_door_closes(cycle):
    robot, ops = build_robot()
    robot._tool._my = SimpleNamespace(move_to_position=AsyncMock())
    robot._tool.extend_IO = robot._tool.extend = AsyncMock()
    # io_place checks the tray on arrival at the IO box too; it is still held there.
    robot._tool._gs.read_state.side_effect = [TOUCHING, EMPTY] if cycle == 'io_place' else [EMPTY]

    with pytest.raises(GripperError) as raised:
        await getattr(robot, cycle)(AxisCoordinate(10, 20))

    # The tray stayed in the IO box, where the closing door would meet it.
    assert raised.value.failure_code == GRIP_IO_BOX_FAILED_CODE
    assert call.close_door() not in ops.mock_calls
    robot._tool.place.assert_not_awaited()


@pytest.mark.asyncio
async def test_place_stops_before_extending_when_the_tray_was_lost_on_the_way():
    # The release check alone passes with nothing in the fingers, so a store whose tray fell on
    # the way back from the IO box would be recorded in a cell it never reached.
    from openshelf_os.exceptions import GRIP_DROPPED_CODE
    from openshelf_os.tool import Tool

    tool = Tool.__new__(Tool)
    tool.is_grip_detection_enabled = True
    tool._gs = SimpleNamespace(read_state=AsyncMock(return_value=EMPTY), close=AsyncMock(return_value=EMPTY))
    for name in ('move', 'rotate_to_position', 'extend', 'retract_empty', '_handle_fault'):
        setattr(tool, name, AsyncMock())

    with pytest.raises(GripVerificationError) as raised:
        await tool.place(AxisCoordinate(10, 20))

    assert raised.value.failure_code == GRIP_DROPPED_CODE
    tool.extend.assert_not_awaited()
    tool._gs.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_io_place_tray_lost_on_the_way_stops_before_extending_into_the_io_box():
    from openshelf_os.exceptions import GRIP_DROPPED_CODE

    robot, ops = build_robot()
    robot._tool._my = SimpleNamespace(move_to_position=AsyncMock())
    robot._tool.extend_IO = AsyncMock()
    robot._tool._gs.read_state.return_value = EMPTY

    with pytest.raises(GripperError) as raised:
        await robot.io_place(AxisCoordinate(10, 20))

    # Lost between shelf and IO box, not left in the IO box by a failed transfer.
    assert raised.value.failure_code == GRIP_DROPPED_CODE
    robot._tool.extend_IO.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieve_with_its_tray_dropped_on_the_way_back_keeps_the_item_in_its_cell():
    # The crash dialog asks for the tray back on its shelf, and the item goes back with it.
    robot = Robot.__new__(Robot)
    robot._operation_context = {}
    robot._state = SimpleNamespace()
    robot._grid = Mock()
    robot._demo_cell_map = None
    robot._fridge = None
    robot._capture_fault_context = Mock()
    robot.io_place = AsyncMock(side_effect=GripVerificationError("No grip on place arrival"))

    with pytest.raises(GripVerificationError):
        await robot.retrieve_by_location({"side": "front_module", "shelf_idx": 1, "cell_idx": 2}, "880000000001")

    robot._grid.clear_item.assert_not_called()


def build_retract_tool(events):
    from openshelf_os.tool import Tool

    class Axis:
        _is_homed = True

        def __init__(self, name):
            self.name = name

        async def move_to_position(self, target, **_kwargs):
            events.append(f"{self.name} start")
            await asyncio.sleep(0.01)
            events.append(f"{self.name} end")

        async def get_position(self, **_kwargs):
            return 0.0

        async def idle(self):
            pass

    tool = Tool.__new__(Tool)
    tool._mg = Axis("z")
    tool._ms = Axis("stage")
    tool._params = SimpleNamespace(parameters=SimpleNamespace(Z_MOVE_RPM=800, Z_MOVE_ACCEL=1200))
    return tool


@pytest.mark.asyncio
async def test_loaded_retract_clears_z_before_the_stage_moves():
    # Moving the stage while Z still holds a loaded tray in the shelf or IO box opens a gap
    # under the tray that the item wedges into or falls through.
    events = []
    await build_retract_tool(events).retract()
    assert events == ["z start", "z end", "stage start", "stage end"]


@pytest.mark.asyncio
async def test_loaded_extend_reaches_the_stage_pose_before_z_pushes_in():
    events = []
    tool = build_retract_tool(events)
    await tool._extend_axes(46.0, 160.0, 800, 1200, loaded=True)
    assert events == ["stage start", "stage end", "z start", "z end"]


@pytest.mark.asyncio
@pytest.mark.parametrize(('cycle', 'flags'), [
    # retrieve: the occupied cell's tray carries the item into the IO box and comes back empty
    ('io_place', {'pick': True, 'extend_IO': True, 'retract': False, 'place': False}),
    # store: the available cell's empty tray goes into the IO box and comes back with the item
    ('io_pick', {'pick': False, 'extend': False, 'retract': True, 'place': True}),
])
async def test_io_cycles_stage_z_only_while_a_tray_may_carry_an_item(cycle, flags):
    robot, _ = build_robot()
    robot._tool._my = SimpleNamespace(move_to_position=AsyncMock())
    robot._tool.extend = AsyncMock()
    robot._tool.extend_IO = AsyncMock()
    robot._tool._gs.read_state = AsyncMock(return_value=GripState(0x71, 0x9000, 0x90, 0x40))
    robot._io.home_door_after_cycle = AsyncMock()
    robot._io.zero_scale_if_empty = AsyncMock(return_value="zeroed")
    robot._tool.motion_invariants = MotionInvariants(**{name: "off" for name in (
        'position_continuity', 'bus_liveness', 'io_door_position', 'io_box_clear_before_extend', 'io_box_outcome',
    )})
    robot._logger = logging.getLogger("test_tray_transfer")
    await getattr(robot, cycle)(AxisCoordinate(10, 20))
    for step, loaded in flags.items():
        assert getattr(robot._tool, step).await_args.kwargs["loaded"] is loaded, step


def tool_placing_with_tray_clear(check):
    tool = Tool.__new__(Tool)
    tool.is_grip_detection_enabled = True
    tool._phase_provider = lambda: "return_tray.place_at_home"
    tool._logger = Mock()
    tool._gs = SimpleNamespace(close=AsyncMock(return_value=EMPTY), read_state=AsyncMock(return_value=TOUCHING))
    for name in ('move', 'rotate_to_position', 'extend', 'retract_empty', '_handle_fault'):
        setattr(tool, name, AsyncMock())
    tool.set_tray_clear_check(check)
    return tool


@pytest.mark.asyncio
async def test_place_stops_retracted_when_the_camera_sees_the_tray_on_the_tool():
    from openshelf_os.exceptions import TRAY_LEFT_ON_TOOL_CODE

    check = AsyncMock(return_value=SimpleNamespace(verdict="blocked", enforce=True))
    tool = tool_placing_with_tray_clear(check)
    after_retract = AsyncMock()

    with pytest.raises(GripVerificationError) as raised:
        await tool.place(AxisCoordinate(10, 20), after_retract=after_retract)

    assert raised.value.failure_code == TRAY_LEFT_ON_TOOL_CODE
    tool.retract_empty.assert_awaited_once()
    # after_retract closes a fridge door, which would land on the tray.
    after_retract.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('check', [
    AsyncMock(side_effect=RuntimeError("camera gone")),
    AsyncMock(return_value=SimpleNamespace(verdict="unknown", enforce=True)),
    AsyncMock(return_value=SimpleNamespace(verdict="blocked", enforce=False)),
])
async def test_place_finishes_when_the_tray_clear_check_cannot_stop_it(check):
    """A dead camera must not crash every place, and shadow mode only logs."""
    tool = tool_placing_with_tray_clear(check)
    after_retract = AsyncMock()

    await tool.place(AxisCoordinate(10, 20), after_retract=after_retract)

    after_retract.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_transfer_under_the_cherry_picker_holds_it_still_and_any_other_refuses_before_moving():
    # The tool reaches into the cherry picker's shelf: its gantry must be at home first and no
    # cherry picker motion may start until the tray is placed. A busy cherry picker, a robot
    # without one, or a pair of cells off its shelf refuses before the tool stirs, so the tray
    # stays in its cell. So does a tray from a cell that is not Labware: only a rack's tray
    # goes under the cherry picker.
    from openshelf_os.cherry_picker.cherry_picker import CherryPicker
    from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
    from openshelf_os.cherry_picker.hardware.gantry import SAFE_Z_MM, CherryPickerGantry, MotionLock
    from openshelf_os.faults import TRAY_TRANSFER_REFUSED_CODE
    from openshelf_os.robot.commands import TransferTrayCommand
    from openshelf_os.robot.status import RobotCommandError, RobotCommandSuccessful
    from openshelf_os.storage import StorageModuleCellLocation

    robot, ops = build_robot()
    robot._logger = logging.getLogger("test")
    robot._state = SimpleNamespace(current_cell=None)
    robot._failed_init_components = set()
    coords = {0: AxisCoordinate(10, 20), 3: AxisCoordinate(30, 40)}
    robot._grid = SimpleNamespace(
        get_cell_coordinate=lambda location: SimpleNamespace(
            to_axis_coordinate=lambda: coords[location.shelf_idx]
        )
    )
    cherry_picker = CherryPicker.__new__(CherryPicker)
    axes_homed = [True]
    axis = SimpleNamespace(is_homed=lambda: axes_homed[0])
    cherry_picker.gantry = SimpleNamespace(
        _is_in_motion=False, home=AsyncMock(), safe_move=AsyncMock(), x=axis, y=axis, z=axis
    )
    cherry_picker.gantry.move_home = lambda: CherryPickerGantry.move_home(cherry_picker.gantry)
    cherry_picker.gantry.motion_lock = MotionLock(cherry_picker.gantry)
    ops.attach_mock(cherry_picker.gantry.home, "cherry_picker_home")
    ops.attach_mock(cherry_picker.gantry.safe_move, "cherry_picker_safe_move")
    cherry_picker._gantry_at_home = AsyncMock(return_value=False)
    robot._cherry_picker = cherry_picker
    robot.set_cherry_picker_cell_locations({("front_module", 3, cell) for cell in range(4)})
    robot.set_labware_cell_locations({("front_module", 0, 1)})
    held_during_motion = []

    async def record_lock(*_args, **_kwargs):
        held_during_motion.append(cherry_picker.is_moving)
        with pytest.raises(CherryPickerRefusal), cherry_picker.gantry.motion_lock.exclusive():  # refused now
            pass

    robot._tool.pick.side_effect = record_lock
    robot._tool.place.side_effect = record_lock
    command = TransferTrayCommand(
        barcode="BIN-1",
        source={"side": "front_module", "shelf_idx": 0, "cell_idx": 1},
        location={"side": "front_module", "shelf_idx": 3, "cell_idx": 2},
    )

    result = await robot.transfer_tray(command)

    assert isinstance(result, RobotCommandSuccessful)
    assert result.location == StorageModuleCellLocation(side="front_module", shelf_idx=3, cell_idx=2)
    # A homed gantry away from home goes there with a safe move: Z up, then X and Y to 0.
    names = [entry[0] for entry in ops.mock_calls]
    assert names.index("cherry_picker_safe_move") < names.index("pick") < names.index("place")
    cherry_picker.gantry.safe_move.assert_awaited_once_with(0.0, 0.0, SAFE_Z_MM)
    cherry_picker.gantry.home.assert_not_awaited()
    assert held_during_motion == [True, True] and cherry_picker.is_moving is False

    # An axis not homed: its position means nothing, so the gantry homes instead.
    ops.reset_mock()
    axes_homed[0] = False
    assert isinstance(await robot.transfer_tray(command), RobotCommandSuccessful)
    names = [entry[0] for entry in ops.mock_calls]
    assert names.index("cherry_picker_home") < names.index("pick")
    cherry_picker.gantry.safe_move.assert_not_awaited()

    ops.reset_mock()
    with cherry_picker.gantry.motion_lock.exclusive():  # a cherry picker pick is running
        refused = await robot.transfer_tray(command)

    assert isinstance(refused, RobotCommandError) and refused.fault_code == TRAY_TRANSFER_REFUSED_CODE
    cherry_picker._is_in_motion = False
    off_shelf = command.model_copy(update={"location": {"side": "front_module", "shelf_idx": 0, "cell_idx": 2}})
    assert (await robot.transfer_tray(off_shelf)).fault_code == TRAY_TRANSFER_REFUSED_CODE
    not_labware = command.model_copy(update={"source": {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}})
    assert (await robot.transfer_tray(not_labware)).fault_code == TRAY_TRANSFER_REFUSED_CODE
    robot._cherry_picker = None
    assert (await robot.transfer_tray(command)).fault_code == TRAY_TRANSFER_REFUSED_CODE
    robot._tool.pick.assert_not_awaited()
    cherry_picker.gantry.home.assert_not_awaited()
    cherry_picker.gantry.safe_move.assert_not_awaited()


async def test_the_cherry_picker_never_moves_with_the_tool_at_or_above_its_shelf():
    # The tool at or above the cherry picker's shelf (front 3 at Y 800) is in its way: every
    # cherry picker motion, and every gantry move inside one, is refused, as it is while the
    # tool's Y is unknown or moving up there. Slot edits still run, and a second dock may
    # start with the tool left at the shelf, since a gantry already at home is not moved.
    from hardware.motors.motor import MotorStatus
    from openshelf_os.cherry_picker.cherry_picker import CherryPicker
    from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
    from openshelf_os.cherry_picker.hardware.gantry import (
        CherryPickerGantry,
        MotionLock,
    )
    from openshelf_os.cherry_picker.models import RefusalCode
    from openshelf_os.robot.commands import TransferTrayCommand
    from openshelf_os.robot.status import RobotCommandError, RobotCommandSuccessful
    from openshelf_os.storage import (
        CalibrationCoordinate,
        Cell,
        CellStatus,
        Dimensions,
        Shelf,
        StorageGrid,
    )

    def shelf(shelf_idx: int, y_mm: float) -> Shelf:
        cells = [
            Cell(
                cell_idx=cell_idx,
                calibration_point=CalibrationCoordinate(x=100.0 + 100 * cell_idx, y=y_mm + cell_idx, z_offset=10.0, s=0),
                status=CellStatus.AVAILABLE,
                item=None,
                dimensions=Dimensions(length=400.0, width=105.0, height=120.0),
                is_manual=False,
            )
            for cell_idx in range(2)
        ]
        return Shelf(shelf_idx=shelf_idx, cells=cells, divider_width=12.0)

    robot, ops = build_robot()
    robot._logger = logging.getLogger("test")
    robot._state = SimpleNamespace(current_cell=None)
    robot._failed_init_components = set()
    robot._grid = StorageGrid(
        front_module=[shelf(0, 100.0), shelf(1, 300.0), shelf(2, 550.0), shelf(3, 800.0)], back_module=[], filename=""
    )
    y_axis = SimpleNamespace(
        is_homed=lambda: True, is_homing=lambda: False, _status=MotorStatus.STOPPED, _target_pos=None, at=550.0
    )
    y_axis.position_mm = lambda: y_axis.at
    robot._tool._my = y_axis
    gantry = CherryPickerGantry.__new__(CherryPickerGantry)
    gantry._is_in_motion = False
    gantry._z_guard_enabled = False
    gantry.motion_lock = MotionLock(gantry)
    gantry.home = AsyncMock()
    cherry_picker = CherryPicker.__new__(CherryPicker)
    cherry_picker.gantry = gantry
    cherry_picker.set_tool_clearance(robot._require_tool_clear_of_cherry_picker)
    robot._cherry_picker = cherry_picker
    robot.set_cherry_picker_cell_locations({("front_module", 3, 0), ("front_module", 3, 1)})
    robot.set_labware_cell_locations({("front_module", 0, 1)})

    def refusal() -> str | None:
        try:
            with gantry.motion_lock.exclusive():
                pass
        except CherryPickerRefusal as exc:
            return exc.code
        return None

    # Below the shelf, on the shelf under it: free to move.
    assert refusal() is None
    await gantry._xy_motion_guard(10.0)

    # At the shelf's lowest cell, or moving up to it: refused, a move inside a pick as well.
    y_axis.at = 800.0
    assert refusal() == RefusalCode.TOOL_AT_SHELF
    with pytest.raises(CherryPickerRefusal):
        await gantry._xy_motion_guard(10.0)
    with gantry.motion_lock.exclusive(motion=False):  # a slot edit moves nothing
        pass
    y_axis.at, y_axis._status, y_axis._target_pos = 550.0, MotorStatus.MOVING, 900.0
    assert refusal() == RefusalCode.TOOL_AT_SHELF
    y_axis._target_pos = None  # a jog: where it stops is unknown
    assert refusal() == RefusalCode.TOOL_POSITION_UNKNOWN
    y_axis._status = MotorStatus.STOPPED
    y_axis.is_homed = lambda: False
    assert refusal() == RefusalCode.TOOL_POSITION_UNKNOWN
    y_axis.is_homed = lambda: True

    # A dock leaves the tray on the shelf with the tool there, so the transfer ends by bringing
    # Y below it while the cherry picker is still held: afterwards the cherry picker may move.
    def tool_to(coordinate, **_kwargs):
        y_axis.at = coordinate.y

    robot._tool.place.side_effect = tool_to
    robot._tool.move.side_effect = tool_to
    dock = TransferTrayCommand(
        barcode="BIN-2",
        source={"side": "front_module", "shelf_idx": 0, "cell_idx": 1},
        location={"side": "front_module", "shelf_idx": 3, "cell_idx": 0},
    )
    cherry_picker._gantry_at_home = AsyncMock(return_value=True)
    assert isinstance(await robot.transfer_tray(dock), RobotCommandSuccessful)
    gantry.home.assert_not_awaited()
    assert y_axis.at < 800.0 and refusal() is None
    names = [entry[0] for entry in ops.mock_calls]
    assert names.index("place") < names.index("move")

    # The tool left at the shelf (a jog): the gantry at home is held, not moved, so a dock may
    # start; one away from home would have to move, so the transfer is refused.
    y_axis.at = 800.0
    cherry_picker._gantry_at_home = AsyncMock(return_value=False)
    gantry.x = gantry.y = gantry.z = SimpleNamespace(is_homed=lambda: True)
    gantry.safe_move = AsyncMock(side_effect=lambda *_args: gantry.motion_lock.require_tool_clear())
    ops.reset_mock()
    refused = await robot.transfer_tray(dock)
    assert isinstance(refused, RobotCommandError)
    gantry.safe_move.assert_awaited_once()
    robot._tool.pick.assert_not_awaited()


async def test_the_worker_queues_and_runs_a_rack_transfer_the_api_never_accepts():
    # A dock or undock reaches the robot only as a transfer_tray the server queues itself. The
    # worker refused that tag when queuing it, so no rack could ever dock; the public command
    # union must still refuse it, or a client could move any tray under the cherry picker.
    import json

    from pydantic import TypeAdapter, ValidationError

    from openshelf_os.robot.commands import RobotCommands, TransferTrayCommand
    from openshelf_os.robot.status import RobotCommandSuccessful
    from openshelf_os.robot.worker import RobotWorker
    from openshelf_os.scale_manager import DisabledScaleManager

    class TransferRobot:
        """Runs whatever the worker hands it and records the command tags."""

        scale_manager = DisabledScaleManager()

        def __init__(self) -> None:
            self.commands: list[str] = []

        async def read_tray_held(self) -> bool:
            return False

        def block_motion_for_safety(self) -> None:
            pass

        def release_motion_safety(self) -> None:
            pass

        async def get_status(self) -> None:
            return None

        async def handle_command(self, command):
            self.commands.append(command.command)
            return RobotCommandSuccessful(command=command.command)

    command = TransferTrayCommand(
        barcode="RACK-1",
        source={"side": "front_module", "shelf_idx": 0, "cell_idx": 1},
        location={"side": "front_module", "shelf_idx": 3, "cell_idx": 2},
    )
    with pytest.raises(ValidationError):
        TypeAdapter(RobotCommands).validate_python(command.model_dump())

    RobotWorker._instance = None
    robot = TransferRobot()
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    events = await worker.subscribe_events()
    await worker.enqueue_command(command, command_id="00000000-0000-4000-8000-000000000001", visibility="internal")
    worker._running = True
    task = asyncio.create_task(worker.process_commands())
    try:
        while True:
            event = json.loads(await asyncio.wait_for(events.get(), timeout=3))
            if event.get("command_id") == "00000000-0000-4000-8000-000000000001":
                break
    finally:
        worker._running = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        RobotWorker._instance = None

    assert robot.commands == ["transfer_tray"]
    assert event["message"] != "failed"
