"""Customer edits of the storage layout: cell status, hand moves, tray moves and conversions.

Items are recorded per cell, bins in the config, sizes in the grid file. This module keeps the
three in step; the robot learns the outcome through `sync_robot_cell_locations`.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from typing import Any, AsyncIterator, Literal, Optional
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import openshelf_os_server.core.robot as robot_core
from openshelf_os.common import OperatingMode
from openshelf_os.config.settings import StorageBinSettings
from openshelf_os.robot.commands import DeliverTrayCommand, ReturnTrayCommand
from openshelf_os.storage import CellStatus, Dimensions
from openshelf_os_server.core.bin_storage import (
    ACTIVE_STATES,
    BinStorageService,
    BinWorkflowConflict,
    TRAY_NEVER_LEFT_CODES,
    _bin_row_values,
    ensure_worker_homed_for_bin_motion,
    ensure_worker_queue_empty_for_bin_start,
    is_io_box_occupied,
    reserved_bin_barcodes,
    sync_robot_cell_locations,
)
from openshelf_os_server.core.cell_states import (
    BLOCK_MANUAL,
    BLOCK_TRAY_OUT,
    OUT_OF_SERVICE,
    CellKey,
    cell_item,
    cell_state,
    cell_states,
    ensure_cell_position_current,
    ensure_cell_state,
    grid_cells,
    storage_grid,
)
from openshelf_os_server.core.command_lifecycle import enqueue_internal
from openshelf_os_server.core.import_jobs import ImportJobService, mutation_lock
from openshelf_os_server.core.laser_auto_calibration import (
    LaserAutoCalibrationScope,
    is_laser_auto_calibration_running,
)
from openshelf_os_server.core.laser_auto_calibration.models import _configured_taught_status
from openshelf_os_server.core.manual_motion import ensure_no_tray_on_tool, robot_command_enqueue_guard
from openshelf_os_server.core.mock_robot import get_mock_robot_runtime, mock_storage_grid
from openshelf_os_server.database.models import (
    Item,
    ItemLocation,
    StorageBin,
    StorageBinItem,
    StorageBinWorkflow,
    StorageCellConversion,
    StorageCellState,
    User,
)
from openshelf_os_server.errors import CODE_MESSAGES, api_error, failure_detail
from openshelf_os_server.settings import get_operating_mode, get_root_config, update_root_config

logger = logging.getLogger(__name__)

# What the robot calls the tray it carries; a tray without an item has no barcode of its own.
EMPTY_TRAY_BARCODE = "__opshelf_empty_tray__"

# The worker refused these before the robot moved, so a tray it should have fetched is still home.
DELIVERY_NOT_STARTED_CODES = TRAY_NEVER_LEFT_CODES | {
    "cell_needs_recalibration",
    "io_box_occupied",
    "scale_unreadable",
}

MOVE_HISTORY_LIMIT = 50


@dataclass
class TrayMove:
    request_id: str
    state: Literal["moving", "completed", "failed"]
    error: Optional[str] = None
    # Restored when the tray turns out never to have left.
    previous_block: Optional[str] = None


# Only this process knows the move it queued: after a restart the command is gone, and where the
# tray is has to come from the operator.
_moves: OrderedDict[str, TrayMove] = OrderedDict()


def tray_move(request_id: str) -> Optional[TrayMove]:
    return _moves.get(request_id)


def _remember_move(move: TrayMove) -> TrayMove:
    _moves[move.request_id] = move
    while len(_moves) > MOVE_HISTORY_LIMIT:
        _moves.popitem(last=False)
    return move


@dataclass(frozen=True)
class Conversion:
    """A requested cell type and size; `barcode` and `compartments` describe a bin."""

    target: Literal["single", "bin"]
    dimensions: dict[str, float]
    same_outer_size: bool
    new_tray: Literal["home", "outside"]
    release_items: bool
    barcode: Optional[str] = None
    compartments: Optional[dict[str, int]] = None


def is_mock_mode() -> bool:
    return get_operating_mode() == OperatingMode.mock


def layout_grid() -> Any:
    return mock_storage_grid() if is_mock_mode() else storage_grid()


def has_size(dimensions: Any) -> bool:
    return min(dimensions.width, dimensions.height, dimensions.length) > 0


def has_real_position(cell: Any) -> bool:
    """Whether the cell was ever taught: a new one sits at the side's origin."""
    point = cell.calibration_point
    return point is not None and (float(point.x), float(point.y)) != (0.0, 0.0)


def fridge_cells() -> set[CellKey]:
    return {
        (entry.location.side, entry.location.shelf_idx, entry.location.cell_idx)
        for entry in get_root_config().demo.fridge.cells
    }


def shelf_keys(grid: Any, key: CellKey) -> list[CellKey]:
    return [other for other in grid_cells(grid) if other[:2] == key[:2]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def publish_layout_status() -> None:
    """Push a status snapshot, so every client sees the committed cell states."""
    if is_mock_mode():
        await get_mock_robot_runtime().publish_status()
        return
    worker = robot_core.robot_worker
    if worker is None:
        return
    try:
        await worker.get_status_snapshot(force_refresh=True)
    except Exception as exc:
        logger.warning("Failed to refresh robot status after a layout change: %s", exc, exc_info=exc)


@asynccontextmanager
async def layout_change(session: AsyncSession) -> AsyncIterator[None]:
    """Hold off robot commands and imports while the layout changes, and refuse the change when
    either is already under way."""
    async with mutation_lock():
        async with robot_command_enqueue_guard():
            try:
                await _ensure_machine_idle(session)
                await finish_pending_conversions(session)
                yield
            except BinWorkflowConflict as exc:
                raise api_error(409, exc.code, "", exc.params) from exc
    await publish_layout_status()


async def _ensure_machine_idle(session: AsyncSession) -> None:
    if is_mock_mode():
        if await get_mock_robot_runtime().has_active_commands():
            raise BinWorkflowConflict("robot_queue_busy")
    elif robot_core.robot_worker is not None:
        await ensure_worker_queue_empty_for_bin_start(robot_core.robot_worker)
    elif await is_laser_auto_calibration_running():
        raise BinWorkflowConflict("calibration_running")
    if await ImportJobService(session).open_job() is not None:
        raise BinWorkflowConflict("layout_import_active")


async def home_bin(session: AsyncSession, key: CellKey) -> Optional[StorageBin]:
    """The bin whose home is this cell."""
    side, shelf_idx, cell_idx = key
    return await session.scalar(
        select(StorageBin).where(
            StorageBin.active.is_(True),
            StorageBin.side == side,
            StorageBin.shelf_idx == shelf_idx,
            StorageBin.cell_idx == cell_idx,
        )
    )


async def _bin_workflows(session: AsyncSession, bin_id: int) -> list[StorageBinWorkflow]:
    return list(
        await session.scalars(
            select(StorageBinWorkflow).where(
                StorageBinWorkflow.bin_id == bin_id, StorageBinWorkflow.state.in_(ACTIVE_STATES)
            )
        )
    )


def _live_cell(key: CellKey) -> Any:
    """The running robot's own cell; it keeps an occupied status until told otherwise."""
    grid = getattr(getattr(robot_core.robot_worker, "_robot", None), "_grid", None)
    return None if grid is None else grid_cells(grid).get(key)


class StorageLayoutService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @cached_property
    def grid(self) -> Any:
        try:
            return layout_grid()
        except Exception as exc:
            logger.error("Storage grid load failed: %s", exc, exc_info=exc)
            raise api_error(500, "grid_load_failed", "") from exc

    def _cell(self, key: CellKey) -> Any:
        cell = grid_cells(self.grid).get(key)
        if cell is None:
            raise api_error(404, "cell_not_found", "")
        return cell

    async def _refuse_item(self, key: CellKey) -> None:
        if await cell_item(self.session, key) is not None:
            raise api_error(409, "cell_holds_item", "")

    # -- reading -----------------------------------------------------------

    async def cells(self) -> list[dict[str, Any]]:
        states = await cell_states(self.session)
        items = {
            (row.side, row.shelf_idx, row.cell_idx): item
            for row, item in (
                await self.session.execute(select(ItemLocation, Item).join(Item, Item.id == ItemLocation.item_id))
            ).all()
        }
        service = BinStorageService(self.session)
        bins = {
            (row.side, row.shelf_idx, row.cell_idx): await service.serialize_bin(row)
            for row in await self.session.scalars(select(StorageBin).where(StorageBin.active.is_(True)))
        }
        fridge = fridge_cells()
        return [
            self._serialize_cell(key, cell, states.get(key), items.get(key), bins.get(key), key not in fridge)
            for key, cell in grid_cells(self.grid).items()
        ]

    @staticmethod
    def _serialize_cell(
        key: CellKey,
        cell: Any,
        state: Optional[StorageCellState],
        item: Optional[Item],
        bin_payload: Optional[dict[str, Any]],
        robot_can_move_tray: bool,
    ) -> dict[str, Any]:
        block = None if state is None else state.block
        if cell.status in OUT_OF_SERVICE:
            status = cell.status.value
        else:
            status = "occupied" if item is not None or block == BLOCK_MANUAL else "available"
        return {
            "location": {"side": key[0], "shelf_idx": key[1], "cell_idx": key[2]},
            "type": "single" if bin_payload is None else "bin",
            "configured": has_size(cell.dimensions) and (is_mock_mode() or has_real_position(cell)),
            "dimensions": cell.dimensions.model_dump() if bin_payload is None else bin_payload["inner_dimensions"],
            "status": status,
            "note": None if state is None else state.note,
            "block": block,
            "position_stale": state is not None and state.position_stale,
            "robot_can_move_tray": robot_can_move_tray,
            "item": None if item is None else {"id": item.id, "barcode": item.barcode, "name": item.name},
            "bin": bin_payload,
        }

    # -- status, note and hand moves ----------------------------------------

    async def set_note(self, key: CellKey, note: Optional[str]) -> None:
        self._cell(key)
        state = await ensure_cell_state(self.session, key)
        state.note = note
        await self.session.commit()

    async def set_status(self, key: CellKey, status: str) -> None:
        cell = self._cell(key)
        item = await cell_item(self.session, key)
        tray = await home_bin(self.session, key)
        if status in {"available", "occupied"}:
            state = await cell_state(self.session, key)
            block = None if state is None else state.block
            if status == "available" and item is not None:
                raise api_error(409, "cell_holds_item", "")
            if status == "occupied" and tray is not None:
                raise api_error(409, "cell_holds_bin", "")
            if block == BLOCK_TRAY_OUT or (tray is not None and tray.status == "outside"):
                raise api_error(409, "cell_tray_out", "")
            is_manual = status == "occupied" and item is None
            if is_manual or block is not None:
                state = await ensure_cell_state(self.session, key)
                state.block = BLOCK_MANUAL if is_manual else None
                await self.session.commit()
            holds_something = item is not None or (tray is not None and tray.status == "at_home")
            grid_status = CellStatus.OCCUPIED if holds_something else CellStatus.AVAILABLE
        else:
            grid_status = CellStatus(status)
        if cell.status != grid_status:
            cell.status = grid_status
            _save_grid(self.grid)
        await sync_robot_cell_locations(self.session)

    async def record_item_out(self, key: CellKey) -> None:
        self._cell(key)
        side, shelf_idx, cell_idx = key
        await self.session.execute(
            delete(ItemLocation).where(
                ItemLocation.side == side,
                ItemLocation.shelf_idx == shelf_idx,
                ItemLocation.cell_idx == cell_idx,
            )
        )
        await self.session.commit()
        if (live := _live_cell(key)) is not None:
            live.clear()

    async def record_tray_move(self, key: CellKey, direction: Literal["out", "in"]) -> list[StorageBinWorkflow]:
        """Record a tray or bin a person moved. Returns the bin tasks this ended."""
        self._cell(key)
        await self._refuse_item(key)
        tray = await home_bin(self.session, key)
        if tray is not None:
            return await BinStorageService(self.session).set_status_by_hand(
                tray, "outside" if direction == "out" else "at_home"
            )
        state = await ensure_cell_state(self.session, key)
        state.block = BLOCK_TRAY_OUT if direction == "out" else None
        state.pending_request_id = None
        await self.session.commit()
        await sync_robot_cell_locations(self.session)
        return []

    # -- robot moves of an empty tray ---------------------------------------

    async def move_tray(
        self, key: CellKey, direction: Literal["deliver", "return"], placement_confirmed: bool
    ) -> TrayMove:
        cell = self._cell(key)
        await self._refuse_item(key)
        if await home_bin(self.session, key) is not None:
            raise api_error(409, "cell_holds_bin", "")
        if has_size(cell.dimensions) is False or not (is_mock_mode() or has_real_position(cell)):
            raise api_error(409, "cell_not_set_up", "")
        if key in fridge_cells():
            raise api_error(409, "tray_move_unsupported", "")
        await ensure_cell_position_current(self.session, key)
        state = await cell_state(self.session, key)
        is_out = state is not None and state.block == BLOCK_TRAY_OUT
        if direction == "deliver" and is_out:
            raise api_error(409, "cell_tray_out", "")
        if direction == "return" and is_out is False:
            raise api_error(409, "cell_tray_home", "")
        await self._ensure_io_box(direction, placement_confirmed)

        state = await ensure_cell_state(self.session, key)
        move = _remember_move(
            TrayMove(request_id=str(uuid4()), state="moving", previous_block=state.block)
        )
        if is_mock_mode():
            state.block = BLOCK_TRAY_OUT if direction == "deliver" else None
            await self.session.commit()
            get_mock_robot_runtime().set_bin_io_box_occupied(direction == "deliver")
            move.state = "completed"
            return move

        state.block = BLOCK_TRAY_OUT
        # Saved before the command is queued: a crash from here on leaves the cell blocked.
        state.pending_request_id = move.request_id
        await self.session.commit()
        await sync_robot_cell_locations(self.session)
        try:
            await enqueue_internal(robot_core.robot_worker, self._tray_command(key, cell, direction, move.request_id))
        except Exception as exc:
            state.block = move.previous_block
            state.pending_request_id = None
            await self.session.commit()
            await sync_robot_cell_locations(self.session)
            del _moves[move.request_id]
            code, message = failure_detail(exc, "enqueue_failed")
            raise api_error(409, code, message) from exc
        return move

    async def _ensure_io_box(self, direction: str, placement_confirmed: bool) -> None:
        occupied: Optional[bool]
        if is_mock_mode():
            occupied = get_mock_robot_runtime().is_bin_io_box_occupied()
        else:
            worker = robot_core.robot_worker
            if worker is None:
                raise api_error(409, "robot_not_running", "")
            ensure_worker_homed_for_bin_motion(worker)
            await ensure_no_tray_on_tool(worker)
            occupied = await is_io_box_occupied(worker)
        if direction == "deliver" and occupied:
            raise api_error(409, "io_box_occupied", "")
        # Without a scale (None) only the operator can tell that the tray is there; the robot
        # would otherwise close its gripper on nothing.
        if direction == "return" and (occupied is False or (occupied is None and placement_confirmed is False)):
            raise api_error(409, "io_box_empty", "")

    @staticmethod
    def _tray_command(
        key: CellKey, cell: Any, direction: str, request_id: str
    ) -> DeliverTrayCommand | ReturnTrayCommand:
        location = {"side": key[0], "shelf_idx": key[1], "cell_idx": key[2]}
        if direction == "deliver":
            return DeliverTrayCommand(
                request_id=request_id, barcode=EMPTY_TRAY_BARCODE, location=location, requires_empty_io_box=True
            )
        return ReturnTrayCommand(
            request_id=request_id,
            item={
                "barcode": EMPTY_TRAY_BARCODE,
                "name": "Empty tray",
                "dimensions": cell.dimensions.model_dump(),
                "location": location,
            },
        )

    async def handle_robot_result(self, payload: dict[str, Any]) -> bool:
        """Apply the result of a tray move; whether the event was one."""
        request_id = payload.get("request_id")
        state = (
            await self.session.scalar(
                select(StorageCellState).where(StorageCellState.pending_request_id == request_id)
            )
            if request_id
            else None
        )
        if state is None:
            # An empty tray is never inventory, even when nobody waits for its result any more.
            return payload.get("barcode") == EMPTY_TRAY_BARCODE
        succeeded = payload.get("message") == "success"
        code = payload.get("fault_code") or payload.get("code")
        is_home = (
            succeeded
            if payload.get("command") == "store_item"
            else succeeded is False and bool({code, payload.get("code")} & DELIVERY_NOT_STARTED_CODES)
        )
        move = _moves.get(str(request_id))
        if is_home:
            state.block = None if succeeded or move is None else move.previous_block
        else:
            state.block = BLOCK_TRAY_OUT
        state.pending_request_id = None
        await self.session.commit()
        await sync_robot_cell_locations(self.session)
        if move is not None:
            move.state = "completed" if succeeded else "failed"
            if succeeded is False:
                move.error = code if code in CODE_MESSAGES else "tray_move_interrupted"
        return True

    # -- conversions ---------------------------------------------------------

    async def check_conversion(self, key: CellKey, request: Conversion) -> Optional[StorageBin]:
        """Refuse a change that cannot be made; returns the bin it replaces."""
        self._cell(key)
        await self._refuse_item(key)
        tray = await home_bin(self.session, key)
        if request.target == "bin":
            await self._check_barcode(request.barcode, tray)
        if tray is not None:
            if any(w.state != "awaiting_operator" for w in await _bin_workflows(self.session, tray.id)):
                raise api_error(409, "bin_moving", "")
            if request.release_items is False and await BinStorageService(self.session)._member_count(tray.id):
                raise api_error(409, "bin_holds_items", "")
        if request.same_outer_size is False:
            await self._refuse_moving_neighbours(key)
        return tray

    async def _refuse_moving_neighbours(self, key: CellKey) -> None:
        """A wider tray shifts its neighbours, so none of them may be on its way."""
        moving = await self.session.scalar(
            select(StorageBinWorkflow.id)
            .join(StorageBin, StorageBin.id == StorageBinWorkflow.bin_id)
            .where(
                StorageBin.side == key[0],
                StorageBin.shelf_idx == key[1],
                StorageBinWorkflow.state.in_(("retrieving_bin", "returning_bin")),
            )
            .limit(1)
        )
        if moving is not None:
            raise api_error(409, "bin_moving", "")

    async def _check_barcode(self, barcode: Optional[str], own_bin: Optional[StorageBin]) -> None:
        if barcode is None:
            raise api_error(422, "barcode_required", "")
        if await self.session.scalar(select(Item.id).where(Item.barcode == barcode)) is not None:
            raise api_error(409, "bin_barcode_is_item", "")
        if (own_bin is None or own_bin.barcode != barcode) and barcode in await reserved_bin_barcodes(self.session):
            raise api_error(409, "bin_barcode_in_use", "")
        if await self.session.scalar(select(User.id).where(User.login_barcode == barcode)) is not None:
            raise api_error(409, "bin_barcode_is_badge", "")

    async def convert(self, key: CellKey, request: Conversion) -> None:
        """Change a cell's type or size.

        The grid file, the config and the database cannot be saved together. The change is
        recorded first; once the config is saved it is only ever completed, at the latest by the
        next startup. Until then a failure undoes it.
        """
        tray = await self.check_conversion(key, request)
        cell = self._cell(key)
        state = await ensure_cell_state(self.session, key)
        previous_block = state.block
        previous_dimensions = cell.dimensions.model_dump()
        previous_width = (
            cell.dimensions.width if tray is None else tray.inner_dimensions["width"]
        )
        conversion = StorageCellConversion(
            id=str(uuid4()),
            side=key[0],
            shelf_idx=key[1],
            cell_idx=key[2],
            plan={
                "target": request.target,
                "dimensions": request.dimensions,
                "same_outer_size": request.same_outer_size,
                "new_tray": request.new_tray,
                "barcode": request.barcode,
                "compartments": request.compartments,
                "old_bin_id": None if tray is None else tray.id,
                "width_change_mm": abs(request.dimensions["width"] - previous_width),
            },
        )
        self.session.add(conversion)
        state.block = state.block or BLOCK_TRAY_OUT
        await self.session.commit()
        try:
            _save_conversion_size(key, conversion.plan)
            _save_conversion_bin(key, conversion.plan)
        except Exception as exc:
            logger.error("Storage cell conversion undone: %s", exc, exc_info=exc)
            _set_cell_size(key, previous_dimensions)
            state.block = previous_block
            await self.session.delete(conversion)
            await self.session.commit()
            raise api_error(500, "grid_update_failed", "") from exc
        await finish_conversion(self.session, conversion)

    async def resize(self, key: CellKey, dimensions: dict[str, float]) -> None:
        """Correct the size of the tray or bin a cell has; its contents stay.

        Recorded and completed like a conversion. The shelf waits for recalibration, because the
        taught positions follow from the size.
        """
        cell = self._cell(key)
        tray = await home_bin(self.session, key)
        previous = cell.dimensions.model_dump() if tray is None else tray.inner_dimensions
        if dimensions == previous:
            return
        if tray is not None and any(
            w.state != "awaiting_operator" for w in await _bin_workflows(self.session, tray.id)
        ):
            raise api_error(409, "bin_moving", "")
        await self._refuse_moving_neighbours(key)
        state = await ensure_cell_state(self.session, key)
        conversion = StorageCellConversion(
            id=str(uuid4()),
            side=key[0],
            shelf_idx=key[1],
            cell_idx=key[2],
            plan={
                "target": "resize",
                "dimensions": dimensions,
                "same_outer_size": False,
                "previous_block": state.block,
                "width_change_mm": abs(dimensions["width"] - previous["width"]),
            },
        )
        previous_grid_dimensions = cell.dimensions.model_dump()
        self.session.add(conversion)
        state.block = state.block or BLOCK_TRAY_OUT
        await self.session.commit()
        try:
            _save_conversion_size(key, conversion.plan)
            _save_conversion_bin(key, conversion.plan)
        except Exception as exc:
            logger.error("Storage cell resize undone: %s", exc, exc_info=exc)
            _set_cell_size(key, previous_grid_dimensions, is_new_tray=False)
            state.block = conversion.plan["previous_block"]
            await self.session.delete(conversion)
            await self.session.commit()
            raise api_error(500, "grid_update_failed", "") from exc
        await finish_conversion(self.session, conversion)


def _save_grid(grid: Any) -> None:
    # A simulated layout has no file behind it.
    if grid.filename:
        grid.save()


def _set_cell_size(key: CellKey, dimensions: dict[str, float], is_new_tray: bool = True) -> None:
    grid = layout_grid()
    cell = grid_cells(grid)[key]
    cell.dimensions = Dimensions(**dimensions)
    if is_new_tray:
        # The live grid still marks a removed bin's cell as occupied.
        cell.clear()
    _save_grid(grid)


def _save_conversion_size(key: CellKey, plan: dict[str, Any]) -> None:
    _set_cell_size(key, plan["dimensions"], is_new_tray=plan["target"] != "resize")


def _home_key(entry: StorageBinSettings) -> CellKey:
    home = entry.home_location
    return home.side, home.shelf_idx, home.cell_idx


def _resized_bin(entry: StorageBinSettings, dimensions: dict[str, float]) -> StorageBinSettings:
    values = entry.model_dump()
    limit = values["max_item_dimensions"]
    if limit is not None:
        # The config refuses an item limit larger than the bin.
        limit = {axis: min(limit[axis], dimensions[axis]) for axis in ("width", "length")}
    return StorageBinSettings.model_validate(
        {**values, "inner_dimensions": dimensions, "max_item_dimensions": limit}
    )


def _save_conversion_bin(key: CellKey, plan: dict[str, Any]) -> None:
    """Make the config name the cell's new bin, or none; a resize keeps the bin it has."""

    def apply(draft: Any) -> None:
        if plan["target"] == "resize":
            draft.storage.bins = [
                _resized_bin(entry, plan["dimensions"]) if _home_key(entry) == key else entry
                for entry in draft.storage.bins
            ]
            return
        draft.storage.bins = [entry for entry in draft.storage.bins if _home_key(entry) != key]
        if plan["target"] == "bin":
            draft.storage.bins = [*draft.storage.bins, _bin_settings(key, plan)]

    update_root_config(apply)


def _bin_settings(key: CellKey, plan: dict[str, Any]) -> StorageBinSettings:
    return StorageBinSettings.model_validate(
        {
            "barcode": plan["barcode"],
            "home_location": {"side": key[0], "shelf_idx": key[1], "cell_idx": key[2]},
            "inner_dimensions": plan["dimensions"],
            "compartment_layout": plan["compartments"],
        }
    )


async def finish_conversion(session: AsyncSession, conversion: StorageCellConversion) -> None:
    """Bring the database in line with the saved grid and config, in one transaction."""
    plan = conversion.plan
    key = (conversion.side, conversion.shelf_idx, conversion.cell_idx)
    if plan["target"] == "resize":
        await _resize_bin_row(session, key)
        block = plan["previous_block"]
    else:
        block = BLOCK_TRAY_OUT if plan["target"] == "single" and plan["new_tray"] == "outside" else None
    if plan.get("old_bin_id") is not None:
        await _retire_bin(session, plan["old_bin_id"])
    if plan["target"] == "bin":
        session.add(
            StorageBin(
                barcode=plan["barcode"],
                status="at_home" if plan["new_tray"] == "home" else "outside",
                **_bin_row_values(_bin_settings(key, plan)),
            )
        )
    state = await ensure_cell_state(session, key)
    state.block = block
    state.pending_request_id = None
    if plan["same_outer_size"] is False:
        for other in shelf_keys(layout_grid(), key):
            other_state = await ensure_cell_state(session, other)
            other_state.position_stale = True
            other_state.expected_shift_mm += plan["width_change_mm"]
    await session.delete(conversion)
    await session.commit()
    await sync_robot_cell_locations(session)


async def _resize_bin_row(session: AsyncSession, key: CellKey) -> None:
    row = await home_bin(session, key)
    entry = next((entry for entry in get_root_config().storage.bins if _home_key(entry) == key), None)
    if row is None or entry is None:
        return
    for name, value in _bin_row_values(entry).items():
        setattr(row, name, value)


async def _retire_bin(session: AsyncSession, bin_id: int) -> None:
    """Take a bin out of use: its contents are outside storage and its tasks are over."""
    row = await session.get(StorageBin, bin_id)
    if row is None:
        return
    await session.execute(delete(StorageBinItem).where(StorageBinItem.bin_id == bin_id))
    for workflow in await _bin_workflows(session, bin_id):
        workflow.state = "cancelled"
        workflow.completed_at = _utc_now()
        workflow.history = [
            *(workflow.history or []),
            {"state": "cancelled", "at": _utc_now().isoformat(), "detail": "bin removed from its cell"},
        ]
    for workflow in await session.scalars(
        select(StorageBinWorkflow).where(
            StorageBinWorkflow.bin_id == bin_id, StorageBinWorkflow.state == "failed"
        )
    ):
        # A failed move of a bin that is gone must not hold up the robot or the crash dialog.
        workflow.resolution = {**(workflow.resolution or {}), "crash_recovered": True}
    row.active = False
    row.status = "at_home"
    row.gross_weight = None
    # The new bin's row takes over the barcode and the cell only once this one let go of them.
    await session.flush()


async def finish_pending_conversions(session: AsyncSession) -> None:
    """Complete the changes a failure or a restart cut short."""
    for conversion in (await session.scalars(select(StorageCellConversion))).all():
        key = (conversion.side, conversion.shelf_idx, conversion.cell_idx)
        _save_conversion_size(key, conversion.plan)
        _save_conversion_bin(key, conversion.plan)
        await finish_conversion(session, conversion)
        logger.warning("storage_cell_conversion_finished", extra={"cell": key})


async def ensure_calibration_allowed(session: AsyncSession, worker: Any, scope: LaserAutoCalibrationScope) -> None:
    """Refuse a laser run the open layout changes would spoil.

    A side run would take a missing tray, or a shelf that waits for recalibration, for a changed
    layout and clear the side's inventory. A cell run searches near the stored position. A run
    that expects every tray needs them all in place.
    """
    on_side = {
        key: state for key, state in (await cell_states(session)).items() if scope.side in (None, key[0])
    }
    if scope.shelf_idx is None:
        if any(state.position_stale or state.block == BLOCK_TRAY_OUT for state in on_side.values()):
            raise api_error(409, "side_layout_unfinished", "")
        return
    in_scope = {
        key: state
        for key, state in on_side.items()
        if key[1] == scope.shelf_idx and scope.cell_idx in (None, key[2])
    }
    if scope.cell_idx is not None and any(state.position_stale for state in in_scope.values()):
        raise api_error(409, "cell_needs_recalibration", "")
    if scope.expect_all is False or scope.side is None:
        return
    robot = get_root_config().robot
    if _configured_taught_status(robot.grid.scan, scope.side, robot.tool.parameters).xy_taught is False:
        raise api_error(409, "side_not_calibrated", "")
    away = {key for key, state in in_scope.items() if state.block == BLOCK_TRAY_OUT} | {
        (row.side, row.shelf_idx, row.cell_idx)
        for row in await session.scalars(
            select(StorageBin).where(StorageBin.active.is_(True), StorageBin.status != "at_home")
        )
    }
    if any(
        key[0] == scope.side and key[1] == scope.shelf_idx and scope.cell_idx in (None, key[2]) for key in away
    ):
        raise api_error(409, "shelf_incomplete" if scope.cell_idx is None else "cell_tray_out", "")
    if await is_io_box_occupied(worker):
        raise api_error(409, "io_box_occupied", "")


async def recover_storage_layout(session: AsyncSession) -> None:
    """Startup: settle what the last shutdown interrupted, before bins are read from the config."""
    try:
        await finish_pending_conversions(session)
    except Exception as exc:
        # The cell stays blocked and the next layout change tries again; the machine still starts.
        await session.rollback()
        logger.error("storage_cell_conversion_not_finished: %s", exc, exc_info=exc)
    # The queued command died with the process. Its cell stays blocked until the operator says
    # where the tray is.
    await session.execute(update(StorageCellState).values(pending_request_id=None))
    await session.commit()
