"""Docking a rack's tray under the cherry picker, and undocking it back to its Labware cell.

A rack's tray is stored like any single item, under the rack's barcode, in a Labware cell (its
home: the item's location). A dock carries the tray from that cell to the cell under a cherry
picker slot (a TransferTrayCommand with the cherry picker held clear), then places the rack's
labware in that slot with the rack's occupancy grid: from then on the cherry picker's shelf.json
holds the live grid. An undock carries the tray home and copies the slot's grid back to the rack.
Only a rack's tray moves to the cherry picker's shelf, and only from or to a Labware cell: the
robot refuses any other pair of cells too.

Each move is a RackMove (operation dock or undock, state moving until the robot's result
arrives). The rack's dock_status says where its tray is: docking, docked, undocking, or
transfer_failed when a move stopped part way and the tray may be anywhere on its route; null at
home. The item keeps its home location throughout, so the home cell stays the tray's: a docked
rack's tray is refused by an ordinary retrieve (rack_retrieve_refusal)."""

from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from openshelf_os.cherry_picker.cherry_picker import CherryPicker
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.faults import TRAY_TRANSFER_REFUSED_CODE
from openshelf_os.robot.commands import TransferTrayCommand
from openshelf_os.robot.worker import RobotWorker
from openshelf_os_server.core.bin_storage import (
    TRAY_NEVER_LEFT_CODES,
    BinWorkflowConflict,
    RobotEventPublisher,
    _history_entry,
    _utc_now,
    ensure_worker_homed_for_bin_motion,
    ensure_worker_queue_empty_for_bin_start,
)
from openshelf_os_server.core.cherry_picker_shelf import (
    CHERRY_PICKER_SIDE,
    cherry_picker_shelf,
    current_grid,
    labware_cell_locations,
    slot_cells,
)
from openshelf_os_server.core.command_lifecycle import enqueue_internal
from openshelf_os_server.core.racks import rack_home
from openshelf_os_server.database.models import Rack, RackMove
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

LOG = logging.getLogger(__name__)

DOCK_OPERATION = "dock"
UNDOCK_OPERATION = "undock"
MOVING_STATE = "moving"
TRANSFER_FAILED_STATUS = "transfer_failed"
EVENT_KIND = "tray_dock_updated"


class DockingError(BinWorkflowConflict):
    """A dock or undock refused before anything moved. `status` is the HTTP status to answer
    with; `code` names the served sentence, as BinWorkflowConflict's does."""

    def __init__(self, code: str, status: int = 409, params: dict[str, Any] | None = None):
        """Record the code, its sentence's values, and the HTTP status."""
        super().__init__(code, params)
        self.status = status


def _cell(side: str, shelf_idx: int, cell_idx: int) -> dict[str, Any]:
    """A cell as a robot command's location."""
    return {"side": side, "shelf_idx": shelf_idx, "cell_idx": cell_idx}


class RackDockingService:
    """Starts docks and undocks, and settles them when the robot's result arrives."""

    def __init__(self, session: AsyncSession) -> None:
        """Work in `session`; every change commits."""
        self.session = session

    async def start_dock(
        self, rack_barcode: str, slot_id: int, worker: RobotWorker, *, user_id: int | None = None
    ) -> RackMove:
        """Send the tray of rack `rack_barcode` from its Labware cell to the cell under cherry
        picker slot `slot_id`, and return the move that follows it. Nothing moves unless every
        check passes:

        - the cherry picker is running and has a shelf with one cell per calibrated slot, the
          slot is one of them and holds no labware, and no other rack is docked under it;
        - the rack's labware is one of the cherry picker's, and its tray is stored in a
          Labware cell and at home there;
        - the robot is reset and has no other work running or queued.

        Raises DockingError with the code of the first check that fails."""
        cherry_picker = self._require_cherry_picker(worker)
        shelf_idx = cherry_picker_shelf()
        if shelf_idx is None:
            raise DockingError("cherry_picker_no_shelf")
        mapping = slot_cells(current_grid(), shelf_idx, len(cherry_picker.subassembly_manager.shelf.slots))
        if mapping is None:
            raise DockingError("cherry_picker_slot_cells_mismatch")
        cell_idx = mapping.get(slot_id)
        if cell_idx is None:
            raise DockingError("cherry_picker_unknown_slot", 404)
        if cherry_picker.subassembly_manager.slot(slot_id).labware is not None:
            raise DockingError("cherry_picker_slot_full")

        rack = await self._rack(rack_barcode)
        if rack.labware_key not in cherry_picker.subassembly_manager.labware:
            raise DockingError("cherry_picker_unknown_labware")
        if rack.dock_status is not None:
            raise DockingError("rack_docked")
        home = await rack_home(self.session, rack.barcode)
        if home is None:
            raise DockingError("rack_not_stored")
        if home not in labware_cell_locations():
            raise DockingError("rack_not_in_labware_cell")
        taken = await self.session.scalar(
            select(Rack.id).where(
                Rack.docked_side == CHERRY_PICKER_SIDE.value,
                Rack.docked_shelf_idx == shelf_idx,
                Rack.docked_cell_idx == cell_idx,
            )
        )
        if taken is not None:
            raise DockingError("cherry_picker_cell_taken")
        ensure_worker_homed_for_bin_motion(worker)
        await ensure_worker_queue_empty_for_bin_start(worker)

        source = _cell(*home)
        destination = _cell(CHERRY_PICKER_SIDE.value, shelf_idx, cell_idx)
        move = await self._claim(
            rack,
            from_status=None,
            to_status="docking",
            operation=DOCK_OPERATION,
            user_id=user_id,
            slot_id=slot_id,
            source=source,
            destination=destination,
            columns={
                "docked_side": destination["side"],
                "docked_shelf_idx": shelf_idx,
                "docked_cell_idx": cell_idx,
                "docked_slot_id": slot_id,
            },
        )
        await self._enqueue(worker, move, rack)
        LOG.info("Docking rack %s under slot %s, cell %s", rack.barcode, slot_id, cell_idx)
        return move

    async def start_undock(
        self, rack_barcode: str, worker: RobotWorker, *, user_id: int | None = None
    ) -> RackMove:
        """Send the docked tray of rack `rack_barcode` back to its Labware cell, and return the
        move that follows it. Refused with DockingError unless the cherry picker is running,
        the rack is docked and still has a home, and the robot is reset with no other work
        running or queued."""
        self._require_cherry_picker(worker)
        rack = await self._rack(rack_barcode)
        if rack.dock_status != "docked" or rack.docked_side is None:
            raise DockingError("rack_not_docked")
        home = await rack_home(self.session, rack.barcode)
        if home is None:
            raise DockingError("rack_not_stored")
        ensure_worker_homed_for_bin_motion(worker)
        await ensure_worker_queue_empty_for_bin_start(worker)

        source = _cell(rack.docked_side, int(rack.docked_shelf_idx or 0), int(rack.docked_cell_idx or 0))
        move = await self._claim(
            rack,
            from_status="docked",
            to_status="undocking",
            operation=UNDOCK_OPERATION,
            user_id=user_id,
            slot_id=rack.docked_slot_id,
            source=source,
            destination=_cell(*home),
            columns={},
        )
        await self._enqueue(worker, move, rack)
        LOG.info("Undocking rack %s from slot %s", rack.barcode, rack.docked_slot_id)
        return move

    async def handle_robot_result(self, payload: dict[str, Any], worker: RobotEventPublisher) -> bool:
        """Settle the dock or undock that `payload`, a robot result, finishes. Returns False
        for any other event.

        On success a dock places the rack's labware, with its grid, in the slot and the rack
        reads docked; an undock copies the slot's grid back to the rack, empties the slot, and
        the rack reads home. A failure that never lifted the tray (refused before moving, or
        the pick's grip failed) puts the rack back as it was; any other leaves it
        transfer_failed, for an operator to check."""
        if payload.get("command") != "transfer_tray" or payload.get("message") not in ("success", "failed"):
            return False
        request_id = payload.get("request_id")
        move = await self.session.get(RackMove, request_id) if request_id else None
        if move is None or move.state != MOVING_STATE:
            return False
        rack = await self.session.get(Rack, move.rack_id)
        if rack is None:
            await self._finish(move, "failed", "the rack was removed during the move")
            return True
        if payload.get("message") == "success":
            if move.operation == DOCK_OPERATION:
                await self._docked(move, rack, worker)
            else:
                await self._undocked(move, rack, worker)
        else:
            await self._transfer_failed(move, rack, payload)
        await self._publish(worker, move, rack)
        return True

    async def recover_interrupted(self) -> int:
        """At startup: a dock or undock still moving was cut short by the restart, so its tray
        may be anywhere on its route. Each such rack reads transfer_failed. Returns how many."""
        moving = (await self.session.scalars(select(RackMove).where(RackMove.state == MOVING_STATE))).all()
        for move in moving:
            rack = await self.session.get(Rack, move.rack_id)
            if rack is not None:
                rack.dock_status = TRANSFER_FAILED_STATUS
            await self._finish(move, "failed", "The tray move was interrupted by a restart. Check where the tray is.")
        if moving:
            LOG.warning("Marked %d interrupted dock or undock moves failed", len(moving))
        return len(moving)

    async def put_home_by_hand(self, rack_barcode: str, cherry_picker: CherryPicker | None, *, robot_idle: bool) -> Rack:
        """Record that a person put the tray of a docked or transfer_failed rack back in its
        Labware cell: the rack's labware, if still in a cherry picker slot, goes back to the
        rack with its grid, and the rack reads home.

        A rack still docking or undocking is refused with bin_wait_for_move while the robot is
        busy; with the robot idle its move has ended without a result reaching here, so that
        move is closed as failed and the rack marked home. Refused with rack_docked when the
        slot holds the rack but the cherry picker is not running to read its grid back, with
        the cherry picker's own code when it refuses (busy), and 503
        cherry_picker_labware_remove_failed when the shelf cannot be saved. A rack already home
        changes nothing."""
        rack = await self._rack(rack_barcode)
        if rack.dock_status is None:
            return rack
        if rack.dock_status in ("docking", "undocking"):
            if not robot_idle:
                raise DockingError("bin_wait_for_move")
            stranded = (
                await self.session.scalars(
                    select(RackMove).where(RackMove.rack_id == rack.id, RackMove.state == MOVING_STATE)
                )
            ).all()
            for move in stranded:
                await self._finish(move, "failed", "the tray was put home by hand; the move's result never arrived")
        slot_id = rack.docked_slot_id
        if slot_id is not None:
            if cherry_picker is not None and self._rack_labware(cherry_picker, slot_id, rack.barcode):
                try:
                    rack.occupancy_grid = cherry_picker.slots.undock_labware(slot_id, rack.barcode)
                except CherryPickerRefusal as exc:
                    raise DockingError(str(exc.code)) from exc
                except OSError as exc:
                    LOG.warning("Slot %s was not emptied for rack %s", slot_id, rack.barcode, exc_info=exc)
                    raise DockingError("cherry_picker_labware_remove_failed", 503) from exc
            elif cherry_picker is None:
                # The slot may still hold the rack's live grid; it cannot be read back now.
                raise DockingError("rack_docked")
        self._set_home(rack)
        await self.session.commit()
        LOG.info("Rack %s put back home by hand", rack.barcode)
        return rack

    # ------------------------------------------------------------------ #

    @staticmethod
    def _require_cherry_picker(worker: RobotWorker) -> CherryPicker:
        """The worker's cherry picker, or DockingError cherry_picker_not_configured (404)."""
        cherry_picker = worker._robot.cherry_picker
        if cherry_picker is None:
            raise DockingError("cherry_picker_not_configured", 404)
        return cherry_picker

    async def _rack(self, rack_barcode: str) -> Rack:
        """The rack with `rack_barcode`; DockingError rack_not_found (404) otherwise."""
        rack = await self.session.scalar(select(Rack).where(Rack.barcode == rack_barcode.strip()))
        if rack is None:
            raise DockingError("rack_not_found", 404)
        return rack

    async def _claim(
        self,
        rack: Rack,
        *,
        from_status: str | None,
        to_status: str,
        operation: str,
        user_id: int | None,
        slot_id: int | None,
        source: dict[str, Any],
        destination: dict[str, Any],
        columns: dict[str, Any],
    ) -> RackMove:
        """Move `rack` from `from_status` to `to_status` (with `columns`) in one conditional
        update, so two requests cannot both claim it, and record the move. DockingError
        bin_workflow_conflict when another request got there first."""
        current = Rack.dock_status.is_(None) if from_status is None else Rack.dock_status == from_status
        claimed = await self.session.execute(
            update(Rack).where(Rack.id == rack.id, current).values(dock_status=to_status, updated_at=_utc_now(), **columns)
        )
        if getattr(claimed, "rowcount", 0) != 1:
            await self.session.rollback()
            raise DockingError("bin_workflow_conflict")
        move = RackMove(
            id=str(uuid4()),
            rack_id=rack.id,
            operation=operation,
            state=MOVING_STATE,
            slot_id=slot_id,
            source=source,
            destination=destination,
            user_id=user_id,
            history=[_history_entry(MOVING_STATE)],
        )
        self.session.add(move)
        await self.session.commit()
        await self.session.refresh(rack)
        return move

    async def _enqueue(self, worker: RobotWorker, move: RackMove, rack: Rack) -> None:
        """Queue the tray's move. If it cannot be queued, nothing moved: the rack goes back to
        the status it had and the move is cancelled, and DockingError enqueue_failed is raised,
        so the request answers with a code instead of an unhandled 500."""
        command = TransferTrayCommand(
            request_id=move.id,
            barcode=rack.barcode,
            source=move.source,
            location=move.destination,
        )
        try:
            await enqueue_internal(worker, command)
        except Exception as exc:
            LOG.warning("The move of rack %s was not queued", rack.barcode, exc_info=exc)
            self._restore(move, rack)
            await self._finish(move, "cancelled", "the move was not queued")
            raise DockingError("enqueue_failed", status=503) from exc

    def _restore(self, move: RackMove, rack: Rack) -> None:
        """Put `rack` back as it was before `move` claimed it: home for a dock, docked for an
        undock."""
        if move.operation == DOCK_OPERATION:
            self._set_home(rack)
        else:
            rack.dock_status = "docked"

    @staticmethod
    def _set_home(rack: Rack) -> None:
        """Mark `rack`'s tray home, with no docked location."""
        rack.dock_status = None
        rack.docked_side = None
        rack.docked_shelf_idx = None
        rack.docked_cell_idx = None
        rack.docked_slot_id = None

    async def _docked(self, move: RackMove, rack: Rack, worker: RobotEventPublisher) -> None:
        """The tray is under its slot: place the rack's labware there, with the rack's grid."""
        rack.dock_status = "docked"
        detail = None
        cherry_picker = getattr(getattr(worker, "_robot", None), "cherry_picker", None)
        slot_id = rack.docked_slot_id
        if cherry_picker is None or slot_id is None:
            detail = "the tray is docked, but its rack was not placed in the slot"
        else:
            try:
                cherry_picker.slots.dock_labware(slot_id, rack.labware_key, rack.occupancy_grid, rack.barcode)
            except (CherryPickerRefusal, OSError, ValueError) as exc:
                LOG.error("Rack %s docked, but was not placed in slot %s", rack.barcode, slot_id, exc_info=exc)
                detail = "the tray is docked, but its rack was not placed in the slot"
        if detail is not None:
            # Published with the update: the slot reads empty although the tray is under it.
            move.error = "The tray is docked, but its rack was not placed in the slot. Undock it and dock it again."
            move.detail = {**(move.detail or {}), "labware_error": detail}
        await self._finish(move, "completed", detail)

    async def _undocked(self, move: RackMove, rack: Rack, worker: RobotEventPublisher) -> None:
        """The tray is home: copy the slot's grid back to the rack and empty the slot."""
        cherry_picker = getattr(getattr(worker, "_robot", None), "cherry_picker", None)
        slot_id = rack.docked_slot_id
        detail = None
        if slot_id is not None and self._rack_labware(cherry_picker, slot_id, rack.barcode):
            try:
                rack.occupancy_grid = cherry_picker.slots.undock_labware(slot_id, rack.barcode)
            except (CherryPickerRefusal, OSError, ValueError) as exc:
                LOG.error("Rack %s is home, but slot %s still holds it", rack.barcode, slot_id, exc_info=exc)
                detail = "the tray is home, but the slot still holds its rack"
        else:
            detail = "the slot no longer held the rack, so the rack keeps the grid it had"
        self._set_home(rack)
        await self._finish(move, "completed", detail)

    async def _transfer_failed(self, move: RackMove, rack: Rack, payload: dict[str, Any]) -> None:
        """A failed move: back as it was when the tray never left, transfer_failed otherwise."""
        code = payload.get("code")
        error = str(payload.get("error") or "The tray move failed")
        never_left = code in TRAY_NEVER_LEFT_CODES or payload.get("fault_code") == TRAY_TRANSFER_REFUSED_CODE
        move.detail = {**(move.detail or {}), "failure_code": code, "fault_code": payload.get("fault_code")}
        move.error = error
        if never_left:
            self._restore(move, rack)
            await self._finish(move, "cancelled", error)
        else:
            rack.dock_status = TRANSFER_FAILED_STATUS
            await self._finish(move, "failed", error)
        LOG.warning("Rack %s %s failed (%s): %s", rack.barcode, move.operation, code, error)

    @staticmethod
    def _rack_labware(cherry_picker: CherryPicker | None, slot_id: int, rack_barcode: str) -> bool:
        """Whether slot `slot_id` holds rack `rack_barcode`'s labware."""
        if cherry_picker is None:
            return False
        try:
            labware = cherry_picker.subassembly_manager.slot(slot_id).labware
        except CherryPickerRefusal:  # the slot is gone from the shelf
            return False
        return labware is not None and labware.rack_barcode == rack_barcode

    async def _finish(self, move: RackMove, state: str, detail: str | None) -> None:
        """End `move` in `state` and commit."""
        move.state = state
        move.updated_at = move.completed_at = _utc_now()
        move.history = [*(move.history or []), _history_entry(state, detail)]
        await self.session.commit()

    async def _publish(self, worker: RobotEventPublisher, move: RackMove, rack: Rack) -> None:
        """Tell listeners the dock or undock changed."""
        try:
            await worker.publish_event(
                {
                    "kind": EVENT_KIND,
                    "payload": {
                        "move_id": move.id,
                        "operation": move.operation,
                        "state": move.state,
                        "rack": rack.barcode,
                        "dock_status": rack.dock_status,
                        "slot_id": rack.docked_slot_id,
                        "error": move.error,
                    },
                }
            )
        except Exception as exc:
            LOG.warning("The dock update was not published", exc_info=exc)
