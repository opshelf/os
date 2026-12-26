"""Reading the shelf out of laser sweeps: where a Y sweep first meets the shelf, where an X sweep
crosses each slot divider, and the shelf those lines put together.

Every function here is pure: it reads samples in the order they were taken, and each reading at
the position its beam was (the lag-corrected position, or the encoder's when there is none). The
sweeps run from high to low on their axis. A divider's "falling" face is where the surface
falls away under the beam, so the reading increases: the sweep leaves the divider's top for the
shelf floor. Its "rising" face is where the reading drops: the sweep meets the divider. The
thresholds are SHELF_DETECTION's, chosen before
any real trace was taken."""

import math
from collections.abc import Sequence
from statistics import mean, median
from typing import TYPE_CHECKING

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    SHELF_DETECTION,
    DividerLine,
    LaserSweep,
    RefusalCode,
    ShelfCal,
    ShelfDetection,
    ShelfEdgeLine,
    ShelfFit,
    SlotDivider,
)

if TYPE_CHECKING:
    from openshelf_os.laser_calibration.flying import FlyingScanSample


def find_front_edge(
    sweep: LaserSweep, x_mm: float, rules: ShelfDetection = SHELF_DETECTION
) -> ShelfEdgeLine:
    """Where a Y sweep from the open side first meets the shelf: the first change, held for
    `confirm_samples` readings, from what the sweep began on. Off the shelf the laser sees
    nothing in range or something farther (the floor below); the shelf is the first surface
    in range, or `min_step_mm` nearer than the start. The edge is interpolated between the
    readings either side of it, or taken halfway between them when the one before saw
    nothing. No edge (None) when the sweep never changes, which includes one that begins
    already over the shelf."""
    samples = sweep.samples
    count = rules.confirm_samples
    if len(samples) <= count:
        return ShelfEdgeLine(x_mm=x_mm, edge_y_mm=None, surface_mm=None, sweep=sweep)
    start_depths = [s.depth_mm for s in samples[:count] if s.depth_mm is not None]
    start_level = None if samples[0].depth_mm is None or not start_depths else median(start_depths)

    def has_changed(sample: "FlyingScanSample") -> bool:
        """Whether `sample` reads the shelf rather than what the sweep began on."""
        if sample.depth_mm is None:
            return False
        return start_level is None or sample.depth_mm < start_level - rules.min_step_mm

    for index in range(1, len(samples) - count + 1):
        window = samples[index : index + count]
        if not all(has_changed(sample) for sample in window):
            continue
        level = median(sample.depth_mm for sample in window)
        # Halfway from the start to the shelf. A sweep that began on nothing changes from a
        # reading that saw nothing, and _crossing then takes the midpoint, threshold unused.
        threshold = level if start_level is None else (start_level + level) / 2
        edge_mm = _crossing(samples[index - 1], samples[index], threshold)
        surface = [s.depth_mm for s in samples[index:] if s.depth_mm is not None]
        return ShelfEdgeLine(x_mm=x_mm, edge_y_mm=edge_mm, surface_mm=median(surface), sweep=sweep)
    return ShelfEdgeLine(x_mm=x_mm, edge_y_mm=None, surface_mm=None, sweep=sweep)


def find_dividers(
    sweep: LaserSweep, y_mm: float, rules: ShelfDetection = SHELF_DETECTION
) -> DividerLine:
    """The slot dividers an X sweep crossed, in the order it met them.

    The shelf floor is the commonest reading (the median of those in range); the dividers are
    the readings at least `min_step_mm` nearer, and their level the median of those. A reading
    below halfway between the two is on a divider. A run of at least `confirm_samples` such
    readings is one divider, and runs split by a shorter gap (a stray read on its top) are
    joined. The sweep meets each divider by its rising face (the reading drops) and leaves it
    by its falling face (the reading increases). Each face is interpolated at the halfway level
    between the readings either side of it, or taken halfway between them when the reading off
    the divider saw nothing."""
    samples = sweep.samples
    in_range = [s.depth_mm for s in samples if s.depth_mm is not None]
    if not in_range:
        return DividerLine(y_mm=y_mm, floor_mm=None, dividers=[], sweep=sweep)
    floor = median(in_range)
    tops = [depth for depth in in_range if depth < floor - rules.min_step_mm]
    if len(tops) < rules.confirm_samples:
        return DividerLine(y_mm=y_mm, floor_mm=floor, dividers=[], sweep=sweep)
    threshold = (floor + median(tops)) / 2
    on_divider = [s.depth_mm is not None and s.depth_mm < threshold for s in samples]

    dividers = []
    for first, last in _runs(on_divider, rules.confirm_samples):
        before = samples[first - 1] if first > 0 else None
        after = samples[last + 1] if last + 1 < len(samples) else None
        dividers.append(
            SlotDivider(
                rising_mm=None if before is None else _crossing(before, samples[first], threshold),
                falling_mm=None if after is None else _crossing(samples[last], after, threshold),
                width_checked=(
                    before is not None
                    and before.depth_mm is not None
                    and after is not None
                    and after.depth_mm is not None
                ),
            )
        )
    return DividerLine(y_mm=y_mm, floor_mm=floor, dividers=dividers, sweep=sweep)


def fit_shelf(cal: ShelfCal, rules: ShelfDetection = SHELF_DETECTION) -> ShelfFit:
    """The shelf `cal`'s sweep lines put together.

    The front edge is the least-squares line through the edge lines' points (gantry X, edge
    Y); it is the shelf's Y axis, and its angle off the gantry's X is the shelf's rotation.
    The origin is where the first divider meets that edge: the mean of the first falling face
    across the divider lines, taken along the shelf's X (square to the edge) onto it. There is
    one slot fewer than dividers, and the pitch spaces the first and last falling faces
    evenly along the shelf's Y (an X sweep crosses the dividers at the rotation's angle, so
    its spacing is cos(rotation) longer than theirs).

    Refused with SHELF_CALIBRATION_INCOMPLETE unless there are edge lines at two or more X and
    at least one divider line, every edge line found the edge, every divider line found at
    least two dividers and the same number, and each line found the first divider's falling
    face. How far the lines disagree, the skew and the divider widths are reported, not
    refused: the detection is untuned, and the operator judges."""
    edge_lines = [cal.edge_lines[line] for line in sorted(cal.edge_lines)]
    divider_lines = [cal.divider_lines[line] for line in sorted(cal.divider_lines)]
    if not edge_lines or any(line.edge_y_mm is None for line in edge_lines):
        raise CherryPickerRefusal(
            RefusalCode.SHELF_CALIBRATION_INCOMPLETE, "Every shelf edge line must find the edge"
        )
    if len({line.x_mm for line in edge_lines}) < 2:
        raise CherryPickerRefusal(
            RefusalCode.SHELF_CALIBRATION_INCOMPLETE,
            "The shelf's rotation needs edge lines at two or more X",
        )
    counts = {len(line.dividers) for line in divider_lines}
    if not divider_lines or min(counts) < 2 or len(counts) > 1:
        raise CherryPickerRefusal(
            RefusalCode.SHELF_CALIBRATION_INCOMPLETE,
            f"Every divider line must find the same number of dividers, at least two; found {sorted(counts)}",
        )
    falling = [[divider.falling_mm for divider in line.dividers] for line in divider_lines]
    if any(face is None for faces in falling for face in faces):
        raise CherryPickerRefusal(
            RefusalCode.SHELF_CALIBRATION_INCOMPLETE,
            "A divider line ended on a divider; run it past the last divider",
        )

    edge_points = [(line.x_mm, line.edge_y_mm) for line in edge_lines]
    slope, edge_at_mean_x, mean_x = _fit_line(edge_points)
    rotation = math.atan(slope)
    c, s = math.cos(rotation), math.sin(rotation)
    shelf_y = (-c, -s)  # the shelf's +Y in gantry X, Y: the edge, pointing to lower gantry X

    # The first divider, from each divider line's crossing of it, taken onto the edge.
    first = (mean(faces_of_line[0] for faces_of_line in falling), mean(line.y_mm for line in divider_lines))
    along = (first[0] - mean_x) * shelf_y[0] + (first[1] - edge_at_mean_x) * shelf_y[1]
    origin = (mean_x + along * shelf_y[0], edge_at_mean_x + along * shelf_y[1])

    faces = [mean(face_set) for face_set in zip(*falling, strict=True)]
    gaps = len(faces) - 1
    pitch = (faces[0] - faces[-1]) / gaps * c
    # A line that found dividers read the floor beside them, so every line has one.
    floors = [line.floor_mm for line in divider_lines if line.floor_mm is not None]
    widths = [
        divider.width_mm
        for line in divider_lines
        for divider in line.dividers
        if divider.width_checked and divider.width_mm is not None
    ]
    return ShelfFit(
        x_mm=origin[0],
        y_mm=origin[1],
        rotation_deg=math.degrees(rotation),
        rotation=[[c, -s], [s, c]],
        num_slots=gaps,
        pitch_mm=pitch,
        residuals_mm=[(faces[0] - face) * c - index * pitch for index, face in enumerate(faces)],
        floor_mm=mean(floors),
        # Distance square to the fitted edge
        edge_residual_mm=max(abs(y - edge_at_mean_x - slope * (x - mean_x)) * c for x, y in edge_points),
        line_spread_mm=max(max(face_set) - min(face_set) for face_set in zip(*falling, strict=True)),
        divider_skew_deg=_divider_skew_deg(
            [line.y_mm for line in divider_lines], [faces_of_line[0] for faces_of_line in falling], rotation
        ),
        widths_ok=all(
            abs(width - rules.divider_width_mm) <= rules.divider_width_tolerance_mm for width in widths
        ),
    )


def _beam(sample: "FlyingScanSample") -> float:
    """Where the beam was for `sample`'s reading."""
    return sample.position_mm if sample.depth_position_mm is None else sample.depth_position_mm


def _crossing(before: "FlyingScanSample", after: "FlyingScanSample", threshold: float) -> float:
    """Where the readings `before` then `after` cross `threshold`, interpolated between their
    positions; halfway between them when either saw nothing."""
    if before.depth_mm is None or after.depth_mm is None or before.depth_mm == after.depth_mm:
        return (_beam(before) + _beam(after)) / 2
    fraction = (threshold - before.depth_mm) / (after.depth_mm - before.depth_mm)
    fraction = min(1.0, max(0.0, fraction))
    return _beam(before) + (_beam(after) - _beam(before)) * fraction


def _runs(flags: Sequence[bool], min_length: int) -> list[tuple[int, int]]:
    """The first and last index of each run of True in `flags` at least `min_length` long,
    with runs split by fewer than `min_length` False joined."""
    runs: list[list[int]] = []
    for index, flag in enumerate(flags):
        if not flag:
            continue
        if runs and index - runs[-1][1] - 1 < min_length:
            runs[-1][1] = index
        else:
            runs.append([index, index])
    return [(first, last) for first, last in runs if last - first + 1 >= min_length]


def _fit_line(points: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    """The least-squares line through `points` (x, y), as its slope dy/dx, its y at the mean x,
    and the mean x. The points must lie at two or more x."""
    xs, ys = [x for x, _ in points], [y for _, y in points]
    x_mean, y_mean = mean(xs), mean(ys)
    spread = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in points) / spread
    return slope, y_mean, x_mean


def _divider_skew_deg(ys: list[float], xs: list[float], rotation: float) -> float | None:
    """How far, in degrees, the first divider (its falling face at gantry X `xs` on the lines
    at gantry Y `ys`) turns off square to a front edge turned `rotation` radians; None with
    fewer than two distinct Y."""
    if len(set(ys)) < 2:
        return None
    # The divider's own direction is (dx/dy, 1) in gantry X, Y; square to the edge is the
    # shelf's -X, (-sin, cos).
    dx_dy, _, _ = _fit_line(list(zip(ys, xs, strict=True)))
    c, s = math.cos(rotation), math.sin(rotation)
    return math.degrees(math.atan2(dx_dy * c + s, c - dx_dy * s))
