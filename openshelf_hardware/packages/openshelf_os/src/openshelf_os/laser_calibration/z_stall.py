"""Which scanned openings the grip-edge sweep must leave alone: DISABLED cells (beyond the
carriage travel). An analysis' openings are matched to the stored ones by position, scanned grid
keys by key.
"""

from __future__ import annotations

from collections.abc import Iterable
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

	Without a `scan_config` the correction is taken as zero.
	"""
	xy_offset = None if scan_config is None else get_gripper_xy_correction(scan_config=scan_config, side=side)
	offset_x_mm = 0.0 if xy_offset is None else float(xy_offset[0])
	offset_y_mm = 0.0 if xy_offset is None else float(xy_offset[1])

	return [
		(float(cell.calibration_point.x) - offset_x_mm, float(cell.calibration_point.y) - offset_y_mm)
		for shelf in grid.get_side(side)
		for cell in shelf.cells
		if (int(shelf.shelf_idx), int(cell.cell_idx)) in disabled_cells and cell.calibration_point is not None
	]


def _is_disabled_at(cell: Any, *, positions: list[tuple[float, float]]) -> bool:
	"""Position match: the detected opening's tool position against the disabled stored points.

	Keys cannot be compared here: a kept layout never renumbers, so a new tray shifts the scan's
	numbering against the stored one, and a single-shelf scan numbers its shelf 0 whatever shelf it
	is. A scan key can name a different opening than the equal stored key, so only position tells.
	"""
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

	With an `analysis` (the in-scope scan) the returned keys are the analysis' own and a detected
	opening is excluded by position only: the stored DISABLED points minus the configured
	correction, within `PROBE_SHIELD_MATCH_WINDOW_MM`. Stored keys are never compared with the
	analysis' keys, they do not name the same openings. Without an analysis the whole side is the
	scope: `scanned_cells` names cells in grid keys (no positions), so the stored DISABLED keys
	apply to them directly, and with neither every stored DISABLED key is returned.
	"""
	disabled_cells = _disabled_cells(grid=grid, side=side)

	if analysis is not None and len(getattr(analysis, "shelves", [])) > 0:
		positions = _disabled_positions(grid=grid, side=side, disabled_cells=disabled_cells, scan_config=scan_config)

		return {
			(int(cell.shelf_idx), int(cell.cell_idx))
			for shelf in analysis.shelves
			for cell in shelf.cells
			if _is_disabled_at(cell, positions=positions)
		}

	if scanned_cells is not None:
		return {(int(shelf_idx), int(cell_idx)) for shelf_idx, cell_idx in scanned_cells} & disabled_cells

	return disabled_cells
