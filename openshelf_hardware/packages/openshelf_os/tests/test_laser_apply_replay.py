"""Recorded recalibrations of lb4a-9 and lb4a-6 replayed through the full-side apply plan.

lb4a-9 shipped on 2026-11-24 with a working grid. The 2026-12-10 recalibration re-derived
both constants from the grid consensus and moved every cell by 2 to 3mm, after which picks
failed; the grid was recovered by hand on 2026-12-11 (`known_good_20261211`). lb4a-6 was
scanned four times per side on one day without moving. The numbers asserted here are the
acceptance bench of the change that makes the grid follow the scan: no cell is a reference,
nothing waits on an operator, and a side whose layout the scan finds unchanged keeps every
cell's size, status and item.
"""

from __future__ import annotations

import math
from pathlib import Path
from statistics import median

import laser_replay
import pytest
from openshelf_os import laser_calibration as laser_module
from openshelf_os.config.laser_scan import LaserScanConfig
from openshelf_os.storage import Cell, CellStatus, Dimensions, Shelf, StorageGrid

SIDE_NAMES = ("front", "back")
# The lb4a-6 pulls carry no rotation, pick extension or z travel limit; lb4a-9's are assumed.
ASSUMED_LB4A6_TOOL = {
    "ROTATION_FRONT": 180.0,
    "ROTATION_BACK": 0.0,
    "Z_EXTENSION_PICK": 161.5,
    "z_axis_limit_mm": 180.0,
}
Z_OFFSET_MAX_MM = 18.5
# A cell that kept its opening moved by the side-wide shift at most; the next opening is 105mm away.
SAME_OPENING_MM = 10.0
UNSIZED = Dimensions(length=0.0, width=0.0, height=0.0)


def _plan(
    tmp_path: Path,
    machine: str,
    grid: StorageGrid,
    scan_config: LaserScanConfig,
    run: str,
    analysis=None,
    **options,
) -> laser_module.SideApplyPlan:
    side_name = run.split("_")[0]
    tool = {**ASSUMED_LB4A6_TOOL, **laser_replay.tool_parameters(machine)}

    return laser_module.plan_side_apply(
        grid=grid,
        analysis=analysis or laser_replay.build_analysis(machine, run, tmp_path),
        side=laser_replay.SIDES[side_name],
        scan_config=scan_config,
        geometry=laser_module.resolve_side_tool_geometry(
            scan_config=scan_config,
            side=laser_replay.SIDES[side_name],
            tool_parameters=tool,
            z_axis_limit_mm=tool["z_axis_limit_mm"],
        ),
        **options,
    )


def _commit(
    grid: StorageGrid,
    scan_config: LaserScanConfig,
    plans: dict[str, laser_module.SideApplyPlan],
) -> tuple[StorageGrid, LaserScanConfig]:
    """The grid and scan config as they stand once the plans are applied."""
    next_config = scan_config.model_copy(deep=True)

    for plan in plans.values():
        laser_module.install_side_plan_config(next_config, plan)

    return (
        StorageGrid(
            front_module=plans["front"].shelves
            if "front" in plans
            else grid.front_module,
            back_module=plans["back"].shelves if "back" in plans else grid.back_module,
            filename="",
        ),
        next_config,
    )


def _cells(shelves: list[Shelf]) -> dict[tuple[int, int], Cell]:
    return {
        (shelf.shelf_idx, cell.cell_idx): cell
        for shelf in shelves
        for cell in shelf.cells
    }


def _side(grid: StorageGrid, side_name: str) -> dict[tuple[int, int], Cell]:
    return _cells(grid.get_side(laser_replay.SIDES[side_name]))


def _nearest(cell: Cell, others: dict[tuple[int, int], Cell]) -> Cell:
    point = cell.calibration_point

    return min(
        others.values(),
        key=lambda other: math.hypot(
            other.calibration_point.x - point.x, other.calibration_point.y - point.y
        ),
    )


def _depth_changes(plan: laser_module.SideApplyPlan) -> dict[int, float]:
    return {
        change.shelf_idx: change.median_mm for change in plan.report.shelf_depth_changes
    }


def _shortfalls(plan: laser_module.SideApplyPlan) -> dict[tuple[int, int], float]:
    return {
        (cell.shelf_idx, cell.cell_idx): cell.shortfall_mm
        for cell in plan.report.clamped_cells
    }


def _teach_pre_ship(
    tmp_path: Path,
) -> tuple[StorageGrid, LaserScanConfig, dict[str, laser_module.SideApplyPlan]]:
    """lb4a-9 as shipped: the pre-ship grid taught with the scans of 2026-11-24."""
    grid = laser_replay.build_grid("lb4a-9", "before_dec10")
    scan_config = laser_replay.build_scan_config("lb4a-9", "before_dec10")
    plans = {
        side_name: _plan(tmp_path, "lb4a-9", grid, scan_config, f"{side_name}_nov24")
        for side_name in SIDE_NAMES
    }

    return grid, _commit(grid, scan_config, plans)[1], plans


def test_teaching_the_pre_ship_grid_gives_the_constants_it_shipped_with(
    tmp_path: Path,
) -> None:
    _, taught_config, plans = _teach_pre_ship(tmp_path)

    front, back = plans["front"].report, plans["back"].report
    assert (front.mode, back.mode) == ("teach", "teach")
    assert (front.correction_x_mm, front.correction_y_mm) == pytest.approx(
        (5.151, 0.046), abs=0.1
    )
    assert (back.correction_x_mm, back.correction_y_mm) == pytest.approx(
        (-105.270, -1.070), abs=0.1
    )
    assert front.z_intercept_mm == pytest.approx(-90.13, abs=0.1)
    assert back.z_intercept_mm == pytest.approx(-87.85, abs=0.1)

    for side_name, side in laser_replay.SIDES.items():
        geometry = laser_module.resolve_side_tool_geometry(
            scan_config=taught_config,
            side=side,
            tool_parameters=laser_replay.tool_parameters("lb4a-9"),
        )
        status = laser_module.check_side_taught(
            scan_config=taught_config, side=side, geometry=geometry
        )
        assert (status.xy_taught, status.z_taught) == (True, True), side_name
        assert (
            getattr(
                taught_config, f"{side_name}_wall_depth_to_gripper_z_model"
            ).wall_depth_gain
            == 1.0
        )


def test_following_the_dec10_scans_applies_without_asking_and_lands_on_the_recovered_grid(
    tmp_path: Path,
) -> None:
    grid, taught_config, _ = _teach_pre_ship(tmp_path)
    known_good = laser_replay.build_grid("lb4a-9", "known_good_20261211")

    plans = {
        side_name: _plan(tmp_path, "lb4a-9", grid, taught_config, f"{side_name}_dec10")
        for side_name in SIDE_NAMES
    }
    front, back = plans["front"].report, plans["back"].report

    assert (front.mode, back.mode) == ("follow", "follow")
    assert (
        plans["front"].config_changed is False and plans["back"].config_changed is False
    )
    assert (front.common_shift_x_mm, front.common_shift_y_mm) == pytest.approx(
        (-2.44, 1.53), abs=0.1
    )
    assert (back.common_shift_x_mm, back.common_shift_y_mm) == pytest.approx(
        (1.87, 1.64), abs=0.1
    )

    front_depths = _depth_changes(plans["front"])
    assert [front_depths[shelf_idx] for shelf_idx in (0, 2, 3)] == pytest.approx(
        [3.50, 3.37, 3.56], abs=0.01
    )
    assert all(0.9 <= front_depths[shelf_idx] <= 1.5 for shelf_idx in (1, 4, 5, 6, 7))
    assert _depth_changes(plans["back"])[2] == pytest.approx(1.79, abs=0.01)

    # What the apply writes.
    for side_name, expected_dy_mm in (("front", 0.0), ("back", 1.64)):
        before = _side(grid, side_name)
        after = _cells(plans[side_name].shelves)
        report = plans[side_name].report

        # Identity: every cell keeps its index on the opening it had, and nothing is dropped.
        assert report.matched_count == len(before) and report.removed_cells == []
        assert set(before) <= set(after)
        for key, cell in before.items():
            moved_mm = math.hypot(
                after[key].calibration_point.x - cell.calibration_point.x,
                after[key].calibration_point.y - cell.calibration_point.y,
            )
            assert moved_mm < SAME_OPENING_MM, (side_name, key)
        # The layout is the one the grid holds: sizes stay; no cell is hand-set any more.
        assert report.layout_changed is False and report.layout_moved_cells == []
        for key, cell in before.items():
            assert after[key].dimensions == cell.dimensions, (side_name, key)
        assert not any(cell.is_manual for cell in after.values())

        # The recovered grid's own hand-set cells and its out-of-service cells were not re-laid by hand.
        recovered = {
            key: cell
            for key, cell in _side(known_good, side_name).items()
            if cell.is_manual is False and cell.status == CellStatus.AVAILABLE
        }
        compared = 0
        for key, cell in after.items():
            reference = _nearest(cell, recovered)
            if (
                math.hypot(
                    cell.calibration_point.x - reference.calibration_point.x,
                    cell.calibration_point.y - reference.calibration_point.y,
                )
                > SAME_OPENING_MM
            ):
                continue
            compared += 1
            assert cell.calibration_point.x == pytest.approx(
                reference.calibration_point.x, abs=0.05
            ), key
            assert (
                cell.calibration_point.y - reference.calibration_point.y
                == pytest.approx(expected_dy_mm, abs=0.05)
            ), key
        assert compared == len(recovered) == len(after) - 2

        stage_mm = laser_replay.tool_parameters("lb4a-9")[
            f"STAGE_EXTENSION_SHELF_{side_name.upper()}"
        ]
        assert {
            cell.calibration_point.z_captured_at_stage_mm for cell in after.values()
        } == {stage_mm}

    front_after = _cells(plans["front"].shelves)
    assert len(front_after) == 49 and len(_cells(plans["back"].shelves)) == 72
    assert front_after[(7, 0)].status == CellStatus.MAINTENANCE
    assert front_after[(7, 1)].status == CellStatus.MAINTENANCE

    # The one opening the pre-ship grid did not hold comes in as F7:6, unsized like every cell.
    assert [(cell.shelf_idx, cell.cell_idx) for cell in front.new_cells] == [(7, 6)]
    phantom = front_after[(7, 6)]
    assert (phantom.calibration_point.x, phantom.calibration_point.y) == pytest.approx(
        (242.0, 1084.0), abs=1.0
    )
    assert (phantom.status, phantom.dimensions) == (CellStatus.AVAILABLE, UNSIZED)
    assert back.new_cells == []

    # Depth follows the face 1:1 and stops at what the z axis reaches.
    at_limit = {
        key
        for key, cell in front_after.items()
        if cell.calibration_point.z_offset == Z_OFFSET_MAX_MM
    }
    assert at_limit == {
        (0, 0),
        (0, 1),
        (0, 2),
        (0, 3),
        (2, 0),
        (2, 2),
        (3, 0),
        (3, 1),
        (3, 2),
        (3, 3),
        (3, 4),
    }
    assert set(_shortfalls(plans["front"])) == at_limit
    assert min(_shortfalls(plans["front"]).values()) == pytest.approx(0.07, abs=0.01)
    assert max(_shortfalls(plans["front"]).values()) == pytest.approx(2.91, abs=0.01)
    assert all(
        cell.calibration_point.z_offset <= Z_OFFSET_MAX_MM
        for cell in front_after.values()
    )
    assert all(front_after[key].status == CellStatus.AVAILABLE for key in at_limit)
    assert _shortfalls(plans["back"]) == {}

    # The hand-set cells no longer described their openings; the scan rewrites them like any
    # other cell, close to the poses later found by probing on the machine.
    for side_name, scanned, probed in (
        ("front", (309.95, 35.61), (310.9, 35.5)),
        ("back", (10.15, 14.15), (9.9, 13.8)),
    ):
        datum = _cells(plans[side_name].shelves)[(0, 0)]
        assert datum.is_manual is False
        assert (datum.calibration_point.x, datum.calibration_point.y) == pytest.approx(
            scanned, abs=0.01
        )
        assert (
            math.hypot(
                datum.calibration_point.x - probed[0],
                datum.calibration_point.y - probed[1],
            )
            < 1.0
        )

    # The same scans applied again change nothing and still list the same cells at the limit.
    applied_grid, _ = _commit(grid, taught_config, plans)
    for side_name in SIDE_NAMES:
        again = _plan(
            tmp_path, "lb4a-9", applied_grid, taught_config, f"{side_name}_dec10"
        )
        assert (again.mode, again.config_changed) == ("follow", False)
        assert set(_shortfalls(again)) == set(_shortfalls(plans[side_name]))
        for key, cell in _side(applied_grid, side_name).items():
            assert (
                _cells(again.shelves)[key].calibration_point == cell.calibration_point
            ), (side_name, key)


def _without_shelf(analysis, shelf_idx: int):
    analysis.shelves = [
        shelf for shelf in analysis.shelves if int(shelf.shelf_idx) != shelf_idx
    ]

    return analysis


def test_a_layout_change_is_applied_like_any_other_run(tmp_path: Path) -> None:
    """Shelves taken out, a hand-set cell gone, faces unread: the run completes and follows the scan."""
    grid, taught_config, _ = _teach_pre_ship(tmp_path)
    tool = laser_replay.tool_parameters("lb4a-9")
    side = laser_replay.SIDES["front"]
    geometry = laser_module.resolve_side_tool_geometry(
        scan_config=taught_config,
        side=side,
        tool_parameters=tool,
        z_axis_limit_mm=180.0,
    )
    baseline = _plan(tmp_path, "lb4a-9", grid, taught_config, "front_dec10")

    # The operator took shelf 4 out (shelf 4 in the scan's own numbering too: it starts at 0).
    analysis = _without_shelf(
        laser_replay.build_analysis("lb4a-9", "front_dec10", tmp_path), 4
    )
    candidates = laser_module.load_candidates_from_metadata(
        laser_module.load_json_file(analysis.metadata_path)
    )
    # And the laser read no tray face beside two openings of shelf 1.
    unread = {
        (int(cell.shelf_idx), int(cell.cell_idx))
        for shelf in analysis.shelves
        if int(shelf.shelf_idx) == 1
        for cell in shelf.cells[:2]
    }
    faces = laser_module.wall_depths_by_cell(analysis=analysis, candidates=candidates)
    stripped = [
        candidate
        for candidate in candidates
        if not any(faces.get(key) == candidate.wall_depth_mm for key in unread)
    ]
    for side_grid in (grid.front_module,):
        for shelf in side_grid:
            for cell in shelf.cells:
                cell.is_manual = False

    result = laser_module.plan_side_apply(
        grid=grid,
        analysis=analysis,
        side=side,
        scan_config=taught_config,
        geometry=geometry,
        candidates=stripped,
    )
    after = _cells(result.shelves)
    before = _cells(baseline.shelves)

    assert result.mode == "follow"
    assert result.report.layout_changed is True
    assert all(cell.dimensions == UNSIZED for cell in after.values())
    assert result.report.removed_shelves == [4]
    assert {key[0] for key in after} == {0, 1, 2, 3, 5, 6, 7}
    assert sorted(
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.estimated_depth_cells
    ) == [(1, 0), (1, 1)]
    # Every other cell lands exactly where the run without the change put it.
    for key, cell in after.items():
        if key in {(1, 0), (1, 1)}:
            assert cell.calibration_point.z_offset == pytest.approx(
                before[key].calibration_point.z_offset, abs=1.0
            ), key
            continue
        assert cell.calibration_point == before[key].calibration_point, key


def test_a_cell_the_scan_misses_follows_the_cells_the_scan_found(
    tmp_path: Path,
) -> None:
    """An item hides F1:2 from the dec10 scan: it lands near where the scan puts it unhidden."""
    grid, taught_config, _ = _teach_pre_ship(tmp_path)
    key = (1, 2)
    detected = _cells(
        _plan(tmp_path, "lb4a-9", grid, taught_config, "front_dec10").shelves
    )[key]
    analysis = laser_replay.build_analysis("lb4a-9", "front_dec10", tmp_path)
    for shelf in analysis.shelves:
        if int(shelf.shelf_idx) == key[0]:
            shelf.cells = [cell for cell in shelf.cells if int(cell.cell_idx) != key[1]]

    result = _plan(
        tmp_path,
        "lb4a-9",
        grid,
        taught_config,
        "front_dec10",
        analysis=analysis,
        occupied_cells=frozenset({key}),
    )
    kept = _cells(result.shelves)[key]
    stored = _side(grid, "front")[key].calibration_point
    want = detected.calibration_point
    have = kept.calibration_point

    assert result.report.layout_changed is False
    assert [(c.shelf_idx, c.cell_idx) for c in result.report.kept_cells] == [key]
    # Measured on the recorded scans: the hand-set pre-ship cells sat 1-3 mm off their openings,
    # so a shifted cell cannot land closer than a few mm; unshifted it is 5 mm away.
    miss_mm = math.hypot(have.x - want.x, have.y - want.y)
    assert miss_mm < 3.0
    assert miss_mm < math.hypot(stored.x - want.x, stored.y - want.y)
    assert have.z_offset == pytest.approx(want.z_offset, abs=1.0)
    assert have.z_captured_at_stage_mm == want.z_captured_at_stage_mm
    assert (kept.status, kept.item) == (CellStatus.AVAILABLE, None)


def test_teaching_the_recovered_grid_changes_little_and_a_second_run_changes_nothing(
    tmp_path: Path,
) -> None:
    grid = laser_replay.build_grid("lb4a-9", "known_good_20261211")
    scan_config = laser_replay.build_scan_config("lb4a-9", "after_dec10")

    plans = {
        side_name: _plan(tmp_path, "lb4a-9", grid, scan_config, f"{side_name}_dec10")
        for side_name in SIDE_NAMES
    }
    front, back = plans["front"].report, plans["back"].report

    assert (front.mode, back.mode) == ("teach", "teach")
    assert (front.correction_x_mm, front.correction_y_mm) == pytest.approx(
        (5.154, 0.047), abs=0.1
    )
    assert (back.correction_x_mm, back.correction_y_mm) == pytest.approx(
        (-105.274, -2.714), abs=0.1
    )
    assert front.z_intercept_mm == pytest.approx(-91.84, abs=0.1)
    assert back.z_intercept_mm == pytest.approx(-88.99, abs=0.1)

    for side_name, plan in plans.items():
        assert plan.xy_correction.taught is not None and plan.z_model.taught is not None
        assert plan.z_model.wall_depth_gain == 1.0

        before = _side(grid, side_name)
        after = _cells(plan.shelves)
        assert set(after) == set(before)
        assert after[(7, 0)].status == CellStatus.DISABLED
        assert [
            key for key, cell in after.items() if cell.status != CellStatus.AVAILABLE
        ] == [(7, 0)]
        assert plan.report.layout_changed is False
        for key, cell in before.items():
            assert after[key].dimensions == cell.dimensions, (side_name, key)
        assert after[(0, 0)].is_manual is False

    assert (
        len(_cells(plans["front"].shelves)) == 49
        and len(_cells(plans["back"].shelves)) == 72
    )
    assert min(_depth_changes(plans["front"]).values()) == pytest.approx(
        -0.41, abs=0.01
    )
    assert max(_depth_changes(plans["front"]).values()) == pytest.approx(0.24, abs=0.01)
    assert min(_depth_changes(plans["back"]).values()) == pytest.approx(-0.57, abs=0.01)
    assert max(_depth_changes(plans["back"]).values()) == pytest.approx(0.65, abs=0.01)

    z_changes = [
        _cells(plans[side_name].shelves)[key].calibration_point.z_offset
        - cell.calibration_point.z_offset
        for side_name in SIDE_NAMES
        for key, cell in _side(grid, side_name).items()
        if cell.is_manual is False
    ]
    assert min(z_changes) == pytest.approx(-1.44, abs=0.01)
    assert max(z_changes) == pytest.approx(1.73, abs=0.01)

    front_after = _cells(plans["front"].shelves)
    assert _shortfalls(plans["front"]) == pytest.approx(
        {(0, 0): 0.78, (0, 1): 0.34, (3, 0): 1.21, (3, 1): 0.69, (3, 2): 0.04}, abs=0.01
    )
    assert all(
        front_after[key].calibration_point.z_offset == Z_OFFSET_MAX_MM
        for key in _shortfalls(plans["front"])
    )
    assert all(
        front_after[key].status == CellStatus.AVAILABLE
        for key in _shortfalls(plans["front"])
    )
    assert _shortfalls(plans["back"]) == {}

    # The hand-set cells, rewritten from the scan, land within 1.3mm of where they were set.
    for side_name, expected in (
        ("front", (-0.95, 0.11, 0.0)),
        ("back", (0.24, -1.30, -0.66)),
    ):
        set_by_hand = _side(grid, side_name)[(0, 0)].calibration_point
        scanned = _cells(plans[side_name].shelves)[(0, 0)].calibration_point
        assert (
            scanned.x - set_by_hand.x,
            scanned.y - set_by_hand.y,
            scanned.z_offset - set_by_hand.z_offset,
        ) == pytest.approx(expected, abs=0.01)

    taught_grid, taught_config = _commit(grid, scan_config, plans)

    for side_name in SIDE_NAMES:
        again = _plan(
            tmp_path, "lb4a-9", taught_grid, taught_config, f"{side_name}_dec10"
        )

        assert again.mode == "follow"
        assert again.config_changed is False
        before = _side(taught_grid, side_name)
        after = _cells(again.shelves)
        assert set(after) == set(before)
        for key, cell in before.items():
            assert (
                after[key].status == cell.status
                and after[key].is_manual == cell.is_manual
            )
            assert (
                after[key].calibration_point.x,
                after[key].calibration_point.y,
                after[key].calibration_point.z_offset,
            ) == pytest.approx(
                (
                    cell.calibration_point.x,
                    cell.calibration_point.y,
                    cell.calibration_point.z_offset,
                ),
                abs=1e-6,
            ), key


def test_same_day_rescans_of_a_still_machine_move_nothing(tmp_path: Path) -> None:
    grid = laser_replay.build_grid("lb4a-6", "final")
    scan_config = laser_replay.build_scan_config("lb4a-6", "final")
    taught_grid, taught_config = _commit(
        grid,
        scan_config,
        {
            side_name: _plan(tmp_path, "lb4a-6", grid, scan_config, f"{side_name}_4")
            for side_name in SIDE_NAMES
        },
    )

    for side_name in SIDE_NAMES:
        before = _side(taught_grid, side_name)

        for run_number in (1, 2, 3):
            plan = _plan(
                tmp_path,
                "lb4a-6",
                taught_grid,
                taught_config,
                f"{side_name}_{run_number}",
            )
            report = plan.report
            run = f"{side_name}_{run_number}"

            assert plan.mode == "follow", run
            # A phantom opening on a still machine is no new layout: nothing is reset.
            assert report.layout_changed is False, run
            assert (
                max(abs(report.common_shift_x_mm), abs(report.common_shift_y_mm)) <= 0.6
            ), run
            assert (
                max(abs(change.median_mm) for change in report.shelf_depth_changes)
                <= 0.6
            ), run
            assert len(report.new_cells) + len(report.removed_cells) <= 2, run

            after = _cells(plan.shelves)
            removed = {(cell.shelf_idx, cell.cell_idx) for cell in report.removed_cells}
            assert set(before) - removed <= set(after), run
            for key in plan.match.matched:
                moved_mm = math.hypot(
                    after[key].calibration_point.x - before[key].calibration_point.x,
                    after[key].calibration_point.y - before[key].calibration_point.y,
                )
                assert moved_mm < SAME_OPENING_MM, (run, key)
