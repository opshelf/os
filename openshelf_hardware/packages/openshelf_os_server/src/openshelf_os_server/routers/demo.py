from __future__ import annotations
from openshelf_os_server.documentation import response_docs

import logging
from typing import Literal

from fastapi import APIRouter, Depends, status

from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import ConfigError, FridgeSafetyError, MotorError, ToolError
from hardware.exceptions import MotorError as HardwareMotorError

from openshelf_os_server.core.laser_auto_calibration import is_laser_auto_calibration_running
from openshelf_os_server.core.robot import get_robot_worker
from openshelf_os_server.core.manual_motion import manual_motion_guard
from openshelf_os_server.routers.common import SuccessResponse
from openshelf_os_server.routers.auth_deps import get_current_user, require_permissions
from openshelf_os_server.routers.calibration import _ensure_ready, _raise_motor_error
from openshelf_os_server.errors import api_error

logger = logging.getLogger(__name__)


async def ensure_laser_auto_calibration_not_running() -> None:
	if await is_laser_auto_calibration_running() is False:
		return

	raise api_error(status.HTTP_409_CONFLICT, "calibration_running", "")


async def get_robot_worker_or_503():
	try:
		return await get_robot_worker()
	except ValueError:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "robot_not_initialized", "") from None

router = APIRouter(prefix="/api/demo", tags=["demo"], dependencies=[Depends(get_current_user)])


@router.post(
    "/fridge/{position}",
    response_model=SuccessResponse,
    dependencies=[Depends(require_permissions("robot:control"))],
    summary="Move the demo fridge door",
    responses=response_docs(errors=(401, 403, 404, 409, 503)),
)
async def move_demo_fridge_door(
	position: Literal["left", "center", "right"],
) -> SuccessResponse:
	"""Move the demo fridge door.

	Moves the door to a named position: `left` or `right` opens it and `center` closes it.
	Used by the demo door shortcuts; unavailable when no fridge is configured.
	"""
	await ensure_laser_auto_calibration_not_running()
	worker = await get_robot_worker_or_503()
	_ensure_ready(worker)

	fridge = getattr(worker._robot, "_fridge", None)
	if fridge is None:
		raise api_error(status.HTTP_404_NOT_FOUND, "fridge_not_configured", "")

	try:
		async with manual_motion_guard(f"demo_fridge_{position}", worker=worker):
			await fridge.move_door_to_named(position)
	except ConfigError as exc:
		logger.warning("Fridge door move refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "fridge_not_calibrated", "") from exc
	except FridgeSafetyError as exc:
		logger.warning("Fridge door move refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from exc
	except (MotorError, HardwareMotorError) as exc:
		await _raise_motor_error(worker, "fridge_door_move_failed", exc, axes=[MotorName.FRIDGE_DOOR])
	except ToolError as exc:
		# The pre-door tool retract failed: the tool axes lost their position, not the door.
		await _raise_motor_error(worker, "fridge_door_move_failed", exc)

	return SuccessResponse(message=f"fridge door moved to {position}")
