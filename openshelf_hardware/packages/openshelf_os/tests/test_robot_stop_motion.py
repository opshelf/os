from types import SimpleNamespace
from unittest.mock import AsyncMock

from openshelf_os.iobox.curtain import IOCurtain
from openshelf_os.iobox.door import IODoor
from openshelf_os.iobox.iobox import IOBox
from openshelf_os.robot.commands import StopCommand
from openshelf_os.robot.core import Robot
from openshelf_os.robot.status import RobotCommandSuccessful


async def test_stop_motion_halts_the_motors_but_keeps_the_safety_monitors_running() -> None:
    """A laser calibration abort halts motion with stop_motion; if it shut the curtain or cabinet
    monitors down the way stop() does, the robot would keep running unguarded until a restart."""
    curtain_monitor = SimpleNamespace(stop=AsyncMock())
    io = IOBox.__new__(IOBox)
    io._door = IODoor(SimpleNamespace(stop=AsyncMock()), SimpleNamespace(), curtain_blocked=lambda: False, on_fault=lambda: None)
    io._curtain = IOCurtain(SimpleNamespace(), on_blocked=lambda: None, emit_init=lambda *_a, **_k: None)
    io._curtain._monitor = curtain_monitor

    robot = Robot.__new__(Robot)
    robot._tool = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError("drive fault")))
    robot._io = io
    robot._cabinet = SimpleNamespace(stop=AsyncMock())

    try:
        await robot.stop_motion()
    except RuntimeError:
        pass

    robot._tool.stop.assert_awaited_once()
    io.door.motor.stop.assert_awaited_once()
    curtain_monitor.stop.assert_not_awaited()
    assert io.curtain._monitor is curtain_monitor
    robot._cabinet.stop.assert_not_awaited()


async def test_queued_stop_command_keeps_the_safety_monitors_running() -> None:
    """A queued `stop` is an operator halting motion, not a shutdown: the robot keeps serving
    commands afterwards, so the light curtain and cabinet doors must still be watched."""
    curtain_monitor = SimpleNamespace(stop=AsyncMock())
    io = IOBox.__new__(IOBox)
    io._door = IODoor(SimpleNamespace(stop=AsyncMock()), SimpleNamespace(), curtain_blocked=lambda: False, on_fault=lambda: None)
    io._curtain = IOCurtain(SimpleNamespace(), on_blocked=lambda: None, emit_init=lambda *_a, **_k: None)
    io._curtain._monitor = curtain_monitor

    robot = Robot.__new__(Robot)
    robot._operation_context = None
    robot._tool = SimpleNamespace(stop=AsyncMock())
    robot._io = io
    robot._cabinet = SimpleNamespace(stop=AsyncMock())

    result = await robot.handle_command(StopCommand())

    assert result == RobotCommandSuccessful(command="stop")
    robot._tool.stop.assert_awaited_once()
    io.door.motor.stop.assert_awaited_once()
    curtain_monitor.stop.assert_not_awaited()
    assert io.curtain._monitor is curtain_monitor
    robot._cabinet.stop.assert_not_awaited()
