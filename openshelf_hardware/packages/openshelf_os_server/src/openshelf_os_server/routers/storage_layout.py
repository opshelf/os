"""Storage layout editor: what each cell is, holds and allows, for an admin at the machine."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, FiniteFloat
from sqlalchemy.ext.asyncio import AsyncSession

import openshelf_os_server.core.robot as robot_core
from openshelf_os.config.settings import (
    BARCODE_MAX_LENGTH,
    CompartmentLayoutSettings,
    StorageBinLocationSettings,
)
from openshelf_os.storage import StorageModuleSide

from ..core.bin_storage import BinStorageService
from ..core.cell_states import CellKey
from ..core.import_jobs import import_holds_bin
from ..core.storage_layout import (
    Conversion,
    StorageLayoutService,
    TrayMove,
    can_calibrate_side,
    home_bin,
    is_mock_mode,
    layout_change,
    tray_move,
)
from ..database.models import User
from ..database.session import get_db
from ..documentation import BooleanSuccess, response_docs
from ..errors import api_error
from ..settings import get_root_config
from .auth_deps import get_current_user
from .storage import BinResponse, _is_admin

NOTE_MAX_LENGTH = 200


async def require_layout_admin(current_user: User = Depends(get_current_user)) -> User:
    """Changing the layout is for an administrator at the machine, never for a remote identity."""
    if _is_admin(current_user) is False:
        raise api_error(403, "admin_required", "")
    return current_user


router = APIRouter(tags=["storage"], dependencies=[Depends(require_layout_admin)])


class LayoutDimensions(BaseModel):
    """Usable inside size in millimeters."""

    width: FiniteFloat = Field(gt=0)
    height: FiniteFloat = Field(gt=0)
    length: FiniteFloat = Field(gt=0)


class CellRequest(BaseModel):
    location: StorageBinLocationSettings

    @property
    def key(self) -> CellKey:
        return self.location.side, self.location.shelf_idx, self.location.cell_idx


class CellUpdate(CellRequest):
    status: Optional[Literal["available", "occupied", "maintenance", "disabled"]] = None
    note: Optional[str] = Field(default=None, max_length=NOTE_MAX_LENGTH, description="Null clears the note.")
    dimensions: Optional[LayoutDimensions] = Field(
        default=None, description="A changed width blocks the whole shelf until it is recalibrated."
    )


class HandMove(CellRequest):
    object: Literal["item", "tray"]
    direction: Literal["out", "in"]


class TrayMoveRequest(CellRequest):
    direction: Literal["deliver", "return"]
    placement_confirmed: bool = Field(
        default=False, description="The operator confirmed the tray is in the IO box; needed while no scale can tell."
    )


class ConversionRequest(CellRequest):
    target: Literal["single", "bin"]
    dimensions: LayoutDimensions
    new_tray: Literal["home", "outside"] = Field(description="Where the new tray or bin is now.")
    release_items: bool = Field(default=False, description="Record every item of the replaced bin as outside storage.")
    barcode: Optional[str] = Field(
        default=None, min_length=1, max_length=BARCODE_MAX_LENGTH, pattern=r"^[\x20-\x7E]+$"
    )
    compartment_layout: Optional[CompartmentLayoutSettings] = None
    dry_run: bool = Field(default=False, description="Only check the change; nothing is saved.")


class TrayMoveResponse(BaseModel):
    request_id: str
    state: Literal["moving", "completed", "failed"]
    error: Optional[str] = Field(default=None, description="Error code of a failed move")


class LayoutSide(BaseModel):
    side: StorageModuleSide
    can_calibrate: bool = Field(description="The side was fully calibrated once, so one shelf can be calibrated alone.")


class LayoutItem(BaseModel):
    id: int
    barcode: str
    name: str


class LayoutCell(BaseModel):
    location: StorageBinLocationSettings
    type: Literal["single", "bin"]
    configured: bool = Field(description="The cell has a tray size and a taught position.")
    dimensions: Dict[str, float]
    status: Literal["available", "occupied", "maintenance", "disabled"]
    note: Optional[str]
    block: Optional[Literal["tray_out"]]
    position_stale: bool = Field(description="The robot does not go here until the shelf is recalibrated.")
    item: Optional[LayoutItem]
    bin: Optional[BinResponse]


class LayoutResponse(BaseModel):
    sides: List[LayoutSide]
    printer_available: bool
    scanner_available: bool = Field(description="A connected scanner can read a new bin's label.")
    cells: List[LayoutCell]


@router.get("/cells", response_model=LayoutResponse, summary="Read the storage layout", responses=response_docs(errors=(401, 403, 500)))
async def get_layout(session: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """List every cell with its size, state and contents. Admins only."""
    worker = robot_core.robot_worker
    return {
        "sides": [{"side": side, "can_calibrate": can_calibrate_side(side)} for side in StorageModuleSide],
        "printer_available": is_mock_mode() or get_root_config().printer.enabled,
        "scanner_available": is_mock_mode()
        or (worker is not None and worker.get_scanner_status()["connected"] is True),
        "cells": await StorageLayoutService(session).cells(),
    }


@router.put("/cells", summary="Set a cell's status, note and size", responses=response_docs(model=BooleanSuccess, errors=(401, 403, 404, 409, 422)))
async def update_cell(request: CellUpdate, session: AsyncSession = Depends(get_db)) -> Dict[str, bool]:
    """Save the fields the request carries. `available` and `occupied` put the cell in
    service and have to match what it holds; both are refused while its tray is out. A new size
    keeps the cell's type and contents."""
    service = StorageLayoutService(session)
    if request.status is not None or request.dimensions is not None:
        async with layout_change(session):
            if request.dimensions is not None:
                # First, so that a refused size leaves the status alone too.
                await service.check_resize(request.key, request.dimensions.model_dump())
            if request.status is not None:
                await service.set_status(request.key, request.status)
            if request.dimensions is not None:
                await service.resize(request.key, request.dimensions.model_dump())
    if "note" in request.model_fields_set:
        await service.set_note(request.key, (request.note or "").strip() or None)
    return {"success": True}


@router.post("/cells/hand-move", summary="Record a move made by hand", responses=response_docs(model=BooleanSuccess, errors=(401, 403, 404, 409, 422)))
async def record_hand_move(request: HandMove, session: AsyncSession = Depends(get_db)) -> Dict[str, bool]:
    """Record an item a person took out, or a tray or bin a person took out or put back. Nothing moves."""
    if request.object == "item" and request.direction == "in":
        raise api_error(422, "validation_failed", "")
    service = StorageLayoutService(session)
    ended = []
    async with layout_change(session):
        if request.object == "item":
            await service.record_item_out(request.key)
        else:
            tray = await home_bin(session, request.key)
            if tray is not None and await import_holds_bin(session, tray.barcode):
                raise api_error(409, "bin_import_in_progress", "")
            ended = await service.record_tray_move(request.key, request.direction)
    if robot_core.robot_worker is not None:
        for workflow in ended:
            await BinStorageService(session).publish_workflow(robot_core.robot_worker, workflow)
    return {"success": True}


@router.post("/tray-moves", response_model=TrayMoveResponse, summary="Move a single-item tray with the robot", responses=response_docs(errors=(401, 403, 404, 409, 422)))
async def start_tray_move(request: TrayMoveRequest, session: AsyncSession = Depends(get_db)) -> TrayMove:
    """Leave a single-item tray in the IO box, with the item it holds, or put the empty tray back
    from there. A delivered item is recorded as outside storage; the cell stays blocked while its
    tray is out."""
    async with layout_change(session):
        return await StorageLayoutService(session).move_tray(
            request.key, request.direction, request.placement_confirmed
        )


@router.get("/tray-moves/{request_id}", response_model=TrayMoveResponse, summary="Follow a tray move", responses=response_docs(errors=(401, 403, 404)))
async def get_tray_move(request_id: str) -> TrayMove:
    """State of a tray move. 404 means the machine restarted since: check where the tray is."""
    move = tray_move(request_id)
    if move is None:
        raise api_error(404, "tray_move_interrupted", "")
    return move


@router.post("/conversions", summary="Change a cell's type or size", responses=response_docs(model=BooleanSuccess, errors=(401, 403, 404, 409, 422, 500)))
async def convert_cell(request: ConversionRequest, session: AsyncSession = Depends(get_db)) -> Dict[str, bool]:
    """Turn a cell into a single-item tray or a multi-item bin, or change its size. A changed
    width blocks the whole shelf until it is recalibrated. The replaced bin has to be
    empty unless `release_items` is set."""
    if request.target == "bin" and (request.barcode is None or request.compartment_layout is None):
        raise api_error(422, "validation_failed", "")
    conversion = Conversion(
        target=request.target,
        dimensions=request.dimensions.model_dump(),
        new_tray=request.new_tray,
        release_items=request.release_items,
        barcode=request.barcode if request.target == "bin" else None,
        compartments=(
            request.compartment_layout.model_dump()
            if request.target == "bin" and request.compartment_layout is not None
            else None
        ),
    )
    service = StorageLayoutService(session)
    if request.dry_run:
        await service.check_conversion(request.key, conversion)
        return {"success": True}
    async with layout_change(session):
        await service.convert(request.key, conversion)
    return {"success": True}
