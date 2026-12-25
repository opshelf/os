"""What is known about storage cells beyond the grid file: blocks, stale positions, notes."""

from __future__ import annotations

import logging
from typing import Any, Iterable, Optional, cast

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

import openshelf_os.common as common
from openshelf_os.storage import CellStatus, StorageGrid
from openshelf_os_server.database.models import Item, ItemLocation, StorageCellState
from openshelf_os_server.settings import get_config_path, get_root_config

logger = logging.getLogger(__name__)

CellKey = tuple[str, int, int]

BLOCK_TRAY_OUT = "tray_out"

OUT_OF_SERVICE = (CellStatus.MAINTENANCE, CellStatus.DISABLED)


def storage_grid() -> StorageGrid:
    """The running robot's storage grid, or the configured grid file when no robot runs."""
    import openshelf_os_server.core.robot as robot_core  # noqa: PLC0415 (imports this module)

    grid = getattr(getattr(robot_core.robot_worker, "_robot", None), "_grid", None)
    if grid is not None:
        return grid
    return StorageGrid.load_from_file(common.resolve_grid_path(get_root_config(), get_config_path()))


def grid_cells(grid: Any) -> dict[CellKey, Any]:
    return {
        (side, int(shelf.shelf_idx), int(cell.cell_idx)): cell
        for side in ("front_module", "back_module")
        for shelf in getattr(grid, side)
        for cell in shelf.cells
    }


def out_of_service_cell_locations() -> set[CellKey]:
    """Cells the grid marks as under maintenance or disabled; none when it cannot be read."""
    try:
        cells = grid_cells(storage_grid())
    except Exception as exc:
        # A machine without a storage grid has no cell to hold back.
        logger.info("Storage grid unavailable for the cell status check: %s", exc)
        return set()
    return {key for key, cell in cells.items() if cell.status in OUT_OF_SERVICE}


def state_key(row: StorageCellState) -> CellKey:
    return row.side, row.shelf_idx, row.cell_idx


async def cell_states(session: AsyncSession) -> dict[CellKey, StorageCellState]:
    return {state_key(row): row for row in (await session.scalars(select(StorageCellState))).all()}


async def cell_state(session: AsyncSession, key: CellKey) -> Optional[StorageCellState]:
    side, shelf_idx, cell_idx = key
    return await session.scalar(
        select(StorageCellState).where(
            StorageCellState.side == side,
            StorageCellState.shelf_idx == shelf_idx,
            StorageCellState.cell_idx == cell_idx,
        )
    )


async def ensure_cell_state(session: AsyncSession, key: CellKey) -> StorageCellState:
    """The cell's state row, added to the session when the cell has none yet."""
    row = await cell_state(session, key)
    if row is None:
        row = StorageCellState(
            side=key[0], shelf_idx=key[1], cell_idx=key[2], position_stale=False, expected_shift_mm=0.0
        )
        session.add(row)
        await session.flush()
    return row


async def cell_item(session: AsyncSession, key: CellKey) -> Optional[Item]:
    """The item recorded in the cell."""
    side, shelf_idx, cell_idx = key
    return await session.scalar(
        select(Item)
        .join(ItemLocation, ItemLocation.item_id == Item.id)
        .where(
            ItemLocation.side == side,
            ItemLocation.shelf_idx == shelf_idx,
            ItemLocation.cell_idx == cell_idx,
        )
    )


async def stale_cell_locations(session: AsyncSession) -> set[CellKey]:
    """Cells whose taught position no longer matches the trays; the robot must not move there."""
    return {
        state_key(row)
        for row in await session.scalars(select(StorageCellState).where(StorageCellState.position_stale.is_(True)))
    }


async def blocked_cell_locations(session: AsyncSession) -> set[CellKey]:
    """Cells an operator marked occupied, and cells whose tray is outside the machine."""
    return {
        state_key(row)
        for row in await session.scalars(select(StorageCellState).where(StorageCellState.block.is_not(None)))
    }


async def ungrippable_cell_locations(session: AsyncSession) -> set[CellKey]:
    """Cells the gripper cannot be tried on: no tray there, or not where the grid says."""
    return {
        state_key(row)
        for row in await session.scalars(
            select(StorageCellState).where(
                or_(StorageCellState.position_stale.is_(True), StorageCellState.block == BLOCK_TRAY_OUT)
            )
        )
    }


async def ensure_cell_position_current(session: AsyncSession, key: CellKey) -> None:
    """Refuse a request that would move the robot to a cell whose position is stale."""
    if key in await stale_cell_locations(session):
        from openshelf_os_server.errors import api_error  # noqa: PLC0415

        raise api_error(409, "cell_needs_recalibration", "")


async def ensure_cell_tray_home(session: AsyncSession, key: CellKey) -> None:
    """Refuse to fetch an item whose tray is not on its shelf."""
    state = await cell_state(session, key)
    if state is not None and state.block == BLOCK_TRAY_OUT:
        from openshelf_os_server.errors import api_error  # noqa: PLC0415

        raise api_error(409, "cell_tray_out", "")


async def mark_positions_current(session: AsyncSession, keys: Iterable[CellKey]) -> bool:
    """Record that these cells were taught again; whether any of them was stale."""
    changed = 0
    for side, shelf_idx, cell_idx in keys:
        result = await session.execute(
            update(StorageCellState)
            .where(
                StorageCellState.side == side,
                StorageCellState.shelf_idx == shelf_idx,
                StorageCellState.cell_idx == cell_idx,
                StorageCellState.position_stale.is_(True),
            )
            .values(position_stale=False, expected_shift_mm=0.0)
        )
        changed += cast(CursorResult, result).rowcount
    await session.commit()
    return changed > 0
