"""The shelf assigned to the cherry picker: one whole front-module shelf (robot.cherry_picker.
shelf_idx), whose cells hold the trays the cherry picker works on rather than storage. By default
it is the top front shelf, the one with the largest index (assign_default_shelf).

Every cell of the shelf must be of bin type Empty (storage.empty_cells) before it is assigned, and
stays Empty while it is. While a shelf is assigned and the cherry picker enabled, its cells are
reserved like tray homes (reserved_bin_locations): automatic storage skips them and an ordinary
store into one is refused.
The reservation is a set of cells, so edits that would change the shelf's cells or renumber it
are refused while it is assigned (ensure_grid_edit_allowed)."""

from __future__ import annotations

import logging

from openshelf_os import common
from openshelf_os.config.root import RootConfig
from openshelf_os.config.settings import StorageBinLocationSettings
from openshelf_os.storage import StorageGrid, StorageModuleSide
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openshelf_os_server.database.models import ItemLocation, Rack, StorageBin
from openshelf_os_server.errors import api_error
from openshelf_os_server.settings import (
    get_config_path,
    get_root_config,
    update_root_config,
)

LOG = logging.getLogger(__name__)

# The cherry picker is mounted over the front module.
CHERRY_PICKER_SIDE = StorageModuleSide.FRONT


def cherry_picker_shelf(config: RootConfig | None = None) -> int | None:
    """The front-module shelf assigned to the cherry picker, or None when none is assigned or
    the cherry picker is disabled. Reads the live config unless `config` is given."""
    settings = (config or get_root_config()).robot.cherry_picker
    if not settings.enabled:
        return None
    return settings.shelf_idx


def is_cherry_picker_shelf(side: str, shelf_idx: int) -> bool:
    """Whether (`side`, `shelf_idx`) is the shelf assigned to the cherry picker."""
    assigned = cherry_picker_shelf()
    return assigned is not None and side == CHERRY_PICKER_SIDE.value and shelf_idx == assigned


def laser_run_scans_front(mode: str, side: StorageModuleSide | None) -> bool:
    """Whether a laser calibration run of `mode` on `side` scans the front module, under the
    cherry picker: a module run ("all", "both") or any run on the front side."""
    return mode in ("all", "both") or side == CHERRY_PICKER_SIDE


def current_grid() -> StorageGrid:
    """The robot's storage grid: the running robot's own copy, or the grid file without one."""
    import openshelf_os_server.core.robot as robot_core

    robot = getattr(robot_core.robot_worker, "_robot", None)
    grid = getattr(robot, "_grid", None)
    if grid is not None:
        return grid
    return StorageGrid.load_from_file(common.resolve_grid_path(get_root_config(), get_config_path()))


def shelf_cell_locations(grid: StorageGrid, shelf_idx: int) -> set[tuple[str, int, int]]:
    """Every cell of front-module shelf `shelf_idx` in `grid`, as (side, shelf, cell). Empty
    when the grid has no such shelf."""
    try:
        shelf = grid.get_shelf(CHERRY_PICKER_SIDE, shelf_idx)
    except IndexError:
        return set()
    return {(CHERRY_PICKER_SIDE.value, shelf_idx, cell.cell_idx) for cell in shelf.cells}


def empty_cell_locations(config: RootConfig | None = None) -> set[tuple[str, int, int]]:
    """The cells of bin type Empty, as (side, shelf, cell). Reads the live config unless
    `config` is given."""
    return {
        (cell.side, cell.shelf_idx, cell.cell_idx)
        for cell in (config or get_root_config()).storage.empty_cells
    }


def labware_cell_locations(config: RootConfig | None = None) -> set[tuple[str, int, int]]:
    """The cells of bin type Labware, as (side, shelf, cell): the only cells a cherry picker
    rack's tray is stored in, and the only ones it docks from. Reads the live config unless
    `config` is given."""
    return {
        (cell.side, cell.shelf_idx, cell.cell_idx)
        for cell in (config or get_root_config()).storage.labware_cells
    }


def add_empty_cells(draft: RootConfig, cells: set[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """Make `cells` of bin type Empty in `draft`, skipping any already Empty, any Labware cell
    and any that is a bin's home. Returns the cells added, in order."""
    homes = {
        (entry.home_location.side, entry.home_location.shelf_idx, entry.home_location.cell_idx)
        for entry in draft.storage.bins
    }
    added = sorted(cells - empty_cell_locations(draft) - labware_cell_locations(draft) - homes)
    draft.storage.empty_cells.extend(
        StorageBinLocationSettings(side=side, shelf_idx=shelf, cell_idx=cell) for side, shelf, cell in added
    )
    return added


def top_shelf_idx(grid: StorageGrid) -> int | None:
    """The top front-module shelf of `grid` with any cells, the one with the largest index:
    the cherry picker's default shelf. None when the front module has no cells."""
    shelves = [shelf.shelf_idx for shelf in grid.front_module if shelf.cells]
    return max(shelves) if shelves else None


async def assign_default_shelf(session: AsyncSession, grid: StorageGrid) -> int | None:
    """At startup, give an enabled cherry picker with no shelf the top front shelf, making its
    cells Empty, and save both to the config. Unlike an assignment from the API, the cells need
    not be Empty already: only an item stored on the shelf or a bin's home there stops it.

    For a cherry picker that already has a shelf, make any of its cells that are not yet Empty
    Empty (a shelf assigned before Empty cells existed). Returns the shelf newly assigned, or
    None when none was: the cherry picker is disabled, already has a shelf, or the top shelf
    cannot be taken (logged, see shelf_assignment_refusal). The caller pushes the reserved
    cells to the robot."""
    settings = get_root_config().robot.cherry_picker
    if not settings.enabled:
        return None
    if settings.shelf_idx is not None:
        _backfill_empty_cells(grid, settings.shelf_idx)
        return None
    top = top_shelf_idx(grid)
    if top is None:
        LOG.warning("The cherry picker has no shelf, and the grid has no front shelf to give it")
        return None
    refusal = await shelf_assignment_refusal(session, grid, top, require_empty=False)
    if refusal is not None:
        LOG.warning("The cherry picker was not given the top front shelf %s: %s", top, refusal)
        return None
    cells = shelf_cell_locations(grid, top)

    def apply(draft: RootConfig) -> None:
        """Set the top shelf and make its cells Empty."""
        draft.robot.cherry_picker.shelf_idx = top
        add_empty_cells(draft, cells)

    update_root_config(apply)
    LOG.info("Assigned the top front shelf %s to the cherry picker, its cells Empty", top)
    return top


def _backfill_empty_cells(grid: StorageGrid, shelf_idx: int) -> None:
    """Make the cells of the assigned shelf `shelf_idx` Empty where they are not yet. Nothing
    is written when they all are."""
    missing = shelf_cell_locations(grid, shelf_idx) - empty_cell_locations()
    if not missing:
        return
    added: list[tuple[str, int, int]] = []

    def apply(draft: RootConfig) -> None:
        """Add the missing Empty cells."""
        added[:] = add_empty_cells(draft, missing)

    update_root_config(apply)
    LOG.info("Made %d cells of the cherry picker's shelf %s Empty: %s", len(added), shelf_idx, added)


# A rack whose dock_status is one of these is on the cherry picker's shelf, or may be: the
# shelf cannot change.
DOCK_STATUSES = ("docking", "docked", "undocking", "transfer_failed")


def slot_cells(grid: StorageGrid, shelf_idx: int, slot_count: int) -> dict[int, int] | None:
    """The cell of front shelf `shelf_idx` under each cherry picker slot, by slot id from 1:
    slot 1 over the shelf's first cell, counting up together. None unless the shelf has
    exactly one cell per slot."""
    cells = sorted(cell for _side, _shelf, cell in shelf_cell_locations(grid, shelf_idx))
    if not cells or len(cells) != slot_count:
        return None
    return {slot_id: cell for slot_id, cell in enumerate(cells, start=1)}


async def docked_bin_on_shelf(session: AsyncSession) -> bool:
    """Whether any rack's tray is docked under the cherry picker, moving to or from it, or lost
    on the way: while one is, the cherry picker's shelf must not change."""
    found = await session.scalar(
        select(Rack.id).where(Rack.dock_status.in_(DOCK_STATUSES)).limit(1)
    )
    return found is not None


def cherry_picker_cell_locations() -> set[tuple[str, int, int]]:
    """The cells of the shelf assigned to the cherry picker; empty when none is. A grid that
    cannot be read reserves nothing more, and is logged."""
    shelf_idx = cherry_picker_shelf()
    if shelf_idx is None:
        return set()
    try:
        grid = current_grid()
    except Exception as exc:
        LOG.warning("The grid could not be read for the cherry picker shelf", exc_info=exc)
        return set()
    return shelf_cell_locations(grid, shelf_idx)


def ensure_grid_edit_allowed(side: str, shelf_idx: int, *, at_or_above: bool = False) -> None:
    """Refuse with 409 cherry_picker_shelf_assigned a grid edit on the shelf assigned to the
    cherry picker, or with `at_or_above` (deleting a shelf renumbers those above it) on any
    shelf at or below it on its side."""
    assigned = cherry_picker_shelf()
    if assigned is None or side != CHERRY_PICKER_SIDE.value:
        return
    if shelf_idx == assigned or (at_or_above and shelf_idx <= assigned):
        raise api_error(409, "cherry_picker_shelf_assigned", "")


async def shelf_assignment_refusal(
    session: AsyncSession, grid: StorageGrid, shelf_idx: int, *, require_empty: bool = True
) -> str | None:
    """Why front-module shelf `shelf_idx` cannot be assigned to the cherry picker, as an error
    code, or None when it can: cherry_picker_shelf_not_found for a shelf the grid does not have
    or one with no cells, cherry_picker_shelf_in_use for one with an item stored in a cell or a
    tray's home, and with `require_empty` cherry_picker_shelf_not_empty_type for one with a
    cell whose bin type is not Empty."""
    cells = shelf_cell_locations(grid, shelf_idx)
    if not cells:
        return "cherry_picker_shelf_not_found"
    stored = await session.scalar(
        select(ItemLocation.id)
        .where(
            ItemLocation.side == CHERRY_PICKER_SIDE.value,
            ItemLocation.shelf_idx == shelf_idx,
        )
        .limit(1)
    )
    tray_home = await session.scalar(
        select(StorageBin.id)
        .where(
            StorageBin.active.is_(True),
            StorageBin.side == CHERRY_PICKER_SIDE.value,
            StorageBin.shelf_idx == shelf_idx,
        )
        .limit(1)
    )
    configured_home = any(
        entry.home_location.side == CHERRY_PICKER_SIDE.value
        and entry.home_location.shelf_idx == shelf_idx
        for entry in get_root_config().storage.bins
    )
    if stored is not None or tray_home is not None or configured_home:
        return "cherry_picker_shelf_in_use"
    if require_empty and not cells <= empty_cell_locations():
        return "cherry_picker_shelf_not_empty_type"
    return None


def push_cherry_picker_cells(robot: object) -> None:
    """Hand the running `robot` the cells of the cherry picker's shelf, the only cells a tray
    transfer may start or end in (Robot.set_cherry_picker_cell_locations). Pushed wherever the
    reserved cells are, since the assignment changes with them. Nothing for a robot without
    the setter."""
    setter = getattr(robot, "set_cherry_picker_cell_locations", None)
    if setter is not None:
        setter(cherry_picker_cell_locations())
