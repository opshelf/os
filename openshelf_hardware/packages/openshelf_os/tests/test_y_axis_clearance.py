"""Y must not travel past an extended, unhomed or unreadable stage or Z unless a deliberate move says so."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from openshelf_os.exceptions import MotorError, MovementError, YAxisClearanceError
from openshelf_os.common import AxisCoordinate
from openshelf_os.robot.commands import RetrieveItemCommand
from openshelf_os.robot.core import Robot
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import RobotWorker
from openshelf_os.tool import Tool


def _axis(position: float, *, homed: bool = True, motor_id: int = 9) -> SimpleNamespace:
    axis = SimpleNamespace(_is_homed=homed, _cur_pos=position, _motor_id=motor_id)
    axis.get_position = AsyncMock(return_value=position)
    axis.move_to_position = AsyncMock()
    axis.clear_alarm = AsyncMock()
    axis.home = AsyncMock()
    return axis


def _tool(*, z: SimpleNamespace | None, stage: SimpleNamespace | None) -> Tool:
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_y_axis_clearance")
    # lb4a-4 values: retract targets 1/3 mm, certified clearance 5 mm.
    tool._params = SimpleNamespace(parameters=SimpleNamespace(
        Z_RETRACT_POSITION_MM=1.0,
        STAGE_RETRACT_POSITION_MM=3.0,
        ROTATION_Z_MAX_EXTENSION_MM=5.0,
        ROTATION_STAGE_MAX_EXTENSION_MM=5.0,
    ))
    tool._mg = z
    tool._ms = stage
    tool._handle_fault = AsyncMock()
    return tool


@pytest.mark.parametrize(
    ("z", "stage", "match"),
    [
        (_axis(1.0), _axis(120.0), "stage=120.000mm exceeds 5.000mm"),
        (_axis(0.0, homed=False), _axis(3.0), "z_axis is not homed"),
    ],
)
async def test_y_guard_refuses_an_extended_or_unhomed_tool_axis(z, stage, match) -> None:
    tool = _tool(z=z, stage=stage)

    with pytest.raises(YAxisClearanceError, match=match):
        await tool.assert_y_axis_clearance(400.0)

    # At the retract targets (and within the certified clearance) Y may move.
    z._is_homed = True
    z.get_position.return_value = 4.9
    stage.get_position.return_value = 3.0
    await tool.assert_y_axis_clearance(400.0)


async def test_y_guard_bypass_holds_only_inside_its_scope_and_reads_nothing() -> None:
    stage = _axis(120.0)
    tool = _tool(z=_axis(1.0), stage=stage)

    with tool.allow_extended_y_motion("io transfer"):
        # Tasks started inside the scope (the gantry wait) inherit it.
        await asyncio.create_task(tool.assert_y_axis_clearance(400.0))
    stage.get_position.assert_not_awaited()

    with pytest.raises(YAxisClearanceError):
        await tool.assert_y_axis_clearance(400.0)


async def test_y_guard_fails_closed_on_an_unreadable_position() -> None:
    stage = _axis(0.0)
    stage.get_position.side_effect = MotorError("Garbage position from motor 4 persists after retry")
    tool = _tool(z=_axis(1.0), stage=stage)

    with pytest.raises(MotorError, match="Garbage"):
        await tool.assert_y_axis_clearance(400.0)
    stage.get_position.assert_awaited_with(strict=True)


async def test_gantry_move_checks_a_lone_tool_axis_and_refuses_an_unhomed_one() -> None:
    # A machine without a stage used to skip the check entirely and move Y past an extended Z;
    # retract_empty needs both axes, so it now fails closed instead.
    z = _axis(80.0)
    tool = _tool(z=z, stage=None)

    with pytest.raises(MotorError, match="required for empty retraction"):
        await tool._ensure_retracted()

    # An unhomed axis reads 0 wherever it stands; it is not taken as retracted.
    tool = _tool(z=_axis(0.0, homed=False), stage=_axis(3.0))
    tool.retract_empty = AsyncMock()
    with pytest.raises(YAxisClearanceError, match="z_axis not homed"):
        await tool._ensure_retracted()
    tool.retract_empty.assert_not_awaited()


async def test_retract_of_an_unhomed_axis_homes_it_instead_of_moving_on_its_coordinates() -> None:
    stage = _axis(0.0, homed=False)
    tool = _tool(z=_axis(1.0), stage=stage)

    await tool._move_axis_to_retracted_position(stage, axis_name="stage", target_mm=3.0, maximum_mm=5.0)

    stage.move_to_position.assert_not_awaited()
    stage.home.assert_awaited_once()


async def test_failed_rotation_home_retracts_the_stage_it_extended() -> None:
    stage = _axis(0.0)
    stage._params = SimpleNamespace(rotation_safe_stage_extension_enabled=True)
    tool = _tool(z=_axis(1.0), stage=stage)
    tool._mx = None
    tool._mr = SimpleNamespace(home=AsyncMock(side_effect=MotorError("rotate stalled")))
    tool.ensure_safe_rotation_stage_extension = AsyncMock(return_value=True)
    tool.restore_safe_rotation_x_position = AsyncMock()

    with pytest.raises(MotorError, match="rotate stalled"):
        await tool._home_rotate_sequence()

    stage.home.assert_awaited_once()


class _FailingRobot:
    def __init__(self, tool: Tool, fault: Exception) -> None:
        self._tool = tool
        self._io = None
        self.fault = fault

    def block_motion_for_safety(self) -> None:
        pass

    def release_motion_safety(self) -> None:
        pass

    async def get_status(self) -> None:
        return None

    async def handle_command(self, command: object) -> RobotCommandSuccessful:
        raise self.fault


async def _run_failing_command(tool: Tool, fault: Exception) -> RobotWorker:
    RobotWorker._instance = None
    worker = RobotWorker(_FailingRobot(tool, fault))  # type: ignore[arg-type]
    events = await worker.subscribe_events()
    await worker.enqueue_command(RetrieveItemCommand(location={"side": "front_module", "shelf_idx": 0, "cell_idx": 0}))
    worker._running = True
    task = asyncio.create_task(worker.process_commands())
    try:
        while json.loads(await asyncio.wait_for(events.get(), timeout=2)).get("command") != "retrieve_item":
            pass
        await asyncio.sleep(0)
    finally:
        worker._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        RobotWorker._instance = None
    return worker


async def test_y_fault_with_the_stage_in_the_io_box_owes_a_stage_home_before_y() -> None:
    # A lone "home y axis" would drag the extended stage through the IO box opening.
    tool = _tool(z=_axis(1.0, motor_id=3), stage=_axis(180.0, motor_id=4))
    tool._my = _axis(500.0, homed=False, motor_id=2)

    worker = await _run_failing_command(tool, MovementError("Movement failed for motor 2 (status=ERROR)"))

    assert worker.needs_home_axes() == ["stage", "y_axis"]


async def test_y_clearance_refusal_is_not_a_crash() -> None:
    tool = _tool(z=_axis(1.0, motor_id=3), stage=_axis(180.0, motor_id=4))
    tool._my = _axis(500.0, motor_id=2)

    worker = await _run_failing_command(tool, YAxisClearanceError("Unsafe tool clearance for y_axis motion"))

    assert worker._is_crashed is False
    assert worker.needs_home() is False


def test_a_constructed_tool_guards_y_with_the_tool_clearance() -> None:
    params = SimpleNamespace(
        motors={},
        gripper=SimpleNamespace(model_dump=dict, object_detection_enabled=True),
        laser=SimpleNamespace(enabled=False),
    )
    with patch("openshelf_os.tool._create_motor_if_enabled", side_effect=lambda *_a, **_k: Mock()), \
        patch("openshelf_os.tool.Servo"):
        tool = Tool(Mock(), Mock(), params)

    tool._my.set_motion_guard.assert_called_once_with(tool.assert_y_axis_clearance)


@pytest.mark.parametrize("cycle", ["io_place", "io_pick"])
async def test_io_box_transfer_moves_y_with_the_stage_out_and_nothing_else_does(cycle: str) -> None:
    stage = _axis(180.0)
    tool = _tool(z=_axis(60.0), stage=stage)
    y = _axis(500.0)

    async def guarded_move(mm: float, **_: object) -> None:
        await tool.assert_y_axis_clearance(mm)

    y.move_to_position = AsyncMock(side_effect=guarded_move)
    tool._my = y
    for name in ("rotate_to_position", "move", "extend", "extend_IO", "retract", "clear_alarms"):
        setattr(tool, name, AsyncMock())
    tool.get_param = AsyncMock(side_effect=lambda name: (100.0, 400.0) if name == "PICKUP_POSITION_L" else (100.0, 430.0))
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_y_axis_clearance")
    robot._operation_context = {}
    robot._tool = tool
    robot._io = SimpleNamespace(**{name: AsyncMock() for name in (
        "ensure_door_homed", "open_door", "close_door", "home_door_after_cycle",
    )})
    robot._fridge = None
    robot._access_storage_cell = AsyncMock()
    robot._require_tray_held = AsyncMock()

    await getattr(robot, cycle)(AxisCoordinate(x=10, y=20, s=0, z_offset=1))

    y.move_to_position.assert_awaited_once()
    with pytest.raises(YAxisClearanceError):
        await y.move_to_position(450.0)


def test_scan_pose_outside_the_axis_travel_is_refused_before_any_motion() -> None:
    from openshelf_os.laser_calibration.motion import validate_scan_pose

    # lb4a-4: stage 75 mm and Z 180 mm of travel; its pose (13, 160.5 - 40.5) and the default
    # +10 mm Z delta (170.5) both fit.
    tool = SimpleNamespace(
        _ms=SimpleNamespace(_params=SimpleNamespace(lim=75.0, lower_lim=0.0)),
        _mg=SimpleNamespace(_params=SimpleNamespace(lim=180.0, lower_lim=0.0)),
    )
    validate_scan_pose(tool, stage_extension_mm=13.0, z_extension_mm=120.0)
    validate_scan_pose(tool, stage_extension_mm=13.0, z_extension_mm=170.5)

    with pytest.raises(ValueError, match="laser_scan_pose_stage_mm"):
        validate_scan_pose(tool, stage_extension_mm=130.0, z_extension_mm=120.0)
