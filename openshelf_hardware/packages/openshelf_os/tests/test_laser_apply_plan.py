"""Full-side apply plan: the cases the recorded runs in test_laser_apply_replay.py cannot reach."""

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


def test_a_shelf_the_scan_missed_is_kept_and_the_shelves_above_keep_their_index() -> (
    None
):
    # Inventory is stored by (shelf, cell): were shelf 2 renumbered to 1, every item on it
    # would be retrieved from the shelf below.
    grid = rack_grid()
    openings = rack()

    result = plan(grid, [openings[0], openings[2]], taught_config())

    assert [shelf.shelf_idx for shelf in result.shelves] == [0, 1, 2]
    assert result.shelves[1] == grid.front_module[1]
    assert result.report.missing_shelves == [1]
    assert [
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.missing_cells
    ] == [(1, 0), (1, 1), (1, 2), (1, 3)]
    for cell_idx, (x_mm, y_mm, face_mm) in enumerate(openings[2]):
        point = cells(result)[(2, cell_idx)].calibration_point
        assert (point.x, point.y, point.z_offset) == pytest.approx(
            (x_mm + OFFSET[0], y_mm + OFFSET[1], face_mm + CONSTANT_MM)
        )
    assert grid == rack_grid()


def test_one_cell_reading_apart_from_its_shelf_is_listed_without_a_decision() -> None:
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
    assert result.decision_required is False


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


def test_a_new_hole_between_two_cells_renumbers_no_cell_and_comes_in_disabled() -> None:
    grid, rows = new_hole_scan()
    # The x axis stops short of the two right-hand columns.
    short_x = laser_module.SideToolGeometry(
        **{**GEOMETRY.__dict__, "x_axis_limit_mm": 300.0}
    )

    result = plan(grid, rows, taught_config(), geometry=short_x)
    after = cells(result)

    assert result.mode == "follow"
    for cell_idx, (x_mm, _, face_mm) in enumerate(rack()[0]):
        # Each cell keeps its own opening and takes its depth from that opening's face.
        assert after[(0, cell_idx)].calibration_point.x == pytest.approx(
            x_mm + OFFSET[0]
        )
        assert after[(0, cell_idx)].calibration_point.z_offset == pytest.approx(
            face_mm + CONSTANT_MM
        )
        assert after[(0, cell_idx)].dimensions == TRAY
    # Occupancy is the database's to mark; an operator's out-of-service mark stays.
    assert (after[(0, 1)].status, after[(0, 1)].item) == (CellStatus.AVAILABLE, None)
    assert after[(0, 2)].status == CellStatus.MAINTENANCE
    # A cell the tool cannot reach goes out of service; the maintenance mark is not overwritten.
    assert after[(0, 3)].status == CellStatus.DISABLED
    assert [
        (cell.shelf_idx, cell.cell_idx) for cell in result.report.unreachable_cells
    ] == [(0, 3), (1, 2), (1, 3), (2, 2), (2, 3)]
    assert after[(0, 4)].calibration_point.x == pytest.approx(257.0 + OFFSET[0])
    assert after[(0, 4)].calibration_point.z_offset == pytest.approx(
        106.0 + CONSTANT_MM
    )
    assert after[(0, 4)].status == CellStatus.DISABLED
    assert after[(0, 4)].dimensions == Dimensions(length=0.0, width=0.0, height=0.0)
    assert [(cell.shelf_idx, cell.cell_idx) for cell in result.report.new_cells] == [
        (0, 4)
    ]
    assert result.decision_required is False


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
    assert result.z_model.taught is None and result.xy_correction.taught is not None
    # The datum that anchors the measured depth is never replaced, however far the scan reads it.
    assert after[(1, 0)] == grid.front_module[1].cells[0]
    assert [cell.replaced for cell in result.report.manual_cells] == [False]


def test_a_moved_geometry_pin_or_a_rewritten_constant_leaves_the_side_untaught() -> (
    None
):
    scan_config = taught_config()
    turned = laser_module.SideToolGeometry(
        **{**GEOMETRY.__dict__, "rotation_deg": 180.1}
    )

    assert plan(rack_grid(), rack(), scan_config).mode == "follow"

    # The constants were taught at another tool angle: re-teaching could hide a real change.
    result = plan(rack_grid(), rack(), scan_config, geometry=turned)
    assert result.mode == "teach"
    assert result.report.changed_pins == ["rotation"]
    assert result.decision_required is True
    assert result.reasons == (laser_module.REASON_GEOMETRY_PINS_CHANGED,)
    assert result.xy_correction.taught.reference_rotation_deg == 180.1

    # A build that does not know the marker rewrote the value and left the marker behind.
    scan_config.front_gripper_xy_correction_mm.x_mm += 0.5
    status = laser_module.check_side_taught(
        scan_config=scan_config, side=SIDE, geometry=GEOMETRY
    )
    assert (status.xy_taught, status.z_taught, status.changed_pins) == (False, True, ())
    result = plan(rack_grid(), rack(), scan_config)
    assert result.mode == "teach" and result.decision_required is False


def test_first_calibration_teaches_from_the_stamped_datum_and_brings_every_opening_into_service() -> (
    None
):
    openings = rack()
    openings[2][2] = (310.0, 400.0, 107.0)
    openings[2][3] = (415.0, 400.0, 109.0)
    datum = stored(0, openings[0][0], is_manual=True)
    grid = build_grid({0: [datum]})
    # Copied from another machine: a rough correction and a model fitted on 10x-small readings.
    legacy_model = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        x_slope_mm_per_mm=0.002,
        wall_depth_gain=0.1,
        reference_stage_mm=STAGE_MM,
        reference_z_place_mm=160.5,
    )

    result = plan(
        grid, openings, build_config((OFFSET[0] + 3.0, OFFSET[1] - 4.0), legacy_model)
    )
    after = cells(result)

    assert (result.mode, result.report.xy_method, result.report.z_source) == (
        "teach",
        "manual",
        "datum",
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
    assert after[(0, 0)] == datum
    assert sorted(after) == [(shelf, cell) for shelf in range(3) for cell in range(4)]
    assert after[(1, 1)].calibration_point.z_offset == pytest.approx(
        openings[1][1][2] + CONSTANT_MM
    )
    # 0.5mm past the z reach still grips and stays in service at the limit; 2.5mm does not.
    assert (after[(2, 2)].calibration_point.z_offset, after[(2, 2)].status) == (
        18.5,
        CellStatus.AVAILABLE,
    )
    assert (after[(2, 3)].calibration_point.z_offset, after[(2, 3)].status) == (
        18.5,
        CellStatus.DISABLED,
    )
    assert {cell.status for key, cell in after.items() if key != (2, 3)} == {
        CellStatus.AVAILABLE
    }
    assert result.decision_required is False
