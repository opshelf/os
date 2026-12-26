"""Reads the cherry picker's subassembly and labware files and builds the subassembly tree."""

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from openshelf_os.cherry_picker.assemblies.subassemblies import (
    Labware,
    Shelf,
    Slot,
    Subassembly,
    SubassemblyName,
    shelf_to_laser,
)
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import GantryLaserCal, RefusalCode, ShelfFit
from openshelf_os.runtime_state import RuntimeStatePaths

LOG = logging.getLogger(__name__)

# defaults/ holds the labware definitions, shipped with the code. The device's own <name>.json
# files live with its other calibration data (see default_calibrated_dir).
MODULES_DIR = Path(__file__).parent
DEFAULTS_DIR = MODULES_DIR / "defaults"
# the cherry picker's own subfolder of the robot's calibration folder
CALIBRATED_SUBDIR = "cherry_picker"


def default_calibrated_dir() -> Path:
    """Where the device's cherry picker calibration is saved: its own subfolder of the robot's
    calibration folder for the current mode (data/calibration[/<mode>]/cherry_picker). The
    data folder is a mounted volume, so the files survive a container rebuild, unlike the
    package source. Read when called, so OPENSHELF_DATA_DIR and the mode are current."""
    return RuntimeStatePaths.current().calibration_dir / CALIBRATED_SUBDIR


class SubassemblyManager:
    """The cherry picker's subassemblies and labware definitions, loaded from their files when
    the manager is made.

    `subassemblies` is the tree keyed by name (gripper, laser, shelf); the shelf's slots hang
    from the shelf, and each slot holds the labware placed in it, if any. `labware` holds the
    labware definitions keyed by file name."""

    def __init__(
        self, calibrated_dir: Path | None = None, defaults_dir: Path = DEFAULTS_DIR
    ) -> None:
        """Load the subassemblies from `calibrated_dir` (default_calibrated_dir() when None)
        and the labware from `defaults_dir` (see load_subassemblies). Raises what
        load_subassemblies() raises."""
        self.calibrated_dir = calibrated_dir if calibrated_dir is not None else default_calibrated_dir()
        self.defaults_dir = defaults_dir
        self.subassemblies, self.labware = self.load_subassemblies()

    @property
    def shelf_path(self) -> Path:
        """Where the shelf and its slots are saved."""
        return self.calibrated_dir / f"{SubassemblyName.SHELF.value}.json"

    @property
    def laser_path(self) -> Path:
        """Where the laser's calibrated position is saved."""
        return self.calibrated_dir / f"{SubassemblyName.LASER.value}.json"

    @property
    def laser_cal_path(self) -> Path:
        """Where the gantry and laser positions behind the last laser calibration are saved."""
        return self.calibrated_dir / "gantry_laser_cal.json"

    @property
    def shelf_cal_path(self) -> Path:
        """Where the shelf fit behind the last shelf calibration is saved."""
        return self.calibrated_dir / "shelf_cal.json"

    @property
    def laser(self) -> Subassembly:
        """The laser in the tree."""
        return self.subassemblies[SubassemblyName.LASER]

    @property
    def shelf(self) -> Shelf:
        """The shelf in the tree."""
        return cast(Shelf, self.subassemblies[SubassemblyName.SHELF])

    def load_subassemblies(
        self,
    ) -> tuple[dict[SubassemblyName, Subassembly], dict[str, Labware]]:
        """The cherry picker's subassemblies built into one tree and keyed by name, and the
        labware definitions keyed by file name.

        The tree is the gripper at the root (its frame is the machine's gantry axes, with the origin at
        home), the laser on the gripper, the shelf on the laser, and the shelf's slots on the
        shelf. The laser is read from `laser.json` in the calibrated folder when it exists,
        and otherwise built from its defaults. The shelf and its slots are read from
        `shelf.json` there (read_shelf); when that file does not exist the shelf is built from
        its defaults, given `num_slots` slots (see _lay_out_slots), and saved there
        (write_shelf), so later loads read the same slots back.

        The labware are every `<file name>.json` in the defaults folder and every
        `labware_*.json` in the calibrated folder, keyed by file name without `.json`, which
        must be `labware_<labware_name>`; a calibrated file is read in place of the default of
        the same name. They are definitions: none is placed in a slot. Placed labware, its
        occupancy grid included, is read from `shelf.json`, nested under its slot.

        Raises ValueError (pydantic's ValidationError) for a file its model refuses, and
        ValueError for a laser file that names another subassembly or a labware file whose name
        does not match its labware_name."""
        gripper = Subassembly(name=SubassemblyName.GRIPPER)
        subassemblies: dict[SubassemblyName, Subassembly] = {
            SubassemblyName.GRIPPER: gripper
        }

        if self.laser_path.is_file():
            laser = Subassembly.model_validate_json(self.laser_path.read_text())
            if laser.name != SubassemblyName.LASER:
                raise ValueError(f"{self.laser_path} describes {laser.name}, not the laser")
        else:
            laser = Subassembly(name=SubassemblyName.LASER)
        gripper.attach(laser)
        subassemblies[SubassemblyName.LASER] = laser

        # the device's own definitions first: one there stands in for the default of its name
        paths = {path.stem: path for path in sorted(self.defaults_dir.glob("*.json"))}
        paths.update({path.stem: path for path in sorted(self.calibrated_dir.glob("labware_*.json"))})
        labware: dict[str, Labware] = {}
        for key, path in sorted(paths.items()):
            definition = Labware.model_validate_json(path.read_text())
            if key != f"labware_{definition.labware_name}":
                raise ValueError(
                    f"{path} names labware {definition.labware_name}: it must be "
                    f"labware_{definition.labware_name}.json"
                )
            labware[key] = definition

        # after the definitions: an old shelf file's labware is matched to one of them
        if self.shelf_path.is_file():
            shelf = self.read_shelf(labware)
        else:
            shelf = Shelf()
            self._lay_out_slots(shelf)
            self.write_shelf(shelf)
        laser.attach(shelf)
        subassemblies[SubassemblyName.SHELF] = shelf
        return subassemblies, labware

    def add_labware(
        self,
        labware_key: str,
        slot_id: int,
        *,
        replace: bool = False,
        occupancy_grid: list[list[int]] | None = None,
        rack_barcode: str | None = None,
    ) -> Labware:
        """Place a copy of the labware definition `labware_key` in slot `slot_id`, save the
        shelf, and return the placed labware. The copy is its own object, so one definition
        can sit in several slots. With `replace`, labware already in the slot is taken out
        first, in the same save. A docked rack's labware carries its `occupancy_grid` (every
        well occupied when None) and `rack_barcode`.

        Raises ValueError for an unknown key or slot, a grid that does not fit the labware, or
        (without `replace`) a slot that already holds a labware; nothing changes then. If the
        shelf cannot be saved the slot is put back as it was (the replaced labware included)
        and the error is raised."""
        definition = self.labware.get(labware_key)
        if definition is None:
            raise ValueError(f"No labware named {labware_key}")
        slot = self.shelf.slot_from_id(slot_id)
        previous = slot.labware if replace else None
        placed = Labware.model_validate(
            {
                **definition.model_dump(),
                "occupancy_grid": occupancy_grid if occupancy_grid is not None else [],
                "rack_barcode": rack_barcode,
            }
        )
        if previous is not None:
            slot.detach(previous)
        try:
            slot.attach(placed)
            self.write_shelf(self.shelf)
        except BaseException:
            if placed.parent is slot:
                slot.detach(placed)
            if previous is not None:
                slot.attach(previous)
            raise
        return placed

    def remove_labware(self, slot_id: int) -> Labware:
        """Take the labware out of slot `slot_id`, save the shelf, and return the labware.

        Raises ValueError for an unknown or empty slot; nothing changes then. If the shelf
        cannot be saved the labware is put back and the error is raised."""
        slot = self.shelf.slot_from_id(slot_id)
        removed = slot.labware
        if removed is None:
            raise ValueError(f"Slot {slot_id} holds no labware")
        slot.detach(removed)
        try:
            self.write_shelf(self.shelf)
        except BaseException:
            slot.attach(removed)
            raise
        return removed

    def _well_cell(self, slot_id: int, well: str) -> tuple[Labware, int, int]:
        """The labware in slot `slot_id` and the row and column of `well` in its occupancy
        grid. Raises CherryPickerRefusal UNKNOWN_SLOT, EMPTY_SLOT or UNKNOWN_WELL as
        well_target() does."""
        labware = self.labware_in(slot_id)
        try:
            row, column = labware.well_index(well)
        except ValueError as exc:
            raise CherryPickerRefusal(RefusalCode.UNKNOWN_WELL, str(exc)) from exc
        return labware, row, column

    def is_well_occupied(self, slot_id: int, well: str) -> bool:
        """True when the occupancy grid of the labware in slot `slot_id` marks `well` as
        holding a tube (1). Raises as _well_cell() does."""
        labware, row, column = self._well_cell(slot_id, well)
        return labware.occupancy_grid[row][column] == 1

    def next_well(self, slot_id: int, *, occupied: bool) -> str:
        """The first well of the labware in slot `slot_id`, in reading order (see
        Labware.first_well), that holds a tube (`occupied`, for a pick) or is empty (for a
        place). Raises CherryPickerRefusal as labware_in() does, LABWARE_EMPTY when no well
        holds a tube, and LABWARE_FULL when every well does."""
        well = self.labware_in(slot_id).first_well(occupied=occupied)
        if well is not None:
            return well
        if occupied:
            raise CherryPickerRefusal(
                RefusalCode.LABWARE_EMPTY, f"No well of slot {slot_id} holds a tube"
            )
        raise CherryPickerRefusal(RefusalCode.LABWARE_FULL, f"Every well of slot {slot_id} holds a tube")

    def set_well_occupied(self, slot_id: int, well: str, occupied: bool) -> None:
        """Mark `well` of the labware in slot `slot_id` occupied (1 in its occupancy grid) or
        empty (0), and save the shelf, the labware nested under its slot.

        Raises as _well_cell() does; nothing changes then. If the shelf cannot be saved the
        well is put back and the error is raised."""
        labware, row, column = self._well_cell(slot_id, well)
        previous = labware.occupancy_grid[row][column]
        labware.occupancy_grid[row][column] = 1 if occupied else 0
        try:
            self.write_shelf(self.shelf)
        except BaseException:
            labware.occupancy_grid[row][column] = previous
            raise

    def set_labware_occupied(self, slot_id: int, occupied: bool) -> None:
        """Mark every well of the labware in slot `slot_id` occupied (1 in its occupancy grid)
        or empty (0), and save the shelf, the labware nested under its slot.

        Raises as labware_in() does; nothing changes then. If the shelf cannot be saved the
        grid is put back and the error is raised."""
        labware = self.labware_in(slot_id)
        previous = labware.occupancy_grid
        cell = 1 if occupied else 0
        labware.occupancy_grid = [[cell] * labware.columns for _ in range(labware.rows)]
        try:
            self.write_shelf(self.shelf)
        except BaseException:
            labware.occupancy_grid = previous
            raise

    def calibrate_laser(self, cal: GantryLaserCal) -> tuple[float, float, float]:
        """Place the laser at `cal`'s laser_offset() in the gripper's frame, save `cal` to
        laser_cal_path and the laser to laser_path, and return the new position.

        The laser object in the tree is moved in place (its transform kept), so the shelf and
        everything on it follow. Raises ValueError unless both sides of `cal` and its laser
        reading are set (see GantryLaserCal.laser_offset); nothing changes then. If either file
        cannot be saved the laser is put back where it was and the error is raised."""
        x, y, z = cal.laser_offset()
        laser = self.laser
        previous = laser.x, laser.y, laser.z
        laser.x, laser.y, laser.z = x, y, z
        try:
            self.calibrated_dir.mkdir(parents=True, exist_ok=True)
            # the record first: if it fails, laser.json still matches the laser put back
            self.laser_cal_path.write_text(cal.model_dump_json(indent=4) + "\n")
            self.laser_path.write_text(laser.model_dump_json(indent=4) + "\n")
        except BaseException:
            laser.x, laser.y, laser.z = previous
            raise
        return x, y, z

    def set_laser_offset(self, x_mm: float, y_mm: float, z_mm: float) -> None:
        """Place the laser at (`x_mm`, `y_mm`, `z_mm`) in the gripper's frame, as entered by
        hand, and save it to laser_path. The laser is moved in place (its transform kept), so
        the shelf and everything on it follow. laser_cal_path keeps the last measured
        calibration, which this offset then no longer matches. If the file cannot be saved the
        laser is put back where it was and the error is raised."""
        laser = self.laser
        previous = laser.x, laser.y, laser.z
        laser.x, laser.y, laser.z = x_mm, y_mm, z_mm
        try:
            self.calibrated_dir.mkdir(parents=True, exist_ok=True)
            self.laser_path.write_text(laser.model_dump_json(indent=4) + "\n")
        except BaseException:
            laser.x, laser.y, laser.z = previous
            raise

    def calibrate_shelf(self, fit: ShelfFit) -> None:
        """Place the shelf's origin at `fit`'s X and Y in the laser's frame and at its floor
        reading in Z (the floor, with the shelf's Z growing up from it), turn its axes by
        `fit`'s rotation from the nominal ones (shelf_to_laser), lay out `fit`'s slots along the
        shelf's Y, and save `fit` (origin and rotation included) to shelf_cal_path and the shelf,
        transform included, to shelf_path.

        Slot n sits at (0, (n - 1) * pitch) on the shelf: the first at the shelf's origin, each
        sharing its X. The shelf and slot objects are changed in place, by slot id, so labware
        stays in its slot. Slots past the new count are taken off and new ones added. Each
        slot's Z is left as it is: on the floor, at 0.

        Refused with SLOT_OCCUPIED, before anything changes, when a slot the new count drops
        holds labware. If either file cannot be saved, the shelf and slots are put back as they
        were and the error is raised."""
        shelf = self.shelf
        dropped = [slot.id for slot in shelf.slots if slot.id > fit.num_slots and slot.is_occupied]
        if dropped:
            raise CherryPickerRefusal(
                RefusalCode.SLOT_OCCUPIED,
                f"Slots {dropped} hold labware and the calibrated shelf has {fit.num_slots} slots",
            )
        previous_shelf = shelf.x, shelf.y, shelf.z, shelf.num_slots, shelf.pitch, shelf.transform
        previous_slots = [(slot, slot.x, slot.y) for slot in shelf.slots]
        try:
            for slot in shelf.slots:
                if slot.id > fit.num_slots:
                    shelf.detach(slot)
            shelf.x, shelf.y, shelf.z = fit.x_mm, fit.y_mm, fit.floor_mm
            shelf.transform = shelf_to_laser(fit.rotation)
            shelf.num_slots, shelf.pitch = fit.num_slots, fit.pitch_mm
            kept = {slot.id: slot for slot in shelf.slots}
            for slot_id in range(1, fit.num_slots + 1):
                slot = kept.get(slot_id)
                if slot is None:
                    slot = Slot(id=slot_id)
                    shelf.attach(slot)
                slot.x, slot.y = 0.0, (slot_id - 1) * fit.pitch_mm
            self.calibrated_dir.mkdir(parents=True, exist_ok=True)
            # the record first: if it fails, shelf.json still matches the shelf put back
            self.shelf_cal_path.write_text(json.dumps(asdict(fit), indent=4) + "\n")
            self.write_shelf(shelf)
        except BaseException:
            for slot in shelf.slots:
                shelf.detach(slot)
            shelf.x, shelf.y, shelf.z, shelf.num_slots, shelf.pitch, shelf.transform = previous_shelf
            for slot, x, y in previous_slots:
                slot.x, slot.y = x, y
                shelf.attach(slot)
            raise

    def laser_target(
        self, gantry_x: float, gantry_y: float, reading_mm: float
    ) -> tuple[float, float, float]:
        """Where the gripper touches the surface the laser reads `reading_mm` away from with the
        gantry at (`gantry_x`, `gantry_y`): that point in the laser's frame (the gantry X, Y,
        with the reading as Z) taken into the gripper's frame, which adds the calibrated laser
        offset. The laser sits at a fixed height, so the gantry's Z does not enter."""
        point = (gantry_x, gantry_y, reading_mm)
        return self.laser.transform_point(point, self.subassemblies[SubassemblyName.GRIPPER])

    def slot(self, slot_id: int) -> Slot:
        """The shelf's slot `slot_id`. Raises CherryPickerRefusal UNKNOWN_SLOT when the shelf
        has no such slot."""
        try:
            return self.shelf.slot_from_id(slot_id)
        except ValueError as exc:
            raise CherryPickerRefusal(RefusalCode.UNKNOWN_SLOT, str(exc)) from exc

    def labware_in(self, slot_id: int) -> Labware:
        """The labware in slot `slot_id`. Raises CherryPickerRefusal UNKNOWN_SLOT as slot()
        does, and EMPTY_SLOT when the slot holds no labware."""
        labware = self.slot(slot_id).labware
        if labware is None:
            raise CherryPickerRefusal(RefusalCode.EMPTY_SLOT, f"Slot {slot_id} holds no labware")
        return labware

    def slot_origin(self, slot_id: int) -> tuple[float, float, float]:
        """Where slot `slot_id`'s origin is in the gripper's frame: the X, Y, Z the gripper goes
        to for it. Raises CherryPickerRefusal UNKNOWN_SLOT as slot() does."""
        gripper = self.subassemblies[SubassemblyName.GRIPPER]
        return self.slot(slot_id).transform_point((0.0, 0.0, 0.0), gripper)

    def labware_key(self, labware: Labware) -> str | None:
        """The name of the definition `labware` was placed from: the one it still matches field
        for field, its occupancy grid aside (that changes as tubes move). None when it matches
        none (its definition file changed since)."""
        # The occupancy grid changes as tubes move, and a docked rack's barcode is its own.
        exclude = {"occupancy_grid", "rack_barcode"}
        placed = labware.model_dump(exclude=exclude)
        return next(
            (
                key
                for key, definition in self.labware.items()
                if definition.model_dump(exclude=exclude) == placed
            ),
            None,
        )

    def well_target(
        self, slot_id: int, well: str, *, grip: bool = False
    ) -> tuple[float, float, float]:
        """Where the gripper goes for `well` of the labware in slot `slot_id`: the well's x, y
        at the labware's tube top (its `tube_top`), or with `grip` at the height a pick or
        place stops, just above it (its `tube_top_offset`), taken from the labware's frame into the
        gripper's. Raises CherryPickerRefusal UNKNOWN_SLOT, EMPTY_SLOT or UNKNOWN_WELL for a
        slot the shelf does not have, a slot with no labware, or a well the labware does not
        have."""
        labware = self.labware_in(slot_id)
        try:
            well_x, well_y = labware.well_position(well)
        except ValueError as exc:
            raise CherryPickerRefusal(RefusalCode.UNKNOWN_WELL, str(exc)) from exc
        gripper = self.subassemblies[SubassemblyName.GRIPPER]
        z = labware.tube_top_offset if grip else labware.tube_top
        return labware.transform_point((well_x, well_y, z), gripper)

    def read_shelf(self, definitions: dict[str, Labware] | None = None) -> Shelf:
        """The shelf saved by write_shelf(), with its slots and their labware attached. A file
        without a "slots" list gets its slots laid out from num_slots. Labware saved before it
        had a labware_name takes the name of the one entry of `definitions` it matches; labware
        that still cannot be read is logged and its slot left empty, so one stale entry does not
        stop the cherry picker, and the robot with it, from starting."""
        text = self.shelf_path.read_text()
        shelf = Shelf.model_validate_json(text)
        slots = json.loads(text).get("slots")
        if slots is None:
            self._lay_out_slots(shelf)
            return shelf
        for slot_data in slots:
            labware_data = slot_data.pop("labware", None)
            slot = Slot.model_validate(slot_data)
            shelf.attach(slot)
            if labware_data is not None:
                placed = self._read_placed_labware(labware_data, definitions or {}, slot.id)
                if placed is not None:
                    slot.attach(placed)
        return shelf

    @staticmethod
    def _read_placed_labware(
        data: dict, definitions: dict[str, Labware], slot_id: int
    ) -> Labware | None:
        """The labware saved in slot `slot_id`, or None (logged) when it cannot be read. Data
        without a labware_name, written before that field existed, takes the name of the one
        definition with its rows and columns; its own geometry is kept as saved, even where the
        definition has changed since."""
        try:
            return Labware.model_validate(data)
        except ValidationError as exc:
            error = exc
        if "labware_name" not in data:
            names = {
                definition.labware_name
                for definition in definitions.values()
                if (definition.rows, definition.columns) == (data.get("rows"), data.get("columns"))
            }
            if len(names) == 1:
                (name,) = names
                try:
                    placed = Labware.model_validate({**data, "labware_name": name})
                except ValidationError as exc:
                    error = exc
                else:
                    LOG.info("Slot %s labware has no labware_name; read it as %s", slot_id, name)
                    return placed
        LOG.warning("Slot %s labware cannot be read, so the slot is left empty: %s", slot_id, error)
        return None

    def write_shelf(self, shelf: Shelf) -> None:
        """Save `shelf` to shelf_path with its slots under "slots", each slot with the full
        labware in it under "labware" (null when empty). The parent links are not part of a
        subassembly's own JSON, so the children are written alongside it."""
        data = shelf.model_dump(mode="json")
        data["slots"] = [
            {
                **slot.model_dump(mode="json"),
                "labware": None
                if slot.labware is None
                else slot.labware.model_dump(mode="json"),
            }
            for slot in shelf.slots
        ]
        self.shelf_path.parent.mkdir(parents=True, exist_ok=True)
        self.shelf_path.write_text(json.dumps(data, indent=4) + "\n")

    @staticmethod
    def _lay_out_slots(shelf: Shelf) -> None:
        """Attach `num_slots` slots to `shelf`, numbered from 1: the first at the shelf's
        origin and each next one `pitch` mm further along the shelf's Y (the gantry's -X). The
        slots share the shelf's X and its axes."""
        for index in range(shelf.num_slots):
            shelf.attach(Slot(id=index + 1, y=index * shelf.pitch))
