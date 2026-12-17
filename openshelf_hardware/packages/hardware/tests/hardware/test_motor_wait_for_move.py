import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hardware.motors.motor import Motor, MotorStatus, MotionAlarmState, MotionSnapshot, MotionWaitState
from hardware.exceptions import MotorError


def make_motor_params(**overrides):
    params = {
        "motor_id": 1,
        "lim": 100.0,
        "home_rpm": 100,
        "ret_rpm": 200,
        "rpm": 300,
        "accel": 100,
        "Ip": 10,
        "dr": 0,
        "mpr": 80.0,
        "phys_at_zero": 0.0,
        "phys_at_max": 100.0,
        "status_reg": 0x1003,
        "status_fault_bit": 0,
        "status_complete_bit": 5,
        "ppr": 10000,
        "max_following_error": 4000,
    }
    params.update(overrides)
    return SimpleNamespace(**params)


def mock_position_reader(motor, values):
    positions = iter(values)

    async def did_get_position():
        motor._cur_pos = next(positions)
        return motor._cur_pos

    return AsyncMock(side_effect=did_get_position)


@pytest.mark.asyncio
async def test_wait_for_move_preserves_fault_raised_during_completion(mock_controller):
    motor = Motor(mock_controller, make_motor_params())
    motor._target_pos = 1.0
    motor._is_homed = True
    motor.get_param = AsyncMock(return_value=0)
    position_reads = 0

    async def did_get_position():
        nonlocal position_reads
        position_reads += 1
        motor._cur_pos = 0.0 if position_reads == 1 else 1.0
        if position_reads == 3:
            motor.set_fault()
        return motor._cur_pos

    motor.get_position = AsyncMock(side_effect=did_get_position)
    mock_controller.read_holding_registers.side_effect = [0, 1 << 5]

    status = await motor.wait_for_move(timeout=0.5)

    mock_controller.write_single_register.assert_awaited_once_with(1, 0x6002, 0x40)
    assert status is MotorStatus.FAULT
    assert motor._status is MotorStatus.FAULT
    assert motor._target_pos is None
    assert motor.is_hard_stopped() is True
    assert motor.is_homed() is False


@pytest.mark.asyncio
async def test_wait_for_move_times_out_and_clears_motion_state(mock_controller):
    motor = Motor(mock_controller, make_motor_params())
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    motor.get_position = mock_position_reader(motor, [0.0])
    motor.get_param = AsyncMock(return_value=0)
    motor._pending_motion = AsyncMock()
    motor._target_pos = 50.0
    mock_controller.read_holding_registers.return_value = 0

    status = await motor.wait_for_move(timeout=-1.0)

    assert status == MotorStatus.TIMEOUT
    motor.stop.assert_awaited_once()
    assert motor._pending_motion is None
    assert motor._target_pos is None


@pytest.mark.asyncio
async def test_wait_for_move_faults_when_completion_is_away_from_target(mock_controller):
    motor = Motor(mock_controller, make_motor_params())
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    motor.get_param = AsyncMock(return_value=0)
    motor.get_position = mock_position_reader(motor, [0.0, 10.0, 10.0])
    motor._target_pos = 50.0
    mock_controller.read_holding_registers.side_effect = [0, 1 << 5]

    status = await motor.wait_for_move(timeout=0.5)

    assert status == MotorStatus.FAULT
    motor.stop.assert_awaited_once()
    assert motor._target_pos is None
    assert motor.is_hard_stopped() is True
    assert motor.is_homed() is False


@pytest.mark.asyncio
async def test_wait_for_move_position_error_still_reads_alarm_and_invalidates_motion(mock_controller):
    motor = Motor(mock_controller, make_motor_params(motor_name="y_axis"))
    motor._read_motion_snapshot = AsyncMock(
        return_value=MotionSnapshot(status_word=0x40, is_complete=False, has_fault_bit=False)
    )
    motor.get_position = AsyncMock(side_effect=MotorError("position read failed"))
    order: list[str] = []
    motor.get_param = AsyncMock(side_effect=lambda name: order.append("alarm_read") or 17)
    motor.stop = AsyncMock(side_effect=lambda: order.append("stop") or MotorStatus.STOPPED)
    motor._dump_flight_recorder = Mock(return_value="data/motion_faults/y.json")
    motor._pending_motion = AsyncMock()
    motor._target_pos = 50.0
    motor._cur_pos = 12.0
    motor._is_homed = True

    with pytest.raises(MotorError, match="position read failed") as exc_info:
        await motor.wait_for_move(timeout=0.5)

    # The axis may still be moving, so the stop goes out before the diagnostic alarm read.
    assert order == ["stop", "alarm_read"]
    motor.get_param.assert_awaited_once_with("Current alarm")
    motor.stop.assert_awaited_once()
    assert motor._status is MotorStatus.ERROR
    assert motor._pending_motion is None
    assert motor._target_pos is None
    assert motor._cur_pos is None
    assert motor.is_homed() is False
    assert motor.is_hard_stopped() is True
    assert exc_info.value.fault_context == {
        "motor_id": 1,
        "status_word": 0x40,
        "alarm_code": 17,
        "stall_detected": None,
        "no_progress": None,
        "safety_blocked": False,
        "stop_error": None,
        "flight_recorder_path": "data/motion_faults/y.json",
        "position_known": False,
    }


@pytest.mark.asyncio
async def test_wait_for_move_cancelled_while_stopping_after_a_read_failure_still_stops_and_unhomes(
    mock_controller,
):
    motor = Motor(mock_controller, make_motor_params())
    motor._read_motion_snapshot = AsyncMock(side_effect=MotorError("status read timed out"))
    motor._dump_flight_recorder = Mock(return_value=None)
    motor._is_homed = True
    motor._cur_pos = 12.0
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()
    stop_writes_done: list[int] = []

    async def slow_stop_write(_unit, address, value, **_kwargs):
        stop_started.set()
        await release_stop.wait()
        stop_writes_done.append(value)

    mock_controller.write_single_register.side_effect = slow_stop_write
    task = asyncio.create_task(motor.wait_for_move(timeout=0.5))
    await stop_started.wait()
    task.cancel()
    for _ in range(3):
        await asyncio.sleep(0)

    # A cancellation landing during the stop write must not leave a moving axis trusted, and
    # waits for the stop: one landing later could abort the caller's next command.
    assert motor.is_homed() is False
    assert motor.is_hard_stopped() is True
    assert motor._cur_pos is None
    assert task.done() is False

    release_stop.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stop_writes_done == [0x40]


class _BlockingSafety:
    def __init__(self) -> None:
        self.blocked = True
        self.wait_clear = AsyncMock(side_effect=self.did_wait_clear)

    async def did_wait_clear(self) -> None:
        self.blocked = False


@pytest.mark.asyncio
async def test_wait_for_move_pauses_and_resumes_for_safety(mock_controller):
    safety = _BlockingSafety()
    motor = Motor(mock_controller, make_motor_params(), safety=safety)
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    motor.get_param = AsyncMock(return_value=0)
    motor.get_position = mock_position_reader(motor, [0.0, 0.0, 1.0])
    pending_motion = AsyncMock()
    motor._pending_motion = pending_motion
    mock_controller.read_holding_registers.side_effect = [0, 0, 1 << 5]

    status = await motor.wait_for_move(timeout=0.5)

    assert status == MotorStatus.STOPPED
    assert motor.stop.await_count == 2
    safety.wait_clear.assert_awaited_once()
    pending_motion.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_status",
    [MotorStatus.ERROR, MotorStatus.FAULT, MotorStatus.TIMEOUT],
)
async def test_wait_for_move_does_not_resume_when_terminal_status_arrives_during_safety_stop(
    mock_controller,
    terminal_status,
):
    safety = _BlockingSafety()
    motor = Motor(mock_controller, make_motor_params(), safety=safety)
    motor.get_param = AsyncMock(return_value=0)
    motor.get_position = mock_position_reader(motor, [0.0])
    pending_motion = AsyncMock()
    motor._pending_motion = pending_motion
    motor._target_pos = 50.0
    motor._is_homed = True
    mock_controller.read_holding_registers.return_value = 0

    async def stop_with_terminal_status():
        motor._status = terminal_status
        return terminal_status

    motor.stop = AsyncMock(side_effect=stop_with_terminal_status)

    with pytest.raises(MotorError, match="entered terminal state while paused for safety"):
        await motor.wait_for_move(timeout=0.5)

    assert motor.stop.await_count == 2
    safety.wait_clear.assert_not_awaited()
    pending_motion.assert_not_awaited()
    assert motor._pending_motion is None
    assert motor._target_pos is None
    assert motor._status is terminal_status
    assert motor.is_hard_stopped() is True
    assert motor.is_homed() is False


def test_motion_fault_detects_stall_when_no_progress_is_observed(mock_controller, monkeypatch):
    motor = Motor(mock_controller, make_motor_params())
    state = MotionWaitState(start_time=0.0, last_movement_time=0.0, last_pos=990.0, has_moved=True)
    snapshot = MotionSnapshot(status_word=70, is_complete=False, has_fault_bit=False)
    alarm_state = MotionAlarmState(alarm_code=0, is_active=False)

    monkeypatch.setattr("hardware.motors.motor.time.monotonic", lambda: 5.1)

    fault_state = motor._detect_motion_fault(
        snapshot,
        alarm_state,
        state,
        position_delta=0.0,
    )

    assert fault_state.is_fault is True
    assert fault_state.stall_detected is True


@pytest.mark.asyncio
async def test_homing_seek_stops_when_it_keeps_driving_on_an_engaged_home_switch(mock_controller, monkeypatch):
    """A slipping coupling keeps the drive turning while the axis sits on its switch; the seek
    must stop on the switch instead of grinding into the stop until the 30 s no-progress fault."""
    import hardware.motors.motor as motor_module

    monkeypatch.setattr(motor_module, "HOME_LIMIT_OVERRUN_S", 0.05)
    motor = Motor(mock_controller, make_motor_params(), home_limit_input=Mock(read=Mock(return_value=True)))
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    motor.get_param = AsyncMock(return_value=0)
    counter = iter(range(10_000))
    motor.get_position = AsyncMock(side_effect=lambda: float(next(counter)))
    mock_controller.read_holding_registers.return_value = 0

    status = await motor.wait_for_move(timeout=5.0, homing=True)

    assert status is MotorStatus.FAULT
    motor.stop.assert_awaited()
    assert motor._home_guard_trip == "switch_overrun"


@pytest.mark.asyncio
async def test_homing_seek_stops_once_it_turns_past_the_full_travel(mock_controller):
    """lb5-1's stage drove away from home and kept turning: the switch never engaged and the
    counter ran past twice the travel, where position reads are rejected as garbage."""
    motor = Motor(mock_controller, make_motor_params(lim=100.0), home_limit_input=Mock(read=Mock(return_value=False)))
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    motor.get_param = AsyncMock(return_value=0)
    counts = iter(range(0, 10_000_000, 2_000))  # 16 mm of travel per read at 80 mm/rev, 10000 ppr

    async def did_get_position():
        motor._last_seen_raw_position = next(counts)
        return motor._cur_pos

    motor.get_position = AsyncMock(side_effect=did_get_position)
    mock_controller.read_holding_registers.return_value = 0

    status = await motor.wait_for_move(timeout=5.0, homing=True)

    assert status is MotorStatus.FAULT
    assert motor._home_guard_trip == "overtravel"
    travelled_mm = motor._last_seen_raw_position / 10000 * 80.0
    assert 120.0 < travelled_mm <= 136.0


def _unit_holds(controller):
    """Give the mock controller the real hold semantics: hold_unit sets a deadline per unit."""
    held: dict[int, float] = {}

    def hold_unit(unit_id, seconds):
        held[unit_id] = max(held.get(unit_id, 0.0), time.monotonic() + seconds)

    controller.hold_unit = Mock(side_effect=hold_unit)
    controller.is_unit_busy = Mock(side_effect=lambda unit_id: held.get(unit_id, 0.0) > time.monotonic())
    controller.release_unit = Mock(side_effect=lambda unit_id: held.pop(unit_id, None))
    return held


def _door_seek(controller, *, hold_s, positions, engaged_from_mm=2.0):
    """A homing seek onto its switch and stop: alarm 32 shows only once the hold is armed (the
    drive trips at its stop), and every bus read is timestamped."""
    motor = Motor(
        controller,
        make_motor_params(motor_id=31),
        home_limit_input=Mock(read=Mock(side_effect=lambda: (motor._cur_pos or 0.0) >= engaged_from_mm)),
        home_trip_hold_s=hold_s,
    )
    reads: list[float] = []
    queue = iter(positions)
    last = {"pos": positions[0]}

    async def did_get_position():
        reads.append(time.monotonic())
        last["pos"] = next(queue, last["pos"])
        motor._cur_pos = last["pos"]
        return motor._cur_pos

    async def did_get_param(name):
        reads.append(time.monotonic())
        tripped = hold_s is None and (motor._cur_pos or 0.0) >= engaged_from_mm
        return 32 if tripped or controller.hold_unit.called else 0

    async def did_read_status(*_args):
        reads.append(time.monotonic())
        return 0

    motor.get_position = AsyncMock(side_effect=did_get_position)
    motor.get_param = AsyncMock(side_effect=did_get_param)
    controller.read_holding_registers = AsyncMock(side_effect=did_read_status)
    motor.stop = AsyncMock(return_value=MotorStatus.STOPPED)
    return motor, reads


@pytest.mark.asyncio
async def test_homing_seek_sends_nothing_to_its_drive_through_the_trip_hold(mock_controller):
    """lb4a-3's door trips alarm 32 ~0.13 s after its switch and then answers ~0.45 s late or not
    at all; a read in that window held the shared motor bus 0.45-2 s every IO cycle."""
    held = _unit_holds(mock_controller)
    motor, reads = _door_seek(mock_controller, hold_s=0.3, positions=[0.0, 1.0, 2.0, 2.5])
    motor._bus_watch_mode = "shadow"
    motor._note_supervision_miss = Mock()

    started = time.monotonic()
    status = await motor.wait_for_move(timeout=5.0, homing=True)

    assert status is MotorStatus.STOPPED
    mock_controller.hold_unit.assert_called_once_with(31, 0.3)
    hold_until = held[31]
    assert not [t for t in reads if hold_until - 0.3 < t < hold_until]
    assert time.monotonic() - started >= 0.3
    motor.stop.assert_awaited_once()
    motor._note_supervision_miss.assert_not_called()


@pytest.mark.asyncio
async def test_homing_seek_without_a_trip_hold_reads_straight_through(mock_controller):
    _unit_holds(mock_controller)
    motor, _reads = _door_seek(mock_controller, hold_s=None, positions=[0.0, 1.0, 2.0, 2.5])

    status = await motor.wait_for_move(timeout=5.0, homing=True)

    assert status is MotorStatus.STOPPED
    mock_controller.hold_unit.assert_not_called()


@pytest.mark.asyncio
async def test_trip_hold_waits_for_the_seek_to_move_on_its_switch(mock_controller):
    """A seek that starts on its switch must read a position change first, or its alarm 32
    after the hold would not count as the limit stop."""
    _unit_holds(mock_controller)
    motor, _reads = _door_seek(mock_controller, hold_s=0.3, positions=[5.0])

    status = await motor.wait_for_move(timeout=0.2, homing=True)

    assert status is MotorStatus.TIMEOUT
    mock_controller.hold_unit.assert_not_called()


@pytest.mark.asyncio
async def test_a_cancel_during_the_trip_hold_stops_the_seek_at_once(mock_controller):
    _unit_holds(mock_controller)
    motor, _reads = _door_seek(mock_controller, hold_s=5.0, positions=[0.0, 1.0, 2.0, 2.5])

    task = asyncio.create_task(motor.wait_for_move(timeout=30.0, homing=True))
    deadline = time.monotonic() + 2.0
    while not mock_controller.hold_unit.called and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    assert mock_controller.hold_unit.called
    cancelled_at = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert time.monotonic() - cancelled_at < 0.2
    motor.stop.assert_awaited_once()
    assert motor.is_homed() is False


@pytest.mark.asyncio
async def test_a_safety_block_during_the_trip_hold_stops_the_seek_at_once(mock_controller):
    """The hold arms off one switch read; a curtain block inside it must still stop the door on
    the next pass, not after the hold."""
    _unit_holds(mock_controller)
    motor, _reads = _door_seek(mock_controller, hold_s=5.0, positions=[0.0, 1.0, 2.0, 2.5])
    motor._safety = Mock(blocked=False, wait_clear=AsyncMock(side_effect=asyncio.Event().wait))

    task = asyncio.create_task(motor.wait_for_move(timeout=30.0, homing=True))
    deadline = time.monotonic() + 2.0
    while not mock_controller.hold_unit.called and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    assert mock_controller.hold_unit.called
    motor._safety.blocked = True
    blocked_at = time.monotonic()
    while not motor.stop.await_count and time.monotonic() - blocked_at < 1.0:
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert motor.stop.await_count >= 1
    assert time.monotonic() - blocked_at < 1.0


@pytest.mark.asyncio
async def test_a_stop_lifts_the_trip_hold_so_its_frame_goes_out_now(mock_controller):
    held = _unit_holds(mock_controller)
    motor = Motor(mock_controller, make_motor_params(motor_id=31), home_trip_hold_s=5.0)
    state = MotionWaitState(start_time=time.monotonic(), last_movement_time=time.monotonic(), has_moved=True)
    motor._arm_home_trip_hold(state)
    assert mock_controller.is_unit_busy(31) is True
    busy_at_write: list[bool] = []
    mock_controller.write_single_register = AsyncMock(
        side_effect=lambda *_a, **_k: busy_at_write.append(mock_controller.is_unit_busy(31))
    )

    await motor.stop()

    assert busy_at_write == [False]
    assert 31 not in held


@pytest.mark.asyncio
async def test_a_stop_after_the_trip_hold_leaves_other_busy_windows_alone(mock_controller):
    """Once the hold has run out, a later busy window (the alarm-history reset's) is not lifted."""
    held = _unit_holds(mock_controller)
    motor = Motor(mock_controller, make_motor_params(motor_id=31), home_trip_hold_s=0.01)
    state = MotionWaitState(start_time=time.monotonic(), last_movement_time=time.monotonic(), has_moved=True)
    motor._arm_home_trip_hold(state)
    await asyncio.sleep(0.02)
    mock_controller.hold_unit(31, 5.0)

    await motor.stop()

    mock_controller.release_unit.assert_not_called()
    assert mock_controller.is_unit_busy(31) is True
