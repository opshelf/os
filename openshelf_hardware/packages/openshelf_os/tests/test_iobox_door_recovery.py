from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hardware.exceptions import MotorError as HardwareMotorError

from openshelf_os.exceptions import IODoorClearanceError, MotorError
from openshelf_os.common import AxisCoordinate
from openshelf_os.iobox.door import IODoor
from openshelf_os.iobox.iobox import IOBox, IOBoxStatus
from openshelf_os.robot.core import Robot


def make_iobox() -> IOBox:
    motor = AsyncMock()
    motor._safety = SimpleNamespace(blocked=False)
    motor.get_param.return_value = 0
    motor.get_position.return_value = 0.0
    motor.is_bus_busy = Mock(return_value=False)
    motor.is_homed = Mock(return_value=True)
    motor.is_homing = Mock(return_value=False)
    motor.invalidate_position = Mock(side_effect=lambda: motor.is_homed.configure_mock(return_value=False))
    # Like Motor: the guard runs before every move and before a home.
    guard: list = []
    motor.drove = []  # what got past the guard
    motor.set_motion_guard = Mock(side_effect=lambda g: guard.__setitem__(slice(None), [g] if g else []))

    async def guarded_move(target_mm, rpm=None):
        for g in guard:
            await g(target_mm)
        motor.drove.append(("move", target_mm))

    async def guarded_home(**kwargs):
        for g in guard:
            await g(None)
        motor.drove.append(("home", None))

    motor.move_to_position.side_effect = guarded_move
    motor.home.side_effect = guarded_home

    params = SimpleNamespace(
        motors=SimpleNamespace(
            by_name=lambda name: SimpleNamespace(
                lim=65.0,
                lower_lim=2.0,
                ret_rpm=500,
            )
        )
    )
    iobox = IOBox.__new__(IOBox)
    iobox._status = IOBoxStatus.IDLE
    iobox._logger = logging.getLogger("test_iobox_door_recovery")
    iobox._curtain_state = False
    iobox._door = IODoor(
        motor, params, curtain_blocked=iobox.get_curtain_state, on_fault=iobox._mark_error
    )
    iobox.door._reading.open = False
    return iobox


@pytest.mark.asyncio
async def test_bad_reading_recovery_is_deferred_during_door_motion() -> None:
    iobox = make_iobox()
    iobox.door._reading.bad_reading_count = 4
    iobox.door.motor.get_position.return_value = -1.0

    await iobox.door._motion_lock.acquire()
    try:
        await iobox.door.refresh_state(force=True)
    finally:
        iobox.door._motion_lock.release()

    iobox.door.motor.home.assert_not_awaited()
    assert iobox.door._reading.bad_reading_count == 5

    await iobox.door.refresh_state(force=True)

    iobox.door.motor.home.assert_awaited_once()
    assert iobox.door._reading.bad_reading_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["open", "close", "home"])
async def test_door_never_moves_onto_an_extended_tool(action: str) -> None:
    iobox = make_iobox()
    iobox.door.set_tool_clearance_check(AsyncMock(return_value=([], ["stage=120.000mm exceeds 5.000mm"])))

    with pytest.raises(IODoorClearanceError):
        await getattr(iobox.door, action)()

    assert iobox.door.motor.drove == []


@pytest.mark.asyncio
async def test_door_motor_itself_refuses_while_the_tool_is_extended() -> None:
    # Debug and calibration routes drive the door motor directly, past open/close/home.
    iobox = make_iobox()
    clear = AsyncMock(return_value=([], []))
    iobox.door.set_tool_clearance_check(clear)
    await iobox.door.motor.move_to_position(2.0)
    await iobox.door.motor.home()
    assert iobox.door.motor.drove == [("move", 2.0), ("home", None)]

    clear.return_value = ([], ["stage=120.000mm exceeds 5.000mm"])
    with pytest.raises(IODoorClearanceError):
        await iobox.door.motor.move_to_position(2.0)
    with pytest.raises(IODoorClearanceError):
        await iobox.door.motor.home()
    assert len(iobox.door.motor.drove) == 2

    iobox.door.set_tool_clearance_check(None)
    await iobox.door.motor.home()
    assert len(iobox.door.motor.drove) == 3


@pytest.mark.asyncio
async def test_bad_reading_recovery_waits_out_the_tool_in_the_io_box() -> None:
    # The background poll must not home (close) the door while a transfer holds it open, and
    # after the hold it refuses to home onto a tool still reported extended.
    iobox = make_iobox()
    iobox.door._reading.bad_reading_count = 4
    iobox.door.motor.get_position.return_value = -1.0
    extended = AsyncMock(return_value=([], ["z_axis=80.000mm exceeds 5.000mm"]))
    iobox.door.set_tool_clearance_check(extended)

    async with iobox.door.held_for_tool():
        await iobox.door.refresh_state(force=True)
    assert iobox.door.motor.drove == []
    extended.assert_not_awaited()

    await iobox.door.refresh_state(force=True)
    extended.assert_awaited_once()
    assert iobox.door.motor.drove == []
    assert iobox.door.get_state() is True


@pytest.mark.asyncio
async def test_failed_bad_reading_recovery_drops_the_door_coordinates() -> None:
    # The recovery home approached a target on the counter it had just rejected, and a home
    # failing before its zero left the door homed, so every later poll homed it again and the
    # next door move ran positionally on those coordinates.
    iobox = make_iobox()
    iobox.door._reading.bad_reading_count = 4
    iobox.door.motor.get_position.return_value = 2000.0
    iobox.door.motor.home.side_effect = HardwareMotorError("Failed to start homing movement")

    assert await iobox.door.refresh_state(force=True) is True
    for _ in range(5):
        assert await iobox.door.refresh_state(force=True) is True

    iobox.door.motor.home.assert_awaited_once()
    assert iobox.door.motor.is_homed() is False

    iobox.door.motor.home.side_effect = None
    await iobox.door.open()

    assert [c.kwargs for c in iobox.door.motor.home.await_args_list] == [{"skip_pre_home_approach": True}] * 2
    calls = [name for name, *_ in iobox.door.motor.mock_calls if name in ("home", "move_to_position")]
    assert calls == ["home", "home", "move_to_position"]


@pytest.mark.asyncio
@pytest.mark.parametrize("move", ["open", "close"])
async def test_unhomed_door_is_homed_before_a_positional_move(move: str) -> None:
    # A failed door move or recovery drops the coordinates without deferring a home; moving the
    # door to a position on a counter nothing vouches for can drive it into an end stop.
    iobox = make_iobox()
    iobox.door.motor.is_homed.return_value = False

    await getattr(iobox.door, move)()

    iobox.door.motor.home.assert_awaited_once_with(skip_pre_home_approach=True)
    calls = [name for name, *_ in iobox.door.motor.mock_calls if name in ("home", "move_to_position")]
    assert calls == ["home", "move_to_position"]


@pytest.mark.asyncio
async def test_open_does_not_retry_when_shared_safety_blocks_after_fault() -> None:
    iobox = make_iobox()
    iobox.door.motor._safety = SimpleNamespace(blocked=True)
    fault = HardwareMotorError("Movement failed for motor 31 (status=FAULT)")
    fault.fault_context = {
        "alarm_code": 32,
        "stall_detected": False,
        "no_progress": False,
        "safety_blocked": False,
    }
    iobox.door.motor.move_to_position.side_effect = fault

    with pytest.raises(MotorError, match="Failed to open door"):
        await iobox.door.open()

    iobox.door.motor.move_to_position.assert_awaited_once()
    iobox.door.motor.get_param.assert_not_awaited()
    iobox.door.motor.home.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_end_of_cycle_home_is_deferred_to_the_next_cycle() -> None:
    # The item is already on its shelf when the cycle re-homes the door, so a failed
    # home must not fail the command; the next cycle homes before it moves an item.
    iobox = make_iobox()
    iobox.door.motor.home.side_effect = HardwareMotorError("Motor 31 zero did not take: position=0.496 mm")

    assert await iobox.door.home_after_cycle() is False
    assert iobox.door._home_pending is True

    iobox.door.motor.home.side_effect = None
    iobox.door.motor.home.reset_mock()
    await iobox.door.ensure_homed()

    iobox.door.motor.home.assert_awaited_once()
    assert iobox.door._home_pending is False

    iobox.door.motor.home.reset_mock()
    await iobox.door.ensure_homed()
    iobox.door.motor.home.assert_not_awaited()


@pytest.mark.asyncio
async def test_deferred_door_home_failure_stops_the_next_cycle_before_motion() -> None:
    iobox = make_iobox()
    iobox.door._home_pending = True
    iobox.door.motor.home.side_effect = HardwareMotorError("Motor 31 zero did not take: position=0.496 mm")

    with pytest.raises(MotorError, match="Failed to home door"):
        await iobox.door.ensure_homed()
    assert iobox.door._home_pending is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("home_tolerance_mm", "expected_bad_reading_count"),
    [(None, 1), (1.0, 0)],
)
async def test_sprung_back_door_within_its_home_tolerance_reads_closed(
    home_tolerance_mm: float | None,
    expected_bad_reading_count: int,
) -> None:
    # lb2-3's door reads -0.44 mm after a good torque home; counting that as a bad reading
    # re-homed the door every few seconds, onto the same reading.
    iobox = make_iobox()
    door = SimpleNamespace(lim=65.0, lower_lim=2.0, ret_rpm=500)
    if home_tolerance_mm is not None:
        door.home_zero_tolerance_mm = home_tolerance_mm
    iobox.door._params = SimpleNamespace(motors=SimpleNamespace(by_name=lambda name: door))
    iobox.door.motor.get_position.return_value = -0.448

    assert await iobox.door.refresh_state(force=True) is False

    assert iobox.door._reading.bad_reading_count == expected_bad_reading_count
    iobox.door.motor.home.assert_not_awaited()


@pytest.mark.asyncio
async def test_door_home_cancelled_mid_way_is_redone_next_cycle() -> None:
    # The end-of-cycle home runs alongside the tool's place; a place fault cancels it.
    iobox = make_iobox()
    homing = asyncio.Event()

    async def slow_home(**_: object) -> None:
        homing.set()
        await asyncio.Event().wait()

    iobox.door.motor.home.side_effect = slow_home
    task = asyncio.create_task(iobox.door.home_after_cycle())
    await homing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert iobox.door._home_pending is True
    iobox.door.motor.home.side_effect = None
    iobox.door.motor.home.reset_mock()
    await iobox.door.ensure_homed()
    iobox.door.motor.home.assert_awaited_once()


@pytest.mark.asyncio
async def test_door_read_is_skipped_while_the_door_drive_is_busy() -> None:
    # A read inside the door's post-0x1122 busy window sleeps it out, and the worker holds its
    # safety-guard lock across this read, so a cabinet-door change could not block motion.
    iobox = make_iobox()
    iobox.door._reading.open = True
    iobox.door._reading.force_refresh_on_block = True
    iobox.door.motor.is_bus_busy.return_value = True

    assert await asyncio.wait_for(iobox.door.refresh_state(force=True), timeout=0.1) is True

    iobox.door.motor.get_position.assert_not_awaited()
    assert iobox.door._reading.force_refresh_on_block is True

    iobox.door.motor.is_bus_busy.return_value = False
    iobox.door.motor.get_position.return_value = 0.0
    assert await iobox.door.refresh_state() is False
    iobox.door.motor.get_position.assert_awaited_once()


@pytest.mark.asyncio
async def test_unhomed_door_homes_without_positional_moves() -> None:
    # After a power cycle the drive zeroes wherever the door stopped, e.g. fully open; the
    # 2 mm pre-home close then pushed the door into its open end stop and failed the home.
    iobox = make_iobox()
    iobox.door.motor.is_homed.return_value = False
    iobox.door.motor.get_position.return_value = 1.74

    await iobox.door.home()

    iobox.door.motor.move_to_position.assert_not_awaited()
    iobox.door.motor.home.assert_awaited_once_with(skip_pre_home_approach=True)
    assert iobox.door._home_pending is False


@pytest.mark.asyncio
async def test_homed_door_closes_and_approaches_before_homing() -> None:
    iobox = make_iobox()

    await iobox.door.home()

    iobox.door.motor.move_to_position.assert_awaited_once_with(2.0, rpm=500)
    iobox.door.motor.home.assert_awaited_once_with(skip_pre_home_approach=False)


@pytest.mark.asyncio
async def test_unhomed_door_reads_open_until_homed() -> None:
    # An unhomed position near zero said "closed" while the door stood open, which kept a
    # blocked light curtain from stopping motion.
    iobox = make_iobox()
    iobox.door.motor.is_homed.return_value = False
    iobox.door.motor.get_position.return_value = 1.74

    assert await iobox.door.refresh_state(force=True) is True
    assert iobox.door.get_state() is True
    iobox.door.motor.get_position.assert_not_awaited()

    iobox.door.motor.is_homed.return_value = True
    assert await iobox.door.refresh_state(force=True) is False


@pytest.mark.asyncio
async def test_out_of_range_readings_are_ignored_while_door_is_homing() -> None:
    # A slow full-travel door home outside the IODoor motion lock (e.g. debug/startup home)
    # drives the raw counter past door.lim before zeroing; the poller must not count those
    # transient readings or launch a concurrent recovery home.
    iobox = make_iobox()
    iobox.door._reading.open = True
    iobox.door.motor.is_homing = Mock(return_value=True)
    iobox.door.motor.get_position.return_value = 104.0

    for _ in range(6):
        assert await iobox.door.refresh_state(force=True) is True

    assert iobox.door._reading.bad_reading_count == 0
    iobox.door.motor.home.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_range_reading_reaches_the_held_door_watch_as_a_failed_read() -> None:
    # A garbage counter reading must not look like the door moving off its open target to the
    # watch (an enforcing trip with the tool in the box); only in-range positions are positions.
    iobox = make_iobox()
    heard: list[float | None] = []

    async with iobox.door.held_for_tool(heard.append):
        iobox.door.motor.get_position.return_value = 104.0
        await iobox.door.refresh_state(force=True)
        iobox.door.motor.get_position.return_value = 65.0
        await iobox.door.refresh_state(force=True)

    assert heard == [None, 65.0]


def _io_cycle_robot(iobox: IOBox, seen: dict[str, bool]) -> Robot:
    """A Robot over the real IOBox whose gantry, arrival check and extend report whether the
    door motion lock is held at that moment."""

    def observing(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda *_a, **_k: seen.__setitem__(name, iobox.door._motion_lock.locked()))

    tool = SimpleNamespace(
        _my=SimpleNamespace(),
        get_param=AsyncMock(side_effect=lambda name: (40, 458) if name == "PICKUP_POSITION_L" else (40, 700)),
        rotate_to_position=AsyncMock(),
        move=AsyncMock(),
        extend=observing("extend"),
        extend_IO=observing("extend"),
        io_box_y_transfer=AsyncMock(),
        retract=AsyncMock(),
        clear_alarms=AsyncMock(),
        carrying_in_io_box=contextlib.nullcontext,
    )
    iobox.door.home_after_cycle = AsyncMock()
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_iobox_door_recovery")
    robot._operation_context = {}
    robot._operation_context_listener = None
    robot._last_fault_context = None
    robot._fridge = None
    robot._tool = tool
    robot._io = iobox
    robot._access_storage_cell = AsyncMock()
    robot._require_tray_held = observing("arrival")
    return robot


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle", ["io_place", "io_pick"])
async def test_door_lock_is_held_from_the_open_door_to_the_extend(cycle: str) -> None:
    # The poller could otherwise home (close) the door after it opened and before the tool
    # goes in, and the tool would extend into a closed door.
    iobox = make_iobox()
    seen: dict[str, bool] = {}
    robot = _io_cycle_robot(iobox, seen)

    await getattr(robot, cycle)(AxisCoordinate(10, 20))

    assert seen["extend"] is True
    if cycle == "io_place":
        assert seen["arrival"] is True
    assert iobox.door._motion_lock.locked() is False
    assert iobox.door._lock_handed_off is False
    robot._tool.retract.assert_awaited()
    iobox.door.motor.move_to_position.assert_any_await(2.0, rpm=500)


@pytest.mark.asyncio
async def test_door_lock_is_released_when_the_approach_fails_after_the_door_opened() -> None:
    iobox = make_iobox()
    robot = _io_cycle_robot(iobox, {})

    async def approach_fails(*_a, **_k) -> None:
        while iobox.door.motor.move_to_position.await_count == 0:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        raise HardwareMotorError("gantry fault")

    robot._tool.move = AsyncMock(side_effect=approach_fails)

    with pytest.raises(Exception, match="gantry fault"):
        await robot.io_pick(AxisCoordinate(10, 20))

    assert iobox.door._motion_lock.locked() is False
    assert iobox.door._lock_handed_off is False


@pytest.mark.asyncio
async def test_enforced_pre_extend_refusal_closes_the_door_with_the_lock_released() -> None:
    iobox = make_iobox()
    seen: dict[str, bool] = {}
    robot = _io_cycle_robot(iobox, seen)
    robot._invariant_mode = lambda name: "enforce" if name == "io_box_clear_before_extend" else "off"
    robot._io_box_clear_before_extend = AsyncMock(return_value=False)

    with pytest.raises(Exception, match="not clear"):
        await asyncio.wait_for(robot.io_place(AxisCoordinate(10, 20)), timeout=2.0)

    assert "extend" not in seen
    iobox.door.motor.move_to_position.assert_any_await(2.0, rpm=500)
    assert iobox.door._motion_lock.locked() is False
