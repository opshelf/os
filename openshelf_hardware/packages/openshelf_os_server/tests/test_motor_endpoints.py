import asyncio
import logging
import pytest
from types import SimpleNamespace
from httpx import AsyncClient
from unittest.mock import patch, MagicMock, AsyncMock

from openshelf_os.exceptions import MotorError
from openshelf_os.fridge import FridgeSafetyError
from openshelf_os.iobox.door import IODoor
from openshelf_os.iobox.iobox import IOBox


def _mock_settings():
	mock = MagicMock()
	mock.robot.enabled = True
	return mock


def _mock_motor(position: float = 100.0):
	motor = AsyncMock()
	motor.get_position = AsyncMock(return_value=position)
	motor.move_to_position = AsyncMock()
	motor.clear_alarm = AsyncMock()
	motor.home = AsyncMock()
	return motor


def _mock_worker(motors: dict[str, AsyncMock] | None = None):
	worker = AsyncMock()
	worker.get_motor_names = MagicMock(return_value={
		"io": ["door"],
		"tool": ["x_axis", "y_axis", "z_axis", "stage", "rotate"],
	})
	worker.clear_needs_home_axes = MagicMock()
	worker.needs_home = MagicMock(return_value=False)
	worker.needs_reset = MagicMock(return_value=False)
	worker.needs_home_axes = MagicMock(return_value=[])
	worker.needs_home_reason = MagicMock(return_value=None)
	worker.clear_needs_home = MagicMock()
	worker.clear_crash_state = MagicMock()
	worker.get_status_snapshot = AsyncMock(return_value={})
	worker.refresh_tray_on_tool = AsyncMock(return_value=False)
	worker._current_command = None
	worker._is_crashed = False
	worker._crash_reason = None

	if motors is None:
		motors = {
			"door": _mock_motor(50.0),
			"x_axis": _mock_motor(100.0),
			"y_axis": _mock_motor(200.0),
			"z_axis": _mock_motor(150.0),
			"stage": _mock_motor(75.0),
			"rotate": _mock_motor(0.0),
		}

	robot = MagicMock()
	robot._get_motor_by_name = MagicMock(side_effect=lambda name: motors.get(name))
	robot._tool = MagicMock()
	robot._tool.ensure_safe_rotation_stage_extension = AsyncMock()
	robot._tool.ensure_safe_rotation_x_position = AsyncMock(return_value=None)
	robot._tool.restore_safe_rotation_x_position = AsyncMock()
	robot._tool.is_rotation_at_position = AsyncMock(return_value=False)
	robot._tool.rotate_to_home_orientation = AsyncMock()
	robot._tool.is_fully_retracted = AsyncMock(return_value=True)
	robot._tool.retract_held_fingers = AsyncMock()
	robot._fridge = None
	worker._robot = robot

	return worker


@pytest.mark.anyio
async def test_probe_motors_all_responsive(client: AsyncClient) -> None:
	mock_worker = _mock_worker()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/probe")

	assert response.status_code == 200
	data = response.json()
	assert "results" in data
	results = {r["motor_name"]: r for r in data["results"]}

	assert results["door"]["responsive"] is True
	assert results["door"]["position_mm"] == pytest.approx(50.0)
	assert results["x_axis"]["responsive"] is True
	assert results["x_axis"]["position_mm"] == pytest.approx(100.0)
	assert results["y_axis"]["responsive"] is True
	assert results["y_axis"]["position_mm"] == pytest.approx(200.0)


@pytest.mark.anyio
async def test_probe_motors_with_failure(client: AsyncClient) -> None:
	failing_motor = AsyncMock()
	failing_motor.get_position = AsyncMock(side_effect=Exception("communication error"))

	motors = {
		"door": failing_motor,
		"x_axis": _mock_motor(100.0),
		"y_axis": _mock_motor(200.0),
		"z_axis": _mock_motor(150.0),
		"stage": _mock_motor(75.0),
		"rotate": _mock_motor(0.0),
	}
	mock_worker = _mock_worker(motors)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/probe")

	assert response.status_code == 200
	data = response.json()
	results = {r["motor_name"]: r for r in data["results"]}

	assert results["door"]["responsive"] is False
	assert results["door"]["error"] == "communication error"
	assert results["x_axis"]["responsive"] is True


@pytest.mark.anyio
async def test_probe_motors_robot_disabled(client: AsyncClient) -> None:
	mock_settings = MagicMock()
	mock_settings.robot.enabled = False

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=mock_settings):
		response = await client.post("/api/robot/debug/motors/probe")

	assert response.status_code == 503


@pytest.mark.anyio
async def test_move_motor_success(client: AsyncClient) -> None:
	mock_worker = _mock_worker()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post(
				"/api/robot/debug/motors/x_axis/move",
				json={"position_mm": 250.5},
			)

	assert response.status_code == 200
	data = response.json()
	assert data["success"] is True
	assert data["motor"] == "x_axis"
	assert data["position_mm"] == pytest.approx(250.5)


@pytest.mark.anyio
async def test_move_fridge_door_delegates_tool_preparation_to_fridge(client: AsyncClient) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.move_door_to = AsyncMock()
	mock_worker._robot._tool.is_fully_retracted.return_value = False

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post(
				"/api/robot/debug/motors/fridge_door/move",
				json={"position_mm": 150.0},
			)

	assert response.status_code == 200
	fridge_door.move_to_position.assert_not_awaited()
	mock_worker._robot._fridge.move_door_to.assert_awaited_once_with(150.0)
	mock_worker._robot._tool.is_fully_retracted.assert_not_awaited()


@pytest.mark.anyio
async def test_move_fridge_door_uses_fridge_abstraction(client: AsyncClient) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.move_door_to = AsyncMock()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post(
				"/api/robot/debug/motors/fridge_door/move",
				json={"position_mm": 150.0},
			)

	assert response.status_code == 200
	mock_worker._robot._fridge.move_door_to.assert_awaited_once_with(150.0)
	fridge_door.move_to_position.assert_not_awaited()


@pytest.mark.anyio
async def test_move_fridge_door_safety_rejection_is_non_fault_conflict(client: AsyncClient) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.move_door_to = AsyncMock(
		side_effect=FridgeSafetyError("Tool must be fully retracted before moving fridge door")
	)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post(
				"/api/robot/debug/motors/fridge_door/move",
				json={"position_mm": 150.0},
			)

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "tool_not_retracted"
	fridge_door.move_to_position.assert_not_awaited()


@pytest.mark.anyio
async def test_move_motor_conflict_while_move_running(client: AsyncClient) -> None:
	started = asyncio.Event()
	finish = asyncio.Event()

	async def did_move(_position: float) -> None:
		started.set()
		await finish.wait()

	motor = _mock_motor(100.0)
	motor.move_to_position = AsyncMock(side_effect=did_move)
	motors = {
		"door": _mock_motor(50.0),
		"x_axis": motor,
		"y_axis": _mock_motor(200.0),
		"z_axis": _mock_motor(150.0),
		"stage": _mock_motor(75.0),
		"rotate": _mock_motor(0.0),
	}
	mock_worker = _mock_worker(motors)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			first = asyncio.create_task(client.post(
				"/api/robot/debug/motors/x_axis/move",
				json={"position_mm": 250.5},
			))
			await started.wait()
			second = await client.post(
				"/api/robot/debug/motors/y_axis/move",
				json={"position_mm": 125.0},
			)
			finish.set()
			first_response = await first

	assert first_response.status_code == 200
	assert second.status_code == 409
	assert second.json()["detail"]["code"] == "movement_in_progress"


@pytest.mark.anyio
async def test_robot_command_conflicts_while_manual_move_running(
	client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
	"""lb4a-9 2026-11-30: kiosk resets were refused for 17 minutes by a parked debug home that never
	logged. The in-flight motion and every refusal naming its holder must reach the log."""
	caplog.set_level(logging.INFO, logger="openshelf_os_server.core.manual_motion")
	started = asyncio.Event()
	finish = asyncio.Event()

	async def did_move(_position: float) -> None:
		started.set()
		await finish.wait()

	motor = _mock_motor(100.0)
	motor.move_to_position = AsyncMock(side_effect=did_move)
	motors = {
		"door": _mock_motor(50.0),
		"x_axis": motor,
		"y_axis": _mock_motor(200.0),
		"z_axis": _mock_motor(150.0),
		"stage": _mock_motor(75.0),
		"rotate": _mock_motor(0.0),
	}
	mock_worker = _mock_worker(motors)
	mock_worker.enqueue_command = AsyncMock()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			move_task = asyncio.create_task(client.post(
				"/api/robot/debug/motors/x_axis/move",
				json={"position_mm": 250.5},
			))
			await started.wait()
			in_flight = [r for r in caplog.records if getattr(r, "operation", None) == "motor_move:x_axis"]
			command_response = await client.post(
				"/api/robot/commands",
				json={"command": "home"},
			)
			finish.set()
			move_response = await move_task

	assert move_response.status_code == 200
	assert command_response.status_code == 409
	assert command_response.json()["detail"]["code"] == "movement_in_progress"
	mock_worker.enqueue_command.assert_not_awaited()
	assert len(in_flight) == 1
	[refusal] = [r for r in caplog.records if hasattr(r, "holder_operation")]
	assert refusal.levelno == logging.WARNING
	assert (refusal.requested_operation, refusal.holder_operation) == ("robot_command_enqueue", "motor_move:x_axis")
	assert refusal.held_s >= 0


@pytest.mark.anyio
async def test_move_motor_admitted_while_tray_on_tool(client: AsyncClient) -> None:
	"""An engineer has to be able to drive a held tray back to its cell by hand."""
	mock_worker = _mock_worker()
	mock_worker._tray_on_tool = True
	mock_worker.refresh_tray_on_tool = AsyncMock(return_value=True)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/x_axis/move", json={"position_mm": 250.5})

	assert response.status_code == 200
	mock_worker._robot._get_motor_by_name("x_axis").move_to_position.assert_awaited_once()


@pytest.mark.anyio
async def test_x_motion_guard_refusal_is_a_409_not_a_retry_503(client: AsyncClient) -> None:
	"""A rotated tool refuses X motion; telling the engineer to retry would repeat the refusal."""
	from openshelf_os.exceptions import RotationClearanceError

	refusal = RotationClearanceError("Tool is rotated to 20.00 deg; rotate it to the front or back position before moving X")
	motor = _mock_motor(100.0)
	motor.move_to_position = AsyncMock(side_effect=refusal)
	motor.home = AsyncMock(side_effect=refusal)
	mock_worker = _mock_worker({"x_axis": motor})

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			move = await client.post("/api/robot/debug/motors/x_axis/move", json={"position_mm": 10.0})
			home = await client.post("/api/robot/debug/motors/x_axis/home")

	for response in (move, home):
		assert response.status_code == 409
		assert response.json()["detail"]["code"] == "rotation_tool_not_clear"


@pytest.mark.anyio
async def test_rotate_move_trusts_an_unhomed_x_reading(client: AsyncClient) -> None:
	"""lb4a-4: after an X crash the engineer must be able to straighten the tool from the dev UI."""
	mock_worker = _mock_worker()
	mock_worker._robot._tool._mx._is_homed = False

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/rotate/move", json={"position_mm": 182.0})

	assert response.status_code == 200
	tool = mock_worker._robot._tool
	tool.ensure_safe_rotation_x_position.assert_awaited_once_with(allow_unhomed_x=True)
	tool.ensure_safe_rotation_stage_extension.assert_awaited_once_with(allow_unhomed_x=True)
	mock_worker._robot._get_motor_by_name("rotate").move_to_position.assert_awaited_once_with(182.0)


@pytest.mark.anyio
async def test_rotate_move_with_unhomed_x_outside_the_window_says_where_to_jog_x(client: AsyncClient) -> None:
	from openshelf_os.config.motor_models import RotateLoc, XRotation
	from openshelf_os.exceptions import RotationClearanceError

	mock_worker = _mock_worker()
	tool = mock_worker._robot._tool
	tool._mx._is_homed = False
	tool._mx.get_position = AsyncMock(return_value=120.0)
	tool._x_rotation = MagicMock(return_value=XRotation(lower_lim_mm=0.0, lim_mm=950.0, offset_mm=200.0))
	tool._rotate_loc = MagicMock(return_value=RotateLoc.NEITHER)
	tool.ensure_safe_rotation_x_position = AsyncMock(
		side_effect=RotationClearanceError("Unsafe tool clearance for rotation: unhomed x_axis=120.000mm is outside the rotation window 200.0-750.0mm")
	)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/rotate/move", json={"position_mm": 182.0})

	assert response.status_code == 409
	detail = response.json()["detail"]
	assert detail["code"] == "rotation_x_window"
	assert "between 200 and 750 mm" in detail["message"]
	mock_worker._robot._get_motor_by_name("rotate").move_to_position.assert_not_awaited()


@pytest.mark.anyio
async def test_home_fridge_door_uses_home_and_close_sequence(client: AsyncClient) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.home_door = AsyncMock()
	mock_worker._robot._tool.is_fully_retracted.return_value = False

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/fridge_door/home")

	assert response.status_code == 200
	mock_worker._robot._fridge.home_door.assert_awaited_once()
	fridge_door.home.assert_not_awaited()
	mock_worker._robot._tool.is_fully_retracted.assert_not_awaited()
	mock_worker.clear_needs_home_axes.assert_called_once_with(["fridge_door"])


@pytest.mark.anyio
async def test_debug_home_of_a_tool_axis_clears_the_trip_latch_before_the_motor_homes(
	client: AsyncClient,
) -> None:
	"""The route homes the motor directly, so it must answer a latched trip itself, as Tool.home does;
	otherwise the next jog hits the stale latch and re-marks the axis needing a Home. Doors have no latch."""
	x_axis = _mock_motor(100.0)
	door = _mock_motor(50.0)
	mock_worker = _mock_worker({"x_axis": x_axis, "door": door})
	order = MagicMock()
	order.home = AsyncMock()
	mock_worker._robot._tool.clear_motion_trip = order.clear_motion_trip
	x_axis.home = order.home

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/x_axis/home")
			assert response.status_code == 200
			assert [c[0] for c in order.mock_calls] == ["clear_motion_trip", "home"]

			order.reset_mock()
			response = await client.post("/api/robot/debug/motors/door/home")

	assert response.status_code == 200
	order.clear_motion_trip.assert_not_called()


@pytest.mark.anyio
async def test_debug_home_of_a_tool_axis_retracts_held_fingers_before_the_motor_homes(
	client: AsyncClient,
) -> None:
	"""Robot._home retracts fingers a safety-held activation left splayed; the direct route must too."""
	z_axis = _mock_motor(150.0)
	mock_worker = _mock_worker({"z_axis": z_axis})
	order = MagicMock()
	order.retract_held_fingers = AsyncMock()
	order.home = AsyncMock()
	mock_worker._robot._tool.retract_held_fingers = order.retract_held_fingers
	z_axis.home = order.home

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/z_axis/home")

	assert response.status_code == 200
	assert [c[0] for c in order.mock_calls] == ["retract_held_fingers", "home"]


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["home", "move"])
async def test_debug_door_motor_home_and_move_refuse_an_extended_tool(
	client: AsyncClient, action: str
) -> None:
	"""The per-motor routes drive the door motor directly, past IOBox.open/close/home; the door
	motor's own guard refuses with 409 before the drive moves, and nothing is marked needing home."""
	driven = MagicMock()
	guards: list = []
	door = _mock_motor(50.0)
	door.set_motion_guard = MagicMock(side_effect=guards.append)

	async def guarded_home(**_kwargs):
		await guards[-1](None)
		driven.home()

	async def guarded_move(target_mm, **_kwargs):
		await guards[-1](target_mm)
		driven.move(target_mm)

	door.home = AsyncMock(side_effect=guarded_home)
	door.move_to_position = AsyncMock(side_effect=guarded_move)
	iobox = IOBox.__new__(IOBox)
	iobox._door = IODoor(door, SimpleNamespace(), curtain_blocked=lambda: False, on_fault=lambda: None)
	iobox.door.set_tool_clearance_check(AsyncMock(return_value=([], ["stage=120.000mm exceeds 5.000mm"])))
	mock_worker = _mock_worker({"door": door})
	mock_worker.set_needs_home = MagicMock()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			if action == "home":
				response = await client.post("/api/robot/debug/motors/door/home")
			else:
				response = await client.post(
					"/api/robot/debug/motors/door/move", json={"position_mm": 10.0}
				)

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "io_door_tool_not_retracted"
	assert guards and driven.mock_calls == []
	mock_worker.set_needs_home.assert_not_called()
	mock_worker.clear_needs_home_axes.assert_not_called()


@pytest.mark.anyio
async def test_home_fridge_door_center_failure_marks_only_fridge_door_needing_home(
	client: AsyncClient,
) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker.set_needs_home = MagicMock()
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.home_door = AsyncMock(
		side_effect=MotorError("Failed to home fridge door: center move failed")
	)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/fridge_door/home")

	assert response.status_code == 503
	assert response.json()["detail"]["code"] == "motor_home_failed"
	mock_worker.set_needs_home.assert_called_once_with(
		"Motor home failed: Failed to home fridge door: center move failed",
		axes=["fridge_door"],
	)
	mock_worker.get_status_snapshot.assert_awaited_once_with(force_refresh=True)
	mock_worker.clear_needs_home_axes.assert_not_called()


@pytest.mark.anyio
async def test_home_fridge_door_safety_rejection_is_non_fault_conflict(
	client: AsyncClient,
) -> None:
	fridge_door = _mock_motor(100.0)
	mock_worker = _mock_worker({"fridge_door": fridge_door})
	mock_worker.set_needs_home = MagicMock()
	mock_worker._robot._fridge = MagicMock()
	mock_worker._robot._fridge.home_door = AsyncMock(
		side_effect=FridgeSafetyError(
			"Tool must be fully retracted before moving fridge door"
		)
	)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()):
		with patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
			response = await client.post("/api/robot/debug/motors/fridge_door/home")

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "tool_not_retracted"
	mock_worker.set_needs_home.assert_not_called()
	mock_worker.clear_needs_home_axes.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
	("mode", "descent_peak_current", "expected_status"),
	[("production", 30, 403), ("development", 61, 400)],
)
async def test_y_descent_trial_refuses_production_and_currents_above_ip_before_motion(
	client: AsyncClient, mode: str, descent_peak_current: int, expected_status: int
) -> None:
	from types import SimpleNamespace
	from openshelf_os.operating_mode import OperatingMode

	y_axis = _mock_motor(200.0)
	y_axis._params = SimpleNamespace(Ip=60, lim=1165.0, lower_lim=0.0, mpr=40.0, ppr=10000)
	y_axis.is_homed = MagicMock(return_value=True)
	mock_worker = _mock_worker({"y_axis": y_axis})

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker), \
		patch("openshelf_os_server.routers.robot.get_operating_mode", return_value=OperatingMode(mode)):
		response = await client.post(
			"/api/robot/debug/motors/y_axis/descent-trial",
			json={"start_mm": 600.0, "end_mm": 300.0, "descent_peak_current": descent_peak_current},
		)

	assert response.status_code == expected_status
	y_axis.move_to_position.assert_not_awaited()
	y_axis.trial_drive_settings.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("pause_at_mm", [300.0, 250.0, 600.0])
async def test_y_descent_trial_refuses_a_pause_outside_the_descent_before_motion(
	client: AsyncClient, pause_at_mm: float
) -> None:
	from types import SimpleNamespace
	from openshelf_os.operating_mode import OperatingMode

	y_axis = _mock_motor(200.0)
	y_axis._params = SimpleNamespace(Ip=60, lim=1165.0, lower_lim=0.0, mpr=40.0, ppr=10000)
	y_axis.is_homed = MagicMock(return_value=True)
	mock_worker = _mock_worker({"y_axis": y_axis})

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker), \
		patch("openshelf_os_server.routers.robot.get_operating_mode", return_value=OperatingMode("development")):
		response = await client.post(
			"/api/robot/debug/motors/y_axis/descent-trial",
			json={"start_mm": 600.0, "end_mm": 300.0, "descent_peak_current": 30, "pause_at_mm": pause_at_mm},
		)

	assert response.status_code == 400
	y_axis.move_to_position.assert_not_awaited()
	y_axis.trial_drive_settings.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("rpm", "expected_status"), [(151, 400), (1500, 400)])
async def test_y_descent_trial_refuses_a_speed_above_the_configured_rpm_before_motion(
	client: AsyncClient, rpm: int, expected_status: int
) -> None:
	from types import SimpleNamespace
	from openshelf_os.operating_mode import OperatingMode

	y_axis = _mock_motor(200.0)
	y_axis._params = SimpleNamespace(Ip=60, rpm=150, lim=1165.0, lower_lim=0.0, mpr=40.0, ppr=10000)
	y_axis.is_homed = MagicMock(return_value=True)
	mock_worker = _mock_worker({"y_axis": y_axis})

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker), \
		patch("openshelf_os_server.routers.robot.get_operating_mode", return_value=OperatingMode("development")):
		response = await client.post(
			"/api/robot/debug/motors/y_axis/descent-trial",
			json={"start_mm": 600.0, "end_mm": 300.0, "descent_peak_current": 30, "rpm": rpm},
		)

	assert response.status_code == expected_status
	y_axis.move_to_position.assert_not_awaited()
	y_axis.trial_drive_settings.assert_not_called()


class _InterlockMotor:
	def __init__(self, motor_id: int, safety) -> None:
		self._safety = safety
		self._motor_id = motor_id
		self._simulated_fault = False
		self.homed = False

	async def get_position(self) -> float:
		return 50.0

	async def clear_alarm(self) -> None:
		return None

	async def move_to_position(self, _position_mm: float) -> None:
		await self._safety.wait_clear()

	async def home(self) -> None:
		await self._safety.wait_clear()
		self.homed = True

class _InterlockRobot:
	def __init__(self, safety) -> None:
		self._motion_safety = safety
		self._motors = {"x_axis": _InterlockMotor(1, safety)}
		self._tool = MagicMock()
		self._tool.retract_held_fingers = AsyncMock()
		self._fridge = None
		self.curtain_blocked = False
		self.io_door_open = False
		self.cabinet_doors: dict[str, bool] = {"open": False}

	def _get_motor_by_name(self, name: str):
		return self._motors.get(name)

	def get_motor_names(self) -> dict[str, list[str]]:
		return {"io": [], "tool": ["x_axis"]}

	def block_motion_for_safety(self) -> None:
		self._motion_safety.block()

	def release_motion_safety(self) -> None:
		self._motion_safety.unblock()

	def get_curtain_state(self) -> bool:
		return self.curtain_blocked

	async def refresh_door_state(self) -> bool:
		return self.io_door_open

	def get_cabinet_door_state(self) -> dict[str, bool]:
		return self.cabinet_doors

	def get_operation_context(self) -> None:
		return None

	async def read_tray_held(self) -> bool:
		return False

	async def release_gripper(self) -> None:
		self.released = True

	async def get_status(self) -> None:
		return None


@pytest.mark.anyio
async def test_crashed_blocked_interlock_rejects_move_immediately_and_allows_recovery_home(
	client: AsyncClient,
) -> None:
	"""Opening and acknowledging cabinet doors while crashed leaves _motion_safety blocked.
	Manual move must fail immediately instead of hanging in wait_clear() under _motion_lock,
	while manual home must evaluate safety, run recovery, and refuse when a guard is active."""
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import RobotWorker
	from openshelf_os_server.core.manual_motion import (
		ensure_robot_available_for_manual_motion,
		get_manual_motion_operation,
	)

	safety = MotionSafetyInterlock()
	robot = _InterlockRobot(safety)
	RobotWorker._instance = None
	worker = RobotWorker(robot)
	try:
		worker.set_needs_home("Motor 1 faulted", axes=["x_axis"])
		worker.set_crash_state("Motor 1 faulted")
		# Cabinet door opened and acknowledged while crashed: worker safety flags clear,
		# but the interlock stays engaged until recovery.
		robot.cabinet_doors = {"open": True}
		await worker._evaluate_safety_guard()
		robot.cabinet_doors = {"open": False}
		assert (await worker.acknowledge_safety_guard())["accepted"] is True
		assert worker._safety_motion_blocked is False
		assert safety.blocked is True

		with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
			patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker):
			move = await asyncio.wait_for(
				client.post("/api/robot/debug/motors/x_axis/move", json={"position_mm": 120.0}),
				timeout=1.0,
			)
			assert move.status_code == 409
			assert move.json()["detail"]["code"] == "robot_crashed"
			assert get_manual_motion_operation() is None

			probe = await asyncio.wait_for(client.post("/api/robot/debug/motors/probe"), timeout=1.0)
			assert probe.status_code == 200
			assert probe.json()["busy"] is False

			# Light curtain active with IO door open must still refuse recovery home immediately.
			robot.curtain_blocked = True
			robot.io_door_open = True
			blocked_home = await asyncio.wait_for(
				client.post("/api/robot/debug/motors/x_axis/home"),
				timeout=1.0,
			)
			assert blocked_home.status_code == 409
			assert safety.blocked is True
			assert robot._motors["x_axis"].homed is False
			# Config save / restart (allow_safety_interruption=True) must still be permitted
			# while crashed, under a safety interruption, and with _motion_safety blocked.
			ensure_robot_available_for_manual_motion(worker, allow_safety_interruption=True)

			robot.curtain_blocked = False
			robot.io_door_open = False
			assert (await worker.acknowledge_safety_guard())["accepted"] is True

			# E-stop active must refuse recovery home immediately.
			worker._is_estop_active = True
			estop_home = await asyncio.wait_for(
				client.post("/api/robot/debug/motors/x_axis/home"),
				timeout=1.0,
			)
			assert estop_home.status_code == 409
			assert estop_home.json()["detail"]["code"] == "emergency_stop"
			assert safety.blocked is True
			ensure_robot_available_for_manual_motion(worker, allow_safety_interruption=True)

			worker._is_estop_active = False
			home = await asyncio.wait_for(
				client.post("/api/robot/debug/motors/x_axis/home"),
				timeout=1.0,
			)
			assert home.status_code == 200
			assert robot._motors["x_axis"].homed is True
			assert worker._is_crashed is False
			assert safety.blocked is False
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_crash_refuses_manual_motion_unless_confirmed_and_keeps_recovery_reachable(
	client: AsyncClient,
) -> None:
	"""A crash does not block the interlock, so before it refused nothing: debug moves ran on a
	robot the code no longer trusts. Now they need the operator's confirmation, while release and
	home stay open; a confirmed move that faults leaves its axis needing a home."""
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import RobotWorker

	safety = MotionSafetyInterlock()
	robot = _InterlockRobot(safety)
	RobotWorker._instance = None
	worker = RobotWorker(robot)
	try:
		worker.set_crash_state("Movement failed for motor 1 (status=FAULT)")
		assert safety.blocked is False

		with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
			patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker):
			refused = await client.post("/api/robot/debug/motors/x_axis/move", json={"position_mm": 120.0})
			assert refused.status_code == 409
			assert refused.json()["detail"]["code"] == "robot_crashed"

			confirmed = await client.post(
				"/api/robot/debug/motors/x_axis/move", json={"position_mm": 120.0, "allow_crashed": True}
			)
			assert confirmed.status_code == 200

			robot._motors["x_axis"].move_to_position = AsyncMock(
				side_effect=MotorError("Movement failed for motor 1 (status=FAULT)")
			)
			faulted = await client.post(
				"/api/robot/debug/motors/x_axis/move", json={"position_mm": 130.0, "allow_crashed": True}
			)
			assert faulted.status_code == 503
			assert worker.needs_home_axes() == ["x_axis"]

			released = await client.post("/api/robot/gripper?state=release")
			assert released.status_code == 200
			assert robot.released is True

			home = await client.post("/api/robot/debug/motors/x_axis/home")
			assert home.status_code == 200
			assert worker._is_crashed is False
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_latched_trip_refusal_is_a_409_that_keeps_the_crash_code_and_needs_home(
	client: AsyncClient,
) -> None:
	"""After a carry trip the latch refuses every tool-axis move before writing. That refusal moved
	nothing: it must not erase the grip crash code (Recover) by marking the axis needing a Home."""
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.exceptions import GripVerificationError
	from openshelf_os.robot.worker import RobotWorker

	robot = _InterlockRobot(MotionSafetyInterlock())
	RobotWorker._instance = None
	worker = RobotWorker(robot)
	try:
		worker.set_crash_state("No grip in motion", code="grip_dropped")
		robot._motors["x_axis"].move_to_position = AsyncMock(
			side_effect=GripVerificationError("No grip in motion", failure_code="grip_dropped")
		)

		with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
			patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker):
			response = await client.post(
				"/api/robot/debug/motors/x_axis/move", json={"position_mm": 120.0, "allow_crashed": True}
			)

		assert response.status_code == 409
		assert response.json()["detail"]["code"] == "grip_dropped"
		assert worker._crash_code == "grip_dropped"
		assert worker._is_crashed is True
		assert worker.needs_home_axes() == []
		assert worker.needs_home() is False
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_move_faulted_motor_returns_error_immediately_even_at_current_position(
	client: AsyncClient,
) -> None:
	from types import SimpleNamespace
	from hardware.motor import Motor

	controller = MagicMock()
	controller.write_single_register = AsyncMock()
	controller.read_holding_registers = AsyncMock()
	controller.read_holding_register_block = AsyncMock()

	def _real_faulted_motor(motor_id: int, name: str, pos: float) -> Motor:
		params = SimpleNamespace(
			motor_id=motor_id,
			motor_name=name,
			lim=300.0,
			lower_lim=0.0,
			home_rpm=100,
			ret_rpm=200,
			rpm=300,
			accel=100,
			Ip=10,
			dr=0,
			mpr=80.0,
			phys_at_zero=0.0,
			phys_at_max=300.0,
			ppr=10000,
		)
		motor = Motor(controller, params)
		motor._cur_pos = pos
		motor.set_fault()
		return motor

	x_axis = _real_faulted_motor(1, "x_axis", 100.0)
	rotate = _real_faulted_motor(5, "rotate", 180.0)
	mock_worker = _mock_worker({"x_axis": x_axis, "rotate": rotate})
	mock_worker._robot._tool.is_rotation_at_position = AsyncMock(return_value=True)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=mock_worker):
		x_response = await client.post(
			"/api/robot/debug/motors/x_axis/move",
			json={"position_mm": 100.0},
		)
		rotate_response = await client.post(
			"/api/robot/debug/motors/rotate/move",
			json={"position_mm": 180.0},
		)

	assert x_response.status_code == 503
	assert x_response.json()["detail"]["code"] == "motor_fault"
	assert rotate_response.status_code == 503
	assert rotate_response.json()["detail"]["code"] == "motor_fault"
	mock_worker._robot._tool.is_rotation_at_position.assert_not_awaited()
	controller.write_single_register.assert_not_awaited()


@pytest.mark.anyio
async def test_estop_during_manual_home_aborts_it_and_frees_the_reset(client: AsyncClient) -> None:
	"""lb4a-9 2026-11-30: an e-stop during a debug home parked it on the interlock while it held the
	manual-motion lock, and only a reset home may release the interlock, so every reset got 409."""
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import PHYSICAL_ESTOP_REASON, RobotWorker
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation

	safety = MotionSafetyInterlock()
	robot = _InterlockRobot(safety)
	motor = robot._motors["x_axis"]
	home_started = asyncio.Event()

	async def did_home() -> None:
		home_started.set()
		# Stand-in for the seek: the drive polls the interlock and parks once the e-stop blocks it.
		while safety.blocked is False:
			await asyncio.sleep(0.001)
		await safety.wait_clear()
		motor.homed = True

	motor.home = did_home
	RobotWorker._instance = None
	worker = RobotWorker(robot)
	enqueue = AsyncMock()
	try:
		with patch("openshelf_os_server.routers.robot.get_settings", return_value=_mock_settings()), \
			patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker), \
			patch("openshelf_os_server.routers.robot.enqueue_persisted", enqueue):
			home_task = asyncio.create_task(client.post("/api/robot/debug/motors/x_axis/home"))
			await asyncio.wait_for(home_started.wait(), timeout=1.0)

			worker._is_estop_active = True
			await worker.emergency_stop(PHYSICAL_ESTOP_REASON)

			home = await asyncio.wait_for(home_task, timeout=1.0)
			assert home.status_code == 409
			assert home.json()["detail"]["code"] == "emergency_stop"
			assert motor.homed is False
			assert get_manual_motion_operation() is None
			assert safety.blocked is True
			assert worker._emergency_stop_listeners == set()

			# Button released: the kiosk reset must reach the queue.
			worker._is_estop_active = False
			reset = await asyncio.wait_for(
				client.post("/api/robot/commands", json={"command": "home"}),
				timeout=1.0,
			)
			assert reset.status_code == 200, reset.json()
			enqueue.assert_awaited_once()
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
@pytest.mark.parametrize(
	("kwargs", "registers"),
	[
		({}, True),
		({"allow_doors_interruption": True}, False),
		({"allow_motion_interlock": True}, False),
		({"abort_on_emergency_stop": False}, False),
	],
)
async def test_manual_motion_guard_abort_listener_scope(kwargs: dict, registers: bool) -> None:
	"""Stop-dialog recovery actions, non-motion actions and self-cancelling runners keep running on an
	e-stop; every other manual motion is aborted so it cannot hold the reset's lock."""
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import RobotWorker
	from openshelf_os_server.core.manual_motion import manual_motion_guard

	RobotWorker._instance = None
	worker = RobotWorker(_InterlockRobot(MotionSafetyInterlock()))
	try:
		async with manual_motion_guard("scope_check", worker=worker, **kwargs):
			assert len(worker._emergency_stop_listeners) == (1 if registers else 0)
		assert worker._emergency_stop_listeners == set()
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_estop_during_the_gripper_read_aborts_the_guard_before_the_body_runs() -> None:
	"""An e-stop landing in the pre-body gripper read fires no later: the poll loop does not re-fire
	while the button stays pressed, so the body would park on the interlock holding the lock."""
	import fastapi
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import PHYSICAL_ESTOP_REASON, RobotWorker
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation, manual_motion_guard

	robot = _InterlockRobot(MotionSafetyInterlock())
	read_started = asyncio.Event()

	async def read_tray_held() -> bool:
		read_started.set()
		await asyncio.Event().wait()
		return False

	robot.read_tray_held = read_tray_held
	RobotWorker._instance = None
	worker = RobotWorker(robot)
	body_ran = False

	async def run_guard() -> None:
		nonlocal body_ran
		async with manual_motion_guard("calibration_move", worker=worker):
			body_ran = True

	try:
		guard_task = asyncio.create_task(run_guard())
		await asyncio.wait_for(read_started.wait(), timeout=1.0)
		assert len(worker._emergency_stop_listeners) == 1

		worker._is_estop_active = True
		await worker.emergency_stop(PHYSICAL_ESTOP_REASON)

		with pytest.raises(fastapi.HTTPException) as raised:
			await asyncio.wait_for(guard_task, timeout=1.0)
		assert raised.value.status_code == 409
		assert raised.value.detail["code"] == "emergency_stop"
		# The HTTP handler logs only a chained cause, e.g. a motor fault chained onto the cancellation.
		assert isinstance(raised.value.__cause__, asyncio.CancelledError)
		assert body_ran is False
		assert get_manual_motion_operation() is None
		assert worker._emergency_stop_listeners == set()
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_a_repeated_estop_trigger_while_the_aborted_request_unwinds_still_answers_409() -> None:
	"""The worker's poll re-fires an e-stop after any inactive read. A second cancel while the motor's
	stop is still unwinding would leave cancelling() at 2 and surface a bare CancelledError (HTTP 500)."""
	import fastapi
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import PHYSICAL_ESTOP_REASON, RobotWorker
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation, manual_motion_guard

	RobotWorker._instance = None
	worker = RobotWorker(_InterlockRobot(MotionSafetyInterlock()))
	parked = asyncio.Event()
	unwinding = asyncio.Event()
	finish_unwind = asyncio.Event()
	did_unwind = False

	async def run_guard() -> None:
		nonlocal did_unwind
		async with manual_motion_guard("calibration_move", worker=worker):
			try:
				parked.set()
				await asyncio.Event().wait()
			except asyncio.CancelledError:
				unwinding.set()
				await finish_unwind.wait()  # a second cancel would interrupt here
				did_unwind = True
				raise

	try:
		guard_task = asyncio.create_task(run_guard())
		await asyncio.wait_for(parked.wait(), timeout=1.0)

		worker._is_estop_active = True
		await worker.emergency_stop(PHYSICAL_ESTOP_REASON)
		await asyncio.wait_for(unwinding.wait(), timeout=1.0)
		await worker.emergency_stop(PHYSICAL_ESTOP_REASON)
		assert guard_task.cancelling() == 1
		finish_unwind.set()

		with pytest.raises(fastapi.HTTPException) as raised:
			await asyncio.wait_for(guard_task, timeout=1.0)
		assert raised.value.status_code == 409
		assert raised.value.detail["code"] == "emergency_stop"
		assert did_unwind is True
		assert get_manual_motion_operation() is None
		assert worker._emergency_stop_listeners == set()
	finally:
		RobotWorker._instance = None


@pytest.mark.anyio
async def test_a_new_estop_after_the_first_aborted_request_aborts_the_next_request_too() -> None:
	"""The once-only suppression is per request: a later e-stop on a new guarded motion still aborts it."""
	import fastapi
	from hardware.curtain import MotionSafetyInterlock
	from openshelf_os.robot.worker import PHYSICAL_ESTOP_REASON, RobotWorker
	from openshelf_os_server.core.manual_motion import get_manual_motion_operation, manual_motion_guard

	safety = MotionSafetyInterlock()
	RobotWorker._instance = None
	worker = RobotWorker(_InterlockRobot(safety))
	parked = asyncio.Event()

	async def run_guard() -> None:
		async with manual_motion_guard("calibration_move", worker=worker):
			parked.set()
			await asyncio.Event().wait()

	try:
		for _ in range(2):
			parked.clear()
			guard_task = asyncio.create_task(run_guard())
			await asyncio.wait_for(parked.wait(), timeout=1.0)

			worker._is_estop_active = True
			await worker.emergency_stop(PHYSICAL_ESTOP_REASON)
			with pytest.raises(fastapi.HTTPException) as raised:
				await asyncio.wait_for(guard_task, timeout=1.0)
			assert raised.value.status_code == 409
			assert raised.value.detail["code"] == "emergency_stop"
			assert get_manual_motion_operation() is None

			# Button released and the robot recovered: the next manual motion is admitted again.
			worker._is_estop_active = False
			worker.clear_emergency_stop_state()
			worker.clear_needs_home()
			safety.unblock()
	finally:
		RobotWorker._instance = None
