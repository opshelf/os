"""What has to hold while the tool works in the IO box, and what happens when it does not."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openshelf_os.common import AxisCoordinate
from openshelf_os.config.models import MotionInvariants
from hardware.exceptions import MotorError
from openshelf_os.exceptions import IOBoxUnreadableError, MotionInvariantError, MovementError
from openshelf_os.faults import fault_code
from openshelf_os.motion_invariants import (
    AXIS_MOVED_UNEXPECTEDLY_CODE,
    IO_BOX_UNEXPECTED_CHANGE_CODE,
    TripLatch,
)
from openshelf_os.robot.commands import RetrieveItemCommand
from openshelf_os.robot.core import Robot
from openshelf_os.robot.models import QueuedOperation
from openshelf_os.robot.status import RobotCommandError
from openshelf_os.robot.worker import RobotWorker
from openshelf_os.storage import StorageModuleCellLocation, StorageModuleSide
from openshelf_os.tool import Tool
from openshelf_os.iobox.scale_manager import DisabledScaleManager


def _robot(*, invariants: MotionInvariants, weight_grams: float = 0.0) -> tuple[Robot, list[str]]:
    steps: list[str] = []

    def step(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda *_a, **_k: steps.append(name))

    tool = SimpleNamespace(
        _my=SimpleNamespace(),
        _trip_latch=TripLatch(),
        motion_invariants=invariants,
        is_grip_detection_enabled=False,
        get_param=AsyncMock(side_effect=lambda name: {"PICKUP_POSITION_L": (40, 458), "PICKUP_POSITION_H": (40, 700)}[name]),
        rotate_to_position=step("rotate"),
        move=step("move"),
        extend=step("extend"),
        extend_IO=step("extend_io"),
        io_box_y_transfer=step("y_transfer"),
        retract=step("retract"),
        clear_alarms=step("clear_alarms"),
        carrying_in_io_box=contextlib.nullcontext,
    )
    door = SimpleNamespace(
        safety_guard_bypassed=False,
        ensure_homed=AsyncMock(),
        open=step("open_door"),
        close=step("close_door"),
        home_after_cycle=AsyncMock(return_value=True),
        held_for_tool=lambda _watch=None, **_kw: contextlib.nullcontext(),
        release_hold=lambda: None,
        open_target_mm=lambda: 65.0,
    )
    io = SimpleNamespace(
        door=door,
        read_settled_weight=AsyncMock(return_value=(weight_grams, 0.4)),
        get_weight=AsyncMock(return_value=None),
        zero_scale_if_empty=AsyncMock(return_value="zeroed"),
    )
    robot = Robot.__new__(Robot)
    robot._logger = logging.getLogger("test_io_box_invariants")
    robot._operation_context = {}
    robot._operation_context_listener = None
    robot._last_fault_context = None
    robot._demo_cell_map = None
    robot._fridge = None
    robot._config = None
    robot._tool = tool
    robot._io = io
    robot._access_storage_cell = AsyncMock(side_effect=lambda operation, *_a, **_k: steps.append(operation))
    robot._state = SimpleNamespace(current_cell=None)
    cell = SimpleNamespace(item=None)
    robot._grid = SimpleNamespace(
        get_cell=lambda _location: cell,
        get_cell_coordinate=lambda _location: SimpleNamespace(to_axis_coordinate=lambda: AxisCoordinate(x=10, y=20, s=0)),
        clear_item=Mock(),
    )
    return robot, steps


async def test_an_occupied_io_box_refuses_the_retrieve_and_returns_the_tray_to_its_shelf() -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_clear_before_extend="enforce"), weight_grams=120.0)
    location = StorageModuleCellLocation(side=StorageModuleSide.FRONT, shelf_idx=0, cell_idx=1)

    result = await robot.retrieve_by_location(location.model_dump())

    assert isinstance(result, RobotCommandError)
    assert result.fault_code == "io_box_not_clear"
    assert "extend_io" not in steps
    assert steps[-3:] == ["close_door", "move", "place"] or steps[-3:] == ["move", "close_door", "place"]
    robot._grid.clear_item.assert_not_called()


async def test_an_unreadable_io_box_refuses_the_retrieve_too() -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_clear_before_extend="enforce"))
    robot._io.read_settled_weight = AsyncMock(side_effect=TimeoutError("scale silent"))

    with pytest.raises(IOBoxUnreadableError, match="could not be read") as raised:
        await robot.io_place(AxisCoordinate(x=10, y=20, s=0))

    assert fault_code(raised.value) == "io_box_unreadable"
    assert "extend_io" not in steps


async def test_shadow_mode_reads_the_io_box_alongside_the_extend_and_never_refuses(caplog) -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_clear_before_extend="shadow"), weight_grams=120.0)

    with caplog.at_level(logging.WARNING, logger="test_io_box_invariants"):
        await robot.io_place(AxisCoordinate(x=10, y=20, s=0))

    assert "extend_io" in steps
    assert any(r.getMessage() == "io_box_not_clear_would_trip" for r in caplog.records)


async def test_a_shadow_check_still_waiting_for_the_scale_never_delays_the_extend() -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_clear_before_extend="shadow"))

    async def never_settles(_timeout: float) -> None:
        await asyncio.Event().wait()

    robot._io.read_settled_weight = never_settles

    await asyncio.wait_for(robot.io_place(AxisCoordinate(x=10, y=20, s=0)), timeout=1.0)

    assert "extend_io" in steps


async def test_a_store_that_leaves_the_item_in_the_io_box_stops_before_the_door_closes() -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_outcome="enforce"), weight_grams=120.0)

    with pytest.raises(MotionInvariantError) as raised:
        await robot.io_pick(AxisCoordinate(x=10, y=20, s=0))

    assert raised.value.code == IO_BOX_UNEXPECTED_CHANGE_CODE
    assert raised.value.axes == ()
    assert "close_door" not in steps


async def test_a_failed_scale_zero_after_the_pick_never_fails_the_store() -> None:
    # The item is already on the tray: failing here would leave it stored but not recorded.
    robot, steps = _robot(invariants=MotionInvariants())
    robot._io.zero_scale_if_empty = AsyncMock(side_effect=RuntimeError("scale bus down"))

    await robot.io_pick(AxisCoordinate(x=10, y=20, s=0))

    robot._io.zero_scale_if_empty.assert_awaited_once()
    assert steps[-2:] == ["place", "clear_alarms"]


@pytest.mark.parametrize("readings", [[65.0, 64.0, 40.0], [None] * 5])
async def test_a_door_that_leaves_its_open_position_while_the_tool_is_in_the_box_trips(readings) -> None:
    robot, _ = _robot(invariants=MotionInvariants(io_door_position="enforce"))
    watch = robot._held_door_watch()

    for position_mm in readings:
        watch(position_mm)

    trip = robot._tool._trip_latch.check()
    assert isinstance(trip, MotionInvariantError)
    assert trip.code == IO_BOX_UNEXPECTED_CHANGE_CODE


async def test_parked_axes_that_moved_during_the_transfer_trip_and_lose_their_position() -> None:
    def axis(*positions: float) -> SimpleNamespace:
        return SimpleNamespace(
            _is_homed=True,
            get_position=AsyncMock(side_effect=list(positions)),
            invalidate_position=Mock(),
        )

    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_io_box_invariants")
    tool._trip_latch = TripLatch()
    tool.motion_invariants = MotionInvariants(position_continuity="enforce")
    tool._phase_provider = lambda: "io_place.y_axis_transfer"
    tool._mx = axis(40.0, 40.1)
    tool._ms = axis(180.0, 171.0)  # dragged back by a snagged tray
    tool._mg = axis(60.0, 60.0)
    tool._mr = None
    tool._my = SimpleNamespace(move_to_position=AsyncMock(), _status=None)

    with pytest.raises(MotionInvariantError) as raised:
        await tool.io_box_y_transfer(700.0, reason="io_place y-axis transfer", y_bounds=(458.0, 700.0))

    assert raised.value.code == AXIS_MOVED_UNEXPECTEDLY_CODE
    assert raised.value.axes == ("stage",)
    tool._ms.invalidate_position.assert_called_once()
    tool._mx.invalidate_position.assert_not_called()


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
async def test_a_failed_parked_axis_read_never_stops_shadow_and_names_the_motor_when_enforcing(mode: str) -> None:
    stage = SimpleNamespace(
        _is_homed=True,
        get_position=AsyncMock(side_effect=[180.0, MotorError("motor 3: garbage position read")]),
        invalidate_position=Mock(),
    )
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_io_box_invariants")
    tool._trip_latch = TripLatch()
    tool.motion_invariants = MotionInvariants(position_continuity=mode)
    tool._phase_provider = lambda: "io_place.y_axis_transfer"
    tool._mx = None
    tool._ms = stage
    tool._mg = None
    tool._mr = None
    tool._my = SimpleNamespace(move_to_position=AsyncMock(), _status=None)

    transfer = tool.io_box_y_transfer(700.0, reason="io_place y-axis transfer", y_bounds=(458.0, 700.0))
    if mode == "shadow":
        await transfer
        assert tool._trip_latch.check() is None
        tool._my.move_to_position.assert_awaited_once_with(700.0)
    else:
        with pytest.raises(MovementError, match="motor 3") as raised:
            await transfer
        assert isinstance(raised.value.__cause__, MotorError)
        tool._my.move_to_position.assert_awaited_once_with(700.0)


async def test_dequeue_refuses_a_retrieve_it_cannot_weigh_where_the_io_box_check_enforces() -> None:
    robot = SimpleNamespace(
        _tool=SimpleNamespace(motion_invariants=MotionInvariants(io_box_clear_before_extend="enforce")),
        get_scale_data=AsyncMock(side_effect=TimeoutError("scale silent")),
        scale_manager=SimpleNamespace(enabled=True),
    )
    RobotWorker._instance = None
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    try:
        operation = QueuedOperation(
            command=RetrieveItemCommand(location={"side": "front_module", "shelf_idx": 0, "cell_idx": 0}),
            timestamp=datetime.now(timezone.utc),
            admission_generation=0,
            command_id=None,
        )
        assert await worker._io_box_refusal_before_retrieve(operation) == (
            "scale_unreadable",
            "Could not read the scale. Check its cable.",
        )
        robot._tool.motion_invariants = MotionInvariants(io_box_clear_before_extend="shadow")
        assert await worker._io_box_refusal_before_retrieve(operation) is None

        robot._tool.motion_invariants = MotionInvariants(io_box_clear_before_extend="enforce")
        robot.scale_manager = DisabledScaleManager()
        assert await worker._io_box_refusal_before_retrieve(operation) is None
    finally:
        RobotWorker._instance = None


@pytest.mark.parametrize("no_scale", [True, False])
async def test_a_retrieve_never_fails_its_outcome_check_where_the_box_cannot_be_read(no_scale: bool) -> None:
    robot, steps = _robot(invariants=MotionInvariants(io_box_clear_before_extend="enforce", io_box_outcome="enforce"))
    if no_scale:
        robot._io.read_settled_weight = AsyncMock(return_value=(None, 0.0))
    else:
        robot._io.door.safety_guard_bypassed = True

    await robot.io_place(AxisCoordinate(x=10, y=20, s=0))

    assert "extend_io" in steps
