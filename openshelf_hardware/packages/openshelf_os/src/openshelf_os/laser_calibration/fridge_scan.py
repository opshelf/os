"""Scanning the fridge side: a deeper pose, and one pass per door side.

The fridge shelves sit deeper than the front ones, past the laser's range at the usual pose, and the
door uncovers only one half at a time. X here is the carriage position while the laser reads; the
fridge works in tool X, `beam_to_tool_x_mm` further.
"""

from __future__ import annotations

import copy
from statistics import median
from typing import Any, Callable

from openshelf_os.exceptions import FridgeDoorNotOpenError
from openshelf_os.fridge import DOOR_HALF_WIDTH_MM, DemoFridge, DoorDirection

from .core import *
from .flying import scan_line_positions_flying, write_flying_line_samples

# The toolhead body sweeps this close past the open door: it touches the leaf's face at stage 38-40
# (measured on lb5-1 2026-12-25; the CAD says 50).
FRIDGE_SCAN_STAGE_MAX_MM = 30.0
# Half the shelf width (LB5 fridge cabinet CAD); the scout column reads the shelf's outer end.
FRIDGE_SHELF_HALF_WIDTH_MM = 342.0
FRIDGE_SCOUT_INSET_MM = 20.0
# The laser reads the door face at the front scan pose, and nothing beside it.
DOOR_EDGE_SEARCH_MM = 100.0
DOOR_EDGE_STEP_MM = 2.0
DOOR_EDGE_MAX_SHORT_MM = 40.0
DOOR_FACE_SAMPLE_MM = 40.0
DOOR_FACE_TOLERANCE_MM = 15.0
# Kept between a sweep and the door, whose edge reads as a hole.
DOOR_EDGE_MARGIN_MM = 6.0
MIN_WINDOW_WIDTH_MM = 30.0


def fridge_scan_config(scan_config: Any, *, stage_front_mm: float, stage_back_mm: float) -> Any:
	"""A copy of the scan config with the pose that reads the fridge at the front's laser distance.

	The fridge sits deeper by as much as its shelf stage extension is longer. The stage takes what
	keeps the body outside the door and z the rest. For reading only: never save this copy.
	"""
	deeper_mm = float(stage_back_mm) - float(stage_front_mm)

	if deeper_mm <= 0.0:
		raise ValueError(
			"the fridge shelves sit deeper than the front ones, so STAGE_EXTENSION_SHELF_BACK must be "
			"longer than STAGE_EXTENSION_SHELF_FRONT"
		)

	front_stage_mm = get_laser_scan_pose_stage_mm(scan_config)
	stage_mm = min(front_stage_mm + deeper_mm, FRIDGE_SCAN_STAGE_MAX_MM)
	pose = {
		"laser_scan_pose_stage_mm": stage_mm,
		"laser_scan_pose_z_delta_from_place_mm": get_laser_scan_pose_z_delta_from_place_mm(scan_config)
		+ deeper_mm
		- (stage_mm - front_stage_mm),
	}

	if hasattr(scan_config, "model_copy") is True:
		return scan_config.model_copy(update=pose)

	copied = copy.copy(scan_config)

	for name, value in pose.items():
		setattr(copied, name, value)

	return copied


async def tool_fridge_scan_config(tool: Any, scan_config: Any) -> Any:
	return fridge_scan_config(
		scan_config,
		stage_front_mm=await tool.get_param("STAGE_EXTENSION_SHELF_FRONT"),
		stage_back_mm=await tool.get_param("STAGE_EXTENSION_SHELF_BACK"),
	)


def beam_to_tool_x_mm(scan_config: Any) -> float:
	"""Carriage travel from reading a spot on the back side to gripping it."""
	correction = get_gripper_xy_correction(scan_config=scan_config, side=StorageModuleSide.BACK)

	if correction is None:
		raise ValueError("robot.grid.scan.back_gripper_xy_correction_mm is required to scan the fridge")

	return require_laser_offsets(scan_config)[0] + correction[0]


def door_window(
	fridge: DemoFridge, direction: DoorDirection, *, bounds: ScanBounds, scan_config: Any, edge_x_mm: float
) -> ScanBounds | None:
	"""The part of `bounds` the door uncovers with its edge at tool X `edge_x_mm`, or None."""
	shift_mm = beam_to_tool_x_mm(scan_config)
	middle_mm = fridge.x_axis_middle_mm() - shift_mm
	edge_mm = float(edge_x_mm) - shift_mm
	x_min, x_max = (
		(middle_mm - DOOR_HALF_WIDTH_MM, edge_mm - DOOR_EDGE_MARGIN_MM)
		if direction == "right"
		else (edge_mm + DOOR_EDGE_MARGIN_MM, middle_mm + DOOR_HALF_WIDTH_MM)
	)
	x_min, x_max = max(x_min, bounds.x_min), min(x_max, bounds.x_max)

	if x_max - x_min < MIN_WINDOW_WIDTH_MM:
		return None

	return bounds.model_copy(update={"x_min": x_min, "x_max": x_max})


def scan_directions(
	fridge: DemoFridge,
	*,
	bounds: ScanBounds,
	scan_config: Any,
	seeded_candidates: list[GapCandidateRegion] | None,
) -> list[DoorDirection]:
	"""The door sides a scan of `bounds` needs, in order. A cell rescan needs only its cell's."""
	if seeded_candidates:
		shift_mm = beam_to_tool_x_mm(scan_config)
		sides = {
			fridge.direction_for_cell_x((candidate.x_min + candidate.x_max) / 2.0 + shift_mm)
			for candidate in seeded_candidates
		}
		return [direction for direction in ("right", "left") if direction in sides]

	return [
		direction
		for direction in ("right", "left")
		if door_window(
			fridge,
			direction,
			bounds=bounds,
			scan_config=scan_config,
			edge_x_mm=fridge.expected_edge_x_mm(direction),
		)
		is not None
	]


def fridge_scout_x_mm(
	fridge: DemoFridge, direction: DoorDirection, *, window: ScanBounds, scan_config: Any
) -> float:
	"""The shelf scout column inside the window: the configured one, else the shelves' outer end."""
	configured_mm = getattr(scan_config, "back_shelf_scout_x_mm", None)

	if configured_mm is not None and window.x_min <= float(configured_mm) <= window.x_max:
		return float(configured_mm)

	outwards_mm = FRIDGE_SHELF_HALF_WIDTH_MM - FRIDGE_SCOUT_INSET_MM
	middle_mm = fridge.x_axis_middle_mm() - beam_to_tool_x_mm(scan_config)
	x_mm = middle_mm - outwards_mm if direction == "right" else middle_mm + outwards_mm
	return min(max(x_mm, window.x_min), window.x_max)


def find_door_edge(positions: list[float], values: list[float | None], direction: DoorDirection) -> float | None:
	"""Where the door ends on a sweep across its edge, or None unless it reads as one open door.

	The far end on the door's side must read its face; from there the face must stop once, for good.
	Lone missing readings on the face are dropouts.
	"""
	readings = sorted(zip(positions, values, strict=True), reverse=direction == "right")

	if len(readings) == 0:
		return None

	face = [depth for x_mm, depth in readings if abs(x_mm - readings[0][0]) <= DOOR_FACE_SAMPLE_MM]
	face_depths = [depth for depth in face if depth is not None and depth > GAP_DEPTH_THRESHOLD_MM]

	if len(face_depths) < 0.8 * len(face):
		return None

	face_mm = float(median(face_depths))
	is_face = [depth is not None and abs(depth - face_mm) <= DOOR_FACE_TOLERANCE_MM for _, depth in readings]
	end = next(
		(
			idx
			for idx in range(1, len(is_face))
			if is_face[idx] is False and (idx + 1 == len(is_face) or is_face[idx + 1] is False)
		),
		None,
	)

	if end is None or any(is_face[end:]) is True:
		return None

	return float(readings[end - 1][0])


async def measure_door_edge(
	tool: Any,
	*,
	fridge: DemoFridge,
	direction: DoorDirection,
	y_mm: float,
	scan_config: Any,
	run_dir: Any,
	should_abort: Callable[[], bool] | None = None,
) -> float:
	"""Tool X of the open door's edge, read with the tool at the front scan pose.

	Raises FridgeDoorNotOpenError when the door is not there or uncovers too little: the tool must
	not go to the fridge pose or into the fridge on the motor's word alone.
	"""
	shift_mm = beam_to_tool_x_mm(scan_config)
	expected_mm = fridge.expected_edge_x_mm(direction)
	travel = tool._mx._params
	positions = build_axis_positions(
		max(expected_mm - shift_mm - DOOR_EDGE_SEARCH_MM, float(travel.lower_lim)),
		min(expected_mm - shift_mm + DOOR_EDGE_SEARCH_MM, float(travel.lim)),
		DOOR_EDGE_STEP_MM,
	)
	values, line = await scan_line_positions_flying(
		tool,
		axis="x",
		positions=positions,
		fixed_mm=y_mm,
		rpm=get_coarse_scan_rpm(scan_config),
		progress_label=f"fridge_door_{direction}",
		should_abort=should_abort,
		bin_mode=get_coarse_scan_bin_mode(scan_config),
		capture_latency_s=get_flying_capture_latency_s(scan_config),
	)
	write_flying_line_samples(run_dir=run_dir, label=f"fridge_door_{direction}", line=line)
	edge_beam_mm = find_door_edge(positions, values, direction)

	if edge_beam_mm is None:
		raise FridgeDoorNotOpenError(
			f"fridge door opened {direction}: no door edge within {DOOR_EDGE_SEARCH_MM:.0f}mm of x={expected_mm:.1f}"
		)

	edge_mm = edge_beam_mm + shift_mm
	short_mm = expected_mm - edge_mm if direction == "right" else edge_mm - expected_mm
	print_status(
		f"phase=fridge-door direction={direction} edge_x_mm={edge_mm:.1f} expected_x_mm={expected_mm:.1f}"
	)

	if short_mm > DOOR_EDGE_MAX_SHORT_MM:
		raise FridgeDoorNotOpenError(
			f"fridge door opened {direction}: its edge is {short_mm:.1f}mm short of x={expected_mm:.1f}"
		)

	return edge_mm
