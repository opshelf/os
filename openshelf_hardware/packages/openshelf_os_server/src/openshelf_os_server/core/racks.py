"""Cherry picker labware racks: registered by their own barcode and built to one of the cherry
picker's labware definitions.

A rack's tray is stored like any single item, under the rack's barcode: the operator puts it in
the IO box and stores it, and the server routes that store to the first free Labware cell
(labware_store_location). The item's location is the rack's home, the cell docking carries the
tray from and back to. A rack's occupancy grid (1 for a well with a tube, 0 for an empty one)
lives here while its tray is off the cherry picker's shelf; docking hands it to the cherry
picker's slot and undocking takes it back."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from openshelf_os.cherry_picker.assemblies.subassemblies import Labware
from openshelf_os.config.settings import BARCODE_MAX_LENGTH
from openshelf_os_server.core.bin_storage import (
    open_labware_cell_locations,
    reserved_bin_barcodes,
)
from openshelf_os_server.core.cherry_picker_shelf import labware_cell_locations
from openshelf_os_server.database.models import Item, ItemLocation, Rack
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

LOG = logging.getLogger(__name__)

Cell = tuple[str, int, int]


class RackError(RuntimeError):
    """A rack request refused before anything changed. `code` names the operator sentence
    (errors.CODE_MESSAGES) and `status` the HTTP status it is served with."""

    def __init__(self, status: int, code: str, params: dict[str, Any] | None = None):
        """Record the status, the code and any values its sentence names."""
        super().__init__(code)
        self.status = status
        self.code = code
        self.params: dict[str, Any] = dict(params or {})


async def rack_home(session: AsyncSession, barcode: str) -> Cell | None:
    """The cell the tray of rack `barcode` is stored in: its item's location, as (side, shelf,
    cell). None while it is not stored."""
    row = (
        await session.execute(
            select(ItemLocation.side, ItemLocation.shelf_idx, ItemLocation.cell_idx)
            .join(Item, Item.id == ItemLocation.item_id)
            .where(Item.barcode == barcode)
        )
    ).first()
    return (row[0], row[1], row[2]) if row is not None else None


async def free_labware_cell(session: AsyncSession) -> Cell | None:
    """The first Labware cell, by side, shelf and cell, that is open and no stored item is in;
    None when there is none."""
    taken = {
        (side, shelf_idx, cell_idx)
        for side, shelf_idx, cell_idx in (
            await session.execute(select(ItemLocation.side, ItemLocation.shelf_idx, ItemLocation.cell_idx))
        ).all()
    }
    free = sorted(await open_labware_cell_locations(session) - taken)
    return free[0] if free else None


async def labware_store_location(session: AsyncSession, barcode: str, requested: Cell | None) -> Cell | None:
    """Where a store of `barcode` must go when it is a rack's: the requested cell, which must be
    a Labware cell, or the first free one. None when `barcode` is no rack's (an ordinary store).
    Raises RackError rack_needs_labware_cell for a requested cell that is not Labware, and
    no_labware_cell_free when every Labware cell is taken."""
    rack = await session.scalar(select(Rack.id).where(Rack.barcode == barcode))
    if rack is None:
        return None
    if requested is not None:
        if requested not in labware_cell_locations():
            raise RackError(409, "rack_needs_labware_cell")
        return requested
    cell = await free_labware_cell(session)
    if cell is None:
        raise RackError(409, "no_labware_cell_free")
    return cell


async def rack_retrieve_refusal(session: AsyncSession, barcode: str) -> str | None:
    """Why the tray of rack `barcode` cannot be retrieved to the IO box now, as an error code:
    rack_docked while it is docked under the cherry picker, on its way, or lost on a move.
    None for a rack at home, and for a barcode that is no rack's."""
    status = await session.scalar(select(Rack.dock_status).where(Rack.barcode == barcode))
    return "rack_docked" if status is not None else None


class RackService:
    """Register, list and remove racks. `definitions` are the cherry picker's labware
    definitions keyed by name (SubassemblyManager.labware): a rack is built to one of them."""

    def __init__(self, session: AsyncSession, definitions: Mapping[str, Labware]):
        """Work in `session`, checking labware against `definitions`."""
        self.session = session
        self.definitions = definitions

    async def list(self) -> list[tuple[Rack, Cell | None]]:
        """Every rack, by barcode, with the cell its tray is stored in (None when not stored)."""
        racks = (await self.session.scalars(select(Rack).order_by(Rack.barcode))).all()
        homes = {
            barcode: (side, shelf_idx, cell_idx)
            for barcode, side, shelf_idx, cell_idx in (
                await self.session.execute(
                    select(Item.barcode, ItemLocation.side, ItemLocation.shelf_idx, ItemLocation.cell_idx)
                    .join(ItemLocation, ItemLocation.item_id == Item.id)
                    .where(Item.barcode.in_([rack.barcode for rack in racks]))
                )
            ).all()
        }
        return [(rack, homes.get(rack.barcode)) for rack in racks]

    async def get(self, barcode: str) -> Rack:
        """The rack with `barcode`. Raises RackError 404 rack_not_found when there is none."""
        rack = await self.session.scalar(select(Rack).where(Rack.barcode == barcode.strip()))
        if rack is None:
            raise RackError(404, "rack_not_found")
        return rack

    async def register(
        self,
        barcode: str,
        labware_key: str,
        occupancy_grid: list[list[int]] | None = None,
        *,
        filled: bool = True,
    ) -> Rack:
        """Register a rack with `barcode`, built to the labware definition `labware_key`. Its
        grid is `occupancy_grid`; when None, every well holding a tube, or with `filled` False
        every well empty.

        Refused, with nothing saved, for an empty or over-long barcode, a barcode an item, a tray
        or another rack already has, a labware the cherry picker has no definition for, and a
        grid that is not one 1 or 0 per well of that labware."""
        barcode = barcode.strip()
        if not barcode:
            raise RackError(422, "rack_barcode_required")
        if len(barcode) > BARCODE_MAX_LENGTH:
            raise RackError(422, "barcode_too_long", {"max": BARCODE_MAX_LENGTH})
        definition = self.definitions.get(labware_key)
        if definition is None:
            raise RackError(409, "cherry_picker_unknown_labware")
        if occupancy_grid is None and not filled:
            grid = [[0] * definition.columns for _ in range(definition.rows)]
        else:
            grid = self._validated_grid(definition, occupancy_grid)
        # The rack's barcode becomes its tray's item barcode when it is stored.
        if await self.session.scalar(select(Item.id).where(Item.barcode == barcode)) is not None:
            raise RackError(409, "barcode_item_taken")
        if barcode in await reserved_bin_barcodes(self.session):
            raise RackError(409, "barcode_bin_taken")
        rack = Rack(barcode=barcode, labware_key=labware_key, occupancy_grid=grid)
        self.session.add(rack)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            # a rack with this barcode was registered since the checks above
            await self.session.rollback()
            raise RackError(409, "rack_barcode_taken") from exc
        LOG.info("Registered rack %s (%s)", barcode, labware_key)
        return rack

    async def delete(self, barcode: str) -> None:
        """Forget the rack with `barcode`. Refused with rack_not_found when there is no such
        rack, and rack_stored while its tray is stored or docked (retrieve it first)."""
        rack = await self.get(barcode)
        if rack.dock_status is not None or await rack_home(self.session, rack.barcode) is not None:
            raise RackError(409, "rack_stored")
        await self.session.delete(rack)
        await self.session.commit()
        LOG.info("Deleted rack %s", barcode)

    @staticmethod
    def _validated_grid(
        definition: Labware, occupancy_grid: list[list[int]] | None
    ) -> list[list[int]]:
        """`occupancy_grid` checked against `definition` (one 1 or 0 per well), or the
        definition's own grid (every well holding a tube) when None. Raises RackError 422
        rack_occupancy_grid_invalid for a grid of the wrong shape or values."""
        if occupancy_grid is None:
            return [list(row) for row in definition.occupancy_grid]
        try:
            checked = Labware.model_validate(
                {**definition.model_dump(), "occupancy_grid": occupancy_grid}
            )
        except ValidationError as exc:
            raise RackError(422, "rack_occupancy_grid_invalid") from exc
        return [list(row) for row in checked.occupancy_grid]
