"""Cherry picker motor control for the dev UI: read every motor, move one to a position, or jog
it by an increment.

Moves hold the manual-motion guard, so they wait for no robot command and refuse while one runs
or is queued. The tube gripper and revolute drives take no motion interlock and the robot's stop
does not reach them, so that guard is their only software protection.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, status
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import CherryPickerMotorName, MotorUnit
from openshelf_os.robot.worker import RobotWorker
from pydantic import BaseModel, Field

from openshelf_os_server.core.manual_motion import (
    get_manual_motion_operation,
    manual_motion_guard,
)
from openshelf_os_server.core.robot import get_robot_worker
from openshelf_os_server.documentation import response_docs
from openshelf_os_server.errors import api_error, hardware_api_error
from openshelf_os_server.routers.auth_deps import get_current_user, require_permissions
from openshelf_os_server.settings import get_settings

LOG = logging.getLogger(__name__)

router = APIRouter(tags=["cherry-picker"])

# Prefix of the manual-motion operation a cherry picker move holds.
OPERATION_PREFIX = "cherry_picker_move:"


class CherryPickerMotorState(BaseModel):
    """One motor as the motors table shows it."""

    name: CherryPickerMotorName
    unit: MotorUnit
    connected: bool = Field(description="Whether the drive answered a position read.")
    position: float | None = Field(
        description="Position in `unit`; null when the drive did not answer or the gripper is not homed."
    )
    homed: bool | None = Field(description="Null for the revolute, which has no home.")
    minimum: float = Field(description="Lowest target a move may ask for, in `unit`.")
    maximum: float = Field(description="Highest target a move may ask for, in `unit`.")


class CherryPickerMotorsResponse(BaseModel):
    """Every cherry picker motor, or why they were not read."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    busy: bool = Field(description="A cherry picker motion is running, so the motors were not read.")
    motors: list[CherryPickerMotorState] = Field(default_factory=list)


class CherryPickerMoveRequest(BaseModel):
    """An absolute target for one motor."""

    position: float = Field(allow_inf_nan=False, description="Target in the motor's unit.")


class CherryPickerJogRequest(BaseModel):
    """A signed increment for one motor."""

    delta: float = Field(allow_inf_nan=False, description="Increment in the motor's unit; negative moves back.")


class CherryPickerMoveResponse(BaseModel):
    """A move that finished."""

    success: bool
    motor: CherryPickerMotorName


async def check_robot_enabled() -> None:
    """Refuse with 503 robot_disabled when the robot is off in settings."""
    if get_settings().robot.enabled is True:
        return
    raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "robot_disabled", "")


async def get_robot_worker_or_error() -> RobotWorker:
    """The robot worker, or 503 robot_not_initialized while it is not running."""
    try:
        return await get_robot_worker()
    except ValueError:
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "robot_not_initialized", "") from None


def _cherry_picker(worker: RobotWorker) -> CherryPicker | None:
    """The worker's cherry picker, or None when the config leaves it disabled."""
    return worker._robot.cherry_picker


def _require_cherry_picker(worker: RobotWorker) -> CherryPicker:
    """The worker's cherry picker, or 404 cherry_picker_not_configured."""
    cherry_picker = _cherry_picker(worker)
    if cherry_picker is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "cherry_picker_not_configured", "")
    return cherry_picker


def _motor_name(motor_name: str) -> CherryPickerMotorName:
    """`motor_name` as a cherry picker motor, or 404 motor_not_configured."""
    try:
        return CherryPickerMotorName(motor_name)
    except ValueError:
        raise api_error(status.HTTP_404_NOT_FOUND, "motor_not_configured", "") from None


def _is_busy(cherry_picker: CherryPicker) -> bool:
    """Whether a cherry picker motion is running: one it started itself, or a move from these
    routes that holds the manual-motion lock. Motion on the LB4A's own bus does not count, since
    the cherry picker reads on a bus of its own."""
    operation = get_manual_motion_operation()
    return cherry_picker.is_moving or (operation is not None and operation.startswith(OPERATION_PREFIX))


@router.get(
    "/motors",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read every cherry picker motor",
    responses=response_docs(model=CherryPickerMotorsResponse, errors=(401, 503)),
)
async def read_motors(worker: RobotWorker = Depends(get_robot_worker_or_error)) -> CherryPickerMotorsResponse:
    """Read every cherry picker motor.

    Each drive gets one short position read; one that does not answer reports
    `connected=false`. Returns `enabled=false` with no motors when the config leaves the cherry
    picker disabled, and `busy=true` with no motors while a cherry picker motion runs.
    """
    cherry_picker = _cherry_picker(worker)
    if cherry_picker is None:
        return CherryPickerMotorsResponse(enabled=False, busy=False)
    if _is_busy(cherry_picker):
        return CherryPickerMotorsResponse(enabled=True, busy=True)
    readings = await cherry_picker.read_motors()
    return CherryPickerMotorsResponse(
        enabled=True,
        busy=False,
        motors=[
            CherryPickerMotorState(
                name=reading.name,
                unit=reading.unit,
                connected=reading.connected,
                position=reading.position,
                homed=reading.homed,
                minimum=reading.minimum,
                maximum=reading.maximum,
            )
            for reading in readings
        ],
    )


async def _run_motion(
    worker: RobotWorker,
    label: str,
    motion: Callable[[CherryPicker], Awaitable[None]],
    failure_code: str,
) -> None:
    """Run one cherry picker motion under the manual-motion guard, turning refusals into 409
    with their own code and other failures into 503 `failure_code`.

    A failure does not mark the robot as needing a home: recovery reads LB4A motor ids out of
    that reason, and the cherry picker's ids 3 and 4 would read as the stage and rotate."""
    cherry_picker = _require_cherry_picker(worker)
    try:
        async with manual_motion_guard(f"{OPERATION_PREFIX}{label}", worker=worker, allow_tray_on_tool=True):
            await motion(cherry_picker)
    except HTTPException:
        raise
    except CherryPickerRefusal as exc:
        LOG.info("Cherry picker %s refused: %s", label, exc)
        raise api_error(status.HTTP_409_CONFLICT, exc.code, "") from exc
    except Exception as exc:
        LOG.warning("Cherry picker %s failed", label, exc_info=exc)
        raise hardware_api_error(exc, status.HTTP_503_SERVICE_UNAVAILABLE, failure_code) from exc


async def _run_move(worker: RobotWorker, motor_name: str, *, position: float | None, delta: float | None) -> None:
    """Move one motor to `position`, or jog it by `delta` (see _run_motion)."""
    _require_cherry_picker(worker)
    name = _motor_name(motor_name)

    async def motion(cherry_picker: CherryPicker) -> None:
        """Send the move or the jog."""
        if position is not None:
            await cherry_picker.move_motor(name, position)
        elif delta is not None:
            await cherry_picker.jog_motor(name, delta)

    await _run_motion(worker, name, motion, "cherry_picker_move_failed")


@router.post(
    "/motors/{motor_name}/home",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Home one cherry picker motor",
    responses=response_docs(model=CherryPickerMoveResponse, errors=(401, 403, 404, 409, 503)),
)
async def home_motor(
    motor_name: str,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerMoveResponse:
    """Home one cherry picker motor.

    X or Y with Z lowered or unhomed, Z while X or Y move, the tube gripper with Z lowered or
    unhomed, the revolute (which has no home), another cherry picker motion, or a running robot
    command returns `409`; an unknown motor or a disabled cherry picker returns `404`; a drive
    failure returns `503`. Homing the tube gripper drops anything it holds.
    """
    _require_cherry_picker(worker)
    name = _motor_name(motor_name)

    async def motion(cherry_picker: CherryPicker) -> None:
        """Home the one motor."""
        await cherry_picker.home_motor(name)

    await _run_motion(worker, f"home:{name}", motion, "cherry_picker_home_failed")
    return CherryPickerMoveResponse(success=True, motor=name)


class CherryPickerHomeResponse(BaseModel):
    """A home that finished."""

    success: bool


@router.post(
    "/home",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Home the cherry picker",
    responses=response_docs(model=CherryPickerHomeResponse, errors=(401, 403, 404, 409, 503)),
)
async def home(worker: RobotWorker = Depends(get_robot_worker_or_error)) -> CherryPickerHomeResponse:
    """Home the cherry picker: Z up first, then Y and X, then the tube gripper.

    The startup home does this too, but is skipped when the LB4A's startup home is (an open
    cabinet door, a tray on the tool). Homing the tube gripper drops anything it holds; the
    revolute has no home. Another cherry picker motion or a running robot command returns
    `409`; a disabled cherry picker returns `404`; a drive failure returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Home every cherry picker motor that has a home."""
        await cherry_picker.home()

    await _run_motion(worker, "home", motion, "cherry_picker_home_failed")
    return CherryPickerHomeResponse(success=True)


@router.post(
    "/motors/{motor_name}/move",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Move one cherry picker motor to a position",
    responses=response_docs(model=CherryPickerMoveResponse, errors=(401, 403, 404, 409, 503)),
)
async def move_motor(
    motor_name: str,
    request: CherryPickerMoveRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerMoveResponse:
    """Move one cherry picker motor to a position.

    `position` is in the motor's unit (see the motors read). A target outside the motor's travel,
    an unhomed motor, X or Y with Z lowered, another cherry picker motion, or a running robot
    command returns `409`; an unknown motor or a disabled cherry picker returns `404`; a drive
    failure returns `503`.
    """
    await _run_move(worker, motor_name, position=request.position, delta=None)
    return CherryPickerMoveResponse(success=True, motor=CherryPickerMotorName(motor_name))


@router.post(
    "/motors/{motor_name}/jog",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Jog one cherry picker motor by an increment",
    responses=response_docs(model=CherryPickerMoveResponse, errors=(401, 403, 404, 409, 503)),
)
async def jog_motor(
    motor_name: str,
    request: CherryPickerJogRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerMoveResponse:
    """Jog one cherry picker motor by an increment.

    Moves by `delta` in the motor's unit from where it is now, with the move route's refusals.
    A jog that would leave the motor's travel is refused with `409`, not shortened.
    """
    await _run_move(worker, motor_name, position=None, delta=request.delta)
    return CherryPickerMoveResponse(success=True, motor=CherryPickerMotorName(motor_name))
