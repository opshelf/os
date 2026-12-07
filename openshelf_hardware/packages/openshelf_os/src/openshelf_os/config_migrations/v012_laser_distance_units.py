"""Schema 11 → 12: read the tool laser in true millimetres, keeping every gripper z unchanged.

The W9308 (60-140mm) reports absolute distance in 0.01mm counts, but every config decoded it
at 0.001mm, so readings were 10x small (lb5-1 stage step test, 2026-12-07: 0.101 per mm of
travel). The scale becomes 0.01.

Each wall-depth z model was fitted against the 10x-small readings: z = wall + intercept + ...
With true readings and that 1:1 model, every cell would land ~9 x wall (~89mm) deeper. No
per-device reference wall depth is stored in config, and recorded runs put per-cell wall
depths 2-10mm apart, so shifting the intercept to hold z at one depth would still move the
other cells by millimetres. Instead the model keeps the gain it was fitted with: 0.1mm of z
per true mm of wall, which reproduces today's z for every cell at every depth. An operator
moves a machine to the 1:1 model explicitly (see `LaserScanZOffsetModelConfig`).
"""

from __future__ import annotations

import copy
import math
from typing import Any

LEGACY_DISTANCE_SCALE_MM = 0.001
DISTANCE_SCALE_MM = 0.01
# z mm per true wall mm that a model fitted on legacy readings applied: 0.001 / 0.01.
LEGACY_WALL_DEPTH_GAIN = 0.1
Z_MODEL_KEYS = ("front_wall_depth_to_gripper_z_model", "back_wall_depth_to_gripper_z_model")


def _child(node: Any, key: str) -> Any:
    return node.get(key) if isinstance(node, dict) else None


def migrate(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a migrated copy and changed key paths, preserving unrelated/unknown fields."""
    migrated = copy.deepcopy(config)
    robot = _child(migrated, "robot")
    laser = _child(_child(robot, "tool"), "laser")

    # An absent key or block decoded at the old 0.001 default.
    scale = _child(laser, "distance_scale_mm")
    if scale is not None and (isinstance(scale, bool) or not isinstance(scale, (int, float))):
        raise ValueError("robot.tool.laser.distance_scale_mm must be a number; reconcile before migrating")
    if scale is not None and math.isclose(float(scale), DISTANCE_SCALE_MM, rel_tol=1e-9):
        # Already true millimetres, so any model was fitted on true readings.
        return migrated, []
    if scale is not None and not math.isclose(float(scale), LEGACY_DISTANCE_SCALE_MM, rel_tol=1e-9):
        raise ValueError(
            "robot.tool.laser.distance_scale_mm is neither the legacy nor the true-millimetre "
            "scale; reconcile it with the laser's register unit before migrating"
        )

    changes: list[str] = []
    if isinstance(laser, dict):
        laser["distance_scale_mm"] = DISTANCE_SCALE_MM
        changes.append("robot.tool.laser.distance_scale_mm: legacy -> 0.01 (true millimetres)")

    grid = _child(robot, "grid")
    scan = _child(grid, "scan")
    if not isinstance(scan, dict):
        return migrated, changes

    for key in Z_MODEL_KEYS:
        model = scan.get(key)
        if model is None:
            continue
        if not isinstance(model, dict):
            raise ValueError(f"robot.grid.scan.{key} must be an object when present")
        if "wall_depth_gain" in model:
            continue
        model["wall_depth_gain"] = LEGACY_WALL_DEPTH_GAIN
        changes.append(f"robot.grid.scan.{key}.wall_depth_gain set to 0.1 (keeps fitted z)")
    return migrated, changes
