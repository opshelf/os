from __future__ import annotations

import dataclasses
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from openshelf_os.config.laser_scan import (
    LaserScanShelfInterceptConfig,
    LaserScanXYOffsetConfig,
    LaserScanZOffsetModelConfig,
)
from openshelf_os.laser_calibration import tray_dimensions
from openshelf_os_server.core.cell_states import cell_states, mark_positions_current
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.models import (
    Item,
    ItemLocation,
    StorageBin,
    StorageBinItem,
    StorageCellState,
)
from openshelf_os_server.database.session import AsyncSessionLocal
from sqlalchemy import delete, select, update

from .models import *


async def _occupied_cells(side: StorageModuleSide) -> frozenset[tuple[int, int]]:
    """Cells the database says hold an item or an at-home bin; grid statuses can be stale."""
    async with AsyncSessionLocal() as session:
        occupied = await StorageService(session).get_all_occupied_cells()

    return frozenset(
        (int(shelf_idx), int(cell_idx))
        for cell_side, shelf_idx, cell_idx, _ in occupied
        if cell_side == side.value
    )


async def _hidden_cells(side: StorageModuleSide) -> set[tuple[str, int, int]]:
    return {(side.value, shelf_idx, cell_idx) for shelf_idx, cell_idx in (await _occupied_cells(side)) | (await _kept_cells(side))}


async def _kept_cells(side: StorageModuleSide) -> frozenset[tuple[int, int]]:
    """Every active bin's home cell: its tray may be out, but the cell must stay for its return."""
    async with AsyncSessionLocal() as session:
        rows = await session.execute(
            select(StorageBin.side, StorageBin.shelf_idx, StorageBin.cell_idx).where(StorageBin.active.is_(True))
        )

    return frozenset(
        (int(shelf_idx), int(cell_idx)) for cell_side, shelf_idx, cell_idx in rows.all() if cell_side == side.value
    )


async def _side_has_records(side: StorageModuleSide) -> bool:
    """Whether the side records something: an item location, an active bin, or a bin still in
    the config (its database row may not exist yet)."""
    if await _hidden_cells(side):
        return True

    storage_settings = getattr(get_root_config(), "storage", None)

    return storage_settings is not None and any(
        entry.home_location.side == side.value for entry in storage_settings.bins
    )


class _SideNotApplicable(Exception):
    """Planning refused one side's scan (no opening, no tray face); never raised by tool motion."""


@dataclasses.dataclass
class _ClearedInventory:
    """What a changed layout took off one side, kept for a rollback and written to a record."""

    item_locations: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    # (bin row id, its members) for every active bin homed on the side
    bins: list[tuple[int, list[dict[str, Any]]]] = dataclasses.field(default_factory=list)
    # Notes and blocks are kept per cell index, which the new layout gives to other cells.
    cell_states: list[dict[str, Any]] = dataclasses.field(default_factory=list)


async def _clear_side_inventory(
    side: StorageModuleSide, bin_settings: list[Any], cleared: _ClearedInventory
) -> None:
    """Drop every item location and multi-item bin on the side; operators restore them by hand.

    `cleared` belongs to the caller and holds everything read before the deletes commit, so a
    cancellation landing anywhere in here, commit and session close included, still leaves
    the rollback what it needs.

    `bin_settings` are the side's bins already taken out of the config being saved; their
    database rows are deactivated and their members released, as for a removed bin. Everything
    is first written, with barcodes, to the calibration debug directory: a layout judged
    changed by mistake can then be put back by hand.
    """
    record: dict[str, Any] = {"side": side.value, "item_locations": [], "bins": []}

    async with AsyncSessionLocal() as session:
        for row, barcode in (
            await session.execute(select(ItemLocation, Item.barcode).join(Item).where(ItemLocation.side == side.value))
        ).all():
            entry = {"item_id": row.item_id, "side": row.side, "shelf_idx": row.shelf_idx, "cell_idx": row.cell_idx}
            cleared.item_locations.append(entry)
            record["item_locations"].append({**entry, "barcode": barcode})

        # by home cell: a labware bin may have no barcode
        settings_by_home = {
            (entry.home_location.side, entry.home_location.shelf_idx, entry.home_location.cell_idx): entry
            for entry in bin_settings
        }

        for bin_row in (
            await session.execute(
                select(StorageBin).where(StorageBin.active.is_(True), StorageBin.side == side.value)
            )
        ).scalars().all():
            members = [
                {"bin_id": member.bin_id, "item_id": member.item_id, "compartment": member.compartment, "barcode": barcode}
                for member, barcode in (
                    await session.execute(
                        select(StorageBinItem, Item.barcode)
                        .join(Item, Item.id == StorageBinItem.item_id)
                        .where(StorageBinItem.bin_id == bin_row.id)
                    )
                ).all()
            ]
            cleared.bins.append(
                (bin_row.id, [{key: value for key, value in member.items() if key != "barcode"} for member in members])
            )
            setting = settings_by_home.get((bin_row.side, bin_row.shelf_idx, bin_row.cell_idx))
            record["bins"].append(
                {
                    "barcode": bin_row.barcode,
                    "shelf_idx": bin_row.shelf_idx,
                    "cell_idx": bin_row.cell_idx,
                    "status": bin_row.status,
                    "config": None if setting is None else setting.model_dump(mode="json"),
                    "members": members,
                }
            )

        for (cell_side, shelf_idx, cell_idx), row in (await cell_states(session)).items():
            if cell_side == side.value:
                cleared.cell_states.append(
                    {
                        "side": cell_side,
                        "shelf_idx": shelf_idx,
                        "cell_idx": cell_idx,
                        "note": row.note,
                        "block": row.block,
                        "position_stale": row.position_stale,
                        "expected_shift_mm": row.expected_shift_mm,
                    }
                )
        record["cell_states"] = cleared.cell_states

        if record["item_locations"] or record["bins"] or record["cell_states"]:
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            path = Path(_build_default_scans_dir()) / DEBUG_DIR_NAME / f"cleared-inventory-{timestamp}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, indent="\t"), encoding="utf-8")
            laser_module.print_status(f"layout_changed side={side.value} inventory_record={path}")

        await session.execute(delete(ItemLocation).where(ItemLocation.side == side.value))
        await session.execute(delete(StorageCellState).where(StorageCellState.side == side.value))

        for bin_id, _ in cleared.bins:
            await session.execute(delete(StorageBinItem).where(StorageBinItem.bin_id == bin_id))
            await session.execute(update(StorageBin).where(StorageBin.id == bin_id).values(active=False))

        await session.commit()


async def _restore_side_inventory(cleared: _ClearedInventory) -> None:
    """Put back what is missing: safe after a clear that committed, partly or not at all."""
    async with AsyncSessionLocal() as session:
        present_cells = {
            (row.side, row.shelf_idx, row.cell_idx)
            for row in (
                await session.execute(
                    select(ItemLocation.side, ItemLocation.shelf_idx, ItemLocation.cell_idx).where(
                        ItemLocation.side.in_({row["side"] for row in cleared.item_locations})
                    )
                )
            ).all()
        }
        session.add_all(
            ItemLocation(**row)
            for row in cleared.item_locations
            if (row["side"], row["shelf_idx"], row["cell_idx"]) not in present_cells
        )
        present_states = await cell_states(session)
        session.add_all(
            StorageCellState(**row)
            for row in cleared.cell_states
            if (row["side"], row["shelf_idx"], row["cell_idx"]) not in present_states
        )
        present_items = set((await session.execute(select(StorageBinItem.item_id))).scalars().all())

        for bin_id, members in cleared.bins:
            await session.execute(update(StorageBin).where(StorageBin.id == bin_id).values(active=True))
            session.add_all(StorageBinItem(**member) for member in members if member["item_id"] not in present_items)

        await session.commit()


async def _sync_reserved_bin_homes(worker: RobotWorker) -> None:
    """The robot keeps bin homes out of ordinary stores; a removed bin's home must be released."""
    robot = getattr(worker, "_robot", None)

    if robot is None or not hasattr(robot, "set_reserved_cell_locations"):
        return

    from openshelf_os_server.core.bin_storage import sync_robot_cell_locations  # noqa: PLC0415 (imports this package)

    async with AsyncSessionLocal() as session:
        await sync_robot_cell_locations(session, robot)


def _get_x_axis_limit_mm(worker: RobotWorker) -> float | None:
    """Max reachable X for the tool carriage, or None when the motor does not expose it."""
    motor = getattr(getattr(worker._robot, "_tool", None), "_mx", None)
    limit = getattr(getattr(motor, "_params", None), "lim", None)

    if limit is None:
        laser_module.print_status("cell_unreachable=skipped reason=no_x_axis_limit")
        return None

    return float(limit)


def _get_x_axis_lower_limit_mm(worker: RobotWorker) -> float | None:
    """Min reachable X for the tool carriage, or None when the motor does not expose it."""
    motor = getattr(getattr(worker._robot, "_tool", None), "_mx", None)
    limit = getattr(getattr(motor, "_params", None), "lower_lim", None)

    if limit is None:
        return None

    return float(limit)


async def _live_side_geometry(
    worker: RobotWorker,
    scan_config: Any,
    side: StorageModuleSide,
    *,
    with_limits: bool = True,
) -> laser_module.SideToolGeometry:
    """The side's geometry as the tool holds it now, which is what its taught constants are judged against.

    The z reach needs the z travel limit and the pick extension; a tool without a z motor gives no
    reach limit instead of failing the apply.
    """
    tool = worker._robot._tool
    z_axis_limit_mm = (
        getattr(getattr(getattr(tool, "_mg", None), "_params", None), "lim", None) if with_limits else None
    )
    side_name = "FRONT" if side == StorageModuleSide.FRONT else "BACK"
    names = [f"ROTATION_{side_name}", _side_to_stage_extension_param_name(side), "Z_EXTENSION_PLACE"]

    if z_axis_limit_mm is not None:
        names.append("Z_EXTENSION_PICK")

    return laser_module.resolve_side_tool_geometry(
        scan_config=scan_config,
        side=side,
        tool_parameters={name: await tool.get_param(name) for name in names},
        z_axis_limit_mm=z_axis_limit_mm,
        x_axis_limit_mm=_get_x_axis_limit_mm(worker) if with_limits else None,
    )


async def _live_side_constants(
    worker: RobotWorker, scan_config: Any, side: StorageModuleSide
) -> laser_module.SideConstants:
    """The side's constants carried to the tool geometry as it is now.

    A side with no marker is untaught without the tool being asked anything.
    """
    if _has_taught_marker(scan_config, side) is False:
        x_mm, y_mm = laser_module.get_gripper_xy_correction(scan_config=scan_config, side=side)

        return laser_module.SideConstants(
            taught=laser_module.TaughtStatus(xy_taught=False, z_taught=False),
            correction_x_mm=float(x_mm),
            correction_y_mm=float(y_mm),
            z_model=laser_module.get_wall_depth_to_gripper_z_model(scan_config=scan_config, side=side),
        )

    return laser_module.resolve_side_constants(
        scan_config=scan_config,
        side=side,
        geometry=await _live_side_geometry(worker, scan_config, side, with_limits=False),
    )


def _rescan_config(config: Any, side: StorageModuleSide, constants: laser_module.SideConstants) -> Any:
    """A config copy carrying the side's constants as applied now; the rescan does not save it."""
    rescan_config = config.model_copy(deep=True)
    prefix = _side_to_short_name(side)
    setattr(
        rescan_config.robot.grid.scan,
        f"{prefix}_gripper_xy_correction_mm",
        LaserScanXYOffsetConfig(x_mm=constants.correction_x_mm, y_mm=constants.correction_y_mm),
    )
    setattr(rescan_config.robot.grid.scan, f"{prefix}_wall_depth_to_gripper_z_model", constants.z_model)

    return rescan_config


def _clear_hand_set(grid: Any, side: StorageModuleSide, shelf_idx: int, cell_idx: int | None = None) -> None:
    """Make the rescanned cells ordinary cells: no cell is a reference, so the scan rewrites them all."""
    for shelf in grid.get_side(side):
        if int(shelf.shelf_idx) != int(shelf_idx):
            continue

        for cell in shelf.cells:
            if cell_idx is None or int(cell.cell_idx) == int(cell_idx):
                cell.is_manual = False


def _shelf_cells(grid: Any, side: StorageModuleSide, shelf_idx: int) -> list[Any]:
    return [
        cell
        for shelf in grid.get_side(side)
        if int(shelf.shelf_idx) == int(shelf_idx)
        for cell in shelf.cells
        if cell.calibration_point is not None
    ]


def _keep_rescanned_sizes(before: list[Any], after: list[Any], hidden: set[int]) -> bool:
    """Give rescanned cells back their sizes when the rescan kept the layout, as a full run does.

    Shelf and cell rescans keep cell indices, so cells pair by cell_idx. Disturbed cells are paired
    ones that moved more than LAYOUT_SAME_MAX_MOVE_MM, after cells with no before cell, and before
    cells with no after cell that are not hidden (a gone cell holding an item is hidden, not gone).
    The layout is kept when at most LAYOUT_SAME_MAX_DISTURBED_CELLS cells are disturbed; then every
    paired cell that moved at most GRID_MATCH_CELL_WINDOW_MM (the full run's same-cell window) gets
    its dimensions back, moved or not; a pair displaced further is a different opening (a tray moved
    past its neighbour) and stays unsized. `after` is changed in place; returns whether the layout
    was kept.
    """
    before_by_idx = {int(cell.cell_idx): cell for cell in before}
    after_by_idx = {int(cell.cell_idx): cell for cell in after}
    paired = before_by_idx.keys() & after_by_idx.keys()
    distance_mm = {
        cell_idx: math.hypot(
            float(before_by_idx[cell_idx].calibration_point.x) - float(after_by_idx[cell_idx].calibration_point.x),
            float(before_by_idx[cell_idx].calibration_point.y) - float(after_by_idx[cell_idx].calibration_point.y),
        )
        for cell_idx in paired
    }
    moved = sum(1 for distance in distance_mm.values() if distance > laser_module.LAYOUT_SAME_MAX_MOVE_MM)
    disturbed = (
        moved
        + len(after_by_idx.keys() - before_by_idx.keys())
        + len(before_by_idx.keys() - after_by_idx.keys() - hidden)
    )

    if disturbed > laser_module.LAYOUT_SAME_MAX_DISTURBED_CELLS:
        return False

    for cell_idx, distance in distance_mm.items():
        if distance <= laser_module.GRID_MATCH_CELL_WINDOW_MM:
            after_by_idx[cell_idx].dimensions = before_by_idx[cell_idx].dimensions.model_copy(deep=True)

    return True


def _max_shift_mm(before: list[Any], after: list[Any]) -> float:
    points = {int(cell.cell_idx): cell.calibration_point for cell in after}
    return max(
        (
            math.hypot(
                float(cell.calibration_point.x) - float(points[int(cell.cell_idx)].x),
                float(cell.calibration_point.y) - float(points[int(cell.cell_idx)].y),
            )
            for cell in before
            if int(cell.cell_idx) in points
        ),
        default=0.0,
    )


async def _expected_shift_mm(side: StorageModuleSide, shelf_idx: int) -> float:
    """How far size changes declared since the last calibration may have moved this shelf's trays."""
    async with AsyncSessionLocal() as session:
        states = await cell_states(session)
    return max(
        (
            float(row.expected_shift_mm)
            for (cell_side, shelf, _), row in states.items()
            if cell_side == side.value and shelf == int(shelf_idx)
        ),
        default=0.0,
    )


def _shelf_cell_points(grid: Any, side: StorageModuleSide, shelf_idx: int) -> dict[int, Any]:
    return {
        int(cell.cell_idx): dataclasses.replace(cell.calibration_point)
        for shelf in grid.get_side(side)
        if int(shelf.shelf_idx) == int(shelf_idx)
        for cell in shelf.cells
        if cell.calibration_point is not None
    }


def _report_rescan_deltas(
    *, side: StorageModuleSide, shelf_idx: int, before: dict[int, Any], after: dict[int, Any]
) -> None:
    """Say how far a shelf or cell rescan moved the cells it rewrote: these runs have no decision step."""
    deltas = [
        (after[cell_idx].x - point.x, after[cell_idx].y - point.y, after[cell_idx].z_offset - point.z_offset)
        for cell_idx, point in before.items()
        if cell_idx in after and after[cell_idx] != point
    ]
    summary = (
        ""
        if len(deltas) == 0
        else " ".join(
            f"median_d{axis}_mm={median(delta[position] for delta in deltas):.3f} "
            f"max_abs_d{axis}_mm={max(abs(delta[position]) for delta in deltas):.3f}"
            for position, axis in enumerate("xyz")
        )
    )
    laser_module.print_status(
        f"rescan_delta side={side.value} shelf={int(shelf_idx)} moved_cells={len(deltas)} "
        f"new_cells={sorted(set(after) - set(before))} missing_cells={sorted(set(before) - set(after))} {summary}".rstrip()
    )


def _stamp_taught_at(scan_config: Any, plan: laser_module.SideApplyPlan, version_id: str, configured: Any) -> None:
    """Date the markers a plan installed new with the version they are saved under."""
    prefix = _side_to_short_name(plan.side)

    for name in ("gripper_xy_correction_mm", "wall_depth_to_gripper_z_model"):
        block = getattr(scan_config, f"{prefix}_{name}", None)

        if block is None or block.taught is None or block == getattr(configured, f"{prefix}_{name}", None):
            continue

        block.taught = block.taught.model_copy(update={"taught_at": version_id})


def _print_side_plan(plan: laser_module.SideApplyPlan) -> None:
    report = plan.report
    shift = (
        "none"
        if report.common_shift_x_mm is None
        else f"{report.common_shift_x_mm:.3f},{report.common_shift_y_mm:.3f}"
    )
    laser_module.print_status(
        f"apply_plan side={plan.side.value} mode={plan.mode} xy_method={report.xy_method} "
        f"z_source={report.z_source} correction_mm={report.correction_x_mm:.3f},{report.correction_y_mm:.3f} "
        f"z_intercept_mm={report.z_intercept_mm:.3f} common_shift_mm={shift} cells={report.cell_count} "
        f"matched={report.matched_count} new={len(report.new_cells)} removed={len(report.removed_cells)} "
        f"kept={len(report.kept_cells)} layout_changed={report.layout_changed} clamped={len(report.clamped_cells)} "
        f"estimated_depth={len(report.estimated_depth_cells)} changed_pins={','.join(report.changed_pins) or 'none'}"
    )


async def _install_applied_grid(worker: RobotWorker, grid_path: Path) -> None:
    """Hand the robot the applied grid with the database's stored items marked occupied.

    The grid file carries no inventory, and store allocation reads only the robot grid, so
    swapping it in bare let the next store pick a cell that still held a plate (Sentry
    OPENSHELF-API-CV).
    """
    grid = laser_module.load_grid(grid_path)
    async with AsyncSessionLocal() as session:
        occupied = await StorageService(session).get_all_occupied_cells()
    worker._robot._grid = grid
    worker._robot.sync_occupied_cells([(side, shelf_idx, cell_idx) for side, shelf_idx, cell_idx, _ in occupied])


def _report_unmeasured_shelves(
    analysis: Any, *, sampled_shelves: set[int], side: StorageModuleSide, anchor_intercept_mm: float
) -> None:
    for shelf in analysis.shelves:
        if len(shelf.cells) > 0 and int(shelf.shelf_idx) not in sampled_shelves:
            laser_module.print_status(
                f"grip_edge=shelf_unmeasured side={side.value} shelf={int(shelf.shelf_idx)} "
                f"y_mm={float(shelf.center_y_mm):.1f} uses_intercept_mm={anchor_intercept_mm:.3f}"
            )


class ApplyRunnerMixin:
    _change_report_sides: list[Any]

    async def _reject_rescan(self, **result: Any) -> None:
        """End an all-or-nothing run before anything is saved; the snapshot says why."""
        rescan = LaserAutoCalibrationRescan(accepted=False, **result)
        await self._update_snapshot(rescan=rescan)
        raise ValueError(f"the scan does not match the stored cells: {rescan.model_dump()}")

    async def _resolve_z_delta_model(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        scan_config: Any,
        *,
        source_grid: Any = None,
    ) -> tuple[float, float, list[tuple[float, float]], dict[tuple[int, int], float], float] | None:
        """(intercept, slope, shelf intercepts, measured cell z, wall depth gain) at the live stage
        for z_offset = gain * wall_depth + intercept + slope * grab_x, or None with no model.

        The model is the side's own (taught, or configured). With `z_stall_anchor_enabled` the grip
        edge of every scanned cell is measured around it instead (measured cell z, analysis keys).
        """
        model = laser_module.get_wall_depth_to_gripper_z_model(scan_config=scan_config, side=side)

        if model is None:
            return None

        if _z_stall_requested(scan_config) is True:
            return await self._derive_z_model_from_grip_edge(
                worker, side, analysis, scan_config, source_grid=source_grid, z_model=model
            )

        stage_extension_mm = float(await worker._robot._tool.get_param(_side_to_stage_extension_param_name(side)))

        return (
            laser_module.z_offset_model_intercept_at_stage(model=model, stage_extension_mm=stage_extension_mm),
            float(model.x_slope_mm_per_mm),
            laser_module.shelf_intercepts_at_stage(model=model, stage_extension_mm=stage_extension_mm),
            {},
            laser_module.z_model_wall_depth_gain(model),
        )

    async def _derive_z_model_from_grip_edge(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        scan_config: Any,
        *,
        source_grid: Any,
        z_model: Any,
    ) -> tuple[float, float, list[tuple[float, float]], dict[tuple[int, int], float], float]:
        """Give every regular cell its own z from where the gripper starts to grip it.

        The laser sees each tray face, but where the hook-shaped fingers catch the hole shifts per
        shelf (lb4a-3: 1.2-3.9mm against the wall) and by up to 1.25mm between trays on one shelf,
        so one intercept cannot place every cell. Each cell's edge is found with the gripper's
        object detection (`run_grip_edge_sweep`), searched around the depth the side's constant
        predicts, and its z is set mid-way to where the grip gives out deeper in. Each shelf's
        stored intercept is its deepest cell's, since the hook tolerates overshoot but not falling
        short, and places what was not measured (single-shelf rescans). A shelf where no cell
        grips steadily (multi-item bins) keeps the side's intercept and is reported.
        """
        stage_extension_mm = float(await worker._robot._tool.get_param(_side_to_stage_extension_param_name(side)))
        anchor_intercept_mm = laser_module.z_offset_model_intercept_at_stage(
            model=z_model, stage_extension_mm=stage_extension_mm
        )
        device_grid = getattr(worker._robot, "_grid", None) or source_grid
        disabled_cells = laser_module.excluded_probe_cells(
            grid=device_grid, side=side, analysis=analysis, scan_config=scan_config
        )
        configured_model = z_model
        slope_per_mm = float(z_model.x_slope_mm_per_mm)
        wall_depth_gain = laser_module.z_model_wall_depth_gain(z_model)
        metadata_path = getattr(analysis, "metadata_path", None)
        candidates = (
            laser_module.load_candidates_from_metadata(laser_module.load_json_file(metadata_path))
            if metadata_path is not None and Path(metadata_path).exists()
            else []
        )

        def sample_intercept_mm(sample: Any) -> float:
            return (
                float(sample.target_z_mm)
                - wall_depth_gain * float(sample.wall_depth_mm)
                - slope_per_mm * float(sample.grab_x_mm)
            )

        result = await laser_module.run_grip_edge_sweep(
            tool=worker._robot._tool,
            analysis=analysis,
            wall_depths=laser_module.wall_depths_by_cell(analysis=analysis, candidates=candidates),
            side=side,
            xy_offset=laser_module.get_gripper_xy_correction(scan_config=scan_config, side=side),
            intercept_mm=anchor_intercept_mm,
            slope_per_mm=slope_per_mm,
            wall_depth_gain=wall_depth_gain,
            excluded_cells=disabled_cells,
            x_axis_limit_mm=_get_x_axis_limit_mm(worker),
            x_axis_lower_limit_mm=_get_x_axis_lower_limit_mm(worker),
            should_abort=self._should_abort_work,
        )

        deepest_by_shelf: dict[int, Any] = {}

        for sample in result.samples:
            current = deepest_by_shelf.get(int(sample.shelf_idx))

            if current is None or sample_intercept_mm(sample) > sample_intercept_mm(current):
                deepest_by_shelf[int(sample.shelf_idx)] = sample

        shelf_intercepts = [
            (float(sample.grab_y_mm), sample_intercept_mm(sample)) for sample in deepest_by_shelf.values()
        ]
        cell_z_offsets = {
            (int(sample.shelf_idx), int(sample.cell_idx)): float(sample.target_z_mm) for sample in result.samples
        }
        _report_unmeasured_shelves(
            analysis,
            sampled_shelves={int(sample.shelf_idx) for sample in result.samples},
            side=side,
            anchor_intercept_mm=anchor_intercept_mm,
        )
        z_place_mm = float(await worker._robot._tool.get_param("Z_EXTENSION_PLACE"))
        # A partial scope measures only its own shelves: the stored entries of the others stay.
        stored_shelves = (
            []
            if configured_model is None
            else laser_module.shelf_intercepts_at_stage(model=configured_model, stage_extension_mm=stage_extension_mm)
        )
        shelf_intercepts += [
            (y_mm, intercept_mm)
            for y_mm, intercept_mm in stored_shelves
            if all(abs(y_mm - measured_y_mm) > laser_module.SHELF_INTERCEPT_MATCH_MM for measured_y_mm, _ in shelf_intercepts)
        ]

        for y_mm, intercept_mm in sorted(shelf_intercepts):
            laser_module.print_status(
                f"grip_edge=shelf_intercept side={side.value} y_mm={y_mm:.1f} intercept_mm={intercept_mm:.3f}"
            )

        self._install_shelf_z_model(
            scan_config,
            side,
            intercept_mm=anchor_intercept_mm,
            slope_per_mm=slope_per_mm,
            wall_depth_gain=wall_depth_gain,
            stage_extension_mm=stage_extension_mm,
            z_place_mm=z_place_mm,
            shelf_intercepts=shelf_intercepts,
        )

        return float(anchor_intercept_mm), slope_per_mm, shelf_intercepts, cell_z_offsets, wall_depth_gain

    def _install_shelf_z_model(
        self,
        scan_config: Any,
        side: StorageModuleSide,
        *,
        intercept_mm: float,
        slope_per_mm: float,
        wall_depth_gain: float,
        stage_extension_mm: float,
        z_place_mm: float,
        shelf_intercepts: list[tuple[float, float]],
    ) -> None:
        name = f"{_side_to_short_name(side)}_wall_depth_to_gripper_z_model"
        setattr(
            scan_config,
            name,
            LaserScanZOffsetModelConfig(
                intercept_mm=float(intercept_mm),
                x_slope_mm_per_mm=float(slope_per_mm),
                wall_depth_gain=float(wall_depth_gain),
                reference_stage_mm=float(stage_extension_mm),
                reference_z_place_mm=float(z_place_mm),
                shelf_intercepts=[
                    LaserScanShelfInterceptConfig(y_mm=float(y_mm), intercept_mm=float(shelf_mm))
                    for y_mm, shelf_mm in sorted(shelf_intercepts)
                ],
                # Carried over: the marker names the intercept it blessed, so a new one unteaches it.
                taught=getattr(getattr(scan_config, name, None), "taught", None),
            ),
        )

    async def _grip_edge_z_source(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        scan_config: Any,
        *,
        source_grid: Any,
        frame: laser_module.SideFrame,
    ) -> laser_module.ExternalZSource:
        """Measure every cell's z with the grip-edge sweep, searched around the side's depth constant.

        The sweep is aimed with the frame's xy correction and installs its model on a scratch
        copy of the config: the plan decides what is stored.
        """
        z_model = frame.constants.z_model

        if z_model is None:
            # The preflight refuses a side with no depth model before any motion.
            raise ValueError(f"grip edge: the {side.value} has no depth model to search around")

        sweep_config = scan_config.model_copy(deep=True)
        prefix = _side_to_short_name(side)
        setattr(
            sweep_config,
            f"{prefix}_gripper_xy_correction_mm",
            LaserScanXYOffsetConfig(x_mm=frame.correction_x_mm, y_mm=frame.correction_y_mm),
        )
        intercept_mm, slope_per_mm, shelf_intercepts, cell_z_offsets, wall_depth_gain = (
            await self._derive_z_model_from_grip_edge(
                worker,
                side,
                analysis,
                sweep_config,
                source_grid=source_grid,
                z_model=z_model,
            )
        )

        return laser_module.ExternalZSource(
            intercept_mm=intercept_mm,
            wall_depth_gain=wall_depth_gain,
            slope_per_mm=slope_per_mm,
            shelf_intercepts=tuple(shelf_intercepts),
            cell_z_offsets=cell_z_offsets,
            model=getattr(sweep_config, f"{prefix}_wall_depth_to_gripper_z_model"),
        )

    async def _plan_side(
        self, worker: RobotWorker, side: StorageModuleSide, analysis: Any
    ) -> laser_module.SideApplyPlan:
        """Plan one scanned side against the grid file as it is now; nothing is written."""
        config = get_root_config()
        scan_config = config.model_copy(deep=True).robot.grid.scan
        source_grid = laser_module.load_grid(Path(resolve_grid_path(config)))
        inputs = {
            "grid": source_grid,
            "analysis": analysis,
            "side": side,
            "scan_config": scan_config,
            "geometry": await _live_side_geometry(worker, scan_config, side),
            "occupied_cells": await _occupied_cells(side),
        }
        frame = None
        z_source = None

        if _z_stall_requested(scan_config) is True:
            try:
                frame = laser_module.resolve_side_frame(**inputs, external_z=True)
            except ValueError as exc:
                raise _SideNotApplicable(str(exc)) from exc

            z_source = await self._grip_edge_z_source(
                worker, side, analysis, scan_config, source_grid=source_grid, frame=frame
            )

        kept_cells = await _kept_cells(side)
        # The cherry picker's shelf is normally empty, so the scan would count its cells gone
        # and clear the side's inventory; it is calibrated on its own, from the cherry picker tab.
        from openshelf_os_server.core.cherry_picker_shelf import (
            CHERRY_PICKER_SIDE,
            cherry_picker_shelf,
        )

        assigned = cherry_picker_shelf()
        frozen_shelves = frozenset({assigned}) if assigned is not None and side == CHERRY_PICKER_SIDE else frozenset()

        try:
            plan = laser_module.plan_side_apply(
                **inputs, kept_cells=kept_cells, z_source=z_source, frame=frame, frozen_shelves=frozen_shelves
            )
        except ValueError as exc:
            raise _SideNotApplicable(str(exc)) from exc

        _print_side_plan(plan)

        return plan

    async def _commit_side_plan(self, worker: RobotWorker, plan: laser_module.SideApplyPlan) -> None:
        """Save one side's grid and constants under one version, rolling both back on failure.

        The grid is re-read and only the planned side replaced, and the constants are installed
        on the config as it is now, so nothing saved in between is reverted. A changed layout
        also drops the side's item locations and multi-item bins (removed from the config saved
        here, deactivated in the database); operators restore them by hand, and a failed commit
        puts them back.
        """
        config = get_root_config()
        next_config = config.model_copy(deep=True)
        version_id = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        laser_module.install_side_plan_config(next_config.robot.grid.scan, plan)
        _stamp_taught_at(next_config.robot.grid.scan, plan, version_id, config.robot.grid.scan)
        storage_settings = getattr(next_config, "storage", None)
        side_bins: list[Any] = []

        if plan.report.layout_changed is True and storage_settings is not None:
            side_bins = [entry for entry in storage_settings.bins if entry.home_location.side == plan.side.value]
            storage_settings.bins = [
                entry for entry in storage_settings.bins if entry.home_location.side != plan.side.value
            ]

        grid_path = Path(resolve_grid_path(config))
        source_grid = laser_module.load_grid(grid_path)
        storage_grid = laser_module.StorageGrid(
            front_module=plan.shelves if plan.side == StorageModuleSide.FRONT else list(source_grid.front_module),
            back_module=plan.shelves if plan.side == StorageModuleSide.BACK else list(source_grid.back_module),
            filename=source_grid.filename if source_grid.filename != "" else str(grid_path),
        )

        cleared = _ClearedInventory()

        try:
            storage_grid.save(version_id=version_id)
            save_root_config(next_config, version_id=version_id)
            worker._robot.reload_parameters()

            if plan.report.layout_changed is True:
                await _clear_side_inventory(plan.side, side_bins, cleared)
                laser_module.print_status(
                    f"layout_changed side={plan.side.value} cleared_item_locations={len(cleared.item_locations)} "
                    f"cleared_bins={len(cleared.bins)}"
                )
                await _sync_reserved_bin_homes(worker)

            # Inside the rollback, cancellation included: a robot left on the old grid over
            # committed files would store into cells the files no longer describe.
            await _install_applied_grid(worker, grid_path)
        except BaseException:
            try:
                source_grid.save()
            except Exception:
                logger.error("laser_auto_calibration_grid_rollback_failed", exc_info=True)

            if cleared.item_locations or cleared.bins or cleared.cell_states:
                try:
                    await _restore_side_inventory(cleared)
                    await _sync_reserved_bin_homes(worker)
                except Exception:
                    logger.error("laser_auto_calibration_inventory_rollback_failed", exc_info=True)

            try:
                save_root_config(config)
                worker._robot.reload_parameters()
            except Exception:
                logger.error("laser_auto_calibration_config_rollback_failed", exc_info=True)

            raise

        self._change_report_sides = [
            *getattr(self, "_change_report_sides", []),
            plan.report.model_copy(
                deep=True,
                update={
                    "cleared_item_location_count": len(cleared.item_locations),
                    "cleared_bin_count": len(cleared.bins),
                },
            ),
        ]
        await self._update_snapshot(
            change_report=LaserAutoCalibrationChangeReport(sides=list(self._change_report_sides))
        )

    async def _measure_tray_dimensions(
        self,
        side: StorageModuleSide,
        analysis: Any,
        shelves: list[Any],
        shelf_map: dict[int, int],
        *,
        measure_height: bool,
    ) -> list[tray_dimensions.TrayDimensionsRow]:
        """Write measured tray dims into `shelves` (not yet saved) and return the rows.

        Runs before the caller saves, so the dims share that save and its rollback. A failure
        only costs the dims: the calibration itself goes on. On a side with records, cells without a
        complete size are kept as they are.
        """
        from openshelf_os_server.core.cherry_picker_shelf import is_cherry_picker_shelf  # noqa: PLC0415 (imports this package)

        scan_config = get_root_config().robot.grid.scan

        if scan_config.tray_dimensions_enabled is not True:
            return []

        stored = [[cell.dimensions for cell in shelf.cells] for shelf in shelves]
        try:
            # Decided before the commit deletes the records. A tray may still hold an item the
            # records place elsewhere, so a side with records sizes only already sized cells.
            skip_unsized = await _side_has_records(side)
            # The cherry picker's shelf holds docked racks, not trays of its own.
            measurements = [
                measurement
                for measurement in tray_dimensions.measure_side_from_run(analysis, measure_height=measure_height)
                if not is_cherry_picker_shelf(side.value, shelf_map[measurement.analysis_shelf_idx])
            ]
            return tray_dimensions.apply_measurements(
                side=side,
                shelves=shelves,
                measurements=measurements,
                shelf_map=shelf_map,
                write_length=scan_config.tray_depth_write_enabled is True,
                skip_unsized=skip_unsized,
            )
        except Exception as exc:
            # All or nothing: a half-written side would be committed with the calibration.
            for shelf, dimensions in zip(shelves, stored, strict=True):
                for cell, cell_dimensions in zip(shelf.cells, dimensions, strict=True):
                    cell.dimensions = cell_dimensions
            logger.warning("laser_auto_calibration_tray_dimensions_failed", extra={"side": side.value}, exc_info=exc)
            laser_module.print_status(f"tray_dimensions side={side.value} failed")
            return []

    async def _record_tray_dimensions(self, analysis: Any, rows: list[tray_dimensions.TrayDimensionsRow]) -> None:
        """List committed rows in the snapshot (both sides) and next to the side's run metadata.

        Runs after the side's commit: a failure here is logged and never stops the next side.
        """
        if not rows:
            return

        self._tray_dimension_rows = [*getattr(self, "_tray_dimension_rows", []), *rows]
        try:
            for row in rows:
                laser_module.print_status(
                    f"tray_dimensions side={row.side.value} shelf={row.shelf_idx} width={row.width_mm} "
                    f"height={row.height_mm} length={row.length_mm} step={row.step_mm} "
                    f"applied={','.join(row.applied) or 'none'} flags={','.join(row.flags) or 'none'}"
                )
            await self._update_snapshot(tray_dimensions=list(self._tray_dimension_rows))
            tray_dimensions.write_rows(Path(analysis.metadata_path).parent, rows)
        except Exception as exc:
            logger.warning("laser_auto_calibration_tray_dimensions_record_failed", exc_info=exc)

    async def _persist_completed_results(
        self,
        worker: RobotWorker,
        completed_results: list[_CompletedSideResult],
    ) -> None:
        """Plan and commit each scanned side in turn.

        A side whose scan cannot be applied (no opening, no tray face) is reported after the
        others are committed: one side never discards another side's finished scan. Anything
        else, the grip-edge sweep's tool motion included, ends the run at once.
        """
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )
        self._change_report_sides = []
        self._tray_dimension_rows = []
        failures: list[tuple[StorageModuleSide, _SideNotApplicable]] = []

        for completed_result in completed_results:
            try:
                plan = await self._plan_side(worker, completed_result.side, completed_result.analysis)
            except _SideNotApplicable as exc:
                logger.error(
                    "laser_auto_calibration_side_not_applied",
                    extra={"side": completed_result.side.value},
                    exc_info=exc,
                )
                failures.append((completed_result.side, exc))
                continue

            rows = await self._measure_tray_dimensions(
                completed_result.side,
                completed_result.analysis,
                plan.shelves,
                # Each detected shelf pairs with one grid shelf, so all its cells map to the same one.
                {analysis_shelf: grid_shelf for (analysis_shelf, _), (grid_shelf, _) in plan.match.key_map.items()},
                measure_height=True,
            )
            await self._commit_side_plan(worker, plan)
            await self._record_tray_dimensions(completed_result.analysis, rows)

        # The kiosk reads cells from the status stream, which publishes only on commands and
        # safety changes; without this a connected kiosk keeps the old sizes.
        if any(row.applied for row in self._tray_dimension_rows):
            await worker.get_status_snapshot(force_refresh=True)

        if failures:
            side, exc = failures[0]
            raise ValueError(f"the {side.value} scan could not be applied: {exc}") from exc

    async def _persist_single_shelf_result(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        shelf_idx: int,
        *,
        expect_all: bool = False,
        trays_returned: bool = False,
    ) -> None:
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )

        config = get_root_config()
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        points_before = _shelf_cell_points(grid, side, shelf_idx)
        cells_before = [cell.model_copy(deep=True) for cell in _shelf_cells(grid, side, shelf_idx)]
        found = sum(len(shelf.cells) for shelf in analysis.shelves)
        expected = len(cells_before)

        # Before the grip edge sweep: it would reach for trays that are not where they seem.
        if expect_all is True and found != expected:
            await self._reject_rescan(found=found, expected=expected, reason="count_mismatch")

        _clear_hand_set(grid, side, shelf_idx)
        # The side's constants are applied as they are; a rescan never learns or saves them.
        apply_config = _rescan_config(
            config, side, await _live_side_constants(worker, config.robot.grid.scan, side)
        )
        # A side with no model at all keeps the shelf's existing z offsets.
        z_delta_model = await self._resolve_z_delta_model(
            worker,
            side,
            analysis,
            apply_config.robot.grid.scan,
            source_grid=grid,
        )

        reach_geometry = await _live_side_geometry(worker, apply_config.robot.grid.scan, side)
        rescanned = laser_module.apply_single_shelf_analysis(
            analysis=analysis,
            grid=grid,
            grid_path=grid_path,
            scan_config=apply_config.robot.grid.scan,
            side=side,
            target_shelf_idx=shelf_idx,
            z_delta_override_mm=None if z_delta_model is None else z_delta_model[0],
            z_delta_slope_per_mm=0.0 if z_delta_model is None else z_delta_model[1],
            shelf_intercepts=None if z_delta_model is None else z_delta_model[2],
            cell_z_offsets=None if z_delta_model is None else z_delta_model[3],
            wall_depth_gain=None if z_delta_model is None else z_delta_model[4],
            z_offset_max_mm=None if z_delta_model is None else reach_geometry.z_offset_max_mm,
            z_captured_stage_mm=None if z_delta_model is None else reach_geometry.stage_extension_mm,
        )

        cells_after = _shelf_cells(rescanned, side, shelf_idx)
        max_shift_mm = _max_shift_mm(cells_before, cells_after)

        rows: list[tray_dimensions.TrayDimensionsRow] = []

        if expect_all is True:
            limit_mm = laser_module.GRID_MATCH_CELL_WINDOW_MM + await _expected_shift_mm(side, shelf_idx)
            if max_shift_mm > limit_mm:
                await self._reject_rescan(
                    found=found, expected=expected, max_shift_mm=max_shift_mm, reason="moved_too_far"
                )
            # Every tray is accounted for, so each keeps its declared size however far it moved.
            sizes = {int(cell.cell_idx): cell.dimensions for cell in cells_before}
            for cell in cells_after:
                cell.dimensions = sizes[int(cell.cell_idx)].model_copy(deep=True)
            layout_kept = True
        else:
            hidden = {cell_idx for _, shelf, cell_idx in await _hidden_cells(side) if shelf == int(shelf_idx)}
            layout_kept = _keep_rescanned_sizes(cells_before, cells_after, hidden)
            # A shelf run flies no scout line, so it measures width and length only.
            self._tray_dimension_rows = []
            rows = await self._measure_tray_dimensions(
                side,
                analysis,
                list(rescanned.get_side(side)),
                {int(shelf.shelf_idx): int(shelf_idx) for shelf in analysis.shelves},
                measure_height=False,
            )

        rescanned.save()
        # First, so that a failure leaves the shelf blocked rather than in use at its old positions.
        await _install_applied_grid(worker, grid_path)

        if found == expected:
            if trays_returned is True:
                from openshelf_os_server.core.storage_layout import record_trays_found  # noqa: PLC0415 (imports this package)

                await record_trays_found(side.value, int(shelf_idx))
            async with AsyncSessionLocal() as session:
                await mark_positions_current(
                    session, [(side.value, int(shelf_idx), int(cell.cell_idx)) for cell in cells_after]
                )
        # A rescan can add cells; on the cherry picker's shelf they must be reserved at once.
        await _sync_reserved_bin_homes(worker)

        await self._update_snapshot(
            rescan=LaserAutoCalibrationRescan(
                accepted=True, found=found, expected=expected, max_shift_mm=max_shift_mm
            )
        )
        laser_module.print_status(f"rescan_layout side={side.value} shelf={int(shelf_idx)} kept={layout_kept}")
        _report_rescan_deltas(
            side=side,
            shelf_idx=shelf_idx,
            before=points_before,
            after=_shelf_cell_points(rescanned, side, shelf_idx),
        )
        await self._record_tray_dimensions(analysis, rows)
        if any(row.applied for row in rows):
            await worker.get_status_snapshot(force_refresh=True)

    async def _persist_single_cell_result(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        target: laser_module.SingleCellRescanTarget,
        candidate: laser_module.GapCandidateRegion,
        *,
        expect_all: bool = False,
        trays_returned: bool = False,
    ) -> None:
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )

        config = get_root_config()
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        detected_cell = laser_module.find_detected_cell_for_candidate(
            analysis=analysis,
            candidate=candidate,
        )

        if detected_cell is None:
            raise ValueError("No detected cell matched the single-cell calibration target")

        points_before = _shelf_cell_points(grid, side, target.shelf_idx)
        cells_before = [
            cell.model_copy(deep=True)
            for cell in _shelf_cells(grid, side, target.shelf_idx)
            if int(cell.cell_idx) == int(target.cell_idx)
        ]
        _clear_hand_set(grid, side, target.shelf_idx, target.cell_idx)
        rescan_config = _rescan_config(
            config, side, await _live_side_constants(worker, config.robot.grid.scan, side)
        )
        laser_module.apply_single_cell_rescan(
            grid=grid,
            target=target,
            side=side,
            detected_cell=detected_cell,
            scan_config=rescan_config.robot.grid.scan,
        )
        rescanned = [
            cell for cell in _shelf_cells(grid, side, target.shelf_idx) if int(cell.cell_idx) == int(target.cell_idx)
        ]

        max_shift_mm = _max_shift_mm(cells_before, rescanned)

        if expect_all is True and max_shift_mm > laser_module.GRID_MATCH_CELL_WINDOW_MM:
            await self._reject_rescan(found=1, expected=1, max_shift_mm=max_shift_mm, reason="moved_too_far")

        # One cell that stayed within the margin keeps its size.
        _keep_rescanned_sizes(cells_before, rescanned, set())
        grid.save()
        # First, so that a failure leaves the cell blocked rather than in use at its old position.
        await _install_applied_grid(worker, grid_path)
        if trays_returned is True:
            from openshelf_os_server.core.storage_layout import record_trays_found  # noqa: PLC0415 (imports this package)

            await record_trays_found(side.value, int(target.shelf_idx), int(target.cell_idx))
            await _sync_reserved_bin_homes(worker)
        await self._update_snapshot(
            rescan=LaserAutoCalibrationRescan(accepted=True, found=1, expected=1, max_shift_mm=max_shift_mm)
        )

        _report_rescan_deltas(
            side=side,
            shelf_idx=int(target.shelf_idx),
            before=points_before,
            after=_shelf_cell_points(grid, side, target.shelf_idx),
        )
