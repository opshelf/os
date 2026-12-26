"""Finger traces, hold snapshots and z/stage following error: telemetry that must never change
which state a finger command returns, fail a move, or read outside its bounds."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import hardware.motors.motion_log
import hardware.motors.servo
import pytest
from hardware.exceptions import ModbusError
from hardware.motors.motor import Motor, MotorStatus
from hardware.motors.servo import GripObject, Servo

STATUS_REGISTER = 0x1003
POSITION_REGISTER = 0x602C
FE_REGISTER = 0x1012
ALARM_REGISTER = 0x2203


def motor_params(**overrides):
    params = {
        "motor_id": 30,
        "motor_name": "z_axis",
        "lim": 200.0,
        "home_rpm": 100,
        "ret_rpm": 200,
        "rpm": 500,
        "accel": 100,
        "Ip": 16,
        "dr": 0,
        "mpr": 16.0,
        "phys_at_zero": 0.0,
        "phys_at_max": 200.0,
        "status_reg": STATUS_REGISTER,
        "status_fault_bit": 0,
        "status_complete_bit": 5,
        "ppr": 10000,
        "encoder_resolution_cpr": 4000,
        "max_following_error": 4000,
        "physical_to_logical": lambda physical: physical,
    }
    params.update(overrides)
    return SimpleNamespace(**params)


def words(value: int) -> tuple[int, int]:
    value &= 0xFFFFFFFF
    return value >> 16, value & 0xFFFF


class DriveBus:
    """One drive: status, position, alarm and the 0x1012 profile/feedback block, with every read
    logged so a test can count transactions per pass."""

    def __init__(
        self, motor_id: int, mpr: float, positions_mm: list[float], complete_after: int
    ):
        self.motor_id = motor_id
        self.mpr = mpr
        self.positions = list(positions_mm)
        self.complete_after = complete_after
        self.status_reads = 0
        self.reads: list[int] = []
        self.fe_failures = 0
        self.fe_fail_pattern: list[bool] = []
        # 1 mm commanded ahead of feedback.
        self.profile_counts = int(10000 / mpr * 51)
        self.feedback_counts = int(4000 / mpr * 50)

    def is_unit_busy(self, _unit):
        return False

    async def write_single_register(self, *_args, **_kwargs):
        return None

    async def read_holding_registers(self, _unit, address, count=1):
        self.reads.append(address)
        if address == STATUS_REGISTER:
            self.status_reads += 1
            return 1 << 5 if self.status_reads > self.complete_after else 0
        return 0

    async def read_holding_register_block(self, _unit, address, count=1, **_kwargs):
        self.reads.append(address)
        if address == POSITION_REGISTER:
            position = (
                self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]
            )
            return words(round(position / self.mpr * 10000))
        if address == FE_REGISTER:
            fail = (
                self.fe_fail_pattern.pop(0)
                if self.fe_fail_pattern
                else self.fe_failures > 0
            )
            if fail:
                self.fe_failures = max(self.fe_failures - 1, 0)
                raise ModbusError("no response")
            return (*words(self.profile_counts), *words(self.feedback_counts))
        return tuple(0 for _ in range(count))

    def passes(self) -> list[list[int]]:
        """Reads split at each status read, one list per wait_for_move pass."""
        passes: list[list[int]] = []
        for address in self.reads:
            if address == STATUS_REGISTER:
                passes.append([])
            if passes:
                passes[-1].append(address)
        return passes


def moving_motor(bus: DriveBus, params, *, start: float, target: float) -> Motor:
    motor = Motor(bus, params)
    motor._park = _no_park
    motor._status = MotorStatus.MOVING
    motor._is_homed = True
    motor._cur_pos = start
    motor._move_start_position = start
    motor._target_pos = target
    motor._move_target_position = target
    return motor


async def _no_park():
    return None


def records(log, kind):
    log.close()
    return [
        record
        for path in sorted(log.directory.glob("*.jsonl"))
        for record in map(json.loads, path.read_text().splitlines())
        if record["kind"] == kind
    ]


def servo_with_states(mock_controller, *states):
    mock_controller.read_holding_register_block.side_effect = [
        (status, position << 8, current << 8) for status, position, current in states
    ]
    servo = Servo(mock_controller)
    servo._configured = True
    return servo


@pytest.mark.asyncio
async def test_finger_trace_records_every_poll_and_the_same_state_is_returned(
    mock_controller,
):
    # The previous command's NONE, two MOVING polls, then contact at 0x24.
    servo = servo_with_states(
        mock_controller,
        (0xF1, 0xFD, 0x00),
        (0x39, 0x80, 0x30),
        (0x39, 0x40, 0x32),
        (0x71, 0x24, 0x32),
    )

    state = await servo.open()

    assert (
        state.obj is GripObject.INNER
        and state.position == 0x24
        and state.current == 0x32
    )
    trace = servo.last_trace
    assert (
        trace.command == "open" and trace.state is state and trace.stale_exit is False
    )
    assert [sample[1:] for sample in trace.samples] == [
        (3, 0xFD, 0x00, 0),
        (0, 0x80, 0x30, 0),
        (0, 0x40, 0x32, 0),
        (1, 0x24, 0x32, 0),
    ]
    assert [sample[0] for sample in trace.samples] == sorted(
        sample[0] for sample in trace.samples
    )


@pytest.mark.asyncio
async def test_a_stale_exit_is_flagged_and_close_and_safe_open_are_traced(
    mock_controller, monkeypatch
):
    monkeypatch.setattr(hardware.motors.servo, "STALE_OBJ_WINDOW_S", 0.0)
    servo = servo_with_states(
        mock_controller, (0xF1, 0xFD, 0), (0x39, 0x80, 0), (0xF1, 0xFD, 0)
    )

    stale = await servo.safe_open()
    assert (
        servo.last_trace.command == "safe_open" and servo.last_trace.stale_exit is True
    )
    assert servo.last_trace.state is stale and len(servo.last_trace.samples) == 1

    released = await servo.close()
    assert servo.last_trace.command == "close" and servo.last_trace.stale_exit is False
    assert servo.last_trace.state is released and len(servo.last_trace.samples) == 2


@pytest.mark.asyncio
async def test_each_activation_advances_the_epoch(mock_controller, monkeypatch):
    monkeypatch.setattr(hardware.motors.servo, "DEACTIVATE_HOLD_S", 0.0)
    servo = servo_with_states(mock_controller, *[(0x31, 0, 0)] * 4)
    before = servo.read_state

    await servo._activate("test", await before())
    await servo._activate("test", await before())

    assert servo.activation_count == 2 and servo.activated_at is not None


@pytest.mark.asyncio
async def test_hold_snapshot_is_bounded_and_never_moves_the_cached_position():
    bus = DriveBus(30, 16.0, [172.8], complete_after=0)
    motor = Motor(bus, motor_params())
    motor._cur_pos = 172.0
    calls = []
    read = bus.read_holding_register_block

    async def tracked(unit, address, count=1, **kwargs):
        calls.append((address, kwargs))
        return await read(unit, address, count, **kwargs)

    bus.read_holding_register_block = tracked

    snapshot = await motor.read_hold_snapshot()

    assert snapshot == {"fe": 1.0, "fb": 50.0, "pos": 172.8}
    assert motor._cur_pos == 172.0
    assert [address for address, _ in calls] == [FE_REGISTER, POSITION_REGISTER]
    assert all(
        kwargs == {"attempts": 1, "modbus_retries": 0, "modbus_timeout_s": 0.1}
        for _, kwargs in calls
    )


@pytest.mark.asyncio
async def test_hold_snapshot_returns_none_on_failure_and_stops_after_three_in_a_row():
    bus = DriveBus(30, 16.0, [172.5], complete_after=0)
    motor = Motor(bus, motor_params())

    async def dead(*_args, **_kwargs):
        raise ModbusError("no response")

    bus.read_holding_register_block = Mock(side_effect=dead)

    results = [await motor.read_hold_snapshot() for _ in range(5)]

    assert results == [None] * 5
    # The following error gets three tries in a row, then is dropped; a failed one skips the rest.
    assert bus.read_holding_register_block.call_count == 3


@pytest.mark.asyncio
async def test_hold_snapshot_is_none_when_only_its_position_read_fails():
    bus = DriveBus(30, 16.0, [172.8], complete_after=0)
    motor = Motor(bus, motor_params())
    read = bus.read_holding_register_block

    async def position_dead(unit, address, count=1, **kwargs):
        if address == POSITION_REGISTER:
            raise ModbusError("no response")
        return await read(unit, address, count, **kwargs)

    bus.read_holding_register_block = position_dead

    assert await motor.read_hold_snapshot(position=False) == {"fe": 1.0, "fb": 50.0}
    assert await motor.read_hold_snapshot() is None


@pytest.mark.asyncio
async def test_hold_snapshot_skips_a_drive_held_busy():
    bus = DriveBus(30, 16.0, [172.5], complete_after=0)
    bus.is_unit_busy = lambda _unit: True
    motor = Motor(bus, motor_params())

    assert await motor.read_hold_snapshot() is None
    assert bus.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("position", "homing", "reads_fe"),
    [(50.0, False, False), (150.0, False, True), (150.0, True, False)],
)
async def test_z_following_error_is_read_only_beyond_the_window_threshold(
    position, homing, reads_fe
):
    bus = DriveBus(30, 16.0, [position], complete_after=0)
    motor = moving_motor(bus, motor_params(), start=position, target=172.0)

    diagnostics = await motor._read_drive_diagnostics(homing)

    assert (diagnostics == {"following_error_mm": 1.0}) is reads_fe
    assert (FE_REGISTER in bus.reads) is reads_fe


@pytest.mark.asyncio
async def test_window_following_error_survives_two_failures_and_drops_after_three_in_a_row():
    bus = DriveBus(3, 50.0, [40.0], complete_after=0)
    motor = moving_motor(
        bus,
        motor_params(motor_id=3, motor_name="stage", mpr=50.0),
        start=3.0,
        target=46.0,
    )
    bus.fe_fail_pattern = [True, True, False, True, True, True, False]

    results = [await motor._read_drive_diagnostics() for _ in range(7)]

    assert results == [None, None, {"following_error_mm": 1.0}, None, None, None, None]
    assert bus.reads.count(FE_REGISTER) == 6
    assert "window_following_error" in motor._diagnostic_groups_failed


@pytest.mark.asyncio
async def test_z_reads_following_error_only_on_window_passes_and_once_settled(
    motion_log_stays_out_of_the_runtime_data_dir,
):
    positions = [60.0, 100.0, 130.0, 160.0, 171.9, 171.95]
    bus = DriveBus(30, 16.0, positions, complete_after=5)
    motor = moving_motor(bus, motor_params(), start=1.0, target=172.0)

    status = await motor.wait_for_move(timeout=5.0)

    assert status is MotorStatus.STOPPED
    passes = bus.passes()
    # status, position, alarm outside the window; one following-error read more inside it.
    assert passes[:2] == [[STATUS_REGISTER, POSITION_REGISTER, ALARM_REGISTER]] * 2
    assert (
        passes[2:5]
        == [[STATUS_REGISTER, POSITION_REGISTER, ALARM_REGISTER, FE_REGISTER]] * 3
    )
    # The completing pass, then the settled position and one settled following-error read.
    assert passes[5] == [
        STATUS_REGISTER,
        POSITION_REGISTER,
        POSITION_REGISTER,
        FE_REGISTER,
    ]
    (move_end,) = records(motion_log_stays_out_of_the_runtime_data_dir, "move_end")
    assert move_end["motor_name"] == "z_axis" and move_end["target"] == 172.0
    assert (
        move_end["pos"] == 171.95 and move_end["err"] == -0.05 and move_end["fe"] == 1.0
    )
    assert (
        move_end["n_fe"] == 3
        and move_end["fe_pk"] == 1.0
        and move_end["fe_pk_pos"] == 130.0
    )


@pytest.mark.asyncio
async def test_a_move_whose_following_error_reads_fail_still_completes(
    motion_log_stays_out_of_the_runtime_data_dir,
):
    bus = DriveBus(3, 50.0, [10.0, 20.0, 30.0, 45.9], complete_after=3)
    bus.fe_failures = 100
    motor = moving_motor(
        bus,
        motor_params(motor_id=3, motor_name="stage", mpr=50.0),
        start=3.0,
        target=46.0,
    )

    status = await motor.wait_for_move(timeout=5.0)

    assert status is MotorStatus.STOPPED and motor._settled_pos == 45.9
    assert bus.reads.count(FE_REGISTER) == 3
    (move_end,) = records(motion_log_stays_out_of_the_runtime_data_dir, "move_end")
    assert "fe" not in move_end and move_end["n_fe"] == 0 and move_end["err"] == -0.1


@pytest.mark.asyncio
async def test_stage_reads_following_error_on_every_pass_of_its_move():
    bus = DriveBus(3, 50.0, [10.0, 25.0, 40.0, 45.95], complete_after=3)
    motor = moving_motor(
        bus,
        motor_params(motor_id=3, motor_name="stage", mpr=50.0),
        start=3.0,
        target=46.0,
    )

    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    passes = bus.passes()
    assert (
        passes[:3]
        == [[STATUS_REGISTER, POSITION_REGISTER, ALARM_REGISTER, FE_REGISTER]] * 3
    )
    assert passes[3] == [
        STATUS_REGISTER,
        POSITION_REGISTER,
        POSITION_REGISTER,
        FE_REGISTER,
    ]


@pytest.mark.asyncio
async def test_x_reads_no_following_error_and_writes_no_move_end(
    motion_log_stays_out_of_the_runtime_data_dir,
):
    bus = DriveBus(5, 40.0, [10.0, 20.0, 29.95], complete_after=2)
    motor = moving_motor(
        bus,
        motor_params(motor_id=5, motor_name="x_axis", mpr=40.0),
        start=0.0,
        target=30.0,
    )

    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    assert FE_REGISTER not in bus.reads
    assert records(motion_log_stays_out_of_the_runtime_data_dir, "move_end") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("motor_id", "motor_name"), [(30, "z_axis"), (2, "y_axis")], ids=["window", "y"]
)
async def test_telemetry_off_a_move_makes_only_the_reads_motion_needs_and_writes_nothing(
    motor_id, motor_name, monkeypatch, motion_log_stays_out_of_the_runtime_data_dir
):
    monkeypatch.setattr(hardware.motors.motion_log, "ENABLED", False)
    positions = [60.0, 100.0, 130.0, 160.0, 171.9, 171.95]
    bus = DriveBus(motor_id, 16.0, positions, complete_after=5)
    motor = moving_motor(
        bus,
        motor_params(motor_id=motor_id, motor_name=motor_name),
        start=1.0,
        target=172.0,
    )

    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    # The supervision reads alone, then the settled position: no following error, bus voltage
    # or settled diagnostic read.
    assert bus.passes() == [
        [STATUS_REGISTER, POSITION_REGISTER, ALARM_REGISTER]
    ] * 5 + [[STATUS_REGISTER, POSITION_REGISTER, POSITION_REGISTER]]
    assert await motor.read_hold_snapshot() is None
    assert FE_REGISTER not in bus.reads
    log = motion_log_stays_out_of_the_runtime_data_dir
    assert log._thread is None and not log.directory.exists()


def fe_block(profile_mm: float, feedback_mm: float, mpr: float, feedback_cpr: int):
    return (
        *words(round(profile_mm / mpr * 10000)),
        *words(round(feedback_mm / mpr * feedback_cpr)),
    )


@pytest.mark.parametrize(
    ("motor_name", "mpr", "feedback_cpr"),
    [("z_axis", 16.1, 65536), ("stage", 50.0, 65536), ("x_axis", 80.0, -65536)],
)
def test_feedback_resolution_is_learned_from_the_drive_not_the_config(
    motor_name, mpr, feedback_cpr
):
    """lb4a-9 firmware 202 drives count 65536 per turn (x backwards); the config says 4000."""
    motor = Motor(
        DriveBus(30, mpr, [0.0], 0), motor_params(motor_name=motor_name, mpr=mpr)
    )

    fe, fb = motor._decode_following_error(fe_block(176.2, 176.15, mpr, feedback_cpr))

    assert fe == pytest.approx(0.05, abs=0.002)
    assert fb == pytest.approx(176.15, abs=0.002)
    assert motor._feedback_cpr == feedback_cpr
    fe, _ = motor._decode_following_error(fe_block(3.0, 2.9, mpr, feedback_cpr))
    assert fe == pytest.approx(0.1, abs=0.002)


def test_a_window_drive_reports_nothing_until_its_resolution_is_known():
    motor = Motor(DriveBus(30, 16.1, [0.0], 0), motor_params(mpr=16.1))

    assert motor._decode_following_error(fe_block(1.0, 0.98, 16.1, 65536)) == (
        None,
        None,
    )
    assert motor._decode_following_error(fe_block(100.0, 100.0 * 1.6, 16.1, 4000)) == (
        None,
        None,
    )
    assert motor._feedback_cpr is None


def test_the_resolution_is_not_learned_on_a_homing_seek():
    """lb4a-6 y counts backwards against its profile while homing, forwards on moves."""
    motor = Motor(
        DriveBus(2, 40.0, [0.0], 0),
        motor_params(motor_id=2, motor_name="y_axis", mpr=40.0),
    )
    motor._is_homing = True

    motor._decode_following_error(fe_block(940.0, 939.75, 40.0, -3902))

    assert motor._feedback_cpr is None
    motor._is_homing = False
    fe, _ = motor._decode_following_error(fe_block(500.0, 499.8, 40.0, 4000))
    assert motor._feedback_cpr == 4000
    assert fe == pytest.approx(0.2, abs=0.01)


def test_y_keeps_the_configured_resolution_until_it_learns_one():
    motor = Motor(
        DriveBus(2, 40.0, [0.0], 0),
        motor_params(motor_id=2, motor_name="y_axis", mpr=40.0),
    )

    fe, _ = motor._decode_following_error(fe_block(1.0, 0.9, 40.0, 4000))

    assert fe == pytest.approx(0.1, abs=0.002)
    assert motor._feedback_cpr is None


@pytest.mark.asyncio
async def test_hold_snapshot_is_none_while_the_resolution_is_unknown():
    bus = DriveBus(30, 16.0, [1.0], complete_after=0)
    bus.profile_counts = round(1.0 / 16.0 * 10000)
    bus.feedback_counts = round(1.0 / 16.0 * 65536)
    motor = Motor(bus, motor_params())

    assert await motor.read_hold_snapshot() is None


class TornBus(DriveBus):
    """A drive whose profile/feedback block answers from a list of following errors in mm, one
    per read; the last repeats."""

    def __init__(self, motor_id, mpr, positions_mm, complete_after, errors_mm):
        super().__init__(motor_id, mpr, positions_mm, complete_after)
        self.errors_mm = list(errors_mm)

    async def read_holding_register_block(self, unit, address, count=1, **kwargs):
        if address == FE_REGISTER:
            self.reads.append(address)
            error = (
                self.errors_mm.pop(0) if len(self.errors_mm) > 1 else self.errors_mm[0]
            )
            return fe_block(100.0 + error, 100.0, self.mpr, 4000)
        return await super().read_holding_register_block(unit, address, count, **kwargs)


@pytest.mark.asyncio
async def test_a_following_error_a_revolution_off_is_discarded_as_a_torn_read():
    """lb4a-9 z B:3:4: -16.949 mm = -0.85 mm less one 16.1 mm revolution, once in 38,585."""
    bus = TornBus(30, 16.1, [150.0], 0, [0.85, -16.949, 0.84, 1.0 - 16.1])
    motor = moving_motor(bus, motor_params(mpr=16.1), start=172.0, target=1.0)

    results = [await motor._read_drive_diagnostics() for _ in range(4)]

    assert [None if r is None else r["following_error_mm"] for r in results] == [
        pytest.approx(0.85, abs=0.002),
        None,
        pytest.approx(0.84, abs=0.002),
        None,
    ]
    assert motor._torn_following_error_reads == 2
    # A torn read is an answer, not a failure: the group keeps being read.
    assert motor._diagnostic_failures == {} and not motor._diagnostic_groups_failed


@pytest.mark.asyncio
async def test_a_jam_keeps_every_following_error_the_drive_can_hold_without_tripping():
    """The trip is a full revolution (max_following_error 4000 counts at 4000 cpr): a z jammed
    on a tray climbs to ~16 mm before alarm 32, and none of that climb is a torn read."""
    climb = [0.9, 4.0, 8.1, 12.0, 14.5, 16.0]
    bus = TornBus(30, 16.1, [150.0], 0, climb)
    motor = moving_motor(bus, motor_params(mpr=16.1), start=172.0, target=1.0)

    results = [await motor._read_drive_diagnostics() for _ in climb]

    assert [r["following_error_mm"] for r in results] == [
        pytest.approx(v, abs=0.002) for v in climb
    ]
    assert motor._torn_following_error_reads == 0


@pytest.mark.asyncio
async def test_a_torn_read_never_reaches_the_move_summary_or_the_hold_snapshot(
    motion_log_stays_out_of_the_runtime_data_dir,
):
    bus = TornBus(3, 50.0, [10.0, 25.0, 40.0, 45.95], 3, [0.3, -49.2, 0.2, 0.1])
    motor = moving_motor(
        bus,
        motor_params(motor_id=3, motor_name="stage", mpr=50.0),
        start=3.0,
        target=46.0,
    )

    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    (move_end,) = records(motion_log_stays_out_of_the_runtime_data_dir, "move_end")
    assert move_end["fe_pk"] == 0.3 and move_end["n_fe"] == 2
    assert move_end["fe"] == 0.1 and move_end["n_torn"] == 1
    for torn in (52.0, 0.3 - 50.0):
        bus.errors_mm = [torn]
        assert await motor.read_hold_snapshot(position=False) is None
    bus.errors_mm = [26.0]
    assert (await motor.read_hold_snapshot(position=False))["fe"] == pytest.approx(
        26.0, abs=0.002
    )
    # A hold snapshot is no move's read: the move's count stays.
    assert motor._torn_following_error_reads == 1


@pytest.mark.asyncio
async def test_torn_reads_are_counted_per_move(
    motion_log_stays_out_of_the_runtime_data_dir, monkeypatch
):
    bus = TornBus(3, 50.0, [10.0, 25.0, 40.0, 45.95], 3, [0.3, -49.2, 0.2, 0.1])
    motor = moving_motor(
        bus,
        motor_params(
            motor_id=3,
            motor_name="stage",
            mpr=50.0,
            logical_to_physical=lambda logical: logical,
        ),
        start=3.0,
        target=46.0,
    )
    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    async def nothing(*_args, **_kwargs):
        return None

    for name in (
        "set_param",
        "_check_position_continuity",
        "_apply_move_peak_current",
        "_verify_brake_output_before_motion_trigger",
        "_enable_for_motion",
    ):
        monkeypatch.setattr(motor, name, nothing)
    motor._cur_pos = 46.0
    bus.positions, bus.status_reads, bus.errors_mm = [30.0, 10.0, 3.05], 0, [0.2]
    assert await motor._start_absolute_move(3.0) is True
    # The trigger time comes before the 0.1 s settle that _move_started_at waits out.
    assert motor._move_started_at - motor._move_triggered_at >= 0.09
    assert await motor.wait_for_move(timeout=5.0) is MotorStatus.STOPPED

    first, second = records(motion_log_stays_out_of_the_runtime_data_dir, "move_end")
    assert first["n_torn"] == 1 and "n_torn" not in second


@pytest.mark.asyncio
async def test_a_homing_seek_reads_no_torn_following_error():
    """lb4a-9 y homing: 576 samples 22-2196 mm off, the seek's feedback meaning nothing."""
    bus = TornBus(2, 40.0, [500.0], 0, [2196.0, 22.0, -39.5])
    motor = moving_motor(
        bus, motor_params(motor_id=2, motor_name="y_axis", mpr=40.0), start=0, target=0
    )
    motor._is_homing = True

    results = [await motor._read_drive_diagnostics(homing=True) for _ in range(3)]

    assert [r["following_error_mm"] for r in results] == [
        pytest.approx(v, abs=0.01) for v in (2196.0, 22.0, -39.5)
    ]
    assert motor._torn_following_error_reads == 0


class VoltageBus(DriveBus):
    def __init__(self, fail_pattern: list[bool]):
        super().__init__(2, 40.0, [500.0], 0)
        self.voltage_fail_pattern = list(fail_pattern)

    async def read_holding_register_block(self, unit, address, count=1, **kwargs):
        if address == 0x0177:
            self.reads.append(address)
            if self.voltage_fail_pattern and self.voltage_fail_pattern.pop(0):
                raise ModbusError("no response")
            return (3100,)
        return await super().read_holding_register_block(unit, address, count, **kwargs)


@pytest.mark.asyncio
async def test_y_bus_voltage_survives_two_missed_frames_and_drops_after_three_in_a_row():
    """lb4a-9 10:01:06.955: one missed frame ended y bus voltage reads for the whole boot."""
    bus = VoltageBus([True, False, True, True, False, True, True, True, False])
    motor = moving_motor(
        bus,
        motor_params(motor_id=2, motor_name="y_axis", mpr=40.0),
        start=400.0,
        target=500.0,
    )

    # Bus voltage is read on every other pass: passes 1, 3, 5, ... 17.
    volts = [
        (await motor._read_drive_diagnostics()).get("bus_voltage_v") for _ in range(18)
    ][::2]

    assert volts == [None, 310.0, None, None, 310.0, None, None, None, None]
    assert bus.reads.count(0x0177) == 8
    assert "bus_voltage" in motor._diagnostic_groups_failed
    assert "following_error" not in motor._diagnostic_groups_failed
