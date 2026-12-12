"""Plan a full-side apply: the grid follows the scan through constants taught once.

Each side has two taught constants: the laser-to-gripper xy correction and the depth
constant (z_offset = tray-face distance + constant, gain 1). A constant is taught from a
grid that works, stored with the tool geometry it was taught at, and from then on applied
to detections as is. The grid consensus `median(stored - detection)` is no longer the
frame; it measures how far the grid would move.

`plan_side_apply` computes everything one side's apply would write and changes nothing:
the caller commits the plan, or holds it while an operator decides.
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
    require_z_offset_model_matches_z_place,
    shelf_intercepts_at_stage,
    validate_finite_value,
    z_offset_at_stage,
    z_offset_model_intercept_at_stage,
)
from .defaults import (
    CHANGE_REPORT_DEPTH_OUTLIER_MM,
    CHANGE_REPORT_MOVER_MM,
    DECISION_COMMON_XY_SHIFT_MM,
    DECISION_MIN_MATCHED_FRACTION,
    DECISION_SHELF_DEPTH_CHANGE_MM,
    GRID_MATCH_CELL_WINDOW_MM,
    GRID_MATCH_SHELF_WINDOW_MM,
    MANUAL_CELL_KEEP_XY_MM,
    MANUAL_CELL_KEEP_Z_MM,
    TAUGHT_GEOMETRY_TOLERANCE_MM,
    TAUGHT_ROTATION_TOLERANCE_DEG,
    Z_OFFSET_MODEL_PARAM_TOLERANCE_MM,
    Z_REACH_ACCEPTED_MM,
    Z_REACH_CLAMP_MAX_MM,
)
from .reference_offsets import (
    CONSENSUS_MIN_SAMPLES,
    ConsensusOffset,
    ReferenceOffsetResult,
    _load_candidates,
    _require_configured_offset,
    derive_consensus_offset,
    derive_reference_offsets,
    select_manual_reference_cells,
    stamped_datum_intercept_mm,
)
from .scan import ScanDetectedCell
from .staged_scan import (
    Z_DELTA_MAX_ABS_MM,
    collect_detected_cells,
    disable_unreachable_cells,
    require_plausible_z_model,
    wall_depth_z_offset_mm,
    wall_depths_by_cell,
    z_delta_bound_offset_mm,
)

CellKey = tuple[int, int]

# Why a plan needs the operator's decision before it is committed.
REASON_COMMON_XY_SHIFT = "common_xy_shift"
REASON_SHELF_DEPTH_CHANGE = "shelf_depth_change"
REASON_Z_REACH_SHORTFALL = "z_reach_shortfall"
REASON_MANUAL_CELL_REPLACED = "manual_cell_replaced"
REASON_FEW_CELLS_MATCHED = "few_cells_matched"
REASON_GEOMETRY_PINS_CHANGED = "geometry_pins_changed"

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
    """Whether each of a side's constants is taught and still valid for the live geometry.

    A marker whose recorded constant is not the live value (an older build rewrote it) is
    plain untaught and names no pin. Changed pins are named only for a marker that still
    blesses the live value: that is a taught side whose geometry moved.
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
class SideFrame:
    """The mode a side's run takes and the xy correction it applies."""

    mode: Literal["follow", "teach"]
    taught: TaughtStatus
    correction_x_mm: float
    correction_y_mm: float
    # "stored" in follow mode; in teach mode what framed it: the grid consensus or the hand-set cells.
    xy_method: Literal["stored", "consensus", "manual"]
    # median(stored - detection) over the grid in service, or None with too few cells to judge
    consensus: ConsensusOffset | None
    # the teach derivation, when hand-set cells took part in it
    reference: ReferenceOffsetResult | None


class ShelfDepthChange(BaseModel):
    shelf_idx: int
    median_mm: float
    cell_count: int
    over_threshold: bool


class ClampedCell(BaseModel):
    shelf_idx: int
    cell_idx: int
    shortfall_mm: float
    is_new: bool
    over_threshold: bool
    # Already stored at the reachable depth: an earlier apply accepted it there.
    accepted: bool = False


class ManualCellChange(BaseModel):
    """A hand-set cell against the scan: deltas are scan pose minus hand-set pose."""

    shelf_idx: int
    cell_idx: int
    dx_mm: float
    dy_mm: float
    dz_mm: float
    replaced: bool


class NewCell(BaseModel):
    shelf_idx: int
    cell_idx: int
    x_mm: float
    y_mm: float
    disabled: bool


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
    """What one side's apply changes, in numbers and grid indices."""

    side: StorageModuleSide
    mode: Literal["follow", "teach"]
    xy_method: Literal["stored", "consensus", "manual"]
    # "taught": the stored constant; "median": taught from the grid; "datum": taught from the
    # stamped hand-set cells; "configured": the untaught model as it is; "external": grip edge.
    z_source: Literal["taught", "median", "datum", "configured", "external"]
    correction_x_mm: float
    correction_y_mm: float
    z_intercept_mm: float
    wall_depth_gain: float
    z_offset_max_mm: float | None = None
    matched_count: int
    in_service_count: int
    in_service_matched_count: int
    consensus_offset_x_mm: float | None = None
    consensus_offset_y_mm: float | None = None
    consensus_sample_count: int = 0
    consensus_consistent: bool = False
    # correction in use - consensus: how far the grid moves as a whole
    common_shift_x_mm: float | None = None
    common_shift_y_mm: float | None = None
    common_shift_over_threshold: bool = False
    shelf_depth_changes: list[ShelfDepthChange] = Field(default_factory=list)
    depth_outliers: list[DepthOutlier] = Field(default_factory=list)
    clamped_cells: list[ClampedCell] = Field(default_factory=list)
    manual_cells: list[ManualCellChange] = Field(default_factory=list)
    new_cells: list[NewCell] = Field(default_factory=list)
    new_shelves: list[int] = Field(default_factory=list)
    missing_cells: list[CellRef] = Field(default_factory=list)
    missing_shelves: list[int] = Field(default_factory=list)
    movers: list[MovedCell] = Field(default_factory=list)
    unreachable_cells: list[CellRef] = Field(default_factory=list)
    changed_pins: list[str] = Field(default_factory=list)
    decision_required: bool = False
    reasons: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class SideApplyPlan:
    """Everything one side's apply writes. Committing it is the caller's step."""

    side: StorageModuleSide
    mode: Literal["follow", "teach"]
    # The side's whole shelf list, all fresh objects.
    shelves: list[Shelf]
    xy_correction: LaserScanXYOffsetConfig
    z_model: LaserScanZOffsetModelConfig | None
    # False in follow mode: the stored constants are returned as they are.
    config_changed: bool
    report: SideChangeReport
    decision_required: bool
    reasons: tuple[str, ...]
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
    """Whether the side's xy correction and z model are taught and valid for the live geometry."""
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
        xy_taught=xy_pins == (),
        z_taught=z_pins == (),
        xy_changed_pins=xy_pins or (),
        z_changed_pins=z_pins or (),
    )


def _is_placeholder(cell: Cell) -> bool:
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
            if not _is_placeholder(cell)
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
        calibrated = [cell for cell in shelf.cells if not _is_placeholder(cell)]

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


def resolve_side_frame(
    *,
    grid: StorageGrid,
    analysis: Any,
    side: StorageModuleSide,
    scan_config: Any,
    geometry: SideToolGeometry,
    occupied_cells: frozenset[CellKey] = frozenset(),
    force_teach: bool = False,
    external_z: bool = False,
    candidates: list[Any] | None = None,
) -> SideFrame:
    """Decide follow or teach for the side and the xy correction the run applies.

    Follow uses the stored correction; the consensus is computed for the report only and may
    be missing. Teach derives the correction as before (`derive_reference_offsets`: the grid
    consensus when it is consistent, the hand-set cells otherwise) and raises ValueError when
    the side cannot be framed. A side with no hand-set cell left is taught from a consistent
    consensus alone. With `external_z` (grip-edge mode) only the xy correction decides the mode.
    """
    taught = check_side_taught(scan_config=scan_config, side=side, geometry=geometry)
    configured_x_mm, configured_y_mm = _require_configured_offset(
        scan_config=scan_config, side=side
    )
    consensus = derive_consensus_offset(
        grid=grid,
        side=side,
        detected_cells=collect_detected_cells(analysis),
        configured_offset_x_mm=configured_x_mm,
        configured_offset_y_mm=configured_y_mm,
        occupied_cells=occupied_cells,
    )

    if force_teach is False and taught.xy_taught and (taught.z_taught or external_z):
        return SideFrame(
            mode="follow",
            taught=taught,
            correction_x_mm=configured_x_mm,
            correction_y_mm=configured_y_mm,
            xy_method="stored",
            consensus=consensus,
            reference=None,
        )

    if len(select_manual_reference_cells(grid=grid, side=side)) == 0:
        if consensus is None or consensus.is_consistent is False:
            raise ValueError(
                f"reference offsets: the {side.value} has no cell marked manual and its stored grid "
                "does not agree with this scan closely enough to frame the run; hand-calibrate the "
                "bottom-left cell in cell calibration and tick 'keep manual' when saving it"
            )

        return SideFrame(
            mode="teach",
            taught=taught,
            correction_x_mm=consensus.offset_x_mm,
            correction_y_mm=consensus.offset_y_mm,
            xy_method="consensus",
            consensus=consensus,
            reference=None,
        )

    reference = derive_reference_offsets(
        grid=grid,
        analysis=analysis,
        side=side,
        scan_config=scan_config,
        candidates=_load_candidates(analysis) if candidates is None else candidates,
        stage_extension_mm=geometry.stage_extension_mm,
        occupied_cells=occupied_cells,
    )

    return SideFrame(
        mode="teach",
        taught=taught,
        correction_x_mm=float(reference.offset_x_mm),
        correction_y_mm=float(reference.offset_y_mm),
        xy_method="consensus" if reference.method == "consensus" else "manual",
        consensus=consensus,
        reference=reference,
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


def _datum_depth_constant_mm(reference: ReferenceOffsetResult | None) -> float | None:
    """The 1:1 depth constant the stamped hand-set cells imply, with the datum refusals at gain 1."""
    if reference is None:
        return None

    # Each sample's intercept was taken at the configured model's gain and slope; undo both.
    samples = [
        sample
        if sample.derived_intercept_mm is None or sample.wall_depth_mm is None
        else replace(
            sample,
            derived_intercept_mm=float(sample.derived_intercept_mm)
            + (float(reference.wall_depth_gain) - 1.0) * float(sample.wall_depth_mm)
            + float(reference.slope_per_mm) * float(sample.manual_x_mm),
        )
        for sample in reference.samples
    ]

    return stamped_datum_intercept_mm(
        replace(reference, samples=samples, wall_depth_gain=1.0, slope_per_mm=0.0)
    )


def _teach_z_model(
    *,
    side: StorageModuleSide,
    scan_config: Any,
    geometry: SideToolGeometry,
    frame: SideFrame,
    depth_samples_mm: list[float],
    taught_at: str,
) -> tuple[LaserScanZOffsetModelConfig, str]:
    prefix = _side_prefix(side)
    source = "median"
    constant_mm: float | None = None

    if len(depth_samples_mm) >= CONSENSUS_MIN_SAMPLES:
        constant_mm = float(median(depth_samples_mm))

        if (
            abs(z_delta_bound_offset_mm(intercept_mm=constant_mm, wall_depth_gain=1.0))
            > Z_DELTA_MAX_ABS_MM
        ):
            raise ValueError(
                f"z offset model: the {side.value} grid's cells sit an implausible {constant_mm:.1f}mm "
                "from their tray faces, so no depth constant can be taught from them; re-check the "
                "cells' z in cell calibration"
            )
    else:
        source = "datum"
        constant_mm = _datum_depth_constant_mm(frame.reference)

    if constant_mm is not None:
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

    # Nothing to teach from: the configured model applies as it does today and stays untaught.
    configured = getattr(scan_config, f"{prefix}_wall_depth_to_gripper_z_model", None)

    if configured is None:
        raise ValueError(
            f"no z offset source for the {prefix} module: configure "
            f"robot.grid.scan.{prefix}_wall_depth_to_gripper_z_model, or extend the stage to the "
            "shelf extension in cell calibration, jog the bottom-left reference cell's z onto the "
            "tray and save it (the stage extension is recorded only when the z changes). "
            "Persisting without one would write z_offset=0 to every cell."
        )

    require_z_offset_model_matches_z_place(
        model=configured,
        side=side,
        z_place_mm=geometry.z_place_mm,
        tolerance_mm=Z_OFFSET_MODEL_PARAM_TOLERANCE_MM,
    )
    require_plausible_z_model(model=configured, side=side)

    return configured.model_copy(deep=True), "configured"


def plan_side_apply(
    *,
    grid: StorageGrid,
    analysis: Any,
    side: StorageModuleSide,
    scan_config: Any,
    geometry: SideToolGeometry,
    occupied_cells: frozenset[CellKey] = frozenset(),
    force_teach: bool = False,
    z_source: ExternalZSource | None = None,
    frame: SideFrame | None = None,
    taught_at: str | None = None,
    candidates: list[Any] | None = None,
) -> SideApplyPlan:
    """Everything a full-side apply would write for one side, with the report of what changes.

    Nothing is modified: the grid, the scan config and the analysis are read only, and the
    returned shelves are fresh objects. `force_teach` re-teaches a side that would follow.
    `z_source` supplies depth measured elsewhere (grip-edge mode): hand-set cells then stay
    as they are and the z model is stored without a taught marker. Raises ValueError when the
    side cannot be framed in teach mode, a detection has no wall depth, or no depth source exists.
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
            force_teach=force_teach,
            external_z=z_source is not None,
            candidates=candidates,
        )

    prefix = _side_prefix(side)
    taught_at = taught_at or datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    stage_mm = geometry.stage_extension_mm
    existing_shelves = list(grid.get_side(side))
    existing_cells = {
        (int(shelf.shelf_idx), int(cell.cell_idx)): cell
        for shelf in existing_shelves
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

    wall_depths = wall_depths_by_cell(analysis=analysis, candidates=candidates)
    detections = {**match.matched, **match.new_cells}
    faces: dict[CellKey, float] = {}
    faceless: list[str] = []

    for grid_key, detection in detections.items():
        wall_depth_mm = wall_depths.get(
            (int(detection.shelf_idx), int(detection.cell_idx))
        )

        if wall_depth_mm is None:
            faceless.append(f"{grid_key[0]}:{grid_key[1]}")
        else:
            faces[grid_key] = float(wall_depth_mm)

    if faceless:
        raise ValueError(
            f"z offset inference: no laser wall depth for {len(faceless)} scanned cell(s) "
            f"({', '.join(sorted(faceless)[:8])}{'...' if len(faceless) > 8 else ''}). "
            "Those cells would keep z_offset=0; refusing to persist a partially blank grid."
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
        if frame.mode == "follow":
            z_source_name = "taught"
            z_model = configured_model.model_copy(deep=True)
            require_plausible_z_model(model=z_model, side=side)
        else:
            z_model, z_source_name = _teach_z_model(
                side=side,
                scan_config=scan_config,
                geometry=geometry,
                frame=frame,
                depth_samples_mm=[
                    _carried_z_mm(existing_cells[grid_key].calibration_point, stage_mm)
                    - faces[grid_key]
                    for grid_key in match.matched
                    if existing_cells[grid_key].is_manual is not True
                    and existing_cells[grid_key].status
                    not in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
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

    if frame.mode == "follow":
        xy_correction = configured_correction.model_copy(deep=True)
    else:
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

    def scan_point(grid_key: CellKey) -> CalibrationCoordinate:
        x_mm, y_mm, z_mm = poses[grid_key]

        return CalibrationCoordinate(
            x=x_mm,
            y=y_mm,
            z_offset=z_mm,
            s=side_number,
            z_captured_at_stage_mm=stage_mm,
        )

    # Hand-set cells that frame the run, or anchor a measured depth, stay as they are.
    manual_verbatim = z_source is not None or (
        frame.mode == "teach" and frame.xy_method == "manual"
    )
    manual_cells: list[ManualCellChange] = []
    depth_changes: dict[int, dict[CellKey, float]] = {}
    movers: list[MovedCell] = []
    cells_by_shelf: dict[int, list[Cell]] = {}

    for grid_key, existing in existing_cells.items():
        shelf_cells = cells_by_shelf.setdefault(grid_key[0], [])

        if grid_key not in match.matched:
            shelf_cells.append(existing.model_copy(deep=True))
            continue

        x_mm, y_mm, z_mm = poses[grid_key]
        point = existing.calibration_point
        detection = match.matched[grid_key]
        dx_mm = x_mm - float(point.x)
        dy_mm = y_mm - float(point.y)
        dz_mm = z_mm - _carried_z_mm(point, stage_mm)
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

        # Occupancy and the item are derived state: the database sync marks them after the apply.
        status = (
            existing.status
            if existing.status in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
            else CellStatus.AVAILABLE
        )
        is_manual = existing.is_manual is True
        keep_pose = False

        if is_manual:
            keep_pose = manual_verbatim or (
                abs(dx_mm) <= MANUAL_CELL_KEEP_XY_MM
                and abs(dy_mm) <= MANUAL_CELL_KEEP_XY_MM
                and abs(dz_mm) <= MANUAL_CELL_KEEP_Z_MM
            )
            manual_cells.append(
                ManualCellChange(
                    shelf_idx=grid_key[0],
                    cell_idx=grid_key[1],
                    dx_mm=dx_mm,
                    dy_mm=dy_mm,
                    dz_mm=dz_mm,
                    replaced=not keep_pose,
                )
            )
        else:
            depth_changes.setdefault(grid_key[0], {})[grid_key] = dz_mm

        # The cell stays the same cell: index, tray dimensions and an out-of-service mark survive.
        cell = existing.model_copy(deep=True, update={"status": status, "item": None})

        if not keep_pose:
            cell.calibration_point = scan_point(grid_key)
            cell.is_manual = False

        shelf_cells.append(cell)

    # A new opening on a side already in service may be a misread: it waits for an operator.
    side_in_service = any(
        cell.is_manual is not True and not _is_placeholder(cell)
        for cell in existing_cells.values()
    )
    new_cells: list[NewCell] = []

    for grid_key in match.new_cells:
        disabled = (
            side_in_service or shortfalls.get(grid_key, 0.0) > Z_REACH_CLAMP_MAX_MM
        )
        new_cells.append(
            NewCell(
                shelf_idx=grid_key[0],
                cell_idx=grid_key[1],
                x_mm=poses[grid_key][0],
                y_mm=poses[grid_key][1],
                disabled=disabled,
            )
        )
        cells_by_shelf.setdefault(grid_key[0], []).append(
            Cell(
                cell_idx=grid_key[1],
                status=CellStatus.DISABLED if disabled else CellStatus.AVAILABLE,
                item=None,
                calibration_point=scan_point(grid_key),
                # The scan locates the engagement hole, not the tray: a new cell is unsized.
                dimensions=Dimensions(width=0.0, height=0.0, length=0.0),
                is_manual=False,
            )
        )

    divider_widths = {
        int(shelf.shelf_idx): shelf.divider_width for shelf in existing_shelves
    }
    shelves = [
        Shelf(
            shelf_idx=shelf_idx,
            cells=cells,
            **(
                {"divider_width": divider_widths[shelf_idx]}
                if shelf_idx in divider_widths
                else {}
            ),
        )
        for shelf_idx, cells in sorted(
            {
                **{int(shelf.shelf_idx): [] for shelf in existing_shelves},
                **cells_by_shelf,
            }.items()
        )
    ]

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

    in_service = [
        grid_key
        for grid_key, cell in existing_cells.items()
        if not _is_placeholder(cell)
        and cell.status not in (CellStatus.DISABLED, CellStatus.MAINTENANCE)
    ]
    in_service_matched = sum(1 for grid_key in in_service if grid_key in match.matched)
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
            over_threshold=abs(median(changes.values()))
            > DECISION_SHELF_DEPTH_CHANGE_MM,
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
    clamped_cells = [
        ClampedCell(
            shelf_idx=grid_key[0],
            cell_idx=grid_key[1],
            shortfall_mm=shortfall_mm,
            is_new=grid_key in match.new_cells,
            over_threshold=shortfall_mm > Z_REACH_CLAMP_MAX_MM,
            # At the limit, not past it: a z stored deeper (a shelf rescan does not clamp) was
            # never accepted at the limit by anyone.
            accepted=grid_key in existing_cells
            and abs(
                _carried_z_mm(existing_cells[grid_key].calibration_point, stage_mm)
                - z_max_mm
            )
            <= Z_REACH_ACCEPTED_MM,
        )
        for grid_key, shortfall_mm in sorted(shortfalls.items())
    ]
    # A marker that still blesses the live value on a side that is not following: its pins moved.
    changed_pins = list(
        dict.fromkeys(
            (
                *frame.taught.xy_changed_pins,
                *(() if z_source is not None else frame.taught.z_changed_pins),
            )
        )
    )
    shift_over = common_shift is not None and (
        max(abs(common_shift[0]), abs(common_shift[1])) > DECISION_COMMON_XY_SHIFT_MM
    )
    reasons = [
        reason
        for reason, applies in (
            (REASON_COMMON_XY_SHIFT, shift_over),
            (
                REASON_SHELF_DEPTH_CHANGE,
                any(change.over_threshold for change in shelf_depth_changes),
            ),
            (
                REASON_Z_REACH_SHORTFALL,
                any(
                    cell.over_threshold and not cell.is_new and not cell.accepted
                    for cell in clamped_cells
                ),
            ),
            (REASON_MANUAL_CELL_REPLACED, any(cell.replaced for cell in manual_cells)),
            (
                REASON_FEW_CELLS_MATCHED,
                in_service_matched < DECISION_MIN_MATCHED_FRACTION * len(in_service),
            ),
            (REASON_GEOMETRY_PINS_CHANGED, len(changed_pins) > 0),
        )
        if applies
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
        matched_count=len(match.matched),
        in_service_count=len(in_service),
        in_service_matched_count=in_service_matched,
        consensus_offset_x_mm=None if consensus is None else consensus.offset_x_mm,
        consensus_offset_y_mm=None if consensus is None else consensus.offset_y_mm,
        consensus_sample_count=0 if consensus is None else consensus.sample_count,
        consensus_consistent=consensus is not None and consensus.is_consistent,
        common_shift_x_mm=None if common_shift is None else common_shift[0],
        common_shift_y_mm=None if common_shift is None else common_shift[1],
        common_shift_over_threshold=shift_over,
        shelf_depth_changes=shelf_depth_changes,
        depth_outliers=depth_outliers,
        clamped_cells=clamped_cells,
        manual_cells=manual_cells,
        new_cells=new_cells,
        new_shelves=list(match.new_shelves),
        missing_cells=[
            CellRef(shelf_idx=key[0], cell_idx=key[1]) for key in match.missing_cells
        ],
        missing_shelves=list(match.missing_shelves),
        movers=movers,
        unreachable_cells=unreachable,
        changed_pins=changed_pins,
        decision_required=len(reasons) > 0,
        reasons=reasons,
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
        decision_required=report.decision_required,
        reasons=tuple(reasons),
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
