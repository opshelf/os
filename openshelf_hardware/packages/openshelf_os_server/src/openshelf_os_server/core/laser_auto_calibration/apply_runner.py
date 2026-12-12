from __future__ import annotations

import dataclasses
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Literal

from openshelf_os.config.laser_scan import (
    LaserScanShelfInterceptConfig,
    LaserScanXYOffsetConfig,
    LaserScanZOffsetModelConfig,
)
from openshelf_os.laser_calibration.defaults import Z_OFFSET_MODEL_PARAM_TOLERANCE_MM

from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.session import AsyncSessionLocal

from .models import *


def _reference_derivation_scope(
    requested_scope: Any,
) -> tuple[int | None, int | None] | None:
    """Shelf and cell the datum is derived from in this run's scan, or None when it cannot be seen.

    Thin adapter over `select_datum_derivation_scope`: the rule lives in the package so the
    scope-validation and apply paths cannot drift apart. A full-module scan sees every opening,
    so it frames the side from all of its manual cells (None, None). A shelf or cell rescan sees
    only its own part of the side: when that part *is* the datum the run re-frames from it, and
    otherwise the scan holds nothing to measure the frame against, so the run keeps the frame the
    datum already established rather than failing a routine rescan.
    """
    if requested_scope is None:
        return (None, None)

    return laser_module.select_datum_derivation_scope(
        mode=getattr(requested_scope, "mode", None),
        shelf_idx=getattr(requested_scope, "shelf_idx", None),
        cell_idx=getattr(requested_scope, "cell_idx", None),
    )


def _reference_offset_scan_config(
	scan_config: Any,
	side: StorageModuleSide,
	result: laser_module.ReferenceOffsetResult,
) -> None:
	"""Install a derived offset on the run's config, in place.

	The apply reads the offset from the scan config, and the caller saves that same config
	after a successful run: one assignment both frames the run and persists what it derived.
	A taught marker is carried over: it names the value it blessed, so it stops counting by
	itself when the derived value differs.
	"""
	name = f"{_side_to_short_name(side)}_gripper_xy_correction_mm"
	setattr(
		scan_config,
		name,
		LaserScanXYOffsetConfig(
			x_mm=float(result.offset_x_mm),
			y_mm=float(result.offset_y_mm),
			taught=getattr(getattr(scan_config, name, None), "taught", None),
		),
	)


def _build_reference_offset_entry(
	result: laser_module.ReferenceOffsetResult,
	*,
	applied: bool,
	persisted: bool,
) -> LaserAutoCalibrationReferenceOffset:
	return LaserAutoCalibrationReferenceOffset(
		side=result.side,
		offset_x_mm=float(result.offset_x_mm),
		offset_y_mm=float(result.offset_y_mm),
		spread_x_mm=float(result.spread_x_mm),
		spread_y_mm=float(result.spread_y_mm),
		sample_count=int(result.sample_count),
		intercept_mm=None if result.intercept_mm is None else float(result.intercept_mm),
		slope_per_mm=float(result.slope_per_mm),
		configured_offset_x_mm=result.configured_offset_x_mm,
		configured_offset_y_mm=result.configured_offset_y_mm,
		applied=applied,
		persisted=persisted,
		samples=[
			LaserAutoCalibrationReferenceOffsetSample(
				shelf_idx=int(sample.shelf_idx),
				cell_idx=int(sample.cell_idx),
				manual_x_mm=float(sample.manual_x_mm),
				manual_y_mm=float(sample.manual_y_mm),
				detected_x_mm=float(sample.detected_x_mm),
				detected_y_mm=float(sample.detected_y_mm),
				delta_x_mm=float(sample.delta_x_mm),
				delta_y_mm=float(sample.delta_y_mm),
				wall_depth_mm=sample.wall_depth_mm,
				derived_intercept_mm=sample.derived_intercept_mm,
			)
			for sample in result.samples
		],
		skipped=list(result.skipped),
		method=result.method,
		consensus_sample_count=int(result.consensus_sample_count),
		movers=list(result.movers),
	)

async def _occupied_cells(side: StorageModuleSide) -> frozenset[tuple[int, int]]:
    """Cells the database says hold an item or an at-home bin; grid statuses can be stale."""
    async with AsyncSessionLocal() as session:
        occupied = await StorageService(session).get_all_occupied_cells()

    return frozenset(
        (int(shelf_idx), int(cell_idx))
        for cell_side, shelf_idx, cell_idx, _ in occupied
        if cell_side == side.value
    )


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


async def _live_taught_status(
    worker: RobotWorker, scan_config: Any, side: StorageModuleSide
) -> laser_module.TaughtStatus:
    """Whether the side's constants are taught and valid for the tool as it is now.

    A side with no marker is untaught without the tool being asked anything, so a machine that
    was never taught runs exactly as before.
    """
    if _has_taught_marker(scan_config, side) is False:
        return laser_module.TaughtStatus(xy_taught=False, z_taught=False)

    return laser_module.check_side_taught(
        scan_config=scan_config,
        side=side,
        geometry=await _live_side_geometry(worker, scan_config, side, with_limits=False),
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


def _grid_fingerprint(grid_path: Path) -> str:
    try:
        return hashlib.sha256(grid_path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "missing"


def _stamp_taught_at(scan_config: Any, plan: laser_module.SideApplyPlan, version_id: str) -> None:
    """Date the markers a teach plan installed with the version they are saved under."""
    prefix = _side_to_short_name(plan.side)
    taught_blocks = [
        name
        for name, taught_now in (
            ("gripper_xy_correction_mm", plan.mode == "teach"),
            ("wall_depth_to_gripper_z_model", plan.report.z_source in ("median", "datum")),
        )
        if plan.config_changed and taught_now
    ]

    for name in taught_blocks:
        block = getattr(scan_config, f"{prefix}_{name}")
        block.taught = block.taught.model_copy(update={"taught_at": version_id})


def _change_report(
    pending: _PendingApply,
    plans: dict[StorageModuleSide, laser_module.SideApplyPlan],
    outcome: Literal["pending", "applied", "retaught", "discarded"],
) -> LaserAutoCalibrationChangeReport:
    offered: list[LaserAutoCalibrationDecision] = []

    if outcome == "pending":
        offered = ["apply", *(["reteach"] if pending.reteach_plans is not None else []), "discard"]

    return LaserAutoCalibrationChangeReport(
        outcome=outcome,
        decision_required=any(plan.decision_required for plan in pending.plans.values()),
        offered_decisions=offered,
        sides=[plan.report.model_copy(deep=True) for plan in plans.values()],
    )


def _print_side_plan(plan: laser_module.SideApplyPlan, *, reteach: bool = False) -> None:
    report = plan.report
    shift = (
        "none"
        if report.common_shift_x_mm is None
        else f"{report.common_shift_x_mm:.3f},{report.common_shift_y_mm:.3f}"
    )
    laser_module.print_status(
        f"apply_plan side={plan.side.value} mode={plan.mode} reteach={reteach} xy_method={report.xy_method} "
        f"z_source={report.z_source} correction_mm={report.correction_x_mm:.3f},{report.correction_y_mm:.3f} "
        f"z_intercept_mm={report.z_intercept_mm:.3f} common_shift_mm={shift} matched={report.matched_count} "
        f"new={len(report.new_cells)} missing={len(report.missing_cells)} clamped={len(report.clamped_cells)} "
        f"decision={plan.decision_required} reasons={','.join(plan.reasons) or 'none'}"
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
    analysis: Any, *, sampled_shelves: set[int], side: StorageModuleSide, manual_intercept_mm: float
) -> None:
    for shelf in analysis.shelves:
        if len(shelf.cells) > 0 and int(shelf.shelf_idx) not in sampled_shelves:
            laser_module.print_status(
                f"grip_edge=shelf_unmeasured side={side.value} shelf={int(shelf.shelf_idx)} "
                f"y_mm={float(shelf.center_y_mm):.1f} uses_intercept_mm={manual_intercept_mm:.3f}"
            )


class ApplyRunnerMixin:
    _reference_offset_entries: list[LaserAutoCalibrationReferenceOffset]

    def _resolve_manual_z_intercept(
        self,
        *,
        side: StorageModuleSide,
        manual_reference: laser_module.ReferenceOffsetResult | None,
    ) -> float:
        """The intercept the hand-calibrated cells imply, without which a probe proves nothing."""
        if manual_reference is None or manual_reference.intercept_mm is None:
            raise ValueError(
                f"z stall anchor: the {side.value} has no hand-calibrated reference cell with a laser "
                "wall depth, and the probe fit is not trustworthy without one; precalibrate a cell "
                "(cell calibration, 'keep manual') before probing"
            )

        laser_module.check_datum_stage_carry(manual_reference)

        return float(manual_reference.intercept_mm)

    async def _derive_z_model_from_grip_edge(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        scan_config: Any,
        *,
        source_grid: Any,
        manual_reference: laser_module.ReferenceOffsetResult | None,
    ) -> tuple[float, float, list[tuple[float, float]], dict[tuple[int, int], float], float]:
        """Give every regular cell its own z from where the gripper starts to grip it.

        The laser sees each tray face, but where the hook-shaped fingers catch the hole shifts per
        shelf (lb4a-3: 1.2-3.9mm against the wall) and by up to 1.25mm between trays on one shelf,
        so one intercept cannot place every cell. Each cell's edge is found with the gripper's
        object detection (`run_grip_edge_sweep`) and its z is set mid-way to where the grip gives out
        deeper in; the datum check compares edge + GRIP_EDGE_TARGET_MARGIN_MM; each shelf's stored
        intercept is its deepest cell's, since the hook tolerates overshoot but not falling short,
        and places what was not measured (single-shelf rescans). The datum's own edge is checked against its hand-set z, which
        refuses the run when they disagree by more than z_stall_manual_agreement_mm. A shelf where
        no cell grips steadily (multi-item bins) keeps the datum's intercept and is reported.
        """
        # Refused before any motion: the datum is what the measured edges are checked against.
        manual_intercept_mm = self._resolve_manual_z_intercept(side=side, manual_reference=manual_reference)
        device_grid = getattr(worker._robot, "_grid", None) or source_grid
        datum_cells = laser_module.datum_probe_cells(
            grid=device_grid, side=side, analysis=analysis, scan_config=scan_config
        )
        disabled_cells = (
            laser_module.excluded_probe_cells(grid=device_grid, side=side, analysis=analysis, scan_config=scan_config)
            - datum_cells
        )
        configured_model = laser_module.get_wall_depth_to_gripper_z_model(scan_config=scan_config, side=side)
        slope_per_mm = 0.0 if configured_model is None else float(configured_model.x_slope_mm_per_mm)
        wall_depth_gain = laser_module.z_model_wall_depth_gain(configured_model)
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

        tolerance_mm = float(scan_config.z_stall_manual_agreement_mm)
        datum_checked = False

        def check_datum(sample: Any) -> None:
            # Runs as soon as the first datum is probed: a datum several mm off would otherwise steer
            # every later search, and a too-deep one lets the hook push trays on the other shelves.
            nonlocal datum_checked

            if datum_checked:
                return

            if sample is None:
                raise ValueError(
                    "grip edge: the datum cell gave no steady grip within its search window; re-check its "
                    "hand-set z and the gripper (open position, object detection) before retrying"
                )

            disagreement_mm = sample_intercept_mm(sample) - manual_intercept_mm

            if abs(disagreement_mm) > tolerance_mm:
                raise ValueError(
                    f"grip edge: the datum cell's grip edge puts its z {abs(disagreement_mm):.2f}mm "
                    f"{'deeper' if disagreement_mm > 0 else 'shallower'} than its hand-set z (tolerance "
                    f"{tolerance_mm:.2f}mm); re-check the datum's z or its tray before retrying"
                )

            datum_checked = True

        result = await laser_module.run_grip_edge_sweep(
            tool=worker._robot._tool,
            analysis=analysis,
            wall_depths=laser_module.wall_depths_by_cell(analysis=analysis, candidates=candidates),
            side=side,
            xy_offset=laser_module.get_gripper_xy_correction(scan_config=scan_config, side=side),
            intercept_mm=manual_intercept_mm,
            slope_per_mm=slope_per_mm,
            wall_depth_gain=wall_depth_gain,
            preferred_cells=datum_cells,
            excluded_cells=disabled_cells,
            x_axis_limit_mm=_get_x_axis_limit_mm(worker),
            x_axis_lower_limit_mm=_get_x_axis_lower_limit_mm(worker),
            should_abort=self._should_abort_work,
            check_preferred=check_datum,
        )

        if len(datum_cells) > 0 and not datum_checked:
            # The sweep never reached a datum (e.g. past the x travel): nothing anchored the edges.
            check_datum(None)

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
            manual_intercept_mm=manual_intercept_mm,
        )
        stage_extension_mm = float(await worker._robot._tool.get_param(_side_to_stage_extension_param_name(side)))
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
            intercept_mm=manual_intercept_mm,
            slope_per_mm=slope_per_mm,
            wall_depth_gain=wall_depth_gain,
            stage_extension_mm=stage_extension_mm,
            z_place_mm=z_place_mm,
            shelf_intercepts=shelf_intercepts,
        )

        return float(manual_intercept_mm), slope_per_mm, shelf_intercepts, cell_z_offsets, wall_depth_gain

    def _record_reference_offset_result(
        self,
        entry: LaserAutoCalibrationReferenceOffset,
    ) -> list[LaserAutoCalibrationReferenceOffset]:
        """Replace this side's entry, so a re-derived value never reads as two results."""
        entries: list[LaserAutoCalibrationReferenceOffset] = [
            existing
            for existing in self._reference_offset_entries
            if existing.side != entry.side
        ]
        entries.append(entry)
        self._reference_offset_entries = entries

        return [stored.model_copy(deep=True) for stored in entries]

    async def _derive_reference_offset(
        self,
        *,
        side: StorageModuleSide,
        analysis: Any,
        source_grid: Any,
        occupied_cells: frozenset[tuple[int, int]] = frozenset(),
    ) -> laser_module.ReferenceOffsetResult | None:
        """Derive this side's xy offset from the hand-calibrated datum its scan can see.

        Returns None when the run's scope does not hold the bottom-left datum cell: the frame is
        anchored on that cell, and a scan of some other opening holds nothing to re-derive it
        from. The result is published before the apply touches anything, so a failure later still
        shows what the reference frame implied. The derived value is used and persisted by the
        caller, not here.
        """
        side_name = _side_to_module_name(side)
        derivation_scope = _reference_derivation_scope(self._snapshot.requested_scope)

        if derivation_scope is None:
            laser_module.print_status(
                f"reference_offset=skipped side={side_name} reason=datum_out_of_scan "
                f"datum={laser_module.REFERENCE_DATUM_SHELF_IDX}:{laser_module.REFERENCE_DATUM_CELL_IDX}"
            )
            return None

        shelf_idx, cell_idx = derivation_scope
        config = get_root_config()
        stage_extension_value = getattr(
            config.robot.tool.parameters, _side_to_stage_extension_param_name(side), None
        )
        # Stamped datums are carried to the stage the apply places at, so the intercept they imply
        # is the one the probe is judged against and the one a probe-less run installs.
        result = laser_module.derive_reference_offsets(
            grid=source_grid,
            analysis=analysis,
            side=side,
            scan_config=config.robot.grid.scan,
            shelf_idx=shelf_idx,
            cell_idx=cell_idx,
            stage_extension_mm=None if stage_extension_value is None else float(stage_extension_value),
            occupied_cells=occupied_cells,
        )
        laser_module.print_status(
            f"reference_offset_derivation side={side_name} method={result.method} "
            f"consensus_cells={result.consensus_sample_count} "
            f"samples={result.sample_count} offset_x_mm={result.offset_x_mm:.3f} "
            f"offset_y_mm={result.offset_y_mm:.3f} spread_x_mm={result.spread_x_mm:.3f} "
            f"spread_y_mm={result.spread_y_mm:.3f} "
            f"intercept_mm={'none' if result.intercept_mm is None else f'{result.intercept_mm:.3f}'}"
        )

        for mover in result.movers:
            laser_module.print_status(f"reference_offset_mover {mover}")

        if result.method == "manual" and result.sample_count == 1:
            laser_module.print_status(
                "reference_offset_warning single_reference_cell "
                "(only as precise as that cell's manual placement)"
            )

        for skipped in result.skipped:
            laser_module.print_status(f"reference_offset_skipped {skipped}")

        entries = self._record_reference_offset_result(
            _build_reference_offset_entry(result, applied=False, persisted=False)
        )
        await self._update_snapshot(reference_offset_results=entries)

        return result

    async def _publish_reference_offset_applied(
        self,
        result: laser_module.ReferenceOffsetResult,
        *,
        persisted: bool,
    ) -> None:
        entries = self._record_reference_offset_result(
            _build_reference_offset_entry(result, applied=True, persisted=persisted)
        )
        await self._update_snapshot(reference_offset_results=entries)

    async def _resolve_z_delta_model(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        scan_config: Any,
        *,
        allow_missing: bool = False,
        source_grid: Any = None,
        manual_reference: laser_module.ReferenceOffsetResult | None = None,
        allow_probe: bool = True,
    ) -> tuple[float, float, list[tuple[float, float]], dict[tuple[int, int], float], float] | None:
        """Resolve (intercept, slope, shelf intercepts, measured cell z, wall depth gain) for
        z_offset = gain * wall_depth + intercept + slope * grab_x; measured cell z (analysis keys)
        replaces that for its cells. Every path keeps the configured model's gain.

        A cell's intercept is its shelf's entry in the (grab y, intercept) list when it has one: the
        z stall probe measures every shelf, and the other paths carry what it stored.

        `z_stall_anchor_enabled` re-derives the model by probing the plate and replaces the
        configured one: a probed model is only valid for the machine it was probed on, which is
        the point of asking for it. Without the probe, a stamped hand-calibrated datum in the scan
        sets the intercept (keeping the configured slope) and is installed pinned to the live
        geometry; otherwise the configured model is carried to the live stage extension, and
        refused only when Z_EXTENSION_PLACE moved. `allow_probe` is False for a scan whose scope
        does not hold the datum the probed model is judged against, so a partial rescan keeps the
        model the machine already has.
        """
        if allow_probe is True and _z_stall_requested(scan_config) is True:
            return await self._derive_z_model_from_grip_edge(
                worker,
                side,
                analysis,
                scan_config,
                source_grid=source_grid,
                manual_reference=manual_reference,
            )

        configured_model = laser_module.get_wall_depth_to_gripper_z_model(scan_config=scan_config, side=side)
        datum_intercept_mm = laser_module.stamped_datum_intercept_mm(manual_reference)

        side_name = "front" if side == StorageModuleSide.FRONT else "back"

        if configured_model is None and datum_intercept_mm is None:
            if allow_missing is True:
                return None

            raise ValueError(
                f"no z offset source for the {side_name} module: configure "
                f"robot.grid.scan.{side_name}_wall_depth_to_gripper_z_model, extend the stage to the "
                "shelf extension in cell calibration and jog the bottom-left reference cell's z onto the "
                "tray and save it (the stage extension is recorded only when the z changes), or enable "
                "the z stall probe. "
                "Persisting without one would write z_offset=0 to every cell."
            )

        tool = worker._robot._tool
        stage_param = _side_to_stage_extension_param_name(side)
        stage_extension_value = await tool.get_param(stage_param)
        z_place_value = await tool.get_param("Z_EXTENSION_PLACE")

        if stage_extension_value is None or z_place_value is None:
            raise ValueError(f"{stage_param} and Z_EXTENSION_PLACE are required to apply the z offset model")

        stage_extension_mm = float(stage_extension_value)
        z_place_mm = float(z_place_value)

        slope_per_mm = 0.0 if configured_model is None else float(configured_model.x_slope_mm_per_mm)
        wall_depth_gain = laser_module.z_model_wall_depth_gain(configured_model)
        configured_intercept_mm = (
            None
            if configured_model is None
            else laser_module.z_offset_model_intercept_at_stage(
                model=configured_model,
                stage_extension_mm=stage_extension_mm,
            )
        )

        configured_shelves = (
            []
            if configured_model is None
            else laser_module.shelf_intercepts_at_stage(model=configured_model, stage_extension_mm=stage_extension_mm)
        )

        if datum_intercept_mm is not None:
            # The hand-calibrated datum is this machine's own z, so it sets the intercept; the
            # configured slope is kept because one opening cannot measure a tilt. Shelf intercepts
            # keep their offsets from the model intercept, which is the datum's on every install
            # path (a shelf entry is its deepest cell, not the datum). Installed on the run's
            # config, pinned to the live geometry, so later rescans stay consistent.
            shift_mm = 0.0 if configured_intercept_mm is None else datum_intercept_mm - configured_intercept_mm
            shelf_intercepts = [(y_mm, intercept_mm + shift_mm) for y_mm, intercept_mm in configured_shelves]
            self._install_shelf_z_model(
                scan_config,
                side,
                intercept_mm=datum_intercept_mm,
                slope_per_mm=slope_per_mm,
                wall_depth_gain=wall_depth_gain,
                stage_extension_mm=stage_extension_mm,
                z_place_mm=z_place_mm,
                shelf_intercepts=shelf_intercepts,
            )

            laser_module.print_status(
                f"z_offset_model=datum side={side_name} intercept_mm={datum_intercept_mm:.3f} "
                f"slope_per_mm={slope_per_mm:.6f} wall_depth_gain={wall_depth_gain:.3f} "
                f"stage_extension_mm={stage_extension_mm:.2f} z_place_mm={z_place_mm:.2f} configured_intercept_mm="
                f"{'none' if configured_intercept_mm is None else f'{configured_intercept_mm:.3f}'} "
                f"shelf_intercepts={len(shelf_intercepts)}"
            )
            return datum_intercept_mm, slope_per_mm, shelf_intercepts, {}, wall_depth_gain

        assert configured_model is not None and configured_intercept_mm is not None
        laser_module.require_z_offset_model_matches_z_place(
            model=configured_model,
            side=side,
            z_place_mm=z_place_mm,
            tolerance_mm=float(Z_OFFSET_MODEL_PARAM_TOLERANCE_MM),
        )
        laser_module.require_plausible_z_model(model=configured_model, side=side)
        laser_module.print_status(
            f"z_offset_model=config side={side_name} intercept_mm={configured_intercept_mm:.3f} "
            f"slope_per_mm={slope_per_mm:.6f} wall_depth_gain={wall_depth_gain:.3f} "
            f"stage_extension_mm={stage_extension_mm:.2f} pinned_stage_mm={float(configured_model.reference_stage_mm):.2f} z_place_mm={z_place_mm:.2f} "
            f"shelf_intercepts={len(configured_shelves)}"
        )
        return configured_intercept_mm, slope_per_mm, configured_shelves, {}, wall_depth_gain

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
        occupied_cells: frozenset[tuple[int, int]],
    ) -> laser_module.ExternalZSource:
        """Measure every cell's z with the grip-edge sweep, anchored on the hand-set datum as before.

        The sweep is aimed with the frame's xy correction and installs its model on a scratch
        copy of the config: the plan decides what is stored.
        """
        reference = frame.reference or await self._derive_reference_offset(
            side=side,
            analysis=analysis,
            source_grid=source_grid,
            occupied_cells=occupied_cells,
        )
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
                manual_reference=reference,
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

    async def _plan_completed_results(
        self,
        worker: RobotWorker,
        completed_results: list[_CompletedSideResult],
    ) -> _PendingApply:
        """Plan every scanned side against the grid file as it is now; nothing is written."""
        config = get_root_config()
        scan_config = config.model_copy(deep=True).robot.grid.scan
        grid_path = Path(resolve_grid_path(config))
        source_grid = laser_module.load_grid(grid_path)
        # Taken after the load: loading may rewrite a legacy file, and the commit compares against this.
        grid_fingerprint = _grid_fingerprint(grid_path)
        plans: dict[StorageModuleSide, laser_module.SideApplyPlan] = {}
        reteach_plans: dict[StorageModuleSide, laser_module.SideApplyPlan] | None = {}

        for completed_result in completed_results:
            side = completed_result.side
            analysis = completed_result.analysis
            occupied_cells = await _occupied_cells(side)
            geometry = await _live_side_geometry(worker, scan_config, side)
            inputs = {
                "grid": source_grid,
                "analysis": analysis,
                "side": side,
                "scan_config": scan_config,
                "geometry": geometry,
                "occupied_cells": occupied_cells,
            }
            frame = None
            z_source = None

            if _z_stall_requested(scan_config) is True:
                frame = laser_module.resolve_side_frame(**inputs, external_z=True)
                z_source = await self._grip_edge_z_source(
                    worker,
                    side,
                    analysis,
                    scan_config,
                    source_grid=source_grid,
                    frame=frame,
                    occupied_cells=occupied_cells,
                )

            plan = laser_module.plan_side_apply(**inputs, z_source=z_source, frame=frame)
            plans[side] = plan
            _print_side_plan(plan)

            if plan.frame.reference is not None:
                await self._update_snapshot(
                    reference_offset_results=self._record_reference_offset_result(
                        _build_reference_offset_entry(plan.frame.reference, applied=False, persisted=False)
                    )
                )

            if plan.mode != "follow" or reteach_plans is None:
                continue

            # Re-teaching keeps the grid: the frame comes from the same scan and the same grid.
            try:
                reteach_frame = (
                    None
                    if z_source is None
                    else laser_module.resolve_side_frame(**inputs, force_teach=True, external_z=True)
                )
                reteach_plans[side] = laser_module.plan_side_apply(
                    **inputs, force_teach=True, z_source=z_source, frame=reteach_frame
                )
                _print_side_plan(reteach_plans[side], reteach=True)
            except ValueError:
                logger.warning("laser_auto_calibration_reteach_unavailable", exc_info=True)
                reteach_plans = None

        return _PendingApply(
            session_id=self._snapshot.session_id,
            grid_path=grid_path,
            grid_fingerprint=grid_fingerprint,
            source_grid=source_grid,
            plans=plans,
            reteach_plans=reteach_plans or None,
        )

    async def _commit_pending_apply(
        self,
        worker: RobotWorker,
        pending: _PendingApply,
        plans: dict[StorageModuleSide, laser_module.SideApplyPlan],
        outcome: Literal["applied", "retaught"],
    ) -> None:
        """Save the plans' grid and constants under one version, rolling both back on failure.

        The constants are installed on the config as it is now, not as it was when the plans
        were made, so a setting saved in between is not reverted.
        """
        config = get_root_config()
        next_config = config.model_copy(deep=True)
        version_id = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")

        for plan in plans.values():
            laser_module.install_side_plan_config(next_config.robot.grid.scan, plan)
            _stamp_taught_at(next_config.robot.grid.scan, plan, version_id)

        source_grid = pending.source_grid
        storage_grid = laser_module.StorageGrid(
            front_module=(
                plans[StorageModuleSide.FRONT].shelves
                if StorageModuleSide.FRONT in plans
                else list(source_grid.front_module)
            ),
            back_module=(
                plans[StorageModuleSide.BACK].shelves
                if StorageModuleSide.BACK in plans
                else list(source_grid.back_module)
            ),
            filename=source_grid.filename if source_grid.filename != "" else str(pending.grid_path),
        )

        try:
            storage_grid.save(version_id=version_id)
            save_root_config(next_config, version_id=version_id)
            worker._robot.reload_parameters()
            # Inside the rollback, cancellation included: a robot left on the old grid over
            # committed files would store into cells the files no longer describe.
            await _install_applied_grid(worker, pending.grid_path)
        except BaseException:
            try:
                source_grid.save()
            except Exception:
                logger.error("laser_auto_calibration_grid_rollback_failed", exc_info=True)

            try:
                save_root_config(config)
                worker._robot.reload_parameters()
            except Exception:
                logger.error("laser_auto_calibration_config_rollback_failed", exc_info=True)

            raise

        for plan in plans.values():
            if plan.frame.reference is not None:
                await self._publish_reference_offset_applied(plan.frame.reference, persisted=plan.config_changed)

        await self._update_snapshot(change_report=_change_report(pending, plans, outcome))

    async def _persist_completed_results(
        self,
        worker: RobotWorker,
        completed_results: list[_CompletedSideResult],
    ) -> None:
        """Plan the scanned sides, then commit them, or hold them for the operator's decision."""
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )
        pending = await self._plan_completed_results(worker, completed_results)

        if any(plan.decision_required for plan in pending.plans.values()):
            self._pending_apply = pending
            await self._update_snapshot(change_report=_change_report(pending, pending.plans, "pending"))
            return

        await self._commit_pending_apply(worker, pending, pending.plans, "applied")

    async def _persist_single_shelf_result(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        shelf_idx: int,
    ) -> None:
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )

        config = get_root_config()
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        points_before = _shelf_cell_points(grid, side, shelf_idx)
        # The probe's model is judged against the datum, so a rescan whose scope does not hold the
        # datum cannot fit one: it keeps whatever model the machine already has.
        datum_in_scan = _reference_derivation_scope(self._snapshot.requested_scope) is not None
        z_stall_requested = _z_stall_requested(config.robot.grid.scan) and datum_in_scan
        # A taught constant is applied as it is: a rescan of the datum's shelf neither re-derives
        # nor rewrites it. An untaught one, and the probe, still read the hand-set datum.
        taught = await _live_taught_status(worker, config.robot.grid.scan, side)
        reference_result = None

        if taught.xy_taught is False or taught.z_taught is False or z_stall_requested is True:
            reference_result = await self._derive_reference_offset(
                side=side,
                analysis=analysis,
                source_grid=grid,
                occupied_cells=await _occupied_cells(side),
            )

        frames_from_reference = reference_result is not None and taught.xy_taught is False
        z_reference = None if taught.z_taught is True and z_stall_requested is False else reference_result

        # Both derivations write to the config copy, and that copy is what gets saved: editing the
        # live config in place would leave the probe's model unpersisted if the apply then failed.
        apply_config = config

        # The stamped datum installs its model on the config too, so any reference needs the copy.
        if reference_result is not None or z_stall_requested is True:
            apply_config = config.model_copy(deep=True)

            if frames_from_reference is True:
                _reference_offset_scan_config(apply_config.robot.grid.scan, side, reference_result)

        # A single-shelf rescan may legitimately run with no z source at all: apply_single_shelf_analysis
        # then leaves the shelf's existing z offsets alone rather than rebuilding them.
        z_delta_model = await self._resolve_z_delta_model(
            worker,
            side,
            analysis,
            apply_config.robot.grid.scan,
            allow_missing=True,
            source_grid=grid,
            # Without a reference the stored model is used as it is, which is what a taught one asks for.
            manual_reference=z_reference,
            allow_probe=datum_in_scan,
        )

        reach_geometry = await _live_side_geometry(worker, apply_config.robot.grid.scan, side)
        laser_module.apply_single_shelf_analysis(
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

        if apply_config is not config:
            save_root_config(apply_config)

        if frames_from_reference is True:
            await self._publish_reference_offset_applied(reference_result, persisted=True)

        _report_rescan_deltas(
            side=side,
            shelf_idx=shelf_idx,
            before=points_before,
            after=_shelf_cell_points(laser_module.load_grid(grid_path), side, shelf_idx),
        )
        await _install_applied_grid(worker, grid_path)

    async def _persist_single_cell_result(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        analysis: Any,
        target: laser_module.SingleCellRescanTarget,
        candidate: laser_module.GapCandidateRegion,
    ) -> None:
        await self._update_snapshot(
            state="applying",
            current_stage="apply",
        )

        config = get_root_config()
        scan_config = config.robot.grid.scan
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        detected_cell = laser_module.find_detected_cell_for_candidate(
            analysis=analysis,
            candidate=candidate,
        )

        if detected_cell is None:
            raise ValueError("No detected cell matched the single-cell calibration target")

        points_before = _shelf_cell_points(grid, side, target.shelf_idx)
        # A run scoped to some other opening cannot see the datum, so neither the frame nor a
        # probed model can be re-derived from it.
        datum_in_scan = _reference_derivation_scope(self._snapshot.requested_scope) is not None
        z_stall_requested = _z_stall_requested(scan_config) and datum_in_scan
        # A taught correction is applied as it is, to the datum cell like any other; only the
        # probe still reads the hand-set datum. A cell rescan never re-derives z without it.
        taught = await _live_taught_status(worker, scan_config, side)
        reference_result = None

        if taught.xy_taught is False or z_stall_requested is True:
            reference_result = await self._derive_reference_offset(
                side=side,
                analysis=analysis,
                source_grid=grid,
                occupied_cells=await _occupied_cells(side),
            )

        frames_from_reference = reference_result is not None and taught.xy_taught is False
        next_config = config

        if frames_from_reference is True or z_stall_requested is True:
            next_config = config.model_copy(deep=True)

        if frames_from_reference is True:
            # The scanned cell *is* the reference: rewriting it from its own detection would
            # replace the operator's datum with the derived frame it just defined.
            laser_module.print_status(
                f"single_cell_apply=skipped reason=manual_reference_cell "
                f"cell={int(target.shelf_idx)}:{int(target.cell_idx)}"
            )
            _reference_offset_scan_config(next_config.robot.grid.scan, side, reference_result)
        else:
            laser_module.apply_single_cell_rescan(
                grid=grid,
                target=target,
                side=side,
                detected_cell=detected_cell,
                scan_config=next_config.robot.grid.scan,
            )

        if z_stall_requested is True:
            # One opening is one intercept: this verifies the cell's own datum by contact, and
            # keeps whatever slope the machine already has (resolve_probed_slope decides that).
            await self._resolve_z_delta_model(
                worker,
                side,
                analysis,
                next_config.robot.grid.scan,
                source_grid=grid,
                manual_reference=reference_result,
            )

        if next_config is not config:
            save_root_config(next_config)

            if frames_from_reference is True:
                await self._publish_reference_offset_applied(reference_result, persisted=True)

        _report_rescan_deltas(
            side=side,
            shelf_idx=int(target.shelf_idx),
            before=points_before,
            after=_shelf_cell_points(grid, side, target.shelf_idx),
        )
        await _install_applied_grid(worker, grid_path)
