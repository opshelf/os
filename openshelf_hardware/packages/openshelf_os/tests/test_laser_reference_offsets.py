"""The grid consensus that teaches an unlearned side its laser-to-gripper correction."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openshelf_os.laser_calibration.reference_offsets import (
	_require_configured_offset,
	derive_consensus_offset,
)
from openshelf_os.laser_calibration.scan import ScanDetectedCell, ScanDetectedShelf
from openshelf_os.storage import (
	CalibrationCoordinate,
	Cell,
	CellStatus,
	Dimensions,
	Shelf,
	StorageGrid,
	StorageModuleSide,
)
from openshelf_os.config.laser_scan import LaserScanConfig, LaserScanXYOffsetConfig


def build_cell(
	*,
	cell_idx: int,
	x: float,
	y: float,
	z_offset: float = 6.5,
	is_manual: bool = False,
) -> Cell:
	return Cell(
		cell_idx=cell_idx,
		status=CellStatus.AVAILABLE,
		item=None,
		calibration_point=CalibrationCoordinate(x=x, y=y, s=0, z_offset=z_offset),
		dimensions=Dimensions(length=400.0, width=26.0, height=30.0),
		is_manual=is_manual,
	)


def build_grid(cells: list[Cell]) -> StorageGrid:
	grid = StorageGrid(filename="storage.json")
	grid.front_module = [Shelf(shelf_idx=0, cells=cells)]
	return grid


def build_detected_cell(*, cell_idx: int, tool_x: float, tool_y: float) -> ScanDetectedCell:
	return ScanDetectedCell(
		shelf_idx=0,
		cell_idx=cell_idx,
		center_x_mm=tool_x - 51.0,
		center_y_mm=tool_y,
		tool_x_mm=tool_x,
		tool_y_mm=tool_y,
		width_mm=26.0,
		height_mm=30.0,
		point_count=20,
		bbox_x_min=tool_x - 64.0,
		bbox_x_max=tool_x - 38.0,
		bbox_y_min=tool_y - 15.0,
		bbox_y_max=tool_y + 15.0,
	)


def build_analysis(detected_cells: list[ScanDetectedCell]) -> SimpleNamespace:
	return SimpleNamespace(
		shelves=[
			ScanDetectedShelf(
				shelf_idx=0,
				center_y_mm=detected_cells[0].tool_y_mm,
				shelf_width_mm=200.0,
				cells=list(detected_cells),
			)
		],
		metadata_path=None,
	)


def build_scan_config(xy_offset: tuple[float, float] | None = None) -> LaserScanConfig:
	config = LaserScanConfig()
	config.front_gripper_xy_correction_mm = None if xy_offset is None else LaserScanXYOffsetConfig(
		x_mm=xy_offset[0], y_mm=xy_offset[1]
	)
	return config


def consensus(grid: StorageGrid, analysis: SimpleNamespace, correction: tuple[float, float], occupied_cells=frozenset()):
	return derive_consensus_offset(
		grid=grid,
		side=StorageModuleSide.FRONT,
		detected_cells=[cell for shelf in analysis.shelves for cell in shelf.cells],
		configured_offset_x_mm=correction[0],
		configured_offset_y_mm=correction[1],
		occupied_cells=occupied_cells,
	)


def test_refuses_to_predict_from_zero_when_no_correction_is_configured() -> None:
	"""At a ~105mm pitch a zero prediction matches the neighbouring opening, so a side with no
	configured correction has nothing to predict its openings from."""
	with pytest.raises(ValueError, match=r"no robot\.grid\.scan\.front_gripper_xy_correction_mm is configured"):
		_require_configured_offset(scan_config=build_scan_config(xy_offset=None), side=StorageModuleSide.FRONT)


TRUE_OFFSET = (-0.4, -3.2)


def build_side(*, datum_shift_x_mm: float = 0.0, cell_noise_x_mm: list[float] | None = None) -> tuple[StorageGrid, SimpleNamespace]:
	"""A stored row whose points the gripper works at, and a scan of it with the true offset."""
	noise = cell_noise_x_mm or [0.0] * 8
	cells = [build_cell(cell_idx=index, x=327.5 + 105.0 * index, y=39.0) for index in range(8)]
	detected = [
		build_detected_cell(
			cell_idx=index,
			tool_x=cell.calibration_point.x - TRUE_OFFSET[0] + noise[index] + (datum_shift_x_mm if index == 0 else 0.0),
			tool_y=cell.calibration_point.y - TRUE_OFFSET[1],
		)
		for index, cell in enumerate(cells)
	]
	return build_grid(cells), build_analysis(detected)


def test_the_median_outvotes_one_hole_that_reads_off() -> None:
	# lb4a-4 2026-11-22: the bottom-left hole read 2.3mm off the rest, and framing on it alone
	# moved every front cell by that much. The stored grid outvotes it and reports it.
	grid, analysis = build_side(datum_shift_x_mm=-2.3)

	result = consensus(grid, analysis, (0.705, -4.587))

	assert result.is_consistent is True
	assert (result.offset_x_mm, result.offset_y_mm) == pytest.approx(TRUE_OFFSET)
	assert any(mover.startswith("F0:0") for mover in result.movers)


def test_a_cell_holding_an_item_is_left_out() -> None:
	# lb4a-4 2026-11-23: a plate over a hole was measured as the hole.
	grid, analysis = build_side(datum_shift_x_mm=-1.8)

	result = consensus(grid, analysis, (1.784, -3.325), occupied_cells=frozenset({(0, 0)}))

	assert result.sample_count == 7
	assert result.movers == []


def test_grid_status_alone_does_not_mark_a_cell_covered() -> None:
	# lb4a-9 2026-11-24: every cell read occupied in the grid with no item in the database.
	grid, analysis = build_side()
	for shelf in grid.front_module:
		for cell in shelf.cells:
			cell.status = CellStatus.OCCUPIED

	assert consensus(grid, analysis, (1.784, -3.325)).sample_count == 8


def test_a_grid_that_no_longer_matches_the_scan_is_inconsistent() -> None:
	# A side rebuilt since the last calibration teaches nothing; the run applies the configured value.
	grid, analysis = build_side(cell_noise_x_mm=[0.0, 3.0, -3.0, 2.5, -2.5, 3.5, -3.5, 2.0])

	assert consensus(grid, analysis, (0.0, -3.0)).is_consistent is False
	assert consensus(build_grid(grid.front_module[0].cells[:5]), analysis, (0.0, -3.0)) is None
