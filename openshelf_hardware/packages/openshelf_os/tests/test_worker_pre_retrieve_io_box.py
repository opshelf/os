"""A queued retrieval must not deliver into an IO box an earlier command already filled."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from hardware.scale.scale_configs import ScaleRawRegisters, ScaleReading, ScaleStatusFlags
from openshelf_os.config.models import MotionInvariants
from openshelf_os.robot.commands import RetrieveItemCommand, ReturnTrayCommand, StoreItemCommand
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import QueuedRetrieveIoBoxWait, RobotWorker

LOCATION = {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}


class ScaleRobot:
	# The worker only asks whether the machine has a scale; the weight comes from get_scale_data.
	scale_manager = SimpleNamespace(enabled=True, holds_tray=False)

	def __init__(self, weight: float, *, fails: bool = False) -> None:
		self.weight = weight
		self.fails = fails
		self.stable = True
		self.handled_commands: list[object] = []

	def block_motion_for_safety(self) -> None:
		pass

	def release_motion_safety(self) -> None:
		pass

	async def get_status(self) -> None:
		return None

	async def get_scale_data(self) -> ScaleReading:
		if self.fails is True:
			raise RuntimeError("scale offline")
		return ScaleReading(
			weight=self.weight,
			decimal_position=0,
			status=ScaleStatusFlags(stable=self.stable, zero=False, overload=False, valid=True, raw=0x11),
			raw_registers=ScaleRawRegisters(weight_hi=0, weight_lo=0, decimals=0, status=0x11),
		)

	async def handle_command(self, command: object) -> RobotCommandSuccessful:
		self.handled_commands.append(command)
		return RobotCommandSuccessful(command=command.command, barcode="880000000001")


# Short enough that a box nobody empties fails the retrieve inside the event wait below.
SHORT_WAIT = QueuedRetrieveIoBoxWait(timeout_s=0.3, poll_s=0.05)


def _worker(robot: ScaleRobot, *, bypassed: bool = False) -> RobotWorker:
	"""A worker on `robot` with the short IO-box wait."""
	RobotWorker._instance = None
	worker = RobotWorker(robot)  # type: ignore[arg-type]
	worker._safety_guard_bypassed = bypassed
	worker._io_box_wait = SHORT_WAIT
	return worker


async def _run_one(robot: ScaleRobot, command: object, *, bypassed: bool = False) -> dict:
	"""Queue `command`, run the worker loop, and return the retrieve's first result event."""
	worker = _worker(robot, bypassed=bypassed)
	events = await worker.subscribe_events()
	await worker.enqueue_command(command, command_id="00000000-0000-4000-8000-000000000001")
	worker._running = True
	task = asyncio.create_task(worker.process_commands())
	try:
		while True:
			event = json.loads(await asyncio.wait_for(events.get(), timeout=2))
			if event.get("command") == command.command and event.get("message") in {"failed", "success"}:
				return event
	finally:
		worker._running = False
		task.cancel()
		with pytest.raises(asyncio.CancelledError):
			await task
		RobotWorker._instance = None


@pytest.mark.asyncio
async def test_occupied_io_box_fails_the_retrieve_without_motion() -> None:
	robot = ScaleRobot(weight=350.0)

	event = await _run_one(robot, RetrieveItemCommand(barcode="880000000001", location=LOCATION))

	assert event["message"] == "failed"
	assert event["code"] == "io_box_occupied"
	assert event["barcode"] == "880000000001"
	assert robot.handled_commands == []


@pytest.mark.asyncio
async def test_an_unreadable_io_box_fails_the_retrieve_as_a_scale_fault_where_the_check_enforces() -> None:
	robot = ScaleRobot(weight=None, fails=True)
	robot._tool = SimpleNamespace(motion_invariants=MotionInvariants(io_box_clear_before_extend="enforce"))

	event = await _run_one(robot, RetrieveItemCommand(barcode="880000000001", location=LOCATION))

	assert event["message"] == "failed"
	assert event["code"] == "scale_unreadable"
	assert robot.handled_commands == []


def _retrieve_results(events: asyncio.Queue) -> list[dict]:
	"""Drain `events` and return the retrieve result events among them."""
	results = []
	while events.empty() is False:
		event = json.loads(events.get_nowait())
		if event.get("command") == "retrieve_item":
			results.append(event)
	return results


async def _start_loop(worker: RobotWorker) -> asyncio.Task:
	"""Run the worker's command loop in the background."""
	worker._running = True
	return asyncio.create_task(worker.process_commands())


async def _stop_loop(worker: RobotWorker, task: asyncio.Task) -> None:
	"""Stop the command loop started by _start_loop."""
	worker._running = False
	task.cancel()
	with pytest.raises(asyncio.CancelledError):
		await task
	RobotWorker._instance = None


@pytest.mark.asyncio
async def test_a_queued_retrieve_waits_for_the_box_to_empty_and_never_moves_before() -> None:
	robot = ScaleRobot(weight=350.0)
	worker = _worker(robot)
	worker._io_box_wait = QueuedRetrieveIoBoxWait(timeout_s=10.0, poll_s=0.05)
	events = await worker.subscribe_events()
	await worker.enqueue_command(
		RetrieveItemCommand(barcode="880000000001", location=LOCATION),
		command_id="00000000-0000-4000-8000-000000000001",
	)
	task = await _start_loop(worker)
	try:
		await asyncio.sleep(0.5)
		# The previous item is still in the box: the retrieve waits, unrefused and unstarted.
		assert robot.handled_commands == []
		assert _retrieve_results(events) == []

		robot.weight = 0.0
		while robot.handled_commands == []:
			await asyncio.sleep(0.05)
	finally:
		await _stop_loop(worker, task)


@pytest.mark.asyncio
async def test_a_retrieve_cleared_while_it_waits_never_starts() -> None:
	robot = ScaleRobot(weight=350.0)
	worker = _worker(robot)
	worker._io_box_wait = QueuedRetrieveIoBoxWait(timeout_s=10.0, poll_s=0.05)
	events = await worker.subscribe_events()
	await worker.enqueue_command(
		RetrieveItemCommand(barcode="880000000001", location=LOCATION),
		command_id="00000000-0000-4000-8000-000000000001",
	)
	task = await _start_loop(worker)
	try:
		await asyncio.sleep(0.3)
		await worker.clear_commands()
		robot.weight = 0.0
		await asyncio.sleep(0.5)

		assert robot.handled_commands == []
		assert [event["message"] for event in _retrieve_results(events)] == ["failed"]
	finally:
		await _stop_loop(worker, task)


@pytest.mark.asyncio
async def test_a_failed_or_unsettled_read_never_releases_a_waiting_retrieve() -> None:
	robot = ScaleRobot(weight=350.0)
	worker = _worker(robot)
	worker._io_box_wait = QueuedRetrieveIoBoxWait(timeout_s=10.0, poll_s=0.05)
	await worker.enqueue_command(
		RetrieveItemCommand(barcode="880000000001", location=LOCATION),
		command_id="00000000-0000-4000-8000-000000000001",
	)
	task = await _start_loop(worker)
	try:
		await asyncio.sleep(0.3)
		# lb4a-9 runs the pre-extend check in shadow, where an unread box lets a fresh retrieve go.
		robot.fails = True
		await asyncio.sleep(0.4)
		assert robot.handled_commands == []

		robot.fails = False
		robot.weight = 0.0
		robot.stable = False
		await asyncio.sleep(0.4)
		assert robot.handled_commands == []

		robot.stable = True
		while robot.handled_commands == []:
			await asyncio.sleep(0.05)
	finally:
		await _stop_loop(worker, task)


@pytest.mark.asyncio
async def test_a_retrieve_behind_a_delivered_tray_is_refused_at_once_so_the_tray_return_never_stalls() -> None:
	# The robot, not the operator, empties a box holding a whole tray, with a ReturnTrayCommand
	# that would queue behind a waiting retrieve: waiting would stall the queue for the whole wait.
	robot = ScaleRobot(weight=900.0)
	robot.scale_manager = SimpleNamespace(enabled=True, holds_tray=True)
	worker = _worker(robot)
	worker._io_box_wait = QueuedRetrieveIoBoxWait(timeout_s=10.0, poll_s=0.05)
	events = await worker.subscribe_events()
	await worker.enqueue_command(
		RetrieveItemCommand(barcode="880000000001", location=LOCATION),
		command_id="00000000-0000-4000-8000-000000000001",
	)
	task = await _start_loop(worker)
	try:
		await asyncio.sleep(0.5)
		assert [event["code"] for event in _retrieve_results(events)] == ["io_box_occupied"]
		assert robot.handled_commands == []
	finally:
		await _stop_loop(worker, task)


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "is_refused"), [(StoreItemCommand, True), (ReturnTrayCommand, False)])
async def test_a_tray_left_in_the_io_box_lets_the_robot_collect_it_but_bring_no_second_one(command, is_refused) -> None:
	robot = ScaleRobot(weight=900.0)
	robot.scale_manager = SimpleNamespace(enabled=True, holds_tray=True)

	event = await _run_one(robot, command(item={"barcode": "880000000001"}))

	assert (event.get("code") == "io_box_holds_tray") is is_refused
	assert (robot.handled_commands == []) is is_refused
