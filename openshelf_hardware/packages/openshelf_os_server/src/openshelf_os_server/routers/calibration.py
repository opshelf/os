from __future__ import annotations
from openshelf_os_server.documentation import BooleanSuccess, response_docs, stream_docs
from fastapi.responses import Response

import asyncio
import contextlib
import functools
import logging
import re
from datetime import datetime, timezone
from uuid import uuid4
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Optional, ParamSpec, TypeVar
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, FiniteFloat
from openshelf_os_server.sse import EventSourceResponse

from openshelf_os.common import AxisCoordinate
from openshelf_os.common import Parameters
from openshelf_os.config.motor_models import MotorName, RotatePosition
from openshelf_os.config.settings import DemoFridgeDoorPositionsSettings
from openshelf_os.exceptions import FridgeSafetyError
from openshelf_os.tool import TOOL_AXES, require_grip
from openshelf_os.robot.worker import axis_named_in, fault_needs_home_axes, grip_fault_in, is_rotation_clearance_refusal
from openshelf_os.storage import (
	CalibrationCoordinate,
	Cell,
	CellItem,
	CellStatus,
	Dimensions,
	Shelf,
	StorageModuleCellLocation,
	StorageModuleSide,
)
from openshelf_os.fridge import fridge_door_session, side_fridge
from openshelf_os.laser_calibration.grip_edge import probe_grip_at
from openshelf_os.exceptions import (
	ConfigError,
	GripVerificationError,
	IOBoxError,
	IODoorClearanceError,
	MotorError,
	MovementError,
	RotationClearanceError,
	ToolError,
	YAxisClearanceError,
)
from hardware.exceptions import MotorError as HardwareMotorError

from openshelf_os_server.core.robot import get_robot_worker
from openshelf_os_server.core.logging_config import correlation_id_var
from openshelf_os_server.core.laser_auto_calibration import (
	LaserAutoCalibrationGripperResult,
	LaserAutoCalibrationScope,
	LaserAutoCalibrationSnapshot,
	get_laser_auto_calibration_manager,
)
from openshelf_os_server.core.laser_auto_calibration.gripper_runner import (
	calibrate_gripper_open_position,
	door_blocked_cell_locations,
	gripper_probe_cell,
)
from openshelf_os_server.core.manual_motion import manual_motion_guard
from openshelf_os_server.core import tray_clear as tray_clear_check
from openshelf_os_server.core.bin_storage import is_reserved_bin_location, reserved_bin_locations, sync_robot_cell_locations
from openshelf_os_server.core.cell_states import ensure_cell_position_current, ensure_cell_tray_home, mark_positions_current, ungrippable_cell_locations
from openshelf_os_server.core.storage_layout import ensure_calibration_allowed
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.errors import CODE_MESSAGES, api_error, classify_hardware_error, error_detail, hardware_api_error, internal_error_detail, standardize_http_detail
from openshelf_os_server.routers.auth_deps import get_current_user_for_stream, require_permissions_for_stream
from openshelf_os_server.core.storage_module import side_to_s
from openshelf_os_server.settings import get_root_config, save_root_config

from openshelf_os.storage import StorageGrid

class DoorMoveResponse(BaseModel):
    success: bool
    position: Literal["close", "open"]
    position_mm: float


class StageMoveResponse(BaseModel):
    position: float = Field(description="Applied target in millimeters")
    warnings: list[str] | None


logger = logging.getLogger(__name__)

ROTATION_JOG_BLOCKED_MESSAGE = (
	"The tool is not clear to move. Retract the tool and home the rotation, then try again."
)

# Router-level auth gates every route here, so it cannot be scoped per route, and
# /laser/stream answers with an EventSourceResponse that stays open for the whole
# calibration session. Auth with a session that closes before the body streams
# (get_current_user would pin a pooled connection until the stream ends).
router = APIRouter(
	prefix="/api/calibration", tags=["calibration"], dependencies=[Depends(get_current_user_for_stream)]
)

# Reading calibration state needs only a login; every route that moves hardware,
# starts or aborts a run, or saves calibration also needs robot:control, which the
# default viewer role lacks. Stream-safe for the same reason as the router gate.
ROBOT_CONTROL = Depends(require_permissions_for_stream("robot:control"))

_MOTOR_ID_RE = re.compile(r"motor\s+(\d+)", re.IGNORECASE)
P = ParamSpec("P")
T = TypeVar("T")

_calibration_state_lock = asyncio.Lock()


def serialize_calibration_state(function: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    @functools.wraps(function)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        async with _calibration_state_lock:
            return await function(*args, **kwargs)

    return wrapper



async def ensure_laser_auto_calibration_not_running() -> None:
	manager = get_laser_auto_calibration_manager()

	if await manager.is_active() is False:
		return

	raise api_error(status.HTTP_409_CONFLICT, "calibration_running", "")


async def get_robot_worker_or_503():
	try:
		return await get_robot_worker()
	except ValueError:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "robot_not_initialized", "") from None
_DEFAULT_CELL_HEIGHT = 200.0
_DEFAULT_CELL_WIDTH = 480.0
_DEFAULT_DIVIDER_WIDTH = 12.0
_DEFAULT_CELL_LENGTH = 400.0


class PositionResponse(BaseModel):
	x: float = Field(description="Position or extension in millimeters")
	y: float = Field(description="Position or extension in millimeters")
	z_offset: float = Field(description="Position or extension in millimeters")
	slide_extension: float = Field(description="Position or extension in millimeters")
	warnings: Optional[list[str]] = None


class MoveRequest(BaseModel):
	side: StorageModuleSide
	shelf_idx: int
	cell_idx: int


class MovePositionRequest(BaseModel):
	side: StorageModuleSide
	x: FiniteFloat = Field(description="Position or extension in millimeters")
	y: FiniteFloat = Field(description="Position or extension in millimeters")
	z_offset: FiniteFloat = 0.0


class JogRequest(BaseModel):
	axis: Literal["x", "y", "z", "stage"]
	delta: FiniteFloat = Field(description="Signed displacement in millimeters")


class TestRequest(BaseModel):
	side: StorageModuleSide
	shelf_idx: int
	cell_idx: int





def _build_test_location(request: TestRequest) -> StorageModuleCellLocation:
	return StorageModuleCellLocation(
		side=request.side,
		shelf_idx=request.shelf_idx,
		cell_idx=request.cell_idx,
	)


UNTESTABLE_CELL_STATUSES = (CellStatus.DISABLED, CellStatus.MAINTENANCE)


async def _ensure_cell_is_testable(
	grid, location: StorageModuleCellLocation, *, allow_tray_home: bool = False
) -> Cell:
	try:
		cell = grid.get_cell(location)
	except (IndexError, ValueError) as exc:
		raise api_error(status.HTTP_400_BAD_REQUEST, "cell_not_found", "") from exc

	if cell.status in UNTESTABLE_CELL_STATUSES:
		raise api_error(status.HTTP_400_BAD_REQUEST, "calibration_cell_unavailable")

	key = (location.side.value, location.shelf_idx, location.cell_idx)
	async with AsyncSessionLocal() as session:
		await ensure_cell_position_current(session, key)
		await ensure_cell_tray_home(session, key)
		if not allow_tray_home:
			# Grip tests exercise the tray in its home; single-item transfers would record a fake
			# item there.
			if await is_reserved_bin_location(key, session):
				raise api_error(status.HTTP_400_BAD_REQUEST, "cell_bin_home")

	return cell


def _build_laser_auto_calibration_scope(
	side: StorageModuleSide | None,
	shelf_idx: int | None,
	cell_idx: int | None,
	mode: Literal["all", "both"] | None,
	include_gripper_calibration: bool | None = None,
	expect_all: bool = False,
) -> LaserAutoCalibrationScope:
	if expect_all is True and shelf_idx is None:
		raise api_error(status.HTTP_400_BAD_REQUEST, "laser_scope_invalid", "")

	if shelf_idx is not None and shelf_idx < 0:
		raise api_error(status.HTTP_400_BAD_REQUEST, "negative_value_invalid", "", {"field": "shelf number"})

	if cell_idx is not None and cell_idx < 0:
		raise api_error(status.HTTP_400_BAD_REQUEST, "negative_value_invalid", "", {"field": "cell number"})

	if mode == "both":
		if side is not None or shelf_idx is not None or cell_idx is not None:
			raise api_error(status.HTTP_400_BAD_REQUEST, "both_sides_selection_invalid")

		return LaserAutoCalibrationScope(
			mode="both",
			include_gripper_calibration=include_gripper_calibration is True,
		)

	if side is None:
		if shelf_idx is not None or cell_idx is not None:
			raise api_error(status.HTTP_400_BAD_REQUEST, "side_required_with_selection")

		return LaserAutoCalibrationScope(
			mode="all",
			include_gripper_calibration=include_gripper_calibration is True,
		)

	if cell_idx is not None and shelf_idx is None:
		raise api_error(status.HTTP_400_BAD_REQUEST, "shelf_required_with_cell")

	if shelf_idx is None:
		return LaserAutoCalibrationScope(
			mode="side",
			side=side,
			include_gripper_calibration=include_gripper_calibration is True,
		)

	if cell_idx is None:
		return LaserAutoCalibrationScope(
			mode="shelf",
			side=side,
			shelf_idx=shelf_idx,
			expect_all=expect_all,
		)

	return LaserAutoCalibrationScope(
		mode="cell",
		side=side,
		shelf_idx=shelf_idx,
		cell_idx=cell_idx,
		expect_all=expect_all,
	)


def _build_coordinate_for_location(grid, location: StorageModuleCellLocation) -> AxisCoordinate:
	calibration_point = grid.get_cell_coordinate(location)

	return AxisCoordinate(
		x=calibration_point.x,
		y=calibration_point.y,
		s=0 if location.side == StorageModuleSide.FRONT else 1,
		z_offset=calibration_point.z_offset,
	)


def _coordinate_or_400(grid, location: StorageModuleCellLocation) -> AxisCoordinate:
	try:
		return _build_coordinate_for_location(grid, location)
	except IndexError as exc:
		raise api_error(status.HTTP_400_BAD_REQUEST, "cell_not_found", "") from exc
	except Exception as exc:
		raise api_error(
			status.HTTP_400_BAD_REQUEST,
			"cell_not_calibrated",
			"",
		) from exc


def _build_cycle_test_item(cell, location: StorageModuleCellLocation) -> CellItem:
	return CellItem(
		dimensions=Dimensions(
			width=max(float(cell.dimensions.width) * 0.8, 1.0),
			height=max(float(cell.dimensions.height) * 0.8, 1.0),
			length=max(float(cell.dimensions.length) * 0.8, 1.0),
		),
		data={
			"name": f"calibration test {location.side.value}:{location.shelf_idx}:{location.cell_idx}",
		},
	)


class SaveRequest(BaseModel):
	side: StorageModuleSide
	shelf_idx: int
	cell_idx: int
	x: FiniteFloat = Field(description="Position or extension in millimeters")
	y: FiniteFloat = Field(description="Position or extension in millimeters")
	z_offset: FiniteFloat = Field(description="Position or extension in millimeters")
	status: Optional[str] = None
	is_manual: Optional[bool] = None
	dimensions: Optional[Dimensions] = Field(
		None,
		description="Cell width, height, and length in millimeters; omit to keep the current dimensions."
	)


async def _shelf_stage_extension_mm(worker: Any, side: StorageModuleSide) -> float | None:
	"""The stage extension picks at this side run at, for stamping a hand-saved z.

	Not the live stage: a z typed on the cell calibration page is saved with the stage wherever
	it happens to be, often retracted, while every pick and test extends to this value.
	"""
	tool = getattr(getattr(worker, "_robot", None), "_tool", None)

	if tool is None:
		return None

	name = "STAGE_EXTENSION_SHELF_FRONT" if side == StorageModuleSide.FRONT else "STAGE_EXTENSION_SHELF_BACK"

	try:
		value = await tool.get_param(name)
	except Exception:
		logger.warning("calibration_save_stage_extension_failed", exc_info=True)
		return None

	return None if value is None else float(value)


class CalibrationStatusResponse(BaseModel):
	needs_home: bool
	needs_home_reason: Optional[str] = None
	needs_home_axes: list[str] = Field(default_factory=list)


class LaserReadingResponse(BaseModel):
	distance_mm: float


_current_position: Optional[PositionResponse] = None
# Largest single y-axis jog while the stage or Z is extended: the 10 cm jog step. Larger jumps
# or a target far from where Y actually stands still have to retract first. The tolerance covers
# the encoder settling a few hundredths off the last target.
MAX_EXTENDED_CALIBRATION_Y_JOG_MM = 100.0
IOBOX_CALIBRATION_Y_MARGIN_MM = 100.0
Y_JOG_POSITION_TOLERANCE_MM = 0.5
IOBOX_SESSION_X_TOLERANCE_MM = 1.0


def _format_mm(value: float) -> str:
	return f"{value:.2f}".rstrip("0").rstrip(".")


def _build_error_detail(
	code: str,
	*,
	params: Optional[dict[str, object]] = None,
	needs_home: bool = False,
	needs_home_axes: Optional[list[str]] = None,
	reason: Optional[str] = None,
) -> dict[str, object]:
	detail: dict[str, object] = error_detail("", code, params)
	if needs_home:
		detail["needs_home"] = True
		if needs_home_axes is not None:
			detail["needs_home_axes"] = needs_home_axes
	if reason:
		detail["reason"] = reason
	return detail


def _ensure_ready(worker) -> None:
	if worker.needs_home() is False and worker.needs_reset() is True:
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail("tool_recover_required"),
		)
	if worker.needs_home():
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail(
				"home_required_calibration",
				needs_home=True,
				needs_home_axes=worker.needs_home_axes(),
				reason=worker.needs_home_reason(),
			),
		)


def _ensure_fridge_ready(worker, side: StorageModuleSide) -> None:
	"""Refuse motion into the back side unless its fridge, when there is one, can open for it."""
	if side != StorageModuleSide.BACK:
		return

	settings = get_root_config().demo.fridge

	if settings.enabled is not True:
		# Door positions on file mean a fridge is installed: turned off, its door stays closed.
		if settings.door_positions_mm is not None:
			raise api_error(status.HTTP_409_CONFLICT, "fridge_off", "")
		return

	fridge = side_fridge(worker._robot, side)

	if fridge is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "fridge_runtime_unavailable", "")

	if fridge.is_homed() is not True:
		raise api_error(status.HTTP_409_CONFLICT, "fridge_not_homed", "")

	if fridge.opens_fully() is not True:
		raise api_error(status.HTTP_409_CONFLICT, "fridge_not_calibrated", "")


def _clamp_value(value: float, limit: float, label: str, warnings: list[str]) -> float:
	clamped = max(0.0, min(limit, value))
	if clamped != value:
		warnings.append(
			f"The {label} limit is {limit:.2f} mm, so the move to {value:.2f} mm stopped at {clamped:.2f} mm."
		)
	return clamped


def _clamp_motor_value(value: float, motor, label: str, warnings: list[str]) -> float:
	lower_limit = float(getattr(motor._params, "lower_lim", 0.0))
	upper_limit = float(motor._params.lim)
	clamped = max(lower_limit, min(upper_limit, value))

	if clamped != value:
		warnings.append(
			f"The {label} range is {lower_limit:.2f} to {upper_limit:.2f} mm, so the move to {value:.2f} mm stopped at {clamped:.2f} mm."
		)

	return clamped


async def _get_current_stage_extension(tool, fallback: float = 0.0) -> float:
	if getattr(tool, "_ms", None) is None:
		return fallback

	try:
		return await tool._ms.get_position()
	except Exception:
		return fallback


def _reason_matches_axis_or_motor(reason: Optional[str], axis: str, motor) -> bool:
	if not reason:
		return False

	reason_lower = reason.lower()
	if axis.lower() in reason_lower:
		return True

	match = _MOTOR_ID_RE.search(reason)
	if not match:
		return False

	try:
		motor_id = int(match.group(1))
	except ValueError:
		return False

	return motor is not None and getattr(motor, "_motor_id", None) == motor_id


def _clear_matching_tool_motor_crash_state(worker, axes: list[str]) -> None:
	if getattr(worker, "_is_crashed", False) is False:
		return

	reason = getattr(worker, "_crash_reason", None)
	tool = worker._robot._tool
	axis_to_motors = {
		MotorName.STAGE: tool._ms,
		MotorName.Z_AXIS: tool._mg,
	}

	for axis in axes:
		if _reason_matches_axis_or_motor(reason, axis, axis_to_motors.get(axis)) is True:
			# Only these axes were homed; an unrelated unhomed axis keeps its needs-home.
			worker.clear_crash_state(homed_axes=axes)
			return


async def _clear_motor_alarm(motor) -> None:
	if motor is not None:
		await motor.clear_alarm()


async def _clear_motors_for_move(
	tool,
	*,
	gantry: bool = False,
	gripper: bool = False,
	stage: bool = False,
	rotation: bool = False,
) -> None:
	if gantry:
		await _clear_motor_alarm(tool._mx)
		await _clear_motor_alarm(tool._my)
	if gripper:
		await _clear_motor_alarm(tool._mg)
	if stage:
		await _clear_motor_alarm(tool._ms)
	if rotation:
		await _clear_motor_alarm(tool._mr)


async def _refuse_latched_alarms(tool) -> None:
	"""Refuse a sequence while a tool drive holds an alarm: clearing it here would hide the fault
	that latched it and move on an axis whose position nobody has checked."""
	for motor in (tool._mx, tool._my, tool._mg, tool._ms, tool._mr):
		if motor is None:
			continue
		try:
			motor.ensure_not_faulted()
			alarm_code = await motor.get_param("Current alarm")
		except Exception as exc:
			logger.warning("Calibration refused: motor %s fault or alarm read failed", getattr(motor, "_motor_id", None), exc_info=exc)
			raise api_error(status.HTTP_409_CONFLICT, "motor_alarm_latched") from exc
		if alarm_code:
			logger.warning("Calibration refused: motor %s alarm %s", getattr(motor, "_motor_id", None), alarm_code)
			raise api_error(status.HTTP_409_CONFLICT, "motor_alarm_latched")


async def _open_iobox_door_or_raise(worker, io, action_code: str) -> None:
	"""Open the IO door before the tool goes in; a door that did not open stops the sequence."""
	try:
		await io.open_door()
	except IODoorClearanceError as e:
		logger.warning("IO door open refused", exc_info=e)
		raise api_error(status.HTTP_409_CONFLICT, "io_door_tool_not_retracted") from e
	except (IOBoxError, MotorError, HardwareMotorError) as e:
		await _raise_motor_error(worker, action_code, e, axes=[MotorName.DOOR])


async def _retract_tool_for_move(
	tool,
	worker,
	*,
	blocked_code: Optional[str] = None,
) -> None:
	"""Bring Z and stage back to their retract positions before a manual move.

	Rotation only clears the gantry while both tool axes are retracted (the rotation
	clearance guard rejects anything past ROTATION_Z_MAX_EXTENSION_MM /
	ROTATION_STAGE_MAX_EXTENSION_MM). Routes that rotate have to retract explicitly first:
	`tool.move()` does retract, but only as part of a gantry move, so it runs after a
	rotation that already blocked, and its fixed 5 mm threshold is looser than the rotation
	guard for a machine configured with a smaller `ROTATION_Z_MAX_EXTENSION_MM`.

	Retracting with an item gripped is the same thing `test_gripper` already does, so this
	helps rather than hurts an aborted pick/place; an aborted IO transfer needs homing
	before it continues either way.

	A motor fault during the retract means the axes lost their position, so it goes through
	`_raise_motor_error` like every other move in this module: 409 plus `needs_home`.

	`blocked_code` reports a retract that finished with the tool still past the rotation
	clearance limits as blocked (409, no `needs_home`) instead of as a motor fault, the same
	way the rotation route already reports clearance failures. Only the clearance shortfall
	Tool.retract wraps (a MovementError cause) counts: a drive fault (a failed move, recovery
	home or position read) leaves the axis position untrusted and still flags homing.
	"""
	try:
		await tool.retract()
	except MovementError as e:
		if blocked_code is None or not isinstance(e.__cause__, MovementError):
			# tool.retract() wraps every failure, drive faults included, as MovementError,
			# which most callers' (MotorError, HardwareMotorError) clauses do not catch.
			await _raise_motor_error(worker, "tool_retract_failed", e)
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail("rotation_blocked", params={"action_code": blocked_code or "tool_retract_failed"}),
		) from e
	except (MotorError, HardwareMotorError, ToolError) as e:
		await _raise_motor_error(worker, "tool_retract_failed", e)


async def _raise_motor_error(
	worker,
	action_code: str,
	exc: Exception,
	*,
	axes: Optional[list[str]] = None,
	params: Optional[dict[str, object]] = None,
) -> None:
	"""Raise the 409 for a motion failure. `action_code` names what failed; the cause
	sentence comes from the classified code, and both codes reach the client so each
	renders the pair in its own language. The exception itself reaches the log."""
	composed = {"action_code": action_code, **(params or {})}
	if axes is None:
		grip_fault = grip_fault_in(exc)
		if grip_fault is not None:
			# The tray may hang on the fingers: nothing moves until the operator has looked and
			# recovers the tool, exactly as after a grip fault in a queued command.
			worker.record_grip_fault(grip_fault)
			await worker.refresh_tray_on_tool()
			await worker.get_status_snapshot(force_refresh=True)
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_build_error_detail(grip_fault.failure_code, params=composed),
			) from exc
		if is_rotation_clearance_refusal(exc):
			# Nothing moved; only a sibling motor the run cancelled has to home.
			refusal_axes = fault_needs_home_axes(worker._robot, exc)
			refusal = classify_hardware_error(exc)
			if refusal_axes:
				# Recovery parses the reason for motor names, so it stays exception text, not operator copy.
				worker.set_needs_home(f"Calibration motion failed: {exc}", axes=refusal_axes)
				await worker.get_status_snapshot(force_refresh=True)
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_build_error_detail(
					"rotation_blocked" if refusal is None else refusal[1],
					params=composed,
					needs_home=bool(refusal_axes),
					needs_home_axes=worker.needs_home_axes() if refusal_axes else None,
				),
			) from exc
		axes = fault_needs_home_axes(worker._robot, exc)
		if axes is None:
			named_axis = axis_named_in(worker._robot, str(exc))
			axes = None if named_axis is None else [named_axis]
	classified = classify_hardware_error(exc)
	code = "motor_fault" if classified is None else classified[1]
	# Recovery parses the reason for motor names, so it stays exception text, not operator copy.
	worker.set_needs_home(f"Calibration motion failed: {exc}", axes=axes)
	await worker.get_status_snapshot(force_refresh=True)
	# [] is an invariant trip that left every axis trusted: nothing to home.
	raise HTTPException(
		status_code=status.HTTP_409_CONFLICT,
		detail=_build_error_detail(
			code,
			params=composed,
			needs_home=axes != [],
			needs_home_axes=worker.needs_home_axes(),
		),
	) from exc


async def _calibration_y_jog_scope(
	tool,
	target_mm: float,
	*,
	check_iobox_context: Callable[[], Awaitable[bool]] | None = None,
	get_window_y_bounds: Callable[[], tuple[float, float] | None] | None = None,
):
	"""The y-axis clearance scope for a calibration jog to `target_mm`.

	Retracted: no scope, the guard passes. Extended (Z in a cell, the stage in the IO box): a
	bounded step from where Y actually stands, in the context it was calibrated for, and within
	the IO box Y window when provided. Anything else returns `409`; an unhomed stage or Z always
	does.
	"""
	unhomed, extended = await tool.tool_clearance_problems()
	if unhomed:
		logger.warning("Calibration y jog refused: %s not homed", ", ".join(unhomed))
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail("y_axis_tool_not_retracted"),
		)
	if not extended:
		return contextlib.nullcontext()
	if check_iobox_context is not None and not await check_iobox_context():
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail("iobox_jog_session_required"),
		)
	window_bounds: tuple[float, float] | None = None
	if get_window_y_bounds is not None:
		window_bounds = get_window_y_bounds()
		if window_bounds is None:
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_build_error_detail("iobox_jog_session_required"),
			)
		win_min, win_max = window_bounds
		if target_mm < win_min or target_mm > win_max:
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_build_error_detail(
					"y_jog_outside_iobox_window",
					params={"min_mm": _format_mm(win_min), "max_mm": _format_mm(win_max)},
				),
			)
	current_y_mm = float(await tool._my.get_position(strict=True))
	max_step = MAX_EXTENDED_CALIBRATION_Y_JOG_MM + Y_JOG_POSITION_TOLERANCE_MM
	if abs(target_mm - current_y_mm) > max_step:
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail(
				"y_jog_requires_retract",
				params={"max_mm": f"{MAX_EXTENDED_CALIBRATION_Y_JOG_MM:.0f}"},
			),
		)
	step_min = current_y_mm - max_step
	step_max = current_y_mm + max_step
	if window_bounds is not None:
		effective_bounds = (max(step_min, window_bounds[0]), min(step_max, window_bounds[1]))
		reason = "calibration iobox y jog"
	else:
		effective_bounds = (step_min, step_max)
		reason = "calibration y jog"
	return tool.allow_extended_y_motion(reason, y_bounds=effective_bounds)


def _side_to_s(side: StorageModuleSide) -> int:
	return side_to_s(side)


def _get_shelf(grid, side: StorageModuleSide, shelf_idx: int):
	try:
		return grid.get_shelf(side, shelf_idx)
	except IndexError as e:
		raise api_error(status.HTTP_400_BAD_REQUEST, "shelf_not_found") from e


def _get_cell(shelf, cell_idx: int):
	try:
		return shelf.get_cell(cell_idx)
	except IndexError as e:
		raise api_error(status.HTTP_400_BAD_REQUEST, "cell_not_found") from e


def _validate_non_negative_index(index: int, label: str) -> None:
	if index < 0:
		raise api_error(status.HTTP_400_BAD_REQUEST, "negative_value_invalid", "", {"field": label})


def _find_shelf(grid, side: StorageModuleSide, shelf_idx: int):
	for shelf in grid.get_side(side):
		if shelf.shelf_idx == shelf_idx:
			return shelf

	return None


def _find_cell(shelf, cell_idx: int):
	for cell in shelf.cells:
		if cell.cell_idx == cell_idx:
			return cell

	return None


def _build_default_shelf_template() -> Shelf:
	return Shelf(
		shelf_idx=0,
		cells=[],
		divider_width=_DEFAULT_DIVIDER_WIDTH,
	)


def _build_default_cell_template() -> Cell:
	return Cell(
		cell_idx=0,
		status=CellStatus.AVAILABLE,
		item=None,
		calibration_point=None,
		dimensions=Dimensions(
			width=_DEFAULT_CELL_WIDTH,
			height=_DEFAULT_CELL_HEIGHT,
			length=_DEFAULT_CELL_LENGTH,
		),
	)

def _get_shelf_template(grid, side: StorageModuleSide) -> Shelf:
	shelves = grid.get_side(side)

	if len(shelves) > 0:
		return shelves[-1]

	other_side = StorageModuleSide.BACK if side == StorageModuleSide.FRONT else StorageModuleSide.FRONT
	other_shelves = grid.get_side(other_side)

	if len(other_shelves) > 0:
		return other_shelves[-1]

	return _build_default_shelf_template()


def _get_cell_template(grid, side: StorageModuleSide, shelf) -> Cell:
	if len(shelf.cells) > 0:
		return shelf.cells[-1]

	for candidate_shelf in reversed(grid.get_side(side)):
		if len(candidate_shelf.cells) > 0:
			return candidate_shelf.cells[-1]

	other_side = StorageModuleSide.BACK if side == StorageModuleSide.FRONT else StorageModuleSide.FRONT

	for candidate_shelf in reversed(grid.get_side(other_side)):
		if len(candidate_shelf.cells) > 0:
			return candidate_shelf.cells[-1]

	return _build_default_cell_template()


def _ensure_shelf(grid, side: StorageModuleSide, shelf_idx: int):
	shelf = _find_shelf(grid, side, shelf_idx)

	if shelf is not None:
		return shelf

	template = _get_shelf_template(grid, side)
	new_shelf = Shelf(
		shelf_idx=shelf_idx,
		cells=[],
		divider_width=template.divider_width,
	)
	grid.get_side(side).append(new_shelf)

	return new_shelf


def _ensure_cell(grid, side: StorageModuleSide, shelf, cell_idx: int):
	cell = _find_cell(shelf, cell_idx)

	if cell is not None:
		return cell

	template = _get_cell_template(grid, side, shelf)
	new_cell = Cell(
		cell_idx=cell_idx,
		status=CellStatus.AVAILABLE,
		item=None,
		calibration_point=None,
		dimensions=template.dimensions.model_copy(deep=True),
	)
	shelf.cells.append(new_cell)

	return new_cell


async def _move_tool_to_coordinate(
	worker,
	coord: AxisCoordinate,
	*,
	side_name: StorageModuleSide,
	warnings: Optional[list[str]] = None,
) -> PositionResponse:
	global _current_position

	tool = worker._robot._tool
	global _iobox_session_position, _iobox_retracted_y_anchor
	_iobox_session_position = None
	_iobox_retracted_y_anchor = None

	try:
		async with manual_motion_guard("calibration_move", worker=worker):
			await _clear_motors_for_move(tool, gantry=True, gripper=True, stage=True, rotation=True)
			await tool.move_facing(coord, RotatePosition.FRONT if coord.s == 0 else RotatePosition.BACK)

			if tool._mg is not None:
				grip_ext = await tool.get_param("Z_EXTENSION_PLACE")
				if grip_ext is not None:
					grip_rpm = await tool.get_param("Z_MOVE_RPM")
					grip_accel = await tool.get_param("Z_MOVE_ACCEL")
					target_z = grip_ext + coord.z_offset
					await tool._mg.move_to_position(target_z, rpm=grip_rpm, accel=grip_accel)
	except (MotorError, HardwareMotorError, ToolError) as e:
		await _raise_motor_error(worker, "robot_move_to_cell_failed", e)

	slide_extension = await _get_current_stage_extension(tool)

	warnings_payload = warnings if warnings else None
	_current_position = PositionResponse(
		x=coord.x,
		y=coord.y,
		z_offset=coord.z_offset,
		slide_extension=slide_extension,
		warnings=warnings_payload,
	)

	return _current_position


async def _build_clamped_manual_coordinate(tool, request: MovePositionRequest) -> tuple[AxisCoordinate, list[str]]:
	warnings: list[str] = []
	x = request.x
	y = request.y
	z_offset = request.z_offset

	if tool._mx is not None:
		x = _clamp_motor_value(x, tool._mx, "X axis", warnings)

	if tool._my is not None:
		y = _clamp_motor_value(y, tool._my, "Y axis", warnings)

	if tool._mg is not None:
		grip_ext = await tool.get_param("Z_EXTENSION_PLACE")

		if grip_ext is not None:
			target_z = _clamp_motor_value(grip_ext + z_offset, tool._mg, "Z axis", warnings)
			z_offset = target_z - grip_ext

	return (
		AxisCoordinate(
			x=x,
			y=y,
			s=_side_to_s(request.side),
			z_offset=z_offset,
		),
		warnings,
	)


def _get_stage_limit(tool) -> float:
	if tool._ms is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
	return tool._ms._params.lim


def _get_stage_limit_from_config(config) -> Optional[float]:
	try:
		stage_motor = config.robot.tool.motors.by_name(MotorName.STAGE)
	except KeyError:
		return None
	return stage_motor.lim


def _validate_stage_target(value: float, limit: float, label: str) -> None:
	if value < 0 or value > limit:
		raise api_error(status.HTTP_400_BAD_REQUEST, "value_out_of_range", "", {"field": label, "limit": limit, "value": value})


@router.get(
    "/status",
    response_model=CalibrationStatusResponse,
    summary="Read calibration readiness",
    responses=response_docs(errors=(401, 409, 503)),
)
async def get_calibration_status() -> CalibrationStatusResponse:
	"""Read calibration readiness.

	Reports whether homing is required and which axes need it. Does not home or move the
	robot. Use this before a calibration procedure.
	"""
	worker = await get_robot_worker_or_503()

	return CalibrationStatusResponse(
		needs_home=worker.needs_home(),
		needs_home_reason=worker.needs_home_reason(),
		needs_home_axes=worker.needs_home_axes(),
	)


@router.get(
    "/storage",
    summary="Read the calibration grid",
    responses=response_docs(model=StorageGrid, errors=(401, 409, 503)),
)
async def get_storage():
	"""Read the calibration grid.

	Returns the storage grid used by calibration, including per-cell calibration points.
	This is geometry, not a command result or a live inventory snapshot.
	"""
	worker = await get_robot_worker_or_503()

	grid = worker._robot._grid
	return grid.model_dump()


@router.get(
    "/laser/read",
    response_model=LaserReadingResponse,
    summary="Read laser distance",
    responses=response_docs(errors=(401, 409, 503)),
)
async def read_laser() -> LaserReadingResponse:
	"""Read laser distance.

	Returns the current laser distance in millimeters. Requires an initialized robot; a
	failed read returns `503`. Does not start an automatic calibration session.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	try:
		distance_mm = await worker._robot.get_laser_distance()
	except Exception as exc:
		raise hardware_api_error(
			exc,
			status.HTTP_503_SERVICE_UNAVAILABLE,
			"laser_read_failed",
			"",
		) from exc

	return LaserReadingResponse(distance_mm=float(distance_mm))


@router.get(
    "/laser/status",
    response_model=LaserAutoCalibrationSnapshot,
    summary="Read automatic calibration progress",
    responses=response_docs(errors=(401, 409, 503)),
)
async def get_laser_auto_calibration_status() -> LaserAutoCalibrationSnapshot:
	"""Read automatic calibration progress.

	Returns the current automatic laser-calibration snapshot, including scope and progress.
	Does not start or abort a session.
	"""
	manager = get_laser_auto_calibration_manager()
	return await manager.get_snapshot()


@router.post(
    "/laser/abort",
    dependencies=[ROBOT_CONTROL],
    response_model=LaserAutoCalibrationSnapshot,
    summary="Abort automatic laser calibration",
    responses=response_docs(errors=(401, 403, 409, 503)),
)
async def abort_laser_auto_calibration() -> LaserAutoCalibrationSnapshot:
	"""Abort automatic laser calibration.

	Requests cancellation of the active automatic calibration session and returns its
	snapshot. A state conflict returns `409`; inspect the snapshot before starting another
	operation.
	"""
	manager = get_laser_auto_calibration_manager()

	try:
		return await manager.abort()
	except RuntimeError as exc:
		raise api_error(status.HTTP_409_CONFLICT, "laser_calibration_not_running") from exc


class LaserZStallSetting(BaseModel):
	enabled: bool


@router.get(
    "/laser/z-stall",
    response_model=LaserZStallSetting,
    summary="Read the grip edge z setting",
    responses=response_docs(errors=(401,)),
)
async def get_laser_z_stall_setting() -> LaserZStallSetting:
	"""Read the grip edge z setting.

	Returns whether automatic calibration sets each cell's z from where the gripper starts to
	grip it. The setting belongs to the machine (`robot.grid.scan.z_stall_anchor_enabled`, named
	for the contact probe it replaced), not to a run.
	"""
	return LaserZStallSetting(enabled=get_root_config().robot.grid.scan.z_stall_anchor_enabled is True)


@router.post(
    "/laser/z-stall",
    dependencies=[ROBOT_CONTROL],
    response_model=LaserZStallSetting,
    summary="Save the grip edge z setting",
    responses=response_docs(errors=(401, 403, 409)),
)
async def save_laser_z_stall_setting(request: LaserZStallSetting) -> LaserZStallSetting:
	"""Save the grip edge z setting.

	Persists `robot.grid.scan.z_stall_anchor_enabled`. When enabled, every later automatic
	side or module calibration steps each cell's z until the gripper
	grips it and sets the cell's z just past that edge. Returns `409` while automatic calibration runs. Does not move.
	"""
	await ensure_laser_auto_calibration_not_running()

	config = get_root_config().model_copy(deep=True)
	config.robot.grid.scan.z_stall_anchor_enabled = request.enabled
	save_root_config(config)

	return LaserZStallSetting(enabled=request.enabled)


TERMINAL_LASER_AUTO_CALIBRATION_STATES = {"completed", "failed", "cancelled"}


@router.get(
    "/laser/stream",
    dependencies=[ROBOT_CONTROL],
    summary="Start or observe automatic laser calibration",
    responses=response_docs(
        errors=(400, 401, 403, 409, 503),
        existing=stream_docs(
            "text/event-stream",
            "Automatic calibration snapshots encoded as JSON in SSE data frames. GET may start motion unless subscribe_only=true.",
            None,
        ),
    ),
    response_class=Response,
)
async def stream_laser_auto_calibration(
	request: Request,
	side: StorageModuleSide | None = None,
	shelf_idx: int | None = None,
	cell_idx: int | None = None,
	mode: Literal["all", "both"] | None = None,
	include_gripper_calibration: bool | None = None,
	hold_y_enabled: bool | None = None,
	expect_all: bool = False,
	trays_returned: bool = False,
	subscribe_only: bool = False,
) -> EventSourceResponse:
	"""Start or observe automatic laser calibration.

	**This GET can start physical motion.** With the default `subscribe_only=false`, starts
	or joins an automatic calibration session for the supplied scope. Set
	`subscribe_only=true` to observe without starting one. Conflicting scopes or a busy
	robot return `409`; invalid scope returns `400`.

	Returns Server-Sent Events with JSON calibration snapshots. A client disconnect
	unsubscribes that client; use the abort endpoint to stop the session. Do not infer
	cancellation from a closed connection. Optional scope parameters select cells or
	both sides. `include_gripper_calibration=true`
	(side and module runs only) first sets the gripper open position on one tray of each side,
	before the grip-edge sweep that depends on it. `hold_y_enabled=false` parks
	Y on its brake between moves instead of holding it energised for the session. Every run
	applies each side's learned laser-to-gripper offset and depth constant. A side that has not
	learned them yet learns them on a side or module run, from its stored grid when that agrees
	with the scan, else from its first empty hand-calibrated cell (keep manual; 0:0 before others), which such
	a side must have before the run starts; a shelf or cell rescan of such a side is refused. A
	side or module run always ends with the scanned grid applied. When the scan finds the
	side's layout unchanged (at most 2 cells new, gone or moved more than 10mm) cells keep their
	sizes and statuses; otherwise every cell is unsized and the side's item locations and
	multi-item bins are cleared, recorded under the calibration debug directory, for the
	operator to restore. The run returns `400` before moving when a side lacks that reference
	cell, a tool parameter the apply reads, or any z source (a learned depth constant or a
	configured z model), or when an unlearned z model is pinned to another Z_EXTENSION_PLACE.
	A shelf rescan applies the same z model checks to a model it has, and keeps the stored z
	when the side has none.

	`expect_all=true` (shelf and cell runs) saves the result only when every stored tray was found
	near its place, and keeps their sizes; the snapshot's `rescan` says what was found. The
	run then needs every tray and bin in its scope in place; `trays_returned=true` says that those
	recorded as out were put back, which is recorded once the scan found them. Returns `409` when the layout does
	not allow the run: a side run while one of its shelves needs recalibration or a tray is out, a
	cell run on a cell that needs recalibration.
	"""
	requested_scope = _build_laser_auto_calibration_scope(
		side,
		shelf_idx,
		cell_idx,
		mode,
		include_gripper_calibration,
		expect_all,
	).model_copy(
		update={
			"hold_y_enabled": hold_y_enabled is not False,
			"trays_returned": trays_returned and expect_all,
		}
	)
	manager = get_laser_auto_calibration_manager()
	is_active = await manager.is_active()

	if is_active is False and subscribe_only is False:
		try:
			worker = await get_robot_worker()
		except ValueError:
			raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "robot_not_initialized", "") from None

		_ensure_ready(worker)

		if getattr(worker, "_current_command", None) is not None:
			raise api_error(status.HTTP_409_CONFLICT, "robot_busy", "")

		if requested_scope.mode in ("all", "both") or requested_scope.side == StorageModuleSide.BACK:
			_ensure_fridge_ready(worker, StorageModuleSide.BACK)

		async with AsyncSessionLocal() as session:
			await ensure_calibration_allowed(session, worker, requested_scope)

		try:
			# Reserve laser motion under the same gate as bin workflow creation.
			# The manager records its task synchronously before this gate is released.
			await manager.ensure_session_started(worker, requested_scope)
		except RuntimeError as exc:
			raise api_error(status.HTTP_409_CONFLICT, "laser_calibration_scope_conflict") from exc
		except ValueError as exc:
			raise api_error(status.HTTP_400_BAD_REQUEST, "laser_scope_invalid", "") from exc
	else:
		snapshot = await manager.get_snapshot()

		# Watching does not care how strictly the run judges its result.
		ignored = {"expect_all", "trays_returned"} if subscribe_only is True else set()
		if snapshot.requested_scope.model_dump(exclude=ignored) != requested_scope.model_dump(exclude=ignored):
			raise api_error(status.HTTP_409_CONFLICT, "laser_calibration_scope_conflict")

	queue, initial_snapshot = await manager.subscribe()

	async def event_generator():
		try:
			yield {
				"event": "snapshot",
				"data": initial_snapshot.model_dump_json(),
			}
			if initial_snapshot.state in TERMINAL_LASER_AUTO_CALIBRATION_STATES:
				return

			while True:
				if await request.is_disconnected() is True:
					break

				try:
					snapshot = await asyncio.wait_for(queue.get(), timeout=1.0)
				except asyncio.TimeoutError:
					continue

				yield {
					"event": "snapshot",
					"data": snapshot.model_dump_json(),
				}

				if snapshot.state in TERMINAL_LASER_AUTO_CALIBRATION_STATES:
					break
		finally:
			await manager.unsubscribe(queue)

	return EventSourceResponse(
		event_generator(),
		ping=15,
		send_timeout=30,
		headers={"Cache-Control": "no-cache"},
	)


@router.post(
    "/move",
    dependencies=[ROBOT_CONTROL],
    response_model=PositionResponse,
    summary="Move to a cell calibration point",
    responses=response_docs(errors=(400, 401, 403, 409, 503)),
)
@serialize_calibration_state
async def move_to_cell(request: MoveRequest) -> PositionResponse:
	"""Move to a cell calibration point.

	Moves the tool to the selected side and zero-based shelf/cell calibration point. Returns
	the current calibration position. A cell without a point returns `400`. Starts the
	position context used by subsequent jog operations.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	grid = worker._robot._grid

	side_enum = request.side
	shelf = _get_shelf(grid, side_enum, request.shelf_idx)
	cell = _get_cell(shelf, request.cell_idx)

	if cell.calibration_point is None:
		raise api_error(status.HTTP_400_BAD_REQUEST, "cell_not_calibrated", "")

	async with AsyncSessionLocal() as session:
		await ensure_cell_position_current(session, (side_enum.value, request.shelf_idx, request.cell_idx))

	cal_point = cell.calibration_point

	coord = AxisCoordinate(
		x=cal_point.x,
		y=cal_point.y,
		s=_side_to_s(request.side),
		z_offset=cal_point.z_offset,
	)

	return await _move_tool_to_coordinate(worker, coord, side_name=request.side)


@router.post(
    "/move/position",
    dependencies=[ROBOT_CONTROL],
    response_model=PositionResponse,
    summary="Move to a calibration coordinate",
    responses=response_docs(errors=(401, 403, 409, 503)),
)
@serialize_calibration_state
async def move_to_position(request: MovePositionRequest) -> PositionResponse:
	"""Move to a calibration coordinate.

	Moves the tool to the supplied coordinate in millimeters and establishes the calibration
	position context. The response may include warnings for adjusted coordinates. Requires
	available hardware and exclusive manual-motion access.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)
	tool = worker._robot._tool

	coord, warnings = await _build_clamped_manual_coordinate(tool, request)

	return await _move_tool_to_coordinate(worker, coord, side_name=request.side, warnings=warnings)


@router.post(
    "/jog",
    dependencies=[ROBOT_CONTROL],
    response_model=PositionResponse,
    summary="Jog the active calibration position",
    responses=response_docs(errors=(400, 401, 403, 409, 500, 503)),
)
@serialize_calibration_state
async def jog_axis(request: JogRequest) -> PositionResponse:
	"""Jog the active calibration position.

	Moves the selected axis by signed `delta` millimeters and updates the in-memory
	calibration position. Move to a cell or position first; otherwise returns `400`. Changes
	are not persisted until saved.
	"""
	global _current_position

	await ensure_laser_auto_calibration_not_running()

	if _current_position is None:
		raise api_error(status.HTTP_400_BAD_REQUEST, "calibration_session_required", "")

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool

	x_limit = tool._mx._params.lim if tool._mx is not None else 1000
	y_limit = tool._my._params.lim if tool._my is not None else 1500
	stage_limit = tool._ms._params.lim if tool._ms is not None else 75

	new_x = _current_position.x
	new_y = _current_position.y
	new_z = _current_position.z_offset
	new_slide = _current_position.slide_extension
	warnings: list[str] = []

	try:
		async with manual_motion_guard("calibration_jog", worker=worker):
			if request.axis == "x":
				if tool._mx is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gantry=True)
				new_x = _clamp_value(new_x + request.delta, x_limit, "X axis", warnings)
				await tool._mx.move_to_position(new_x)
			elif request.axis == "y":
				if tool._my is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gantry=True)
				new_y = _clamp_value(new_y + request.delta, y_limit, "Y axis", warnings)
				with await _calibration_y_jog_scope(tool, new_y):
					await tool._my.move_to_position(new_y)
			elif request.axis == "z":
				if tool._mg is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gripper=True)
				grip_ext = await tool.get_param("Z_EXTENSION_PLACE")
				if grip_ext is None:
					raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "z_place_extension_missing")
				current_gripper_pos = grip_ext + _current_position.z_offset
				z_limit = tool._mg._params.lim
				new_gripper_pos = _clamp_value(current_gripper_pos + request.delta, z_limit, "Z axis", warnings)
				new_z = new_gripper_pos - grip_ext
				grip_rpm = await tool.get_param("Z_MOVE_RPM")
				grip_accel = await tool.get_param("Z_MOVE_ACCEL")
				await tool._mg.move_to_position(new_gripper_pos, rpm=grip_rpm, accel=grip_accel)
			elif request.axis == "stage":
				if tool._ms is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, stage=True)
				new_slide = _clamp_value(new_slide + request.delta, stage_limit, "stage", warnings)
				await tool._ms.move_to_position(new_slide)
	except (MotorError, HardwareMotorError, RotationClearanceError, YAxisClearanceError) as e:
		if isinstance(e, RotationClearanceError):
			logger.warning("Calibration jog refused", exc_info=e)
			await _raise_motor_error(worker, "rotation_tool_not_clear", e)
		if isinstance(e, YAxisClearanceError):
			logger.warning("Calibration jog refused", exc_info=e)
			await _raise_motor_error(worker, "axis_jog_failed", e)
		axes: Optional[list[str]] = None
		if request.axis == "z":
			axes = [MotorName.Z_AXIS]
		elif request.axis == "stage":
			axes = [MotorName.STAGE]
		await _raise_motor_error(worker, "axis_jog_failed", e, axes=axes)
	except ToolError as e:
		# A motor abort check (motion invariant, grip latch) raises unwrapped: classify it so only
		# the axes the trip invalidated need homing.
		await _raise_motor_error(worker, "axis_jog_failed", e)

	warnings_payload = warnings if warnings else None
	_current_position = PositionResponse(
		x=new_x,
		y=new_y,
		z_offset=new_z,
		slide_extension=new_slide,
		warnings=warnings_payload,
	)

	return _current_position


@router.post(
    "/test",
    dependencies=[ROBOT_CONTROL],
    summary="Test a cell pick or place",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
@serialize_calibration_state
async def test_gripper(request: TestRequest):
	"""Test a cell pick or place.

	Picks the tray at the selected cell and places it back on physical hardware. Tray homes
	are supported; disabled or maintenance cells are rejected. This tests motion without
	saving new calibration coordinates. To queue many cells without
	depending on the browser tab staying active, use the cell test queue.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	await _perform_quick_test(worker, _build_test_location(request))
	return {"success": True}


async def _perform_quick_test(worker, location: StorageModuleCellLocation) -> None:
	"""Run one cell gripper test; shared by the single-cell endpoint and the test queue."""
	global _current_position

	_ensure_ready(worker)

	grid = worker._robot._grid

	await _ensure_cell_is_testable(grid, location, allow_tray_home=True)

	coordinate = _coordinate_or_400(grid, location)
	_ensure_fridge_ready(worker, location.side)

	tool = worker._robot._tool

	async with manual_motion_guard("calibration_test_gripper", worker=worker):
		try:
			await _clear_motors_for_move(tool, gantry=True, gripper=True, stage=True, rotation=True)
			await tool.retract()
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "tool_retract_failed", e)

		coord = coordinate
		_current_position = PositionResponse(
			x=coord.x,
			y=coord.y,
			z_offset=coord.z_offset,
			slide_extension=await _get_current_stage_extension(tool),
		)

		try:
			if side_fridge(worker._robot, location.side) is None:
				await tool.pick(coord)
				await tool.place(coord)
			else:
				await worker._robot._access_storage_cell("pick", coord, location, loaded=True)
				await worker._robot._access_storage_cell("place", coord, location, loaded=True)
		except FridgeSafetyError as e:
			logger.warning("Fridge door move refused", exc_info=e)
			raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from e
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "cell_test_failed", e)




GRIP_PROBE_MAX_POINTS = 24
GRIP_PROBE_MAX_DEVIATION_MM = 5.0


class GripProbeRequest(TestRequest):
	z_offsets: list[FiniteFloat] = Field(min_length=1, max_length=GRIP_PROBE_MAX_POINTS)


class GripProbePoint(BaseModel):
	z_offset: float
	gripped: bool
	object: str
	position: int
	current: int
	state: str


@router.post(
    "/grip-probe",
    dependencies=[ROBOT_CONTROL],
    response_model=list[GripProbePoint],
    summary="Read the gripper's object detection across z offsets at a cell",
    responses=response_docs(errors=(400, 401, 403, 409, 503)),
)
@serialize_calibration_state
async def grip_probe(request: GripProbeRequest) -> list[GripProbePoint]:
	"""Read the gripper's object detection across z offsets at a cell.

	Engineering diagnostic for finding a cell's working z window. At each z the tool extends
	empty as a pick does, splays the fingers and records what the gripper reports, then closes
	the fingers before retracting, so a tray is never withdrawn or dragged. Each z must lie
	within 5mm of the cell's stored z. Moves hardware; does not save calibration.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	location = _build_test_location(request)
	grid = worker._robot._grid

	await _ensure_cell_is_testable(grid, location, allow_tray_home=True)

	coordinate = _coordinate_or_400(grid, location)

	far = [z for z in request.z_offsets if abs(float(z) - float(coordinate.z_offset)) > GRIP_PROBE_MAX_DEVIATION_MM]

	if far:
		raise api_error(
			status.HTTP_400_BAD_REQUEST,
			"z_offset_deviation",
			"",
			{
				"limit": f"{GRIP_PROBE_MAX_DEVIATION_MM:.0f}",
				"reference": f"{coordinate.z_offset:.2f}",
				"offsets": ", ".join(f"{z:g}" for z in far),
			},
		)

	_ensure_fridge_ready(worker, location.side)

	tool = worker._robot._tool
	target_position = RotatePosition.FRONT if coordinate.s == 0 else RotatePosition.BACK
	points: list[GripProbePoint] = []

	async with manual_motion_guard("calibration_grip_probe", worker=worker):
		try:
			await _clear_motors_for_move(tool, gantry=True, gripper=True, stage=True, rotation=True)
			await tool.retract()
			await tool._gs.safe_open()

			async with fridge_door_session(side_fridge(worker._robot, location.side)) as door:
				if door is not None:
					await door.open_for_x(coordinate.x)

				await tool.move_facing(coordinate, target_position)

				for z_offset in request.z_offsets:
					state = await probe_grip_at(tool, coordinate, z_offset)
					points.append(
						GripProbePoint(
							z_offset=float(z_offset),
							gripped=bool(state.gripped and not state.dropped),
							object=state.obj.name,
							position=int(state.position),
							current=int(state.current),
							state=str(state),
						)
					)
		except FridgeSafetyError as e:
			logger.warning("Fridge door move refused", exc_info=e)
			raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from e
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "grip_probe_failed", e, params={"count": len(points)})

	return points


class GripperOpenPositionRequest(BaseModel):
	side: Optional[StorageModuleSide] = Field(
		None, description="Measure on this side only; omit to measure both sides."
	)


@router.post(
    "/gripper/open-position",
    dependencies=[ROBOT_CONTROL],
    response_model=LaserAutoCalibrationGripperResult,
    summary="Measure and set the gripper open position on a tray of each side",
    responses=response_docs(errors=(400, 401, 403, 409, 500, 503)),
)
@serialize_calibration_state
async def calibrate_gripper_open_position_route(request: GripperOpenPositionRequest) -> LaserAutoCalibrationGripperResult:
	"""Measure and set the gripper open position on a tray of each side.

	At each side's lowest-shelf, leftmost calibrated cell holding an empty tray, at its own z, the fingers splay fully open
	twice to read where the tray's hole stops them; the open position (gripper preset 1) is set
	that many counts more open than the widest stop, checked with one more splay per side, and
	saved to robot.tool.gripper.open_position without a restart. Moves hardware. A side without
	a steady grip (an empty cell, a multi-item bin) is reported in `skipped`; `applied` is false
	when nothing was measured or the check splay gave no grip, and the drive then keeps its
	previous value.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool

	if tool.is_grip_detection_enabled is not True:
		raise api_error(status.HTTP_400_BAD_REQUEST, "grip_detection_disabled", "")

	grid = worker._robot._grid
	sides = [StorageModuleSide.FRONT, StorageModuleSide.BACK] if request.side is None else [request.side]

	for side in sides:
		_ensure_fridge_ready(worker, side)

	async with AsyncSessionLocal() as session:
		excluded = await ungrippable_cell_locations(session) | door_blocked_cell_locations(worker._robot)

	if not any(gripper_probe_cell(grid, side, excluded) is not None for side in sides):
		raise api_error(status.HTTP_400_BAD_REQUEST, "gripper_probe_cell_missing", "")

	async with manual_motion_guard("calibration_gripper_open_position", worker=worker):
		try:
			await _clear_motors_for_move(tool, gantry=True, gripper=True, stage=True, rotation=True)
			await tool.retract()
			return await calibrate_gripper_open_position(worker, sides)
		except FridgeSafetyError as e:
			logger.warning("Fridge door move refused", exc_info=e)
			raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from e
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "gripper_open_position_failed", e)
			raise


@router.post(
    "/test/cycle",
    dependencies=[ROBOT_CONTROL],
    summary="Test an IO transfer cycle",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 500, 503)),
)
async def test_cycle(request: TestRequest):
	"""Test an IO transfer cycle.

	Runs the IO pick/place cycle for the selected calibration cell. Tray homes are supported;
	disabled or maintenance cells are rejected. This moves the tool through the IO box; use
	only with the physical setup prepared for the test. Does not save calibration. To queue
	many cells without depending on the browser tab staying active, use the cell test queue.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	await _perform_cycle_test(worker, _build_test_location(request))
	return {"success": True}


async def _perform_cycle_test(worker, location: StorageModuleCellLocation) -> None:
	"""Run one IO transfer cycle test; shared by the single-cell endpoint and the test queue."""
	_ensure_ready(worker)

	robot = worker._robot
	tool = robot._tool
	grid = robot._grid

	cell = await _ensure_cell_is_testable(grid, location)

	coordinate = _coordinate_or_400(grid, location)

	initial_item = cell.item.model_copy(deep=True) if cell.item is not None else None
	is_initially_occupied = cell.status == CellStatus.OCCUPIED
	cycle_item = initial_item

	if is_initially_occupied is False:
		cycle_item = _build_cycle_test_item(cell, location)

	async with manual_motion_guard("calibration_test_cycle", worker=worker):
		try:
			await _clear_motors_for_move(tool, gantry=True, gripper=True, stage=True, rotation=True)
			# An aborted cycle test can leave the tool extended; io_place/io_pick rotate before
			# they retract, so the rotation clearance guard would reject the whole cycle. A tray
			# left gripped from an aborted run comes in with the retract, which is what every
			# other recovery path in this file already does.
			await _retract_tool_for_move(tool, worker)

			await robot.io_place(coordinate)
			grid.clear_item(location)

			await robot.io_pick(coordinate)
			grid.store_item(location, cycle_item)

			grid.save()
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "cell_test_failed", e)
		except HTTPException:
			# The pre-retract already answered a motor fault with 409 and needs_home.
			raise
		except Exception as exc:
			raise api_error(
				status.HTTP_500_INTERNAL_SERVER_ERROR,
				"calibration_test_failed",
				"",
			) from exc


MAX_TEST_QUEUE_CELLS = 256


class TestQueueCell(BaseModel):
	shelf_idx: int = Field(ge=0)
	cell_idx: int = Field(ge=0)


class TestQueueRequest(BaseModel):
	side: StorageModuleSide
	mode: Literal["quick", "cycle"]
	cells: list[TestQueueCell] = Field(min_length=1, max_length=MAX_TEST_QUEUE_CELLS)


class TestQueueSnapshot(BaseModel):
	state: Literal["idle", "running", "completed", "failed", "cancelled"] = "idle"
	job_id: Optional[str] = None
	side: Optional[str] = None
	mode: Optional[Literal["quick", "cycle"]] = None
	total: int = 0
	completed: int = 0
	current: Optional[TestQueueCell] = None
	failed: Optional[TestQueueCell] = None
	error: Optional[str] = None
	code: Optional[str] = None
	correlation_id: Optional[str] = None
	started_at: Optional[str] = None
	updated_at: Optional[str] = None


# The per-cell walk lives here instead of the browser so a frozen or throttled
# background tab cannot stall the queue mid-walk. One job at a time; the motion
# guard and cell checks inside each test still apply per cell.
_test_queue_lock = asyncio.Lock()
_test_queue_task: Optional[asyncio.Task[None]] = None
_test_queue_snapshot = TestQueueSnapshot()
_test_queue_abort_requested = False


def _test_queue_now_iso() -> str:
	return datetime.now(timezone.utc).isoformat()


async def _publish_test_queue_event(
	worker,
	snapshot: TestQueueSnapshot,
	cell: Optional[TestQueueCell] = None,
	ok: Optional[bool] = None,
) -> None:
	payload: dict[str, Any] = {
		"kind": "calibration_test_queue",
		"payload": snapshot.model_dump(),
	}
	if cell is not None:
		payload["payload"]["cell"] = cell.model_dump()
		payload["payload"]["ok"] = ok
	try:
		await worker.publish_event(payload)
	except Exception:
		# A failed publish must not stall the walk; the snapshot endpoint still
		# carries the state and the stream replays from the durable log.
		logger.warning("Failed to publish calibration_test_queue event", exc_info=True)


async def _finish_test_queue(
	worker,
	snapshot: TestQueueSnapshot,
	state: Literal["completed", "failed", "cancelled"],
	failed: Optional[TestQueueCell] = None,
	error: Optional[str] = None,
	code: Optional[str] = None,
) -> None:
	snapshot.state = state
	snapshot.current = None
	snapshot.failed = failed
	snapshot.error = error
	snapshot.code = code
	# The task inherited the start request's context, so this is the ref its log lines carry.
	snapshot.correlation_id = correlation_id_var.get() if code is not None else None
	snapshot.updated_at = _test_queue_now_iso()
	await _publish_test_queue_event(worker, snapshot)


async def _run_cell_test_queue(
	worker,
	snapshot: TestQueueSnapshot,
	locations: list[StorageModuleCellLocation],
) -> None:
	for location in locations:
		if _test_queue_abort_requested:
			await _finish_test_queue(worker, snapshot, "cancelled")
			return

		cell = TestQueueCell(shelf_idx=location.shelf_idx, cell_idx=location.cell_idx)
		snapshot.current = cell

		error: Optional[str] = None
		code: Optional[str] = None
		try:
			if snapshot.mode == "quick":
				async with _calibration_state_lock:
					await ensure_laser_auto_calibration_not_running()
					await _perform_quick_test(worker, location)
			else:
				await ensure_laser_auto_calibration_not_running()
				await _perform_cycle_test(worker, location)
		except HTTPException as exc:
			# The body a client would get: one sentence and a code, no needs-home reason.
			detail = standardize_http_detail(exc)
			if not isinstance(detail, dict):
				detail = error_detail("", "error")
			code, error = str(detail["code"]), str(detail["message"])
			# The test helpers raise the HTTP error `from` the failure, and no HTTP handler
			# sees it here.
			logger.warning("calibration test queue cell failed: %s", error, exc_info=exc.__cause__ or exc)
		except Exception as exc:
			logger.error("calibration test queue cell failed", exc_info=True)
			code, error = internal_error_detail(exc)

		snapshot.completed += 1
		snapshot.current = None
		snapshot.updated_at = _test_queue_now_iso()

		if error is not None:
			await _finish_test_queue(worker, snapshot, "failed", failed=cell, error=error, code=code)
			return

		await _publish_test_queue_event(worker, snapshot, cell, True)

	await _finish_test_queue(worker, snapshot, "completed")


@router.post(
    "/test/queue",
    dependencies=[ROBOT_CONTROL],
    response_model=TestQueueSnapshot,
    summary="Start a server-side calibration test queue",
    responses=response_docs(errors=(400, 401, 403, 409, 503)),
)
async def start_cell_test_queue(request: TestQueueRequest) -> TestQueueSnapshot:
	"""Start a server-side calibration test queue.

	Walks the given cells one at a time in the given order on the server, running the quick
	or cycle test for each, and stops at the first failure. Progress and the terminal state
	are published as `calibration_test_queue` events on `/api/robot/events`; the current
	state is also readable at `GET /api/calibration/test/queue`. Requires `robot:control`;
	returns `409` while another test queue is running.
	"""
	global _test_queue_task, _test_queue_snapshot, _test_queue_abort_requested

	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	async with _test_queue_lock:
		if _test_queue_task is not None and _test_queue_task.done() is False:
			raise api_error(status.HTTP_409_CONFLICT, "calibration_test_running", "")

		_test_queue_abort_requested = False
		now = _test_queue_now_iso()
		snapshot = TestQueueSnapshot(
			state="running",
			job_id=uuid4().hex,
			side=request.side.value,
			mode=request.mode,
			total=len(request.cells),
			started_at=now,
			updated_at=now,
		)
		_test_queue_snapshot = snapshot
		locations = [
			StorageModuleCellLocation(
				side=request.side,
				shelf_idx=cell.shelf_idx,
				cell_idx=cell.cell_idx,
			)
			for cell in request.cells
		]
		_test_queue_task = asyncio.create_task(
			_run_cell_test_queue(worker, snapshot, locations)
		)

	return snapshot.model_copy(deep=True)


@router.get(
    "/test/queue",
    response_model=TestQueueSnapshot,
    summary="Read the calibration test queue state",
    responses=response_docs(model=TestQueueSnapshot, errors=(401, 403)),
)
async def get_cell_test_queue() -> TestQueueSnapshot:
	"""Read the calibration test queue state.

	Returns the current or most recent queue snapshot; `state` is `idle` until the first
	queue starts on this process. Clients resuming a backgrounded or reloaded page use this
	to catch up between `calibration_test_queue` events.
	"""
	return _test_queue_snapshot.model_copy(deep=True)


@router.post(
    "/test/queue/abort",
    dependencies=[ROBOT_CONTROL],
    response_model=TestQueueSnapshot,
    summary="Abort the calibration test queue",
    responses=response_docs(model=TestQueueSnapshot, errors=(401, 403, 409)),
)
async def abort_cell_test_queue() -> TestQueueSnapshot:
	"""Abort the calibration test queue.

	Requests cancellation before the next cell; the cell currently moving finishes first,
	matching the single-cell tests. The queue publishes a `cancelled` terminal event once
	it stops. Requires `robot:control`; returns `409` when no queue is running.
	"""
	global _test_queue_abort_requested

	if _test_queue_task is None or _test_queue_task.done() is True:
		raise api_error(status.HTTP_409_CONFLICT, "calibration_test_not_running", "")

	_test_queue_abort_requested = True
	return _test_queue_snapshot.model_copy(deep=True)


def _validate_saved_dimensions(dimensions: Dimensions) -> None:
	for field, value in (
		("width", dimensions.width),
		("height", dimensions.height),
		("length", dimensions.length),
	):
		if not value > 0:
			raise api_error(status.HTTP_400_BAD_REQUEST, "dimension_field_invalid", "", {"field": field})


@router.post(
    "/save",
    dependencies=[ROBOT_CONTROL],
    summary="Save a cell calibration point",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
async def save_calibration(request: SaveRequest):
	"""Save a cell calibration point.

	Persists coordinates, optional status, manual marker, and dimensions for the selected
	cell. Tray homes allow coordinate, manual-marker, status, and dimension updates.
	Invalid status returns `400`.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	grid = worker._robot._grid
	_validate_non_negative_index(request.shelf_idx, "shelf number")
	_validate_non_negative_index(request.cell_idx, "cell number")

	new_status = None
	if request.status is not None:
		try:
			new_status = CellStatus(request.status)
		except ValueError:
			raise api_error(status.HTTP_400_BAD_REQUEST, "cell_status_choice_invalid")

	# Read tray homes before changing anything, so a coordinate save cannot silently
	# change the cell a checked-out tray returns to.
	async with AsyncSessionLocal() as session:
		reserved_homes = await reserved_bin_locations(session)
	if (request.side.value, request.shelf_idx, request.cell_idx) in reserved_homes:
		try:
			grid.get_cell(StorageModuleCellLocation(
				side=request.side, shelf_idx=request.shelf_idx, cell_idx=request.cell_idx
			))
		except (IndexError, ValueError) as exc:
			raise api_error(409, "bin_home_missing", "") from exc

	side_enum = request.side
	shelf = _ensure_shelf(grid, side_enum, request.shelf_idx)

	if request.dimensions is not None:
		_validate_saved_dimensions(request.dimensions)

	cell = _ensure_cell(grid, side_enum, shelf, request.cell_idx)
	previous_point = cell.calibration_point

	# The z offset only means anything at the stage extension it is used at, so record that with
	# the coordinate. Keep the existing stamp when a save does not touch z, since a z nobody
	# re-measured belongs to the stage extension of its own save.
	captured_stage_mm = None if previous_point is None else previous_point.z_captured_at_stage_mm

	if previous_point is None or float(previous_point.z_offset) != float(request.z_offset):
		captured_stage_mm = await _shelf_stage_extension_mm(worker, request.side)

	cell.calibration_point = CalibrationCoordinate(
		x=request.x,
		y=request.y,
		s=_side_to_s(request.side),
		z_offset=request.z_offset,
		z_captured_at_stage_mm=captured_stage_mm,
	)

	if request.is_manual is not None:
		cell.is_manual = request.is_manual

	if request.dimensions is not None:
		cell.dimensions = request.dimensions.model_copy(deep=True)

	if new_status is not None:
		cell.status = new_status

	grid.save()

	async with AsyncSessionLocal() as session:
		if await mark_positions_current(session, [(side_enum.value, request.shelf_idx, request.cell_idx)]):
			await sync_robot_cell_locations(session, worker._robot)

	return {"success": True}


@router.post(
    "/home_tool_motors",
    dependencies=[ROBOT_CONTROL],
    response_model=CalibrationStatusResponse,
    summary="Home the tool stage and gripper",
    responses=response_docs(errors=(401, 403, 409, 503)),
)
async def home_tool_motors() -> CalibrationStatusResponse:
	"""Home the tool stage and gripper.

	Homes the stage and gripper motors, refreshes worker status, and returns remaining
	homing requirements. This moves hardware and is unavailable during automatic laser
	calibration.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	tool = worker._robot._tool

	if tool._ms is None or tool._mg is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "tool_motors_not_configured")

	try:
		async with manual_motion_guard(
			"calibration_home_tool_motors",
			worker=worker,
			allow_tray_on_tool=True,
			allow_stopped_recovery=True,
		):
			tool.clear_motion_trip()
			await tool.retract_held_fingers()
			await tool._ms.home()
			await tool._mg.home()
	except (MotorError, HardwareMotorError) as e:
		await _raise_motor_error(worker, "tool_motors_home_failed", e, axes=[MotorName.STAGE, MotorName.Z_AXIS])

	worker.clear_needs_home_axes([MotorName.STAGE, MotorName.Z_AXIS])
	_clear_matching_tool_motor_crash_state(worker, [MotorName.STAGE, MotorName.Z_AXIS])
	await worker.get_status_snapshot(force_refresh=True)

	return CalibrationStatusResponse(
		needs_home=worker.needs_home(),
		needs_home_reason=worker.needs_home_reason(),
		needs_home_axes=worker.needs_home_axes(),
	)


IOBoxPositionName = Literal["low", "high", "multi_item"]
IOBoxAxis = Literal["x", "y", "z", "stage"]

# Pickup low/high share one tool extension; the multi-item tray pose has its own.
IOBOX_POSITION_FIELDS: dict[str, dict[str, str]] = {
	"low": {"x": "pickup_low_x", "y": "pickup_low_y", "z": "z_extension", "stage": "stage_extension"},
	"high": {"x": "pickup_high_x", "y": "pickup_high_y", "z": "z_extension", "stage": "stage_extension"},
	"multi_item": {
		"x": "multi_item_x",
		"y": "multi_item_y",
		"z": "multi_item_z_extension",
		"stage": "multi_item_stage_extension",
	},
}


class IOBoxPositionResponse(BaseModel):
	pickup_low_x: float = Field(description="Position or extension in millimeters")
	pickup_low_y: float = Field(description="Position or extension in millimeters")
	pickup_high_x: float = Field(description="Position or extension in millimeters")
	pickup_high_y: float = Field(description="Position or extension in millimeters")
	z_extension: float = Field(description="Position or extension in millimeters")
	stage_extension: float = Field(description="Position or extension in millimeters")
	multi_item_x: float = Field(description="Position or extension in millimeters")
	multi_item_y: float = Field(description="Position or extension in millimeters")
	multi_item_z_extension: float = Field(description="Position or extension in millimeters")
	multi_item_stage_extension: float = Field(description="Position or extension in millimeters")
	warnings: Optional[list[str]] = None


IOBOX_CALIBRATION_DECIMAL_PLACES = 2


def _round_iobox_calibration_value(value: float) -> float:
	return round(float(value), IOBOX_CALIBRATION_DECIMAL_PLACES)


def _round_iobox_position(position: IOBoxPositionResponse) -> IOBoxPositionResponse:
	position.pickup_low_x = _round_iobox_calibration_value(position.pickup_low_x)
	position.pickup_low_y = _round_iobox_calibration_value(position.pickup_low_y)
	position.pickup_high_x = _round_iobox_calibration_value(position.pickup_high_x)
	position.pickup_high_y = _round_iobox_calibration_value(position.pickup_high_y)
	position.z_extension = _round_iobox_calibration_value(position.z_extension)
	position.stage_extension = _round_iobox_calibration_value(position.stage_extension)
	position.multi_item_x = _round_iobox_calibration_value(position.multi_item_x)
	position.multi_item_y = _round_iobox_calibration_value(position.multi_item_y)
	position.multi_item_z_extension = _round_iobox_calibration_value(position.multi_item_z_extension)
	position.multi_item_stage_extension = _round_iobox_calibration_value(position.multi_item_stage_extension)
	return position


class IOBoxJogRequest(BaseModel):
	position: IOBoxPositionName
	axis: IOBoxAxis
	delta: FiniteFloat = Field(description="Signed displacement in millimeters")


class IOBoxSaveRequest(BaseModel):
	pickup_low_x: FiniteFloat = Field(description="Position or extension in millimeters")
	pickup_low_y: FiniteFloat = Field(description="Position or extension in millimeters")
	pickup_high_x: FiniteFloat = Field(description="Position or extension in millimeters")
	pickup_high_y: FiniteFloat = Field(description="Position or extension in millimeters")
	z_extension: FiniteFloat = Field(description="Position or extension in millimeters")
	stage_extension: FiniteFloat = Field(description="Position or extension in millimeters")
	multi_item_x: FiniteFloat = Field(description="Position or extension in millimeters")
	multi_item_y: FiniteFloat = Field(description="Position or extension in millimeters")
	multi_item_z_extension: FiniteFloat = Field(description="Position or extension in millimeters")
	multi_item_stage_extension: FiniteFloat = Field(description="Position or extension in millimeters")


class IOBoxDoorPositionResponse(BaseModel):
	close: float
	open: float


class IOBoxDoorPositionRequest(BaseModel):
	close: float = Field(ge=0, le=1000)
	open: float = Field(gt=0, le=1000)


class IOBoxDoorMoveRequest(IOBoxDoorPositionRequest):
	position: Literal["close", "open"]


_iobox_current: Optional[IOBoxPositionResponse] = None
# The IO box position the tool last moved to through /iobox/move; any other calibration move ends it.
_iobox_session_position: Optional[IOBoxPositionName] = None
# Last Y position reached while retracted in the current IO box calibration session. Used to anchor
# extended Y jogs only while a saved pickup position is still uncalibrated (0, 0).
_iobox_retracted_y_anchor: Optional[float] = None


async def _is_at_iobox_session_position(tool, iobox_current: IOBoxPositionResponse, position: IOBoxPositionName) -> bool:
	if _iobox_session_position != position or tool._mx is None:
		return False
	x_field = IOBOX_POSITION_FIELDS[position]["x"]
	x_mm = float(await tool._mx.get_position(strict=True))
	return abs(x_mm - float(getattr(iobox_current, x_field))) <= IOBOX_SESSION_X_TOLERANCE_MM


def _get_iobox_extended_y_bounds(
	tool, position: IOBoxPositionName
) -> tuple[float, float] | None:
	"""Allowed [min_y, max_y] window for an extended IO box calibration Y jog.

	Anchored to the persisted PICKUP_POSITION_L[1]..PICKUP_POSITION_H[1] window (expanded by
	IOBOX_CALIBRATION_Y_MARGIN_MM so operators can fine-tune low/high/multi-item while extended
	without accumulating unbounded drift). Unless both pickup positions are calibrated, anchors
	to the multi-item Y or the last retracted Y move in this session instead.
	"""
	params = tool._params.parameters
	ppl = params.PICKUP_POSITION_L
	pph = params.PICKUP_POSITION_H
	multi = params.PICKUP_POSITION_MULTI_ITEM
	multi_calibrated = position == "multi_item" and not _is_uncalibrated_pickup(*multi)
	if _is_uncalibrated_pickup(*ppl) or _is_uncalibrated_pickup(*pph):
		if multi_calibrated:
			low_y = high_y = float(multi[1])
		elif _iobox_retracted_y_anchor is not None:
			low_y = high_y = float(_iobox_retracted_y_anchor)
		else:
			return None
	else:
		low_y = float(ppl[1])
		high_y = float(pph[1])
		if multi_calibrated:
			low_y = min(low_y, float(multi[1]))
			high_y = max(high_y, float(multi[1]))
	y_params = tool._my._params
	bound_min = max(float(y_params.lower_lim), low_y - IOBOX_CALIBRATION_Y_MARGIN_MM)
	bound_max = min(float(y_params.lim), high_y + IOBOX_CALIBRATION_Y_MARGIN_MM)
	if bound_min > bound_max:
		return None
	return (bound_min, bound_max)


def _is_uncalibrated_pickup(x: float, y: float) -> bool:
	"""A pickup position saved as (0, 0) is uncalibrated; save stores int() of each coordinate."""
	return int(x) == 0 and int(y) == 0


def _get_tool_motor_limits(tool, config, motor_name: MotorName) -> tuple[float, float] | None:
	motor = getattr(tool, "_mx" if motor_name == MotorName.X_AXIS else "_my", None)
	params = getattr(motor, "_params", None)
	if params is not None and hasattr(params, "lim"):
		return (float(getattr(params, "lower_lim", 0.0)), float(params.lim))
	if config is not None:
		try:
			cfg_motor = config.robot.tool.motors.by_name(motor_name)
		except KeyError:
			return None
		return (float(cfg_motor.lower_lim), float(cfg_motor.lim))
	return None


def _validate_iobox_coord(
	value: float,
	limits: tuple[float, float] | None,
	label: str,
	*,
	uncalibrated_zero: bool = False,
) -> None:
	if limits is not None:
		lower_limit, upper_limit = limits
		if value < 0 or value > upper_limit or (not uncalibrated_zero and value < lower_limit):
			raise api_error(
				status.HTTP_400_BAD_REQUEST,
				"value_out_of_range",
				"",
				{"field": label, "limit": upper_limit, "value": value},
			)
	elif value < 0:
		raise api_error(status.HTTP_400_BAD_REQUEST, "negative_value_invalid", "", {"field": label})


def _validate_iobox_pickup_positions(
	tool,
	config,
	*,
	pickup_low_x: float,
	pickup_low_y: float,
	pickup_high_x: float,
	pickup_high_y: float,
	multi_item_x: float | None = None,
	multi_item_y: float | None = None,
) -> None:
	x_limits = _get_tool_motor_limits(tool, config, MotorName.X_AXIS)
	y_limits = _get_tool_motor_limits(tool, config, MotorName.Y_AXIS)

	low_zero = _is_uncalibrated_pickup(pickup_low_x, pickup_low_y)
	high_zero = _is_uncalibrated_pickup(pickup_high_x, pickup_high_y)
	_validate_iobox_coord(pickup_low_x, x_limits, "IO box pickup low X", uncalibrated_zero=low_zero)
	_validate_iobox_coord(pickup_low_y, y_limits, "IO box pickup low Y", uncalibrated_zero=low_zero)
	_validate_iobox_coord(pickup_high_x, x_limits, "IO box pickup high X", uncalibrated_zero=high_zero)
	_validate_iobox_coord(pickup_high_y, y_limits, "IO box pickup high Y", uncalibrated_zero=high_zero)
	if not low_zero and not high_zero and pickup_low_y > pickup_high_y:
		raise api_error(status.HTTP_400_BAD_REQUEST, "iobox_pickup_y_invalid")
	if multi_item_x is not None and multi_item_y is not None:
		multi_zero = _is_uncalibrated_pickup(multi_item_x, multi_item_y)
		_validate_iobox_coord(multi_item_x, x_limits, "multi-item IO box X", uncalibrated_zero=multi_zero)
		_validate_iobox_coord(multi_item_y, y_limits, "multi-item IO box Y", uncalibrated_zero=multi_zero)


def _get_iobox_door_config(config):
	try:
		return config.robot.io.motors.by_name(MotorName.DOOR)
	except KeyError as exc:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "") from exc


def _validate_iobox_door_positions(close: float, open: float) -> None:
	if close >= open:
		raise api_error(status.HTTP_400_BAD_REQUEST, "io_door_positions_invalid")


def _with_iobox_door_positions(door_config, close: float, open: float):
	config_dict = door_config.model_dump()
	config_dict["lower_lim"] = close
	config_dict["lim"] = open

	try:
		return type(door_config).model_validate(config_dict)
	except ValueError as exc:
		raise api_error(
			status.HTTP_400_BAD_REQUEST,
			"door_positions_invalid",
			"",
		) from exc


@router.get(
    "/iobox/door",
    response_model=IOBoxDoorPositionResponse,
    summary="Read IO door travel limits",
    responses=response_docs(errors=(401, 409, 503)),
)
async def get_iobox_door_position() -> IOBoxDoorPositionResponse:
	"""Read IO door travel limits.

	Returns configured closed/open positions in millimeters. Reading these limits does not
	move the door.
	"""
	config = get_root_config()
	door_config = _get_iobox_door_config(config)

	return IOBoxDoorPositionResponse(
		close=float(door_config.lower_lim),
		open=float(door_config.lim),
	)


@router.post(
    "/iobox/door/move",
    dependencies=[ROBOT_CONTROL],
    summary="Test an IO door position",
    responses=response_docs(model=DoorMoveResponse, errors=(400, 401, 403, 409, 503)),
)
async def move_iobox_door(request: IOBoxDoorMoveRequest):
	"""Test an IO door position.

	Moves the physical door to the selected open/closed position using the supplied travel
	values. Returns the target position in millimeters. Save separately to persist the
	tested limits.
	"""
	await ensure_laser_auto_calibration_not_running()
	_validate_iobox_door_positions(request.close, request.open)

	worker = await get_robot_worker_or_503()
	_ensure_ready(worker)

	io = worker._robot._io
	motor = io._md
	if motor is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")

	temporary_config = _with_iobox_door_positions(motor._params, request.close, request.open)
	target = request.close if request.position == "close" else request.open
	original_config = motor._params

	try:
		async with manual_motion_guard("calibration_iobox_door_move", worker=worker):
			async with io._door_motion_lock:
				motor._params = temporary_config
				try:
					await motor.move_to_position(target)
				finally:
					motor._params = original_config
			await io.refresh_door_state(force=True)
	except IODoorClearanceError as exc:
		logger.warning("IO door move refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "io_door_tool_not_retracted") from exc
	except (IOBoxError, MotorError, HardwareMotorError) as exc:
		raise hardware_api_error(
			exc,
			status.HTTP_503_SERVICE_UNAVAILABLE,
			"door_control_failed",
			"",
		) from exc

	return {"success": True, "position": request.position, "position_mm": target}


@router.post(
    "/iobox/door/save",
    dependencies=[ROBOT_CONTROL],
    summary="Save IO door travel limits",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
async def save_iobox_door_position(request: IOBoxDoorPositionRequest):
	"""Save IO door travel limits.

	Persists the supplied closed/open positions in the active configuration. Use the move
	endpoint to test physical travel before saving.
	"""
	await ensure_laser_auto_calibration_not_running()
	_validate_iobox_door_positions(request.close, request.open)

	config = get_root_config().model_copy(deep=True)
	door_config = _get_iobox_door_config(config)
	updated_door_config = _with_iobox_door_positions(
		door_config,
		request.close,
		request.open,
	)

	motors = config.robot.io.motors.root
	for index, motor_config in enumerate(motors):
		if motor_config.motor_name == MotorName.DOOR:
			motors[index] = updated_door_config
			break

	save_root_config(config)

	try:
		worker = await get_robot_worker()
		worker._robot.reload_parameters()
	except ValueError:
		pass

	return {"success": True}


def _load_iobox_calibration() -> IOBoxPositionResponse:
	global _iobox_current

	config = get_root_config()
	params = config.robot.tool.parameters

	_iobox_current = IOBoxPositionResponse(
		pickup_low_x=_round_iobox_calibration_value(params.PICKUP_POSITION_L[0]),
		pickup_low_y=_round_iobox_calibration_value(params.PICKUP_POSITION_L[1]),
		pickup_high_x=_round_iobox_calibration_value(params.PICKUP_POSITION_H[0]),
		pickup_high_y=_round_iobox_calibration_value(params.PICKUP_POSITION_H[1]),
		z_extension=_round_iobox_calibration_value(params.Z_EXTENSION_IO),
		stage_extension=_round_iobox_calibration_value(params.STAGE_EXTENSION_IO_BOX),
		multi_item_x=_round_iobox_calibration_value(params.PICKUP_POSITION_MULTI_ITEM[0]),
		multi_item_y=_round_iobox_calibration_value(params.PICKUP_POSITION_MULTI_ITEM[1]),
		multi_item_z_extension=_round_iobox_calibration_value(params.Z_EXTENSION_IO_MULTI_ITEM),
		multi_item_stage_extension=_round_iobox_calibration_value(params.STAGE_EXTENSION_IO_BOX_MULTI_ITEM),
	)

	return _iobox_current


@router.get(
    "/iobox",
    response_model=IOBoxPositionResponse,
    summary="Read IO box pickup calibration",
    responses=response_docs(errors=(401, 409, 503)),
)
@serialize_calibration_state
async def get_iobox_calibration() -> IOBoxPositionResponse:
	"""Read IO box pickup calibration.

	Returns configured low/high pickup and multi-item tray coordinates and tool extensions in
	millimeters. Does not move hardware.
	"""
	return _load_iobox_calibration()


async def _get_iobox_current_or_error() -> IOBoxPositionResponse:
	if _iobox_current is None:
		return _load_iobox_calibration()

	return _iobox_current


@router.post(
    "/iobox/move",
    dependencies=[ROBOT_CONTROL],
    response_model=IOBoxPositionResponse,
    summary="Move to an IO pickup position",
    responses=response_docs(errors=(401, 403, 409, 503)),
)
@serialize_calibration_state
async def move_to_iobox_position(position: IOBoxPositionName) -> IOBoxPositionResponse:
	"""Move to an IO pickup position.

	Opens the IO door, faces the tool forward, and moves to the configured low, high, or
	multi-item point. Updates the in-memory IO calibration state returned by the endpoint.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	iobox_current = await _get_iobox_current_or_error()

	tool = worker._robot._tool
	io = worker._robot._io

	fields = IOBOX_POSITION_FIELDS[position]
	x = getattr(iobox_current, fields["x"])
	y = getattr(iobox_current, fields["y"])

	global _iobox_session_position, _iobox_retracted_y_anchor, _current_position
	_iobox_session_position = None
	_iobox_retracted_y_anchor = None
	# The cell jog has no IO box Y window, so it must not drive the tool once it is in the IO box.
	_current_position = None
	async with manual_motion_guard("calibration_iobox_move", worker=worker):
		try:
			await _refuse_latched_alarms(tool)
			await _retract_tool_for_move(tool, worker)
			await tool.rotate_to_position(RotatePosition.FRONT, next_x_mm=float(x))
		except (MotorError, HardwareMotorError) as e:
			await _raise_motor_error(worker, "robot_move_to_iobox_failed", e, axes=[MotorName.ROTATE])

		await _open_iobox_door_or_raise(worker, io, "robot_move_to_iobox_failed")

		try:
			await tool.move(AxisCoordinate(x, y))
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "robot_move_to_iobox_failed", e)
	_iobox_session_position = position
	_iobox_retracted_y_anchor = float(y)
	iobox_current.warnings = None

	return iobox_current


@router.post(
    "/iobox/jog",
    dependencies=[ROBOT_CONTROL],
    response_model=IOBoxPositionResponse,
    summary="Jog an IO pickup position",
    responses=response_docs(errors=(401, 403, 409, 503)),
)
@serialize_calibration_state
async def jog_iobox_axis(request: IOBoxJogRequest) -> IOBoxPositionResponse:
	"""Jog an IO pickup position.

	Moves the selected low, high, or multi-item axis by signed `delta` millimeters. Pickup
	low and high share one Z and stage extension; the multi-item pose has its own. Updates
	in-memory calibration; call the IO save endpoint to persist changes.
	"""
	global _iobox_retracted_y_anchor

	await ensure_laser_auto_calibration_not_running()

	iobox_current = await _get_iobox_current_or_error()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool

	field = IOBOX_POSITION_FIELDS[request.position][request.axis]
	current_value = getattr(iobox_current, field)

	warnings: list[str] = []

	try:
		async with manual_motion_guard("calibration_iobox_jog", worker=worker):
			if request.axis == "x":
				if tool._mx is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gantry=True)
				new_value = _clamp_value(current_value + request.delta, tool._mx._params.lim, "X axis", warnings)
				new_value = _round_iobox_calibration_value(new_value)
				await tool._mx.move_to_position(new_value)
			elif request.axis == "y":
				if tool._my is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gantry=True)
				new_value = _clamp_value(current_value + request.delta, tool._my._params.lim, "Y axis", warnings)
				new_value = _round_iobox_calibration_value(new_value)
				# Without a move to this IO box position, current_value is a config default and the
				# tool may be extended into a shelf cell instead.
				scope = await _calibration_y_jog_scope(
					tool,
					new_value,
					check_iobox_context=lambda: _is_at_iobox_session_position(tool, iobox_current, request.position),
					get_window_y_bounds=lambda: _get_iobox_extended_y_bounds(tool, request.position),
				)
				with scope:
					await tool._my.move_to_position(new_value)
				if isinstance(scope, contextlib.nullcontext):
					_iobox_retracted_y_anchor = float(new_value)
			elif request.axis == "z":
				if tool._mg is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, gripper=True)
				new_value = _clamp_value(current_value + request.delta, tool._mg._params.lim, "Z axis", warnings)
				new_value = _round_iobox_calibration_value(new_value)
				grip_rpm = await tool.get_param("Z_MOVE_RPM")
				grip_accel = await tool.get_param("Z_MOVE_ACCEL")
				await tool._mg.move_to_position(new_value, rpm=grip_rpm, accel=grip_accel)
			else:
				if tool._ms is None:
					raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")
				await _clear_motors_for_move(tool, stage=True)
				new_value = _clamp_value(current_value + request.delta, tool._ms._params.lim, "stage", warnings)
				new_value = _round_iobox_calibration_value(new_value)
				await tool._ms.move_to_position(new_value)
			setattr(iobox_current, field, new_value)
	except (MotorError, HardwareMotorError, RotationClearanceError, YAxisClearanceError) as e:
		if isinstance(e, RotationClearanceError):
			logger.warning("Calibration IO box jog refused", exc_info=e)
			await _raise_motor_error(worker, "rotation_tool_not_clear", e)
		if isinstance(e, YAxisClearanceError):
			logger.warning("Calibration IO box jog refused", exc_info=e)
			await _raise_motor_error(worker, "iobox_axis_jog_failed", e)
		axes: Optional[list[str]] = None
		if request.axis == "z":
			axes = [MotorName.Z_AXIS]
		elif request.axis == "stage":
			axes = [MotorName.STAGE]
		await _raise_motor_error(worker, "iobox_axis_jog_failed", e, axes=axes)
	except ToolError as e:
		await _raise_motor_error(worker, "iobox_axis_jog_failed", e)

	iobox_current.warnings = warnings if warnings else None

	return iobox_current


@router.post(
    "/iobox/test",
    dependencies=[ROBOT_CONTROL],
    summary="Test the IO pickup sequence",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 500, 503)),
)
@serialize_calibration_state
async def test_iobox_sequence(with_gripper: bool = False):
	"""Test the IO pickup sequence.

	Executes the configured low-to-high pickup sequence and retracts the tool.
	`with_gripper=true` also operates the gripper. This moves physical hardware using the
	current in-memory calibration.
	"""
	await ensure_laser_auto_calibration_not_running()

	iobox_current = await _get_iobox_current_or_error()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool
	io = worker._robot._io

	if tool._ms is None or tool._mg is None or tool._my is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")

	stage_ext = iobox_current.stage_extension
	grip_ext = iobox_current.z_extension
	grip_rpm = await tool.get_param("Z_MOVE_RPM")
	grip_accel = await tool.get_param("Z_MOVE_ACCEL")
	stage_nudge = await tool.get_param("STAGE_NUDGE")

	if stage_nudge is None:
		raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "stage_nudge_distance_missing")

	# An uncalibrated end would extend the tool at (0, 0) or lift Y to it while extended.
	if _is_uncalibrated_pickup(iobox_current.pickup_low_x, iobox_current.pickup_low_y) or _is_uncalibrated_pickup(
		iobox_current.pickup_high_x, iobox_current.pickup_high_y
	):
		raise api_error(status.HTTP_400_BAD_REQUEST, "iobox_pickup_not_calibrated")
	_validate_iobox_pickup_positions(
		tool,
		None,
		pickup_low_x=iobox_current.pickup_low_x,
		pickup_low_y=iobox_current.pickup_low_y,
		pickup_high_x=iobox_current.pickup_high_x,
		pickup_high_y=iobox_current.pickup_high_y,
	)
	stage_limit = _get_stage_limit(tool)
	_validate_stage_target(stage_ext, stage_limit, "IO box stage extension")
	_validate_stage_target(stage_ext + stage_nudge, stage_limit, "IO box stage extension plus nudge")

	async with manual_motion_guard("calibration_iobox_test", worker=worker):
		try:
			await _refuse_latched_alarms(tool)
			await _retract_tool_for_move(tool, worker)
			await tool.rotate_to_position(RotatePosition.FRONT, next_x_mm=float(iobox_current.pickup_low_x))
		except (MotorError, HardwareMotorError) as e:
			await _raise_motor_error(worker, "iobox_test_failed", e)

		await _open_iobox_door_or_raise(worker, io, "iobox_test_failed")

		try:
			await tool.move(AxisCoordinate(iobox_current.pickup_low_x, iobox_current.pickup_low_y))
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "iobox_test_failed", e)

		try:
			await tool._ms.move_to_position(stage_ext)
			await tool._mg.move_to_position(grip_ext, rpm=grip_rpm, accel=grip_accel)
			await tool._ms.move_to_position(stage_ext + stage_nudge)

			if with_gripper is True:
				await tool.grip_tray("io test grip")

			# Match Robot.io_place: lift Y inside the bounded IO box pickup window before retracting.
			await tool.io_box_y_transfer(
				iobox_current.pickup_high_y,
				reason="calibration iobox test y transfer",
				y_bounds=(float(iobox_current.pickup_low_y), float(iobox_current.pickup_high_y)),
			)
			await tool.retract()

			if with_gripper is True:
				await tool.release("io test release")
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "iobox_test_failed", e)
	return {"success": True}


@router.post(
    "/iobox/test/multi-item",
    dependencies=[ROBOT_CONTROL],
    summary="Test the multi-item tray cycle",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
@serialize_calibration_state
async def test_iobox_multi_item_cycle():
	"""Test the multi-item tray cycle.

	With a tray waiting in the IO box, releases the gripper, moves to the multi-item pose,
	extends, grips the tray, retracts it into the tool, then extends again, releases it, and
	retracts empty. This moves physical hardware using the current in-memory calibration.
	"""
	await ensure_laser_auto_calibration_not_running()

	iobox_current = await _get_iobox_current_or_error()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool
	io = worker._robot._io

	if tool._ms is None or tool._mg is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")

	stage_ext = iobox_current.multi_item_stage_extension
	grip_ext = iobox_current.multi_item_z_extension
	_validate_stage_target(stage_ext, _get_stage_limit(tool), "multi-item IO box stage extension")
	grip_rpm = await tool.get_param("Z_MOVE_RPM")
	grip_accel = await tool.get_param("Z_MOVE_ACCEL")

	async def extend() -> None:
		await tool._ms.move_to_position(stage_ext)
		await tool._mg.move_to_position(grip_ext, rpm=grip_rpm, accel=grip_accel)

	async with manual_motion_guard("calibration_iobox_multi_item_test", worker=worker):
		try:
			await _refuse_latched_alarms(tool)
			await _retract_tool_for_move(tool, worker)
			await tool.rotate_to_position(RotatePosition.FRONT, next_x_mm=float(iobox_current.multi_item_x))
		except (MotorError, HardwareMotorError) as e:
			await _raise_motor_error(worker, "iobox_multi_item_test_failed", e)

		await _open_iobox_door_or_raise(worker, io, "iobox_multi_item_test_failed")

		try:
			await tool.release("multi-item test start release")
			await tool.move(AxisCoordinate(iobox_current.multi_item_x, iobox_current.multi_item_y))
			await extend()
			await tool.grip_tray("tray grip")
			await tool.retract()
			require_grip(await tool._gs.read_state(), "tray retract", is_enabled=tool.is_grip_detection_enabled)
			await extend()
			await tool.release("multi-item test release")
			await tool.retract_empty()
		except (MotorError, HardwareMotorError, ToolError) as e:
			await _raise_motor_error(worker, "iobox_multi_item_test_failed", e)
	return {"success": True}


@router.post(
    "/iobox/save",
    dependencies=[ROBOT_CONTROL],
    summary="Save IO pickup calibration",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
@serialize_calibration_state
async def save_iobox_calibration(request: IOBoxSaveRequest):
	"""Save IO pickup calibration.

	Persists pickup coordinates and extensions, then closes/homes the tool and homes the IO
	door. This save operation also moves hardware; a homing failure can occur after
	configuration has been written.
	"""
	global _iobox_current, _iobox_session_position, _iobox_retracted_y_anchor

	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	stage_limit = _get_stage_limit(worker._robot._tool)
	config = get_root_config().model_copy(deep=True)
	stage_nudge = config.robot.tool.parameters.STAGE_NUDGE
	_validate_iobox_pickup_positions(
		worker._robot._tool,
		config,
		pickup_low_x=request.pickup_low_x,
		pickup_low_y=request.pickup_low_y,
		pickup_high_x=request.pickup_high_x,
		pickup_high_y=request.pickup_high_y,
		multi_item_x=request.multi_item_x,
		multi_item_y=request.multi_item_y,
	)
	_validate_stage_target(request.stage_extension, stage_limit, "IO box stage extension")
	_validate_stage_target(request.stage_extension + stage_nudge, stage_limit, "IO box stage extension plus nudge")
	_validate_stage_target(request.multi_item_stage_extension, stage_limit, "multi-item IO box stage extension")

	async with manual_motion_guard("calibration_iobox_save_home", worker=worker):
		params_dict = config.robot.tool.parameters.model_dump()
		params_dict["PICKUP_POSITION_L"] = (int(request.pickup_low_x), int(request.pickup_low_y))
		params_dict["PICKUP_POSITION_H"] = (int(request.pickup_high_x), int(request.pickup_high_y))
		params_dict["Z_EXTENSION_IO"] = _round_iobox_calibration_value(request.z_extension)
		params_dict["STAGE_EXTENSION_IO_BOX"] = _round_iobox_calibration_value(request.stage_extension)
		params_dict["PICKUP_POSITION_MULTI_ITEM"] = (int(request.multi_item_x), int(request.multi_item_y))
		params_dict["Z_EXTENSION_IO_MULTI_ITEM"] = _round_iobox_calibration_value(request.multi_item_z_extension)
		params_dict["STAGE_EXTENSION_IO_BOX_MULTI_ITEM"] = _round_iobox_calibration_value(
			request.multi_item_stage_extension
		)

		config.robot.tool.parameters = Parameters.model_validate(params_dict)
		save_root_config(config)
		worker._robot.reload_parameters()
		_iobox_session_position = None
		_iobox_retracted_y_anchor = None

		try:
			await worker._robot._tool.release("save home release")
		except GripVerificationError as e:
			# Homing would drag what the gripper still holds.
			await _raise_motor_error(worker, "gripper_release_before_home_failed", e)
		except Exception as e:
			# An unconfirmed release is no better: the home would drag whatever the fingers hold.
			logger.warning("IO box save release failed", exc_info=e)
			raise api_error(status.HTTP_409_CONFLICT, "gripper_release_before_home_failed") from e

		try:
			await worker._robot._tool.home()
		except (MotorError, HardwareMotorError) as e:
			await _raise_motor_error(worker, "tool_home_failed", e)
		homed_axes = list(TOOL_AXES)

		try:
			await worker._robot._io.home_door()
		except Exception as e:
			worker.clear_needs_home_after_homing(homed_axes)
			await _raise_motor_error(worker, "door_control_failed", e, axes=[MotorName.DOOR])
		homed_axes.append(MotorName.DOOR)

		_iobox_current = _round_iobox_position(
			IOBoxPositionResponse(
				pickup_low_x=request.pickup_low_x,
				pickup_low_y=request.pickup_low_y,
				pickup_high_x=request.pickup_high_x,
				pickup_high_y=request.pickup_high_y,
				z_extension=request.z_extension,
				stage_extension=request.stage_extension,
				multi_item_x=request.multi_item_x,
				multi_item_y=request.multi_item_y,
				multi_item_z_extension=request.multi_item_z_extension,
				multi_item_stage_extension=request.multi_item_stage_extension,
			)
		)
	worker.clear_needs_home_after_homing(homed_axes)
	await worker.get_status_snapshot(force_refresh=True)

	return {"success": True}


class RotationAnglesResponse(BaseModel):
	front: float
	back: float


class RotateSaveRequest(BaseModel):
	front: FiniteFloat
	back: FiniteFloat


@router.get(
    "/rotation",
    response_model=RotationAnglesResponse,
    summary="Read tool orientation positions",
    responses=response_docs(errors=(401, 409, 503)),
)
async def get_rotation_angles() -> RotationAnglesResponse:
	"""Read tool orientation positions.

	Returns the configured front/back rotation positions used by the tool. Does not rotate
	hardware.
	"""
	config = get_root_config()
	params = config.robot.tool.parameters

	return RotationAnglesResponse(
		front=params.ROTATION_FRONT,
		back=params.ROTATION_BACK,
	)


@router.post(
    "/rotation/rotate",
    dependencies=[ROBOT_CONTROL],
    summary="Test tool rotation",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
async def rotate_to_angle(
	# NaN passes float parsing and `max(0, min(limit, nan))` returns the limit, so an
	# empty angle field turned the tool to its maximum angle.
	angle: float = Query(allow_inf_nan=False),
):
	"""Test tool rotation.

	Rotates to the requested angle, clamped to the configured motor limits. Positions the
	stage as needed for rotation and restores its safe X position. Does not persist
	front/back calibration. Blocked by the rotation clearance guard (e.g. the tool is
	extended) with a 409 that names the unsafe axis; a misconfigured machine returns 400.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool
	if tool._mr is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")

	rotation_limit = tool._mr._params.lim
	clamped_angle = max(0, min(rotation_limit, angle))
	try:
		async with manual_motion_guard("calibration_rotation", worker=worker):
			await _clear_motors_for_move(tool, gantry=True, stage=True, rotation=True)
			if await tool.is_rotation_at_position(clamped_angle):
				return {"success": True}
			# A rotation is only safe once both tool axes are retracted; retract instead of
			# rejecting a rotation that starts from an extended tool.
			await _retract_tool_for_move(tool, worker, blocked_code="tool_retract_rotation_blocked")
			original_x = await tool.ensure_safe_rotation_x_position()
			try:
				async with tool.fridge_door_open_for_turn(clamped_angle):
					await tool.ensure_safe_rotation_stage_extension()
					await tool._mr.move_to_position(clamped_angle)
			finally:
				await tool.restore_safe_rotation_x_position(original_x)
	except FridgeSafetyError as e:
		logger.warning("Fridge door move refused", exc_info=e)
		raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from e
	except (MotorError, HardwareMotorError) as e:
		await _raise_motor_error(worker, "tool_rotate_failed", e)
	except MovementError as e:
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_build_error_detail("rotation_blocked"),
		) from e
	except ConfigError as e:
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail=_build_error_detail("config_error"),
		) from e
	except ToolError as e:
		await _raise_motor_error(worker, "tool_rotate_failed", e)

	return {"success": True}


@router.post(
    "/rotation/save",
    dependencies=[ROBOT_CONTROL],
    summary="Save tool orientation positions",
    responses=response_docs(model=BooleanSuccess, errors=(401, 403, 409, 503)),
)
async def save_rotation_angles(request: RotateSaveRequest):
	"""Save tool orientation positions.

	Persists the front/back rotation values in the active configuration. Test rotation
	separately before saving.
	"""
	await ensure_laser_auto_calibration_not_running()

	config = get_root_config().model_copy(deep=True)

	params_dict = config.robot.tool.parameters.model_dump()
	params_dict["ROTATION_FRONT"] = request.front
	params_dict["ROTATION_BACK"] = request.back

	config.robot.tool.parameters = Parameters.model_validate(params_dict)
	save_root_config(config)

	try:
		worker = await get_robot_worker()
		worker._robot.reload_parameters()
	except ValueError:
		pass

	return {"success": True}


class FridgeDoorCalibrationResponse(BaseModel):
	left: float
	center: float
	right: float
	lower_limit: float
	upper_limit: float


class FridgeDoorMoveRequest(BaseModel):
	position: FiniteFloat


class FridgeDoorSaveRequest(BaseModel):
	left: FiniteFloat
	center: FiniteFloat
	right: FiniteFloat


class FridgeDoorMoveResponse(BaseModel):
	success: bool
	position: float


def _get_fridge_motor_config():
	config = get_root_config()
	motor = config.demo.fridge.motor
	# A machine without demo.fridge.enabled has no fridge, calibration included.
	if config.demo.fridge.enabled is not True or motor is None or motor.enabled is False:
		raise api_error(status.HTTP_404_NOT_FOUND, "fridge_not_configured", "")
	return config, motor


def _validate_fridge_positions(
	request: FridgeDoorSaveRequest,
	*,
	lower_limit: float,
	upper_limit: float,
) -> DemoFridgeDoorPositionsSettings:
	if not lower_limit <= request.left < request.center < request.right <= upper_limit:
		raise api_error(
			status.HTTP_400_BAD_REQUEST,
			"fridge_positions_invalid",
			"",
			{"lower": lower_limit, "upper": upper_limit},
		)

	return DemoFridgeDoorPositionsSettings(
		open_left=request.left,
		closed=request.center,
		open_right=request.right,
	)


@router.get(
    "/fridge",
    response_model=FridgeDoorCalibrationResponse,
    summary="Read fridge door calibration",
    responses=response_docs(model=FridgeDoorCalibrationResponse, errors=(401, 404, 503)),
)
async def get_fridge_door_calibration() -> FridgeDoorCalibrationResponse:
	"""Read fridge door calibration.

	Returns the saved left/center/right door positions together with the configured motor
	limits. Only available when `demo.fridge.enabled`; an enabled fridge always has positions.
	"""
	config, motor = _get_fridge_motor_config()
	positions = config.demo.fridge.door_positions_mm

	return FridgeDoorCalibrationResponse(
		left=float(positions.open_left),
		center=float(positions.closed),
		right=float(positions.open_right),
		lower_limit=float(motor.lower_lim),
		upper_limit=float(motor.lim),
	)


@router.post(
    "/fridge/move",
    dependencies=[ROBOT_CONTROL],
    summary="Test a fridge door position",
    responses=response_docs(model=FridgeDoorMoveResponse, errors=(400, 401, 403, 409, 503)),
)
async def move_fridge_door_for_calibration(request: FridgeDoorMoveRequest):
	"""Test a fridge door position.

	Moves the fridge door to the requested millimeter position under the manual-motion
	guard, rejecting positions outside the configured door limits. The tool must be fully
	retracted before the door can move.
	"""
	await ensure_laser_auto_calibration_not_running()
	worker = await get_robot_worker_or_503()
	_ensure_ready(worker)

	fridge = getattr(worker._robot, "_fridge", None)
	if fridge is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "fridge_runtime_unavailable")

	motor = fridge._door
	lower_limit = float(motor._params.lower_lim)
	upper_limit = float(motor._params.lim)
	if request.position < lower_limit or request.position > upper_limit:
		raise api_error(status.HTTP_400_BAD_REQUEST, "fridge_position_out_of_range", "", {"lower": lower_limit, "upper": upper_limit})

	try:
		async with manual_motion_guard("calibration_fridge_door", worker=worker):
			await fridge.move_door_to(request.position)
	except FridgeSafetyError as exc:
		logger.warning("Fridge door move refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "tool_not_retracted", "") from exc
	except (MotorError, HardwareMotorError) as exc:
		await _raise_motor_error(worker, "fridge_door_move_failed", exc, axes=[MotorName.FRIDGE_DOOR])
	except ToolError as exc:
		# The pre-door tool retract failed: the tool axes lost their position, not the door.
		await _raise_motor_error(worker, "fridge_door_move_failed", exc)

	return {"success": True, "position": request.position}


@router.post(
    "/fridge/save",
    response_model=BooleanSuccess,
    dependencies=[ROBOT_CONTROL],
    summary="Save fridge door calibration",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
async def save_fridge_door_calibration(request: FridgeDoorSaveRequest):
	"""Save fridge door calibration.

	Persists left/center/right door positions after validating their order and the door
	motor limits, and refreshes the runtime fridge settings. Does not move the door.
	"""
	await ensure_laser_auto_calibration_not_running()
	config, motor = _get_fridge_motor_config()
	positions = _validate_fridge_positions(
		request,
		lower_limit=float(motor.lower_lim),
		upper_limit=float(motor.lim),
	)

	next_config = config.model_copy(deep=True)
	next_config.demo.fridge.door_positions_mm = positions
	next_config = type(config).model_validate(next_config.model_dump(mode="json"))

	save_root_config(next_config)

	try:
		worker = await get_robot_worker()
	except ValueError:
		worker = None

	if worker is not None:
		fridge = getattr(worker._robot, "_fridge", None)
		if fridge is not None:
			fridge.update_settings(next_config.demo.fridge)

	return {"success": True}


class ShelfStageExtensionResponse(BaseModel):
	front: float
	back: float


class ShelfStageExtensionSaveRequest(BaseModel):
	front: FiniteFloat
	back: FiniteFloat


@router.get(
    "/shelf",
    response_model=ShelfStageExtensionResponse,
    summary="Read shelf stage extensions",
    responses=response_docs(errors=(401, 409, 503)),
)
async def get_shelf_stage_extension() -> ShelfStageExtensionResponse:
	"""Read shelf stage extensions.

	Returns configured front/back shelf extension distances in millimeters. Does not move
	the stage.
	"""
	config = get_root_config()
	params = config.robot.tool.parameters

	return ShelfStageExtensionResponse(
		front=params.STAGE_EXTENSION_SHELF_FRONT,
		back=params.STAGE_EXTENSION_SHELF_BACK,
	)


@router.post(
    "/shelf/save",
    dependencies=[ROBOT_CONTROL],
    summary="Save shelf stage extensions",
    responses=response_docs(model=BooleanSuccess, errors=(400, 401, 403, 409, 503)),
)
async def save_shelf_stage_extension(request: ShelfStageExtensionSaveRequest):
	"""Save shelf stage extensions.

	Persists front/back extension distances after checking the configured stage limit. Does
	not execute a test move.
	"""
	await ensure_laser_auto_calibration_not_running()

	config = get_root_config().model_copy(deep=True)

	stage_limit: float | None = None
	try:
		worker = await get_robot_worker()
		stage_limit = _get_stage_limit(worker._robot._tool)
	except ValueError:
		stage_limit = _get_stage_limit_from_config(config)

	if stage_limit is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "stage_travel_limit_missing")

	_validate_stage_target(request.front, stage_limit, "front shelf stage extension")
	_validate_stage_target(request.back, stage_limit, "back shelf stage extension")

	params_dict = config.robot.tool.parameters.model_dump()
	params_dict["STAGE_EXTENSION_SHELF_FRONT"] = request.front
	params_dict["STAGE_EXTENSION_SHELF_BACK"] = request.back

	config.robot.tool.parameters = Parameters.model_validate(params_dict)
	save_root_config(config)

	try:
		worker = await get_robot_worker()
		worker._robot.reload_parameters()
	except ValueError:
		pass

	return {"success": True}


class StageMoveRequest(BaseModel):
	position: FiniteFloat


@router.post(
    "/stage/move",
    dependencies=[ROBOT_CONTROL],
    summary="Test a stage extension",
    responses=response_docs(model=StageMoveResponse, errors=(401, 403, 409, 503)),
)
async def move_stage(request: StageMoveRequest):
	"""Test a stage extension.

	Moves the stage toward the requested position in millimeters, applying configured
	limits. Returns the actual target and any warnings. Does not persist shelf extension
	settings.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	_ensure_ready(worker)

	tool = worker._robot._tool

	if tool._ms is None:
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "motor_not_configured", "")

	stage_limit = tool._ms._params.lim

	warnings: list[str] = []
	target = _clamp_value(request.position, stage_limit, "stage", warnings)

	try:
		async with manual_motion_guard("calibration_stage", worker=worker):
			await _clear_motors_for_move(tool, stage=True)
			await tool._ms.move_to_position(target)
			await tool._ms.stop()
	except (MotorError, HardwareMotorError, ToolError) as e:
		await _raise_motor_error(worker, "stage_move_failed", e)

	return {"position": target, "warnings": warnings if warnings else None}


@router.post(
    "/abort",
    dependencies=[ROBOT_CONTROL],
    summary="Abort manual calibration and home the tool",
    responses=response_docs(model=BooleanSuccess, errors=(401, 403, 409, 503)),
)
async def abort_calibration():
	"""Abort manual calibration and home the tool.

	Homes the tool and refreshes worker status. This recovery action itself moves hardware
	and is not an emergency stop. Automatic laser calibration must be aborted through its
	own endpoint.
	"""
	await ensure_laser_auto_calibration_not_running()

	worker = await get_robot_worker_or_503()

	tool = worker._robot._tool

	try:
		async with manual_motion_guard(
			"calibration_abort",
			worker=worker,
			allow_tray_on_tool=True,
			allow_stopped_recovery=True,
		):
			await tool.retract_held_fingers()
			await tool.home()
		worker.clear_needs_home_after_homing(list(TOOL_AXES))
		await worker.get_status_snapshot(force_refresh=True)
		return {"success": True}
	except (MotorError, HardwareMotorError) as e:
		await _raise_motor_error(worker, "calibration_abort_failed", e)


class TrayClearCheckResult(BaseModel):
	verdict: str
	details: dict[str, Any]


class TrayClearCalibration(BaseModel):
	frames: int
	edge_rows: list[float]
	edge_contrast: list[float]
	coverage: list[float]
	verdicts: list[str]


@router.post(
    "/tray-clear/check",
    dependencies=[ROBOT_CONTROL],
    response_model=TrayClearCheckResult,
    summary="Judge the tool camera for a tray left on the tool",
    responses=response_docs(errors=(401, 403)),
)
async def run_tray_clear_check(
	shelf_lip: bool = Query(
		False,
		description="Also judge the shelf lip, as after a place: run with the tool retracted at a cell",
	),
) -> TrayClearCheckResult:
	"""Judge the next tool camera frame as the post-place check would, whatever its mode.

	Returns the verdict (`clear`, `blocked` or `unknown`) with its scores and saves the frame
	under `data/tray_clear_check` per `save_frames`. Read the annotated frame from
	`GET /tray-clear/frame`. The shelf lip is judged only with `shelf_lip` and once it is learned.
	Does not move and never stops the robot.
	"""
	outcome = await tray_clear_check.check_now(source="manual", shelf_lip=shelf_lip)
	return TrayClearCheckResult(verdict=outcome.verdict, details=outcome.details)


@router.post(
    "/tray-clear/calibrate",
    dependencies=[ROBOT_CONTROL],
    response_model=TrayClearCalibration,
    summary="Calibrate the tray clear check on the empty tool",
    responses=response_docs(errors=(401, 403, 422, 503)),
)
async def calibrate_tray_clear_check() -> TrayClearCalibration:
	"""Measure the platform edge from nine tool camera frames and save it.

	Run with the tool empty and retracted. Saves `robot.tool.tray_clear_check.edge_rows` and
	`edge_contrast` only when every frame then scores clear. Returns `503` `camera_unavailable`
	without frames, `422` `tray_clear_no_edge` when the frames show no edge and `422`
	`tray_clear_unstable` when they disagree; neither 422 changes the stored calibration. Does
	not move.
	"""
	result = await tray_clear_check.calibrate()
	if result.get("calibrated") is not True:
		if result.get("reason") == "no_frames":
			raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "camera_unavailable")
		if result.get("reason") == "frames_disagree":
			raise api_error(status.HTTP_422_UNPROCESSABLE_ENTITY, "tray_clear_unstable")
		raise api_error(status.HTTP_422_UNPROCESSABLE_ENTITY, "tray_clear_no_edge")
	return TrayClearCalibration(**{key: result[key] for key in TrayClearCalibration.model_fields})


class TrayClearLearning(BaseModel):
	learn_frames: int = Field(description="Shelf places whose post-retract frames the check learns the edge from")


@router.delete(
    "/tray-clear/calibration",
    dependencies=[ROBOT_CONTROL],
    response_model=TrayClearLearning,
    summary="Relearn the tray clear check from the next places",
    responses=response_docs(errors=(401, 403)),
)
async def forget_tray_clear_calibration() -> TrayClearLearning:
	"""Clear `robot.tool.tray_clear_check.edge_rows` and `edge_contrast`.

	The check then learns the edge from the post-retract frames of the next `learn_frames` shelf
	places, which show the tool as the check sees it after a place, and saves it once they all
	score clear against it. Until then the check judges nothing and never stops the robot. Does
	not move.
	"""
	tray_clear_check.forget_calibration()
	return TrayClearLearning(learn_frames=tray_clear_check.LEARN_FRAMES)


@router.get(
    "/tray-clear/frame",
    dependencies=[ROBOT_CONTROL],
    response_class=Response,
    summary="Annotated frame of the last tray clear check",
    responses=response_docs(
        errors=(401, 403, 404),
        existing=stream_docs("image/jpeg", "The annotated frame as JPEG.", None),
    ),
)
async def get_tray_clear_frame() -> Response:
	"""The last checked frame as JPEG with the calibrated edge band and each bin's result drawn on
	it (green passes, red fails, gray unused). Returns `404` before the first check."""
	last = tray_clear_check.last_check()
	if last is None:
		raise api_error(status.HTTP_404_NOT_FOUND, "not_found")
	image = await asyncio.to_thread(tray_clear_check.annotated_jpeg, last)
	return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
