"""Tray width, shelf clearance and tray length per shelf, from lines a calibration run already flew.

No new motion. A side's run records every flown line in `flying_samples.jsonl` next to its
`metadata.json`; the detected cells, the scout's shelf edges and those lines are all in the laser
frame, so nothing here mixes them with stored gripper-frame points.

- Width: the tray face run on the X rows that pass above the divider fins, cross-checked with the
  hole pitch. A span alone reads up to 2.3mm short of the outer width (laser return at the corner).
- Height (clearance): hole pitch to the shelf above, written only when exactly one observed board
  edge lies between the two rows; the top shelf only from two observed board edges.
- Length: the tray face behind the board lip on each hole's vertical line. A seated template tray
  sits `pocket - outer - magnet` behind the lip, so interior = pocket - magnet - end walls - step.
  An unseated tray sits nearer the lip, so it only ever reads a smaller step.

Constants are lb4/lb4a CAD and tray-template facts (`defaults.LB4_*`).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, Field

from openshelf_os.laser_calibration.defaults import (
    LB4_BOARD_GRID_MM,
    LB4_FACE_ROW_MAX_ABOVE_HOLE_MM,
    LB4_FACE_ROW_MIN_ABOVE_HOLE_MM,
    LB4_FACE_WINDOW_MM,
    LB4_LIP_WINDOW_MM,
    LB4_POCKET_DEPTH_MM,
    LB4_SHELF_CLEARANCE_LOSS_MM,
    LB4_SLOT_ALLOWANCE_MM,
    LB4_TRAY_END_WALLS_MM,
    LB4_TRAY_MAGNET_PROUD_MM,
    LB4_TRAY_SIDE_WALLS_MM,
)
from openshelf_os.storage import Dimensions, Shelf, StorageModuleSide

TRAY_DIMENSIONS_FILENAME = "tray_dimensions.json"

# Kiosk sizes are 5mm classes; a value this close to a class edge is listed for the operator.
BIN_EDGE_FLAG_MM = 1.0
# A face run ends at the first off-face sample this far past the last face sample: laser dropouts
# inside a face are shorter, the tray-to-tray gap above the fins is 12.5mm.
FACE_RUN_BRIDGE_MM = 2.0
# A sample is on the tray face when it reads within this of the face depth next to the hole.
FACE_BAND_MM = 4.0
# The face depth is taken this far either side of the hole centre (26mm hole, bevel included).
FACE_REFERENCE_WINDOW_MM = (15.0, 35.0)
FACE_REFERENCE_MIN_SAMPLES = 6
# The walk from the hole centre must reach the face within this distance (half hole + bevel).
HOLE_EDGE_SEARCH_MM = (10.0, 22.0)
# A vertical line belongs to the detected cell whose centre it passes this close to.
VERTICAL_LINE_MATCH_MM = 10.0
WINDOW_MIN_SAMPLES = 4
# Unseated trays read a smaller step; a tray this far under its shelf's median is dropped.
UNSEATED_STEP_MARGIN_MM = 2.0
# Under this step the tray is flush with or proud of the lip: not a template tray, or pulled out.
NON_TEMPLATE_STEP_MM = 0.5
# Pitch needs this many trays; any spacing this far from the median marks a mixed-slot shelf
# (half the 15mm divider pin step).
PITCH_MIN_TRAYS = 3
MIXED_SLOT_MM = 7.5
# Shelf pitches under this are not two boards (the scout's own minimum is 40).
MIN_SHELF_PITCH_MM = 75.0

_X_ROW_LABEL = re.compile(r"^shelf_\d+_offset_\d+$")
_VERTICAL_LINE_LABEL = re.compile(r"^fine_\d+(?:_retry)?_v_")

Axis = Literal["width", "height", "length"]


@dataclass(frozen=True)
class FlownLine:
    label: str
    axis: str
    fixed_mm: float
    # (position, depth) sorted by position; depth 0.0 where the laser returned nothing.
    samples: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class ShelfEdgeObservation:
    y_mm: float
    # Placed by the scan (floor seed, or a shelf run's known edge), not seen by the scout.
    seeded: bool


@dataclass(frozen=True)
class DetectedTray:
    cell_idx: int
    center_x_mm: float
    center_y_mm: float


@dataclass
class ShelfMeasurement:
    """One analysis shelf's readings. Values are None where nothing trustworthy was read."""

    analysis_shelf_idx: int
    hole_y_mm: float
    tray_count: int
    face_span_mm: float | None = None
    span_count: int = 0
    pitch_mm: float | None = None
    width_mm: float | None = None
    height_pitch_mm: float | None = None
    height_mm: float | None = None
    height_source: Literal["measured", "manual", "not_measured"] = "not_measured"
    step_mm: float | None = None
    step_spread_mm: float | None = None
    step_count: int = 0
    raw_length_mm: float | None = None
    length_mm: float | None = None
    flags: list[str] = field(default_factory=list)


class TrayDimensionsRow(BaseModel):
    """What the stage measured and wrote for one grid shelf; listed in the calibration snapshot."""

    side: StorageModuleSide
    shelf_idx: int
    analysis_shelf_idx: int
    tray_count: int
    face_span_mm: float | None = None
    pitch_mm: float | None = None
    width_mm: float | None = None
    height_pitch_mm: float | None = None
    height_mm: float | None = None
    height_source: Literal["measured", "manual", "not_measured"] = "not_measured"
    step_mm: float | None = None
    step_spread_mm: float | None = None
    step_count: int = 0
    outer_depth_mm: float | None = None
    raw_length_mm: float | None = None
    length_mm: float | None = None
    # Axes written into the shelf's cells; the rest keep their stored values.
    applied: list[Axis] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)


def round5(value: float) -> float:
    """Nearest 5mm class, half up (Python's round sends 142.5 down to 140)."""
    return 5.0 * math.floor(value / 5.0 + 0.5)


def floor5(value: float) -> float:
    return 5.0 * math.floor(value / 5.0 + 1e-9)


def snap(value: float, grid_mm: float) -> float:
    return grid_mm * math.floor(value / grid_mm + 0.5)


def bin_edge_distance(value: float) -> float:
    """Distance from a value to the nearest 5mm class edge (x2.5, x7.5)."""
    offset = (value - 2.5) % 5.0
    return min(offset, 5.0 - offset)


def load_flown_lines(path: Path, *, depth_scale: float = 1.0) -> dict[str, FlownLine]:
    """Flown samples per line label. `depth_scale` 10 replays recordings older than schema 12."""
    rows: dict[str, list[tuple[float, float]]] = {}
    heads: dict[str, tuple[str, float]] = {}

    with Path(path).open(encoding="utf-8") as samples_file:
        for raw in samples_file:
            if raw.strip() == "":
                continue
            record = json.loads(raw)
            if record.get("source") != "flown":
                continue
            label = str(record["label"])
            position = record.get("depth_position_mm")
            if position is None:
                position = record.get("position_mm")
            if position is None:
                continue
            depth = record.get("depth_mm")
            heads.setdefault(
                label, (str(record.get("axis")), float(record.get("fixed_mm") or 0.0))
            )
            rows.setdefault(label, []).append(
                (float(position), 0.0 if depth is None else float(depth) * depth_scale)
            )

    return {
        label: FlownLine(
            label=label,
            axis=heads[label][0],
            fixed_mm=heads[label][1],
            samples=tuple(sorted(samples)),
        )
        for label, samples in rows.items()
    }


def read_shelf_edges(metadata: Mapping[str, Any]) -> list[ShelfEdgeObservation]:
    """The run's shelf edges. Runs recorded before the `seeded` key had their floor seed at y_min."""
    bounds = metadata.get("bounds") or {}
    y_min = bounds.get("y_min")
    edges: list[ShelfEdgeObservation] = []

    for edge in metadata.get("shelf_edges") or []:
        y_mm = float(edge["y_mm"])
        seeded = edge.get("seeded")
        if seeded is None:
            seeded = y_min is not None and y_mm == float(y_min)
        edges.append(ShelfEdgeObservation(y_mm=y_mm, seeded=bool(seeded)))

    return sorted(edges, key=lambda edge: edge.y_mm)


# ---------------------------------------------------------------- width


def _face_span(
    samples: tuple[tuple[float, float], ...], center_x: float
) -> float | None:
    near = [
        depth
        for x, depth in samples
        if depth > 0.0
        and FACE_REFERENCE_WINDOW_MM[0]
        <= abs(x - center_x)
        <= FACE_REFERENCE_WINDOW_MM[1]
    ]
    if len(near) < FACE_REFERENCE_MIN_SAMPLES:
        return None
    face = median(near)

    def in_band(depth: float) -> bool:
        return depth > 0.0 and abs(depth - face) <= FACE_BAND_MM

    def outer_edge(direction: int) -> float | None:
        ordered = [
            (x, d)
            for x, d in samples
            if (x - center_x) * direction >= HOLE_EDGE_SEARCH_MM[0]
        ]
        ordered.sort(key=lambda sample: (sample[0] - center_x) * direction)
        start = next(
            (
                i
                for i, (x, d) in enumerate(ordered)
                if abs(x - center_x) <= HOLE_EDGE_SEARCH_MM[1] and in_band(d)
            ),
            None,
        )
        if start is None:
            return None
        last = start
        for i in range(start + 1, len(ordered)):
            if in_band(ordered[i][1]):
                last = i
            elif abs(ordered[i][0] - ordered[last][0]) > FACE_RUN_BRIDGE_MM:
                break
        if last + 1 >= len(ordered):
            # The row ended on the face: the tray's edge was never seen.
            return None
        return (ordered[last][0] + ordered[last + 1][0]) / 2.0

    left = outer_edge(-1)
    right = outer_edge(+1)
    if left is None or right is None:
        return None
    return right - left


def _hole_pitch(trays: list[DetectedTray]) -> tuple[float | None, bool]:
    xs = sorted(tray.center_x_mm for tray in trays)
    if len(xs) < PITCH_MIN_TRAYS:
        return None, False
    spacings = [b - a for a, b in pairwise(xs)]
    pitch = median(spacings)
    mixed = any(abs(spacing - pitch) > MIXED_SLOT_MM for spacing in spacings)
    return pitch, mixed


def _measure_width(
    measurement: ShelfMeasurement, trays: list[DetectedTray], x_rows: list[FlownLine]
) -> None:
    rows = [
        row
        for row in x_rows
        if LB4_FACE_ROW_MIN_ABOVE_HOLE_MM
        < row.fixed_mm - measurement.hole_y_mm
        <= LB4_FACE_ROW_MAX_ABOVE_HOLE_MM
    ]
    spans = [
        span
        for row in rows
        for tray in trays
        if (span := _face_span(row.samples, tray.center_x_mm)) is not None
    ]
    measurement.span_count = len(spans)
    pitch, mixed = _hole_pitch(trays)
    measurement.pitch_mm = None if pitch is None else round(pitch, 2)
    if mixed:
        measurement.flags.append("mixed_slot_pitch")
    if not spans:
        measurement.flags.append("width_no_face_span")
        return

    span = median(spans)
    measurement.face_span_mm = round(span, 2)
    raw_span_width = span - LB4_TRAY_SIDE_WALLS_MM
    span_width = round5(raw_span_width)

    if pitch is None:
        measurement.width_mm = span_width
        measurement.flags.append("width_span_only")
        if bin_edge_distance(raw_span_width) < BIN_EDGE_FLAG_MM:
            measurement.flags.append("width_near_class_edge")
        return

    pitch_width = round5(pitch - LB4_SLOT_ALLOWANCE_MM)
    if span_width == pitch_width:
        measurement.width_mm = pitch_width
    elif span_width == pitch_width - 5.0:
        # The span reads short at the tray corners, so one class under the slot is the slot class.
        measurement.width_mm = pitch_width
        measurement.flags.append("width_span_one_class_under_pitch")
    else:
        measurement.width_mm = span_width
        measurement.flags.append("width_pitch_span_disagree")


# ---------------------------------------------------------------- height


def _height_from_pitch(pitch: float) -> float | None:
    if pitch < MIN_SHELF_PITCH_MM:
        return None
    # Off the 50mm board grid by more than a quarter step: snap would hide an error that big.
    if snap(pitch, LB4_BOARD_GRID_MM) != snap(pitch, LB4_BOARD_GRID_MM / 2.0):
        return None
    return floor5(snap(pitch, LB4_BOARD_GRID_MM) - LB4_SHELF_CLEARANCE_LOSS_MM)


def _edge_under_shelf(edge_y_mm: float, hole_y_mm: float) -> bool:
    """Whether an edge can be the board under a row of holes. The recordings put it 40-46 mm
    below the holes (69 pairs); an empty board's edge sits a full shelf pitch lower."""
    return hole_y_mm - edge_y_mm < MIN_SHELF_PITCH_MM


def _measure_heights(
    measurements: list[ShelfMeasurement], edges: list[ShelfEdgeObservation]
) -> None:
    observed = [edge.y_mm for edge in edges if edge.seeded is False]
    ordered = sorted(measurements, key=lambda shelf: shelf.hole_y_mm)

    for below, above in pairwise(ordered):
        between = [y for y in observed if below.hole_y_mm < y <= above.hole_y_mm]
        pitch = above.hole_y_mm - below.hole_y_mm
        below.height_pitch_mm = round(pitch, 2)
        if len(between) != 1:
            # A board between the two rows without detected cells (or a missed one) makes the
            # pitch span several shelves: lb4-2 8ca20b0b would have written 635 over 235.
            below.flags.append(f"height_board_edges_between={len(between)}")
            continue
        if not _edge_under_shelf(between[0], above.hole_y_mm):
            # The one edge seen belongs to an empty board between the rows (the upper row's own
            # edge was missed): the pitch spans two shelves.
            below.flags.append("height_edge_not_under_shelf")
            continue
        height = _height_from_pitch(pitch)
        if height is None:
            below.flags.append("height_pitch_off_grid")
            continue
        below.height_mm = height
        below.height_source = "measured"

    if not ordered:
        return
    top = ordered[-1]
    floor_y = ordered[-2].hole_y_mm if len(ordered) > 1 else -math.inf
    own = [y for y in observed if floor_y < y <= top.hole_y_mm]
    higher = [y for y in observed if y > top.hole_y_mm]
    top.height_source = "manual"
    if len(own) != 1 or not higher:
        top.flags.append("height_top_board_above_not_seen")
        return
    if not _edge_under_shelf(own[0], top.hole_y_mm):
        top.flags.append("height_edge_not_under_shelf")
        return
    pitch = higher[0] - own[0]
    if pitch < MIN_SHELF_PITCH_MM:
        top.flags.append("height_top_edge_too_close")
        return
    height = _height_from_pitch(pitch)
    if height is None:
        top.flags.append("height_pitch_off_grid")
        return
    top.height_pitch_mm = round(pitch, 2)
    top.height_mm = height
    top.height_source = "measured"


# ---------------------------------------------------------------- length


def _window_median(
    samples: Iterable[tuple[float, float]], center: float, window: tuple[float, float]
) -> float | None:
    values = [
        depth
        for y, depth in samples
        if depth > 0.0 and center + window[0] <= y <= center + window[1]
    ]
    if len(values) < WINDOW_MIN_SAMPLES:
        return None
    return median(values)


def tray_step(line: FlownLine, hole_center_y: float) -> float | None:
    """Tray face depth minus board lip depth on one vertical line, or None when a window is short."""
    face = _window_median(line.samples, hole_center_y, LB4_FACE_WINDOW_MM)
    lip = _window_median(line.samples, hole_center_y, LB4_LIP_WINDOW_MM)
    if face is None or lip is None:
        return None
    return face - lip


def _vertical_line_for(tray: DetectedTray, lines: list[FlownLine]) -> FlownLine | None:
    # Every shelf's holes share x positions, so the line must also cover this hole's windows.
    low = tray.center_y_mm + LB4_LIP_WINDOW_MM[0]
    high = tray.center_y_mm + LB4_FACE_WINDOW_MM[1]
    near = [
        line
        for line in lines
        if abs(line.fixed_mm - tray.center_x_mm) <= VERTICAL_LINE_MATCH_MM
        and line.samples
        and line.samples[0][0] <= high
        and line.samples[-1][0] >= low
    ]
    if not near:
        return None
    # A retry flies only when the first pass found nothing, so a cell found has one line near it;
    # if both exist the later (retry) is the one that found the cell.
    return min(
        near,
        key=lambda line: (
            abs(line.fixed_mm - tray.center_x_mm),
            "_retry" not in line.label,
        ),
    )


def shelf_step(steps: list[float]) -> tuple[float | None, list[str]]:
    """One step for a shelf from its trays' steps, using that unseating only reduces a step."""
    if not steps:
        return None, ["length_no_tray_read"]
    if len(steps) == 1:
        return steps[0], ["length_single_tray_unverified"]
    if len(steps) == 2:
        if abs(steps[0] - steps[1]) > UNSEATED_STEP_MARGIN_MM:
            return None, ["length_two_trays_disagree"]
        return (steps[0] + steps[1]) / 2.0, []
    center = median(steps)
    kept = [step for step in steps if step >= center - UNSEATED_STEP_MARGIN_MM]
    flags = (
        [f"length_unseated_trays_dropped={len(steps) - len(kept)}"]
        if len(kept) < len(steps)
        else []
    )
    return median(kept), flags


def _measure_length(
    measurement: ShelfMeasurement,
    trays: list[DetectedTray],
    vertical_lines: list[FlownLine],
) -> None:
    steps: list[float] = []
    for tray in trays:
        line = _vertical_line_for(tray, vertical_lines)
        step = None if line is None else tray_step(line, tray.center_y_mm)
        if step is not None:
            steps.append(step)
    unread = len(trays) - len(steps)
    if unread:
        measurement.flags.append(f"length_trays_unread={unread}")
    step, flags = shelf_step(steps)
    measurement.flags.extend(flags)
    measurement.step_count = len(steps)
    if steps:
        measurement.step_spread_mm = round(max(steps) - min(steps), 2)
    if step is None:
        return
    measurement.step_mm = round(step, 2)
    if step < NON_TEMPLATE_STEP_MM:
        # Flush or proud: an OSCAR 159 tray, a non-template print, or a tray pulled out. The
        # template walls do not apply, so neither length nor width is written.
        measurement.flags.append("non_template_tray")
        measurement.width_mm = None
        return
    raw = LB4_POCKET_DEPTH_MM - LB4_TRAY_MAGNET_PROUD_MM - LB4_TRAY_END_WALLS_MM - step
    measurement.raw_length_mm = round(raw, 2)
    measurement.length_mm = round5(raw)
    if bin_edge_distance(raw) < BIN_EDGE_FLAG_MM:
        measurement.flags.append("length_near_class_edge")


# ---------------------------------------------------------------- side


def measure_side(
    analysis: Any,
    lines: Mapping[str, FlownLine],
    edges: list[ShelfEdgeObservation],
    *,
    measure_height: bool,
) -> list[ShelfMeasurement]:
    """Measure every detected shelf of one side's analysis (`ScanAnalysisResult`)."""
    x_rows = [
        line
        for line in lines.values()
        if line.axis == "x" and _X_ROW_LABEL.match(line.label)
    ]
    vertical = [
        line
        for line in lines.values()
        if line.axis == "y" and _VERTICAL_LINE_LABEL.match(line.label)
    ]
    measurements: list[ShelfMeasurement] = []

    for shelf in analysis.shelves:
        trays = [
            DetectedTray(
                cell_idx=int(cell.cell_idx),
                center_x_mm=float(cell.center_x_mm),
                center_y_mm=float(cell.center_y_mm),
            )
            for cell in shelf.cells
        ]
        if not trays:
            continue
        measurement = ShelfMeasurement(
            analysis_shelf_idx=int(shelf.shelf_idx),
            hole_y_mm=median(tray.center_y_mm for tray in trays),
            tray_count=len(trays),
        )
        _measure_width(measurement, trays, x_rows)
        _measure_length(measurement, trays, vertical)
        measurements.append(measurement)

    if measure_height:
        _measure_heights(measurements, edges)

    return measurements


def measure_side_from_run(
    analysis: Any, *, measure_height: bool, depth_scale: float = 1.0
) -> list[ShelfMeasurement]:
    """`measure_side` on the files the run wrote next to `analysis.metadata_path`."""
    from openshelf_os.laser_calibration.flying import FLYING_SAMPLES_FILENAME

    run_dir = Path(analysis.metadata_path).parent
    metadata = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
    samples_path = run_dir / FLYING_SAMPLES_FILENAME
    lines = (
        load_flown_lines(samples_path, depth_scale=depth_scale)
        if samples_path.exists()
        else {}
    )
    return measure_side(
        analysis, lines, read_shelf_edges(metadata), measure_height=measure_height
    )


def _is_uncalibrated(cell: Any) -> bool:
    point = cell.calibration_point
    return point is None or (
        float(point.x) == 0.0 and float(point.y) == 0.0 and float(point.z_offset) == 0.0
    )


def apply_measurements(
    *,
    side: StorageModuleSide,
    shelves: list[Shelf],
    measurements: list[ShelfMeasurement],
    shelf_map: Mapping[int, int],
    write_width_height: bool,
    write_length: bool,
) -> list[TrayDimensionsRow]:
    """Write measured axes into every calibrated cell of each mapped grid shelf; return the rows.

    `shelf_map` is analysis shelf -> grid shelf. Axes not measured (or switched off) keep each
    cell's stored value, so a cell stays hidden in the kiosk while any axis is still 0.
    """
    by_idx = {int(shelf.shelf_idx): shelf for shelf in shelves}
    rows: list[TrayDimensionsRow] = []

    for measurement in measurements:
        grid_idx = shelf_map.get(measurement.analysis_shelf_idx)
        flags = list(measurement.flags)
        applied: list[Axis] = []
        shelf = None if grid_idx is None else by_idx.get(int(grid_idx))
        if shelf is None:
            flags.append("no_grid_shelf")
        else:
            values: dict[Axis, float | None] = {
                "width": measurement.width_mm if write_width_height else None,
                "height": measurement.height_mm if write_width_height else None,
                "length": measurement.length_mm if write_length else None,
            }
            if write_length is False and measurement.length_mm is not None:
                flags.append("length_report_only")
            cells = [cell for cell in shelf.cells if not _is_uncalibrated(cell)]
            for axis, value in values.items():
                if value is not None and cells:
                    applied.append(axis)
            for cell in cells:
                current = cell.dimensions
                cell.dimensions = Dimensions(
                    length=values["length"]
                    if values["length"] is not None
                    else current.length,
                    width=values["width"]
                    if values["width"] is not None
                    else current.width,
                    height=values["height"]
                    if values["height"] is not None
                    else current.height,
                )
        outer = (
            None
            if measurement.step_mm is None
            else LB4_POCKET_DEPTH_MM - LB4_TRAY_MAGNET_PROUD_MM - measurement.step_mm
        )
        rows.append(
            TrayDimensionsRow(
                side=side,
                shelf_idx=-1 if grid_idx is None else int(grid_idx),
                analysis_shelf_idx=measurement.analysis_shelf_idx,
                tray_count=measurement.tray_count,
                face_span_mm=measurement.face_span_mm,
                pitch_mm=measurement.pitch_mm,
                width_mm=measurement.width_mm,
                height_pitch_mm=measurement.height_pitch_mm,
                height_mm=measurement.height_mm,
                height_source=measurement.height_source,
                step_mm=measurement.step_mm,
                step_spread_mm=measurement.step_spread_mm,
                step_count=measurement.step_count,
                outer_depth_mm=None if outer is None else round(outer, 2),
                raw_length_mm=measurement.raw_length_mm,
                length_mm=measurement.length_mm,
                applied=applied,
                flags=flags,
            )
        )

    return rows


def analysis_to_grid_shelves(
    key_map: Mapping[tuple[int, int], tuple[int, int]],
) -> dict[int, int]:
    """Analysis shelf -> grid shelf from a match's cell key map; a shelf split across two is dropped."""
    targets: dict[int, set[int]] = {}
    for (analysis_shelf, _), (grid_shelf, _) in key_map.items():
        targets.setdefault(int(analysis_shelf), set()).add(int(grid_shelf))
    return {
        shelf: next(iter(grid)) for shelf, grid in targets.items() if len(grid) == 1
    }


def write_rows(run_dir: Path, rows: list[TrayDimensionsRow]) -> Path:
    path = Path(run_dir) / TRAY_DIMENSIONS_FILENAME
    path.write_text(
        json.dumps([row.model_dump(mode="json") for row in rows], indent=2),
        encoding="utf-8",
    )
    return path
