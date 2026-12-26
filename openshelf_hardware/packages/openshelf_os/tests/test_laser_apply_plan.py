"""Full-side apply plan: the cases the recorded runs in test_laser_apply_replay.py cannot reach.

The rules: no cell is a reference, the grid follows the scan, and after a scan nothing but a side
with no opening or no tray face is refused. A side whose layout the scan finds unchanged keeps
every cell's size, status and item; a changed one starts empty and unsized.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from openshelf_os import laser_calibration as laser_module
from openshelf_os.config.laser_scan import (
    LaserScanConfig,
    LaserScanXYOffsetConfig,
    LaserScanZOffsetModelConfig,
)
from openshelf_os.laser_calibration.scan import ScanDetectedCell, ScanDetectedShelf
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellItem,
    CellStatus,
    Dimensions,
    Shelf,
    StorageGrid,
    StorageModuleSide,
)

SIDE = StorageModuleSide.FRONT
# Laser-to-gripper correction and depth constant of the rack below.
OFFSET = (5.0, -2.0)
CONSTANT_MM = -88.0
STAGE_MM = 48.0
TRAY = Dimensions(length=400.0, width=105.0, height=120.0)
GEOMETRY = laser_module.SideToolGeometry(
    rotation_deg=180.0,
    laser_offset_x_mm=51.0,
    laser_offset_y_mm=0.0,
    scan_pose_stage_mm=13.0,
    scan_pose_z_delta_from_place_mm=-40.5,
    stage_extension_mm=STAGE_MM,
    z_place_mm=160.5,
    z_offset_max_mm=18.5,
)
Opening = tuple[float, float, float]


def rack() -> list[list[Opening]]:
    """Three shelves of four openings as the laser sees them: (x, y, tray face depth)."""
    return [
        [
            (100.0 + 105.0 * cell, 100.0 + 150.0 * shelf, 100.0 + shelf + 0.5 * cell)
            for cell in range(4)
        ]
        for shelf in range(3)
    ]


def stored(cell_idx: int, opening: Opening, **fields) -> Cell:
    """The grid cell a taught machine holds for an opening."""
    x_mm, y_mm, face_mm = opening

    return Cell(
        cell_idx=cell_idx,
        calibration_point=CalibrationCoordinate(
            x=x_mm + OFFSET[0],
            y=y_mm + OFFSET[1],
            z_offset=face_mm + CONSTANT_MM,
            s=0,
            z_captured_at_stage_mm=STAGE_MM,
        ),
        **{
            "status": CellStatus.AVAILABLE,
            "item": None,
            "dimensions": TRAY,
            "is_manual": False,
            **fields,
        },
    )


def build_grid(shelves: dict[int, list[Cell]]) -> StorageGrid:
    return StorageGrid(
        front_module=[
            Shelf(shelf_idx=shelf_idx, cells=cells, divider_width=12.0)
            for shelf_idx, cells in shelves.items()
        ],
        back_module=[],
        filename="",
    )


def rack_grid() -> StorageGrid:
    return build_grid(
        {
            shelf_idx: [
                stored(cell_idx, opening) for cell_idx, opening in enumerate(row)
            ]
            for shelf_idx, row in enumerate(rack())
        }
    )


def build_analysis(rows: list[list[Opening]]) -> SimpleNamespace:
    """A scan numbers what it found: shelves bottom up, cells left to right."""
    return SimpleNamespace(
        metadata_path=None,
        wall_depths_by_cell={
            (shelf_idx, cell_idx): face_mm
            for shelf_idx, row in enumerate(rows)
            for cell_idx, (_, _, face_mm) in enumerate(row)
        },
        shelves=[
            ScanDetectedShelf(
                shelf_idx=shelf_idx,
                center_y_mm=row[0][1],
                shelf_width_mm=26.0 * len(row),
                cells=[
                    ScanDetectedCell(
                        shelf_idx=shelf_idx,
                        cell_idx=cell_idx,
                        center_x_mm=x_mm - 51.0,
                        center_y_mm=y_mm,
                        tool_x_mm=x_mm,
                        tool_y_mm=y_mm,
                        width_mm=26.0,
                        height_mm=30.0,
                        point_count=28,
                        bbox_x_min=x_mm - 64.0,
                        bbox_x_max=x_mm - 38.0,
                        bbox_y_min=y_mm - 15.0,
                        bbox_y_max=y_mm + 15.0,
                    )
                    for cell_idx, (x_mm, y_mm, _) in enumerate(row)
                ],
            )
            for shelf_idx, row in enumerate(rows)
        ],
    )


def build_config(
    correction: tuple[float, float] = OFFSET,
    model: LaserScanZOffsetModelConfig | None = None,
) -> LaserScanConfig:
    return LaserScanConfig(
        laser_offset_x_mm=51.0,
        laser_offset_y_mm=0.0,
        front_gripper_xy_correction_mm=LaserScanXYOffsetConfig(
            x_mm=correction[0], y_mm=correction[1]
        ),
        front_wall_depth_to_gripper_z_model=model,
    )


def plan(
    grid: StorageGrid,
    rows: list[list[Opening]],
    scan_config: LaserScanConfig,
    **options,
) -> laser_module.SideApplyPlan:
    return laser_module.plan_side_apply(
        grid=grid,
        analysis=build_analysis(rows),
        side=SIDE,
        scan_config=scan_config,
        **{"geometry": GEOMETRY, **options},
    )


def taught_config() -> LaserScanConfig:
    scan_config = build_config()
    laser_module.install_side_plan_config(
        scan_config, plan(rack_grid(), rack(), scan_config)
    )

    return scan_config


def cells(result: laser_module.SideApplyPlan) -> dict[tuple[int, int], Cell]:
    return {
        (shelf.shelf_idx, cell.cell_idx): cell
        for shelf in result.shelves
        for cell in shelf.cells
    }


UNSIZED = Dimensions(length=0.0, width=0.0, height=0.0)


def scan_pose(opening: Opening) -> tuple[float, float, float]:
    x_mm, y_mm, face_mm = opening

    return (x_mm + OFFSET[0], y_mm + OFFSET[1], face_mm + CONSTANT_MM)


def pose(cell: Cell) -> tuple[float, float, float]:
    point = cell.calibration_point

    return (point.x, point.y, point.z_offset)


def test_a_missed_shelf_is_a_new_layout_and_the_shelves_above_keep_their_index() -> (
    None
):
    # Inventory is stored by (shelf, cell): were shelf 2 renumbered to 1, every item on it
    # would be retrieved from the shelf below.
    grid = rack_grid()
    openings = rack()

    result = plan(grid, [openings[0], openings[2]], taught_config())

    assert result.report.layout_changed is True
    assert [shelf.shelf_idx for shelf in result.shelves] == [0, 2]
    assert result.report.removed_shelves == [1]
    assert [
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.removed_cells
    ] == [(1, 0), (1, 1), (1, 2), (1, 3)]
    for cell_idx, opening in enumerate(openings[2]):
        assert pose(cells(result)[(2, cell_idx)]) == pytest.approx(scan_pose(opening))
    assert all(cell.dimensions == UNSIZED for cell in cells(result).values())
    assert grid == rack_grid()


def test_a_frozen_shelf_the_scan_misses_is_carried_unchanged_and_changes_no_layout() -> None:
    # The cherry picker's shelf is normally empty, so a side scan misses it. Counted as gone,
    # its cells would make a new layout, which drops every item and bin on the side.
    grid = rack_grid()
    openings = rack()

    result = plan(grid, [openings[0], openings[2]], taught_config(), frozen_shelves=frozenset({1}))

    assert result.report.layout_changed is False
    assert [shelf.shelf_idx for shelf in result.shelves] == [0, 1, 2]
    assert next(shelf for shelf in result.shelves if shelf.shelf_idx == 1) == grid.front_module[1]
    assert result.report.removed_shelves == [] and result.report.removed_cells == []


def test_cells_hidden_by_what_is_stored_there_do_not_change_the_layout() -> None:
    grid = rack_grid()
    grid.front_module[1].cells[1] = stored(
        1,
        rack()[1][1],
        status=CellStatus.OCCUPIED,
        item=CellItem(dimensions=TRAY, barcode="plate"),
    )
    openings = rack()
    # The scan misses (1, 1), under an item, and (1, 3), a bin's home.

    # The rest of the shelf is found: the layout stays.
    result = plan(
        grid,
        [openings[0], [openings[1][0], openings[1][2]], openings[2]],
        taught_config(),
        occupied_cells=frozenset({(1, 1)}),
        kept_cells=frozenset({(1, 3)}),
    )
    after = cells(result)
    assert result.report.layout_changed is False
    assert result.report.removed_cells == []
    assert [(cell.shelf_idx, cell.cell_idx) for cell in result.report.kept_cells] == [
        (1, 1),
        (1, 3),
    ]
    # It stays where it is, sized; whether it is occupied is the database's to mark.
    assert pose(after[(1, 1)]) == pose(grid.front_module[1].cells[1])
    assert (after[(1, 1)].status, after[(1, 1)].item) == (CellStatus.AVAILABLE, None)
    assert all(cell.dimensions == TRAY for cell in after.values())

    # Shelves 1 and 2 gone is a new layout: the item's cell and the bin's home go too (the server
    # drops the side's item and bin mappings with them).
    result = plan(
        grid,
        [openings[0]],
        taught_config(),
        occupied_cells=frozenset({(1, 1)}),
        kept_cells=frozenset({(1, 3)}),
    )
    after = cells(result)
    assert result.report.layout_changed is True
    assert [key for key in after if key[0] != 0] == []
    assert result.report.kept_cells == []


def test_a_cell_the_scan_misses_moves_with_its_shelf() -> None:
    # The frame moved 3mm in x and -2mm in y and shelf 1's trays sit 2mm deeper, shelf 2's 1mm
    # deeper. The item at (1, 1) hides its hole, so the scan cannot say where it went.
    grid = rack_grid()
    grid.front_module[1].cells[1] = stored(
        1,
        rack()[1][1],
        status=CellStatus.OCCUPIED,
        item=CellItem(dimensions=TRAY, barcode="plate"),
    )
    depth_mm = {0: 0.0, 1: 2.0, 2: 1.0}
    rows = [
        [
            (x_mm + 3.0, y_mm - 2.0, face_mm + depth_mm[shelf_idx])
            for x_mm, y_mm, face_mm in row
        ]
        for shelf_idx, row in enumerate(rack())
    ]
    rows[1] = [rows[1][0], rows[1][2], rows[1][3]]

    result = plan(grid, rows, taught_config(), occupied_cells=frozenset({(1, 1)}))
    after = cells(result)
    x_mm, y_mm, z_mm = pose(grid.front_module[1].cells[1])

    assert result.report.layout_changed is False
    assert [(cell.shelf_idx, cell.cell_idx) for cell in result.report.kept_cells] == [
        (1, 1)
    ]
    assert pose(after[(1, 1)]) == pytest.approx((x_mm + 3.0, y_mm - 2.0, z_mm + 2.0))
    assert after[(1, 1)].calibration_point.z_captured_at_stage_mm == STAGE_MM
    assert after[(1, 1)].calibration_point.s == 0
    assert (after[(1, 1)].status, after[(1, 1)].item) == (CellStatus.AVAILABLE, None)
    # Its neighbours moved the same way.
    assert pose(after[(1, 0)]) == pytest.approx(
        (x_mm - 105.0 + 3.0, y_mm - 2.0, z_mm - 0.5 + 2.0)
    )

    # With no cell of its shelf found the kept cell takes the side's median shift instead.
    rows[1] = []
    rows = [rows[0], rows[2]]
    result = plan(
        grid,
        rows,
        taught_config(),
        occupied_cells=frozenset({(1, 0), (1, 1), (1, 2), (1, 3)}),
    )
    assert result.report.layout_changed is False
    assert pose(cells(result)[(1, 1)]) == pytest.approx(
        (x_mm + 3.0, y_mm - 2.0, z_mm + 0.5)
    )

    # Nothing matched at all (the one opening found is new): nothing to follow, the pose stays.
    result = plan(
        grid,
        [[(900.0, 100.0, 100.0)]],
        taught_config(),
        occupied_cells=frozenset(
            (shelf_idx, cell_idx) for shelf_idx in range(3) for cell_idx in range(4)
        ),
    )
    assert [(cell.shelf_idx, cell.cell_idx) for cell in result.report.new_cells] == [
        (0, 4)
    ]
    assert pose(cells(result)[(1, 1)]) == pose(grid.front_module[1].cells[1])


def test_one_cell_reading_apart_from_its_shelf_is_listed() -> None:
    # One tray face 2.5mm deeper than the rest of its shelf: the shelf median holds, so only
    # the report can show that this cell's z jumps.
    rows = rack()
    x_mm, y_mm, face_mm = rows[1][2]
    rows[1][2] = (x_mm, y_mm, face_mm + 2.5)

    result = plan(rack_grid(), rows, taught_config())

    assert [
        (cell.shelf_idx, cell.cell_idx, cell.change_mm)
        for cell in result.report.depth_outliers
    ] == [(1, 2, pytest.approx(2.5))]


def new_hole_scan() -> tuple[StorageGrid, list[list[Opening]]]:
    """Shelf 0 gains an opening between cells 1 and 2, so the scan numbers cells 2 and 3 one higher."""
    grid = rack_grid()
    grid.front_module[0].cells[1] = stored(
        1,
        rack()[0][1],
        status=CellStatus.OCCUPIED,
        item=CellItem(dimensions=TRAY, barcode="plate"),
    )
    grid.front_module[0].cells[2] = stored(
        2, rack()[0][2], status=CellStatus.MAINTENANCE
    )
    rows = rack()
    rows[0].insert(2, (257.0, 100.0, 106.0))

    return grid, rows


def test_a_new_hole_between_two_cells_renumbers_no_cell_and_keeps_the_layout() -> None:
    grid, rows = new_hole_scan()
    # The x axis stops short of the two right-hand columns.
    short_x = laser_module.SideToolGeometry(
        **{**GEOMETRY.__dict__, "x_axis_limit_mm": 300.0}
    )

    result = plan(grid, rows, taught_config(), geometry=short_x)
    after = cells(result)

    assert result.mode == "follow"
    for cell_idx, opening in enumerate(rack()[0]):
        # Each cell keeps its own opening and takes its depth from that opening's face.
        assert pose(after[(0, cell_idx)]) == pytest.approx(scan_pose(opening))
    # One added opening keeps the layout: sizes and the out-of-service mark stay. Occupancy is
    # the database's: the sync after the install marks the cell, so a stale mark cannot outlive it.
    assert result.report.layout_changed is False
    assert all(cell.dimensions == TRAY for key, cell in after.items() if key != (0, 4))
    assert (after[(0, 1)].status, after[(0, 1)].item) == (CellStatus.AVAILABLE, None)
    assert after[(0, 2)].status == CellStatus.MAINTENANCE
    # A cell the tool cannot reach goes out of service; the maintenance mark is not overwritten.
    assert after[(0, 3)].status == CellStatus.DISABLED
    assert [
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.unreachable_cells
    ] == [(0, 3), (1, 2), (1, 3), (2, 2), (2, 3)]
    # A new opening is a cell like any other; being unsized keeps anything from being stored in it.
    assert pose(after[(0, 4)]) == pytest.approx(scan_pose((257.0, 100.0, 106.0)))
    assert (after[(0, 4)].status, after[(0, 4)].dimensions) == (
        CellStatus.AVAILABLE,
        UNSIZED,
    )
    assert [(cell.shelf_idx, cell.cell_idx) for cell in result.report.new_cells] == [
        (0, 4)
    ]


def test_hand_set_cells_are_ordinary_cells_the_scan_rewrites() -> None:
    grid = rack_grid()
    grid.front_module[0].cells[0] = stored(0, (103.0, 98.5, 102.0), is_manual=True)
    grid.front_module[1].cells[2] = stored(2, rack()[1][2], is_manual=True)

    result = plan(grid, rack(), taught_config())
    after = cells(result)

    for key in ((0, 0), (1, 2)):
        assert pose(after[key]) == pytest.approx(scan_pose(rack()[key[0]][key[1]]))
        assert after[key].is_manual is False
    assert result.config_changed is False


def test_an_opening_without_a_face_reading_takes_its_shelf_median_and_no_face_at_all_refuses() -> (
    None
):
    analysis = build_analysis(rack())
    del analysis.wall_depths_by_cell[(1, 2)]

    result = laser_module.plan_side_apply(
        grid=rack_grid(),
        analysis=analysis,
        side=SIDE,
        scan_config=taught_config(),
        geometry=GEOMETRY,
    )

    faces = [face for _, _, face in rack()[1] if face != rack()[1][2][2]]
    assert cells(result)[(1, 2)].calibration_point.z_offset == pytest.approx(
        sorted(faces)[1] + CONSTANT_MM
    )
    assert [
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.estimated_depth_cells
    ] == [(1, 2)]

    analysis.wall_depths_by_cell = {}
    with pytest.raises(ValueError, match="no tray face"):
        laser_module.plan_side_apply(
            grid=rack_grid(),
            analysis=analysis,
            side=SIDE,
            scan_config=taught_config(),
            geometry=GEOMETRY,
        )


def test_depth_measured_on_the_cells_lands_on_the_right_cell_and_teaches_no_constant() -> (
    None
):
    # Grip-edge mode: the measured z arrives keyed by the scan's numbering, which the new hole shifted.
    grid, rows = new_hole_scan()
    grid.front_module[1].cells[0] = stored(0, (103.0, 250.0, 101.0), is_manual=True)
    scan_config = taught_config()

    result = plan(
        grid,
        rows,
        scan_config,
        z_source=laser_module.ExternalZSource(
            intercept_mm=CONSTANT_MM + 1.0,
            wall_depth_gain=1.0,
            cell_z_offsets={(0, 3): 7.25},
        ),
    )
    after = cells(result)

    assert after[(0, 2)].calibration_point.z_offset == 7.25
    assert after[(0, 3)].calibration_point.z_offset == pytest.approx(
        rack()[0][3][2] + CONSTANT_MM + 1.0
    )
    # A depth that was measured, not taught, must not make the next run follow the model 1:1.
    assert scan_config.front_wall_depth_to_gripper_z_model.taught is not None
    assert result.z_model.taught is None
    # The stored xy correction is applied as it is, to the hand-set cell like any other.
    assert result.xy_correction == scan_config.front_gripper_xy_correction_mm
    assert (after[(1, 0)].calibration_point.x, after[(1, 0)].is_manual) == (
        pytest.approx(rack()[1][0][0] + OFFSET[0]),
        False,
    )


def test_a_moved_pin_never_unteaches_a_side() -> None:
    scan_config = taught_config()

    # A tool angle change is reported and the constants are applied as they are, restamped.
    turned = laser_module.SideToolGeometry(
        **{**GEOMETRY.__dict__, "rotation_deg": 180.1}
    )
    result = plan(rack_grid(), rack(), scan_config, geometry=turned)
    assert (result.mode, result.report.changed_pins) == ("follow", ["rotation"])
    assert {pose(cell) for cell in cells(result).values()} == {
        pose(cell) for cell in cells(plan(rack_grid(), rack(), scan_config)).values()
    }
    assert result.xy_correction.taught.reference_rotation_deg == 180.1
    assert result.z_model.taught.reference_rotation_deg == 180.1
    laser_module.install_side_plan_config(scan_config, result)
    assert (
        laser_module.check_side_taught(
            scan_config=scan_config, side=SIDE, geometry=turned
        ).changed_pins
        == ()
    )


def test_a_moved_z_place_restamps_the_depth_model_at_the_live_place() -> None:
    scan_config = taught_config()
    baseline = plan(rack_grid(), rack(), scan_config)
    moved = laser_module.SideToolGeometry(
        **{**GEOMETRY.__dict__, "z_place_mm": GEOMETRY.z_place_mm + 2.0}
    )

    result = plan(rack_grid(), rack(), scan_config, geometry=moved)

    assert result.mode == "follow"
    assert "z_place" in result.report.changed_pins
    assert {pose(cell) for cell in cells(result).values()} == {
        pose(cell) for cell in cells(baseline).values()
    }
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM)
    assert result.z_model.reference_z_place_mm == moved.z_place_mm
    assert result.z_model.taught.reference_z_place_mm == moved.z_place_mm

    # The operator deletes the taught block to relearn: the model must still match the live place.
    laser_module.install_side_plan_config(scan_config, result)
    scan_config.front_wall_depth_to_gripper_z_model.taught = None
    laser_module.require_z_offset_model_matches_z_place(
        model=scan_config.front_wall_depth_to_gripper_z_model,
        side=SIDE,
        z_place_mm=moved.z_place_mm,
        tolerance_mm=0.01,
    )


def test_a_laser_offset_or_scan_stage_change_is_carried_into_the_constants_exactly() -> (
    None
):
    scan_config = taught_config()
    # The laser offset is configured 2mm longer and the scan pose sits 3mm deeper: detections read
    # 2mm further in x and every tray face 3mm nearer, yet the cells have not moved.
    moved = laser_module.SideToolGeometry(
        **{
            **GEOMETRY.__dict__,
            "laser_offset_x_mm": 53.0,
            "scan_pose_stage_mm": GEOMETRY.scan_pose_stage_mm + 3.0,
        }
    )
    scan_config.laser_offset_x_mm = 53.0
    rows = [
        [(x_mm + 2.0, y_mm, face_mm - 3.0) for x_mm, y_mm, face_mm in row]
        for row in rack()
    ]

    result = plan(rack_grid(), rows, scan_config, geometry=moved)

    assert result.mode == "follow"
    assert sorted(result.report.changed_pins) == ["laser_offset_x", "scan_pose_stage"]
    for (shelf_idx, cell_idx), cell in cells(result).items():
        assert pose(cell) == pytest.approx(scan_pose(rack()[shelf_idx][cell_idx]))
    assert result.xy_correction.x_mm == pytest.approx(OFFSET[0] - 2.0)
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM + 3.0)


def test_a_constant_an_older_build_rewrote_is_learned_again_from_the_grid() -> None:
    scan_config = taught_config()
    scan_config.front_gripper_xy_correction_mm.x_mm += 0.5

    status = laser_module.check_side_taught(
        scan_config=scan_config, side=SIDE, geometry=GEOMETRY
    )
    assert (status.xy_taught, status.z_taught, status.changed_pins) == (False, True, ())

    result = plan(rack_grid(), rack(), scan_config)
    assert (result.mode, result.report.xy_method) == ("teach", "consensus")
    assert (result.xy_correction.x_mm, result.xy_correction.y_mm) == pytest.approx(
        OFFSET
    )
    assert result.xy_correction.taught is not None


def test_first_calibration_learns_both_constants_from_a_grid_that_works() -> None:
    openings = rack()
    openings[2][2] = (310.0, 400.0, 107.0)
    openings[2][3] = (415.0, 400.0, 109.0)
    # Copied from another machine: a rough correction and a model fitted on 10x-small readings.
    legacy_model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        x_slope_mm_per_mm=0.002,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )

    result = plan(
        rack_grid(),
        openings,
        build_config((OFFSET[0] + 3.0, OFFSET[1] - 4.0), legacy_model),
    )
    after = cells(result)

    assert (result.mode, result.report.xy_method, result.report.z_source) == (
        "teach",
        "consensus",
        "median",
    )
    assert (result.xy_correction.x_mm, result.xy_correction.y_mm) == pytest.approx(
        OFFSET
    )
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM)
    assert (result.z_model.wall_depth_gain, result.z_model.x_slope_mm_per_mm) == (
        1.0,
        0.0,
    )
    assert result.xy_correction.taught is not None and result.z_model.taught is not None
    assert after[(1, 1)].calibration_point.z_offset == pytest.approx(
        openings[1][1][2] + CONSTANT_MM
    )
    # Depths past the z reach are stored at the limit and stay in service; the report lists them.
    assert (after[(2, 2)].calibration_point.z_offset, after[(2, 2)].status) == (
        18.5,
        CellStatus.AVAILABLE,
    )
    assert (after[(2, 3)].calibration_point.z_offset, after[(2, 3)].status) == (
        18.5,
        CellStatus.AVAILABLE,
    )
    assert [
        (cell.shelf_idx, cell.cell_idx, round(cell.shortfall_mm, 3))
        for cell in result.report.clamped_cells
    ] == [(2, 2, 0.5), (2, 3, 2.5)]


def test_a_new_machine_learns_both_constants_from_its_hand_set_reference_cell() -> None:
    # No grid in service: the bottom-left cell, hand-calibrated, is the only measure of the offset.
    rough = (OFFSET[0] + 3.0, OFFSET[1] - 4.0)
    legacy_model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )
    reference = stored(0, rack()[0][0], is_manual=True)
    grid = build_grid({0: [reference]})
    assert laser_module.select_reference_cell(grid=grid, side=SIDE) == reference

    result = plan(grid, rack(), build_config(rough, legacy_model))
    after = cells(result)

    assert (result.mode, result.report.xy_method, result.report.z_source) == (
        "teach",
        "manual",
        "manual",
    )
    assert (result.xy_correction.x_mm, result.xy_correction.y_mm) == pytest.approx(
        OFFSET
    )
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM)
    assert result.xy_correction.taught is not None and result.z_model.taught is not None
    assert sorted(after) == [(shelf, cell) for shelf in range(3) for cell in range(4)]
    for (shelf_idx, cell_idx), cell in after.items():
        assert pose(cell) == pytest.approx(scan_pose(rack()[shelf_idx][cell_idx]))
    assert after[(0, 0)].is_manual is False


def test_a_grid_that_does_not_describe_the_side_teaches_depth_from_the_reference_cell() -> (
    None
):
    # Cells added in the layout editor sit at unmeasured x and z: the grid consensus is
    # inconsistent, so the reference cell is the measure of both constants, not the grid median.
    rough = (OFFSET[0] + 3.0, OFFSET[1] - 4.0)
    legacy_model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )
    grid = rack_grid()

    for shelf_idx, row in enumerate(rack()):
        for cell_idx, (x_mm, y_mm, face_mm) in enumerate(row):
            if (shelf_idx, cell_idx) != (0, 0):
                grid.front_module[shelf_idx].cells[cell_idx] = stored(
                    cell_idx,
                    (x_mm + 6.0 * (cell_idx - 1.5), y_mm, face_mm + 5.0),
                )

    grid.front_module[0].cells[0] = stored(0, rack()[0][0], is_manual=True)

    result = plan(grid, rack(), build_config(rough, legacy_model))

    assert result.report.xy_method == "manual"
    assert result.report.z_source == "manual"
    assert (result.xy_correction.x_mm, result.xy_correction.y_mm) == pytest.approx(
        OFFSET
    )
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM)


def test_a_side_with_no_offset_and_no_reference_found_cannot_be_calibrated() -> None:
    # The preflight refuses this before motion; a reference cell the scan then missed is the rest.
    rough = (OFFSET[0] + 3.0, OFFSET[1] - 4.0)
    model = LaserScanZOffsetModelConfig(
        intercept_mm=CONSTANT_MM,
        wall_depth_gain=1.0,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )
    reference = stored(0, (40.0, 100.0, 100.0), is_manual=True)

    with pytest.raises(ValueError, match="no laser-to-gripper offset yet"):
        plan(build_grid({0: [reference]}), rack(), build_config(rough, model))


def test_a_reference_cell_an_item_covers_teaches_nothing() -> None:
    # An item over the hole makes the plate read as the hole (lb4a-4: ~1.8mm off).
    rough = (OFFSET[0] + 3.0, OFFSET[1] - 4.0)
    model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )
    grid = build_grid({0: [stored(0, rack()[0][0], is_manual=True)]})

    assert plan(grid, rack(), build_config(rough, model)).report.xy_method == "manual"
    with pytest.raises(ValueError, match="no laser-to-gripper offset yet"):
        plan(
            grid,
            rack(),
            build_config(rough, model),
            occupied_cells=frozenset({(0, 0)}),
        )


def test_out_of_service_cells_the_scan_misses_neither_change_the_layout_nor_go() -> (
    None
):
    # lb4a-3: front shelf 3 (five disabled cells) sits above the y travel, so the scan never sees it.
    grid = rack_grid()
    grid.front_module[2].cells = [
        stored(cell_idx, opening, status=CellStatus.DISABLED)
        for cell_idx, opening in enumerate(rack()[2][:3])
    ] + [stored(3, rack()[2][3], status=CellStatus.MAINTENANCE)]

    result = plan(grid, rack()[:2], taught_config())
    after = cells(result)

    assert result.report.layout_changed is False and result.report.removed_cells == []
    assert [key for key in after if key[0] == 2] == [(2, 0), (2, 1), (2, 2), (2, 3)]
    assert after[(2, 3)].status == CellStatus.MAINTENANCE
    assert all(cell.dimensions == TRAY for cell in after.values())


def test_an_uncalibrated_out_of_service_cell_the_scan_misses_is_kept_unchanged() -> (
    None
):
    grid = rack_grid()
    zero = CalibrationCoordinate(x=0.0, y=0.0, z_offset=0.0, s=0)
    grid.front_module[2].cells = [
        stored(0, rack()[2][0], status=CellStatus.DISABLED).model_copy(
            update={"calibration_point": None}
        ),
        stored(1, rack()[2][1], status=CellStatus.MAINTENANCE).model_copy(
            update={"calibration_point": zero}
        ),
    ]

    result = plan(grid, rack()[:2], taught_config())
    after = cells(result)

    assert result.report.layout_changed is False and result.report.removed_cells == []
    assert after[(2, 0)].calibration_point is None
    assert after[(2, 0)].status == CellStatus.DISABLED
    assert after[(2, 1)].calibration_point == zero
    assert after[(2, 1)].status == CellStatus.MAINTENANCE


def test_only_the_bottom_left_reference_cell_teaches_an_unset_offset() -> None:
    # lb4a-3: F0:0 and F2:0 were both hand-set and disagreed by ~2.2mm; their average fit neither.
    rough = (OFFSET[0] + 3.0, OFFSET[1] - 4.0)
    model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )
    x_mm, y_mm, face_mm = rack()[2][0]
    other = stored(0, (x_mm + 2.0, y_mm - 1.0, face_mm + 1.5), is_manual=True)
    grid = build_grid({0: [stored(0, rack()[0][0], is_manual=True)], 2: [other]})

    result = plan(grid, rack(), build_config(rough, model))

    assert (result.report.xy_method, result.report.z_source) == ("manual", "manual")
    assert (result.xy_correction.x_mm, result.xy_correction.y_mm) == pytest.approx(
        OFFSET
    )
    assert result.z_model.intercept_mm == pytest.approx(CONSTANT_MM)

    # Without the bottom-left cell, another hand-set cell teaches nothing.
    with pytest.raises(ValueError, match="no laser-to-gripper offset yet"):
        plan(build_grid({2: [other]}), rack(), build_config(rough, model))
