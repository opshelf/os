"""Helpers behind the cherry picker routes: find the cherry picker, run its motions under the
manual-motion guard, and build the calibration, slot, shelf-assignment and rack responses."""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, status
from openshelf_os.cherry_picker.calibration.shelf_detection import fit_shelf
from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    SHELF_DETECTION,
    CherryPickerMotorName,
    LaserSweep,
    ShelfFit,
)
from openshelf_os.robot.worker import RobotWorker
from sqlalchemy.ext.asyncio import AsyncSession

from openshelf_os_server.core.bin_storage import (
    BinWorkflowConflict,
    ensure_worker_queue_empty_for_bin_start,
)
from openshelf_os_server.core.cherry_picker_shelf import (
    current_grid,
    docked_bin_on_shelf,
    shelf_cell_locations,
    top_shelf_idx,
)
from openshelf_os_server.core.cherry_picker_shelf import slot_cells as shelf_slot_cells
from openshelf_os_server.core.manual_motion import (
    get_manual_motion_operation,
    manual_motion_guard,
)
from openshelf_os_server.core.rack_docking import DockingError
from openshelf_os_server.core.racks import RackError, RackService
from openshelf_os_server.database.models import Rack
from openshelf_os_server.errors import api_error, hardware_api_error
from openshelf_os_server.routers.cherry_picker.models import (
    CherryPickerDividerLine,
    CherryPickerLaserCalibrationResponse,
    CherryPickerLaserSweepResponse,
    CherryPickerLaserSweepSample,
    CherryPickerRack,
    CherryPickerRacksResponse,
    CherryPickerSavedShelf,
    CherryPickerSavedSlot,
    CherryPickerShelfAssignment,
    CherryPickerShelfCalibrationResponse,
    CherryPickerShelfEdgeLine,
    CherryPickerShelfFit,
    CherryPickerSlot,
    CherryPickerSlotDivider,
    CherryPickerSlotLabware,
    CherryPickerSlotsResponse,
)
from openshelf_os_server.settings import get_root_config

LOG = logging.getLogger(__name__)

# Prefix of the manual-motion operation a cherry picker move holds.
OPERATION_PREFIX = "cherry_picker_move:"


def get_cherry_picker(worker: RobotWorker) -> CherryPicker | None:
    """The worker's cherry picker, or None when the config leaves it disabled."""
    return worker._robot.cherry_picker


def require_cherry_picker(worker: RobotWorker) -> CherryPicker:
    """The worker's cherry picker, or 404 cherry_picker_not_configured."""
    cherry_picker = get_cherry_picker(worker)
    if cherry_picker is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "cherry_picker_not_configured", "")
    return cherry_picker


def parse_motor_name(motor_name: str) -> CherryPickerMotorName:
    """`motor_name` as a cherry picker motor, or 404 motor_not_configured."""
    try:
        return CherryPickerMotorName(motor_name)
    except ValueError:
        raise api_error(status.HTTP_404_NOT_FOUND, "motor_not_configured", "") from None


def is_busy(cherry_picker: CherryPicker) -> bool:
    """Whether a cherry picker motion is running: one it started itself, or a move from these
    routes that holds the manual-motion lock. Motion on the LB4A's own bus does not count, since
    the cherry picker reads on a bus of its own."""
    operation = get_manual_motion_operation()
    return cherry_picker.is_moving or (operation is not None and operation.startswith(OPERATION_PREFIX))


async def run_motion(
    worker: RobotWorker,
    label: str,
    motion: Callable[[CherryPicker], Awaitable[None]],
    failure_code: str,
) -> None:
    """Run one cherry picker motion under the manual-motion guard, turning refusals into 409
    with their own code and other failures into 503 `failure_code`.

    A failure does not mark the robot as needing a home: recovery reads LB4A motor ids out of
    that reason, and the cherry picker's ids 3 and 4 would read as the stage and rotate."""
    cherry_picker = require_cherry_picker(worker)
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


async def run_move(
    worker: RobotWorker, motor_name: str, *, position: float | None, delta: float | None, z_guard: bool
) -> None:
    """Move one motor to `position`, or jog it by `delta`, with the Z-up rule kept unless
    `z_guard` is False (see run_motion)."""
    require_cherry_picker(worker)
    name = parse_motor_name(motor_name)

    async def motion(cherry_picker: CherryPicker) -> None:
        """Send the move or the jog."""
        if position is not None:
            await cherry_picker.move_motor(name, position, z_guard=z_guard)
        elif delta is not None:
            await cherry_picker.jog_motor(name, delta, z_guard=z_guard)

    await run_motion(worker, name, motion, "cherry_picker_move_failed")


def laser_calibration_response(cherry_picker: CherryPicker | None) -> CherryPickerLaserCalibrationResponse:
    """The cherry picker's laser calibration state, or enabled=false without one."""
    if cherry_picker is None:
        return CherryPickerLaserCalibrationResponse(enabled=False)
    cal = cherry_picker.calibration.laser_cal
    laser = cherry_picker.subassembly_manager.laser
    return CherryPickerLaserCalibrationResponse(
        enabled=True,
        gantry=cal.gantry,
        laser=cal.laser,
        laser_reading_mm=cal.laser_reading_mm,
        laser_position=(laser.x, laser.y, laser.z),
    )


def laser_sweep_response(sweep: LaserSweep, feed_mm_s: float) -> CherryPickerLaserSweepResponse:
    """`sweep` as the API returns it."""
    return CherryPickerLaserSweepResponse(
        axis=sweep.axis,
        start_mm=sweep.start_mm,
        end_mm=sweep.end_mm,
        fixed_mm=sweep.fixed_mm,
        feed_mm_s=feed_mm_s,
        rpm=sweep.rpm,
        capture_latency_s=sweep.capture_latency_s,
        dropped_slow_reads=sweep.dropped_slow_reads,
        failed_reads=sweep.failed_reads,
        duration_s=sweep.duration_s,
        samples=sweep_samples(sweep),
    )


def sweep_samples(sweep: LaserSweep) -> list[CherryPickerLaserSweepSample]:
    """`sweep`'s readings as the API returns them."""
    return [
        CherryPickerLaserSweepSample(
            position_mm=sample.position_mm,
            beam_position_mm=(
                sample.position_mm if sample.depth_position_mm is None else sample.depth_position_mm
            ),
            depth_mm=sample.depth_mm,
            elapsed_s=sample.elapsed_s,
        )
        for sample in sweep.samples
    ]


def shelf_fit_response(fit: ShelfFit) -> CherryPickerShelfFit:
    """`fit` as the API returns it."""
    return CherryPickerShelfFit(
        x_mm=fit.x_mm,
        y_mm=fit.y_mm,
        rotation_deg=fit.rotation_deg,
        rotation=fit.rotation,
        num_slots=fit.num_slots,
        pitch_mm=fit.pitch_mm,
        expected_pitch_mm=SHELF_DETECTION.expected_pitch_mm,
        residuals_mm=fit.residuals_mm,
        floor_mm=fit.floor_mm,
        edge_residual_mm=fit.edge_residual_mm,
        line_spread_mm=fit.line_spread_mm,
        agreement_tolerance_mm=SHELF_DETECTION.agreement_tolerance_mm,
        divider_skew_deg=fit.divider_skew_deg,
        widths_ok=fit.widths_ok,
    )


def shelf_calibration_response(cherry_picker: CherryPicker | None) -> CherryPickerShelfCalibrationResponse:
    """The cherry picker's shelf calibration state, or enabled=false without one."""
    if cherry_picker is None:
        return CherryPickerShelfCalibrationResponse(enabled=False)
    cal = cherry_picker.calibration.shelf_cal
    try:
        fit = shelf_fit_response(fit_shelf(cal))
    except CherryPickerRefusal:
        fit = None
    shelf = cherry_picker.subassembly_manager.shelf
    return CherryPickerShelfCalibrationResponse(
        enabled=True,
        edge_lines=[
            CherryPickerShelfEdgeLine(
                line=line, x_mm=found.x_mm, edge_y_mm=found.edge_y_mm, surface_mm=found.surface_mm,
                samples=sweep_samples(found.sweep),
            )
            for line, found in sorted(cal.edge_lines.items())
        ],
        divider_lines=[
            CherryPickerDividerLine(
                line=line,
                y_mm=found.y_mm,
                floor_mm=found.floor_mm,
                dividers=[
                    CherryPickerSlotDivider(
                        falling_mm=divider.falling_mm,
                        rising_mm=divider.rising_mm,
                        width_mm=divider.width_mm,
                        width_checked=divider.width_checked,
                    )
                    for divider in found.dividers
                ],
                samples=sweep_samples(found.sweep),
            )
            for line, found in sorted(cal.divider_lines.items())
        ],
        fit=fit,
        shelf=CherryPickerSavedShelf(
            x_mm=shelf.x,
            y_mm=shelf.y,
            z_mm=shelf.z,
            # The shelf's +Y is its transform's second column: (-cos, -sin) of the turn.
            rotation_deg=math.degrees(math.atan2(-shelf.transform[1][1], -shelf.transform[0][1])),
            num_slots=shelf.num_slots,
            pitch_mm=shelf.pitch,
            slots=[
                CherryPickerSavedSlot(id=slot.id, y_mm=slot.y, occupied=slot.is_occupied)
                for slot in sorted(shelf.slots, key=lambda slot: slot.id)
            ],
        ),
    )


def slots_response(cherry_picker: CherryPicker | None) -> CherryPickerSlotsResponse:
    """The cherry picker's slots, or enabled=false without one."""
    if cherry_picker is None:
        return CherryPickerSlotsResponse(enabled=False)
    manager = cherry_picker.subassembly_manager
    slots = []
    for slot in sorted(manager.shelf.slots, key=lambda slot: slot.id):
        gantry_x, gantry_y, gantry_z = manager.slot_origin(slot.id)
        labware = slot.labware
        slots.append(
            CherryPickerSlot(
                id=slot.id,
                shelf_x_mm=slot.x,
                shelf_y_mm=slot.y,
                gantry_x_mm=gantry_x,
                gantry_y_mm=gantry_y,
                gantry_z_mm=gantry_z,
                labware=None
                if labware is None
                else CherryPickerSlotLabware(
                    key=manager.labware_key(labware),
                    rows=labware.rows,
                    columns=labware.columns,
                    pitch_mm=labware.pitch,
                    tube=labware.tube.name,
                    occupancy_grid=labware.occupancy_grid,
                ),
            )
        )
    return CherryPickerSlotsResponse(enabled=True, labware=sorted(manager.labware), slots=slots)


def shelf_assignment_response(worker: RobotWorker) -> CherryPickerShelfAssignment:
    """The cherry picker's shelf assignment as the config and grid have it now."""
    settings = get_root_config().robot.cherry_picker
    if not settings.enabled:
        return CherryPickerShelfAssignment(enabled=False)
    cherry_picker = get_cherry_picker(worker)
    slot_count = len(cherry_picker.subassembly_manager.shelf.slots) if cherry_picker else None
    grid = current_grid()
    top = top_shelf_idx(grid)
    if settings.shelf_idx is None:
        return CherryPickerShelfAssignment(enabled=True, slot_count=slot_count, top_shelf_idx=top)
    cells = sorted(cell for _side, _shelf, cell in shelf_cell_locations(grid, settings.shelf_idx))
    slot_cells = (
        None
        if slot_count is None
        else shelf_slot_cells(grid, settings.shelf_idx, slot_count)
    )
    return CherryPickerShelfAssignment(
        enabled=True,
        shelf_idx=settings.shelf_idx,
        top_shelf_idx=top,
        cells=cells,
        slot_count=slot_count,
        slot_cells=slot_cells,
    )


async def require_idle_robot(worker: RobotWorker, session: AsyncSession) -> None:
    """Refuse a shelf assignment change while the robot has work running or queued, since
    that work was planned against the old set of reserved cells, and while a bin is docked
    under the cherry picker or on its way (cherry_picker_bins_docked)."""
    try:
        await ensure_worker_queue_empty_for_bin_start(worker)
    except BinWorkflowConflict as exc:
        raise api_error(status.HTTP_409_CONFLICT, exc.code, "", exc.params) from exc
    if await docked_bin_on_shelf(session):
        raise api_error(status.HTTP_409_CONFLICT, "cherry_picker_bins_docked", "")


def rack_response(rack: Rack, home: tuple[str, int, int] | None) -> CherryPickerRack:
    """A rack row as the API shows it, with the cell its tray is stored in."""
    return CherryPickerRack(
        barcode=rack.barcode,
        labware=rack.labware_key,
        occupancy_grid=rack.occupancy_grid,
        home=(
            {"side": home[0], "shelf_idx": home[1], "cell_idx": home[2]}
            if home is not None
            else None
        ),
        dock_status=rack.dock_status,
        docked_slot_id=rack.docked_slot_id,
    )


async def racks_response(service: RackService) -> CherryPickerRacksResponse:
    """Every rack, as the API shows them."""
    return CherryPickerRacksResponse(racks=[rack_response(rack, home) for rack, home in await service.list()])


async def run_rack(service: RackService, action: Callable[[RackService], Awaitable[object]]) -> CherryPickerRacksResponse:
    """Run one rack change, turning a refusal into its status and code, and return every rack."""
    try:
        await action(service)
    except RackError as exc:
        raise api_error(exc.status, exc.code, "", exc.params) from exc
    return await racks_response(service)


async def run_dock(start: Callable[[], Awaitable[object]], session: AsyncSession) -> CherryPickerRacksResponse:
    """Start a dock or undock, turning a refusal into its status and code, and return every
    rack: its tray reads docking or undocking until the robot's result settles it."""
    try:
        await start()
    except DockingError as exc:
        raise api_error(exc.status, exc.code, "", exc.params) from exc
    except BinWorkflowConflict as exc:
        raise api_error(status.HTTP_409_CONFLICT, exc.code, "", exc.params) from exc
    return await racks_response(RackService(session, {}))
