"""Plan a full-side apply: the grid follows the scan through each side's stored constants.

Each side has two constants: the laser-to-gripper xy correction and the depth constant
(z_offset = tray-face distance + constant, gain 1). They are machine properties: learned once
from a grid that works, stored with the tool geometry they were learned at, and from then on
applied to every scan. No cell is a reference: hand-set cells are ordinary cells, and the
layout may change freely between runs. The grid consensus `median(stored - detection)` only
teaches an unlearned side and measures how far the grid moved.

`plan_side_apply` computes everything one side's apply writes and changes nothing. After a
scan it refuses only a side with no openings or no tray face at all; everything else is
degraded per cell and reported.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, Field

from openshelf_os.config.laser_scan import (
    LaserScanTaughtGeometryConfig,
    LaserScanXYOffsetConfig,
    LaserScanZOffsetModelConfig,
)
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellStatus,
    Dimensions,
    Shelf,
    StorageGrid,
    StorageModuleSide,
)

from .core import (
    get_laser_scan_pose_stage_mm,
    get_laser_scan_pose_z_delta_from_place_mm,
    require_laser_offsets,
    shelf_intercepts_at_stage,
    validate_finite_value,
    z_offset_at_stage,
    z_offset_model_intercept_at_stage,
)
from .defaults import (
    CHANGE_REPORT_DEPTH_OUTLIER_MM,
    CHANGE_REPORT_MOVER_MM,
    GRID_MATCH_CELL_WINDOW_MM,
    GRID_MATCH_SHELF_WINDOW_MM,
    LAYOUT_SAME_MAX_DISTURBED_CELLS,
    LAYOUT_SAME_MAX_MOVE_MM,
    TAUGHT_GEOMETRY_TOLERANCE_MM,
    TAUGHT_ROTATION_TOLERANCE_DEG,
    Z_OFFSET_MODEL_PARAM_TOLERANCE_MM,
)
from .reference_offsets import (
    CONSENSUS_MIN_SAMPLES,
    ConsensusOffset,
    _load_candidates,
    _match_detected_cell,
    _require_configured_offset,
    derive_consensus_offset,
)
from .scan import ScanDetectedCell
from .staged_scan import (
    Z_DELTA_MAX_ABS_MM,
    collect_detected_cells,
    disable_unreachable_cells,
    wall_depth_z_offset_mm,
    wall_depths_by_cell,
    z_delta_bound_offset_mm,
)

CellKey = tuple[int, int]

# A recorded constant is the live one when they are the same number through a JSON round trip.
_TAUGHT_CONSTANT_TOLERANCE = 1e-6


@dataclass(frozen=True)
class SideToolGeometry:
    """The live tool geometry one side's taught constants are judged against."""

    rotation_deg: float
    laser_offset_x_mm: float
    laser_offset_y_mm: float
    scan_pose_stage_mm: float
    scan_pose_z_delta_from_place_mm: float
    stage_extension_mm: float
    z_place_mm: float
    # Largest z_offset both pick and place can reach, and the x travel limit; None when unknown.
    z_offset_max_mm: float | None = None
    x_axis_limit_mm: float | None = None


@dataclass(frozen=True)
class TaughtStatus:
    """Whether each of a side's constants is taught, and which pinned geometry moved since.

    A marker whose recorded constant is not the live value (an older build rewrote it) is
    plain untaught and names no pin. A taught constant stays taught whatever pins moved:
    `resolve_side_constants` carries it to the live geometry.
    """

    xy_taught: bool
    z_taught: bool
    xy_changed_pins: tuple[str, ...] = ()
    z_changed_pins: tuple[str, ...] = ()

    @property
    def changed_pins(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.xy_changed_pins, *self.z_changed_pins)))


@dataclass(frozen=True)
class ExternalZSource:
    """Depth measured outside the plan (grip-edge mode), in the shape the z model resolver returns.

    `intercept_mm` and `shelf_intercepts` (grab y, intercept) are at the live stage;
    `cell_z_offsets` are per-cell z values in analysis keys that replace the model's.
    `model` is what the side's z model becomes; it is stored without a taught marker.
    """

    intercept_mm: float
    wall_depth_gain: float
    slope_per_mm: float = 0.0
    shelf_intercepts: tuple[tuple[float, float], ...] = ()
    cell_z_offsets: Mapping[CellKey, float] = field(default_factory=dict)
    model: LaserScanZOffsetModelConfig | None = None


@dataclass(frozen=True)
class SideGridMatch:
    """One side's detections paired with its stored cells by position. Keys are (shelf, cell)."""

    # grid shelf_idx -> analysis shelf_idx
    shelf_pairs: dict[int, int]
    # grid key -> the detection found at that cell
    matched: dict[CellKey, ScanDetectedCell]
    # assigned grid key -> a detection no stored cell claimed
    new_cells: dict[CellKey, ScanDetectedCell]
    new_shelves: tuple[int, ...]
    # calibrated stored cells and shelves the scan did not find
    missing_cells: tuple[CellKey, ...]
    missing_shelves: tuple[int, ...]
    # analysis key -> grid key, for wall depths and per-cell z
    key_map: dict[CellKey, CellKey]


@dataclass(frozen=True)
class SideConstants:
    """The constants a side applies now: stored ones carried to the live geometry, or configured."""

    taught: TaughtStatus
    correction_x_mm: float
    correction_y_mm: float
    z_model: LaserScanZOffsetModelConfig | None


@dataclass(frozen=True)
class SideFrame:
    """The mode a side's run takes and the xy correction it applies."""

    mode: Literal["follow", "teach"]
    taught: TaughtStatus
    correction_x_mm: float
    correction_y_mm: float
    # "stored": the taught constant; "manual": learned from the hand-set reference cells;
    # "consensus": learned from the grid in service.
    xy_method: Literal["stored", "manual", "consensus"]
    # median(stored - detection) over the grid in service, or None with too few cells to judge
    consensus: ConsensusOffset | None
    # the constants as carried to the live geometry, before this run teaches anything
    constants: SideConstants


class ShelfDepthChange(BaseModel):
    shelf_idx: int
    median_mm: float
    cell_count: int


class ClampedCell(BaseModel):
    """A cell whose depth lies past the z travel: stored at the limit and kept in service.

    The shortfall is measured against the side's depth constant, which aims past the grip
    edge: lb4a-9 cells 2.9mm short of a pre-ship constant gripped at the limit.
    """

    shelf_idx: int
    cell_idx: int
    shortfall_mm: float


class NewCell(BaseModel):
    shelf_idx: int
    cell_idx: int
    x_mm: float
    y_mm: float


class CellRef(BaseModel):
    shelf_idx: int
    cell_idx: int


class DepthOutlier(BaseModel):
    """A matched cell whose depth change stands apart from its shelf's median."""

    shelf_idx: int
    cell_idx: int
    change_mm: float
    shelf_median_mm: float


class MovedCell(BaseModel):
    """A matched cell away from the side-wide shift: where the scan puts it, less that shift."""

    shelf_idx: int
    cell_idx: int
    dx_mm: float
    dy_mm: float


class SideChangeReport(BaseModel):
    """What one side's apply did, in numbers and grid indices. Informational: nothing waits on it."""

    side: StorageModuleSide
    mode: Literal["follow", "teach"]
    xy_method: Literal["stored", "manual", "consensus"]
    # "taught": the stored constant; "manual": learned from the hand-set reference cells;
    # "median": learned from the grid now; "configured": the unlearned model as it is;
    # "external": grip edge.
    z_source: Literal["taught", "manual", "median", "configured", "external"]
    correction_x_mm: float
    correction_y_mm: float
    z_intercept_mm: float
    wall_depth_gain: float
    z_offset_max_mm: float | None = None
    # cells the side holds after the apply, and how many of them were found again
    cell_count: int
    matched_count: int
    consensus_offset_x_mm: float | None = None
    consensus_offset_y_mm: float | None = None
    consensus_sample_count: int = 0
    consensus_consistent: bool = False
    # correction in use - consensus: how far the grid moved as a whole
    common_shift_x_mm: float | None = None
    common_shift_y_mm: float | None = None
    shelf_depth_changes: list[ShelfDepthChange] = Field(default_factory=list)
    depth_outliers: list[DepthOutlier] = Field(default_factory=list)
    clamped_cells: list[ClampedCell] = Field(default_factory=list)
    new_cells: list[NewCell] = Field(default_factory=list)
    new_shelves: list[int] = Field(default_factory=list)
    # cells the scan did not find: removed, or kept where they are because an item is stored there
    removed_cells: list[CellRef] = Field(default_factory=list)
    # not found but kept: an item (same layout only) or a bin's home is there
    kept_cells: list[CellRef] = Field(default_factory=list)
    removed_shelves: list[int] = Field(default_factory=list)
    # openings with no tray face reading of their own, given their shelf's median face
    estimated_depth_cells: list[CellRef] = Field(default_factory=list)
    movers: list[MovedCell] = Field(default_factory=list)
    unreachable_cells: list[CellRef] = Field(default_factory=list)
    changed_pins: list[str] = Field(default_factory=list)
    # True when the scan disturbed more than LAYOUT_SAME_MAX_DISTURBED_CELLS cells: every cell
    # is unsized, occupancy is reset and the server clears the side's item locations and bins.
    layout_changed: bool = False
    # matched cells that moved more than LAYOUT_SAME_MAX_MOVE_MM
    layout_moved_cells: list[CellRef] = Field(default_factory=list)
    # set by the server: item locations it cleared on a changed layout
    cleared_item_location_count: int = 0
    # set by the server: multi-item bins homed on the side it removed on a changed layout
    cleared_bin_count: int = 0


@dataclass(frozen=True)
class SideApplyPlan:
    """Everything one side's apply writes. Committing it is the caller's step."""

    side: StorageModuleSide
    mode: Literal["follow", "teach"]
    # The side's whole shelf list, all fresh objects.
    shelves: list[Shelf]
    xy_correction: LaserScanXYOffsetConfig
    z_model: LaserScanZOffsetModelConfig | None
    # False when the stored constants are returned as they are.
    config_changed: bool
    report: SideChangeReport
    match: SideGridMatch
    frame: SideFrame


def _side_prefix(side: StorageModuleSide) -> str:
    return "front" if side == StorageModuleSide.FRONT else "back"


def _tool_parameter(tool_parameters: Any, name: str) -> float:
    value = (
        tool_parameters.get(name)
        if isinstance(tool_parameters, Mapping)
        else getattr(tool_parameters, name, None)
    )

    if value is None:
        raise ValueError(
            f"robot.tool.parameters.{name} is required for laser calibration"
        )

    return validate_finite_value(value, f"robot.tool.parameters.{name}")


def resolve_side_tool_geometry(
    *,
    scan_config: Any,
    side: StorageModuleSide,
    tool_parameters: Any,
    z_axis_limit_mm: float | None = None,
    x_axis_limit_mm: float | None = None,
) -> SideToolGeometry:
    """One side's live geometry from the scan config and the tool parameters (mapping or object).

    The largest reachable z_offset is the z travel less the longer of the pick and place
    extensions: a cell must be reachable by both, and the motor clamps silently past it.
    """
    side_name = "FRONT" if side == StorageModuleSide.FRONT else "BACK"
    laser_offset_x_mm, laser_offset_y_mm = require_laser_offsets(scan_config)
    z_place_mm = _tool_parameter(tool_parameters, "Z_EXTENSION_PLACE")

    return SideToolGeometry(
        rotation_deg=_tool_parameter(tool_parameters, f"ROTATION_{side_name}"),
        laser_offset_x_mm=laser_offset_x_mm,
        laser_offset_y_mm=laser_offset_y_mm,
        scan_pose_stage_mm=get_laser_scan_pose_stage_mm(scan_config),
        scan_pose_z_delta_from_place_mm=get_laser_scan_pose_z_delta_from_place_mm(
            scan_config
        ),
        stage_extension_mm=_tool_parameter(
            tool_parameters, f"STAGE_EXTENSION_SHELF_{side_name}"
        ),
        z_place_mm=z_place_mm,
        z_offset_max_mm=(
            None
            if z_axis_limit_mm is None
            else float(z_axis_limit_mm)
            - max(_tool_parameter(tool_parameters, "Z_EXTENSION_PICK"), z_place_mm)
        ),
        x_axis_limit_mm=None if x_axis_limit_mm is None else float(x_axis_limit_mm),
    )


def _changed_pins(
    marker: LaserScanTaughtGeometryConfig, geometry: SideToolGeometry
) -> tuple[str, ...]:
    # The stage extension is not judged: drift there is carried into the depth constant.
    pins = (
        (
            "rotation",
            marker.reference_rotation_deg,
            geometry.rotation_deg,
            TAUGHT_ROTATION_TOLERANCE_DEG,
        ),
        (
            "laser_offset_x",
            marker.reference_laser_offset_x_mm,
            geometry.laser_offset_x_mm,
            TAUGHT_GEOMETRY_TOLERANCE_MM,
        ),
        (
            "laser_offset_y",
            marker.reference_laser_offset_y_mm,
            geometry.laser_offset_y_mm,
            TAUGHT_GEOMETRY_TOLERANCE_MM,
        ),
        (
            "scan_pose_stage",
            marker.reference_scan_pose_stage_mm,
            geometry.scan_pose_stage_mm,
            TAUGHT_GEOMETRY_TOLERANCE_MM,
        ),
        (
            "scan_pose_z_delta",
            marker.reference_scan_pose_z_delta_from_place_mm,
            geometry.scan_pose_z_delta_from_place_mm,
            TAUGHT_GEOMETRY_TOLERANCE_MM,
        ),
        (
            "z_place",
            marker.reference_z_place_mm,
            geometry.z_place_mm,
            Z_OFFSET_MODEL_PARAM_TOLERANCE_MM,
        ),
    )

    return tuple(
        name
        for name, pinned, live, tolerance in pins
        if abs(float(pinned) - float(live)) > tolerance
    )


def _marker_pins(
    marker: LaserScanTaughtGeometryConfig | None,
    constants: tuple[tuple[float | None, float], ...],
    geometry: SideToolGeometry,
) -> tuple[str, ...] | None:
    """Pins that moved under a marker still blessing the live constants; None when it does not."""
    if marker is None or any(
        recorded is None
        or abs(float(recorded) - float(live)) > _TAUGHT_CONSTANT_TOLERANCE
        for recorded, live in constants
    ):
        return None

    return _changed_pins(marker, geometry)


def check_side_taught(
    *, scan_config: Any, side: StorageModuleSide, geometry: SideToolGeometry
) -> TaughtStatus:
    """Whether the side's xy correction and z model are taught, and the pins that moved since."""
    prefix = _side_prefix(side)
    correction = getattr(scan_config, f"{prefix}_gripper_xy_correction_mm", None)
    model = getattr(scan_config, f"{prefix}_wall_depth_to_gripper_z_model", None)
    xy_marker = getattr(correction, "taught", None)
    z_marker = getattr(model, "taught", None)
    xy_pins = (
        None
        if xy_marker is None
        else _marker_pins(
            xy_marker,
            (
                (xy_marker.constant_x_mm, correction.x_mm),
                (xy_marker.constant_y_mm, correction.y_mm),
            ),
            geometry,
        )
    )
    z_pins = (
        None
        if z_marker is None
        else _marker_pins(
            z_marker, ((z_marker.constant_intercept_mm, model.intercept_mm),), geometry
        )
    )

    return TaughtStatus(
        xy_taught=xy_pins is not None,
        z_taught=z_pins is not None,
        xy_changed_pins=xy_pins or (),
        z_changed_pins=z_pins or (),
    )


def is_placeholder(cell: Cell) -> bool:
    # A cell added in the layout editor carries a point at the origin until it is calibrated.
    point = cell.calibration_point

    return point is None or (
        float(point.x) == 0.0 and float(point.y) == 0.0 and float(point.z_offset) == 0.0
    )


def match_detections_to_grid(
    *,
    existing_shelves: list[Shelf],
    analysis: Any,
    frame_offset_x_mm: float,
    frame_offset_y_mm: float,
) -> SideGridMatch:
    """Pair one side's detections with its stored shelves and cells by position, never by index.

    A stored point is expected at `point - frame offset` in the scan, where the frame offset
    is the one side-wide shift between the grid and this scan. Shelves pair by nearest mean y
    within GRID_MATCH_SHELF_WINDOW_MM, one to one; inside a pair each cell takes the nearest
    unused detection within GRID_MATCH_CELL_WINDOW_MM in 2D. Placeholder cells never match.
    A detection no cell claimed gets the next free cell index on its shelf, a detected row
    with no shelf the next free shelf index. Nothing is renumbered and the input is not changed.
    """
    stored_y: dict[int, float] = {}

    for shelf in existing_shelves:
        ys = [
            float(cell.calibration_point.y) - frame_offset_y_mm
            for cell in shelf.cells
            if not is_placeholder(cell)
        ]

        if ys:
            stored_y[int(shelf.shelf_idx)] = sum(ys) / len(ys)

    detected_shelves = {
        int(shelf.shelf_idx): shelf
        for shelf in analysis.shelves
        if len(shelf.cells) > 0
    }
    detected_y = {
        shelf_idx: sum(float(cell.tool_y_mm) for cell in shelf.cells) / len(shelf.cells)
        for shelf_idx, shelf in detected_shelves.items()
    }
    shelf_pairs: dict[int, int] = {}
    paired_detected: set[int] = set()

    for distance_mm, grid_idx, detected_idx in sorted(
        (abs(grid_y - scan_y), grid_idx, detected_idx)
        for grid_idx, grid_y in stored_y.items()
        for detected_idx, scan_y in detected_y.items()
    ):
        if distance_mm > GRID_MATCH_SHELF_WINDOW_MM:
            break

        if grid_idx in shelf_pairs or detected_idx in paired_detected:
            continue

        shelf_pairs[grid_idx] = detected_idx
        paired_detected.add(detected_idx)

    matched: dict[CellKey, ScanDetectedCell] = {}
    new_cells: dict[CellKey, ScanDetectedCell] = {}
    missing_cells: list[CellKey] = []
    missing_shelves: list[int] = []
    key_map: dict[CellKey, CellKey] = {}

    for shelf in existing_shelves:
        grid_idx = int(shelf.shelf_idx)
        calibrated = [cell for cell in shelf.cells if not is_placeholder(cell)]

        if grid_idx not in shelf_pairs:
            if calibrated:
                missing_shelves.append(grid_idx)
                missing_cells.extend(
                    (grid_idx, int(cell.cell_idx)) for cell in calibrated
                )
            continue

        detections = detected_shelves[shelf_pairs[grid_idx]].cells
        used_cells: set[int] = set()
        used_detections: set[int] = set()

        for distance_mm, cell_position, detection_position in sorted(
            (
                math.hypot(
                    float(detection.tool_x_mm)
                    - (float(cell.calibration_point.x) - frame_offset_x_mm),
                    float(detection.tool_y_mm)
                    - (float(cell.calibration_point.y) - frame_offset_y_mm),
                ),
                cell_position,
                detection_position,
            )
            for cell_position, cell in enumerate(calibrated)
            for detection_position, detection in enumerate(detections)
        ):
            if distance_mm > GRID_MATCH_CELL_WINDOW_MM:
                break

            if cell_position in used_cells or detection_position in used_detections:
                continue

            used_cells.add(cell_position)
            used_detections.add(detection_position)
            matched[(grid_idx, int(calibrated[cell_position].cell_idx))] = detections[
                detection_position
            ]

        missing_cells.extend(
            (grid_idx, int(cell.cell_idx))
            for cell_position, cell in enumerate(calibrated)
            if cell_position not in used_cells
        )
        next_cell_idx = (
            max((int(cell.cell_idx) for cell in shelf.cells), default=-1) + 1
        )

        for detection_position, detection in sorted(
            enumerate(detections), key=lambda pair: float(pair[1].tool_x_mm)
        ):
            if detection_position in used_detections:
                continue

            new_cells[(grid_idx, next_cell_idx)] = detection
            next_cell_idx += 1

    next_shelf_idx = (
        max((int(shelf.shelf_idx) for shelf in existing_shelves), default=-1) + 1
    )
    new_shelves: list[int] = []

    for detected_idx in sorted(
        (idx for idx in detected_shelves if idx not in paired_detected),
        key=detected_y.__getitem__,
    ):
        for cell_idx, detection in enumerate(
            sorted(
                detected_shelves[detected_idx].cells,
                key=lambda cell: float(cell.tool_x_mm),
            )
        ):
            new_cells[(next_shelf_idx, cell_idx)] = detection

        new_shelves.append(next_shelf_idx)
        next_shelf_idx += 1

    for grid_key, detection in (*matched.items(), *new_cells.items()):
        key_map[(int(detection.shelf_idx), int(detection.cell_idx))] = grid_key

    return SideGridMatch(
        shelf_pairs=shelf_pairs,
        matched=matched,
        new_cells=new_cells,
        new_shelves=tuple(new_shelves),
        missing_cells=tuple(missing_cells),
        missing_shelves=tuple(missing_shelves),
        key_map=key_map,
    )


def resolve_side_constants(
    *, scan_config: Any, side: StorageModuleSide, geometry: SideToolGeometry
) -> SideConstants:
    """The side's constants carried to the live geometry; untaught ones as configured.

    A taught xy correction absorbs a laser offset change exactly: detections are tool x =
    laser x + offset x and tool y = laser y - offset y, so the stored pose of an opening stays
    put. A taught depth constant absorbs a scan-pose stage change: the laser rides the stage,
    so a deeper scan pose reads every face that much nearer. Other moved pins (rotation, z
    place, scan-pose z) are reported and the constant is applied as it is.
    """
    prefix = _side_prefix(side)
    taught = check_side_taught(scan_config=scan_config, side=side, geometry=geometry)
    correction_x_mm, correction_y_mm = _require_configured_offset(
        scan_config=scan_config, side=side
    )
    z_model = getattr(scan_config, f"{prefix}_wall_depth_to_gripper_z_model", None)

    if taught.xy_taught:
        marker = getattr(scan_config, f"{prefix}_gripper_xy_correction_mm").taught

        if "laser_offset_x" in taught.xy_changed_pins:
            correction_x_mm -= geometry.laser_offset_x_mm - float(
                marker.reference_laser_offset_x_mm
            )

        if "laser_offset_y" in taught.xy_changed_pins:
            correction_y_mm += geometry.laser_offset_y_mm - float(
                marker.reference_laser_offset_y_mm
            )

    if taught.z_taught and "scan_pose_stage" in taught.z_changed_pins:
        z_model = z_model.model_copy(
            deep=True,
            update={
                "intercept_mm": float(z_model.intercept_mm)
                + geometry.scan_pose_stage_mm
                - float(z_model.taught.reference_scan_pose_stage_mm)
            },
        )

    return SideConstants(
        taught=taught,
        correction_x_mm=float(correction_x_mm),
        correction_y_mm=float(correction_y_mm),
        z_model=z_model,
    )


# The cell an operator hand-calibrates on each side before its first calibration: the run that
# learns the laser-to-gripper offset needs it, and refuses to start without it.
REFERENCE_SHELF_IDX = 0
REFERENCE_CELL_IDX = 0


def select_reference_cell(*, grid: StorageGrid, side: StorageModuleSide) -> Cell | None:
    """The side's bottom-left cell when it is hand-calibrated (marked manual), else None."""
    for shelf in grid.get_side(side):
        if int(shelf.shelf_idx) != REFERENCE_SHELF_IDX:
            continue

        for cell in shelf.cells:
            if (
                int(cell.cell_idx) == REFERENCE_CELL_IDX
                and cell.is_manual is True
                and not is_placeholder(cell)
            ):
                return cell

    return None


def _reference_correction(
    *,
    grid: StorageGrid,
    side: StorageModuleSide,
    detected_cells: list[ScanDetectedCell],
    correction: tuple[float, float],
    occupied_cells: frozenset[CellKey] = frozenset(),
) -> tuple[float, float] | None:
    """hand-set point - detection of the side's bottom-left reference cell, when the scan found it.

    Only that cell counts: other hand-set cells may disagree with it (lb4a-3's F0:0 and F2:0
    by ~2.2mm), and a median of two lands on neither. A cell an item covers does not count: the
    plate behind it reads as the hole (lb4a-4: ~1.8mm off).
    """
    reference = select_reference_cell(grid=grid, side=side)

    if reference is None or (REFERENCE_SHELF_IDX, REFERENCE_CELL_IDX) in occupied_cells:
        return None

    point = reference.calibration_point
    detection = _match_detected_cell(
        predicted_x_mm=float(point.x) - correction[0],
        predicted_y_mm=float(point.y) - correction[1],
        detected_cells=detected_cells,
        used_keys=set(),
    )

    if detection is None:
        return None

    return (
        float(point.x) - float(detection.tool_x_mm),
        float(point.y) - float(detection.tool_y_mm),
    )


def resolve_side_frame(
    *,
    grid: StorageGrid,
    analysis: Any,
    side: StorageModuleSide,
    scan_config: Any,
    geometry: SideToolGeometry,
    occupied_cells: frozenset[CellKey] = frozenset(),
    external_z: bool = False,
) -> SideFrame:
    """Decide follow or teach for the side and the xy correction the run applies.

    A taught correction is applied as carried to the live geometry. An untaught one is learned
    from the grid consensus when the stored grid agrees with the scan, and otherwise from the
    side's hand-set bottom-left reference cell (the preflight refuses to start a side without it); with
    neither the side cannot be calibrated and ValueError is raised. Follow means the run learns
    nothing: both constants are taught (with `external_z`, the grip edge measures depth and only
    the xy correction counts).
    """
    constants = resolve_side_constants(
        scan_config=scan_config, side=side, geometry=geometry
    )
    taught = constants.taught
    consensus = derive_consensus_offset(
        grid=grid,
        side=side,
        detected_cells=collect_detected_cells(analysis),
        configured_offset_x_mm=constants.correction_x_mm,
        configured_offset_y_mm=constants.correction_y_mm,
        occupied_cells=occupied_cells,
    )

    reference = (
        None
        if taught.xy_taught
        else _reference_correction(
            grid=grid,
            side=side,
            detected_cells=collect_detected_cells(analysis),
            correction=(constants.correction_x_mm, constants.correction_y_mm),
            occupied_cells=occupied_cells,
        )
    )

    if taught.xy_taught:
        xy_method = "stored"
        correction = (constants.correction_x_mm, constants.correction_y_mm)
    elif consensus is not None and consensus.is_consistent:
        # A grid in service outvotes one hand-set hole that reads off (lb4a-4: 2.3mm; lb4a-9's
        # pre-ship F0:0 put the front 0.9mm off its 48 cells).
        xy_method = "consensus"
        correction = (consensus.offset_x_mm, consensus.offset_y_mm)
    elif reference is not None:
        xy_method = "manual"
        correction = reference
    else:
        raise ValueError(
            f"the {side.value} has no laser-to-gripper offset yet and the scan found none of its "
            "hand-set reference cells: re-check the bottom-left cell in cell calibration (it must "
            "be empty) and run the calibration again"
        )

    return SideFrame(
        mode="follow"
        if taught.xy_taught and (taught.z_taught or external_z)
        else "teach",
        taught=taught,
        correction_x_mm=correction[0],
        correction_y_mm=correction[1],
        xy_method=xy_method,
        consensus=consensus,
        constants=constants,
    )


def _taught_marker(
    geometry: SideToolGeometry, taught_at: str, **constants: float
) -> LaserScanTaughtGeometryConfig:
    return LaserScanTaughtGeometryConfig(
        taught_at=taught_at,
        reference_rotation_deg=geometry.rotation_deg,
        reference_laser_offset_x_mm=geometry.laser_offset_x_mm,
        reference_laser_offset_y_mm=geometry.laser_offset_y_mm,
        reference_scan_pose_stage_mm=geometry.scan_pose_stage_mm,
        reference_scan_pose_z_delta_from_place_mm=geometry.scan_pose_z_delta_from_place_mm,
        reference_stage_mm=geometry.stage_extension_mm,
        reference_z_place_mm=geometry.z_place_mm,
        **constants,
    )


def _carried_z_mm(point: CalibrationCoordinate, stage_extension_mm: float) -> float:
    # An unstamped z cannot be carried; it is taken as captured at the live stage.
    if point.z_captured_at_stage_mm is None:
        return float(point.z_offset)

    return z_offset_at_stage(
        z_offset_mm=float(point.z_offset),
        captured_stage_mm=float(point.z_captured_at_stage_mm),
        stage_extension_mm=stage_extension_mm,
    )


def _side_z_model(
    *,
    side: StorageModuleSide,
    geometry: SideToolGeometry,
    frame: SideFrame,
    depth_samples_mm: list[float],
    taught_at: str,
    reference_depth_samples_mm: list[float] | None = None,
) -> tuple[LaserScanZOffsetModelConfig, str]:
    """The depth model the side applies, and where it came from.

    A taught constant is used as carried, restamped at the live geometry when pins moved.
    An untaught side learns median(stored z - face) from the grid when enough cells are found
    again, else from its hand-set bottom-left reference cell; a learned constant must be plausible.
    When its xy fell back to that reference cell the stored grid does not describe the side, so
    the reference cell is tried first and the grid median is skipped. Otherwise the configured
    model applies as it is.
    """
    taught = frame.taught
    stored = frame.constants.z_model

    if taught.z_taught and stored is not None:
        if not taught.z_changed_pins:
            return stored.model_copy(deep=True), "taught"

        return (
            stored.model_copy(
                deep=True,
                update={
                    # The constant is applied as is at the live z place, so the model is
                    # pinned there too; a relearn (taught block deleted) must not be refused
                    # as a model derived at another Z_EXTENSION_PLACE.
                    "reference_z_place_mm": geometry.z_place_mm,
                    "taught": _taught_marker(
                        geometry,
                        taught_at,
                        constant_intercept_mm=float(stored.intercept_mm),
                    ),
                },
            ),
            "taught",
        )

    candidates = (
        ("median", depth_samples_mm, CONSENSUS_MIN_SAMPLES),
        ("manual", reference_depth_samples_mm or [], 1),
    )

    for source, samples, minimum in (
        candidates[1:] if frame.xy_method == "manual" else candidates
    ):
        if len(samples) < minimum:
            continue

        constant_mm = float(median(samples))

        if (
            abs(z_delta_bound_offset_mm(intercept_mm=constant_mm, wall_depth_gain=1.0))
            <= Z_DELTA_MAX_ABS_MM
        ):
            return (
                LaserScanZOffsetModelConfig(
                    intercept_mm=constant_mm,
                    x_slope_mm_per_mm=0.0,
                    wall_depth_gain=1.0,
                    reference_stage_mm=geometry.stage_extension_mm,
                    reference_z_place_mm=geometry.z_place_mm,
                    shelf_intercepts=[],
                    taught=_taught_marker(
                        geometry, taught_at, constant_intercept_mm=constant_mm
                    ),
                ),
                source,
            )

    if stored is None:
        # The preflight refuses a side with no depth source before any motion.
        raise ValueError(
            f"no z offset source for the {_side_prefix(side)} module: configure "
            f"robot.grid.scan.{_side_prefix(side)}_wall_depth_to_gripper_z_model"
        )

    return stored.model_copy(deep=True), "configured"


def plan_side_apply(
    *,
    grid: StorageGrid,
    analysis: Any,
    side: StorageModuleSide,
    scan_config: Any,
    geometry: SideToolGeometry,
    occupied_cells: frozenset[CellKey] = frozenset(),
    kept_cells: frozenset[CellKey] = frozenset(),
    z_source: ExternalZSource | None = None,
    frame: SideFrame | None = None,
    taught_at: str | None = None,
    candidates: list[Any] | None = None,
    frozen_shelves: frozenset[int] = frozenset(),
) -> SideApplyPlan:
    """Everything a full-side apply writes for one side, with the report of what changed.

    Nothing is modified: the grid, the scan config and the analysis are read only, and the
    returned shelves are fresh objects. The side becomes what the scan found: matched cells
    keep their index and an out-of-service mark, openings no cell claimed become new
    available, unsized cells, and cells the scan did not find are removed unless they are in
    `occupied_cells` or `kept_cells` (an item or a bin's home is there). No cell stays hand-set.
    When the layout is the one the grid holds (`layout_changed` False) matched cells also keep
    their size and out-of-service mark; when it changed every cell is unsized, its occupancy
    reset, and every cell the scan missed is removed (the server drops the side's item and bin
    mappings). `z_source` supplies depth measured elsewhere (grip-edge mode). Raises ValueError
    only when the scan found no opening or read no tray face on the side, or the side has no
    offset yet and the scan found neither its reference cells nor a grid that agrees with it.

    `frozen_shelves` are left exactly as the grid holds them: what the scan found there is
    ignored, none of their cells counts as moved, gone or new (so they cannot change the
    layout), and the shelves are carried into the plan unchanged. The cherry picker's shelf is
    one: it is normally empty, and calibrated on its own (a single-shelf scan).
    """
    if len(collect_detected_cells(analysis)) == 0:
        raise ValueError("No tray openings detected from scan")

    if candidates is None:
        candidates = _load_candidates(analysis)

    if frame is None:
        frame = resolve_side_frame(
            grid=grid,
            analysis=analysis,
            side=side,
            scan_config=scan_config,
            geometry=geometry,
            occupied_cells=occupied_cells,
            external_z=z_source is not None,
        )

    prefix = _side_prefix(side)
    taught_at = taught_at or datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    stage_mm = geometry.stage_extension_mm
    existing_shelves = list(grid.get_side(side))
    existing_cells = {
        (int(shelf.shelf_idx), int(cell.cell_idx)): cell
        for shelf in existing_shelves
        if int(shelf.shelf_idx) not in frozen_shelves
        for cell in shelf.cells
    }
    consensus = frame.consensus
    frame_x_mm, frame_y_mm = (
        (frame.correction_x_mm, frame.correction_y_mm)
        if consensus is None
        else (consensus.offset_x_mm, consensus.offset_y_mm)
    )
    match = match_detections_to_grid(
        existing_shelves=existing_shelves,
        analysis=analysis,
        frame_offset_x_mm=frame_x_mm,
        frame_offset_y_mm=frame_y_mm,
    )
    if frozen_shelves:
        match = replace(
            match,
            matched={key: cell for key, cell in match.matched.items() if key[0] not in frozen_shelves},
            new_cells={key: cell for key, cell in match.new_cells.items() if key[0] not in frozen_shelves},
            missing_cells=tuple(key for key in match.missing_cells if key[0] not in frozen_shelves),
            missing_shelves=tuple(shelf for shelf in match.missing_shelves if shelf not in frozen_shelves),
        )

    wall_depths = wall_depths_by_cell(analysis=analysis, candidates=candidates)
    detections = {**match.matched, **match.new_cells}
    faces: dict[CellKey, float] = {}
    faceless: list[CellKey] = []

    for grid_key, detection in detections.items():
        wall_depth_mm = wall_depths.get(
            (int(detection.shelf_idx), int(detection.cell_idx))
        )

        if wall_depth_mm is None:
            faceless.append(grid_key)
        else:
            faces[grid_key] = float(wall_depth_mm)

    if len(faces) == 0:
        raise ValueError(
            f"z offset inference: the scan read no tray face on the {side.value}, so no cell "
            "depth can be set; check the laser"
        )

    # A tray face is read beside the hole; one missing reading takes its shelf's median face,
    # which repeats to under a millimetre along a shelf.
    shelf_faces: dict[int, list[float]] = {}

    for grid_key, face_mm in faces.items():
        shelf_faces.setdefault(grid_key[0], []).append(face_mm)

    side_face_mm = float(median(faces.values()))

    for grid_key in faceless:
        faces[grid_key] = (
            float(median(shelf_faces[grid_key[0]]))
            if grid_key[0] in shelf_faces
            else side_face_mm
        )

    configured_correction = getattr(scan_config, f"{prefix}_gripper_xy_correction_mm")
    configured_model = getattr(
        scan_config, f"{prefix}_wall_depth_to_gripper_z_model", None
    )
    cell_z_offsets: Mapping[CellKey, float] = {}

    if z_source is not None:
        z_source_name = "external"
        z_model = (
            None
            if z_source.model is None and configured_model is None
            else (
                (z_source.model or configured_model).model_copy(
                    deep=True, update={"taught": None}
                )
            )
        )
        intercept_mm = float(z_source.intercept_mm)
        gain = float(z_source.wall_depth_gain)
        slope_per_mm = float(z_source.slope_per_mm)
        shelf_intercepts = [
            (float(y_mm), float(shelf_mm))
            for y_mm, shelf_mm in z_source.shelf_intercepts
        ]
        cell_z_offsets = z_source.cell_z_offsets
    else:
        z_model, z_source_name = _side_z_model(
            side=side,
            geometry=geometry,
            frame=frame,
            depth_samples_mm=[
                _carried_z_mm(existing_cells[grid_key].calibration_point, stage_mm)
                - faces[grid_key]
                for grid_key in match.matched
                if grid_key not in faceless
                and existing_cells[grid_key].status
                not in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
            ],
            reference_depth_samples_mm=[
                _carried_z_mm(existing_cells[grid_key].calibration_point, stage_mm)
                - faces[grid_key]
                for grid_key in match.matched
                if grid_key not in faceless
                and grid_key == (REFERENCE_SHELF_IDX, REFERENCE_CELL_IDX)
                and grid_key not in occupied_cells
                and existing_cells[grid_key].is_manual is True
            ],
            taught_at=taught_at,
        )
        intercept_mm = z_offset_model_intercept_at_stage(
            model=z_model, stage_extension_mm=stage_mm
        )
        gain = float(z_model.wall_depth_gain)
        slope_per_mm = float(z_model.x_slope_mm_per_mm)
        shelf_intercepts = shelf_intercepts_at_stage(
            model=z_model, stage_extension_mm=stage_mm
        )

    if frame.xy_method == "stored" and not frame.taught.xy_changed_pins:
        xy_correction = configured_correction.model_copy(deep=True)
    else:
        # Learned now, or a taught constant restamped at the geometry it was carried to.
        xy_correction = LaserScanXYOffsetConfig(
            x_mm=frame.correction_x_mm,
            y_mm=frame.correction_y_mm,
            taught=_taught_marker(
                geometry,
                taught_at,
                constant_x_mm=frame.correction_x_mm,
                constant_y_mm=frame.correction_y_mm,
            ),
        )

    side_number = 0 if side == StorageModuleSide.FRONT else 1
    z_max_mm = geometry.z_offset_max_mm
    poses: dict[CellKey, tuple[float, float, float]] = {}
    shortfalls: dict[CellKey, float] = {}

    for grid_key, detection in detections.items():
        x_mm = float(detection.tool_x_mm) + frame.correction_x_mm
        y_mm = float(detection.tool_y_mm) + frame.correction_y_mm
        analysis_key = (int(detection.shelf_idx), int(detection.cell_idx))
        z_mm = (
            float(cell_z_offsets[analysis_key])
            if analysis_key in cell_z_offsets
            else wall_depth_z_offset_mm(
                wall_depth_mm=faces[grid_key],
                wall_depth_gain=gain,
                intercept_mm=intercept_mm,
                slope_per_mm=slope_per_mm,
                shelf_intercepts=shelf_intercepts,
                x_mm=x_mm,
                y_mm=y_mm,
            )
        )

        if z_max_mm is not None and z_mm > z_max_mm:
            shortfalls[grid_key] = z_mm - z_max_mm
            z_mm = z_max_mm

        poses[grid_key] = (x_mm, y_mm, z_mm)

    unsized = Dimensions(width=0.0, height=0.0, length=0.0)

    def scan_point(grid_key: CellKey) -> CalibrationCoordinate:
        x_mm, y_mm, z_mm = poses[grid_key]

        return CalibrationCoordinate(
            x=x_mm,
            y=y_mm,
            z_offset=z_mm,
            s=side_number,
            z_captured_at_stage_mm=stage_mm,
        )

    # The layout is the one the grid holds when the scan disturbs at most a few cells: added,
    # gone (and not hidden by what is stored there), or moved past the margin. Then sizes,
    # statuses and stored items stay; otherwise the side is being reconfigured and starts empty.
    moved_keys = [
        grid_key
        for grid_key in match.matched
        if math.hypot(
            poses[grid_key][0] - float(existing_cells[grid_key].calibration_point.x),
            poses[grid_key][1] - float(existing_cells[grid_key].calibration_point.y),
        )
        > LAYOUT_SAME_MAX_MOVE_MM
    ]
    # An out-of-service cell is no part of the working layout: one the scan misses (lb4a-3's
    # shelf 3 sits above the y travel) neither changes the layout nor goes while it stays the same.
    out_of_service_keys = frozenset(
        grid_key
        for grid_key, existing in existing_cells.items()
        if existing.status in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
    )
    hidden_keys = occupied_cells | kept_cells | out_of_service_keys
    gone_keys = [
        grid_key
        for grid_key, existing in existing_cells.items()
        if grid_key not in match.matched
        and grid_key not in hidden_keys
        and not is_placeholder(existing)
    ]
    layout_changed = (
        len(moved_keys) + len(gone_keys) + len(match.new_cells)
        > LAYOUT_SAME_MAX_DISTURBED_CELLS
    )
    # A changed layout drops the stored items and the bins homed on the side, so nothing holds
    # a cell the scan missed.
    keep_keys = frozenset() if layout_changed else hidden_keys

    def out_of_service(existing: Cell) -> CellStatus:
        return (
            existing.status
            if existing.status in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
            else CellStatus.AVAILABLE
        )

    # A kept cell moves as the scan moved the matched cells: x/y by the side's median shift (the
    # frame moves together; leave-one-out on the lb4a-9 front cells: 1.1 mm median error against
    # 1.2 shelf-wise and 3.0 unshifted), z by its shelf's median depth change (the side's when
    # none matched on its shelf). Nothing matched at all: the pose stays.
    shifts_by_shelf: dict[int, list[tuple[float, float, float]]] = {}

    for grid_key in match.matched:
        point = existing_cells[grid_key].calibration_point
        shifts_by_shelf.setdefault(grid_key[0], []).append(
            (
                poses[grid_key][0] - float(point.x),
                poses[grid_key][1] - float(point.y),
                poses[grid_key][2] - _carried_z_mm(point, stage_mm),
            )
        )

    def median_shift(shifts: list[tuple[float, float, float]]) -> tuple[float, ...]:
        return tuple(float(median(axis)) for axis in zip(*shifts, strict=True))

    side_shift = median_shift(
        [shift for shifts in shifts_by_shelf.values() for shift in shifts]
        or [(0.0, 0.0, 0.0)]
    )
    shelf_dz_mm = {
        shelf_idx: median_shift(shifts)[2]
        for shelf_idx, shifts in shifts_by_shelf.items()
    }

    def kept_point(existing: Cell, shelf_idx: int) -> CalibrationCoordinate | None:
        point = existing.calibration_point

        if is_placeholder(existing):
            # Never calibrated: there is no pose to move, and a stamp would make it look taught.
            return point

        z_mm = _carried_z_mm(point, stage_mm) + shelf_dz_mm.get(
            shelf_idx, side_shift[2]
        )

        return CalibrationCoordinate(
            x=float(point.x) + side_shift[0],
            y=float(point.y) + side_shift[1],
            z_offset=z_mm if z_max_mm is None else min(z_mm, z_max_mm),
            s=point.s,
            z_captured_at_stage_mm=stage_mm,
        )

    depth_changes: dict[int, dict[CellKey, float]] = {}
    movers: list[MovedCell] = []
    cells_by_shelf: dict[int, list[Cell]] = {}
    removed_cells: list[CellRef] = []
    kept_cell_refs: list[CellRef] = []

    for grid_key, existing in existing_cells.items():
        if grid_key not in match.matched:
            if grid_key in keep_keys:
                # Not found, most likely because what is stored there hides the hole: it stays,
                # moved as the scan moved the matched cells.
                kept_cell_refs.append(
                    CellRef(shelf_idx=grid_key[0], cell_idx=grid_key[1])
                )
                cells_by_shelf.setdefault(grid_key[0], []).append(
                    existing.model_copy(
                        deep=True,
                        update={
                            "calibration_point": kept_point(existing, grid_key[0]),
                            "is_manual": False,
                            "status": out_of_service(existing),
                            "item": None,
                            **({"dimensions": unsized} if layout_changed else {}),
                        },
                    )
                )
            else:
                removed_cells.append(
                    CellRef(shelf_idx=grid_key[0], cell_idx=grid_key[1])
                )

            continue

        point = existing.calibration_point
        detection = match.matched[grid_key]
        depth_changes.setdefault(grid_key[0], {})[grid_key] = poses[grid_key][
            2
        ] - _carried_z_mm(point, stage_mm)
        off_x_mm = float(detection.tool_x_mm) + frame_x_mm - float(point.x)
        off_y_mm = float(detection.tool_y_mm) + frame_y_mm - float(point.y)

        if math.hypot(off_x_mm, off_y_mm) > CHANGE_REPORT_MOVER_MM:
            movers.append(
                MovedCell(
                    shelf_idx=grid_key[0],
                    cell_idx=grid_key[1],
                    dx_mm=off_x_mm,
                    dy_mm=off_y_mm,
                )
            )

        # Occupancy is the database's: the sync after the install marks the cells that still
        # hold items, and a stale `occupied` in the file must not outlive its item.
        update: dict[str, Any] = {
            "calibration_point": scan_point(grid_key),
            "is_manual": False,
            "status": out_of_service(existing),
            "item": None,
        }

        if layout_changed:
            update["dimensions"] = unsized

        cells_by_shelf.setdefault(grid_key[0], []).append(
            existing.model_copy(deep=True, update=update)
        )

    new_cells: list[NewCell] = []

    for grid_key in match.new_cells:
        new_cells.append(
            NewCell(
                shelf_idx=grid_key[0],
                cell_idx=grid_key[1],
                x_mm=poses[grid_key][0],
                y_mm=poses[grid_key][1],
            )
        )
        cells_by_shelf.setdefault(grid_key[0], []).append(
            Cell(
                cell_idx=grid_key[1],
                status=CellStatus.AVAILABLE,
                item=None,
                calibration_point=scan_point(grid_key),
                dimensions=unsized,
                is_manual=False,
            )
        )

    divider_widths = {
        int(shelf.shelf_idx): shelf.divider_width for shelf in existing_shelves
    }
    shelves = [
        Shelf(
            shelf_idx=shelf_idx,
            cells=sorted(cells, key=lambda cell: int(cell.cell_idx)),
            **(
                {"divider_width": divider_widths[shelf_idx]}
                if shelf_idx in divider_widths
                else {}
            ),
        )
        for shelf_idx, cells in sorted(cells_by_shelf.items())
    ]
    removed_shelves = sorted(
        int(shelf.shelf_idx)
        for shelf in existing_shelves
        if int(shelf.shelf_idx) not in cells_by_shelf and int(shelf.shelf_idx) not in frozen_shelves
    )

    unreachable: list[CellRef] = []

    if geometry.x_axis_limit_mm is not None:
        in_reach = {
            (int(shelf.shelf_idx), int(cell.cell_idx))
            for shelf in shelves
            for cell in shelf.cells
            if cell.status != CellStatus.DISABLED
        }
        # Reachability is a hard physical limit, so it runs last and covers kept cells too.
        disable_unreachable_cells(
            scanned_shelves=shelves, x_axis_limit_mm=geometry.x_axis_limit_mm
        )
        unreachable = [
            CellRef(shelf_idx=int(shelf.shelf_idx), cell_idx=int(cell.cell_idx))
            for shelf in shelves
            for cell in shelf.cells
            if cell.status == CellStatus.DISABLED
            and (int(shelf.shelf_idx), int(cell.cell_idx)) in in_reach
        ]

    if frozen_shelves:
        # Carried as they are, after the reach check, which must not touch them either.
        shelves = sorted(
            [
                *shelves,
                *(
                    shelf.model_copy(deep=True)
                    for shelf in existing_shelves
                    if int(shelf.shelf_idx) in frozen_shelves
                ),
            ],
            key=lambda shelf: int(shelf.shelf_idx),
        )

    common_shift = (
        None
        if consensus is None
        else (
            frame.correction_x_mm - consensus.offset_x_mm,
            frame.correction_y_mm - consensus.offset_y_mm,
        )
    )
    shelf_depth_changes = [
        ShelfDepthChange(
            shelf_idx=shelf_idx,
            median_mm=float(median(changes.values())),
            cell_count=len(changes),
        )
        for shelf_idx, changes in sorted(depth_changes.items())
    ]
    depth_outliers = [
        DepthOutlier(
            shelf_idx=grid_key[0],
            cell_idx=grid_key[1],
            change_mm=change_mm,
            shelf_median_mm=shelf.median_mm,
        )
        for shelf in shelf_depth_changes
        for grid_key, change_mm in sorted(depth_changes[shelf.shelf_idx].items())
        if abs(change_mm - shelf.median_mm) > CHANGE_REPORT_DEPTH_OUTLIER_MM
    ]
    report = SideChangeReport(
        side=side,
        mode=frame.mode,
        xy_method=frame.xy_method,
        z_source=z_source_name,
        correction_x_mm=frame.correction_x_mm,
        correction_y_mm=frame.correction_y_mm,
        z_intercept_mm=intercept_mm,
        wall_depth_gain=gain,
        z_offset_max_mm=z_max_mm,
        cell_count=sum(len(shelf.cells) for shelf in shelves),
        matched_count=len(match.matched),
        consensus_offset_x_mm=None if consensus is None else consensus.offset_x_mm,
        consensus_offset_y_mm=None if consensus is None else consensus.offset_y_mm,
        consensus_sample_count=0 if consensus is None else consensus.sample_count,
        consensus_consistent=consensus is not None and consensus.is_consistent,
        common_shift_x_mm=None if common_shift is None else common_shift[0],
        common_shift_y_mm=None if common_shift is None else common_shift[1],
        shelf_depth_changes=shelf_depth_changes,
        depth_outliers=depth_outliers,
        clamped_cells=[
            ClampedCell(
                shelf_idx=grid_key[0],
                cell_idx=grid_key[1],
                shortfall_mm=shortfall_mm,
            )
            for grid_key, shortfall_mm in sorted(shortfalls.items())
        ],
        new_cells=new_cells,
        new_shelves=list(match.new_shelves),
        removed_cells=removed_cells,
        kept_cells=kept_cell_refs,
        layout_changed=layout_changed,
        layout_moved_cells=[
            CellRef(shelf_idx=grid_key[0], cell_idx=grid_key[1])
            for grid_key in moved_keys
        ],
        removed_shelves=removed_shelves,
        estimated_depth_cells=[
            CellRef(shelf_idx=grid_key[0], cell_idx=grid_key[1])
            for grid_key in sorted(faceless)
        ],
        movers=movers,
        unreachable_cells=unreachable,
        changed_pins=list(
            dict.fromkeys(
                (
                    *frame.taught.xy_changed_pins,
                    *(() if z_source is not None else frame.taught.z_changed_pins),
                )
            )
        ),
    )

    return SideApplyPlan(
        side=side,
        mode=frame.mode,
        shelves=shelves,
        xy_correction=xy_correction,
        z_model=z_model,
        config_changed=xy_correction != configured_correction
        or z_model != configured_model,
        report=report,
        match=match,
        frame=frame,
    )


def install_side_plan_config(scan_config: Any, plan: SideApplyPlan) -> None:
    """Write a plan's constants onto a scan config, in place. A follow plan writes nothing."""
    if plan.config_changed is False:
        return

    prefix = _side_prefix(plan.side)
    setattr(
        scan_config,
        f"{prefix}_gripper_xy_correction_mm",
        plan.xy_correction.model_copy(deep=True),
    )
    setattr(
        scan_config,
        f"{prefix}_wall_depth_to_gripper_z_model",
        None if plan.z_model is None else plan.z_model.model_copy(deep=True),
    )
