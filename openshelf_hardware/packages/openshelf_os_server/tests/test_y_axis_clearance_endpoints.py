"""Manual Y motion respects the tool clearance guard: refused by default, bounded or confirmed where intended."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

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


def _tool_with_guarded_y(*, z_mm: float, stage_mm: float, y_mm: float = 300.0) -> Tool:
	"""A real Tool clearance guard on a Y whose moves and homes run it, as hardware.Motor does."""
	tool = Tool.__new__(Tool)
	tool._logger = logging.getLogger("test_y_axis_clearance_endpoints")
	tool._params = SimpleNamespace(parameters=SimpleNamespace(
		Z_RETRACT_POSITION_MM=1.0,
		STAGE_RETRACT_POSITION_MM=3.0,
		ROTATION_Z_MAX_EXTENSION_MM=5.0,
		ROTATION_STAGE_MAX_EXTENSION_MM=5.0,
		Z_EXTENSION_PLACE=160.0,
	))
	tool._mx = _axis(100.0)
	tool._mg = _axis(z_mm, motor_id=3)
	tool._ms = _axis(stage_mm, motor_id=4)
	y = _axis(y_mm, motor_id=2, lim=1165.0)

	async def guarded_move(position_mm: float, **_: object) -> None:
		await tool.assert_y_axis_clearance(position_mm)

	async def guarded_home(**_: object) -> None:
		await tool.assert_y_axis_clearance(None)

	y.move_to_position = AsyncMock(side_effect=guarded_move)
	y.home = AsyncMock(side_effect=guarded_home)
	tool._my = y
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
		_robot=SimpleNamespace(_tool=tool, _grid=MagicMock()),
		needs_home=lambda: needs_home,
		needs_reset=lambda: False,
		needs_home_reason=lambda: None,
		needs_home_axes=lambda: [],
		set_needs_home=MagicMock(),
		get_status_snapshot=AsyncMock(return_value={}),
		refresh_tray_on_tool=AsyncMock(return_value=False),
	)


@pytest.fixture
def calibration_state():
	saved = (calibration._current_position, calibration._iobox_current, calibration._iobox_session_position)
	yield
	calibration._current_position, calibration._iobox_current, calibration._iobox_session_position = saved


@pytest.mark.anyio
async def test_cell_calibration_y_jog_allows_small_steps_with_z_in_the_cell_but_not_jumps(
	client: AsyncClient, calibration_state
) -> None:
	# The encoder settles a few hundredths off the last target; the full 2 cm step still passes.
	tool = _tool_with_guarded_y(z_mm=160.0, stage_mm=3.0, y_mm=299.97)
	worker = _calibration_worker(tool)
	calibration._current_position = calibration.PositionResponse(x=100.0, y=300.0, z_offset=0.0, slide_extension=3.0)

	with patch("openshelf_os_server.routers.calibration.get_robot_worker", AsyncMock(return_value=worker)), \
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()):
		step = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 20.0})
		tool._my.get_position.return_value = 319.98
		jump = await client.post("/api/calibration/jog", json={"axis": "y", "delta": 50.0})

	assert step.status_code == 200
	assert step.json()["y"] == pytest.approx(320.0)
	assert jump.status_code == 409
	assert jump.json()["detail"]["code"] == "y_jog_requires_retract"
	assert [c.args[0] for c in tool._my.move_to_position.await_args_list] == [320.0]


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
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()):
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
		patch("openshelf_os_server.routers.calibration._clear_motors_for_move", AsyncMock()):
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
