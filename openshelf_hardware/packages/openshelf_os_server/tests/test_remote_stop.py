"""Remote stop: a supervisor away from the machine must be able to stop all motion through the
e-stop path (never the command queue), over HTTP and the WebSocket, and the stop must clear with a normal reset home."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from uvicorn.protocols.utils import ClientDisconnected

from hardware.curtain import MotionSafetyInterlock
from openshelf_os.robot.commands import HomeCommand, StoreItemCommand
from openshelf_os.robot.status import RobotCommandSuccessful
from openshelf_os.robot.worker import REMOTE_STOP_MESSAGE, RobotWorker
from openshelf_os_server.core import remote_stop as remote_stop_module
from openshelf_os_server.main import app


class _Motor:
	def __init__(self, safety: MotionSafetyInterlock) -> None:
		self._safety = safety
		self._motor_id = 1
		self._simulated_fault = False
		self.home_started = asyncio.Event()
		self.homed = False

	async def get_position(self) -> float:
		return 50.0

	async def clear_alarm(self) -> None:
		return None

	async def home(self) -> None:
		self.home_started.set()
		# The drive polls the interlock each supervision pass and parks once a stop blocks it.
		while self._safety.blocked is False:
			await asyncio.sleep(0.001)
		await self._safety.wait_clear()
		self.homed = True


class _Robot:
	def __init__(self) -> None:
		self._motion_safety = MotionSafetyInterlock()
		self._motors = {"x_axis": _Motor(self._motion_safety)}
		self._tool = MagicMock()
		self._tool.retract_held_fingers = AsyncMock()
		self._fridge = None

	def _get_motor_by_name(self, name: str):
		return self._motors.get(name)

	def get_motor_names(self) -> dict[str, list[str]]:
		return {"io": [], "tool": ["x_axis"]}

	def block_motion_for_safety(self) -> None:
		self._motion_safety.block()

	def release_motion_safety(self) -> None:
		self._motion_safety.unblock()

	def get_curtain_state(self) -> bool:
		return False

	async def refresh_door_state(self) -> bool:
		return False

	def get_cabinet_door_state(self) -> dict[str, bool]:
		return {"open": False}

	def get_operation_context(self) -> None:
		return None

	async def read_tray_held(self) -> bool:
		return False

	def clear_operation_context(self) -> None:
		return None

	async def get_status(self) -> None:
		return None


def _settings() -> MagicMock:
	settings = MagicMock()
	settings.robot.enabled = True
	return settings


async def _parked_motion(safety: MotionSafetyInterlock, cancelled: asyncio.Event) -> None:
	try:
		while True:
			await safety.wait_clear()
			await asyncio.sleep(0.001)
	except asyncio.CancelledError:
		cancelled.set()
		raise


async def _run_command(worker: RobotWorker, command, cancelled: asyncio.Event) -> None:
	operation = worker._snapshot_command(command, admission_generation=worker._interruption_generation)
	worker._queued_commands.append(operation)
	worker._current_command = command
	worker._current_operation = operation
	worker._current_task = asyncio.create_task(_parked_motion(worker._robot._motion_safety, cancelled))
	await asyncio.sleep(0)


async def _failures(events: asyncio.Queue, count: int) -> dict[str, dict]:
	failures: dict[str, dict] = {}
	while len(failures) < count:
		event = json.loads(await asyncio.wait_for(events.get(), timeout=2))
		if event.get("message") == "failed":
			failures[event["request_id"]] = event
	return failures


def _store(request_id: str) -> StoreItemCommand:
	return StoreItemCommand(
		request_id=request_id,
		item={"barcode": f"88{request_id}", "location": {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}},
	)


@pytest.fixture
def worker():
	RobotWorker._instance = None
	instance = RobotWorker(_Robot())
	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", AsyncMock(return_value=instance)), \
		patch.object(remote_stop_module, "get_settings", return_value=_settings()), \
		patch.object(remote_stop_module, "get_robot_worker", AsyncMock(return_value=instance)):
		yield instance
	RobotWorker._instance = None


@pytest.mark.anyio
async def test_remote_stop_route_cancels_the_running_command_and_the_queue(
	client: AsyncClient, worker: RobotWorker
) -> None:
	safety = worker._robot._motion_safety
	events = await worker.subscribe_events()
	running_cancelled = asyncio.Event()
	await _run_command(worker, _store("running"), running_cancelled)
	await worker.enqueue_command(_store("queued"))

	response = await client.post("/api/robot/remote-stop")

	assert response.status_code == 200, response.json()
	assert response.json()["code"] == "remote_stop"
	assert response.json()["already_stopped"] is False
	assert safety.blocked is True
	failures = await _failures(events, 2)
	assert running_cancelled.is_set()
	for request_id in ("running", "queued"):
		assert failures[request_id]["code"] == "command_interrupted"
		assert failures[request_id]["error"] == REMOTE_STOP_MESSAGE
	assert worker._current_task is None
	assert worker._command_queue.empty()
	status = json.loads(await worker.get_status_snapshot(force_refresh=True))
	assert status["is_emergency_stopped"] is True
	assert status["is_emergency_stop_active"] is False
	assert status["emergency_stop_code"] == "remote_stop"
	assert status["needs_home"] is True
	# Only the reset may move the robot now.
	refused = await client.post("/api/robot/commands", json={"command": "idle"})
	assert refused.status_code == 409
	assert refused.json()["detail"]["code"] == "home_required"


@pytest.mark.anyio
async def test_a_repeat_remote_stop_stops_the_reset_home_and_a_finished_home_clears_it(worker: RobotWorker) -> None:
	safety = worker._robot._motion_safety
	assert await worker.remote_stop("Remote stop pressed (a)") is False
	await asyncio.sleep(0.05)  # the first stop's cleanup finishes before the reset is admitted

	# The reset home runs with the stop flag still set and the interlock released for it.
	home_cancelled = asyncio.Event()
	safety.unblock()
	await _run_command(worker, HomeCommand(), home_cancelled)
	assert await worker.remote_stop("Remote stop pressed (b)") is True
	await asyncio.wait_for(home_cancelled.wait(), timeout=1)
	assert safety.blocked is True
	assert worker._emergency_stop_reason == "Remote stop pressed (a)"

	# No physical button to release: a successful home clears the remote stop.
	async def successful_home():
		return RobotCommandSuccessful(command="home")

	task = asyncio.create_task(successful_home())
	await task
	await worker._publish_completed_command_result(task, HomeCommand())
	assert worker._is_emergency_stopped is False
	assert worker._emergency_stop_code is None
	assert safety.blocked is False


class _Socket:
	"""Drives the app's websocket route in the test's own event loop."""

	def __init__(self, query: str = "", headers: dict[str, str] | None = None) -> None:
		self.inbox: asyncio.Queue = asyncio.Queue()
		self.outbox: asyncio.Queue = asyncio.Queue()
		scope = {
			"type": "websocket",
			"asgi": {"version": "3.0"},
			"scheme": "ws",
			"http_version": "1.1",
			"path": remote_stop_module.WS_ENDPOINT,
			"raw_path": remote_stop_module.WS_ENDPOINT.encode(),
			"root_path": "",
			"query_string": query.encode(),
			"headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
			"server": ("test", 80),
			"client": ("127.0.0.1", 5555),
			"subprotocols": [],
		}
		self.inbox.put_nowait({"type": "websocket.connect"})
		self.task = asyncio.create_task(app(scope, self.inbox.get, self._deliver))

	async def _deliver(self, message: dict) -> None:
		await self.outbox.put(message)

	async def receive(self) -> dict:
		while True:
			message = await asyncio.wait_for(self.outbox.get(), timeout=2)
			if message["type"] == "websocket.send":
				return json.loads(message["text"])
			if message["type"] == "websocket.close":
				return {"type": "closed", "code": message.get("code")}

	async def expect(self, kind: str) -> dict:
		while True:
			message = await self.receive()
			if message["type"] == kind:
				return message

	async def send(self, payload: dict) -> None:
		await self.inbox.put({"type": "websocket.receive", "text": json.dumps(payload)})

	async def disconnect(self, code: int) -> None:
		await self.inbox.put({"type": "websocket.disconnect", "code": code})
		await asyncio.wait_for(self.task, timeout=2)


class _HungUpSocket(_Socket):
	"""A _Socket whose peer hung up right after the handshake. uvicorn has marked the
	connection lost by then, so it answers every later send with ClientDisconnected, which
	starlette re-raises towards the endpoint as WebSocketDisconnect(code=1006)."""

	async def _deliver(self, message: dict) -> None:
		if message["type"] in {"websocket.send", "websocket.close"}:
			raise ClientDisconnected()
		await self.outbox.put(message)


@pytest.mark.anyio
async def test_an_unauthenticated_socket_is_refused_with_4401(seeded_db) -> None:
	"""A socket that is still there does get the refusal."""
	socket = _Socket(query="token=expired-token")
	assert await socket.expect("closed") == {"type": "closed", "code": 4401}
	await asyncio.wait_for(socket.task, timeout=2)


@pytest.mark.anyio
async def test_a_hangup_while_the_socket_is_refused_is_not_an_error(seeded_db) -> None:
	"""OPENSHELF-API-DY: the kiosk closed the tab while the 4401 close was being written.
	The refusal never reaches anyone, so the disconnect ends the handler instead of
	escaping it as an unhandled error."""
	socket = _HungUpSocket(query="token=expired-token")
	await asyncio.wait_for(socket.task, timeout=2)
	assert (await socket.outbox.get())["type"] == "websocket.accept"
	assert socket.outbox.empty()


@pytest.mark.anyio
async def test_a_hangup_while_the_permission_refusal_is_written_is_not_an_error(seeded_db) -> None:
	"""The 4403 close is written the same way, so it must swallow the same hangup."""
	viewer = SimpleNamespace(id=1, email="viewer-remote-stop@opshelf.com", role=SimpleNamespace(permissions=[]))
	with patch("openshelf_os_server.routers.robot.get_websocket_user", AsyncMock(return_value=viewer)):
		socket = _HungUpSocket(headers={"Authorization": "Bearer signed-but-not-robot-control"})
		await asyncio.wait_for(socket.task, timeout=2)
	assert (await socket.outbox.get())["type"] == "websocket.accept"
	assert socket.outbox.empty()

@pytest.mark.anyio
async def test_websocket_stop_aborts_manual_motion_and_is_audited(
	client: AsyncClient, auth_headers: dict[str, str], worker: RobotWorker
) -> None:
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation
	from openshelf_os_server.database.models import AuditLog
	from openshelf_os_server.database.session import AsyncSessionLocal

	motor = worker._robot._motors["x_axis"]
	socket = _Socket(headers=auth_headers)
	await socket.expect("ready")
	home = asyncio.create_task(client.post("/api/robot/debug/motors/x_axis/home"))
	await asyncio.wait_for(motor.home_started.wait(), timeout=1)

	await socket.send({"type": "stop"})
	reply = await socket.expect("stopped")

	assert reply["code"] == "remote_stop"
	assert worker._robot._motion_safety.blocked is True
	manual = await asyncio.wait_for(home, timeout=1)
	assert manual.status_code == 409
	assert manual.json()["detail"]["code"] == "remote_stop"
	assert motor.homed is False
	assert get_manual_motion_operation() is None
	assert worker._emergency_stop_reason == "Remote stop pressed (admin@opshelf.com)"
	await socket.disconnect(1000)
	await asyncio.gather(*remote_stop_module._background_tasks)
	async with AsyncSessionLocal() as db:
		rows = (await db.execute(select(AuditLog).where(AuditLog.endpoint == remote_stop_module.WS_ENDPOINT))).scalars().all()
	assert any(row.request_body == {"type": "stop"} and row.response_status == 200 for row in rows)


@pytest.mark.anyio
async def test_a_dropped_socket_leaves_the_robot_running(
	seeded_db, auth_headers: dict[str, str], worker: RobotWorker
) -> None:
	socket = _Socket(headers=auth_headers)
	await socket.expect("ready")
	await socket.send({"type": "heartbeat", "seq": 7})
	assert (await socket.expect("heartbeat"))["seq"] == 7

	await socket.disconnect(1006)
	await asyncio.gather(*remote_stop_module._background_tasks)

	assert worker._is_emergency_stopped is False
	assert worker._robot._motion_safety.blocked is False


@pytest.mark.anyio
async def test_websocket_refuses_a_user_without_robot_control(seeded_db, worker: RobotWorker) -> None:
	from openshelf_os_server.core.auth import AuthService
	from openshelf_os_server.database.models import Role, User
	from openshelf_os_server.database.session import AsyncSessionLocal
	from openshelf_os_server.settings import get_settings

	async with AsyncSessionLocal() as db:
		role = (await db.execute(select(Role).where(Role.name == "viewer"))).scalar_one()
		user = User(email="viewer-remote-stop@opshelf.com", first_name="V", last_name="R", pin_hash="x", role_id=role.id, is_active=True)
		db.add(user)
		await db.commit()
		await db.refresh(user)
		user_id = user.id
	settings = get_settings()
	token = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm).create_access_token(
		user_id=user_id, email="viewer-remote-stop@opshelf.com", role="viewer", permissions=["storage:read"],
		access_level=None, expires_minutes=5,
	)
	try:
		socket = _Socket(query=f"token={token}")
		closed = await socket.expect("closed")
		assert closed["code"] == 4403
		assert worker._is_emergency_stopped is False
	finally:
		async with AsyncSessionLocal() as db:
			await db.delete(await db.get(User, user_id))
			await db.commit()


@pytest.mark.anyio
async def test_remote_stop_ends_a_laser_calibration_run_without_the_abort_home(worker: RobotWorker) -> None:
	"""The run holds the motion lock with e-stop aborts off (its abort homes); the stop must end it
	without that home, which would park on the blocked interlock and hold the lock the reset needs."""
	from openshelf_os_server.core.laser_auto_calibration import LaserAutoCalibrationManager
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation

	manager = LaserAutoCalibrationManager()
	worker._robot.stop_motion = AsyncMock()
	scan_started = asyncio.Event()
	home = AsyncMock()

	async def scan(*_args) -> None:
		scan_started.set()
		await _parked_motion(worker._robot._motion_safety, asyncio.Event())

	with patch.object(manager, "_validate_requested_scope_config"), \
		patch.object(manager, "_run_requested_scope", scan), \
		patch.object(manager, "_home_after_abort", home):
		await manager.ensure_session_started(worker)
		await asyncio.wait_for(scan_started.wait(), timeout=1)
		await worker.remote_stop("Remote stop pressed (a)")
		await asyncio.wait_for(manager._task, timeout=1)

	home.assert_not_awaited()
	worker._robot.stop_motion.assert_awaited()
	assert manager._snapshot.state == "failed"
	assert get_manual_motion_operation() is None
	assert worker._emergency_stop_listeners == set()


@pytest.mark.anyio
async def test_mock_mode_fails_the_simulated_commands_and_latches_nothing(seeded_db) -> None:
	from openshelf_os.operating_mode import OperatingMode
	from openshelf_os_server.core.mock_robot import MockRobotRuntime
	from openshelf_os_server.database.models import MockRobotCommand
	from openshelf_os_server.database.session import AsyncSessionLocal

	runtime = MockRobotRuntime(execution_seconds=30.0)
	await runtime.start()
	try:
		running, _ = await runtime.enqueue({"command": "move_to", "x": 1.0, "y": 2.0}, request_id=None, correlation_id=None)
		queued, _ = await runtime.enqueue({"command": "move_to", "x": 3.0, "y": 4.0}, request_id=None, correlation_id=None)
		for _ in range(100):
			if (await runtime.get_command(running.command_id)).status == "running":
				break
			await asyncio.sleep(0.01)
		with patch.object(remote_stop_module, "get_operating_mode", return_value=OperatingMode.mock), \
			patch("openshelf_os_server.core.mock_robot.get_mock_robot_runtime", return_value=runtime):
			result = await remote_stop_module.trigger_remote_stop("Remote stop pressed (a)", source="http")
		assert result["mode"] == "mock"
		for _ in range(100):
			if (await runtime.get_command(running.command_id)).status == "failed":
				break
			await asyncio.sleep(0.01)
		for command_id in (running.command_id, queued.command_id):
			row = await runtime.get_command(command_id)
			assert row.status == "failed"
			assert row.result["error"] == REMOTE_STOP_MESSAGE
		assert json.loads(await runtime.status_payload())["needs_home"] is False
	finally:
		await runtime.stop()
		async with AsyncSessionLocal() as db:
			for row in (await db.execute(select(MockRobotCommand))).scalars().all():
				await db.delete(row)
			await db.commit()
