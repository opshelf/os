"""The carry guard stops the tool when the gripper loses a confirmed tray mid-motion."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from hardware.motors.servo import GripState

from openshelf_os.exceptions import (
    GRIP_DROPPED_CODE,
    GRIP_IO_BOX_FAILED_CODE,
    GripVerificationError,
    MotionInvariantError,
    MovementError,
)
from openshelf_os.motion_invariants import (
    MOTION_BUS_UNRESPONSIVE_CODE,
    CarryGuard,
    TripLatch,
)
from openshelf_os.robot.commands import RetrieveItemCommand
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import RESET_REQUIRED_CODE, RobotWorker
from openshelf_os.scale_manager import DisabledScaleManager

HELD = GripState(0x71, 0, 0x20, 0x40, open_position=0x20)
EMPTY = GripState(0xF1, 0, 0xFD, 0x00, open_position=0x20)
UNPOWERED = GripState(0x51, 0, 0x20, 0x40, open_position=0x20)


class _Servo:
    def __init__(self, *readings) -> None:
        self.readings = list(readings)

    async def read_state_bounded(self, timeout_s: float) -> GripState:
        reading = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(reading, Exception):
            raise reading
        return reading


def _guard(servo, mode="enforce", *, in_io_box=False) -> tuple[CarryGuard, TripLatch]:
    latch = TripLatch()
    guard = CarryGuard(
        servo,
        latch,
        mode=mode,
        phase=lambda: "io_place.y_axis_transfer",
        in_io_box=lambda: in_io_box,
        moving_axes=lambda: ("y_axis",),
        logger=logging.getLogger("test_carry_guard"),
    )
    return guard, latch


async def _settle(guard: CarryGuard, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while guard.is_armed and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("in_io_box", "code"), [(False, GRIP_DROPPED_CODE), (True, GRIP_IO_BOX_FAILED_CODE)]
)
async def test_a_tray_lost_in_motion_trips_with_the_grip_code_for_where_it_was(
    in_io_box, code
) -> None:
    guard, latch = _guard(_Servo(HELD, EMPTY, EMPTY), in_io_box=in_io_box)
    guard.arm("grip")
    await _settle(guard)

    trip = latch.check()
    assert isinstance(trip, GripVerificationError)
    assert trip.failure_code == code
    assert guard.is_armed is False


async def test_a_reseated_tray_is_carried_and_a_drop_past_the_window_trips() -> None:
    reseated = GripState(0x73, 0, 0x13, 0x40, open_position=0x20)
    guard, latch = _guard(_Servo(HELD, reseated))
    guard.arm("grip")
    await asyncio.sleep(0.35)

    assert latch.tripped is False
    guard.disarm()

    slipped = GripState(0x73, 0, 0x51, 0x40, open_position=0x20)
    guard, latch = _guard(_Servo(HELD, slipped, slipped))
    guard.arm("grip")
    await _settle(guard)

    assert isinstance(latch.check(), GripVerificationError)


async def test_one_moving_or_empty_sample_is_not_a_lost_tray() -> None:
    guard, latch = _guard(_Servo(HELD, EMPTY, HELD, EMPTY, HELD))
    guard.arm("grip")
    await asyncio.sleep(0.55)

    assert latch.tripped is False
    guard.disarm()


async def test_a_gripper_that_lost_power_trips_on_one_sample() -> None:
    guard, latch = _guard(_Servo(HELD, UNPOWERED))
    guard.arm("grip")
    await _settle(guard)

    assert isinstance(latch.check(), GripVerificationError)


async def test_a_silent_gripper_trips_the_bus_watch_for_the_moving_axes() -> None:
    guard, latch = _guard(_Servo(TimeoutError("no response")))
    guard.arm("grip")
    await _settle(guard, timeout=3.0)

    trip = latch.check()
    assert isinstance(trip, MotionInvariantError)
    assert trip.code == MOTION_BUS_UNRESPONSIVE_CODE
    assert trip.axes == ("y_axis",)


async def test_shadow_mode_logs_the_trip_and_never_stops_motion(caplog) -> None:
    guard, latch = _guard(_Servo(HELD, EMPTY, EMPTY), mode="shadow")
    with caplog.at_level(logging.WARNING, logger="test_carry_guard"):
        guard.arm("grip")
        await _settle(guard)

    assert latch.tripped is False
    would_trip = [
        r for r in caplog.records if r.getMessage() == "grip_watch_would_trip"
    ]
    assert len(would_trip) == 1
    assert would_trip[0].phase == "io_place.y_axis_transfer"


class _GripLostInTransit:
    """handle_command fails the way a tripped gantry move reaches the worker: the grip fault
    wrapped by Tool.move as a MovementError."""

    scale_manager = DisabledScaleManager()

    def __init__(self) -> None:
        self.handled: list[str] = []
        self._tool = None

    def block_motion_for_safety(self) -> None:
        pass

    def release_motion_safety(self) -> None:
        pass

    async def get_status(self) -> None:
        return None

    async def handle_command(self, command):
        self.handled.append(command.command)
        if len(self.handled) == 1:
            trip = GripVerificationError(
                "Grip lost in motion during io_place.move",
                failure_code=GRIP_DROPPED_CODE,
            )
            try:
                raise MovementError("Gantry wait failed") from trip
            except MovementError as wrapped:
                raise MovementError("Gantry movement failed") from wrapped
        return RobotCommandSuccessful(command=command.command)


async def test_a_carry_trip_crashes_with_the_grip_code_homes_nothing_and_empties_the_queue() -> (
    None
):
    RobotWorker._instance = None
    robot = _GripLostInTransit()
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    events = await worker.subscribe_events()
    location = {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}
    await worker.enqueue_command(
        RetrieveItemCommand(location=location),
        command_id="00000000-0000-4000-8000-000000000001",
    )
    await worker.enqueue_command(
        RetrieveItemCommand(location=location),
        command_id="00000000-0000-4000-8000-000000000002",
    )
    worker._running = True
    task = asyncio.create_task(worker.process_commands())
    try:
        codes = {}
        while len(codes) < 2:
            event = json.loads(await asyncio.wait_for(events.get(), timeout=3))
            if event.get("command_id") is not None and event.get("message") == "failed":
                codes[event["command_id"]] = event["code"]
    finally:
        worker._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        RobotWorker._instance = None

    assert codes["00000000-0000-4000-8000-000000000001"] == GRIP_DROPPED_CODE
    assert codes["00000000-0000-4000-8000-000000000002"] == RESET_REQUIRED_CODE
    assert worker._is_crashed is True
    assert worker._crash_code == GRIP_DROPPED_CODE
    assert worker.needs_home() is False
    assert robot.handled == ["retrieve_item"]
