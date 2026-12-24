"""Manual Y motion respects the tool clearance guard: refused by default, bounded or confirmed where intended."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from openshelf_os.exceptions import YAxisClearanceError
from openshelf_os.operating_mode import OperatingMode
from openshelf_os.robot.worker import RobotWorker
from openshelf_os.tool import Tool
from openshelf_os_server.routers import calibration
from openshelf_os_server.routers.robot import _clear_matching_motor_crash_state


def _axis(position: float, *, homed: bool = True, motor_id: int = 9, lim: float = 1000.0) -> SimpleNamespace:
	axis = SimpleNamespace(_is_homed=homed, _cur_pos=position, _motor_id=motor_id, _params=SimpleNamespace(lim=lim, lower_lim=0.0, Ip=60, rpm=300))
	axis.get_position = AsyncMock(return_value=position)
	axis.move_to_position = AsyncMock()
	axis.clear_alarm = AsyncMock()
	axis.home = AsyncMock()
	axis.is_homed = MagicMock(return_value=homed)
	axis.trial_drive_settings = MagicMock()
	return axis


def _tool_with_guarded_y(
	*,
	z_mm: float,
	stage_mm: float,
	y_mm: float = 300.0,
	pickup_low: tuple[int, int] = (100, 300),
	pickup_high: tuple[int, int] = (100, 400),
	pickup_multi: tuple[int, int] = (100, 300),
) -> Tool:
	"""A real Tool clearance guard on a Y whose moves and homes run it, as hardware.Motor does."""
	tool = Tool.__new__(Tool)
	tool._logger = logging.getLogger("test_y_axis_clearance_endpoints")
	tool._params = SimpleNamespace(parameters=SimpleNamespace(
		Z_RETRACT_POSITION_MM=1.0,
		STAGE_RETRACT_POSITION_MM=3.0,
		ROTATION_Z_MAX_EXTENSION_MM=5.0,
		ROTATION_STAGE_MAX_EXTENSION_MM=5.0,
		Z_EXTENSION_PLACE=160.0,
		Z_MOVE_RPM=800,
		Z_MOVE_ACCEL=1200,
		STAGE_NUDGE=0.0,
		PICKUP_POSITION_L=pickup_low,
		PICKUP_POSITION_H=pickup_high,
		PICKUP_POSITION_MULTI_ITEM=pickup_multi,
	))
	tool._mx = _axis(100.0)
	tool._mg = _axis(z_mm, motor_id=3, lim=180.0)
	tool._ms = _axis(stage_mm, motor_id=4, lim=180.0)
	y = _axis(y_mm, motor_id=2, lim=1165.0)

	async def guarded_move(position_mm: float, **_: object) -> None:
		await tool.assert_y_axis_clearance(position_mm)

	async def guarded_home(**_: object) -> None:
		await tool.assert_y_axis_clearance(None)

	y.move_to_position = AsyncMock(side_effect=guarded_move)
	y.home = AsyncMock(side_effect=guarded_home)
	tool._my = y
	tool.retract_held_fingers = AsyncMock()
	return tool


def _worker(tool: Tool) -> MagicMock:
	worker = AsyncMock()
	worker.clear_needs_home_axes = MagicMock()
	worker.needs_home = MagicMock(return_value=False)
	worker.needs_reset = MagicMock(return_value=False)
	worker.needs_home_axes = MagicMock(return_value=[])
	worker.needs_home_reason = MagicMock(return_value=None)
	worker.set_needs_home = MagicMock()
	worker.get_status_snapshot = AsyncMock(return_value={})
	worker.refresh_tray_on_tool = AsyncMock(return_value=False)
	worker._current_command = None
	worker._is_crashed = False
	motors = {"y_axis": tool._my, "z_axis": tool._mg, "stage": tool._ms, "x_axis": tool._mx}
	robot = MagicMock()
	robot._get_motor_by_name = MagicMock(side_effect=lambda name: motors.get(name))
	robot._tool = tool
	robot._fridge = None
	worker._robot = robot
	return worker


def _settings() -> MagicMock:
	settings = MagicMock()
	settings.robot.enabled = True
	return settings


@pytest.mark.anyio
async def test_debug_y_move_and_home_refuse_an_extended_stage_unless_the_developer_confirms(client: AsyncClient) -> None:
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=120.0)
	worker = _worker(tool)

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker):
		refused_move = await client.post("/api/robot/debug/motors/y_axis/move", json={"position_mm": 600.0})
		refused_home = await client.post("/api/robot/debug/motors/y_axis/home")
		confirmed_move = await client.post(
			"/api/robot/debug/motors/y_axis/move", json={"position_mm": 600.0, "allow_extended_tool": True}
		)
		confirmed_home = await client.post("/api/robot/debug/motors/y_axis/home?allow_extended_tool=true")

	for response in (refused_move, refused_home):
		assert response.status_code == 409
		assert response.json()["detail"]["code"] == "y_axis_tool_not_retracted"
	assert confirmed_move.status_code == 200
	assert confirmed_home.status_code == 200
	# The override is scoped to the request: the guard refuses again afterwards.
	with pytest.raises(Exception, match="stage=120"):
		await tool.assert_y_axis_clearance(600.0)


@pytest.mark.anyio
async def test_descent_trial_never_runs_with_the_tool_extended(client: AsyncClient) -> None:
	tool = _tool_with_guarded_y(z_mm=160.0, stage_mm=3.0)
	worker = _worker(tool)
	trial = AsyncMock()

	with patch("openshelf_os_server.routers.robot.get_settings", return_value=_settings()), \
		patch("openshelf_os_server.routers.robot.get_robot_worker", return_value=worker), \
		patch("openshelf_os_server.routers.robot.get_operating_mode", return_value=OperatingMode.development), \
		patch("openshelf_os_server.routers.robot.run_descent_trial", trial):
		response = await client.post(
			"/api/robot/debug/motors/y_axis/descent-trial",
			json={"start_mm": 600.0, "end_mm": 300.0, "descent_peak_current": 30},
		)

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "y_axis_tool_not_retracted"
	trial.assert_not_awaited()
	worker.set_needs_home.assert_not_called()


def test_single_motor_home_clears_the_crash_but_keeps_another_axis_owed() -> None:
	robot = SimpleNamespace(release_motion_safety=lambda: None)
	RobotWorker._instance = None
	worker = RobotWorker(robot)  # type: ignore[arg-type]
	try:
		worker.set_crash_state("Movement failed for motor 2")
		worker.set_needs_home("Movement failed for motor 2", axes=["y_axis", "z_axis"])

		_clear_matching_motor_crash_state(worker, "y_axis", SimpleNamespace(_motor_id=2))

		assert worker._is_crashed is False
		assert worker.needs_home_axes() == ["z_axis"]
	finally:
		RobotWorker._instance = None


def _calibration_worker(tool: Tool, *, needs_home: bool = False) -> SimpleNamespace:
	return SimpleNamespace(
		_robot=SimpleNamespace(
			_tool=tool,
			_grid=MagicMock(),
			_io=SimpleNamespace(door=SimpleNamespace(open=AsyncMock(), home=AsyncMock())),
			reload_parameters=MagicMock(),
		),
		needs_home=lambda: needs_home,
		needs_reset=lambda: False,
		needs_home_reason=lambda: None,
		needs_home_axes=lambda: [],
		set_needs_home=MagicMock(),
		clear_needs_home=MagicMock(),
		get_status_snapshot=AsyncMock(return_value={}),
		refresh_tray_on_tool=AsyncMock(return_value=False),
	)


@pytest.fixture
def calibration_state():
	saved = (
		calibration._current_position,
		calibration._iobox_current,
		calibration._iobox_session_position,
		calibration._iobox_retracted_y_anchor,
	)
	yield
	(
		calibration._current_position,
		calibration._iobox_current,
		calibration._iobox_session_position,
		calibration._iobox_retracted_y_anchor,
	) = saved


@pytest.mark.anyio
async def test_cell_calibration_y_jog_allows_small_steps_with_z_in_the_cell_but_not_jumps(
	client: AsyncClient, calibration_state
) -> None:
	# The encoder settles a few hundredths off the last target; the full 10 cm step still passes.
	tool = _tool_with_guarded_y(z_mm=160.0, stage_mm=3.0, y_mm=299.97)
	worker = _calibration_worker(tool)
	calibration._current_position = calibration.PositionResponse(x=100.0, y=300.0, z_offset=0.0, slide_extension=3.0)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		step = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 100.0})
		tool._my.get_position.return_value = 399.98
		jump = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 150.0})

	assert step.status_code == 200
	assert step.json()["y"] == pytest.approx(400.0)
	assert jump.status_code == 409
	assert jump.json()["detail"]["code"] == "y_jog_requires_retract"
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [400.0]


@pytest.mark.anyio
async def test_iobox_move_ends_the_cell_session_so_cell_jogs_cannot_drive_y_in_the_iobox(
	client: AsyncClient, calibration_state
) -> None:
	# The cell jog has no IO box Y window; after /iobox/move it must not move the tool at all.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=400.0)
	tool.rotate_to_position = AsyncMock()
	tool.move = AsyncMock()
	worker = _calibration_worker(tool)
	calibration._current_position = calibration.PositionResponse(x=100.0, y=300.0, z_offset=0.0, slide_extension=3.0)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=100.0, pickup_low_y=300.0, pickup_high_x=100.0, pickup_high_y=400.0,
		z_extension=50.0, stage_extension=120.0, multi_item_x=100.0, multi_item_y=300.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=120.0,
	)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()), \
		patch("openshelf_os_server.routers.calibration._retract_tool_for_move", AsyncMock()):
		moved = await client.post("/api/calibration/iobox/move", params={"position": "high"})
		tool._ms._cur_pos = 120.0
		tool._ms.get_position.return_value = 120.0
		jog = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 20.0})

	assert moved.status_code == 200
	assert calibration._current_position is None
	assert jog.status_code == 400
	assert jog.json()["detail"]["code"] == "calibration_session_required"
	tool._my.move_to_position.assert_not_awaited()


@pytest.mark.anyio
async def test_iobox_y_jog_refuses_an_extended_tool_without_an_iobox_move(
	client: AsyncClient, calibration_state
) -> None:
	# Without /iobox/move the jog target is a config default while the stage may be out in a cell.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=120.0, y_mm=300.0)
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=100.0, pickup_low_y=300.0, pickup_high_x=100.0, pickup_high_y=400.0,
		z_extension=50.0, stage_extension=120.0, multi_item_x=100.0, multi_item_y=300.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=120.0,
	)
	calibration._iobox_session_position = None

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		refused = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 1.0})
		calibration._iobox_session_position = "low"
		allowed = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 1.0})

	assert refused.status_code == 409
	assert refused.json()["detail"]["code"] == "iobox_jog_session_required"
	assert allowed.status_code == 200
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [301.0]


@pytest.mark.anyio
async def test_iobox_y_jog_with_a_retracted_tool_does_not_need_a_readable_x(
	client: AsyncClient, calibration_state
) -> None:
	# The session/X check only matters with the tool extended; a garbage X must not block a retracted jog.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=300.0)
	tool._mx.get_position = AsyncMock(side_effect=RuntimeError("garbage x reading"))
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=100.0, pickup_low_y=300.0, pickup_high_x=100.0, pickup_high_y=400.0,
		z_extension=50.0, stage_extension=120.0, multi_item_x=100.0, multi_item_y=300.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=120.0,
	)
	calibration._iobox_session_position = "low"

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		response = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 1.0})

	assert response.status_code == 200
	tool._mx.get_position.assert_not_awaited()
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [301.0]


@pytest.mark.anyio
async def test_cell_move_waits_for_an_owed_home(client: AsyncClient) -> None:
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0)
	tool.move_facing = AsyncMock()
	worker = _calibration_worker(tool, needs_home=True)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)):
		response = await client.post("/api/calibration/move", json={"side": "front_module", "shelf_idx": 0, "cell_idx": 0})

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "home_required_calibration"
	tool.move_facing.assert_not_awaited()


@pytest.mark.anyio
async def test_iobox_y_jog_caps_cumulative_extended_drift_outside_pickup_window(
	client: AsyncClient, calibration_state
) -> None:
	# Configured pickup window is 300..400 mm; extended jogs stay within [200, 500] mm.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=120.0, y_mm=400.0, pickup_low=(100, 300), pickup_high=(100, 400))
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=100.0, pickup_low_y=300.0, pickup_high_x=100.0, pickup_high_y=400.0,
		z_extension=50.0, stage_extension=120.0, multi_item_x=100.0, multi_item_y=300.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=120.0,
	)
	calibration._iobox_session_position = "high"

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		# Fine-tuning up to the +100 mm margin (500 mm) passes.
		at_margin = await client.post("/api/calibration/iobox/jog", json={"position": "high", "axis": "y", "delta": 100.0})
		tool._my.get_position.return_value = 500.0
		# Another small step (5 mm <= 100 mm) past 500 mm is blocked by the IO-box window.
		past_margin = await client.post("/api/calibration/iobox/jog", json={"position": "high", "axis": "y", "delta": 5.0})
		# Retracting lets the operator move freely beyond the window.
		tool._ms.get_position.return_value = 3.0
		retracted = await client.post("/api/calibration/iobox/jog", json={"position": "high", "axis": "y", "delta": 5.0})

	assert at_margin.status_code == 200
	assert at_margin.json()["pickup_high_y"] == pytest.approx(500.0)
	assert past_margin.status_code == 409
	assert past_margin.json()["detail"]["code"] == "y_jog_outside_iobox_window"
	assert retracted.status_code == 200
	assert retracted.json()["pickup_high_y"] == pytest.approx(505.0)
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [500.0, 505.0]


@pytest.mark.anyio
async def test_uncalibrated_iobox_y_jog_anchors_extended_steps_to_last_retracted_move(
	client: AsyncClient, calibration_state
) -> None:
	tool = _tool_with_guarded_y(
		z_mm=1.0, stage_mm=3.0, y_mm=0.0,
		pickup_low=(0, 0), pickup_high=(0, 0), pickup_multi=(0, 0),
	)
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=100.0, pickup_low_y=0.0, pickup_high_x=100.0, pickup_high_y=0.0,
		z_extension=50.0, stage_extension=120.0, multi_item_x=100.0, multi_item_y=0.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=120.0,
	)
	calibration._iobox_session_position = "low"
	calibration._iobox_retracted_y_anchor = 0.0

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		# Move retracted to the IO box height during first-time setup.
		setup_move = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 467.0})
		tool._my.get_position.return_value = 467.0
		# Extend into the IO box; fine-tuning within ±100 mm of 467 works, drift past 567 is refused.
		tool._ms.get_position.return_value = 52.0
		fine_tune = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 95.0})
		tool._my.get_position.return_value = 562.0
		drift = await client.post("/api/calibration/iobox/jog", json={"position": "low", "axis": "y", "delta": 10.0})

	assert setup_move.status_code == 200
	assert fine_tune.status_code == 200
	assert fine_tune.json()["pickup_low_y"] == pytest.approx(562.0)
	assert drift.status_code == 409
	assert drift.json()["detail"]["code"] == "y_jog_outside_iobox_window"


@pytest.mark.anyio
async def test_half_calibrated_iobox_y_jog_anchors_to_last_retracted_move_not_a_zero_low(
	client: AsyncClient, calibration_state
) -> None:
	# Pickup low still (0, 0): a [0, high] window would let extended steps drift down to the axis floor.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=52.0, y_mm=380.0, pickup_low=(0, 0), pickup_high=(100, 400))
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=0.0, pickup_low_y=0.0, pickup_high_x=100.0, pickup_high_y=380.0,
		z_extension=50.0, stage_extension=52.0, multi_item_x=0.0, multi_item_y=0.0,
		multi_item_z_extension=50.0, multi_item_stage_extension=52.0,
	)
	calibration._iobox_session_position = "high"
	calibration._iobox_retracted_y_anchor = 380.0

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		fine_tune = await client.post("/api/calibration/iobox/jog", json={"position": "high", "axis": "y", "delta": -100.0})
		tool._my.get_position.return_value = 280.0
		drift = await client.post("/api/calibration/iobox/jog", json={"position": "high", "axis": "y", "delta": -5.0})

	assert fine_tune.status_code == 200
	assert drift.status_code == 409
	assert drift.json()["detail"]["code"] == "y_jog_outside_iobox_window"
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [280.0]


@pytest.mark.anyio
async def test_cell_calibration_y_jog_scope_binds_the_hard_guard_not_an_unbounded_bypass(
	client: AsyncClient, calibration_state
) -> None:
	tool = _tool_with_guarded_y(z_mm=160.0, stage_mm=3.0, y_mm=300.0)
	worker = _calibration_worker(tool)
	calibration._current_position = calibration.PositionResponse(x=100.0, y=300.0, z_offset=0.0, slide_extension=3.0)
	guard_enforced = False

	async def move_checking_scope(position_mm: float, **_: object) -> None:
		nonlocal guard_enforced
		await tool.assert_y_axis_clearance(position_mm)
		with pytest.raises(YAxisClearanceError):
			await tool.assert_y_axis_clearance(position_mm + 150.0)
		with pytest.raises(YAxisClearanceError):
			await tool.assert_y_axis_clearance(None)
		guard_enforced = True

	tool._my.move_to_position = AsyncMock(side_effect=move_checking_scope)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		response = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 10.0})

	assert response.status_code == 200
	assert guard_enforced is True


@pytest.mark.anyio
async def test_iobox_save_rejects_inverted_or_out_of_range_pickup_y(
	client: AsyncClient, calibration_state
) -> None:
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=300.0)
	worker = _calibration_worker(tool)
	save_mock = MagicMock()
	base_payload = {
		"pickup_low_x": 22.0,
		"pickup_low_y": 467.0,
		"pickup_high_x": 22.0,
		"pickup_high_y": 700.0,
		"z_extension": 166.0,
		"stage_extension": 52.0,
		"multi_item_x": 24.0,
		"multi_item_y": 467.0,
		"multi_item_z_extension": 163.5,
		"multi_item_stage_extension": 52.0,
	}

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration.save_root_config", save_mock):
		inverted = await client.post(
			"/api/calibration/iobox/save",
			json={**base_payload, "pickup_low_y": 700.0, "pickup_high_y": 467.0},
		)
		past_limit = await client.post(
			"/api/calibration/iobox/save",
			json={**base_payload, "pickup_high_y": 1500.0},
		)
		negative = await client.post(
			"/api/calibration/iobox/save",
			json={**base_payload, "pickup_low_y": -10.0},
		)

	assert inverted.status_code == 400
	assert inverted.json()["detail"]["code"] == "iobox_pickup_y_invalid"
	assert past_limit.status_code == 400
	assert past_limit.json()["detail"]["code"] == "value_out_of_range"
	assert negative.status_code == 400
	assert negative.json()["detail"]["code"] == "value_out_of_range"
	save_mock.assert_not_called()


@pytest.mark.anyio
async def test_iobox_test_lifts_y_inside_bounded_scope_without_retracting_first(
	client: AsyncClient, calibration_state
) -> None:
	events: list[str] = []
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=467.0, pickup_low=(22, 467), pickup_high=(22, 700))
	tool.rotate_to_position = AsyncMock()
	tool.move = AsyncMock(side_effect=lambda coord: events.append(f"move:{coord.y}"))
	tool.retract = AsyncMock(side_effect=lambda **_: events.append("retract"))
	tool.retract_empty = AsyncMock()
	tool.release = AsyncMock()
	tool._ms.move_to_position = AsyncMock(
		side_effect=lambda pos, **_: (setattr(tool._ms.get_position, "return_value", pos), events.append(f"stage:{pos}"))
	)
	tool._mg.move_to_position = AsyncMock(
		side_effect=lambda pos, **_: (setattr(tool._mg.get_position, "return_value", pos), events.append(f"z:{pos}"))
	)
	checked_bounds = False

	async def guarded_y_lift(position_mm: float, **_: object) -> None:
		nonlocal checked_bounds
		await tool.assert_y_axis_clearance(position_mm)
		with pytest.raises(YAxisClearanceError):
			await tool.assert_y_axis_clearance(466.0)
		with pytest.raises(YAxisClearanceError):
			await tool.assert_y_axis_clearance(701.0)
		with pytest.raises(YAxisClearanceError):
			await tool.assert_y_axis_clearance(None)
		events.append(f"y_lift:{position_mm}")
		checked_bounds = True

	tool._my.move_to_position = AsyncMock(side_effect=guarded_y_lift)
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=22.0, pickup_low_y=467.0, pickup_high_x=22.0, pickup_high_y=700.0,
		z_extension=166.0, stage_extension=52.0, multi_item_x=24.0, multi_item_y=467.0,
		multi_item_z_extension=163.5, multi_item_stage_extension=52.0,
	)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		response = await client.post("/api/calibration/iobox/test")

	assert response.status_code == 200
	assert checked_bounds is True
	# Initial retract + move to pickup_low, extend, bounded Y lift to pickup_high, then retract.
	assert events == ["retract", "move:467.0", "stage:52.0", "z:166.0", "stage:52.0", "y_lift:700.0", "retract"]


@pytest.mark.anyio
async def test_iobox_test_rejects_inverted_pickup_y_before_moving(
	client: AsyncClient, calibration_state
) -> None:
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=300.0)
	tool.rotate_to_position = AsyncMock()
	tool.move = AsyncMock()
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=22.0, pickup_low_y=700.0, pickup_high_x=22.0, pickup_high_y=467.0,
		z_extension=166.0, stage_extension=52.0, multi_item_x=24.0, multi_item_y=467.0,
		multi_item_z_extension=163.5, multi_item_stage_extension=52.0,
	)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)):
		response = await client.post("/api/calibration/iobox/test")

	assert response.status_code == 400
	assert response.json()["detail"]["code"] == "iobox_pickup_y_invalid"
	tool.rotate_to_position.assert_not_awaited()
	tool.move.assert_not_awaited()


@pytest.mark.anyio
async def test_iobox_test_refuses_an_uncalibrated_pickup_low_before_moving(
	client: AsyncClient, calibration_state
) -> None:
	# Low (0, 0) would extend at X=0/Y=0 and lift Y to pickup high with the tool out.
	tool = _tool_with_guarded_y(z_mm=1.0, stage_mm=3.0, y_mm=300.0, pickup_low=(0, 0), pickup_high=(22, 700))
	tool.rotate_to_position = AsyncMock()
	tool.move = AsyncMock()
	tool.retract = AsyncMock()
	worker = _calibration_worker(tool)
	calibration._iobox_current = calibration.IOBoxPositionResponse(
		pickup_low_x=0.0, pickup_low_y=0.0, pickup_high_x=22.0, pickup_high_y=700.0,
		z_extension=166.0, stage_extension=52.0, multi_item_x=24.0, multi_item_y=467.0,
		multi_item_z_extension=163.5, multi_item_stage_extension=52.0,
	)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()), patch("openshelf_os_server.routers.calibration._refuse_latched_alarms", AsyncMock()):
		response = await client.post("/api/calibration/iobox/test")

	assert response.status_code == 400
	assert response.json()["detail"]["code"] == "iobox_pickup_not_calibrated"
	tool.rotate_to_position.assert_not_awaited()
	tool.move.assert_not_awaited()
	tool.retract.assert_not_awaited()
	tool._ms.move_to_position.assert_not_awaited()
	tool._mg.move_to_position.assert_not_awaited()
	tool._my.move_to_position.assert_not_awaited()
