"""Cherry picker motor control for the dev UI: read every motor, move one to a position, or jog
it by an increment.

Moves hold the manual-motion guard, so they wait for no robot command and refuse while one runs
or is queued. The tube gripper and revolute drives take no motion interlock and the robot's stop
does not reach them, so that guard is their only software protection.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Query, status
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorName,
    LaserSweep,
)
from openshelf_os.config.root import RootConfig
from openshelf_os.robot.worker import RobotWorker
from sqlalchemy.ext.asyncio import AsyncSession

import openshelf_os_server.core.robot as robot_core
from openshelf_os_server.core.bin_storage import (
    BinWorkflowConflict,
    ensure_worker_queue_empty_for_bin_start,
    sync_robot_cell_locations,
)
from openshelf_os_server.core.cherry_picker_shelf import (
    current_grid,
    shelf_assignment_refusal,
    top_shelf_idx,
)
from openshelf_os_server.core.rack_docking import RackDockingService
from openshelf_os_server.core.racks import RackService
from openshelf_os_server.core.robot import get_robot_worker
from openshelf_os_server.database.models import User
from openshelf_os_server.database.session import get_db
from openshelf_os_server.documentation import response_docs
from openshelf_os_server.errors import api_error
from openshelf_os_server.routers.auth_deps import get_current_user, require_permissions
from openshelf_os_server.routers.cherry_picker.helpers import (
    get_cherry_picker,
    is_busy,
    laser_calibration_response,
    laser_sweep_response,
    parse_motor_name,
    racks_response,
    require_cherry_picker,
    require_idle_robot,
    run_dock,
    run_motion,
    run_move,
    run_rack,
    shelf_assignment_response,
    shelf_calibration_response,
    slots_response,
)
from openshelf_os_server.routers.cherry_picker.models import (
    CherryPickerActionResponse,
    CherryPickerAddLabwareRequest,
    CherryPickerCherryPickRequest,
    CherryPickerDockRequest,
    CherryPickerHomeResponse,
    CherryPickerHomingResponse,
    CherryPickerJogRequest,
    CherryPickerLaserCalibrationResponse,
    CherryPickerLaserOffsetRequest,
    CherryPickerLaserResponse,
    CherryPickerLaserSweepRequest,
    CherryPickerLaserSweepResponse,
    CherryPickerMotorsResponse,
    CherryPickerMotorState,
    CherryPickerMoveRequest,
    CherryPickerMoveResponse,
    CherryPickerPositionRequest,
    CherryPickerRackRequest,
    CherryPickerRacksResponse,
    CherryPickerShelfAssignment,
    CherryPickerShelfAssignmentRequest,
    CherryPickerShelfCalibrationResponse,
    CherryPickerShelfEdgeRequest,
    CherryPickerSlotDividerRequest,
    CherryPickerSlotsResponse,
    CherryPickerTubeRequest,
    CherryPickerTubeResponse,
    CherryPickerWellOccupancyRequest,
)
from openshelf_os_server.settings import (
    get_root_config,
    get_settings,
    update_root_config,
)

LOG = logging.getLogger(__name__)

router = APIRouter(tags=["cherry-picker"])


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
    cherry_picker = get_cherry_picker(worker)
    if cherry_picker is None:
        return CherryPickerMotorsResponse(enabled=False, busy=False)
    if is_busy(cherry_picker):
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


@router.get(
    "/laser",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read the cherry picker laser",
    responses=response_docs(model=CherryPickerLaserResponse, errors=(401, 503)),
)
async def read_laser(worker: RobotWorker = Depends(get_robot_worker_or_error)) -> CherryPickerLaserResponse:
    """The laser's distance now, from one short read. Returns `enabled=false` when the config
    leaves the cherry picker disabled, `fitted=false` when it leaves the laser off, `busy=true`
    without reading while a cherry picker motion runs (a sweep reads the laser itself), and
    `connected=false` when the laser does not answer.
    """
    cherry_picker = get_cherry_picker(worker)
    if cherry_picker is None:
        return CherryPickerLaserResponse(enabled=False, fitted=False, busy=False)
    if cherry_picker.laser is None:
        return CherryPickerLaserResponse(enabled=True, fitted=False, busy=False)
    if is_busy(cherry_picker):
        return CherryPickerLaserResponse(enabled=True, fitted=True, busy=True)
    reading = await cherry_picker.read_laser()
    if reading is None:
        return CherryPickerLaserResponse(enabled=True, fitted=True, busy=False)
    return CherryPickerLaserResponse(
        enabled=True,
        fitted=True,
        busy=False,
        connected=True,
        distance_mm=reading.distance_mm,
        in_range=reading.in_range,
    )


@router.get(
    "/homing",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="List the cherry picker motors that need homing",
    responses=response_docs(model=CherryPickerHomingResponse, errors=(401, 503)),
)
async def read_homing(worker: RobotWorker = Depends(get_robot_worker_or_error)) -> CherryPickerHomingResponse:
    """List the cherry picker motors that need homing, for the dev UI's needs-home prompt.

    Read from the motors' homed flags in memory, so polling it puts nothing on the bus. The
    revolute has no home and is never listed. Returns `enabled=false` when the config leaves
    the cherry picker disabled.
    """
    cherry_picker = get_cherry_picker(worker)
    if cherry_picker is None:
        return CherryPickerHomingResponse(enabled=False)
    return CherryPickerHomingResponse(enabled=True, unhomed=cherry_picker.unhomed_motors())


@router.post(
    "/motors/{motor_name}/home",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Home one cherry picker motor",
    responses=response_docs(model=CherryPickerMoveResponse, errors=(401, 403, 404, 409, 503)),
)
async def home_motor(
    motor_name: str,
    z_guard: bool = Query(True, description="False lets X, Y or the gripper home with Z lowered."),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerMoveResponse:
    """Home one cherry picker motor. `z_guard=false` drops the Z-up rule for this home only.

    X or Y with Z lowered or unhomed, Z while X or Y move, the tube gripper with Z lowered or
    unhomed, the revolute (which has no home), another cherry picker motion, or a running robot
    command returns `409`; an unknown motor or a disabled cherry picker returns `404`; a drive
    failure returns `503`. Homing the tube gripper drops anything it holds.
    """
    require_cherry_picker(worker)
    name = parse_motor_name(motor_name)

    async def motion(cherry_picker: CherryPicker) -> None:
        """Home the one motor."""
        await cherry_picker.home_motor(name, z_guard=z_guard)

    await run_motion(worker, f"home:{name}", motion, "cherry_picker_home_failed")
    return CherryPickerMoveResponse(success=True, motor=name)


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

    await run_motion(worker, "home", motion, "cherry_picker_home_failed")
    return CherryPickerHomeResponse(success=True)


@router.post(
    "/safe-move",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Move the gantry with Z raised in between",
    responses=response_docs(model=CherryPickerActionResponse, errors=(401, 403, 404, 409, 503)),
)
async def safe_move(
    request: CherryPickerPositionRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerActionResponse:
    """Raise Z fully, move X and Y, then lower Z to `z_mm`. An axis left out stays where it
    is: Z still rises for an X or Y move and comes back to where it was.

    An unhomed axis, a target outside travel (checked for all three before anything moves),
    another cherry picker motion, or a running robot command returns `409`; a disabled cherry
    picker returns `404`; a drive failure returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the safe move."""
        await cherry_picker.safe_move(request.x_mm, request.y_mm, request.z_mm)

    await run_motion(worker, "safe_move", motion, "cherry_picker_move_failed")
    return CherryPickerActionResponse(success=True)


@router.post(
    "/pick",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Pick a tube",
    responses=response_docs(model=CherryPickerActionResponse, errors=(401, 403, 404, 409, 503)),
)
async def pick(
    request: CherryPickerPositionRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerActionResponse:
    """Safe-move to the tube, close the jaws until they stall on it, then raise Z fully.

    The jaws must already be open. Refusals as for the safe move; a drive failure returns `503`
    and stops where it happened, so a failed grip leaves Z lowered.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the pick."""
        await cherry_picker.pick(request.x_mm, request.y_mm, request.z_mm)

    await run_motion(worker, "pick", motion, "cherry_picker_pick_failed")
    return CherryPickerActionResponse(success=True)


@router.post(
    "/place",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Place the held tube",
    responses=response_docs(model=CherryPickerActionResponse, errors=(401, 403, 404, 409, 503)),
)
async def place(
    request: CherryPickerPositionRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerActionResponse:
    """Safe-move to the target, open the jaws fully, then raise Z fully.

    An unhomed tube gripper returns `409` before anything moves; other refusals as for the safe
    move. A drive failure returns `503` and stops where it happened, so a failed open leaves Z
    lowered with the tube still held.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the place."""
        await cherry_picker.place(request.x_mm, request.y_mm, request.z_mm)

    await run_motion(worker, "place", motion, "cherry_picker_place_failed")
    return CherryPickerActionResponse(success=True)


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
    await run_move(worker, motor_name, position=request.position, delta=None, z_guard=request.z_guard)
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
    await run_move(worker, motor_name, position=None, delta=request.delta, z_guard=request.z_guard)
    return CherryPickerMoveResponse(success=True, motor=CherryPickerMotorName(motor_name))


@router.post(
    "/pick-tube",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Pick the tube in a well",
    responses=response_docs(model=CherryPickerTubeResponse, errors=(401, 403, 404, 409, 503)),
)
async def pick_tube(
    request: CherryPickerTubeRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerTubeResponse:
    """Pick the tube in `well` of the labware in slot `slot_id` (with no `well`, the first one
    that holds a tube), just above its tube top, then mark the well empty in the labware's
    occupancy grid. Returns the well picked from.

    A slot the shelf does not have, an empty slot, a well the labware does not have, or a well
    the grid marks empty, or no well holding a tube when none was named, returns `409` before
    anything moves; other refusals and failures as
    for the pick.
    """

    used: list[str] = []

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the pick."""
        used.append(await cherry_picker.pick_tube(request.slot_id, request.well))

    await run_motion(worker, "pick_tube", motion, "cherry_picker_pick_failed")
    return CherryPickerTubeResponse(success=True, well=used[0])


@router.post(
    "/place-tube",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Place the held tube in a well",
    responses=response_docs(model=CherryPickerTubeResponse, errors=(401, 403, 404, 409, 503)),
)
async def place_tube(
    request: CherryPickerTubeRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerTubeResponse:
    """Place the held tube in `well` of the labware in slot `slot_id` (with no `well`, the first
    empty one), just above its tube top, then mark the well occupied in the labware's occupancy
    grid. Returns the well placed in.

    Refuses with `409` before anything moves as the tube pick does (a well the grid marks
    occupied in place of one marked empty, or no empty well when none was named), and as the
    place does otherwise.
    """

    used: list[str] = []

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the place."""
        used.append(await cherry_picker.place_tube(request.slot_id, request.well))

    await run_motion(worker, "place_tube", motion, "cherry_picker_place_failed")
    return CherryPickerTubeResponse(success=True, well=used[0])


@router.post(
    "/cherry-pick",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Move a tube from one well to another",
    responses=response_docs(model=CherryPickerActionResponse, errors=(401, 403, 404, 409, 503)),
)
async def cherry_pick(
    request: CherryPickerCherryPickRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerActionResponse:
    """Pick the tube in `from_well` of slot `from_slot_id` and place it in `to_well` of slot
    `to_slot_id`, as one motion.

    Both wells are checked, the source must be marked occupied and the destination empty, and
    the tube gripper must be homed, before anything moves: any failing returns `409`. The
    source is marked empty after the pick and the destination occupied after the place. A drive failure returns `503` and stops where it happened; a
    failed place leaves the tube held.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Run the pick and the place."""
        await cherry_picker.cherry_pick(
            request.from_slot_id, request.from_well, request.to_slot_id, request.to_well
        )

    await run_motion(worker, "cherry_pick", motion, "cherry_picker_cherry_pick_failed")
    return CherryPickerActionResponse(success=True)


@router.get(
    "/laser-calibration",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read the laser calibration being set up",
    responses=response_docs(model=CherryPickerLaserCalibrationResponse, errors=(401, 503)),
)
async def read_laser_calibration(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserCalibrationResponse:
    """The gantry and laser positions set so far, the laser reading, and the laser's current
    position in the gantry's frame. Returns `enabled=false` when the config leaves the cherry
    picker disabled."""
    return laser_calibration_response(get_cherry_picker(worker))


@router.post(
    "/laser-calibration/gantry",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Set the gantry side of the laser calibration",
    responses=response_docs(model=CherryPickerLaserCalibrationResponse, errors=(401, 403, 404, 409, 503)),
)
async def set_laser_calibration_gantry(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserCalibrationResponse:
    """Record the gantry's X, Y, Z now, with the tube gripper over the mark, as the gantry side.

    An unhomed axis, a cherry picker motion, or a running robot command returns `409`; a
    disabled cherry picker returns `404`; a drive that does not answer returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Record the gantry side."""
        await cherry_picker.calibration.set_gantry_position()

    await run_motion(worker, "laser_cal_gantry", motion, "cherry_picker_laser_calibration_failed")
    return laser_calibration_response(get_cherry_picker(worker))


@router.post(
    "/laser-calibration/laser-manual",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Set the laser side of the laser calibration",
    responses=response_docs(model=CherryPickerLaserCalibrationResponse, errors=(401, 403, 404, 409, 503)),
)
async def set_laser_calibration_laser_manual(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserCalibrationResponse:
    """Record the gantry's X, Y, Z now, with the laser moved by hand over the mark, as the laser
    side, with the distance read from the laser over its bus.

    A laser the config leaves off returns `409`; other refusals as for the gantry side; a drive
    or laser that does not answer returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Record the laser side."""
        await cherry_picker.calibration.set_laser_position()

    await run_motion(worker, "laser_cal_laser", motion, "cherry_picker_laser_calibration_failed")
    return laser_calibration_response(get_cherry_picker(worker))


@router.post(
    "/laser-calibration/save",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Calculate and save the laser calibration",
    responses=response_docs(model=CherryPickerLaserCalibrationResponse, errors=(401, 403, 404, 409, 503)),
)
async def save_laser_calibration(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserCalibrationResponse:
    """Place the laser at the gantry side minus the laser side (and, in Z, minus the laser
    reading) in the gantry's frame, and save it with the two sides to the cherry picker's
    calibration folder.

    Either side or the laser reading not set, a cherry picker motion, or a running robot command returns `409`; a
    disabled cherry picker returns `404`; a failed save returns `503` and leaves the laser
    where it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Calculate and save the calibration."""
        cherry_picker.calibration.set_laser_calibration()

    await run_motion(worker, "laser_cal_save", motion, "cherry_picker_laser_calibration_save_failed")
    return laser_calibration_response(get_cherry_picker(worker))


@router.post(
    "/laser-calibration/offset",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Set the laser offset by hand",
    responses=response_docs(model=CherryPickerLaserCalibrationResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def set_laser_offset(
    request: CherryPickerLaserOffsetRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserCalibrationResponse:
    """Place the laser at the given X, Y, Z in the gantry's frame, in place of a measured
    calibration, and save it to the cherry picker's calibration folder.

    A cherry picker motion or a running robot command returns `409`; a disabled cherry picker
    returns `404`; a failed save returns `503` and leaves the laser where it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Save the offset."""
        cherry_picker.calibration.set_laser_offset(request.x_mm, request.y_mm, request.z_mm)

    await run_motion(worker, "laser_cal_offset", motion, "cherry_picker_laser_calibration_save_failed")
    return laser_calibration_response(get_cherry_picker(worker))


@router.post(
    "/laser-sweep",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Record a laser sweep",
    responses=response_docs(model=CherryPickerLaserSweepResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def record_laser_sweep(
    request: CherryPickerLaserSweepRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerLaserSweepResponse:
    """Raise Z, fly X or Y from `start_mm` to `end_mm` with the other held at `fixed_mm`, reading
    the laser all the way, then home the gantry; return every reading.

    The request waits for the whole sweep and the home, up to a couple of minutes. An unhomed
    axis, a position outside travel, a sweep too long for its feed, a laser the config leaves
    off, a cherry picker motion, or a running robot command returns `409`; a disabled cherry
    picker returns `404`; a sweep that fails or is stopped part-way returns `503` and leaves
    the gantry where it stopped, unhomed.
    """
    sweeps: list[LaserSweep] = []

    async def motion(cherry_picker: CherryPicker) -> None:
        """Fly the sweep and keep its result."""
        sweeps.append(
            await cherry_picker.calibration.sweep_laser(
                request.axis, request.start_mm, request.end_mm, request.fixed_mm,
                feed_mm_s=request.feed_mm_s,
            )
        )

    await run_motion(worker, "laser_sweep", motion, "cherry_picker_laser_sweep_failed")
    return laser_sweep_response(sweeps[0], request.feed_mm_s)


@router.get(
    "/shelf-calibration",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read the shelf calibration being set up",
    responses=response_docs(model=CherryPickerShelfCalibrationResponse, errors=(401, 503)),
)
async def read_shelf_calibration(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfCalibrationResponse:
    """Every sweep line run so far with what it found and its readings, the shelf they put
    together once they are enough to save, and the shelf as saved now. Returns `enabled=false`
    when the config leaves the cherry picker disabled."""
    return shelf_calibration_response(get_cherry_picker(worker))


@router.post(
    "/shelf-calibration/edge",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Sweep one line for the shelf's front edge",
    responses=response_docs(model=CherryPickerShelfCalibrationResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def find_shelf_edge(
    request: CherryPickerShelfEdgeRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfCalibrationResponse:
    """Raise Z, sweep Y from `start_mm` down to `end_mm` at gantry X `x_mm`, home the gantry,
    and keep where the laser first met the shelf as edge line `line`. A line that finds no
    edge is kept with none, so its readings can be looked at.

    Refused and failing as a laser sweep is (`409`, `404`, `503`); a line that does not run from
    high to low returns `422`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Sweep the line and keep what it found."""
        await cherry_picker.calibration.find_shelf_edge(
            request.line, request.x_mm, request.start_mm, request.end_mm, feed_mm_s=request.feed_mm_s
        )

    await run_motion(worker, "shelf_cal_edge", motion, "cherry_picker_laser_sweep_failed")
    return shelf_calibration_response(get_cherry_picker(worker))


@router.post(
    "/shelf-calibration/dividers",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Sweep one line across the slot dividers",
    responses=response_docs(model=CherryPickerShelfCalibrationResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def find_slot_dividers(
    request: CherryPickerSlotDividerRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfCalibrationResponse:
    """Raise Z, sweep X from `start_mm` down to `end_mm` at gantry Y `y_mm`, home the gantry,
    and keep the dividers it crossed as divider line `line`.

    Refused and failing as a laser sweep is (`409`, `404`, `503`); a line that does not run from
    high to low returns `422`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Sweep the line and keep what it found."""
        await cherry_picker.calibration.find_slot_dividers(
            request.line, request.y_mm, request.start_mm, request.end_mm, feed_mm_s=request.feed_mm_s
        )

    await run_motion(worker, "shelf_cal_dividers", motion, "cherry_picker_laser_sweep_failed")
    return shelf_calibration_response(get_cherry_picker(worker))


@router.post(
    "/shelf-calibration/save",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Place the shelf and its slots where the sweeps found them, and save",
    responses=response_docs(model=CherryPickerShelfCalibrationResponse, errors=(401, 403, 404, 409, 503)),
)
async def save_shelf_calibration(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfCalibrationResponse:
    """Place the shelf's origin at the mean front edge Y and first divider X, lay out one slot
    per gap between dividers at the fitted pitch, and save the shelf and the fit to the cherry
    picker's calibration folder. The shelf's Z is not changed. Labware stays in its slot.

    Lines that are not enough to fit (an edge line with no edge, a divider line with fewer than
    two dividers or a different number from another), a slot the fit drops that holds labware,
    a cherry picker motion, or a running robot command returns `409`; a failed save returns
    `503` and leaves the shelf as it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Fit and save the shelf."""
        cherry_picker.calibration.set_shelf_calibration()

    await run_motion(worker, "shelf_cal_save", motion, "cherry_picker_shelf_calibration_save_failed")
    return shelf_calibration_response(get_cherry_picker(worker))


@router.get(
    "/slots",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read the shelf's slots",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 503)),
)
async def read_slots(worker: RobotWorker = Depends(get_robot_worker_or_error)) -> CherryPickerSlotsResponse:
    """Every slot with its origin in shelf frame and in the gantry's frame and the labware in it,
    and the labware definitions that can be placed. Returns `enabled=false` when the config
    leaves the cherry picker disabled."""
    return slots_response(get_cherry_picker(worker))


@router.post(
    "/slots/{slot_id}/move",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Move the gantry over a slot's origin",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 503)),
)
async def move_to_slot(
    slot_id: int, worker: RobotWorker = Depends(get_robot_worker_or_error)
) -> CherryPickerSlotsResponse:
    """Raise Z, move X and Y over the slot's origin, then return Z to the height it started
    at.

    A slot the shelf does not have, an origin outside travel, an unhomed axis, a cherry picker
    motion, or a running robot command returns `409`; a disabled cherry picker returns `404`; a
    drive that fails returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Move over the slot."""
        await cherry_picker.move_to_slot(slot_id)

    await run_motion(worker, "move_to_slot", motion, "cherry_picker_move_failed")
    return slots_response(get_cherry_picker(worker))


@router.post(
    "/slots/{slot_id}/wells/{well}/move",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Move the gantry over a well of a slot's labware",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 503)),
)
async def move_to_well(
    slot_id: int, well: str, worker: RobotWorker = Depends(get_robot_worker_or_error)
) -> CherryPickerSlotsResponse:
    """Raise Z, move X and Y over the well (such as `A1`) of the labware in the slot, then
    return Z to the height it started at.

    A slot the shelf does not have, an empty slot, a well the labware does not have, a target
    outside travel, an unhomed axis, a cherry picker motion, or a running robot command
    returns `409`; a disabled cherry picker returns `404`; a drive that fails returns `503`.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Move over the well."""
        await cherry_picker.move_to_well(slot_id, well)

    await run_motion(worker, "move_to_well", motion, "cherry_picker_move_failed")
    return slots_response(get_cherry_picker(worker))


@router.post(
    "/slots/{slot_id}/labware",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Place labware in a slot",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def add_slot_labware(
    slot_id: int,
    request: CherryPickerAddLabwareRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerSlotsResponse:
    """Place a copy of the labware definition `labware` in the slot and save the shelf; with
    `replace`, in place of the labware already there.

    An unknown labware or slot, a slot that already holds labware (without `replace`), a
    cherry picker motion, or a running robot command returns `409`; a disabled cherry picker
    returns `404`; a failed save returns `503` and leaves the slot as it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Place the labware."""
        cherry_picker.slots.add_labware(slot_id, request.labware, replace=request.replace)

    await run_motion(worker, "add_labware", motion, "cherry_picker_labware_save_failed")
    return slots_response(get_cherry_picker(worker))


@router.delete(
    "/slots/{slot_id}/labware",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Take the labware out of a slot",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 503)),
)
async def remove_slot_labware(
    slot_id: int, worker: RobotWorker = Depends(get_robot_worker_or_error)
) -> CherryPickerSlotsResponse:
    """Take the labware out of the slot and save the shelf.

    An unknown or empty slot, a cherry picker motion, or a running robot command returns
    `409`; a disabled cherry picker returns `404`; a failed save returns `503` and leaves the
    labware in the slot.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Take the labware out."""
        cherry_picker.slots.remove_labware(slot_id)

    await run_motion(worker, "remove_labware", motion, "cherry_picker_labware_remove_failed")
    return slots_response(get_cherry_picker(worker))


@router.put(
    "/slots/{slot_id}/wells/{well}/occupancy",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Mark a well of a slot's labware occupied or empty",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def set_well_occupancy(
    slot_id: int,
    well: str,
    request: CherryPickerWellOccupancyRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerSlotsResponse:
    """Mark the well (such as `A1`) of the labware in the slot occupied or empty and save the
    shelf, the labware's occupancy grid nested under its slot.

    A slot the shelf does not have, an empty slot, a well the labware does not have, a cherry
    picker motion, or a running robot command returns `409`; a disabled cherry picker returns
    `404`; a failed save returns `503` and leaves the well as it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Mark the well."""
        cherry_picker.slots.set_well_occupied(slot_id, well, request.occupied)

    await run_motion(worker, "set_well_occupancy", motion, "cherry_picker_occupancy_save_failed")
    return slots_response(get_cherry_picker(worker))


@router.put(
    "/slots/{slot_id}/occupancy",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Mark every well of a slot's labware occupied or empty",
    responses=response_docs(model=CherryPickerSlotsResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def set_labware_occupancy(
    slot_id: int,
    request: CherryPickerWellOccupancyRequest,
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerSlotsResponse:
    """Mark every well of the labware in the slot occupied (full) or empty and save the shelf,
    in one save.

    A slot the shelf does not have, an empty slot, a cherry picker motion, or a running robot
    command returns `409`; a disabled cherry picker returns `404`; a failed save returns `503`
    and leaves the grid as it was.
    """

    async def motion(cherry_picker: CherryPicker) -> None:
        """Mark the labware."""
        cherry_picker.slots.set_labware_occupied(slot_id, request.occupied)

    await run_motion(worker, "set_labware_occupancy", motion, "cherry_picker_occupancy_save_failed")
    return slots_response(get_cherry_picker(worker))


# Shelf assignment: which front-module shelf the cherry picker works over


@router.get(
    "/shelf-assignment",
    dependencies=[Depends(get_current_user), Depends(check_robot_enabled)],
    summary="Read the shelf assigned to the cherry picker",
    responses=response_docs(model=CherryPickerShelfAssignment, errors=(401, 503)),
)
async def read_shelf_assignment(
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfAssignment:
    """The front-module shelf assigned to the cherry picker, its cells, the cherry picker's
    calibrated slot count, and the cell under each slot when the two counts match. Returns
    `enabled=false` when the config leaves the cherry picker disabled."""
    return shelf_assignment_response(worker)


@router.put(
    "/shelf-assignment",
    dependencies=[Depends(require_permissions("storage:write")), Depends(check_robot_enabled)],
    summary="Assign a shelf to the cherry picker",
    responses=response_docs(model=CherryPickerShelfAssignment, errors=(401, 403, 404, 409, 422, 503)),
)
async def assign_shelf(
    request: CherryPickerShelfAssignmentRequest,
    session: AsyncSession = Depends(get_db),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfAssignment:
    """Give the cherry picker a front-module shelf, in place of any shelf it had, and save it to
    the config; with no `shelf_idx`, the top front shelf (largest index). From then on that
    shelf's cells take docked trays only: automatic storage skips them and an ordinary store
    into one is refused. Moves nothing.

    A disabled cherry picker returns `404`. A shelf the grid does not have returns `404`; one
    with an item stored in a cell, or a tray's home, returns `409`, as does one with a cell
    whose bin type is not Empty, a robot with work running or queued, or a bin docked under
    the cherry picker.
    """
    if not get_root_config().robot.cherry_picker.enabled:
        raise api_error(status.HTTP_404_NOT_FOUND, "cherry_picker_not_configured", "")
    await require_idle_robot(worker, session)
    grid = current_grid()
    shelf_idx = request.shelf_idx if request.shelf_idx is not None else top_shelf_idx(grid)
    if shelf_idx is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "cherry_picker_shelf_not_found", "")
    refusal = await shelf_assignment_refusal(session, grid, shelf_idx)
    if refusal == "cherry_picker_shelf_not_found":
        raise api_error(status.HTTP_404_NOT_FOUND, refusal, "")
    if refusal is not None:
        raise api_error(status.HTTP_409_CONFLICT, refusal, "")

    def apply(draft: RootConfig) -> None:
        """Set the shelf."""
        draft.robot.cherry_picker.shelf_idx = shelf_idx

    update_root_config(apply)
    await sync_robot_cell_locations(session)
    LOG.info("Assigned front shelf %s to the cherry picker", shelf_idx)
    return shelf_assignment_response(worker)


@router.delete(
    "/shelf-assignment",
    dependencies=[Depends(require_permissions("storage:write")), Depends(check_robot_enabled)],
    summary="Take the cherry picker's shelf back for storage",
    responses=response_docs(model=CherryPickerShelfAssignment, errors=(401, 403, 409, 503)),
)
async def clear_shelf_assignment(
    session: AsyncSession = Depends(get_db),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerShelfAssignment:
    """Take the cherry picker's shelf back: its cells become ordinary storage again. Clearing
    when no shelf is assigned changes nothing. Moves nothing. The next startup gives an
    enabled cherry picker with no shelf the top front shelf again, if it is free. Refused with
    `409` while the robot has work running or queued, or a bin is docked."""
    await require_idle_robot(worker, session)

    def apply(draft: RootConfig) -> None:
        """Clear the shelf."""
        draft.robot.cherry_picker.shelf_idx = None

    update_root_config(apply)
    await sync_robot_cell_locations(session)
    LOG.info("Cleared the cherry picker's shelf assignment")
    return shelf_assignment_response(worker)


# Racks: labware racks with their own barcode. A rack's tray is an ordinary item with the
# rack's barcode, stored and retrieved like any other, but only in a Labware cell; it moves
# from there to the cherry picker's shelf and back by dock and undock.


@router.get(
    "/racks",
    dependencies=[Depends(require_permissions("storage:read"))],
    summary="List the cherry picker's racks",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403)),
)
async def read_racks(session: AsyncSession = Depends(get_db)) -> CherryPickerRacksResponse:
    """Every registered rack: its barcode, labware, occupancy grid, the Labware cell it is
    stored in, and whether it is docked under the cherry picker."""
    return await racks_response(RackService(session, {}))


@router.post(
    "/racks",
    dependencies=[Depends(require_permissions("storage:write")), Depends(check_robot_enabled)],
    summary="Register a rack",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403, 404, 409, 422, 503)),
)
async def register_rack(
    request: CherryPickerRackRequest,
    session: AsyncSession = Depends(get_db),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
) -> CherryPickerRacksResponse:
    """Register a rack by its barcode, built to one of the cherry picker's labware definitions,
    not stored yet: store it at the IO box like any item, and it goes to a free Labware cell.
    Its grid is `occupancy_grid`, or every well holding a tube (`filled`, the default) or every
    well empty.

    A disabled cherry picker returns `404`. A barcode an item, a tray or another rack has, or a
    labware the cherry picker has no definition for, returns `409`; an empty or over-long
    barcode, or a grid that is not one 1 or 0 per well of that labware, returns `422`.
    """
    definitions = require_cherry_picker(worker).subassembly_manager.labware
    return await run_rack(
        RackService(session, definitions),
        lambda service: service.register(
            request.barcode, request.labware, request.occupancy_grid, filled=request.filled
        ),
    )


@router.delete(
    "/racks/{barcode}",
    dependencies=[Depends(require_permissions("storage:write"))],
    summary="Forget a rack",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403, 404, 409)),
)
async def delete_rack(barcode: str, session: AsyncSession = Depends(get_db)) -> CherryPickerRacksResponse:
    """Forget a rack. An unknown rack returns `404`; one still stored or docked returns `409`."""
    return await run_rack(RackService(session, {}), lambda service: service.delete(barcode))


@router.post(
    "/racks/{barcode}/dock",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Dock a rack's tray under a cherry picker slot",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403, 404, 409, 503)),
)
async def dock_rack(
    barcode: str,
    request: CherryPickerDockRequest,
    session: AsyncSession = Depends(get_db),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
    current_user: User = Depends(get_current_user),
) -> CherryPickerRacksResponse:
    """Queue the robot to carry the rack's tray from its Labware cell to the cell under the
    slot, with the cherry picker's gantry at 0 and held still first. When the tray arrives,
    the rack's labware is placed in the slot with the rack's occupancy grid; the rack reads
    `docking` until then, `docked` after. Returns every rack at once, without waiting.

    An unknown rack or slot, or a disabled cherry picker, returns `404`. `409` when the
    cherry picker has no shelf or its shelf has not one cell per slot, the slot holds labware
    or another rack, the rack is not stored in a Labware cell or is already docked, or the
    robot needs a reset or has other work queued.
    """
    service = RackDockingService(session)
    return await run_dock(
        lambda: service.start_dock(barcode, request.slot_id, worker, user_id=current_user.id), session
    )


@router.post(
    "/racks/{barcode}/undock",
    dependencies=[Depends(require_permissions("robot:control")), Depends(check_robot_enabled)],
    summary="Send a docked rack's tray back to its home cell",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403, 404, 409, 503)),
)
async def undock_rack(
    barcode: str,
    session: AsyncSession = Depends(get_db),
    worker: RobotWorker = Depends(get_robot_worker_or_error),
    current_user: User = Depends(get_current_user),
) -> CherryPickerRacksResponse:
    """Queue the robot to carry the rack's docked tray back to its Labware cell, with the
    cherry picker held clear first. When it arrives, the slot's occupancy grid is copied back
    to the rack and the slot emptied; the rack reads `undocking` until then, not docked after.
    Returns every rack at once, without waiting.

    An unknown rack or a disabled cherry picker returns `404`; a rack that is not docked, or a
    robot that needs a reset or has other work queued, returns `409`.
    """
    service = RackDockingService(session)
    return await run_dock(lambda: service.start_undock(barcode, worker, user_id=current_user.id), session)


@router.post(
    "/racks/{barcode}/put-home",
    dependencies=[Depends(require_permissions("robot:control"))],
    summary="Record a docked rack's tray as put back home by hand",
    responses=response_docs(model=CherryPickerRacksResponse, errors=(401, 403, 404, 409, 503)),
)
async def put_rack_home(barcode: str, session: AsyncSession = Depends(get_db)) -> CherryPickerRacksResponse:
    """Record that a person put the rack's tray back in its Labware cell after a dock or undock
    that failed or never finished: the rack's labware, if still in a cherry picker slot, comes
    back to the rack with its grid, and the rack reads not docked. A rack not docked changes
    nothing.

    An unknown rack returns `404`. `409` while the robot still has its move queued, or when the
    slot holds the rack and the cherry picker is not running to read its grid back. `503` when
    the cherry picker's slots cannot be saved.
    """
    worker = robot_core.robot_worker
    cherry_picker = None
    robot_idle = True
    if worker is not None:
        cherry_picker = get_cherry_picker(worker)
        try:
            await ensure_worker_queue_empty_for_bin_start(worker)
        except BinWorkflowConflict:
            robot_idle = False
    service = RackDockingService(session)
    return await run_dock(
        lambda: service.put_home_by_hand(barcode, cherry_picker, robot_idle=robot_idle), session
    )
