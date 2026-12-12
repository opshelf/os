"""The grid consensus: how far the stored grid sits from what a scan detects.

Every calibrated, in-service cell of a side is matched to the opening the scan found near it
and contributes (stored point - detection); the median over the side is the laser-to-gripper
correction that keeps the stored grid where it is. A side that has not learned its correction
yet learns it from this when the grid agrees with the scan; a side that has measures with it
how far the grid moved. No cell is special.

Matching predicts where the scan should have seen a cell (`stored - correction`) and takes the
nearest opening inside a narrow window. Predicting first matters: the correction can be tens of
millimetres (the back module's is near -100), larger than the spacing between openings, so
matching by raw proximity would pick a neighbouring cell. That is why a side with no configured
correction is refused before any motion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
from statistics import median
from typing import Any

from openshelf_os.storage import Cell, CellStatus, StorageGrid, StorageModuleSide
from .core import get_gripper_xy_correction
from .recording import load_candidates_from_metadata, load_json_file
from .scan import ScanDetectedCell

logger = logging.getLogger(__name__)

# How far the predicted position may sit from a detected opening. The prediction carries the
# correction's error, so this must exceed a few millimetres of drift, while staying well under
# half the smallest opening pitch (about 52mm on a 105mm rack).
REFERENCE_MATCH_WINDOW_MM = 25.0

# The grid in service is the better reference once a side has one: every cell in it is where the
# gripper works, so the offset is the median of (stored point - detection) over all of them, and a
# single tray that sits differently moves only itself. lb4a-4 (2026-11-22): the bottom-left datum's
# hole read 2.3mm off the other 40 front openings, and anchoring on it alone shifted every front
# cell by that much; the median over the grid reproduced the 10-day-proven grid within 0.4mm.
CONSENSUS_MIN_SAMPLES = 6
# Healthy grids put the per-cell deltas within ~0.3mm of their median; a wider spread means the
# stored grid no longer describes this side (cells moved or renumbered), so it is not a reference.
CONSENSUS_MAX_MAD_MM = 0.75
# A cell this far off the consensus moved, or its tray sits differently, or its hole was misread.
CONSENSUS_MOVER_MM = 1.0
# Beyond this the nearest opening is a different one (lb4a-9: cells re-laid between runs matched
# openings ~14mm away), so the cell is reported as unmatched rather than as a 14mm move.
CONSENSUS_UNMATCHED_MM = 5.0


@dataclass
class ConsensusOffset:
	offset_x_mm: float
	offset_y_mm: float
	mad_x_mm: float
	mad_y_mm: float
	sample_count: int
	movers: list[str] = field(default_factory=list)

	@property
	def is_consistent(self) -> bool:
		return self.mad_x_mm <= CONSENSUS_MAX_MAD_MM and self.mad_y_mm <= CONSENSUS_MAX_MAD_MM


def _describe_mover(label: str, off_x_mm: float, off_y_mm: float) -> str:
	if max(abs(off_x_mm), abs(off_y_mm)) > CONSENSUS_UNMATCHED_MM:
		return f"{label}: no opening near its stored point (nearest is ({off_x_mm:+.1f}, {off_y_mm:+.1f})mm off)"

	return f"{label}: ({off_x_mm:+.2f}, {off_y_mm:+.2f})mm off the side's consensus"


def _is_covered(shelf_idx: int, cell: Cell, occupied_cells: frozenset[tuple[int, int]]) -> bool:
	# Grid statuses are not inventory: a grid file or a live grid that missed a delete keeps
	# cells marked occupied, so only the caller's database view counts.
	return (int(shelf_idx), int(cell.cell_idx)) in occupied_cells


def derive_consensus_offset(
	*,
	grid: StorageGrid,
	side: StorageModuleSide,
	detected_cells: list[ScanDetectedCell],
	configured_offset_x_mm: float,
	configured_offset_y_mm: float,
	shelf_idx: int | None = None,
	cell_idx: int | None = None,
	occupied_cells: frozenset[tuple[int, int]] = frozenset(),
) -> ConsensusOffset | None:
	"""Median offset that keeps the stored grid where it is, or None with too few cells to judge.

	Each calibrated, empty, in-service cell is matched to the opening the scan found near it and
	contributes (stored point - detection). Disabled and maintenance cells are left out (they may be
	out of service for a reason), and so are occupied ones, whose holes the items hide.
	"""
	samples: list[tuple[str, float, float]] = []
	used_keys: set[tuple[int, int]] = set()
	prefix = "F" if side == StorageModuleSide.FRONT else "B"

	for shelf in grid.get_side(side):
		if shelf_idx is not None and int(shelf.shelf_idx) != int(shelf_idx):
			continue

		for cell in shelf.cells:
			if cell_idx is not None and int(cell.cell_idx) != int(cell_idx):
				continue

			point = cell.calibration_point

			if point is None or cell.status in (CellStatus.DISABLED, CellStatus.MAINTENANCE):
				continue

			if _is_covered(int(shelf.shelf_idx), cell, occupied_cells):
				continue

			matched = _match_detected_cell(
				predicted_x_mm=float(point.x) - configured_offset_x_mm,
				predicted_y_mm=float(point.y) - configured_offset_y_mm,
				detected_cells=detected_cells,
				used_keys=used_keys,
			)

			if matched is None:
				continue

			used_keys.add((int(matched.shelf_idx), int(matched.cell_idx)))
			samples.append((
				f"{prefix}{int(shelf.shelf_idx)}:{int(cell.cell_idx)}",
				float(point.x) - float(matched.tool_x_mm),
				float(point.y) - float(matched.tool_y_mm),
			))

	if len(samples) < CONSENSUS_MIN_SAMPLES:
		return None

	offset_x_mm = float(median(sample[1] for sample in samples))
	offset_y_mm = float(median(sample[2] for sample in samples))

	return ConsensusOffset(
		offset_x_mm=offset_x_mm,
		offset_y_mm=offset_y_mm,
		mad_x_mm=float(median(abs(sample[1] - offset_x_mm) for sample in samples)),
		mad_y_mm=float(median(abs(sample[2] - offset_y_mm) for sample in samples)),
		sample_count=len(samples),
		movers=[
			_describe_mover(label, dx - offset_x_mm, dy - offset_y_mm)
			for label, dx, dy in samples
			if max(abs(dx - offset_x_mm), abs(dy - offset_y_mm)) > CONSENSUS_MOVER_MM
		],
	)


def _load_candidates(analysis: Any) -> list[Any]:
	"""Sweep candidates from the run metadata, when the run recorded any.

	Only the reported z intercept needs them: the x/y offset still derives without a
	readable metadata file, so a missing one is a warning rather than a failure.
	"""
	metadata_path = getattr(analysis, "metadata_path", None)

	if metadata_path is None:
		return []

	try:
		return load_candidates_from_metadata(load_json_file(metadata_path))
	except Exception as error:
		logger.warning(
			"reference_offset_candidates_unavailable",
			extra={"metadata_path": str(metadata_path), "error": str(error)}, exc_info=error)
		return []


def _match_detected_cell(
	*,
	predicted_x_mm: float,
	predicted_y_mm: float,
	detected_cells: list[ScanDetectedCell],
	used_keys: set[tuple[int, int]],
) -> ScanDetectedCell | None:
	matched_cell: ScanDetectedCell | None = None
	matched_distance_mm: float | None = None

	for detected_cell in detected_cells:
		key = (int(detected_cell.shelf_idx), int(detected_cell.cell_idx))

		if key in used_keys:
			continue

		distance_mm = math.hypot(
			float(detected_cell.tool_x_mm) - predicted_x_mm,
			float(detected_cell.tool_y_mm) - predicted_y_mm,
		)

		if distance_mm > REFERENCE_MATCH_WINDOW_MM:
			continue

		if matched_distance_mm is not None and distance_mm >= matched_distance_mm:
			continue

		matched_cell = detected_cell
		matched_distance_mm = distance_mm

	return matched_cell


def _require_configured_offset(*, scan_config: Any, side: StorageModuleSide) -> tuple[float, float]:
	configured_offset = get_gripper_xy_correction(scan_config=scan_config, side=side)

	if configured_offset is None:
		# With nothing configured there is no prediction to make, and a proximity match at a
		# ~105mm pitch silently lands on a neighbouring opening: one wrong match re-frames and
		# persists every cell on the module.
		side_name = "front" if side == StorageModuleSide.FRONT else "back"
		raise ValueError(
			f"laser calibration on the {side.value}: no "
			f"robot.grid.scan.{side_name}_gripper_xy_correction_mm is configured, so there is no "
			"laser-to-gripper offset to apply or to predict the grid's openings from; set a rough "
			"one (within a few tens of millimetres), then re-run"
		)

	return float(configured_offset[0]), float(configured_offset[1])
