"""Customer edits of the storage layout: cell status, items taken out, tray moves and conversions.

Items are recorded per cell, bins in the config, sizes in the grid file. This module keeps the
three in step; the robot learns the outcome through `sync_robot_cell_locations`.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cached_property
from typing import Any, AsyncIterator, Literal, Optional
from uuid import uuid4

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import openshelf_os_server.core.robot as robot_core
from openshelf_os.config.settings import StorageBinSettings
from openshelf_os.robot.commands import DeliverTrayCommand, ReturnTrayCommand
from openshelf_os.storage import CellStatus, Dimensions, StorageModuleSide
from openshelf_os_server.core.bin_storage import (
    ACTIVE_STATES,
    CRASH_FAILURE_CODES,
    BinStorageService,
    BinWorkflowConflict,
    TRAY_NEVER_LEFT_CODES,
    _bin_row_values,
    _history_entry,
    _utc_now,
    ensure_worker_homed_for_bin_motion,
    ensure_worker_queue_empty_for_bin_start,
    is_io_box_occupied,
    reserved_bin_barcodes,
    sync_robot_cell_locations,
)
from openshelf_os_server.core.cell_states import (
    BLOCK_TRAY_OUT,
    OUT_OF_SERVICE,
    CellKey,
    cell_item,
    cell_state,
    cell_states,
    ensure_cell_position_current,
    ensure_cell_state,
    grid_cells,
)
from openshelf_os_server.core.cherry_picker_shelf import (
    empty_cell_locations,
    is_cherry_picker_shelf,
    labware_cell_locations,
)
from openshelf_os_server.core.command_lifecycle import enqueue_internal
from openshelf_os_server.core.import_jobs import (
    ImportJobService,
    import_holds_bin,
    is_mock_mode,
    layout_grid,
    mutation_lock,
)
from openshelf_os_server.core.init_progress import OVERALL_INITIALIZING, get_init_tracker
from openshelf_os_server.core.laser_auto_calibration import (
    LaserAutoCalibrationScope,
    is_laser_auto_calibration_running,
)
from openshelf_os_server.core.laser_auto_calibration.models import _configured_taught_status
from openshelf_os_server.core.manual_motion import ensure_no_tray_on_tool, robot_command_enqueue_guard
from openshelf_os_server.core.mock_robot import get_mock_robot_runtime
from openshelf_os_server.core.racks import rack_retrieve_refusal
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
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.errors import CODE_MESSAGES, api_error, failure_detail
from openshelf_os_server.settings import get_root_config, update_root_config

logger = logging.getLogger(__name__)

# What the robot calls a whole tray it carries, also one with an item in it.
EMPTY_TRAY_BARCODE = "__opshelf_empty_tray__"

# The worker refused these before the robot moved, so a tray it should have fetched is still home.
DELIVERY_NOT_STARTED_CODES = TRAY_NEVER_LEFT_CODES | {
    "io_box_occupied",
    "scale_unreadable",
}

MOVE_HISTORY_LIMIT = 50


@dataclass
class TrayMove:
    request_id: str
    state: Literal["moving", "completed", "failed"]
    error: Optional[str] = None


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
    new_tray: Literal["home", "outside"]
    release_items: bool
    barcode: Optional[str] = None
    compartments: Optional[dict[str, int]] = None


def has_size(dimensions: Any) -> bool:
    return min(dimensions.width, dimensions.height, dimensions.length) > 0


def has_real_position(cell: Any) -> bool:
    """Whether the cell was ever taught: a new one sits at the side's origin."""
    point = cell.calibration_point
    return point is not None and (float(point.x), float(point.y)) != (0.0, 0.0)


def can_calibrate_side(side: StorageModuleSide) -> bool:
    """Whether the side was fully calibrated once, so one of its shelves can be calibrated alone."""
    robot = get_root_config().robot
    return _configured_taught_status(robot.grid.scan, side, robot.tool.parameters).xy_taught


def shelf_keys(grid: Any, key: CellKey) -> list[CellKey]:
    return [other for other in grid_cells(grid) if other[:2] == key[:2]]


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
    elif get_init_tracker().snapshot()["phase"] == OVERALL_INITIALIZING:
        # The starting robot holds its own copy of the grid and would save over the edit.
        raise BinWorkflowConflict("robot_not_initialized")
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
        rows = (await self.session.scalars(select(StorageBin).where(StorageBin.active.is_(True)))).all()
        bins = {
            (row.side, row.shelf_idx, row.cell_idx): payload
            for row, payload in zip(rows, await service.serialize_bins(rows))
        }
        return [
            self._serialize_cell(key, cell, states.get(key), items.get(key), bins.get(key))
            for key, cell in grid_cells(self.grid).items()
        ]

    @staticmethod
    def _serialize_cell(
        key: CellKey,
        cell: Any,
        state: Optional[StorageCellState],
        item: Optional[Item],
        bin_payload: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        block = None if state is None else state.block
        if cell.status in OUT_OF_SERVICE:
            status = cell.status.value
        else:
            status = "occupied" if item is not None else "available"
        return {
            "location": {"side": key[0], "shelf_idx": key[1], "cell_idx": key[2]},
            "type": "single" if bin_payload is None else "bin",
            "configured": has_size(cell.dimensions) and (is_mock_mode() or has_real_position(cell)),
            "dimensions": cell.dimensions.model_dump() if bin_payload is None else bin_payload["inner_dimensions"],
            "status": status,
            "note": None if state is None else state.note,
            "block": block,
            "position_stale": state is not None and state.position_stale,
            "item": None if item is None else {"id": item.id, "barcode": item.barcode, "name": item.name},
            "bin": bin_payload,
        }

    # -- status, note and items taken out ----------------------------------------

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
            if status == "available" and item is not None:
                raise api_error(409, "cell_holds_item", "")
            # Keeping an empty cell unused is what maintenance and disabled are for.
            if status == "occupied" and item is None:
                raise api_error(409, "cell_holds_no_item", "")
            if (state is not None and state.block == BLOCK_TRAY_OUT) or (
                tray is not None and tray.status == "outside"
            ):
                raise api_error(409, "cell_tray_out", "")
            holds_something = item is not None or (tray is not None and tray.status == "at_home")
            grid_status = CellStatus.OCCUPIED if holds_something else CellStatus.AVAILABLE
        else:
            grid_status = CellStatus(status)
        if cell.status != grid_status:
            previous = cell.status
            cell.status = grid_status
            try:
                _save_grid(self.grid)
            except Exception:
                # A retry must still see the difference and write the file.
                cell.status = previous
                raise
        await sync_robot_cell_locations(self.session)

    async def _refuse_docked_rack(self, key: CellKey) -> None:
        """A docked rack stays recorded in its Labware cell, where its tray returns to."""
        item = await cell_item(self.session, key)
        if item is not None and (refusal := await rack_retrieve_refusal(self.session, item.barcode)) is not None:
            raise api_error(409, refusal, "")

    async def record_item_out(self, key: CellKey) -> None:
        self._cell(key)
        await self._refuse_docked_rack(key)
        await self._take_item_out(key)
        await self.session.commit()

    async def _take_item_out(self, key: CellKey) -> None:
        """Record the cell's item as outside; the caller commits."""
        side, shelf_idx, cell_idx = key
        await self.session.execute(
            delete(ItemLocation).where(
                ItemLocation.side == side,
                ItemLocation.shelf_idx == shelf_idx,
                ItemLocation.cell_idx == cell_idx,
            )
        )
        if (live := _live_cell(key)) is not None:
            live.clear()

    # -- robot moves of a single-item tray ----------------------------------

    async def move_tray(
        self, key: CellKey, direction: Literal["deliver", "return"], placement_confirmed: bool
    ) -> TrayMove:
        """Deliver the tray with whatever is in it, or put it back empty."""
        cell = self._cell(key)
        if await home_bin(self.session, key) is not None:
            raise api_error(409, "cell_holds_bin", "")
        if has_size(cell.dimensions) is False or not (is_mock_mode() or has_real_position(cell)):
            raise api_error(409, "cell_not_set_up", "")
        # A tray there belongs to a docked rack, and the cherry picker may be over it.
        if is_cherry_picker_shelf(key[0], key[1]):
            raise api_error(409, "cherry_picker_shelf_assigned", "")
        await self._refuse_docked_rack(key)
        await ensure_cell_position_current(self.session, key)
        state = await cell_state(self.session, key)
        is_out = state is not None and state.block == BLOCK_TRAY_OUT
        if direction == "deliver" and is_out:
            raise api_error(409, "cell_tray_out", "")
        if direction == "return" and is_out is False:
            raise api_error(409, "cell_tray_home", "")
        await self._ensure_io_box(direction, placement_confirmed)

        state = await ensure_cell_state(self.session, key)
        move = _remember_move(TrayMove(request_id=str(uuid4()), state="moving"))
        if direction == "return":
            # Still recorded here only after a delivery that failed.
            await self._take_item_out(key)
        if is_mock_mode():
            if direction == "deliver":
                await self._take_item_out(key)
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
            # The tray never left: a delivery started at home, a return from outside.
            state.block = BLOCK_TRAY_OUT if direction == "return" else None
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
        # Without a reading (None) only the operator can tell that the tray is there; the robot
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
        try:
            return await self._record_robot_result(payload)
        except Exception:
            # The kiosk waits for the move, and no other result will come.
            if (move := _moves.get(str(payload.get("request_id")))) is not None:
                move.state, move.error = "failed", "tray_move_interrupted"
            raise

    async def _record_robot_result(self, payload: dict[str, Any]) -> bool:
        request_id = payload.get("request_id")
        state = (
            await self.session.scalar(
                select(StorageCellState).where(StorageCellState.pending_request_id == request_id)
            )
            if request_id
            else None
        )
        if state is None:
            # A whole tray is never inventory, even when nobody waits for its result any more.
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
            state.block = None
        else:
            state.block = BLOCK_TRAY_OUT
            if succeeded:
                # Only now: after a failure the tray may never have left its shelf with the item.
                await self._take_item_out((state.side, state.shelf_idx, state.cell_idx))
        # Kept after a crash: its dialog has the operator put the tray on its shelf and confirm that.
        if is_home or not {code, payload.get("code")} & CRASH_FAILURE_CODES:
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
        cell = self._cell(key)
        if is_cherry_picker_shelf(key[0], key[1]):
            raise api_error(409, "cherry_picker_shelf_assigned", "")
        if request.target == "bin" and key in empty_cell_locations():
            raise api_error(409, "cell_marked_empty", "")
        if request.target == "bin" and key in labware_cell_locations():
            raise api_error(409, "cell_marked_labware", "")
        # The robot is sent to the cell's stored position, which a new width does not teach.
        if is_mock_mode() is False and has_real_position(cell) is False:
            raise api_error(409, "shelf_not_set_up", "")
        await self._refuse_item(key)
        tray = await home_bin(self.session, key)
        if request.target == "bin":
            assert request.barcode is not None  # the route refuses a bin without one
            await self._check_barcode(request.barcode, tray)
            _ensure_usable_compartments(request.dimensions, request.compartments)
        if tray is not None:
            if await BinStorageService(self.session).bin_in_motion(tray.id):
                raise api_error(409, "bin_moving", "")
            if request.release_items is False and await BinStorageService(self.session)._member_count(tray.id):
                raise api_error(409, "bin_holds_items", "")
        if self._width_change_mm(key, tray, request.dimensions) > 0:
            await self._ensure_shelf_can_change(key)
        return tray

    def _size(self, key: CellKey, tray: Optional[StorageBin]) -> dict[str, float]:
        return self._cell(key).dimensions.model_dump() if tray is None else tray.inner_dimensions

    def _width_change_mm(self, key: CellKey, tray: Optional[StorageBin], dimensions: dict[str, float]) -> float:
        """Only the width moves the holes the robot grips, on this tray and its neighbours."""
        present = self._size(key, tray)["width"]
        # Laser calibration leaves a taught cell at width 0: no size was ever entered, so nothing moves.
        return abs(dimensions["width"] - present) if present > 0 else 0.0

    async def _ensure_shelf_can_change(self, key: CellKey) -> None:
        """A changed width blocks the shelf until it is recalibrated, so that has to be possible."""
        if can_calibrate_side(StorageModuleSide(key[0])) is False:
            raise api_error(409, "side_not_calibrated", "")
        cells = grid_cells(self.grid)
        # The scan is compared with every stored position; a cell at the origin always reads as moved.
        if is_mock_mode() is False and not all(
            has_real_position(cells[other]) for other in shelf_keys(self.grid, key)
        ):
            raise api_error(409, "shelf_not_set_up", "")
        await self._refuse_moving_neighbours(key)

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

    async def _check_barcode(self, barcode: str, own_bin: Optional[StorageBin]) -> None:
        if barcode == EMPTY_TRAY_BARCODE:
            raise api_error(409, "bin_barcode_in_use", "")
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
        await self._apply_plan(
            key,
            {
                "target": request.target,
                "dimensions": request.dimensions,
                "new_tray": request.new_tray,
                "barcode": request.barcode,
                "compartments": request.compartments,
                "old_bin_id": None if tray is None else tray.id,
                "width_change_mm": self._width_change_mm(key, tray, request.dimensions),
            },
        )

    async def check_resize(self, key: CellKey, dimensions: dict[str, float]) -> bool:
        """Refuse a size that cannot be saved; whether it differs from the present one."""
        tray = await home_bin(self.session, key)
        if dimensions == self._size(key, tray):
            return False
        if tray is not None and await BinStorageService(self.session).bin_in_motion(tray.id):
            raise api_error(409, "bin_moving", "")
        if tray is not None:
            _ensure_usable_compartments(dimensions, tray.compartment_layout)
        if self._width_change_mm(key, tray, dimensions) > 0:
            await self._ensure_shelf_can_change(key)
        return True

    async def resize(self, key: CellKey, dimensions: dict[str, float]) -> None:
        """Correct the size of the tray or bin a cell has; its contents stay.

        Recorded and completed like a conversion. After a changed width the shelf waits for
        recalibration.
        """
        if await self.check_resize(key, dimensions) is False:
            return
        tray = await home_bin(self.session, key)
        await self._apply_plan(
            key,
            {
                "target": "resize",
                "dimensions": dimensions,
                "previous_block": (await ensure_cell_state(self.session, key)).block,
                "width_change_mm": self._width_change_mm(key, tray, dimensions),
            },
        )

    async def _apply_plan(self, key: CellKey, plan: dict[str, Any]) -> None:
        """Record a change, save the grid and the config, then complete it.

        Until the config is saved a failure undoes the change. The undo restores the live cell
        first: a grid file that cannot be written then must not keep the record, or a later layout
        change would carry out what the operator was told had failed.
        """
        cell = self._cell(key)
        state = await ensure_cell_state(self.session, key)
        previous_block = state.block
        previous_cell = (cell.dimensions.model_dump(), cell.status, cell.item)
        conversion = StorageCellConversion(
            id=str(uuid4()), side=key[0], shelf_idx=key[1], cell_idx=key[2], plan=plan
        )
        self.session.add(conversion)
        state.block = previous_block or BLOCK_TRAY_OUT
        await self.session.commit()
        try:
            _save_conversion_size(key, plan)
            _save_conversion_bin(key, plan)
        except Exception as exc:
            logger.error("Storage cell %s undone: %s", plan["target"], exc, exc_info=exc)
            _restore_cell(key, *previous_cell)
            state.block = previous_block
            await self.session.delete(conversion)
            await self.session.commit()
            raise api_error(500, "grid_update_failed", "") from exc
        ended = await finish_conversion(self.session, conversion)
        if robot_core.robot_worker is not None:
            service = BinStorageService(self.session)
            for workflow in ended:
                await service.publish_workflow(robot_core.robot_worker, workflow)


def _ensure_usable_compartments(dimensions: dict[str, float], compartments: Optional[dict[str, int]]) -> None:
    if BinStorageService.has_usable_compartments(dimensions, compartments) is False:
        raise api_error(422, "bin_compartments_too_small", "")


def _save_grid(grid: Any) -> None:
    if not grid.filename:
        # Only a simulated grid beside a grid file that cannot be read has none; that file stays.
        raise OSError("no storage grid file to write")
    grid.save()


def _set_cell_size(key: CellKey, dimensions: dict[str, float], is_new_tray: bool = True) -> None:
    grid = layout_grid()
    cell = grid_cells(grid)[key]
    cell.dimensions = Dimensions(**dimensions)
    if is_new_tray:
        # The live grid still marks a removed bin's cell as occupied.
        cell.clear()
    _save_grid(grid)


def _restore_cell(key: CellKey, dimensions: dict[str, float], status: Any, item: Any) -> None:
    """Put the live cell back as it was; the grid file follows if it can."""
    grid = layout_grid()
    cell = grid_cells(grid)[key]
    cell.dimensions = Dimensions(**dimensions)
    cell.status = status
    cell.item = item
    try:
        _save_grid(grid)
    except Exception as exc:
        logger.error("Storage grid could not be written back: %s", exc, exc_info=exc)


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


async def finish_conversion(
    session: AsyncSession, conversion: StorageCellConversion
) -> list[StorageBinWorkflow]:
    """Bring the database in line with the saved grid and config, in one transaction.

    Returns the tasks it ended, for the caller to publish.
    """
    plan = conversion.plan
    key = (conversion.side, conversion.shelf_idx, conversion.cell_idx)
    if plan["target"] == "resize":
        await _resize_bin_row(session, key)
        block = plan["previous_block"]
    else:
        block = BLOCK_TRAY_OUT if plan["target"] == "single" and plan["new_tray"] == "outside" else None
    ended: list[StorageBinWorkflow] = []
    if plan.get("old_bin_id") is not None:
        ended = await _retire_bin(session, plan["old_bin_id"])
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
    if plan["width_change_mm"] > 0:
        for other in shelf_keys(layout_grid(), key):
            other_state = await ensure_cell_state(session, other)
            other_state.position_stale = True
            other_state.expected_shift_mm += plan["width_change_mm"]
    await session.delete(conversion)
    await session.commit()
    await sync_robot_cell_locations(session)
    return ended


async def _resize_bin_row(session: AsyncSession, key: CellKey) -> None:
    row = await home_bin(session, key)
    entry = next((entry for entry in get_root_config().storage.bins if _home_key(entry) == key), None)
    if row is None or entry is None:
        return
    for name, value in _bin_row_values(entry).items():
        setattr(row, name, value)


async def _retire_bin(session: AsyncSession, bin_id: int) -> list[StorageBinWorkflow]:
    """Take a bin out of use: its contents are outside storage and its tasks are over.

    Returns the tasks it cancelled.
    """
    row = await session.get(StorageBin, bin_id)
    if row is None:
        return []
    await session.execute(delete(StorageBinItem).where(StorageBinItem.bin_id == bin_id))
    cancelled = await _bin_workflows(session, bin_id)
    for workflow in cancelled:
        workflow.state = "cancelled"
        workflow.completed_at = _utc_now()
        workflow.history = [*(workflow.history or []), _history_entry("cancelled", "bin removed from its cell")]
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
    return cancelled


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
    if can_calibrate_side(scope.side) is False:
        raise api_error(409, "side_not_calibrated", "")
    bins_out = await _bins_out(session, scope.side.value, scope.shelf_idx, scope.cell_idx)
    if scope.trays_returned:
        for tray in bins_out:
            if await import_holds_bin(session, tray.barcode):
                raise api_error(409, "bin_import_in_progress", "")
            if await BinStorageService(session).bin_in_motion(tray.id):
                raise api_error(409, "bin_moving", "")
        away = set()
    else:
        away = {key for key, state in in_scope.items() if state.block == BLOCK_TRAY_OUT} | {
            (row.side, row.shelf_idx, row.cell_idx) for row in bins_out
        }
    if away:
        raise api_error(409, "shelf_incomplete" if scope.cell_idx is None else "cell_tray_out", "")
    if await is_io_box_occupied(worker):
        raise api_error(409, "io_box_occupied", "")


async def _bins_out(
    session: AsyncSession, side: str, shelf_idx: Optional[int], cell_idx: Optional[int]
) -> list[StorageBin]:
    """The shelf's bins that are out, or only the one of `cell_idx`."""
    return list(
        await session.scalars(
            select(StorageBin).where(
                StorageBin.active.is_(True),
                StorageBin.status != "at_home",
                StorageBin.side == side,
                StorageBin.shelf_idx == shelf_idx,
                or_(cell_idx is None, StorageBin.cell_idx == cell_idx),
            )
        )
    )


async def record_trays_found(side: str, shelf_idx: int, cell_idx: Optional[int] = None) -> None:
    """A scan found every tray of the shelf, or the one of `cell_idx`: what was recorded as out is back."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(StorageCellState)
            .where(
                StorageCellState.side == side,
                StorageCellState.shelf_idx == shelf_idx,
                or_(cell_idx is None, StorageCellState.cell_idx == cell_idx),
                StorageCellState.block == BLOCK_TRAY_OUT,
            )
            .values(block=None, pending_request_id=None)
        )
        await session.commit()
        service = BinStorageService(session)
        # A refusal rolls the session back, which expires every row loaded before it.
        bin_ids = [tray.id for tray in await _bins_out(session, side, shelf_idx, cell_idx)]
        for bin_id in bin_ids:
            tray = await session.get(StorageBin, bin_id)
            try:
                ended = await service.set_status_by_hand(tray, "at_home")
            except BinWorkflowConflict as exc:
                # The positions are saved already; the bin stays out and can still be returned.
                logger.warning("storage_shelf_bin_not_recorded_home: %s", exc.code, exc_info=exc)
                continue
            for workflow in ended:
                if robot_core.robot_worker is not None:
                    await service.publish_workflow(robot_core.robot_worker, workflow)


async def _pending_moves(session: AsyncSession) -> list[StorageCellState]:
    rows = await session.scalars(
        select(StorageCellState).where(
            StorageCellState.pending_request_id.is_not(None), StorageCellState.block == BLOCK_TRAY_OUT
        )
    )
    return list(rows)


async def is_any_tray_out(session: AsyncSession) -> bool:
    """Whether a tray or bin is recorded as outside, so it may be in the IO box."""
    tray = select(StorageCellState.side).where(StorageCellState.block == BLOCK_TRAY_OUT)
    storage_bin = select(StorageBin.side).where(StorageBin.active.is_(True), StorageBin.status != "at_home")
    return await session.scalar(tray.union_all(storage_bin).limit(1)) is not None


async def interrupted_tray_cells(session: AsyncSession) -> list[CellKey]:
    """Single-item trays a crash, an emergency stop or a restart caught between shelf and IO box.

    Read while the robot is stopped, so a move without a result yet counts: the stop reaches the
    operator before the result does.
    """
    return [(row.side, row.shelf_idx, row.cell_idx) for row in await _pending_moves(session)]


async def recover_interrupted_trays(session: AsyncSession) -> bool:
    """The operator confirmed these trays on their shelves after the crash; whether there were any."""
    rows = [
        row
        for row in await _pending_moves(session)
        if (move := _moves.get(str(row.pending_request_id))) is None or move.state != "moving"
    ]
    for row in rows:
        row.block = None
        row.pending_request_id = None
    await session.commit()
    if rows:
        await sync_robot_cell_locations(session)
    return bool(rows)


async def recover_storage_layout(session: AsyncSession) -> None:
    """Startup: settle what the last shutdown interrupted, before bins are read from the config."""
    try:
        await finish_pending_conversions(session)
    except Exception as exc:
        # The cell stays blocked and the next layout change tries again; the machine still starts.
        await session.rollback()
        logger.error("storage_cell_conversion_not_finished: %s", exc, exc_info=exc)
