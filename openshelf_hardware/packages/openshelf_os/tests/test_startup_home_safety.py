import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import hardware.motors.servo
from hardware.curtain import MotionSafetyInterlock
from hardware.exceptions import ModbusError
from hardware.motors.servo import Servo
from openshelf_os.cabinet import Cabinet
from openshelf_os.config.motor_models import MotorName
from openshelf_os.robot.commands import HomeCommand, InitializeCommand, RecoverCommand
from openshelf_os.robot.core import Robot
from openshelf_os.robot.status import RobotCommandError
from openshelf_os.robot.worker import RobotWorker
from openshelf_os.tool import Tool


class Pin:
    def __init__(self, value: bool = False) -> None:
        self.value = value

    def read(self) -> bool:
        return self.value

    def write(self, value: bool) -> None:
        self.value = value


def make_robot() -> Robot:
    pins = {
        "estop": Pin(),
        "cabinet_top_closed": Pin(True),
        "cabinet_bot_closed": Pin(True),
        "cabinet_top_unlock": Pin(),
        "cabinet_bot_unlock": Pin(),
    }
    gpio = SimpleNamespace(
        has_pin=lambda name: name in pins,
        input=pins.__getitem__,
        output=pins.__getitem__,
        apply_initial_outputs=lambda: None,
        observe_all_inputs=lambda: None,
    )
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_startup_home_safety")
    robot._connect_controller = AsyncMock()
    robot._bus_settings = {"motor": None}
    robot._motorbus = robot._scalebus = object()
    # Scale and laser off; the e-stop stays monitored.
    robot._config = SimpleNamespace(get=lambda key, *_args: SimpleNamespace(enabled=key == "robot.emergency_stop"))
    robot._gpio = gpio
    robot._motion_safety = MotionSafetyInterlock()
    robot._tool = SimpleNamespace(
        configure=AsyncMock(),
        startup_gripper=AsyncMock(),
        hold_gripper_activation=Mock(),
        startup_home=AsyncMock(),
        stop=AsyncMock(),
        mark_configured_motors_ready=Mock(),
        is_tray_held=False,
    )
    robot._io = SimpleNamespace(
        configure=AsyncMock(),
        home_door=AsyncMock(),
        stop_door=AsyncMock(),
        mark_door_ready=Mock(),
        curtain_blocked=False,
        door_open=False,
    )
    robot._io.get_curtain_state = lambda: robot._io.curtain_blocked
    robot._io.get_door_state = lambda: robot._io.door_open
    robot._cabinet = Cabinet(gpio=gpio)
    robot._get_motor_by_name = lambda _name: None
    return robot


def press_estop(robot: Robot) -> None:
    robot._gpio.input("estop").value = True


def open_cabinet(robot: Robot) -> None:
    robot._gpio.input("cabinet_bot_closed").value = False


def block_curtain(robot: Robot) -> None:
    robot._io.curtain_blocked = True
    robot._io.door_open = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trip", "hazard"),
    [
        (press_estop, "the emergency stop was pressed"),
        (open_cabinet, "the cabinet doors were open"),
        (block_curtain, "the light curtain was blocked with the IO door open"),
    ],
)
async def test_startup_home_is_skipped_while_a_safety_input_is_tripped(trip, hazard) -> None:
    # lb4a-2: every axis homed at boot with the e-stop held and the cabinet open,
    # because the worker's guards only start after configure.
    robot = make_robot()
    trip(robot)

    reason = await robot.configure(isolate=True, home_on_init=True)

    assert reason == f"Startup homing skipped because {hazard}"
    robot._tool.startup_home.assert_not_awaited()
    robot._io.home_door.assert_not_awaited()
    assert robot._motion_safety.blocked is True
    await robot._cabinet.stop()


@pytest.mark.asyncio
async def test_estop_pressed_during_startup_home_stops_the_drives_and_abandons_it() -> None:
    robot = make_robot()
    homing = asyncio.Event()

    async def long_home(**_kwargs) -> None:
        homing.set()
        await asyncio.sleep(30)

    robot._tool.startup_home.side_effect = long_home
    configure = asyncio.create_task(robot.configure(isolate=True, home_on_init=True))
    await asyncio.wait_for(homing.wait(), timeout=1)

    press_estop(robot)
    reason = await asyncio.wait_for(configure, timeout=1)

    assert reason == "Startup homing stopped because the emergency stop was pressed"
    assert robot._motion_safety.blocked is True
    robot._tool.stop.assert_awaited_once()
    robot._io.stop_door.assert_awaited_once()
    robot._io.home_door.assert_not_awaited()
    await robot._cabinet.stop()


@pytest.mark.asyncio
async def test_estop_pressed_while_the_cherry_picker_homes_at_startup_stops_it() -> None:
    # The cherry picker homes last in the startup home; outside the watched sequence an e-stop
    # pressed meanwhile would leave its gantry running.
    robot = make_robot()
    homing = asyncio.Event()

    async def long_home() -> None:
        homing.set()
        await asyncio.sleep(30)

    robot._connect_cherry_picker_bus = AsyncMock(return_value=True)
    robot._cherry_picker = SimpleNamespace(
        configure=AsyncMock(), home=AsyncMock(side_effect=long_home), stop=AsyncMock()
    )
    configure = asyncio.create_task(robot.configure(isolate=True, home_on_init=True))
    await asyncio.wait_for(homing.wait(), timeout=1)
    robot._tool.startup_home.assert_awaited_once()

    press_estop(robot)
    reason = await asyncio.wait_for(configure, timeout=1)

    assert reason == "Startup homing stopped because the emergency stop was pressed"
    robot._cherry_picker.configure.assert_awaited_once()
    robot._cherry_picker.stop.assert_awaited_once()
    await robot._cabinet.stop()


@pytest.mark.asyncio
async def test_startup_home_runs_and_leaves_motion_released_when_inputs_are_clear() -> None:
    robot = make_robot()

    reason = await robot.configure(isolate=True, home_on_init=True)

    assert reason is None
    robot._tool.startup_home.assert_awaited_once_with(isolate=True)
    robot._io.home_door.assert_awaited_once()
    assert robot._motion_safety.blocked is False
    await robot._cabinet.stop()


@pytest.mark.asyncio
async def test_cleanup_move_of_an_abandoned_startup_home_does_not_park_or_run_later() -> None:
    # The home's cancel unwinds into a cleanup move that waits on the blocked interlock;
    # parked there, configure never returned and the move ran once someone unblocked.
    robot = make_robot()
    homing = asyncio.Event()
    cleanup_moves: list[float] = []

    async def home_with_cleanup_move(**_kwargs) -> None:
        try:
            homing.set()
            await asyncio.sleep(30)
        finally:
            await robot._motion_safety.wait_clear()
            cleanup_moves.append(500.0)

    robot._tool.startup_home.side_effect = home_with_cleanup_move
    configure = asyncio.create_task(robot.configure(isolate=True, home_on_init=True))
    await asyncio.wait_for(homing.wait(), timeout=1)

    press_estop(robot)
    reason = await asyncio.wait_for(configure, timeout=1)
    robot._motion_safety.unblock()
    await asyncio.sleep(0)

    assert reason == "Startup homing stopped because the emergency stop was pressed"
    assert cleanup_moves == []
    await robot._cabinet.stop()


@pytest.mark.asyncio
async def test_a_full_robot_home_homes_the_cherry_picker_and_survives_its_failure() -> None:
    # The home an operator runs after a skipped startup home is the cherry picker's only automatic
    # home then. Its failure must not fail the robot's home: the needs-home reason that would set
    # is read for LB4A motor ids, and the cherry picker's 3 and 4 would read as stage and rotate.
    robot = make_robot()
    robot._tool.home = AsyncMock()
    robot._tool.retract_held_fingers = AsyncMock()
    robot._tool.reteach_gripper_if_owed = AsyncMock()
    robot._failed_init_components = set()
    robot._cherry_picker = SimpleNamespace(home=AsyncMock(side_effect=ModbusError("No response from unit 3")))

    await robot._home(HomeCommand())

    robot._cherry_picker.home.assert_awaited_once()
    robot._io.home_door.assert_awaited_once()
    await robot._cabinet.stop()



CONTROL_REG = 0x3E8
# Gripper status byte: activation bit 5, gOBJ in bits 6-7.
EMPTY = 0x20 | (3 << 6)
UNPOWERED = 0x00


class GripperBus:
    """A gripper whose activation stroke ends when `stroke_done` is set and whose retract ends when
    `retract_done` is set."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.position = 0xFF
        self.commands: list[int] = []
        self.stroking = asyncio.Event()
        self.stroke_done = asyncio.Event()
        self.stroke_done.set()
        self.retracting = asyncio.Event()
        self.retract_done = asyncio.Event()
        self.retract_done.set()

    async def read_holding_register_block(
        self, _motor_id: int, _register: int, _count: int, **_options: object
    ) -> list[int]:
        moving = self.retracting.is_set() and not self.retract_done.is_set()
        return [self.status & 0x3F if moving else self.status, self.position << 8, 0]

    async def read_holding_registers(self, _motor_id: int, _register: int) -> int:
        if self.stroking.is_set() and self.stroke_done.is_set():
            self.status = EMPTY
        return self.status

    async def write_single_register(self, _motor_id: int, register: int, value: int) -> None:
        if register != CONTROL_REG:
            return
        self.commands.append(value)
        if value == 0:
            self.status = UNPOWERED
            self.stroking.clear()
        elif value == 1:
            self.stroking.set()
        elif value == 0x090B:
            self.retracting.set()
            if self.retract_done.is_set():
                self.position = 0xFF
        elif value == 0x0003:
            self.retracting.clear()


def with_real_gripper(robot: Robot, bus: GripperBus) -> Tool:
    tool = Tool.__new__(Tool)
    tool._params = SimpleNamespace(gripper=SimpleNamespace(enabled=True))
    tool._gs = Servo(bus)  # type: ignore[arg-type]
    tool._logger = robot._logger
    tool._safety = robot._motion_safety
    tool._mx = tool._my = tool._mg = tool._ms = tool._mr = None
    tool._laser = None
    tool._failed_config_motors = []
    tool.home = AsyncMock(side_effect=lambda **_: bus.commands.append("home"))  # type: ignore[method-assign]
    robot._tool = tool
    return tool


@pytest.fixture
def worker_for(monkeypatch):
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0)
    monkeypatch.setattr(RobotWorker, "_instance", None)
    return RobotWorker


@pytest.mark.parametrize(
    ("trip", "drive", "home_on_init"),
    [(press_estop, UNPOWERED, True), (open_cabinet, EMPTY, False)],
)
async def test_a_tripped_input_holds_the_gripper_activation_for_the_next_full_home(
    worker_for, trip, drive, home_on_init
) -> None:
    """lb4a-6 (2026-12-22): the startup activation stroked the fingers with a cabinet door open. An
    unpowered drive must not pass for a possible tray afterwards, or no home would activate it."""
    robot = make_robot()
    bus = GripperBus(drive)
    with_real_gripper(robot, bus)
    trip(robot)

    await robot.configure(isolate=True, home_on_init=home_on_init)

    assert bus.commands == []
    assert robot.gripper_activation_pending is False

    # The dev UI homes motor by motor, which never activates the gripper: picks stay refused.
    worker = worker_for(robot)
    axes = [name.value for name in MotorName]
    worker.set_needs_home("startup", axes=axes)
    worker.clear_needs_home_axes(axes)
    assert worker.needs_reset() is True

    robot._motion_safety.unblock()
    await robot.handle_command(HomeCommand())

    assert bus.commands == ["home", 0, 1]
    assert worker.needs_reset() is False
    await robot._cabinet.stop()


async def test_a_held_activation_retracts_splayed_fingers_before_the_home_withdraws(worker_for) -> None:
    """A missed pick leaves the fingers splayed in a cell and the API restarts with a door open:
    nothing retracted them at startup, and the home would withdraw the tool with them out."""
    robot = make_robot()
    bus = GripperBus(EMPTY)
    bus.position = 0x20
    with_real_gripper(robot, bus)
    open_cabinet(robot)
    await robot.configure(isolate=True, home_on_init=False)
    assert bus.commands == []

    robot._motion_safety.unblock()
    await robot.handle_command(HomeCommand())

    assert bus.commands == [0x090B, "home", 0, 1]
    assert robot.gripper_activation_held is False
    await robot._cabinet.stop()


async def test_a_held_activation_on_a_silent_gripper_fails_the_home(worker_for) -> None:
    """A gripper that does not answer must not read as a possible tray: the home would report success,
    activate nothing and leave the robot owing the home for good."""
    robot = make_robot()
    bus = GripperBus(EMPTY)
    tool = with_real_gripper(robot, bus)
    open_cabinet(robot)
    await robot.configure(isolate=True, home_on_init=False)
    assert robot.gripper_activation_held is True

    # Reads before the home are the retract check: each must be one bounded try, not the retry loop.
    before_home: list[dict[str, object]] = []

    async def silent(_motor_id: int, _register: int, _count: int, **options: object) -> list[int]:
        if "home" not in bus.commands:
            before_home.append(options)
        raise OSError("no answer")

    bus.read_holding_register_block = silent  # type: ignore[method-assign]
    robot._motion_safety.unblock()
    result = await robot.handle_command(HomeCommand())

    assert before_home != []
    assert all(options.get("attempts") == 1 for options in before_home)
    assert isinstance(result, RobotCommandError)
    assert tool.gripper_activation_held is True
    assert bus.commands == ["home"]
    await robot._cabinet.stop()


async def test_estop_during_the_startup_activation_stops_the_stroke_and_skips_the_home(worker_for) -> None:
    """Cancelling the wait alone leaves the drive to finish the stroke by itself."""
    robot = make_robot()
    bus = GripperBus(EMPTY)
    bus.stroke_done.clear()
    with_real_gripper(robot, bus)
    configure = asyncio.create_task(robot.configure(isolate=True, home_on_init=True))
    await asyncio.wait_for(bus.stroking.wait(), timeout=1)

    press_estop(robot)
    reason = await asyncio.wait_for(configure, timeout=1)

    assert reason == "Startup homing skipped because the emergency stop was pressed"
    assert bus.commands == [0, 1, 0]
    assert worker_for(robot).needs_reset() is True

    bus.stroke_done.set()
    robot._motion_safety.unblock()
    await robot.handle_command(HomeCommand())
    assert bus.commands[3:] == ["home", 0, 1]
    assert worker_for(robot).needs_reset() is False
    await robot._cabinet.stop()


@pytest.mark.parametrize("command", [HomeCommand(), RecoverCommand(), InitializeCommand()])
async def test_a_reset_with_a_door_open_does_not_move_the_fingers(worker_for, command) -> None:
    """A reset command is admitted with a door open and only its motor moves wait on the interlock."""
    robot = make_robot()
    bus = GripperBus(EMPTY)
    tool = with_real_gripper(robot, bus)
    open_cabinet(robot)
    await robot.configure(isolate=True, home_on_init=True)
    tool.retract_empty = AsyncMock()  # type: ignore[method-assign]
    robot._io.ensure_door_homed = AsyncMock()

    reset = asyncio.create_task(robot.handle_command(command))
    await asyncio.sleep(0.05)
    assert [value for value in bus.commands if value != "home"] == []

    robot._motion_safety.unblock()
    await asyncio.wait_for(reset, timeout=1)
    assert bus.commands[-2:] == [0, 1]
    assert robot.gripper_activation_held is False
    await robot._cabinet.stop()


async def test_a_safe_startup_activates_the_gripper_before_homing(worker_for) -> None:
    robot = make_robot()
    bus = GripperBus(UNPOWERED)
    with_real_gripper(robot, bus)

    assert await robot.configure(isolate=True, home_on_init=True) is None

    assert bus.commands == [0, 1, "home"]
    assert worker_for(robot).needs_reset() is False
    await robot._cabinet.stop()


async def test_an_estop_cancelled_finger_command_activation_is_owed_again(worker_for) -> None:
    """The cancel leaves the drive unactivated: a later finger command must re-activate, not run dead."""
    bus = GripperBus(UNPOWERED)
    bus.stroke_done.clear()
    gripper = Servo(bus)  # type: ignore[arg-type]
    gripper._configured = True

    configure = asyncio.create_task(gripper.configure("initialize", reactivate=False))
    await asyncio.wait_for(bus.stroking.wait(), timeout=1)
    configure.cancel()
    await asyncio.gather(configure, return_exceptions=True)

    assert bus.commands == [0, 1, 0]
    assert gripper.activation_held is False
    assert gripper.reteach_owed is True

    bus.stroke_done.set()
    await asyncio.wait_for(gripper.open(), timeout=1)

    assert bus.commands[3:5] == [0, 1]
    assert gripper.activation_held is False


async def test_an_estop_cancelled_initialize_retract_leaves_the_fingers_owed(worker_for) -> None:
    """A missed pick leaves the fingers splayed on an activated drive. The cancelled retract of an
    Initialize must not let the next home withdraw the tool with the fingers still out."""
    robot = make_robot()
    bus = GripperBus(EMPTY)
    bus.position = 0x20
    bus.retract_done.clear()
    tool = with_real_gripper(robot, bus)
    assert await tool.read_tray_held() is False

    initialize = asyncio.create_task(tool._gs.configure("initialize", reactivate=False))
    await asyncio.wait_for(bus.retracting.wait(), timeout=1)
    initialize.cancel()
    await asyncio.gather(initialize, return_exceptions=True)

    assert bus.commands == [0x090B, 0x0003]
    assert tool.gripper_activation_held is True

    bus.retract_done.set()
    robot._motion_safety.unblock()
    await robot.handle_command(HomeCommand())

    assert bus.commands[2:] == [0x090B, "home", 0, 1]
    assert tool.gripper_activation_held is False
    await robot._cabinet.stop()
