"""Which scanned openings the grip-edge sweep must leave alone: DISABLED cells (beyond the
carriage travel). Stored cells are matched to the scan's openings by key and by position.
"""

from __future__ import annotations

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

from openshelf_os.storage import CellStatus, StorageModuleSide
from .core import get_gripper_xy_correction

PROBE_SHIELD_MATCH_WINDOW_MM = 25.0


def _disabled_cells(*, grid: Any, side: StorageModuleSide) -> set[tuple[int, int]]:
	return {
		(int(shelf.shelf_idx), int(cell.cell_idx))
		for shelf in grid.get_side(side)
		for cell in shelf.cells
		if cell.status == CellStatus.DISABLED
	}


def _disabled_positions(
	*,
	grid: Any,
	side: StorageModuleSide,
	disabled_cells: set[tuple[int, int]],
	scan_config: Any,
) -> list[tuple[float, float]]:
	"""Disabled stored points predicted into the detection frame: stored point minus the correction.

	The prediction is what makes a position match survive the scan re-indexing the cells.
	"""
	xy_offset = get_gripper_xy_correction(scan_config=scan_config, side=side)
	offset_x_mm = 0.0 if xy_offset is None else float(xy_offset[0])
	offset_y_mm = 0.0 if xy_offset is None else float(xy_offset[1])

	return [
		(float(cell.calibration_point.x) - offset_x_mm, float(cell.calibration_point.y) - offset_y_mm)
		for shelf in grid.get_side(side)
		for cell in shelf.cells
		if (int(shelf.shelf_idx), int(cell.cell_idx)) in disabled_cells and cell.calibration_point is not None
	]


def _is_disabled(cell: Any, *, disabled_cells: set[tuple[int, int]], positions: list[tuple[float, float]]) -> bool:
	"""Keys are tried first, but they do not survive a scan: a single-shelf scan re-indexes its shelf
	to 0, and `build_detected_shelves` numbers the openings it saw, so a stored index names a
	different opening as soon as one drops out. The position match covers both."""
	if (int(cell.shelf_idx), int(cell.cell_idx)) in disabled_cells:
		return True

	tool_x_mm = getattr(cell, "tool_x_mm", None)
	tool_y_mm = getattr(cell, "tool_y_mm", None)

	if tool_x_mm is None or tool_y_mm is None:
		return False

	return any(
		abs(float(tool_x_mm) - disabled_x_mm) <= PROBE_SHIELD_MATCH_WINDOW_MM
		and abs(float(tool_y_mm) - disabled_y_mm) <= PROBE_SHIELD_MATCH_WINDOW_MM
		for disabled_x_mm, disabled_y_mm in positions
	)


def excluded_probe_cells(
	*,
	grid: Any,
	side: StorageModuleSide,
	analysis: Any | None = None,
	scanned_cells: Iterable[tuple[int, int]] | None = None,
	scan_config: Any | None = None,
) -> set[tuple[int, int]]:
	"""Keys of the detected cells the grip-edge sweep must leave alone.

	Neither a reserved tray home, a cell holding an item nor a hand-set cell is excluded: a tray
	presents the same gripper interface and the same divider surface to the laser as an empty
	cell, so any opening measures the same grip edge. What is left out is a cell the rack does not
	actually have (DISABLED, i.e. beyond the carriage travel).

	The returned keys are the ones `run_grip_edge_sweep` sees, i.e. the analysis' own: `analysis`
	is the in-scope scan, and a stored disabled cell is matched to a detected opening by key *and*
	by position. Without an analysis the whole side is the scope and `scanned_cells` may name
	cells in grid keys.
	"""
	disabled_cells = _disabled_cells(grid=grid, side=side)
	positions = (
		[]
		if scan_config is None
		else _disabled_positions(grid=grid, side=side, disabled_cells=disabled_cells, scan_config=scan_config)
	)

	if analysis is not None and len(getattr(analysis, "shelves", [])) > 0:
		scanned = [cell for shelf in analysis.shelves for cell in shelf.cells]
	elif scanned_cells is not None:
		scanned = [
			SimpleNamespace(shelf_idx=int(shelf_idx), cell_idx=int(cell_idx)) for shelf_idx, cell_idx in scanned_cells
		]
	else:
		return disabled_cells

	return {
		(int(cell.shelf_idx), int(cell.cell_idx))
		for cell in scanned
		if _is_disabled(cell, disabled_cells=disabled_cells, positions=positions)
	}
