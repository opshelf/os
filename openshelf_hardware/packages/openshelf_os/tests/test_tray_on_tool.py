"""A tray left in the gripper blocks robot commands until a fresh gripper read shows the tool empty."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import hardware.motors.servo
from hardware.motors.servo import Servo
from openshelf_os.exceptions import MotorError, TrayOnToolError
from openshelf_os.robot.commands import HomeCommand, RetrieveItemCommand
from openshelf_os.robot.core import STARTUP_HOME_SKIPPED_TRAY_ON_TOOL, Robot
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import RESET_REQUIRED_CODE, TRAY_ON_TOOL_CODE, RobotWorker
from openshelf_os.tool import Tool
from openshelf_os.scale_manager import DisabledScaleManager

LOCATION = {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}
# Gripper status byte: activation bit 5, gOBJ in bits 6-7.
HELD = 0x20 | (1 << 6)
EMPTY = 0x20 | (3 << 6)
UNPOWERED = 0x00
ACTIVATION_REG = 0x3E8


class GripperBus:
    def __init__(self, status: int) -> None:
        self.status = status
        self.writes: list[tuple] = []

    async def read_holding_register_block(self, _motor_id: int, _register: int, _count: int) -> list[int]:
        return [self.status, 0, 0]

    async def read_holding_registers(self, _motor_id: int, _register: int) -> int:
        return self.status

    async def write_single_register(self, *args: int) -> None:
        self.writes.append(args)
        if args[1:] == (ACTIVATION_REG, 1):
            self.status = EMPTY


def make_tool(bus: GripperBus) -> Tool:
    tool = Tool.__new__(Tool)
    tool._params = SimpleNamespace(gripper=SimpleNamespace(enabled=True))
    tool._gs = Servo(bus)  # type: ignore[arg-type]
    tool.is_grip_detection_enabled = True
    tool._logger = logging.getLogger("test_tray_on_tool")
    tool._init_reporter = None
    tool._mx = tool._my = tool._mg = tool._ms = tool._mr = None
    tool._laser = None
    tool._carry_guard = tool._trip_latch = None
    tool.home = AsyncMock()  # type: ignore[method-assign]
    return tool


class ToolRobot:
    """Runs commands against a real Tool's gripper; the first faults with the tray gripped."""
    scale_manager = DisabledScaleManager()

    def __init__(self, tool: Tool, bus: GripperBus) -> None:
        self._tool = tool
        self._bus = bus
        self.handled: list[str] = []

    def block_motion_for_safety(self) -> None:
        pass

    def release_motion_safety(self) -> None:
        pass

    async def get_status(self) -> None:
        return None

    async def read_tray_held(self) -> bool:
        return await self._tool.read_tray_held()

    @property
    def gripper_activation_pending(self) -> bool:
        return self._tool.gripper_activation_pending

    async def handle_command(self, command) -> RobotCommandSuccessful:
        self.handled.append(command.command)
        if len(self.handled) == 1:
            self._bus.status = HELD
            raise MotorError("IO door fault during retrieve")
        return RobotCommandSuccessful(command=command.command)


async def _retrieve(worker: RobotWorker, events: asyncio.Queue[str]) -> dict:
    await worker.enqueue_command(RetrieveItemCommand(location=LOCATION))
    while True:
        event = json.loads(await asyncio.wait_for(events.get(), timeout=2))
        if event.get("command") == "retrieve_item":
            return event


@pytest.fixture
async def running_worker():
    workers: list[tuple[RobotWorker, asyncio.Task]] = []

    async def start(robot) -> tuple[RobotWorker, asyncio.Queue[str]]:
        RobotWorker._instance = None
        worker = RobotWorker(robot)
        events = await worker.subscribe_events()
        worker._running = True
        workers.append((worker, asyncio.create_task(worker.process_commands())))
        return worker, events

    yield start
    for worker, task in workers:
        worker._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    RobotWorker._instance = None


async def test_held_tray_after_a_fault_blocks_commands_until_the_gripper_reads_empty(running_worker):
    bus = GripperBus(EMPTY)
    robot = ToolRobot(make_tool(bus), bus)
    worker, events = await running_worker(robot)

    fault = await _retrieve(worker, events)
    assert fault["message"] == "failed"
    assert worker.tray_on_tool() is True

    blocked = await _retrieve(worker, events)
    assert blocked["code"] == TRAY_ON_TOOL_CODE
    assert robot.handled == ["retrieve_item"]

    # A gripper that lost power reports no object until activated: that is no evidence of an
    # empty tool, so the last known hold stands.
    bus.status = UNPOWERED
    assert (await _retrieve(worker, events))["code"] == TRAY_ON_TOOL_CODE

    # With the tray off, the crash the fault left still refuses the next command until a reset.
    bus.status = EMPTY
    assert (await _retrieve(worker, events))["code"] == RESET_REQUIRED_CODE
    assert worker.tray_on_tool() is False
    assert robot.handled == ["retrieve_item"]


def make_startup_robot(tool: Tool) -> Robot:
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_tray_on_tool")
    robot._emit_init = lambda *_args, **_kwargs: None
    robot._connect_controller = AsyncMock()
    robot._bus_settings = {"motor": None}
    robot._motorbus = robot._scalebus = object()
    robot._config = SimpleNamespace(get=lambda *_args: SimpleNamespace(enabled=False))
    robot._gpio = None
    robot._cabinet = None
    robot._tool = tool
    robot._io = SimpleNamespace(configure=AsyncMock())
    robot._get_motor_by_name = lambda _name: None
    return robot


async def test_startup_with_a_held_tray_skips_homing_and_blocks_commands(running_worker):
    bus = GripperBus(HELD)
    tool = make_tool(bus)
    robot = make_startup_robot(tool)

    reason = await robot.configure(isolate=True, home_on_init=True)

    assert reason == STARTUP_HOME_SKIPPED_TRAY_ON_TOOL
    tool.home.assert_not_awaited()
    assert robot._io.configure.await_args.kwargs["home_on_init"] is False
    # Re-activating the gripper could move the fingers and drop the tray.
    assert bus.writes == []

    robot.handle_command = AsyncMock()  # type: ignore[method-assign]
    worker, events = await running_worker(robot)

    assert (await _retrieve(worker, events))["code"] == TRAY_ON_TOOL_CODE
    robot.handle_command.assert_not_awaited()


async def test_startup_after_an_interrupted_motion_defers_activating_an_unpowered_gripper(running_worker):
    """lb4a-9 (2026-12-12): a power cut left a tray in an unactivated gripper, which reports no
    object, and activating it on the tray taught a wrong finger travel. The durable sign of the
    interrupted motion keeps it unactivated and the tool counted as holding the tray."""
    bus = GripperBus(UNPOWERED)
    tool = make_tool(bus)
    latch: list[bool] = []
    tool.set_tray_latch(latch.append)
    startup = make_startup_robot(tool)

    assert await startup.configure(isolate=True, home_on_init=True, tray_may_be_on_tool=True) == (
        STARTUP_HOME_SKIPPED_TRAY_ON_TOOL
    )

    assert bus.writes == []
    tool.home.assert_not_awaited()
    # Durable, so a second restart before the operator acts still defers.
    assert latch == [True]
    robot = ToolRobot(tool, bus)
    worker, events = await running_worker(robot)
    await worker.refresh_tray_on_tool()
    await worker.get_status_snapshot(force_refresh=True)
    status = json.loads(worker._latest_status_payload)
    assert status["tray_on_tool"] is True
    assert status["gripper_activation_pending"] is True

    assert (await _retrieve(worker, events))["code"] == TRAY_ON_TOOL_CODE
    assert robot.handled == []


async def test_recover_reactivates_once_the_tray_is_off_the_tool(monkeypatch):
    """Recover refuses while the deferred gripper may hold the tray. After the operator takes it
    off and releases, recover re-teaches the travel with the fingers out in free air."""
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    bus = GripperBus(UNPOWERED)
    tool = make_tool(bus)
    tool.retract_empty = AsyncMock(side_effect=lambda: bus.writes.append(("retract",)))  # type: ignore[method-assign]
    robot = Robot.__new__(Robot)
    robot._tool = tool
    robot._io = SimpleNamespace(get_door_state=lambda: False, ensure_door_homed=AsyncMock())
    latch: list[bool] = []
    tool.set_tray_latch(latch.append)
    await tool.configure(isolate=True, home_on_init=False, tray_may_be_on_tool=True)

    with pytest.raises(TrayOnToolError):
        await robot.recover()
    assert bus.writes == []

    await robot.release_gripper()
    assert await tool.may_hold_tray() is False
    # Released, but the tray may still be on the tool until the reset proves it empty.
    assert tool.gripper_activation_pending is True
    assert latch == [True]
    bus.writes.clear()

    await robot.recover()

    retract = bus.writes.index(("retract",))
    after_retract = [value for _unit, register, value in bus.writes[retract + 1:] if register == ACTIVATION_REG]
    assert after_retract[:2] == [0x0, 0x1]
    assert tool.gripper_activation_pending is False
    assert latch == [True, False]


async def test_a_release_that_activated_on_a_possible_tray_is_retaught_by_the_reset_home(monkeypatch):
    """The operator may release the deferred gripper with the tray still in it, and that activation
    can teach a wrong travel. A home that brings the whole tool out re-teaches it."""
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    bus = GripperBus(UNPOWERED)
    tool = make_tool(bus)
    tool.home = AsyncMock(side_effect=lambda **_: bus.writes.append(("home",)))  # type: ignore[method-assign]
    robot = Robot.__new__(Robot)
    robot._tool = tool
    robot._io = SimpleNamespace(home_door=AsyncMock())
    await tool.configure(isolate=True, home_on_init=False, tray_may_be_on_tool=True)
    await robot.release_gripper()
    bus.writes.clear()

    await robot.handle_command(HomeCommand())

    home = bus.writes.index(("home",))
    assert [value for _unit, register, value in bus.writes[home + 1:] if register == ACTIVATION_REG][:2] == [0x0, 0x1]
    assert tool._gs.reteach_owed is False
    assert tool.gripper_activation_pending is False


async def test_initialize_reteaches_the_gripper_only_after_its_home(monkeypatch):
    """Initialize resets a tool that may have stopped in a cell with the fingers in a tray window;
    a stroke there would splay them into the tray, so it waits until the tool is home."""
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    bus = GripperBus(EMPTY)
    tool = make_tool(bus)
    tool.home = AsyncMock(side_effect=lambda **_: bus.writes.append(("home",)))  # type: ignore[method-assign]

    assert await tool.configure(reason="initialize") is True

    home = bus.writes.index(("home",))
    assert [value for _unit, register, value in bus.writes[:home] if register == ACTIVATION_REG] == [0x090B]
    assert [value for _unit, register, value in bus.writes[home + 1:] if register == ACTIVATION_REG][:2] == [0x0, 0x1]


async def test_a_startup_with_the_tool_reading_empty_reteaches_after_the_startup_home(monkeypatch):
    """A set latch with a powered gripper that reads empty: presets only, then the stroke once the
    startup home has brought the tool out of any cell."""
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    bus = GripperBus(EMPTY)
    tool = make_tool(bus)
    tool.home = AsyncMock(side_effect=lambda **_: bus.writes.append(("home",)))  # type: ignore[method-assign]
    tool._failed_config_motors = []
    latch: list[bool] = []
    tool.set_tray_latch(latch.append)

    await tool.configure(isolate=True, home_on_init=False, tray_may_be_on_tool=True)
    await tool.startup_gripper(isolate=True, tray_may_be_on_tool=True)

    assert tool.gripper_activation_pending is False
    assert [value for _unit, register, value in bus.writes if register == ACTIVATION_REG] == [0x090B]

    await tool.startup_home(isolate=True)

    home = bus.writes.index(("home",))
    assert [value for _unit, register, value in bus.writes[home + 1:] if register == ACTIVATION_REG][:2] == [0x0, 0x1]
    assert latch == [False]


async def test_a_startup_home_that_left_the_tool_out_owes_the_reteach_without_stroking(monkeypatch):
    """An isolated startup home carries on past a failed Z; a stroke with the tool still in a cell
    would splay the fingers into a tray window and learn a wrong travel."""
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    bus = GripperBus(EMPTY)
    tool = make_tool(bus)
    tool._failed_config_motors = []
    tool._mg = SimpleNamespace(is_homed=lambda: False)  # type: ignore[assignment]
    latch: list[bool] = []
    tool.set_tray_latch(latch.append, latched=True)
    await tool.configure(isolate=True, home_on_init=False, tray_may_be_on_tool=True)
    await tool.startup_gripper(isolate=True, tray_may_be_on_tool=True)
    bus.writes.clear()

    await tool.startup_home(isolate=True)

    assert [value for _unit, register, value in bus.writes if register == ACTIVATION_REG] == []
    assert tool._gs.reteach_owed is True
    assert latch == []


async def test_the_latch_clears_only_once_the_tool_is_withdrawn_empty():
    bus = GripperBus(EMPTY)
    tool = make_tool(bus)
    tool._mg = tool._ms = object()  # type: ignore[assignment]
    tool._retract_to_configured_positions = AsyncMock()  # type: ignore[method-assign]
    latch: list[bool] = []
    tool.set_tray_latch(latch.append)

    tool._gs.holding = True
    await tool.retract_empty()
    assert latch == [True]

    tool._gs.holding = False
    await tool.retract_empty()
    assert latch == [True, False]


async def test_a_full_home_clears_a_stale_latch_when_the_gripper_reads_empty():
    bus = GripperBus(HELD)
    tool = make_tool(bus)
    latch: list[bool] = []
    tool.set_tray_latch(latch.append)

    await tool.reteach_gripper_if_owed("home")
    assert latch == []

    bus.status = EMPTY
    await tool.reteach_gripper_if_owed("home")
    assert latch == [False]
    assert bus.writes == []
