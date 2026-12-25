"""Find each shelf's z from where the gripper actually starts to grip.

The laser measures every tray face, but where the gripper's hook-shaped fingers catch the hole
shifts per shelf by several millimetres (lb4a-3: -1.2 to -3.9mm against the wall depth), which no
single intercept fits. The gripper's own object detection shows it directly: too shallow and the
fingers splay without catching anything, and from the edge on they grip - deeper still reports a
grip while the hook drives the tray back. Each probe point extends empty, splays the fingers,
reads the result and closes them again before retracting, so a tray is never withdrawn.

A probe with the drop flag is a miss: GripState.gripped forgives drop only for a carried tray that
re-seats, and a probe looks for where the fingers first catch.

The grip also has a deep end: further in, the fingers jam far short of their open target, which the
drive still reports as contact but `GripState.gripped` rejects. A cell's z goes to the middle of the
window between the two ends, since a tray a person seated sits up to ~1.5mm off where the robot left
it (lb4a-3, 2026-10-19: a hand-placed tray failed its first pick 1.25mm past the shallow end).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from openshelf_os.config.motor_models import RotatePosition
from openshelf_os.fridge import DemoFridge, fridge_door_session
from openshelf_os.storage import StorageModuleSide

from .core import print_status, raise_if_cancelled

logger = logging.getLogger(__name__)

# The search starts this far shallower than the laser's prediction, where the fingers cannot reach
# the hole (lb4a-3's edges sat 1.2-3.9mm shallower than predicted), and stops just past it: the hook
# reports a grip however deep it goes, so a multi-item bin "grips" 5mm deep (lb4a-3 F2:3) and a
# deeper edge than the laser predicts is not one to trust.
GRIP_EDGE_SEARCH_BELOW_MM = 5.0
GRIP_EDGE_SEARCH_ABOVE_MM = 1.0
GRIP_EDGE_COARSE_STEP_MM = 1.0
GRIP_EDGE_FINE_STEP_MM = 0.25
# Just past the edge is the flat of the hook that seats the tray; further in, the hook only pushes.
# lb4a-3 F0:0 (edge 5.5): 6.5 picked but less cleanly than 7.0. This is the least a target sits past
# the edge.
GRIP_EDGE_TARGET_MARGIN_MM = 1.5
# lb4a-3 windows ran 4.5-5.5mm past the edge on every cell (2026-10-19); the deep end is sought at
# most this far in, one probe past the last grip, so the hook pushes no tray further than that.
GRIP_WINDOW_SEARCH_MM = 6.0
GRIP_WINDOW_STEP_MM = 1.0
# A target never sits deeper than this past the edge, however wide the window looks.
GRIP_EDGE_TARGET_MAX_MARGIN_MM = 3.0
# Cells on one shelf differ (lb4a-3 F:3 by 1.25mm), so every cell is measured; after a shelf's first
# edge the search starts this far short of that edge instead of short of the laser's prediction.
GRIP_EDGE_SHELF_SEARCH_BELOW_MM = 2.0
# A shelf whose first cells all fail to grip is taken for multi-item bins and not probed further.
GRIP_EDGE_BIN_SHELF_MISSES = 2
# The open position (preset 1 target, 0x00 fully open .. 0xFF closed) is found by splaying fully open
# at a cell's own z: the hole stops the fingers before the target, and where they stop is the hole.
GRIP_OPEN_PROBE_TARGET = 0x00
# The drive reports contact only when the target lies >= ~6 counts past where the hole stops the
# fingers (lb4a-10 F:0:0, 2026-11-02: stop 14, target 32 never reported, 6 gripped).
GRIP_OPEN_CONTACT_MARGIN = 8
# Two splays at one z stopping further apart than this are no steady grip (a multi-item bin's stray).
GRIP_OPEN_STOP_AGREEMENT = 2
GRIP_OPEN_POSITION_MAX = 0xBF


@dataclass
class GripEdgeSample:
	shelf_idx: int
	cell_idx: int
	grab_x_mm: float
	grab_y_mm: float
	wall_depth_mm: float
	edge_z_mm: float
	target_z_mm: float
	window_end_z_mm: float | None = None


@dataclass
class _ShelfSweep:
	shelf_idx: int
	cells: list[Any]
	# The shelf's own edge intercept once one cell has shown it: the laser's prediction misses it
	# by up to ~4mm, a neighbouring tray by ~1mm.
	intercept_mm: float | None = None
	misses: int = 0
	is_skipped: bool = False


@dataclass
class GripEdgeResult:
	samples: list[GripEdgeSample] = field(default_factory=list)
	skipped: list[str] = field(default_factory=list)


async def probe_grip_at(tool: Any, coordinate: Any, z_offset_mm: float) -> Any:
	"""The gripper's state with the fingers splayed at z_offset_mm, the tool retracted again after."""
	probe = type(coordinate)(x=coordinate.x, y=coordinate.y, s=coordinate.s, z_offset=float(z_offset_mm))
	try:
		await tool.extend_empty(probe)
	except Exception:
		# The fingers are still in, so the tool may withdraw from wherever the extend stopped.
		await _retract_after_failed_probe(tool)
		raise

	try:
		state = await tool._gs.open()
	except asyncio.CancelledError:
		# An abort lands here: keep it propagating, its home re-checks the release.
		await tool._gs.close()
		raise
	except Exception:
		# The fingers may have splayed before the error: retract only once they are confirmed in.
		try:
			await tool.release("grip edge probe error release")
		except Exception as release_error:
			logger.warning("Release after a failed grip probe failed; leaving the tool extended", exc_info=release_error)
		else:
			await _retract_after_failed_probe(tool)
		raise
	# Release before the retract: splayed fingers would drag the tray out with the tool. A failed
	# release leaves the tool where it is for the same reason.
	await tool.release("grip edge probe release")

	await tool.retract_empty()

	return state


async def _retract_after_failed_probe(tool: Any) -> None:
	"""Best effort; a failure is logged and the probe's own error propagates."""
	try:
		await tool.retract_empty()
	except Exception as retract_error:
		logger.warning("Retract after a failed grip probe failed", exc_info=retract_error)


@dataclass
class HoleStopMeasurement:
	states: list[str]
	positions: list[int]
	# None unless every splay gripped and they stopped within GRIP_OPEN_STOP_AGREEMENT counts.
	stop_position: int | None


async def probe_cell(tool: Any, coordinate: Any) -> Any:
	"""probe_grip_at the coordinate's own z, moving there with the fingers in from wherever the tool is."""
	await tool._gs.safe_open()
	await tool.move_facing(coordinate, RotatePosition.FRONT if coordinate.s == 0 else RotatePosition.BACK)
	return await probe_grip_at(tool, coordinate, float(coordinate.z_offset))


async def measure_hole_stop(
	tool: Any,
	coordinate: Any,
	*,
	probes: int = 2,
	should_abort: Callable[[], bool] | None = None,
) -> HoleStopMeasurement:
	"""Where the tray's hole stops the fingers splayed fully open at the coordinate. The drive's own
	open position is back in place on return, however the probes end."""
	previous = int(tool._gs.open_position)
	states: list[Any] = []

	try:
		await tool._gs.set_open_position(GRIP_OPEN_PROBE_TARGET)
		for _ in range(probes):
			raise_if_cancelled(should_abort)
			states.append(await probe_cell(tool, coordinate))
	finally:
		await tool._gs.set_open_position(previous)

	positions = [int(state.position) for state in states]
	steady = all(state.gripped and not state.dropped for state in states) and max(positions) - min(positions) <= GRIP_OPEN_STOP_AGREEMENT
	return HoleStopMeasurement(
		states=[str(state) for state in states],
		positions=positions,
		stop_position=min(positions) if steady else None,
	)


def open_position_for_stop(stop_position: int) -> int:
	return max(0x00, min(GRIP_OPEN_POSITION_MAX, int(stop_position) - GRIP_OPEN_CONTACT_MARGIN))


async def find_grip_edge(
	tool: Any,
	*,
	coordinate: Any,
	start_z_mm: float,
	max_z_mm: float,
	label: str,
	should_abort: Callable[[], bool] | None = None,
) -> float | None:
	"""The shallowest z the fingers grip at, or None when nothing grips steadily up to max_z_mm or
	the very first step already grips (the search never saw the edge).

	Coarse steps go deeper until two in a row grip (one is not enough: a multi-item bin or a
	misaligned opening produces single stray grips), then fine steps from the last miss find the edge.
	"""
	z_mm = float(start_z_mm)
	z_max_mm = float(max_z_mm)
	last_miss_mm: float | None = None
	first_grip_mm: float | None = None

	while z_mm <= z_max_mm + 1e-6:
		raise_if_cancelled(should_abort)
		state = await probe_grip_at(tool, coordinate, z_mm)
		gripped = bool(state.gripped and not state.dropped)
		print_status(f"grip_edge={label} z_mm={z_mm:.2f} gripped={gripped}")

		if gripped is False:
			last_miss_mm = z_mm
			first_grip_mm = None
		elif first_grip_mm is None:
			first_grip_mm = z_mm
		else:
			break

		z_mm += GRIP_EDGE_COARSE_STEP_MM
	else:
		return None

	if first_grip_mm is None or last_miss_mm is None:
		# Gripping from the very first step means the search never saw the edge.
		return None

	z_mm = last_miss_mm + GRIP_EDGE_FINE_STEP_MM

	while z_mm < first_grip_mm - 1e-6:
		raise_if_cancelled(should_abort)
		state = await probe_grip_at(tool, coordinate, z_mm)
		gripped = bool(state.gripped and not state.dropped)
		print_status(f"grip_edge={label} z_mm={z_mm:.2f} gripped={gripped} fine=true")

		if gripped is True:
			return z_mm

		z_mm += GRIP_EDGE_FINE_STEP_MM

	return first_grip_mm


async def find_last_grip(
	tool: Any,
	*,
	coordinate: Any,
	edge_mm: float,
	label: str,
	should_abort: Callable[[], bool] | None = None,
) -> float | None:
	"""The deepest z past edge_mm that still grips before the first miss, or None when every step up
	to GRIP_WINDOW_SEARCH_MM grips."""
	last_grip_mm = float(edge_mm)
	z_mm = last_grip_mm + GRIP_WINDOW_STEP_MM

	while z_mm <= float(edge_mm) + GRIP_WINDOW_SEARCH_MM + 1e-6:
		raise_if_cancelled(should_abort)
		state = await probe_grip_at(tool, coordinate, z_mm)
		gripped = bool(state.gripped and not state.dropped)
		print_status(f"grip_edge={label} z_mm={z_mm:.2f} gripped={gripped} window=true")

		if gripped is False:
			return last_grip_mm

		last_grip_mm = z_mm
		z_mm += GRIP_WINDOW_STEP_MM

	return None


def grip_target_mm(edge_mm: float, last_grip_mm: float | None) -> float:
	"""The middle of the grip window, kept between the least and most margin past the edge."""
	margin_mm = GRIP_EDGE_TARGET_MAX_MARGIN_MM if last_grip_mm is None else (last_grip_mm - edge_mm) / 2.0
	return edge_mm + min(GRIP_EDGE_TARGET_MAX_MARGIN_MM, max(GRIP_EDGE_TARGET_MARGIN_MM, margin_mm))


async def run_grip_edge_sweep(
	*,
	tool: Any,
	analysis: Any,
	wall_depths: dict[tuple[int, int], float],
	side: StorageModuleSide,
	xy_offset: tuple[float, float] | None,
	intercept_mm: float,
	slope_per_mm: float,
	wall_depth_gain: float,
	excluded_cells: set[tuple[int, int]],
	x_axis_limit_mm: float | None = None,
	x_axis_lower_limit_mm: float | None = None,
	fridge: DemoFridge | None = None,
	should_abort: Callable[[], bool] | None = None,
) -> GripEdgeResult:
	"""Every cell's grip edge, shelf by shelf, from the middle outwards. In a fridge the cells one
	door position uncovers come first on every shelf, so the door moves once per side."""
	from openshelf_os.common import AxisCoordinate  # noqa: PLC0415

	offset_x_mm, offset_y_mm = (0.0, 0.0) if xy_offset is None else (float(xy_offset[0]), float(xy_offset[1]))
	target_position = RotatePosition.FRONT if side == StorageModuleSide.FRONT else RotatePosition.BACK
	s_value = 0 if side == StorageModuleSide.FRONT else 1
	result = GripEdgeResult()
	await tool._gs.safe_open()

	def reachable(cell: Any) -> bool:
		# The x axis clamps silently: a grab past either limit extends into the divider beside
		# the hole (lb4-3 jammed a tray that way). A fresh scan marks such cells DISABLED only later.
		grab_x_mm = float(cell.tool_x_mm) + offset_x_mm

		if (x_axis_limit_mm is not None and grab_x_mm > float(x_axis_limit_mm)) or (
			x_axis_lower_limit_mm is not None and grab_x_mm < float(x_axis_lower_limit_mm)
		) or (fridge is not None and fridge.is_blocked_x(grab_x_mm)):
			print_status(f"grip_edge=skip cell={cell.shelf_idx}:{cell.cell_idx} reason=unreachable x_mm={grab_x_mm:.1f}")
			return False

		return True

	shelves: list[_ShelfSweep] = []

	for shelf in sorted(analysis.shelves, key=lambda current: float(current.center_y_mm)):
		cells = [
			cell
			for cell in sorted(shelf.cells, key=lambda current: float(current.center_x_mm))
			if (int(cell.shelf_idx), int(cell.cell_idx)) not in excluded_cells
			and float(wall_depths.get((int(cell.shelf_idx), int(cell.cell_idx)), 0.0)) > 0.0
			and reachable(cell)
		]
		middle = len(cells) // 2
		ordered = sorted(cells, key=lambda cell: abs(cells.index(cell) - middle))
		shelves.append(_ShelfSweep(shelf_idx=int(shelf.shelf_idx), cells=ordered))

	def grab_x(cell: Any) -> float:
		return float(cell.tool_x_mm) + offset_x_mm

	async with fridge_door_session(fridge) as door:
		for direction in (None,) if fridge is None else ("right", "left"):
			for shelf in shelves:
				cells = [
					cell
					for cell in shelf.cells
					if fridge is None or fridge.direction_for_cell_x(grab_x(cell)) == direction
				]

				if shelf.is_skipped is True or len(cells) == 0:
					continue

				if door is not None:
					await door.open(direction)

				for cell in cells:
					if shelf.intercept_mm is None and shelf.misses >= GRIP_EDGE_BIN_SHELF_MISSES:
						shelf.is_skipped = True
						result.skipped.append(f"shelf {shelf.shelf_idx} (no cell grips; multi-item bins)")
						print_status(f"grip_edge=skip shelf={shelf.shelf_idx} reason=no_cell_grips")
						break

					key = (int(cell.shelf_idx), int(cell.cell_idx))
					wall_mm = float(wall_depths[key])
					# The model's z per laser mm (see LaserScanZOffsetModelConfig); wall_depth_mm stays the reading.
					wall_z_mm = float(wall_depth_gain) * wall_mm
					grab_x_mm = float(cell.tool_x_mm) + offset_x_mm
					grab_y_mm = float(cell.tool_y_mm) + offset_y_mm
					coordinate = AxisCoordinate(x=grab_x_mm, y=grab_y_mm, s=s_value, z_offset=0.0)
					laser_z_mm = wall_z_mm + float(intercept_mm) + float(slope_per_mm) * grab_x_mm
					await tool.move_facing(coordinate, target_position)
					edge_mm = None

					if shelf.intercept_mm is not None:
						shelf_z_mm = wall_z_mm + shelf.intercept_mm + float(slope_per_mm) * grab_x_mm
						edge_mm = await find_grip_edge(
							tool,
							coordinate=coordinate,
							start_z_mm=shelf_z_mm - GRIP_EDGE_SHELF_SEARCH_BELOW_MM,
							max_z_mm=laser_z_mm + GRIP_EDGE_SEARCH_ABOVE_MM,
							label=f"{key[0]}:{key[1]}",
							should_abort=should_abort,
						)

					if edge_mm is None:
						edge_mm = await find_grip_edge(
							tool,
							coordinate=coordinate,
							start_z_mm=laser_z_mm - GRIP_EDGE_SEARCH_BELOW_MM,
							max_z_mm=laser_z_mm + GRIP_EDGE_SEARCH_ABOVE_MM,
							label=f"{key[0]}:{key[1]}",
							should_abort=should_abort,
						)

					sample = (
						None
						if edge_mm is None
						else GripEdgeSample(
							shelf_idx=key[0],
							cell_idx=key[1],
							grab_x_mm=grab_x_mm,
							grab_y_mm=grab_y_mm,
							wall_depth_mm=wall_mm,
							edge_z_mm=edge_mm,
							target_z_mm=edge_mm + GRIP_EDGE_TARGET_MARGIN_MM,
						)
					)

					if sample is not None:
						sample.window_end_z_mm = await find_last_grip(
							tool, coordinate=coordinate, edge_mm=sample.edge_z_mm, label=f"{key[0]}:{key[1]}", should_abort=should_abort
						)
						sample.target_z_mm = grip_target_mm(sample.edge_z_mm, sample.window_end_z_mm)

					if sample is None:
						shelf.misses += 1
						result.skipped.append(f"{key[0]}:{key[1]} (no steady grip)")
						print_status(f"grip_edge=skip cell={key[0]}:{key[1]} reason=no_steady_grip")
						continue

					result.samples.append(sample)
					shelf.intercept_mm = sample.edge_z_mm - wall_z_mm - float(slope_per_mm) * grab_x_mm
					last_grip = "none" if sample.window_end_z_mm is None else f"{sample.window_end_z_mm:.2f}"
					print_status(
						f"grip_edge=sample cell={key[0]}:{key[1]} wall_mm={wall_mm:.3f} edge_z_mm={sample.edge_z_mm:.2f} "
						f"last_grip_z_mm={last_grip} target_z_mm={sample.target_z_mm:.2f}"
					)

	return result
