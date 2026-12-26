"""Cherry picker motor routes: a move waits for no robot command, a refusal answers 409 under its
own code, and a failed move leaves the robot's needs-home state alone, since recovery reads LB4A
motor ids out of that reason and the cherry picker reuses ids 3 and 4."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hardware.exceptions import ModbusError
from httpx import AsyncClient
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import RefusalCode


def _settings():
    settings = MagicMock()
    settings.robot.enabled = True
    return settings


def _worker(cherry_picker):
    worker = AsyncMock()
    worker.needs_reset = MagicMock(return_value=False)
    worker.set_needs_home = MagicMock()
    worker.refresh_tray_on_tool = AsyncMock(return_value=False)
    worker._current_command = None
    worker._is_crashed = False
    worker._crash_reason = None
    worker._robot = MagicMock()
    worker._robot.cherry_picker = cherry_picker
    return worker


def _cherry_picker():
    cherry_picker = MagicMock()
    cherry_picker.is_moving = False
    cherry_picker.move_motor = AsyncMock()
    cherry_picker.jog_motor = AsyncMock()
    cherry_picker.read_motors = AsyncMock(return_value=[])
    return cherry_picker


async def _post(client: AsyncClient, worker, path: str, body: dict):
    with (
        patch("openshelf_os_server.routers.cherry_picker.cherry_picker.get_settings", return_value=_settings()),
        patch("openshelf_os_server.routers.cherry_picker.cherry_picker.get_robot_worker", return_value=worker),
    ):
        return await client.post(f"/api/cherry-picker{path}", json=body)


@pytest.mark.anyio
async def test_a_move_is_refused_while_a_robot_command_runs(client: AsyncClient) -> None:
    cherry_picker = _cherry_picker()
    worker = _worker(cherry_picker)
    worker._current_command = MagicMock()

    response = await _post(client, worker, "/motors/cp_x/move", {"position": 10})

    assert response.status_code == 409, response.text
    cherry_picker.move_motor.assert_not_awaited()


@pytest.mark.anyio
async def test_an_out_of_range_jog_answers_409_with_its_code(client: AsyncClient) -> None:
    cherry_picker = _cherry_picker()
    cherry_picker.jog_motor.side_effect = CherryPickerRefusal(RefusalCode.OUT_OF_RANGE, "cp_x target 230")

    response = await _post(client, _worker(cherry_picker), "/motors/cp_x/jog", {"delta": 10})

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "cherry_picker_out_of_range"


@pytest.mark.anyio
async def test_a_failed_move_leaves_needs_home_alone(client: AsyncClient) -> None:
    cherry_picker = _cherry_picker()
    cherry_picker.move_motor.side_effect = ModbusError("No response from unit 3")
    worker = _worker(cherry_picker)

    response = await _post(client, worker, "/motors/cp_y/move", {"position": 10})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "cherry_picker_move_failed"
    worker.set_needs_home.assert_not_called()


@pytest.mark.anyio
async def test_an_unknown_motor_and_a_disabled_cherry_picker_answer_404(client: AsyncClient) -> None:
    unknown = await _post(client, _worker(_cherry_picker()), "/motors/x_axis/move", {"position": 10})
    disabled = await _post(client, _worker(None), "/motors/cp_x/move", {"position": 10})

    assert unknown.json()["detail"]["code"] == "motor_not_configured"
    assert disabled.json()["detail"]["code"] == "cherry_picker_not_configured"
    assert (unknown.status_code, disabled.status_code) == (404, 404)


@pytest.mark.anyio
async def test_reads_report_busy_without_touching_the_bus_while_it_moves(client: AsyncClient) -> None:
    cherry_picker = _cherry_picker()
    cherry_picker.is_moving = True
    worker = _worker(cherry_picker)

    with (
        patch("openshelf_os_server.routers.cherry_picker.cherry_picker.get_settings", return_value=_settings()),
        patch("openshelf_os_server.routers.cherry_picker.cherry_picker.get_robot_worker", return_value=worker),
    ):
        moving = await client.get("/api/cherry-picker/motors")
        worker._robot.cherry_picker = None
        disabled = await client.get("/api/cherry-picker/motors")

    assert moving.json() == {"enabled": True, "busy": True, "motors": []}
    assert disabled.json() == {"enabled": False, "busy": False, "motors": []}
    cherry_picker.read_motors.assert_not_awaited()
