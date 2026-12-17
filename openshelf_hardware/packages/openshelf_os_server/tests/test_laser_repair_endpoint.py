"""The laser repair takes the motor bus away from the drives, so nothing may move around it."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from openshelf_os.exceptions import MotorBusLostError
from openshelf_os.robot.worker import RobotWorker
from openshelf_os_server.core.manual_motion import manual_motion_guard
from openshelf_os_server.routers import calibration


class LaserRobot:
	def __init__(self, repair: AsyncMock) -> None:
		self.repair_laser_baudrate = repair

	async def read_tray_held(self) -> bool:
		return False

	async def get_status(self) -> None:
		return None


@pytest.fixture
async def make_worker(monkeypatch):
	async def make(repair: AsyncMock) -> RobotWorker:
		RobotWorker._instance = None
		worker = RobotWorker(LaserRobot(repair))
		monkeypatch.setattr(calibration, "get_robot_worker_or_503", AsyncMock(return_value=worker))
		return worker

	yield make
	RobotWorker._instance = None


async def test_repair_is_refused_while_another_manual_motion_runs(make_worker) -> None:
	repair = AsyncMock()
	worker = await make_worker(repair)

	async with manual_motion_guard("calibration_move", worker=worker):
		with pytest.raises(HTTPException) as refused:
			await calibration.repair_laser()

	assert (refused.value.status_code, refused.value.detail["code"]) == (409, "movement_in_progress")
	repair.assert_not_awaited()


async def test_auto_calibration_cannot_start_during_a_repair(make_worker, monkeypatch) -> None:
	start = AsyncMock()
	manager = SimpleNamespace(is_active=AsyncMock(return_value=False), ensure_session_started=start)
	monkeypatch.setattr(calibration, "get_laser_auto_calibration_manager", lambda: manager)
	monkeypatch.setattr(calibration, "_ensure_ready", lambda _worker: None)
	refusals: list[str] = []

	async def repair() -> SimpleNamespace:
		with pytest.raises(HTTPException) as refused:
			await calibration.stream_laser_auto_calibration(request=None, mode="all")
		refusals.append(refused.value.detail["code"])
		return SimpleNamespace(needs_power_cycle=True, found_baudrate=9600, target_baudrate=115200)

	worker = await make_worker(AsyncMock(side_effect=repair))
	monkeypatch.setattr(calibration, "get_robot_worker", AsyncMock(return_value=worker))

	await calibration.repair_laser()

	assert refusals == ["movement_in_progress"]
	start.assert_not_awaited()


async def test_drives_lost_after_a_repair_block_further_motion(make_worker) -> None:
	worker = await make_worker(AsyncMock(side_effect=MotorBusLostError("no drive answers")))

	with pytest.raises(HTTPException) as failed:
		await calibration.repair_laser()

	assert (failed.value.status_code, failed.value.detail["code"]) == (503, "motor_bus_disconnected")
	with pytest.raises(HTTPException) as refused:
		async with manual_motion_guard("calibration_move", worker=worker):
			pass
	assert refused.value.detail["code"] == "robot_crashed"
