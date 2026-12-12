from types import SimpleNamespace

from openshelf_os.config.laser_scan import LaserScanXYOffsetConfig
from openshelf_os.laser_calibration.z_stall import excluded_probe_cells
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellStatus,
    Dimensions,
    Shelf,
    StorageGrid,
    StorageModuleSide,
)

CORRECTION_MM = (10.0, 5.0)
DIMENSIONS = Dimensions(width=1, height=1, length=1)
SCAN_CONFIG = SimpleNamespace(
    front_gripper_xy_correction_mm=LaserScanXYOffsetConfig(
        x_mm=CORRECTION_MM[0], y_mm=CORRECTION_MM[1]
    )
)


def _cell(idx: int, x_mm: float, y_mm: float, disabled: bool = False) -> Cell:
    return Cell(
        cell_idx=idx,
        status=CellStatus.DISABLED if disabled else CellStatus.AVAILABLE,
        item=None,
        dimensions=DIMENSIONS,
        calibration_point=CalibrationCoordinate(x=x_mm, y=y_mm, z_offset=50.0, s=0),
    )


def _analysis_shelf(shelf_idx: int, xs_mm: list[float], y_mm: float):
    """Detections numbered from the left, as a scan numbers them, in the detection frame."""
    return SimpleNamespace(
        shelf_idx=shelf_idx,
        cells=[
            SimpleNamespace(
                shelf_idx=shelf_idx,
                cell_idx=idx,
                tool_x_mm=x_mm - CORRECTION_MM[0],
                tool_y_mm=y_mm - CORRECTION_MM[1],
            )
            for idx, x_mm in enumerate(xs_mm)
        ],
    )


def _excluded(grid: StorageGrid, **kwargs) -> set[tuple[int, int]]:
    return excluded_probe_cells(
        grid=grid, side=StorageModuleSide.FRONT, scan_config=SCAN_CONFIG, **kwargs
    )


def test_a_tray_added_left_of_a_disabled_cell_does_not_shift_the_exclusion_onto_an_in_service_one() -> (
    None
):
    """Kept layout: the new leftmost opening is stored as cell 6, so the scan's numbering is one
    ahead of the stored one for every cell right of it. Scan (0, 5) is stored cell 4."""
    grid = StorageGrid(
        front_module=[
            Shelf(
                shelf_idx=0,
                cells=[
                    _cell(6, 50.0, 200.0),
                    _cell(0, 150.0, 200.0),
                    _cell(1, 250.0, 200.0),
                    _cell(2, 350.0, 200.0),
                    _cell(3, 450.0, 200.0),
                    _cell(4, 550.0, 200.0),
                    _cell(5, 650.0, 200.0, disabled=True),
                ],
            )
        ]
    )
    xs_mm = [50.0, 150.0, 250.0, 350.0, 450.0, 550.0, 650.0]
    analysis = SimpleNamespace(shelves=[_analysis_shelf(0, xs_mm, 200.0)])

    assert _excluded(grid, analysis=analysis) == {(0, 6)}


def test_a_single_shelf_scan_is_not_excluded_by_a_disabled_cell_of_stored_shelf_zero() -> (
    None
):
    """A shelf-2 rescan numbers its shelf 0; stored 0:2 is disabled, stored 2:2 is in service."""
    xs_mm = [100.0, 200.0, 300.0, 400.0]
    grid = StorageGrid(
        front_module=[
            Shelf(
                shelf_idx=0,
                cells=[
                    _cell(idx, x_mm, 100.0, disabled=idx == 2)
                    for idx, x_mm in enumerate(xs_mm)
                ],
            ),
            Shelf(shelf_idx=1, cells=[]),
            Shelf(
                shelf_idx=2,
                cells=[_cell(idx, x_mm, 500.0) for idx, x_mm in enumerate(xs_mm)],
            ),
        ]
    )
    shelf_2_rescan = SimpleNamespace(shelves=[_analysis_shelf(0, xs_mm, 500.0)])
    shelf_0_rescan = SimpleNamespace(shelves=[_analysis_shelf(0, xs_mm, 100.0)])

    assert _excluded(grid, analysis=shelf_2_rescan) == set()
    assert _excluded(grid, analysis=shelf_0_rescan) == {(0, 2)}


def test_a_scan_that_drops_an_opening_still_excludes_the_disabled_one_by_position() -> (
    None
):
    grid = StorageGrid(
        front_module=[
            Shelf(
                shelf_idx=0,
                cells=[
                    _cell(0, 100.0, 200.0),
                    _cell(1, 200.0, 200.0),
                    _cell(2, 300.0, 200.0, disabled=True),
                ],
            )
        ]
    )
    analysis = SimpleNamespace(shelves=[_analysis_shelf(0, [200.0, 300.0], 200.0)])

    assert _excluded(grid, analysis=analysis) == {(0, 1)}


def test_scanned_grid_keys_and_the_whole_side_use_the_stored_keys() -> None:
    grid = StorageGrid(
        front_module=[
            Shelf(
                shelf_idx=0,
                cells=[_cell(0, 100.0, 200.0), _cell(1, 200.0, 200.0, disabled=True)],
            )
        ]
    )

    assert _excluded(grid, scanned_cells=[(0, 0), (0, 1)]) == {(0, 1)}
    assert _excluded(grid, scanned_cells=[(0, 0)]) == set()
    assert _excluded(grid) == {(0, 1)}
