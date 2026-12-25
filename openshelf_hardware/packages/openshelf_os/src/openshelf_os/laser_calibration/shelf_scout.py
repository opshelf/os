from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

SHELF_SCOUT_STEP_MM = 2.0
SHELF_SCOUT_X_OFFSETS_MM = [0.0]
BACK_MODULE_SHELF_SCOUT_X_MM = 0.0
SHELF_EDGE_CONFIRMATION_COUNT = 3
SHELF_BRIM_HEIGHT_MM = 14.0
SHELF_MIN_SPACING_MM = 40.0
SHELF_EDGE_TOP_MARGIN_MM = 5.0
SHELF_SCOUT_POST_EDGE_SKIP_MM = 40.0
# Where the scout column crosses a tray opening it reads wall, the opening as a gap, then the face
# and brim below it (lb4-2 front x=950, 2026-12-09: 27-29mm openings with ~21mm of face and brim
# under them put two edges ~48mm high and their probe rows on solid face).
SHELF_OPENING_GAP_MIN_MM = 20.0
SHELF_OPENING_GAP_MAX_MM = 40.0
SHELF_FACE_BELOW_OPENING_MAX_MM = 40.0
# The laser reads 0 with no return; anything at or below 10 counts (0.1mm) is a gap.
GAP_DEPTH_THRESHOLD_MM = 0.1


@dataclass
class ShelfSurfaceEdge:
	x_mm: float
	y_mm: float
	# Hole segments its probe rows found; None until probed.
	candidate_count: int | None = None
	# Placed by the scan (the floor seed, or a shelf run's known edge), not seen by the scout.
	seeded: bool = False


SampleDepth = Callable[..., Awaitable[float | None]]


def is_positive_depth(depth_mm: float | None) -> bool:
	if depth_mm is None:
		return False

	return depth_mm > GAP_DEPTH_THRESHOLD_MM


def build_shelf_scout_x_positions(
	*,
	x_min_mm: float,
	x_max_mm: float,
	is_back_side: bool,
	scout_x_mm: float | None = None,
) -> list[float]:
	if scout_x_mm is not None:
		return [float(scout_x_mm)]

	if is_back_side is True:
		return [BACK_MODULE_SHELF_SCOUT_X_MM]

	positions: list[float] = []

	for offset_mm in SHELF_SCOUT_X_OFFSETS_MM:
		x_mm = max(x_min_mm, x_max_mm - offset_mm)

		if x_mm in positions:
			continue

		positions.append(x_mm)

	return positions


def filter_shelf_edges(
	*,
	edges: list[ShelfSurfaceEdge],
	y_max_mm: float,
) -> list[ShelfSurfaceEdge]:
	filtered_edges: list[ShelfSurfaceEdge] = []

	for edge in sorted(edges, key=lambda current: -current.y_mm):
		if edge.y_mm > y_max_mm - SHELF_EDGE_TOP_MARGIN_MM:
			continue

		if len(filtered_edges) == 0:
			filtered_edges.append(edge)
			continue

		if abs(filtered_edges[-1].y_mm - edge.y_mm) < SHELF_MIN_SPACING_MM:
			continue

		filtered_edges.append(edge)

	return filtered_edges


class _UnobservedPosition(Exception):
	def __init__(self, position_idx: int) -> None:
		self.position_idx = position_idx


def walk_shelf_edges_from_line(
	*,
	x_mm: float,
	y_positions: list[float],
	depth_values: list[float | None],
	brim_height_mm: float = SHELF_BRIM_HEIGHT_MM,
	min_positive_run_length: int = SHELF_EDGE_CONFIRMATION_COUNT,
	post_edge_skip_mm: float = 0.0,
	is_unobserved: Callable[[int], bool] | None = None,
) -> tuple[list[ShelfSurfaceEdge], int | None]:
	"""Walk a shelf scan line, pausing on unobserved positions.

	An edge sits half a brim above the first gap under a confirmed run of material. A lone
	non-positive bin inside material is a dropout, not a gap. A gap the size of a tray opening
	with a confirmed run under it that ends within SHELF_FACE_BELOW_OPENING_MAX_MM, followed by
	more than an opening's worth of gap, is the opening, not the space under the brim, so the
	edge moves to the end of that run.

	Returns the edges found so far and the index of the first position the walk would read
	that `is_unobserved` rejects, or None once the walk completes. Telling an opening from the
	space under a brim reads up to two openings and a face past a run's end; positions the
	post-edge skip jumps over beyond that are never reported.
	"""
	if len(depth_values) != len(y_positions):
		raise ValueError("depth_values length does not match y_positions")

	count = len(y_positions)
	descending = count < 2 or y_positions[-1] <= y_positions[0]
	detected_edges: list[ShelfSurfaceEdge] = []

	def isPositive(position_idx: int) -> bool:
		if is_unobserved is not None and is_unobserved(position_idx) is True:
			raise _UnobservedPosition(position_idx)

		return is_positive_depth(depth_values[position_idx])

	def findMaterialEnd(position_idx: int) -> int:
		while position_idx < count:
			if isPositive(position_idx) is False and (
				position_idx + 1 >= count or isPositive(position_idx + 1) is False
			):
				return position_idx

			position_idx += 1

		return count

	def findEndBelowOpening(gap_idx: int) -> int | None:
		top_y_mm = y_positions[gap_idx - 1]
		position_idx = gap_idx

		while position_idx < count and isPositive(position_idx) is False:
			if abs(top_y_mm - y_positions[position_idx]) > SHELF_OPENING_GAP_MAX_MM:
				return None

			position_idx += 1

		if position_idx >= count or abs(top_y_mm - y_positions[position_idx]) < SHELF_OPENING_GAP_MIN_MM:
			return None

		end_idx = findMaterialEnd(position_idx)

		if (
			end_idx >= count
			or end_idx - position_idx < min_positive_run_length
			or abs(y_positions[position_idx] - y_positions[end_idx]) > SHELF_FACE_BELOW_OPENING_MAX_MM
		):
			return None

		# The face and brim under an opening end the shelf, so the space under them is longer than an
		# opening. A short tray wall under a brim is followed by the tray's own opening instead.
		bottom_y_mm = y_positions[end_idx - 1]
		gap_idx = end_idx

		while gap_idx < count and abs(bottom_y_mm - y_positions[gap_idx]) <= SHELF_OPENING_GAP_MAX_MM:
			if isPositive(gap_idx) is True:
				return None

			gap_idx += 1

		return end_idx

	position_idx = 0

	try:
		while position_idx < count:
			if isPositive(position_idx) is False:
				position_idx += 1
				continue

			gap_idx = findMaterialEnd(position_idx)

			if gap_idx >= count:
				break

			if gap_idx - position_idx < min_positive_run_length:
				position_idx = gap_idx + 1
				continue

			end_below_opening_idx = findEndBelowOpening(gap_idx)

			if end_below_opening_idx is not None:
				gap_idx = end_below_opening_idx

			transition_y_mm = y_positions[gap_idx]
			detected_edges.append(
				ShelfSurfaceEdge(x_mm=x_mm, y_mm=float(transition_y_mm) - (float(brim_height_mm) / 2.0))
			)
			skip_target_y_mm = transition_y_mm - post_edge_skip_mm if descending is True else transition_y_mm + post_edge_skip_mm
			position_idx = gap_idx + 1

			while position_idx < count and (
				(y_positions[position_idx] > skip_target_y_mm)
				if descending is True
				else (y_positions[position_idx] < skip_target_y_mm)
			):
				position_idx += 1
	except _UnobservedPosition as unobserved:
		return detected_edges, unobserved.position_idx

	return detected_edges, None


def sample_scan_position_mm(sample: Any) -> float:
	"""Position a sample's depth belongs to; latency-corrected when the capture measured one."""
	depth_position_mm = getattr(sample, 'depth_position_mm', None)

	if depth_position_mm is not None:
		return float(depth_position_mm)

	return float(sample.position_mm)
