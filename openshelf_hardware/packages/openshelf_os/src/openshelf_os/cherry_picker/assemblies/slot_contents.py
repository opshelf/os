"""What the cherry picker's slots hold: labware placed by hand, racks docked on their trays,
and which wells hold a tube (and the checks a pick or place makes against that). Records
only: nothing here moves."""

import logging

from pydantic import ValidationError

from openshelf_os.cherry_picker.assemblies.subassembly_manager import SubassemblyManager
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.hardware.gantry import MotionLock
from openshelf_os.cherry_picker.models import RefusalCode

LOG = logging.getLogger(__name__)


class SlotContents:
    """Changes to the labware in the shelf's slots, each saved with the shelf
    (`subassembly_manager`). Each is refused with BUSY while a cherry picker motion holds
    `motion_lock`, since a pick or place may be working in that labware."""

    def __init__(self, subassembly_manager: SubassemblyManager, motion_lock: MotionLock) -> None:
        """Change the slots of `subassembly_manager`'s shelf under `motion_lock`."""
        self.subassembly_manager = subassembly_manager
        self._motion_lock = motion_lock

    def add_labware(self, slot_id: int, labware_key: str, *, replace: bool = False) -> None:
        """Place a copy of the labware definition `labware_key` in slot `slot_id` and save the
        shelf (SubassemblyManager.add_labware); with `replace`, in place of any labware already
        there. Refused, with nothing changed, with UNKNOWN_LABWARE for a name with no
        definition, UNKNOWN_SLOT for a slot the shelf does not have, SLOT_FULL for a slot that
        already holds labware (without `replace`), RACK_DOCKED for a slot holding a docked
        rack's labware, and BUSY while a cherry picker motion runs, since its well targets
        would change under it."""
        manager = self.subassembly_manager
        if labware_key not in manager.labware:
            raise CherryPickerRefusal(RefusalCode.UNKNOWN_LABWARE, f"No labware named {labware_key}")
        if manager.slot(slot_id).is_occupied and not replace:
            raise CherryPickerRefusal(RefusalCode.SLOT_FULL, f"Slot {slot_id} already holds labware")
        self._refuse_docked_rack(slot_id)
        with self._motion_lock.exclusive(motion=False):
            manager.add_labware(labware_key, slot_id, replace=replace)
        LOG.info("Placed %s in slot %s", labware_key, slot_id)

    def dock_labware(
        self, slot_id: int, labware_key: str, occupancy_grid: list[list[int]], rack_barcode: str
    ) -> None:
        """Record a docked rack in slot `slot_id`: a copy of the definition `labware_key`
        carrying the rack's `occupancy_grid` and `rack_barcode`, the shelf saved. From here the
        shelf holds the rack's live grid, until undock_labware(). Refused as add_labware() is
        (without replace), and with UNKNOWN_LABWARE for a grid that does not fit the labware."""
        manager = self.subassembly_manager
        if labware_key not in manager.labware:
            raise CherryPickerRefusal(RefusalCode.UNKNOWN_LABWARE, f"No labware named {labware_key}")
        if manager.slot(slot_id).is_occupied:
            raise CherryPickerRefusal(RefusalCode.SLOT_FULL, f"Slot {slot_id} already holds labware")
        with self._motion_lock.exclusive(motion=False):
            try:
                manager.add_labware(
                    labware_key, slot_id, occupancy_grid=occupancy_grid, rack_barcode=rack_barcode
                )
            except ValidationError as exc:
                raise CherryPickerRefusal(RefusalCode.UNKNOWN_LABWARE, str(exc)) from exc
        LOG.info("Rack %s docked in slot %s as %s", rack_barcode, slot_id, labware_key)

    def undock_labware(self, slot_id: int, rack_barcode: str) -> list[list[int]]:
        """Take rack `rack_barcode`'s labware out of slot `slot_id`, save the shelf, and return
        its occupancy grid, for the rack's own record. Refused, with nothing changed, with
        UNKNOWN_SLOT or EMPTY_SLOT as labware_in() is, RACK_DOCKED when the slot holds another
        rack or labware placed by hand, and BUSY while a cherry picker motion runs."""
        labware = self.subassembly_manager.labware_in(slot_id)
        if labware.rack_barcode != rack_barcode:
            raise CherryPickerRefusal(
                RefusalCode.RACK_DOCKED, f"Slot {slot_id} does not hold rack {rack_barcode}"
            )
        with self._motion_lock.exclusive(motion=False):
            self.subassembly_manager.remove_labware(slot_id)
        LOG.info("Rack %s undocked from slot %s", rack_barcode, slot_id)
        return [list(row) for row in labware.occupancy_grid]

    def remove_labware(self, slot_id: int) -> None:
        """Take the labware out of slot `slot_id` and save the shelf
        (SubassemblyManager.remove_labware). Refused, with nothing changed, with UNKNOWN_SLOT
        for a slot the shelf does not have, EMPTY_SLOT for a slot with no labware, and BUSY
        while a cherry picker motion runs, since it may be working in that labware; RACK_DOCKED
        for a docked rack's labware (see _refuse_docked_rack)."""
        manager = self.subassembly_manager
        manager.labware_in(slot_id)
        self._refuse_docked_rack(slot_id)
        with self._motion_lock.exclusive(motion=False):
            manager.remove_labware(slot_id)
        LOG.info("Removed the labware from slot %s", slot_id)

    def set_well_occupied(self, slot_id: int, well: str, occupied: bool) -> None:
        """Mark `well` of the labware in slot `slot_id` occupied or empty and save the shelf
        (SubassemblyManager.set_well_occupied). Refused, with nothing changed, with UNKNOWN_SLOT,
        EMPTY_SLOT or UNKNOWN_WELL as well_target() is, and BUSY while a cherry picker motion
        runs, since a pick or place may be changing that well."""
        with self._motion_lock.exclusive(motion=False):
            self.subassembly_manager.set_well_occupied(slot_id, well, occupied)
        LOG.info("Marked %s of slot %s %s", well, slot_id, "occupied" if occupied else "empty")

    def set_labware_occupied(self, slot_id: int, occupied: bool) -> None:
        """Mark every well of the labware in slot `slot_id` occupied or empty and save the
        shelf (SubassemblyManager.set_labware_occupied). Refused, with nothing changed, with
        UNKNOWN_SLOT or EMPTY_SLOT as well_target() is, and BUSY while a cherry picker motion
        runs, since a pick or place may be changing its wells."""
        with self._motion_lock.exclusive(motion=False):
            self.subassembly_manager.set_labware_occupied(slot_id, occupied)
        LOG.info("Marked every well of slot %s %s", slot_id, "occupied" if occupied else "empty")

    def require_well(self, slot_id: int, well: str, *, occupied: bool) -> None:
        """Refuse with WELL_EMPTY when `occupied` is asked of a well the labware's occupancy
        grid marks empty (nothing to pick), and with WELL_OCCUPIED when an empty one is asked
        of a well it marks occupied (no room to place)."""
        if self.subassembly_manager.is_well_occupied(slot_id, well) == occupied:
            return
        if occupied:
            raise CherryPickerRefusal(
                RefusalCode.WELL_EMPTY, f"Well {well} of slot {slot_id} holds no tube"
            )
        raise CherryPickerRefusal(
            RefusalCode.WELL_OCCUPIED, f"Well {well} of slot {slot_id} already holds a tube"
        )

    def _refuse_docked_rack(self, slot_id: int) -> None:
        """Refuse with RACK_DOCKED a hand edit of slot `slot_id` while a docked rack's labware
        is in it: the rack's tray is under the slot, and its grid goes back to the rack when
        the tray undocks."""
        labware = self.subassembly_manager.slot(slot_id).labware
        if labware is not None and labware.rack_barcode is not None:
            raise CherryPickerRefusal(
                RefusalCode.RACK_DOCKED,
                f"Slot {slot_id} holds docked rack {labware.rack_barcode}: undock its bin instead",
            )
