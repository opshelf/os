"""A fault mid-command stops the robot: crash state, the right needs-home, and nothing queued runs."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hardware.exceptions import MotorError as HardwareMotorError

from openshelf_os.common import AxisCoordinate
from openshelf_os.exceptions import MovementError
from openshelf_os.iobox.door import IODoor
from openshelf_os.iobox.iobox import IOBox
from openshelf_os.robot.commands import InitializeCommand, RetrieveItemCommand
from openshelf_os.robot.core import Robot
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import RESET_REQUIRED_CODE, TRAY_ON_TOOL_CODE, RobotWorker, axis_named_in
from openshelf_os.tool import TOOL_AXES, Tool
from openshelf_os.iobox.scale_manager import DisabledScaleManager

LOCATION = {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}


async def test_io_box_y_transfer_fault_is_a_movement_error_naming_the_y_motor() -> None:
    # Raised raw, the drive fault skipped the robot's motion-error handlers and became a plain
    # command failure: no crash, no needs-home.
    stall = HardwareMotorError("Movement failed for motor 2 (status=FAULT)")
    stall.fault_context = {"motor_id": 2, "stall_detected": True}
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_crash_containment")
    tool._my = SimpleNamespace(move_to_position=AsyncMock(side_effect=stall), _motor_id=2)
    tool._mx = tool._mg = tool._ms = tool._mr = None
    tool._handle_fault = AsyncMock()

    with pytest.raises(MovementError) as raised:
        await tool.io_box_y_transfer(700.0, reason="io_place y-axis transfer", y_bounds=(458.0, 700.0))

    assert raised.value.__cause__ is stall
    assert raised.value.fault_context["stall_detected"] is True
    assert axis_named_in(SimpleNamespace(_tool=tool), str(raised.value)) == "y_axis"


async def test_extend_empty_stops_the_stage_when_z_fails_to_move() -> None:
    # A Z trip (position continuity, failed read) must not leave the stage running unwatched.
    stage_cancelled = asyncio.Event()

    async def stage_move(*_args, **_kwargs) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stage_cancelled.set()
            raise

    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_crash_containment")
    tool._ms = SimpleNamespace(ready=AsyncMock(), move_to_position=stage_move)
    tool._mg = SimpleNamespace(move_to_position=AsyncMock(side_effect=HardwareMotorError("position jumped")))
    tool._get_shelf_slide_extension = AsyncMock(return_value=40.0)
    tool.get_param = AsyncMock(return_value=10.0)
    tool._with_gripper_offset = lambda value, _coordinate: value
    tool._handle_fault = AsyncMock()

    with pytest.raises(MovementError, match="Tool empty extension failed"):
        await tool.extend_empty()

    assert stage_cancelled.is_set()


class _FaultThenSucceed:
    scale_manager = DisabledScaleManager()

    def __init__(self) -> None:
        self.handled: list[str] = []

    def block_motion_for_safety(self) -> None:
        pass

    def release_motion_safety(self) -> None:
        pass

    async def get_status(self) -> None:
        return None

    async def handle_command(self, command):
        self.handled.append(command.command)
        if len(self.handled) == 1:
            raise MovementError("Gantry movement failed: Movement failed for motor 3 (status=FAULT)")
        return RobotCommandSuccessful(command=command.command)


async def test_a_crash_discards_the_commands_queued_behind_it() -> None:
    RobotWorker._instance = None
    robot = _FaultThenSucceed()
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    events = await worker.subscribe_events()
    await worker.enqueue_command(RetrieveItemCommand(location=LOCATION), command_id="00000000-0000-4000-8000-000000000001")
    await worker.enqueue_command(RetrieveItemCommand(location=LOCATION), command_id="00000000-0000-4000-8000-000000000002")
    worker._running = True
    task = asyncio.create_task(worker.process_commands())
    try:
        outcomes = {}
        while len(outcomes) < 2:
            event = json.loads(await asyncio.wait_for(events.get(), timeout=3))
            if event.get("command_id") is not None and event.get("message") == "failed":
                outcomes[event["command_id"]] = event["code"]
    finally:
        worker._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        RobotWorker._instance = None

    assert robot.handled == ["retrieve_item"]
    assert worker._is_crashed is True
    assert outcomes["00000000-0000-4000-8000-000000000002"] == RESET_REQUIRED_CODE


async def test_a_door_fault_names_the_door_motor_so_only_the_door_needs_home() -> None:
    door = SimpleNamespace(
        _motor_id=7,
        is_homed=lambda: True,
        move_to_position=AsyncMock(side_effect=HardwareMotorError("Movement failed (status=FAULT)")),
    )
    door._safety = None
    iobox = IOBox.__new__(IOBox)
    iobox._curtain_state = False
    iobox._door = IODoor(
        door, SimpleNamespace(motors=SimpleNamespace(by_name=lambda _name: SimpleNamespace(lim=65.0))),
        curtain_blocked=iobox.get_curtain_state, on_fault=iobox._mark_error,
    )

    with pytest.raises(Exception) as raised:
        await iobox.door.open()

    robot = SimpleNamespace(_io=SimpleNamespace(door=SimpleNamespace(motor=door)))
    assert axis_named_in(robot, str(raised.value)) == "door"


def test_a_tool_only_home_outside_the_queue_keeps_the_door_needs_home() -> None:
    # Calibration save/abort and the laser abort home the tool; clearing every needs-home let
    # the next cycle run an unhomed door.
    motor = lambda motor_id: SimpleNamespace(_motor_id=motor_id, _is_homed=True)  # noqa: E731
    robot = SimpleNamespace(
        _tool=SimpleNamespace(_mx=motor(1), _my=motor(2), _mg=motor(3), _ms=motor(4), _mr=motor(5)),
        _io=SimpleNamespace(door=SimpleNamespace(motor=motor(7))),
    )
    RobotWorker._instance = None
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    try:
        worker.set_needs_home("Failed to home door (motor 7): stalled", axes=["door", "z_axis"])
        worker.clear_needs_home_after_homing(list(TOOL_AXES))
        assert worker.needs_home_axes() == ["door"]

        worker.clear_needs_home_after_homing([*TOOL_AXES, "door"])
        assert worker.needs_home() is False
    finally:
        RobotWorker._instance = None


@pytest.mark.parametrize("homed", [True, False])
async def test_initialize_clears_only_what_it_homed(homed: bool) -> None:
    # Initialize homes the tool axes, and skips even that with a tray on the tool; it used to
    # clear the crash and every needs-home (doors included) either way.
    motor = lambda motor_id: SimpleNamespace(_motor_id=motor_id, _is_homed=True)  # noqa: E731
    tool = SimpleNamespace(
        _mx=motor(1), _my=motor(2), _mg=motor(3), _ms=motor(4), _mr=motor(5),
        configure=AsyncMock(return_value=homed),
    )
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_crash_containment")
    robot._operation_context = {}
    robot._tool = tool
    robot._io = SimpleNamespace(door=SimpleNamespace(motor=motor(7)))
    robot.block_motion_for_safety = lambda: None
    robot.release_motion_safety = lambda: None
    robot.get_status = AsyncMock(return_value=None)
    robot.read_tray_held = AsyncMock(return_value=False)
    RobotWorker._instance = None
    worker = RobotWorker(robot)
    events = await worker.subscribe_events()
    worker.set_needs_home("Failed to open door (motor 7): stalled", axes=["door", "z_axis"])
    worker.set_crash_state("Failed to open door (motor 7): stalled")
    await worker.enqueue_command(InitializeCommand())
    worker._running = True
    task = asyncio.create_task(worker.process_commands())
    try:
        while True:
            event = json.loads(await asyncio.wait_for(events.get(), timeout=3))
            if event.get("command") == "initialize":
                break
    finally:
        worker._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        RobotWorker._instance = None

    if homed:
        assert event["message"] == "success"
        assert worker._is_crashed is False
        assert worker.needs_home_axes() == ["door"]
    else:
        assert event["code"] == TRAY_ON_TOOL_CODE
        assert worker._is_crashed is True
        assert worker.needs_home_axes() == ["door", "z_axis"]
