"""Schema 12 → 13: give the rotate motor an explicit rotate_loc.

A rotate motor without one now turns only at the ends of the X rotation window ("either").
"neither" keeps what every machine did before the setting existed: turn anywhere in it.
"""

from __future__ import annotations

import copy
from typing import Any

ROTATE_LOC_AS_BEFORE = "neither"


def _child(node: Any, key: str) -> Any:
    return node.get(key) if isinstance(node, dict) else None


def migrate(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a migrated copy and changed key paths, preserving unrelated/unknown fields."""
    migrated = copy.deepcopy(config)
    motors = _child(_child(_child(migrated, "robot"), "tool"), "motors")
    changes: list[str] = []
    for index, motor in enumerate(motors if isinstance(motors, list) else []):
        name = _child(motor, "motor_name")
        # The config model strips the name, so a padded one is still the rotate motor.
        if not isinstance(name, str) or name.strip() != "rotate":
            continue
        if motor.get("rotate_loc") is None:
            motor["rotate_loc"] = ROTATE_LOC_AS_BEFORE
            changes.append(
                f"robot.tool.motors[{index}].rotate_loc set to {ROTATE_LOC_AS_BEFORE} (turns as before)"
            )
    return migrated, changes
