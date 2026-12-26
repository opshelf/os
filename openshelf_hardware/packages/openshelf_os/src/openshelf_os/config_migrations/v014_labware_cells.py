"""Schema 13 → 14: labware bins become Labware cells, and the cherry picker drops `slots_reversed`.

A labware bin was a bin record whose tray carried one cherry picker rack, marked by `kind` (regular
or labware) or, later, `type` (multi_item or labware). A rack's tray is now stored like any single
item, in a cell of type Labware (storage.labware_cells), so each labware bin's home cell joins that
list and the bin is dropped; the database migration moves its rack into the cell as an item. Every
other bin was a multi-item bin, and only loses its `kind` or `type`.

Slot 1 now always sits over the first cell of the cherry picker's shelf, the cells counting up with
the slots. A robot that had `slots_reversed` set True docks each slot's rack under the opposite cell
from before, so the change entry says which value was dropped.
"""

from __future__ import annotations

import copy
from typing import Any


def _move_labware_bins(migrated: dict[str, Any]) -> list[str]:
    """Move each labware bin's home into storage.labware_cells and drop the bin; strip `kind` and
    `type` from every other bin. Returns the changed key paths."""
    storage = migrated.get("storage")
    bins = storage.get("bins") if isinstance(storage, dict) else None
    if not isinstance(bins, list):
        return []

    changes: list[str] = []
    kept: list[Any] = []
    labware_cells: list[Any] = list(storage.get("labware_cells") or [])
    for index, entry in enumerate(bins):
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        kind = entry.pop("kind", None)
        bin_type = entry.pop("type", None)
        is_labware = "labware" in (kind, bin_type)
        if is_labware and isinstance(entry.get("home_location"), dict):
            home = dict(entry["home_location"])
            if home not in labware_cells:
                labware_cells.append(home)
            changes.append(f"storage.bins[{index}] (labware) -> storage.labware_cells")
            continue
        if kind is not None:
            changes.append(f"storage.bins[{index}].kind removed")
        if bin_type is not None:
            changes.append(f"storage.bins[{index}].type removed")
        kept.append(entry)
    storage["bins"] = kept
    if labware_cells:
        storage["labware_cells"] = labware_cells
    return changes


def _drop_slots_reversed(migrated: dict[str, Any]) -> list[str]:
    """Remove robot.cherry_picker.slots_reversed. Returns the changed key paths."""
    robot = migrated.get("robot")
    cherry_picker = robot.get("cherry_picker") if isinstance(robot, dict) else None
    if not isinstance(cherry_picker, dict) or "slots_reversed" not in cherry_picker:
        return []
    value = cherry_picker.pop("slots_reversed")
    return [f"robot.cherry_picker.slots_reversed removed (was {value}; slot 1 is over the first cell)"]


def migrate(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a migrated copy and changed key paths, preserving unrelated/unknown fields."""
    migrated = copy.deepcopy(config)
    changes = _move_labware_bins(migrated)
    changes.extend(_drop_slots_reversed(migrated))
    return migrated, changes
