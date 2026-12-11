"""Recorded laser calibration runs as the real objects the apply functions take.

`fixtures/laser-recalibration-replay.json` holds grids, scan config subsets and scan
runs pulled from lb4a-9 and lb4a-6 (row formats under its "_about" key). Everything
returned here is built fresh on each call, so a test may mutate it.

Not in the record, so made up here: cell dimensions, shelf divider width, the scalar
fields of `ScanAnalysisResult`, and the shelf centre and width (taken from the recorded
cells the way `build_detected_shelves` does). The tool block is not a pull either: the
fixture builder wrote it by hand (see `tool_parameters`).

Server tests import this by path:

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "openshelf_os" / "tests"))
    import laser_replay
"""

from __future__ import annotations

import copy
import functools
import json
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from openshelf_os.config.laser_scan import LaserScanConfig
from openshelf_os.config_migrations import runner
from openshelf_os.laser_calibration.defaults import (
    EXPECTED_HOLE_HEIGHT_MM,
    EXPECTED_HOLE_WIDTH_MM,
    LASER_SAMPLE_SETTLE_MS,
    LASER_SAMPLES_PER_POINT,
    MIN_HORIZONTAL_WALL_COVERAGE_MM,
    MIN_VERTICAL_WALL_COVERAGE_MM,
    WALL_DEPTH_TOLERANCE_MM,
)
from openshelf_os.laser_calibration.scan import (
    ScanAnalysisResult,
    ScanBounds,
    ScanDetectedCell,
    ScanDetectedShelf,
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

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "laser-recalibration-replay.json"
SIDES = {"front": StorageModuleSide.FRONT, "back": StorageModuleSide.BACK}

# Non-zero and non-default, so a test can tell a kept value from a rebuilt one
# (a rebuilt cell is 0x0x0, a rebuilt shelf has divider_width 8.0).
CELL_DIMENSIONS = {"length": 400.0, "width": 105.0, "height": 120.0}
SHELF_DIVIDER_WIDTH_MM = 12.0

# The recorded machines ran schema 11: the laser read 10x small and every z model was
# fitted on those readings. The schema-12 step is what gives such a model its gain.
RECORDED_SCHEMA_VERSION = 11
RECORDED_DISTANCE_SCALE_MM = 0.001
MIGRATED_WALL_DEPTH_GAIN = 0.1
Z_MODEL_KEYS = (
    "front_wall_depth_to_gripper_z_model",
    "back_wall_depth_to_gripper_z_model",
)

CANDIDATE_KEYS = (
    "x_min",
    "x_max",
    "y_min",
    "y_max",
    "row_count",
    "wall_depth_mm",
    "wall_sample_count",
)
DETECTED_KEYS = (
    "shelf_idx",
    "cell_idx",
    "center_x_mm",
    "center_y_mm",
    "tool_x_mm",
    "tool_y_mm",
    "width_mm",
    "height_mm",
    "point_count",
    "bbox_x_min",
    "bbox_x_max",
    "bbox_y_min",
    "bbox_y_max",
)


@functools.cache
def _fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _record(machine: str, section: str, name: str) -> Any:
    entries = _fixture()[machine][section]
    if name not in entries:
        raise KeyError(f"{machine} has no {section} entry {name!r}: {sorted(entries)}")
    return entries[name]


def names(machine: str, section: str) -> list[str]:
    """Entry names of one section ("grids", "runs" or "scan_config") of a machine."""
    return list(_fixture()[machine][section])


def tool_parameters(machine: str) -> dict[str, float]:
    """The machine's tool block: stage extensions, z extensions, rotations, z axis limit.

    Written by hand in the fixture builder, because the pulls carry no tool parameters.
    lb4a-9 has ROTATION_FRONT/BACK, Z_EXTENSION_PICK/PLACE, STAGE_EXTENSION_SHELF_FRONT/BACK
    and z_axis_limit_mm; lb4a-6 only Z_EXTENSION_PLACE and the two stage extensions.
    """
    return dict(_fixture()[machine]["tool"])


def build_grid(machine: str, grid: str, *, filename: str = "") -> StorageGrid:
    """A recorded grid, with statuses, hand-set flags and z stamps as recorded.

    Every cell gets CELL_DIMENSIONS and no item, every shelf SHELF_DIVIDER_WIDTH_MM.
    `filename` is where `save()` writes; leave it empty for a grid that is never saved.
    """
    record = _record(machine, "grids", grid)
    modules: dict[StorageModuleSide, list[Shelf]] = {}

    for side_name, side in SIDES.items():
        side_number = 0 if side == StorageModuleSide.FRONT else 1
        modules[side] = [
            Shelf(
                shelf_idx=int(shelf_idx),
                divider_width=SHELF_DIVIDER_WIDTH_MM,
                cells=[
                    Cell(
                        cell_idx=int(cell_idx),
                        status=CellStatus(status),
                        item=None,
                        calibration_point=CalibrationCoordinate(
                            x=float(x_mm),
                            y=float(y_mm),
                            z_offset=float(z_offset_mm),
                            s=side_number,
                            z_captured_at_stage_mm=(
                                None if stamp_mm is None else float(stamp_mm)
                            ),
                        ),
                        dimensions=Dimensions(**CELL_DIMENSIONS),
                        is_manual=bool(is_manual),
                    )
                    for (
                        cell_idx,
                        x_mm,
                        y_mm,
                        z_offset_mm,
                        is_manual,
                        status,
                        stamp_mm,
                    ) in rows
                ],
            )
            for shelf_idx, rows in record[side_name].items()
        ]

    return StorageGrid(
        front_module=modules[StorageModuleSide.FRONT],
        back_module=modules[StorageModuleSide.BACK],
        filename=filename,
    )


def build_scan_config(machine: str, config: str) -> LaserScanConfig:
    """A recorded scan config subset, taken through the real schema 11 -> 12 migration.

    Validating the subset directly would give each z model the default gain 1.0 on an
    intercept fitted at 0.1, which puts every cell about 89mm deep.
    """
    migrated, _ = runner.migrate_config(
        {
            "schema_version": RECORDED_SCHEMA_VERSION,
            "robot": {
                "tool": {"laser": {"distance_scale_mm": RECORDED_DISTANCE_SCALE_MM}},
                "grid": {
                    "scan": copy.deepcopy(_record(machine, "scan_config", config))
                },
            },
        }
    )
    scan = migrated["robot"]["grid"]["scan"]

    for key in Z_MODEL_KEYS:
        model = scan.get(key)
        if (
            model is not None
            and model.get("wall_depth_gain") != MIGRATED_WALL_DEPTH_GAIN
        ):
            raise ValueError(
                f"{machine} {config} {key}: the migration left no 0.1 gain"
            )

    return LaserScanConfig.model_validate(scan)


def build_analysis(machine: str, run: str, run_dir: Path) -> ScanAnalysisResult:
    """A recorded scan run, with its candidates written where the apply reads them.

    Writes `<run_dir>/<machine>-<run>/metadata.json` holding the sweep candidates (wall
    depths in true millimetres), so `build_candidate_lookup_by_cell` and
    `wall_depths_by_cell` run on it unpatched. Shelves and cells keep the indices the
    machine gave them.

    A detected row's first column (the candidate whose fine scan found the cell) is not
    used: the apply looks a cell's depth up by position, which on lb4a-6 back_2 B1:0
    picks a neighbouring candidate 3.8mm deeper.
    """
    record = _record(machine, "runs", run)
    side = SIDES[record["side"]]

    metadata_path = Path(run_dir) / f"{machine}-{run}" / "metadata.json"
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps(
            {
                "candidates": [
                    dict(zip(CANDIDATE_KEYS, row, strict=True))
                    for row in record["candidates"]
                ]
            }
        ),
        encoding="utf-8",
    )

    cells_by_shelf: dict[int, list[ScanDetectedCell]] = {}
    seen: set[tuple[int, int]] = set()

    for row in record["detected"]:
        cell = ScanDetectedCell(**dict(zip(DETECTED_KEYS, row[1:], strict=True)))
        key = (cell.shelf_idx, cell.cell_idx)
        if key in seen:
            raise ValueError(f"{machine} {run}: two detections share {key}")
        seen.add(key)
        cells_by_shelf.setdefault(cell.shelf_idx, []).append(cell)

    shelves = [
        ScanDetectedShelf(
            shelf_idx=shelf_idx,
            center_y_mm=sum(cell.center_y_mm for cell in cells) / len(cells),
            shelf_width_mm=sum(cell.width_mm for cell in cells),
            cells=sorted(cells, key=lambda cell: cell.cell_idx),
        )
        for shelf_idx, cells in sorted(cells_by_shelf.items())
    ]
    scan_defaults = LaserScanConfig()
    point_count = sum(int(row[9]) for row in record["detected"])

    return ScanAnalysisResult(
        run_id=f"{machine}-{run}",
        side=side,
        bounds=ScanBounds(
            x_min=getattr(scan_defaults, f"{record['side']}_bounds_x_min_mm"),
            x_max=getattr(scan_defaults, f"{record['side']}_bounds_x_max_mm"),
            y_min=getattr(scan_defaults, f"{record['side']}_bounds_y_min_mm"),
            y_max=getattr(scan_defaults, f"{record['side']}_bounds_y_max_mm"),
        ),
        step_mm=scan_defaults.fine_scan_step_mm,
        samples_per_point=LASER_SAMPLES_PER_POINT,
        settle_ms=LASER_SAMPLE_SETTLE_MS,
        wall_depth_mm=float(
            median(row[5] for row in record["candidates"] if row[5] is not None)
        ),
        wall_depth_tolerance_mm=WALL_DEPTH_TOLERANCE_MM,
        expected_hole_width_mm=EXPECTED_HOLE_WIDTH_MM,
        expected_hole_height_mm=EXPECTED_HOLE_HEIGHT_MM,
        min_vertical_wall_coverage_mm=MIN_VERTICAL_WALL_COVERAGE_MM,
        min_horizontal_wall_coverage_mm=MIN_HORIZONTAL_WALL_COVERAGE_MM,
        total_points=point_count,
        valid_points=point_count,
        raw_scan_path="",
        metadata_path=str(metadata_path),
        shelves=shelves,
        created_at=datetime.fromisoformat(record["created_at"]),
    )
