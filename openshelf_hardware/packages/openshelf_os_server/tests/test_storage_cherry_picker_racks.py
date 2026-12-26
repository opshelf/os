"""The cherry picker's shelf and racks: an assigned shelf takes no storage and stays reserved
when the bin sync re-pushes the robot's reserved cells; a rack's barcode is its own; a rack's
tray is stored only in a Labware cell, and an ordinary item never is; a dock hands the rack's
grid to its slot and an undock hands it back; a tray lost on a move stays held."""

import copy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from openshelf_os.cherry_picker.assemblies.subassemblies import Labware
from openshelf_os.cherry_picker.assemblies.subassembly_manager import DEFAULTS_DIR
from openshelf_os.storage import Cell, CellStatus, Dimensions, Shelf, StorageGrid

from openshelf_os_server.core import bin_storage, cherry_picker_shelf, racks as racks_module, robot_events
from openshelf_os_server.core.racks import RackError, RackService
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.models import ItemLocation, StorageBin
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.routers import robot as robot_router
from openshelf_os_server.routers.cherry_picker import cherry_picker as cherry_picker_router
from openshelf_os_server.routers.cherry_picker import helpers as cherry_picker_helpers

SHELF = 2
DEFINITIONS = {"labware_24well": Labware.model_validate_json((DEFAULTS_DIR / "labware_24well.json").read_text())}


def _grid() -> StorageGrid:
    """Front shelves 0 to 3, three cells each."""
    cell = lambda index: Cell(
        cell_idx=index,
        status=CellStatus.AVAILABLE,
        item=None,
        calibration_point=None,
        dimensions=Dimensions(width=100, height=100, length=100),
    )
    return StorageGrid(front_module=[Shelf(shelf_idx=shelf, cells=[cell(i) for i in range(3)]) for shelf in range(4)])


def _cells(shelf: int, *cells: int) -> list[SimpleNamespace]:
    """Front shelf `shelf`'s `cells` (every cell of _grid() when none named), as config cells."""
    return [SimpleNamespace(side="front_module", shelf_idx=shelf, cell_idx=cell) for cell in (cells or range(3))]


def _config(shelf_idx: int | None, labware_cells: list | None = None) -> SimpleNamespace:
    """A config with the cherry picker enabled on `shelf_idx` and the given Labware cells."""
    return SimpleNamespace(
        robot=SimpleNamespace(cherry_picker=SimpleNamespace(enabled=True, shelf_idx=shelf_idx)),
        storage=SimpleNamespace(bins=[], empty_cells=[], labware_cells=labware_cells or []),
    )


def _assign(monkeypatch, shelf_idx: int | None, labware_cells: list | None = None) -> SimpleNamespace:
    """Enable the cherry picker with `shelf_idx` assigned, over _grid(); returns the config."""
    config = _config(shelf_idx, labware_cells)
    monkeypatch.setattr(cherry_picker_shelf, "get_root_config", lambda: config)
    grid = _grid()
    monkeypatch.setattr(cherry_picker_shelf, "current_grid", lambda: grid)
    return config


def _empty_cells(*shelves: int) -> list[SimpleNamespace]:
    """Every cell of front `shelves` of _grid(), as Empty cells."""
    return [cell for shelf in shelves for cell in _cells(shelf)]


def _tray(barcode: str, cell_idx: int) -> StorageBin:
    """An empty multi-item tray at home in front shelf 0."""
    return StorageBin(
        barcode=barcode,
        side="front_module",
        shelf_idx=0,
        cell_idx=cell_idx,
        inner_dimensions={"width": 200, "height": 100, "length": 100},
        max_items=6,
        status="at_home",
        active=True,
    )


async def _store_rack(db, barcode: str, cell_idx: int) -> None:
    """Record rack `barcode`'s tray stored in front shelf 0, cell `cell_idx`, as a robot store
    would: an item under the rack's barcode, located there."""
    item = await StorageService(db).create_item(barcode, barcode, {"width": 90, "height": 60, "length": 90})
    db.add(ItemLocation(item_id=item.id, side="front_module", shelf_idx=0, cell_idx=cell_idx))
    await db.commit()


async def test_the_assigned_shelf_takes_no_storage_and_stays_reserved_through_a_bin_sync(monkeypatch):
    # Its cells hold docked trays: an item stored there would be crushed by the next dock. A bin
    # sync replaces the robot's whole reserved set, so it must carry the shelf's cells too.
    _assign(monkeypatch, SHELF)
    pushed: list[set] = []
    robot = SimpleNamespace(
        set_reserved_cell_locations=lambda cells: pushed.append(set(cells)),
        set_stale_cell_locations=lambda cells: None,
    )
    monkeypatch.setattr("openshelf_os_server.core.robot.robot_worker", SimpleNamespace(_robot=robot))
    shelf_cells = {("front_module", SHELF, cell) for cell in range(3)}

    async with AsyncSessionLocal() as db:
        await bin_storage.BinStorageService(db).sync_config()

        assert shelf_cells <= pushed[-1]
        assert await bin_storage.is_reserved_bin_location(("front_module", SHELF, 1), db)
        # Deleting a lower shelf would renumber it; editing its cells would change the set.
        for side, shelf, at_or_above in (("front_module", 1, True), ("front_module", SHELF, False)):
            with pytest.raises(HTTPException) as refused:
                cherry_picker_shelf.ensure_grid_edit_allowed(side, shelf, at_or_above=at_or_above)
            assert refused.value.detail["code"] == "cherry_picker_shelf_assigned"
        cherry_picker_shelf.ensure_grid_edit_allowed("back_module", SHELF)

        # A shelf that already holds storage cannot be taken: its contents would be stranded.
        grid = _grid()
        item = await StorageService(db).create_item("ITEM-ON-SHELF", "Stored", None)
        db.add(ItemLocation(item_id=item.id, side="front_module", shelf_idx=3, cell_idx=0))
        db.add(_tray("TRAY-HOME", 0))  # a tray's home in front shelf 0
        await db.commit()
        assert await cherry_picker_shelf.shelf_assignment_refusal(db, grid, 3) == "cherry_picker_shelf_in_use"
        assert await cherry_picker_shelf.shelf_assignment_refusal(db, grid, 0) == "cherry_picker_shelf_in_use"
        assert await cherry_picker_shelf.shelf_assignment_refusal(db, grid, 9) == "cherry_picker_shelf_not_found"
        # A free shelf is taken only once every cell is of bin type Empty.
        assert await cherry_picker_shelf.shelf_assignment_refusal(db, grid, 1) == "cherry_picker_shelf_not_empty_type"
        cherry_picker_shelf.get_root_config().storage.empty_cells = _empty_cells(1)
        assert await cherry_picker_shelf.shelf_assignment_refusal(db, grid, 1) is None

    _assign(monkeypatch, None)
    async with AsyncSessionLocal() as db:
        await bin_storage.sync_robot_cell_locations(db)
    assert not shelf_cells & pushed[-1]


async def test_a_rack_barcode_is_its_own(monkeypatch):
    # A scan must name one thing: a rack cannot take an item's or a tray's barcode, and a tray
    # cannot take a rack's (its tray is stored as an item under that barcode).
    async with AsyncSessionLocal() as db:
        await StorageService(db).create_item("ITEM-1", "Item", None)
        db.add(_tray("TRAY-1", 0))
        await db.commit()
        racks = RackService(db, DEFINITIONS)

        for barcode, code in (("ITEM-1", "barcode_item_taken"), ("TRAY-1", "barcode_bin_taken")):
            with pytest.raises(RackError) as refused:
                await racks.register(barcode, "labware_24well")
            assert refused.value.code == code
        rack = await racks.register("RACK-1", "labware_24well")

        assert rack.occupancy_grid == [[1] * 6 for _ in range(4)]  # every well holds a tube
        assert await bin_storage.is_reserved_rack_barcode("RACK-1", db)
        # Stored or docked, it cannot be forgotten: its tray would be an item with no rack.
        await _store_rack(db, "RACK-1", 1)
        with pytest.raises(RackError) as refused:
            await racks.delete("RACK-1")
        assert refused.value.code == "rack_stored"


async def test_a_rack_is_stored_only_in_a_labware_cell_and_an_item_never_is(monkeypatch):
    # A Labware cell is where a rack's tray waits to dock: an item stored there would take the
    # rack's place, or ride under the cherry picker. A rack stored anywhere else could never dock.
    _assign(monkeypatch, 3, _cells(0, 1, 2))
    grid = _grid()
    labware = {("front_module", 0, 1), ("front_module", 0, 2)}
    robot = SimpleNamespace(_grid=grid, _labware_cell_locations=labware, _reserved_cell_locations=set(labware))
    worker = SimpleNamespace(_robot=robot)
    async with AsyncSessionLocal() as db:
        racks = RackService(db, DEFINITIONS)
        for barcode in ("RACK-A", "RACK-B", "RACK-C"):
            await racks.register(barcode, "labware_24well")
        assert labware <= await bin_storage.reserved_bin_locations(db)  # automatic storage skips them

        # An item, even one claiming to be labware, is refused a Labware cell.
        item = {"barcode": "ITEM-X", "labware": True, "location": {"side": "front_module", "shelf_idx": 0, "cell_idx": 1}}
        assert await robot_router._route_rack_store(item, db) is False
        assert "labware" not in item
        with pytest.raises(HTTPException) as refused:
            robot_router._validate_requested_store_location(item, worker)
        assert refused.value.detail["code"] == "cell_reserved"

        # A rack goes to the first free Labware cell, or the Labware cell asked for, and nowhere else.
        rack = {"barcode": "RACK-A"}
        assert await robot_router._route_rack_store(rack, db) is True
        assert rack["location"] == {"side": "front_module", "shelf_idx": 0, "cell_idx": 1} and rack["labware"] is True
        robot_router._validate_requested_store_location(rack, worker)
        elsewhere = {"barcode": "RACK-B", "location": {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}}
        with pytest.raises(HTTPException) as refused:
            await robot_router._route_rack_store(elsewhere, db)
        assert refused.value.detail["code"] == "rack_needs_labware_cell"

        # The robot's result records the rack in its cell like any item's: unrecorded, the cell
        # reads free and the next rack is sent onto the tray already there.
        monkeypatch.setattr(robot_events.robot_core, "robot_worker", None)
        stored = {"command": "store_item", "message": "success", "barcode": "RACK-A", "location": rack["location"]}
        await robot_events.process_robot_event({**stored, "command_id": "store-a"})
        assert await racks_module.rack_home(db, "RACK-A") == ("front_module", 0, 1)
        next_rack = {"barcode": "RACK-B"}
        await robot_router._route_rack_store(next_rack, db)
        assert next_rack["location"]["cell_idx"] == 2
        await _store_rack(db, "RACK-B", 2)
        with pytest.raises(RackError) as refused:
            await racks_module.labware_store_location(db, "RACK-C", None)
        assert refused.value.code == "no_labware_cell_free"

        # A retrieve's result frees the cell again.
        await robot_events.process_robot_event({**stored, "command": "retrieve_item", "command_id": "retrieve-a"})
        assert await racks_module.rack_home(db, "RACK-A") is None
        assert await racks_module.labware_store_location(db, "RACK-C", None) == ("front_module", 0, 1)


async def test_assigning_the_shelf_saves_it_and_reserves_its_cells(monkeypatch):
    # The route refuses while the robot has work queued (it was planned against the old
    # reserved set), refuses a shelf it cannot take, then saves the shelf and pushes its cells.
    config = _config(None)
    for module in (cherry_picker_shelf, cherry_picker_router, cherry_picker_helpers):
        monkeypatch.setattr(module, "get_root_config", lambda: config)
    grid = _grid()
    for module in (cherry_picker_shelf, cherry_picker_router, cherry_picker_helpers):
        monkeypatch.setattr(module, "current_grid", lambda: grid)
    saved: list = []

    def update_root_config(apply):
        """Apply the edit to a copy and keep it, as the settings store would."""
        draft = copy.deepcopy(config)
        apply(draft)
        config.robot = draft.robot
        saved.append(draft)

    monkeypatch.setattr(cherry_picker_router, "update_root_config", update_root_config)
    pushed: list[set] = []
    slots = [object(), object(), object()]
    robot = SimpleNamespace(
        set_reserved_cell_locations=lambda cells: pushed.append(set(cells)),
        set_stale_cell_locations=lambda cells: None,
        cherry_picker=SimpleNamespace(subassembly_manager=SimpleNamespace(shelf=SimpleNamespace(slots=slots))),
    )
    worker = SimpleNamespace(_robot=robot, _current_command="store", _command_queue=None)
    monkeypatch.setattr("openshelf_os_server.core.robot.robot_worker", worker)
    request = cherry_picker_router.CherryPickerShelfAssignmentRequest(shelf_idx=SHELF)

    async with AsyncSessionLocal() as db:
        with pytest.raises(HTTPException) as refused:
            await cherry_picker_router.assign_shelf(request, db, worker)
        assert refused.value.status_code == 409 and refused.value.detail["code"] == "robot_busy"
        worker._current_command = None
        missing = cherry_picker_router.CherryPickerShelfAssignmentRequest(shelf_idx=9)
        with pytest.raises(HTTPException) as refused:
            await cherry_picker_router.assign_shelf(missing, db, worker)
        assert refused.value.status_code == 404
        not_empty = cherry_picker_router.CherryPickerShelfAssignmentRequest(shelf_idx=SHELF)
        with pytest.raises(HTTPException) as refused:
            await cherry_picker_router.assign_shelf(not_empty, db, worker)
        assert refused.value.detail["code"] == "cherry_picker_shelf_not_empty_type"
        assert not saved
        config.storage.empty_cells = _empty_cells(SHELF, 3)

        response = await cherry_picker_router.assign_shelf(request, db, worker)

        assert config.robot.cherry_picker.shelf_idx == SHELF
        assert {("front_module", SHELF, cell) for cell in range(3)} <= pushed[-1]
        assert response.cells == [0, 1, 2] and response.top_shelf_idx == 3
        assert response.slot_cells == {1: 0, 2: 1, 3: 2}  # slot 1 sits over the first cell

        # with no shelf named, the top one
        default = cherry_picker_router.CherryPickerShelfAssignmentRequest()
        assert (await cherry_picker_router.assign_shelf(default, db, worker)).shelf_idx == 3


async def test_an_unassigned_cherry_picker_takes_the_top_front_shelf_when_it_is_free(monkeypatch):
    # The default shelf is the top one, the largest index; startup assigns it only when free,
    # and makes its cells Empty, as it does those of a shelf assigned before Empty cells existed.
    config = _config(None)
    monkeypatch.setattr(cherry_picker_shelf, "get_root_config", lambda: config)

    def update_root_config(apply):
        """Apply the edit in place, as the settings store would."""
        apply(config)

    monkeypatch.setattr(cherry_picker_shelf, "update_root_config", update_root_config)
    grid = _grid()
    assert cherry_picker_shelf.top_shelf_idx(grid) == 3

    async with AsyncSessionLocal() as db:
        item = await StorageService(db).create_item("ITEM-TOP", "Stored", None)
        location = ItemLocation(item_id=item.id, side="front_module", shelf_idx=3, cell_idx=1)
        db.add(location)
        await db.commit()
        assert await cherry_picker_shelf.assign_default_shelf(db, grid) is None
        assert config.robot.cherry_picker.shelf_idx is None

        await db.delete(location)
        await db.commit()
        assert await cherry_picker_shelf.assign_default_shelf(db, grid) == 3
        assert config.robot.cherry_picker.shelf_idx == 3
        assert cherry_picker_shelf.empty_cell_locations() == {("front_module", 3, cell) for cell in range(3)}
        # an assigned shelf is kept, even when it is not the top one, and its cells made Empty
        config.robot.cherry_picker.shelf_idx = 1
        assert await cherry_picker_shelf.assign_default_shelf(db, grid) is None
        assert config.robot.cherry_picker.shelf_idx == 1
        assert {("front_module", 1, cell) for cell in range(3)} <= cherry_picker_shelf.empty_cell_locations()


def _docking(monkeypatch, tmp_path):
    """A cherry picker with 4 slots over front shelf 3 (4 cells), a worker that records the
    commands it is given, and front shelf 0 cell 0 a Labware cell."""
    from unittest.mock import AsyncMock

    from openshelf_os.cherry_picker.assemblies.subassembly_manager import (
        SubassemblyManager,
    )
    from openshelf_os.cherry_picker.cherry_picker import CherryPicker
    from openshelf_os.cherry_picker.hardware.gantry import MotionLock
    from openshelf_os.cherry_picker.assemblies.slot_contents import SlotContents

    from openshelf_os_server.core import rack_docking

    config = _config(3, _cells(0, 0))
    grid = _grid()
    grid.front_module[3].cells.append(grid.front_module[3].cells[0].model_copy(update={"cell_idx": 3}))
    monkeypatch.setattr(cherry_picker_shelf, "get_root_config", lambda: config)
    for module in (cherry_picker_shelf, rack_docking):
        monkeypatch.setattr(module, "current_grid", lambda: grid)
    queued: list = []

    async def enqueue_internal(_worker, command):
        """Record the command instead of moving anything."""
        queued.append(command)

    monkeypatch.setattr(rack_docking, "enqueue_internal", enqueue_internal)
    cherry_picker = CherryPicker.__new__(CherryPicker)
    cherry_picker.gantry = SimpleNamespace(_is_in_motion=False)
    cherry_picker.gantry.motion_lock = MotionLock(cherry_picker.gantry)
    cherry_picker.subassembly_manager = SubassemblyManager(tmp_path / "calibrated", DEFAULTS_DIR)
    cherry_picker.slots = SlotContents(cherry_picker.subassembly_manager, cherry_picker.gantry.motion_lock)
    worker = SimpleNamespace(
        _robot=SimpleNamespace(cherry_picker=cherry_picker),
        _current_command=None,
        _command_queue=None,
        needs_reset=lambda: False,
        publish_event=AsyncMock(),
    )
    return rack_docking, worker, cherry_picker, queued


async def test_a_dock_hands_the_rack_grid_to_the_slot_and_an_undock_hands_it_back(monkeypatch, tmp_path):
    # While docked, the cherry picker's shelf holds the live grid; the rack's own row must get
    # the picks back when its tray comes home, or the next dock starts from a stale grid. The
    # tray's home cell stays its own throughout.
    rack_docking, worker, cherry_picker, queued = _docking(monkeypatch, tmp_path)
    grid = [[1] * 6 for _ in range(4)]
    grid[0][0] = 0
    async with AsyncSessionLocal() as db:
        racks = RackService(db, DEFINITIONS)
        await racks.register("RACK-D", "labware_24well", grid)
        service = rack_docking.RackDockingService(db)
        with pytest.raises(bin_storage.BinWorkflowConflict) as refused:  # not stored yet
            await service.start_dock("RACK-D", 2, worker)
        assert refused.value.code == "rack_not_stored"
        await _store_rack(db, "RACK-D", 0)

        move = await service.start_dock("RACK-D", 2, worker)
        command = queued[-1]
        assert (command.barcode, command.source, command.location) == (
            "RACK-D",
            {"side": "front_module", "shelf_idx": 0, "cell_idx": 0},
            {"side": "front_module", "shelf_idx": 3, "cell_idx": 1},
        )
        rack = await racks.get("RACK-D")
        assert rack.dock_status == "docking"
        with pytest.raises(bin_storage.BinWorkflowConflict) as refused:  # one move at a time
            await service.start_dock("RACK-D", 3, worker)
        assert refused.value.code == "rack_docked"

        await service.handle_robot_result(
            {"command": "transfer_tray", "message": "success", "request_id": move.id}, worker
        )
        await db.refresh(rack)
        assert (rack.dock_status, rack.docked_slot_id) == ("docked", 2)
        assert await racks_module.rack_retrieve_refusal(db, "RACK-D") == "rack_docked"
        placed = cherry_picker.subassembly_manager.labware_in(2)
        assert placed.rack_barcode == "RACK-D" and placed.occupancy_grid == grid

        cherry_picker.subassembly_manager.set_well_occupied(2, "A2", False)  # a pick while docked
        move = await service.start_undock("RACK-D", worker)
        assert queued[-1].location == {"side": "front_module", "shelf_idx": 0, "cell_idx": 0}
        await service.handle_robot_result(
            {"command": "transfer_tray", "message": "success", "request_id": move.id}, worker
        )
        await db.refresh(rack)
        home = await racks_module.rack_home(db, "RACK-D")

    assert (rack.dock_status, rack.docked_slot_id) == (None, None)
    assert home == ("front_module", 0, 0)
    assert rack.occupancy_grid[0][:2] == [0, 0]
    assert cherry_picker.subassembly_manager.shelf.slot_from_id(2).labware is None


async def test_a_failed_dock_puts_back_a_tray_that_never_left_and_holds_one_that_did(monkeypatch, tmp_path):
    # A pick whose grip failed never lifted the tray: it is home and can go out again. A failure
    # after the lift leaves the tray anywhere on its route: it must not be retrieved or docked
    # until someone checks it.
    rack_docking, worker, cherry_picker, _queued = _docking(monkeypatch, tmp_path)
    async with AsyncSessionLocal() as db:
        racks = RackService(db, DEFINITIONS)
        await racks.register("RACK-F", "labware_24well")
        await _store_rack(db, "RACK-F", 0)
        service = rack_docking.RackDockingService(db)

        move = await service.start_dock("RACK-F", 1, worker)
        await service.handle_robot_result(
            {"command": "transfer_tray", "message": "failed", "request_id": move.id, "code": "grip_pick_failed"},
            worker,
        )
        rack = await racks.get("RACK-F")
        await db.refresh(rack)
        assert (rack.dock_status, rack.docked_slot_id) == (None, None)

        move = await service.start_dock("RACK-F", 1, worker)
        await service.handle_robot_result(
            {"command": "transfer_tray", "message": "failed", "request_id": move.id, "code": "execution_error"},
            worker,
        )
        await db.refresh(rack)
        assert rack.dock_status == "transfer_failed"
        assert await bin_storage.BinStorageService(db).has_unfinished_motion()
        assert await racks_module.rack_retrieve_refusal(db, "RACK-F") == "rack_docked"
        with pytest.raises(bin_storage.BinWorkflowConflict) as refused:
            await service.start_dock("RACK-F", 1, worker)
        assert refused.value.code == "rack_docked"

        # Its only way back: a person puts it home and marks it so. The dock never placed the
        # rack in the slot, so there is no grid to read back.
        await service.put_home_by_hand("RACK-F", cherry_picker, robot_idle=True)
        await db.refresh(rack)
        assert (rack.dock_status, rack.docked_slot_id) == (None, None)
        assert not await bin_storage.BinStorageService(db).has_unfinished_motion()

        # A docked rack put home by hand gets its slot's grid back.
        move = await service.start_dock("RACK-F", 1, worker)
        await service.handle_robot_result(
            {"command": "transfer_tray", "message": "success", "request_id": move.id}, worker
        )
        cherry_picker.subassembly_manager.set_well_occupied(1, "A1", False)
        await service.put_home_by_hand("RACK-F", cherry_picker, robot_idle=True)
        await db.refresh(rack)
        assert rack.occupancy_grid[0][0] == 0
        assert cherry_picker.subassembly_manager.shelf.slot_from_id(1).labware is None
