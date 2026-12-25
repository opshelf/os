"""Schema 13 → 14: the fridge is the whole back side, with one stage reach.

`demo.fridge.cells` named the fridge cells and gave each its own stage extension, while
calibration used STAGE_EXTENSION_SHELF_BACK. An enabled fridge keeps the reach its picks used:
the smallest one, when they differ, because reaching too far is the unsafe side.
"""

from __future__ import annotations

import copy
from typing import Any

# Configs from before the module side rename may still say right_module here.
_BACK_SIDES = ("back_module", "right_module")


def _child(node: Any, key: str) -> Any:
    return node.get(key) if isinstance(node, dict) else None


def migrate(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a migrated copy and changed key paths, preserving unrelated/unknown fields."""
    migrated = copy.deepcopy(config)
    fridge = _child(_child(migrated, "demo"), "fridge")
    if not isinstance(fridge, dict) or "cells" not in fridge:
        return migrated, []

    cells = fridge.pop("cells")
    changes = ["demo.fridge.cells removed (the fridge is the whole back side)"]
    parameters = _child(_child(_child(migrated, "robot"), "tool"), "parameters")
    extensions = sorted(
        {
            float(cell["stage_extension_mm"])
            for cell in (cells if isinstance(cells, list) else [])
            if _child(_child(cell, "location"), "side") in _BACK_SIDES
            and _child(cell, "stage_extension_mm") is not None
        }
    )
    if fridge.get("enabled") is not True or not extensions or not isinstance(parameters, dict):
        return migrated, changes

    previous = parameters.get("STAGE_EXTENSION_SHELF_BACK")
    if previous != extensions[0]:
        parameters["STAGE_EXTENSION_SHELF_BACK"] = extensions[0]
        differ = f"; the fridge cells had {extensions}" if len(extensions) > 1 else ""
        changes.append(
            f"robot.tool.parameters.STAGE_EXTENSION_SHELF_BACK {previous} -> {extensions[0]} "
            f"(the reach of the fridge picks{differ})"
        )
    return migrated, changes
