from __future__ import annotations

import copy
from pathlib import Path
from statistics import median

from openshelf_os.config.motor_models import MotorName
from openshelf_os.laser_calibration.defaults import EXPECTED_HOLE_HEIGHT_MM, Z_OFFSET_MODEL_PARAM_TOLERANCE_MM
from openshelf_os.storage import CellStatus
from openshelf_os.tool import TOOL_AXES

from .models import *



# Mid-travel X the abort parks at before homing, clear of the gantry uprights for the rotate home.
ABORT_HOME_X_MM = 475.0


def _get_shelf_calibration_center_y(shelf: Any) -> float | None:
    y_values = [
        float(cell.calibration_point.y)
        for cell in shelf.cells
        if cell.calibration_point is not None
    ]

    if len(y_values) == 0:
        return None

    return float(median(y_values))


def _get_side_shelves(grid: Any, side: StorageModuleSide) -> list[Any]:
    if hasattr(grid, "get_side") is True:
        return list(grid.get_side(side))

    return list(getattr(grid, side.value, []))


def _get_worker_grid(worker: Any) -> Any:
    robot = getattr(worker, "_robot", None)
    grid = getattr(robot, "_grid", None)

    if grid is not None:
        return grid

    try:
        config = get_root_config()
        return laser_module.load_grid(Path(resolve_grid_path(config)))
    except Exception:
        return None


def _is_fridge_side(config: Any, side: StorageModuleSide) -> bool:
    return side == StorageModuleSide.BACK and config.demo.fridge.enabled is True


def _build_single_shelf_scan_bounds(
    *,
    grid: Any,
    side: StorageModuleSide,
    target_center_y_mm: float,
    base_bounds: ScanBounds,
    local_y_margin_mm: float,
    shelf_idx: int,
    scan_config: Any,
) -> ScanBounds:
    y_min = max(base_bounds.y_min, target_center_y_mm - local_y_margin_mm)
    y_max = min(base_bounds.y_max, target_center_y_mm + local_y_margin_mm)
    hole_probe_y_offsets_mm = laser_module.get_shelf_hole_probe_y_offsets_mm(scan_config)
    reference_offset_mm = float(hole_probe_y_offsets_mm[0])
    laser_offset_y_mm = float(getattr(scan_config, "laser_offset_y_mm", 0.0))
    target_edge_y_mm = target_center_y_mm + laser_offset_y_mm - reference_offset_mm
    shelf_edges: list[tuple[int, float]] = []

    for shelf in _get_side_shelves(grid, side):
        center_y_mm = _get_shelf_calibration_center_y(shelf)

        if center_y_mm is None:
            continue

        edge_y_mm = center_y_mm + laser_offset_y_mm - reference_offset_mm
        shelf_edges.append((int(shelf.shelf_idx), edge_y_mm))

    previous_edges = [
        edge_y_mm
        for current_shelf_idx, edge_y_mm in shelf_edges
        if current_shelf_idx != shelf_idx and edge_y_mm < target_edge_y_mm
    ]
    next_edges = [
        edge_y_mm
        for current_shelf_idx, edge_y_mm in shelf_edges
        if current_shelf_idx != shelf_idx and edge_y_mm > target_edge_y_mm
    ]

    if len(previous_edges) > 0:
        previous_edge_y_mm = max(previous_edges)
        y_min = max(y_min, (previous_edge_y_mm + target_edge_y_mm) / 2.0 + reference_offset_mm)

    if len(next_edges) > 0:
        next_edge_y_mm = min(next_edges)
        y_max = min(y_max, (target_edge_y_mm + next_edge_y_mm) / 2.0 + reference_offset_mm)

    return ScanBounds(
        x_min=base_bounds.x_min,
        x_max=base_bounds.x_max,
        y_min=y_min,
        y_max=y_max,
    )


def _build_single_shelf_scan_config(scan_config: Any) -> Any:
    probe_offsets = laser_module.get_shelf_hole_probe_y_offsets_mm(scan_config)
    primary_probe_offset_mm = float(probe_offsets[0])
    expected_hole_height_mm = float(EXPECTED_HOLE_HEIGHT_MM)
    opening_center_offset_mm = max(
        0.0,
        primary_probe_offset_mm - (expected_hole_height_mm * 2.0 / 3.0),
    )

    if hasattr(scan_config, "model_copy") is True:
        return scan_config.model_copy(
            update={"shelf_hole_probe_y_offsets_mm": [opening_center_offset_mm]}
        )

    copied_scan_config = copy.copy(scan_config)
    copied_scan_config.shelf_hole_probe_y_offsets_mm = [opening_center_offset_mm]
    return copied_scan_config

def _validate_laser_auto_calibration_config(
    *,
    scan_config: Any,
    requested_scope: LaserAutoCalibrationScope,
    front_bounds: ScanBounds | None = None,
    back_bounds: ScanBounds | None = None,
) -> None:
    laser_module.require_laser_offsets(scan_config)

    if front_bounds is None:
        front_bounds = _build_bounds_for_side(scan_config, StorageModuleSide.FRONT)

    if back_bounds is None:
        back_bounds = _build_bounds_for_side(scan_config, StorageModuleSide.BACK)

    # Every scope applies the configured laser-to-gripper correction, and an unlearned side also
    # predicts its grid's openings from it, so a side without one is refused before any motion.
    if requested_scope.mode == "all" or requested_scope.mode == "both":
        laser_module.validate_scan_bounds(front_bounds, "front scan bounds")
        laser_module.validate_scan_bounds(back_bounds, "back scan bounds")
        laser_module.validate_laser_structure_parameters(
            scan_config=scan_config,
            side=StorageModuleSide.FRONT,
        )
        laser_module.validate_laser_structure_parameters(
            scan_config=scan_config,
            side=StorageModuleSide.BACK,
        )
        for side in (StorageModuleSide.FRONT, StorageModuleSide.BACK):
            laser_module.require_scan_xy_correction(scan_config=scan_config, side=side)
        return

    if requested_scope.side == StorageModuleSide.FRONT:
        laser_module.validate_scan_bounds(front_bounds, "front scan bounds")
        if requested_scope.mode == "side":
            laser_module.validate_laser_structure_parameters(
                scan_config=scan_config,
                side=StorageModuleSide.FRONT,
            )
        laser_module.require_scan_xy_correction(
            scan_config=scan_config,
            side=StorageModuleSide.FRONT,
        )
        return

    if requested_scope.side == StorageModuleSide.BACK:
        laser_module.validate_scan_bounds(back_bounds, "back scan bounds")
        if requested_scope.mode == "side":
            laser_module.validate_laser_structure_parameters(
                scan_config=scan_config,
                side=StorageModuleSide.BACK,
            )
        laser_module.require_scan_xy_correction(
            scan_config=scan_config,
            side=StorageModuleSide.BACK,
        )


class ScopeRunnerMixin:
    def _validate_requested_scope_config(
        self,
        requested_scope: LaserAutoCalibrationScope,
        worker: RobotWorker | None = None,
    ) -> None:
        scan_config = get_root_config().robot.grid.scan
        front_bounds = _build_bounds_for_side(scan_config, StorageModuleSide.FRONT)
        back_bounds = _build_bounds_for_side(scan_config, StorageModuleSide.BACK)
        _validate_laser_auto_calibration_config(
            scan_config=scan_config,
            requested_scope=requested_scope,
            front_bounds=front_bounds,
            back_bounds=back_bounds,
        )

        self._validate_tool_geometry(requested_scope)
        self._validate_reference_cells(requested_scope, worker)
        self._validate_z_offset_sources(requested_scope)

        if requested_scope.include_gripper_calibration is True and (
            get_root_config().robot.tool.gripper.object_detection_enabled is not True
        ):
            raise ValueError(
                "the gripper open position is measured with the gripper's object detection, which "
                "robot.tool.gripper.object_detection_enabled turns off on this machine"
            )

    def _validate_reference_cells(
        self,
        requested_scope: LaserAutoCalibrationScope,
        worker: RobotWorker | None,
    ) -> None:
        """Fail before any motion when a side in scope has no laser-to-gripper offset to apply.

        A side learns its offset once, on a side or module run, from its grid in service or its
        hand-calibrated reference cell; without a learned offset that cell must be there and
        empty. A shelf or cell rescan never learns, so it waits for that first run.
        """
        config = get_root_config()
        grid = _get_worker_grid(worker)
        sides: list[StorageModuleSide] = (
            [StorageModuleSide.FRONT, StorageModuleSide.BACK]
            if requested_scope.mode in ("all", "both")
            else ([requested_scope.side] if requested_scope.side is not None else [])
        )
        missing: list[str] = []
        covered: list[str] = []

        for side in sides:
            taught = _configured_taught_status(config.robot.grid.scan, side, config.robot.tool.parameters)

            if taught.xy_taught is True:
                continue

            side_name = "front" if side == StorageModuleSide.FRONT else "back"

            if requested_scope.mode in ("shelf", "cell"):
                raise ValueError(
                    f"the {side_name} module has no laser-to-gripper offset yet: calibrate the whole "
                    "side first"
                )

            if grid is None or laser_module.select_reference_cell(grid=grid, side=side) is None:
                missing.append(side_name)
                continue

            occupied = frozenset(
                (int(shelf.shelf_idx), int(cell.cell_idx))
                for shelf in grid.get_side(side)
                for cell in shelf.cells
                if cell.status == CellStatus.OCCUPIED
            )

            if laser_module.select_reference_cell(grid=grid, side=side, occupied_cells=occupied) is None:
                covered.append(side_name)

        if len(covered) > 0:
            raise ValueError(
                f"the {' and '.join(covered)} module's hand-calibrated cell holds an item, which hides "
                "its hole from the laser: empty that cell, then run the calibration again"
            )

        if len(missing) > 0:
            raise ValueError(
                f"the laser-to-gripper offset is not set on the {' and '.join(missing)} module, so "
                "its bottom-left cell (0:0), or another empty cell, must be hand-calibrated first: jog the gripper onto it in "
                "cell calibration and save it with keep manual ticked, then run the calibration again"
            )

    def _validate_tool_geometry(self, requested_scope: LaserAutoCalibrationScope) -> None:
        """Fail before any motion when a side in scope lacks a tool parameter the apply reads.

        Every apply resolves the side's rotation, shelf stage extension and Z_EXTENSION_PLACE
        (plus the laser offsets and scan pose) to carry its constants; found missing only after
        the scan, the run would be lost.
        """
        config = get_root_config()
        sides: list[StorageModuleSide] = (
            [StorageModuleSide.FRONT, StorageModuleSide.BACK]
            if requested_scope.mode in ("all", "both")
            else ([requested_scope.side] if requested_scope.side is not None else [])
        )
        problems: list[str] = []

        for side in sides:
            try:
                laser_module.resolve_side_tool_geometry(
                    scan_config=config.robot.grid.scan,
                    side=side,
                    tool_parameters=config.robot.tool.parameters,
                    is_fridge=_is_fridge_side(config, side),
                )
            except ValueError as exc:
                problems.append(str(exc).rstrip("."))

        if len(problems) > 0:
            raise ValueError(f"auto calibration cannot apply its scan: {'; '.join(dict.fromkeys(problems))}")

    def _validate_z_offset_sources(self, requested_scope: LaserAutoCalibrationScope) -> None:
        """Fail before any motion when a side or module run could not set its cells' depth.

        Each side needs a depth model: a learned constant, or a configured model (also what the
        z stall probe searches around). A learned constant is carried to the live geometry, so
        only its plausibility is checked; an unlearned configured model must also be pinned to
        the live Z_EXTENSION_PLACE, since the run falls back to it when the grid cannot teach.
        A shelf rescan applies an existing model the same way and keeps the existing z when the
        side has no model; a cell rescan does not rewrite z, so it checks nothing.
        """
        if requested_scope.mode not in ("all", "both", "side", "shelf"):
            return

        config = get_root_config()
        scan_config = config.robot.grid.scan
        z_place_value = getattr(config.robot.tool.parameters, "Z_EXTENSION_PLACE", None)
        sides: list[StorageModuleSide] = (
            [StorageModuleSide.FRONT, StorageModuleSide.BACK]
            if requested_scope.mode in ("all", "both")
            else ([requested_scope.side] if requested_scope.side is not None else [])
        )
        problems: list[str] = []

        for side in sides:
            side_name = "front" if side == StorageModuleSide.FRONT else "back"
            model = laser_module.get_wall_depth_to_gripper_z_model(scan_config=scan_config, side=side)

            if model is None:
                if requested_scope.mode != "shelf":
                    problems.append(
                        f"the {side_name} module has no robot.grid.scan.{side_name}_wall_depth_to_gripper_z_model"
                    )

                continue

            try:
                laser_module.require_plausible_z_model(model=model, side=side)

                is_fridge = _is_fridge_side(config, side)
                taught = _configured_taught_status(
                    scan_config, side, config.robot.tool.parameters, is_fridge=is_fridge
                )

                if is_fridge is True and requested_scope.mode == "shelf" and taught.z_taught is False:
                    problems.append("the fridge has not learned its depth yet: calibrate the whole back side first")
                    continue

                if taught.z_taught is False and z_place_value is not None:
                    laser_module.require_z_offset_model_matches_z_place(
                        model=model,
                        side=side,
                        z_place_mm=float(z_place_value),
                        tolerance_mm=float(Z_OFFSET_MODEL_PARAM_TOLERANCE_MM),
                    )
            except ValueError as exc:
                problems.append(str(exc).rstrip("."))

        if len(problems) > 0:
            raise ValueError(f"auto calibration cannot set cell depths: {'; '.join(problems)}")

    async def _run_requested_scope(
        self,
        worker: RobotWorker,
        requested_scope: LaserAutoCalibrationScope,
    ) -> None:
        if requested_scope.mode in ("all", "both"):
            await self._run_all_sides(
                worker,
                include_gripper_calibration=requested_scope.include_gripper_calibration,
            )

            return

        if requested_scope.side is None:
            raise ValueError("A scoped auto calibration request requires a side")

        side = requested_scope.side

        if requested_scope.mode == "side":
            await self._run_single_side(
                worker,
                side,
                include_gripper_calibration=requested_scope.include_gripper_calibration,
            )

            return

        if requested_scope.mode == "shelf":
            if requested_scope.shelf_idx is None:
                raise ValueError("Single-shelf auto calibration requires a shelf index")

            await self._run_single_shelf(
                worker,
                side,
                int(requested_scope.shelf_idx),
                expect_all=requested_scope.expect_all,
                trays_returned=requested_scope.trays_returned,
            )

            return

        if requested_scope.mode == "cell":
            if requested_scope.shelf_idx is None or requested_scope.cell_idx is None:
                raise ValueError("Single-cell auto calibration requires shelf and cell indices")

            await self._run_single_cell(
                worker,
                side,
                laser_module.SingleCellRescanTarget(
                    shelf_idx=int(requested_scope.shelf_idx),
                    cell_idx=int(requested_scope.cell_idx),
                ),
                expect_all=requested_scope.expect_all,
                trays_returned=requested_scope.trays_returned,
            )

            return

        raise ValueError(f"Unsupported auto calibration scope: {requested_scope.mode}")

    async def _run_all_sides(
        self,
        worker: RobotWorker,
        *,
        include_gripper_calibration: bool = False,
    ) -> None:
        if include_gripper_calibration is True:
            # Before the grip-edge sweep: a wrong open position gives no cell a steady grip.
            await self._run_gripper_open_position_calibration(
                worker, [StorageModuleSide.BACK, StorageModuleSide.FRONT]
            )

        completed_results = [
            await self._run_side(worker, StorageModuleSide.BACK),
            await self._run_side(worker, StorageModuleSide.FRONT),
        ]
        await self._persist_completed_results(worker, completed_results)

    async def _run_single_side(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        *,
        include_gripper_calibration: bool = False,
    ) -> None:
        if include_gripper_calibration is True:
            await self._run_gripper_open_position_calibration(worker, [side])

        await self._persist_completed_results(worker, [await self._run_side(worker, side)])

    async def _run_single_cell_scan(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        target: laser_module.SingleCellRescanTarget,
    ) -> tuple[Any, laser_module.GapCandidateRegion, Any]:
        config = get_root_config()
        scan_config = config.robot.grid.scan
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        candidate = laser_module.build_single_cell_rescan_candidate(
            grid=grid,
            side=side,
            target=target,
            scan_config=scan_config,
        )
        bounds = laser_module.build_single_cell_rescan_bounds(
            candidate=candidate,
            scan_config=scan_config,
        )
        analysis = await self._run_scan_analysis(
            worker,
            side,
            bounds,
            seeded_candidates=[candidate],
            rescan_target=target,
        )
        detected_cell = laser_module.find_detected_cell_for_candidate(
            analysis=analysis,
            candidate=candidate,
        )

        if detected_cell is None:
            await self._update_snapshot(
                rescan=LaserAutoCalibrationRescan(accepted=False, found=0, expected=1, reason="count_mismatch")
            )
            raise ValueError(
                f"No detected cell matched calibration target {target.shelf_idx}:{target.cell_idx}"
            )

        return analysis, candidate, detected_cell

    async def _run_single_shelf(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        shelf_idx: int,
        *,
        expect_all: bool = False,
        trays_returned: bool = False,
    ) -> None:
        config = get_root_config()
        scan_config = config.robot.grid.scan
        grid_path = Path(resolve_grid_path(config))
        grid = laser_module.load_grid(grid_path)
        bounds = _build_bounds_for_side(scan_config, side)
        target_shelf = laser_module.resolve_target_shelf(
            grid=grid,
            side=side,
            shelf_idx=shelf_idx,
        )
        target_center_y_mm = _get_shelf_calibration_center_y(target_shelf)

        if target_center_y_mm is None:
            raise ValueError(f"Shelf {shelf_idx} has no calibration points on {side.value}")

        local_y_margin_mm = max(
            80.0,
            float(EXPECTED_HOLE_HEIGHT_MM)
            + max(float(offset_mm) for offset_mm in laser_module.get_shelf_hole_probe_y_offsets_mm(scan_config))
            + 30.0,
        )
        local_bounds = _build_single_shelf_scan_bounds(
            grid=grid,
            side=side,
            target_center_y_mm=target_center_y_mm,
            base_bounds=bounds,
            local_y_margin_mm=local_y_margin_mm,
            shelf_idx=shelf_idx,
            scan_config=scan_config,
        )
        single_shelf_scan_config = _build_single_shelf_scan_config(scan_config)
        known_shelf_edge_y = laser_module.build_single_shelf_known_edge_y(
            grid=grid,
            side=side,
            shelf_idx=shelf_idx,
            scan_config=single_shelf_scan_config,
        )
        analysis = await self._run_scan_analysis(
            worker,
            side,
            local_bounds,
            known_shelf_edge_y=known_shelf_edge_y,
            run_scope={
                "mode": "shelf",
                "side": side.value,
                "shelf_idx": int(shelf_idx),
            },
            scan_config_override=single_shelf_scan_config,
        )
        await self._persist_single_shelf_result(
            worker,
            side,
            analysis,
            shelf_idx,
            expect_all=expect_all,
            trays_returned=trays_returned,
        )

    async def _run_single_cell(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
        target: laser_module.SingleCellRescanTarget,
        *,
        expect_all: bool = False,
        trays_returned: bool = False,
    ) -> None:
        analysis, candidate, _ = await self._run_single_cell_scan(
            worker,
            side,
            target,
        )
        await self._persist_single_cell_result(
            worker,
            side,
            analysis,
            target,
            candidate,
            expect_all=expect_all,
            trays_returned=trays_returned,
        )

    async def _home_after_abort(self, worker: RobotWorker) -> None:
        # An abort can land mid grip-edge probe with the fingers inside a tray hole, possibly before
        # the probe's own close: release, then withdraw, before X moves.
        await worker._robot._tool.release("abort release")

        await worker._robot._tool.retract_empty()

        if worker._robot._tool._mx is not None:
            await worker._robot._tool._mx.move_to_position(ABORT_HOME_X_MM)

        await worker._robot._tool.home()
        homed_axes = list(TOOL_AXES)

        try:
            await worker._robot._io.home_door()
            homed_axes.append(MotorName.DOOR)
        except Exception as exc:
            logger.warning("laser_auto_calibration_abort_door_home_failed", exc_info=True)
            worker.set_needs_home(f"Laser calibration abort door home failed: {exc}", axes=[MotorName.DOOR])

        fridge = getattr(worker._robot, "_fridge", None)

        if fridge is not None and fridge.is_closed is False:
            try:
                await fridge.home_door()
                homed_axes.append(MotorName.FRIDGE_DOOR)
            except Exception as exc:
                logger.warning("laser_auto_calibration_abort_fridge_home_failed", exc_info=exc)
                worker.set_needs_home(
                    f"Laser calibration abort fridge home failed: {exc}", axes=[MotorName.FRIDGE_DOOR]
                )

        worker.clear_needs_home_after_homing(homed_axes)
        await worker.get_status_snapshot(force_refresh=True)

    async def _run_side(
        self,
        worker: RobotWorker,
        side: StorageModuleSide,
    ) -> _CompletedSideResult:
        bounds = _build_bounds_for_side(get_root_config().robot.grid.scan, side)
        analysis = await self._run_scan_analysis(worker, side, bounds)

        return _CompletedSideResult(side=side, analysis=analysis)
