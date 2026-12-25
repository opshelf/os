from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Set
from pathlib import Path

from openshelf_os.common import AxisCoordinate
from openshelf_os.fridge import fridge_door_session, side_fridge
from openshelf_os.storage import CellStatus, StorageModuleCellLocation

from openshelf_os_server.core.cell_states import ungrippable_cell_locations
from openshelf_os_server.database.session import AsyncSessionLocal

from .models import *

logger = logging.getLogger(__name__)


def _write_gripper_debug_document(result: LaserAutoCalibrationGripperResult) -> None:
    timestamp = _get_timestamp().replace(":", "").replace("+0000", "Z").replace("+00:00", "Z")
    output_path = Path(_build_default_scans_dir()) / DEBUG_DIR_NAME / f"gripper-open-position-{timestamp}.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result.model_dump(mode="json"), indent="\t"), encoding="utf-8")


def _persist_gripper_open_position(worker: RobotWorker, open_position: int) -> None:
    config = get_root_config()
    next_config = config.model_copy(deep=True)
    next_config.robot.tool.gripper.open_position = int(open_position)
    save_root_config(next_config)
    worker._robot.reload_parameters()


async def calibrate_gripper_open_position(
    worker: RobotWorker,
    sides: list[StorageModuleSide],
    *,
    should_abort: Callable[[], bool] | None = None,
) -> LaserAutoCalibrationGripperResult:
    """Set robot.tool.gripper.open_position from where one tray on each side stops the fingers
    splayed fully open, at that cell's own z (`gripper_probe_cell`).

    open_position is one drive register for both sides, so the side whose hole stops the fingers
    widest sets it. The new value goes live, is checked with one more splay per side, and is only
    then persisted; a side without a steady grip (an empty cell, a multi-item bin) is skipped, and
    without any measurement or a failed check the drive keeps its previous value. When a side that
    has such a cell was not measured, the value only moves more open than the previous one.
    """
    tool = worker._robot._tool
    grid = worker._robot._grid
    async with AsyncSessionLocal() as session:
        excluded = await ungrippable_cell_locations(session) | door_blocked_cell_locations(worker._robot)
    previous = int(tool._gs.open_position)
    result = LaserAutoCalibrationGripperResult(previous_open_position=previous)
    measured = await _measure_sides(worker._robot, sides, result, should_abort, excluded)
    open_position = None

    if len(measured) > 0:
        open_position = laser_module.open_position_for_stop(min(int(sample.stop_position) for sample, _ in measured))
        measured_sides = {sample.side for sample, _ in measured}
        unmeasured = [
            _side_to_short_name(side)
            for side in (StorageModuleSide.FRONT, StorageModuleSide.BACK)
            if side not in measured_sides and gripper_probe_cell(grid, side, excluded) is not None
        ]

        if unmeasured and open_position >= previous:
            # An unmeasured side may need the widest hole's value from an earlier run: only ever move more open.
            result.open_position = previous
            result.skipped.append(
                f"open position stays 0x{previous:02X}: {', '.join(unmeasured)} not measured, "
                f"measured value 0x{open_position:02X} would be narrower"
            )
            laser_module.print_status(
                f"phase=gripper-open-position open_position=0x{previous:02X} kept (measured 0x{open_position:02X}, "
                f"unmeasured={','.join(unmeasured)})"
            )
            open_position = None

    if open_position is not None:
        result.open_position = open_position
        verified = False

        try:
            await tool._gs.set_open_position(open_position)

            for sample, coordinate in measured:
                if should_abort is not None and should_abort():
                    raise asyncio.CancelledError()

                async with fridge_door_session(side_fridge(worker._robot, sample.side)) as door:
                    if door is not None:
                        await door.open_for_x(coordinate.x)

                    state = await laser_module.probe_cell(tool, coordinate)

                sample.verify_state = str(state)
                sample.verified = bool(state.gripped and not state.dropped)

            verified = all(sample.verified for sample, _ in measured)
        finally:
            if not verified:
                await tool._gs.set_open_position(previous)

        if verified:
            _persist_gripper_open_position(worker, open_position)
            result.applied = True
        else:
            result.skipped.append(f"open position 0x{open_position:02X} gave no grip on the check splay")

        laser_module.print_status(
            f"phase=gripper-open-position previous=0x{previous:02X} open_position=0x{open_position:02X} "
            f"applied={result.applied}"
        )

    logger.info("gripper_open_position_calibration", extra={"result": result.model_dump(mode="json")})

    try:
        _write_gripper_debug_document(result)
    except OSError as exc:
        logger.warning("gripper_open_position_debug_write_failed", exc_info=exc)

    return result


def gripper_probe_cell(
    grid, side: StorageModuleSide, excluded: Set[tuple[str, int, int]] = frozenset()
) -> tuple[int, Any] | None:
    """The side's lowest shelf's leftmost calibrated cell with a tray in it, or None.

    An empty tray is preferred; a tray holding an item presents the same hole, but a multi-item
    bin may not give a steady grip. `excluded` holds the cells with no tray or a stale position.
    """
    if grid is None:
        return None

    cells = [
        (cell.status != CellStatus.AVAILABLE, int(shelf.shelf_idx), float(cell.calibration_point.x), int(cell.cell_idx), cell)
        for shelf in grid.get_side(side)
        for cell in shelf.cells
        if cell.status in (CellStatus.AVAILABLE, CellStatus.OCCUPIED)
        and (side.value, int(shelf.shelf_idx), int(cell.cell_idx)) not in excluded
        and cell.calibration_point is not None
        and (float(cell.calibration_point.x), float(cell.calibration_point.y)) != (0.0, 0.0)
    ]

    if len(cells) == 0:
        return None

    _, shelf_idx, _, _, cell = min(cells, key=lambda entry: entry[:4])

    return shelf_idx, cell


def door_blocked_cell_locations(robot: Any) -> set[tuple[str, int, int]]:
    """Fridge cells too close to the centre for the tool body to pass the open door."""
    fridge = side_fridge(robot, StorageModuleSide.BACK)

    if fridge is None or robot._grid is None:
        return set()

    return {
        (StorageModuleSide.BACK.value, int(shelf.shelf_idx), int(cell.cell_idx))
        for shelf in robot._grid.get_side(StorageModuleSide.BACK)
        for cell in shelf.cells
        if cell.calibration_point is not None and fridge.is_blocked_x(cell.calibration_point.x)
    }


async def _measure_sides(
    robot,
    sides: list[StorageModuleSide],
    result: LaserAutoCalibrationGripperResult,
    should_abort: Callable[[], bool] | None,
    excluded: Set[tuple[str, int, int]] = frozenset(),
) -> list[tuple[LaserAutoCalibrationGripperSample, AxisCoordinate]]:
    tool = robot._tool
    grid = robot._grid
    measured: list[tuple[LaserAutoCalibrationGripperSample, AxisCoordinate]] = []

    for side in sides:
        side_name = _side_to_short_name(side)
        probe = gripper_probe_cell(grid, side, excluded)

        if probe is None:
            result.skipped.append(f"{side_name}: no calibrated cell with a tray")
            continue

        shelf_idx, cell = probe
        location = StorageModuleCellLocation(side=side, shelf_idx=int(shelf_idx), cell_idx=int(cell.cell_idx))
        point = grid.get_cell_coordinate(location)
        coordinate = AxisCoordinate(
            x=point.x, y=point.y, s=0 if side == StorageModuleSide.FRONT else 1, z_offset=point.z_offset
        )

        async with fridge_door_session(side_fridge(robot, side)) as door:
            if door is not None:
                await door.open_for_x(coordinate.x)

            measurement = await laser_module.measure_hole_stop(tool, coordinate, should_abort=should_abort)

        sample = LaserAutoCalibrationGripperSample(
            side=side,
            shelf_idx=location.shelf_idx,
            cell_idx=location.cell_idx,
            z_offset_mm=float(coordinate.z_offset),
            positions=measurement.positions,
            states=measurement.states,
            stop_position=measurement.stop_position,
        )
        result.samples.append(sample)
        laser_module.print_status(
            f"phase=gripper-open-position side={side_name} cell={location.shelf_idx}:{location.cell_idx} "
            f"z_mm={coordinate.z_offset:.2f} positions={measurement.positions} stop={measurement.stop_position}"
        )

        if measurement.stop_position is None:
            result.skipped.append(f"{side_name}: no steady grip at {location.shelf_idx}:{location.cell_idx}")
            continue

        measured.append((sample, coordinate))

    return measured


class GripperRunnerMixin:
    async def _run_gripper_open_position_calibration(
        self,
        worker: RobotWorker,
        sides: list[StorageModuleSide],
    ) -> None:
        await self._update_snapshot(current_stage="gripper-open-position", state="running")
        result = await calibrate_gripper_open_position(worker, sides, should_abort=self._should_abort_work)
        await self._update_snapshot(gripper_open_position=result)
