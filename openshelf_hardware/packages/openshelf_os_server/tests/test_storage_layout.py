"""Customer edits of the storage layout, through the API, on a real grid file and config."""

import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from openshelf_os.robot.commands import RetrieveItemCommand, StoreItemCommand
from openshelf_os.robot.core import Robot
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellItem,
    CellStatus,
    Dimensions,
    Shelf,
    StorageGrid,
    StorageModuleCellLocation,
    StorageModuleSide,
)
from openshelf_os_server import settings
from openshelf_os_server.core import robot as robot_core
from openshelf_os_server.core import cherry_picker_shelf, import_jobs, robot_events, storage_layout
from openshelf_os_server.core.bin_storage import BinStorageService, unavailable_cell_locations
from openshelf_os_server.core.cell_states import ensure_cell_state, mark_positions_current
from openshelf_os_server.core.import_jobs import ImportJobService
from openshelf_os_server.core.init_progress import OVERALL_INITIALIZING, get_init_tracker
from openshelf_os_server.core.laser_auto_calibration import LaserAutoCalibrationScope
from openshelf_os_server.core.mock_robot import MockRobotRuntime
from openshelf_os_server.core.storage_layout import ensure_calibration_allowed, recover_storage_layout
from openshelf_os_server.database.models import (
    Item,
    ItemLocation,
    Rack,
    StorageBin,
    StorageBinItem,
    StorageBinWorkflow,
    StorageCellConversion,
)
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.main import app
from openshelf_os_server.routers import robot as robot_router
from openshelf_os_server.routers.auth_deps import get_current_user
from sqlalchemy import func, select

FRONT = "front_module"
SIZE = {"width": 80.0, "height": 100.0, "length": 300.0}
BIN = {"barcode": "BIN-1", "compartment_layout": {"rows": 1, "columns": 2}}


def at(cell_idx: int, shelf_idx: int = 0) -> dict:
    return {"side": FRONT, "shelf_idx": shelf_idx, "cell_idx": cell_idx}


def key(cell_idx: int, shelf_idx: int = 0) -> tuple[str, int, int]:
    return FRONT, shelf_idx, cell_idx


class FakeWorker:
    """A worker that queues commands and never moves, around the real cell bookkeeping."""

    scale_enabled = True

    def __init__(self, grid: StorageGrid) -> None:
        self.commands: list = []
        self.events: list = []
        self.is_io_box_occupied = False
        self.is_scale_readable = True
        self.is_tray_in_io_box = False
        self._robot = SimpleNamespace(
            _grid=grid, _demo_cell_map=None, _logger=MagicMock(), _reserved_cell_locations=set()
        )
        for name in ("set_reserved_cell_locations", "set_stale_cell_locations", "_stale_cell_error"):
            setattr(self._robot, name, MethodType(getattr(Robot, name), self._robot))

    async def enqueue_command(self, command) -> None:
        self.commands.append(command)

    async def publish_event(self, event) -> None:
        self.events.append(event)

    async def get_status_snapshot(self, force_refresh: bool = False) -> None: ...

    async def refresh_tray_on_tool(self) -> bool:
        return False

    def get_cached_scale_status(self):
        return SimpleNamespace(occupied=self.is_io_box_occupied) if self.is_scale_readable else None

    async def get_scale_data(self):
        raise RuntimeError("Could not read the scale")

    def io_box_holds_tray(self) -> bool:
        return self.is_tray_in_io_box

    def get_scanner_status(self) -> dict:
        return {"connected": True, "enabled": True}

    def get_cached_scale_status_age_s(self) -> float:
        return 0.1

    def drain_motor_time(self) -> float:
        return 0.0

    def needs_reset(self) -> bool:
        return False


@pytest.fixture
def grid_path(tmp_path, monkeypatch):
    """A config and a grid file of their own: two front shelves of three cells."""
    path = tmp_path / "storage.json"
    StorageGrid(
        front_module=[
            Shelf(
                shelf_idx=shelf_idx,
                cells=[
                    Cell(
                        cell_idx=cell_idx,
                        status=CellStatus.AVAILABLE,
                        item=None,
                        calibration_point=CalibrationCoordinate(
                            x=100.0 + 100 * cell_idx, y=50.0 + 150 * shelf_idx, z_offset=5.0
                        ),
                        dimensions=Dimensions(**SIZE),
                    )
                    for cell_idx in range(3)
                ],
            )
            for shelf_idx in range(2)
        ],
        back_module=[],
        filename=str(path),
    ).save()
    config = settings._build_minimal_config({})
    config.setdefault("robot", {}).setdefault("grid", {})["path"] = str(path)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setattr(settings, "CONFIG_PATH", config_path)
    settings.clear_config_cache()
    monkeypatch.setattr(
        storage_layout, "_configured_taught_status", lambda *_: SimpleNamespace(xy_taught=True)
    )
    yield path
    settings.clear_config_cache()


@pytest.fixture
def worker(grid_path, monkeypatch) -> FakeWorker:
    fake = FakeWorker(StorageGrid.load_from_file(str(grid_path)))
    monkeypatch.setattr(robot_core, "robot_worker", fake)
    return fake


async def add_item(barcode: str, cell_idx: int | None = None) -> int:
    async with AsyncSessionLocal() as session:
        item = Item(barcode=barcode, name=barcode, dimensions={"width": 10, "height": 10, "length": 10})
        session.add(item)
        await session.flush()
        if cell_idx is not None:
            session.add(ItemLocation(item_id=item.id, side=FRONT, shelf_idx=0, cell_idx=cell_idx))
        await session.commit()
        return item.id


async def convert(client, cell_idx: int, **changes):
    body = {
        "location": at(cell_idx),
        "target": "single",
        "dimensions": SIZE,
        "new_tray": "home",
        **changes,
    }
    return await client.post("/api/storage-layout/conversions", json=body)


async def layout_cell(client, cell_idx: int) -> dict:
    response = await client.get("/api/storage-layout/cells")
    assert response.status_code == 200, response.text
    return next(cell for cell in response.json()["cells"] if cell["location"] == at(cell_idx))


async def put_tray_out(cell_idx: int) -> None:
    """A single-item tray a person took out, as an interrupted delivery leaves the cell."""
    async with AsyncSessionLocal() as session:
        (await ensure_cell_state(session, key(cell_idx))).block = "tray_out"
        await session.commit()
        await storage_layout.sync_robot_cell_locations(session)


def code(response) -> str:
    assert response.status_code >= 400, response.text
    return response.json()["detail"]["code"]


async def finish(worker: FakeWorker, message: str = "success", **extra) -> None:
    """Report the last queued command as the robot would."""
    command = worker.commands[-1]
    barcode = getattr(command, "barcode", None) or command.item["barcode"]
    await robot_events._apply_robot_event(
        {
            "command": command.command,
            "message": message,
            "request_id": command.request_id,
            "barcode": barcode,
            "location": at(0),
            **extra,
        },
        worker,
    )


async def test_a_cell_out_of_service_takes_no_item_until_it_is_available_again(client, worker) -> None:
    for cell_idx, status in ((0, "disabled"), (1, "maintenance")):
        response = await client.put(
            "/api/storage-layout/cells", json={"location": at(cell_idx), "status": status, "note": " Broken "}
        )
        assert response.status_code == 200, response.text

    cell = await layout_cell(client, 0)
    assert (cell["status"], cell["note"]) == ("disabled", "Broken")
    item = CellItem(dimensions=Dimensions(width=10, height=10, length=10))
    robot = worker._robot
    slot = robot._grid.find_best_slot_for_item(item, excluded_locations=robot._reserved_cell_locations)
    assert (slot.shelf_idx, slot.cell_idx) not in {(0, 0), (0, 1)}

    response = await client.put("/api/storage-layout/cells", json={"location": at(0), "status": "available"})
    assert response.status_code == 200
    cell = await layout_cell(client, 0)
    # The request named no note, so the note stays.
    assert (cell["status"], cell["note"]) == ("available", "Broken")

    # Only an item makes a cell occupied; without one it would be out of service under another name.
    occupied = {"location": at(0), "status": "occupied"}
    assert code(await client.put("/api/storage-layout/cells", json=occupied)) == "cell_holds_no_item"
    await add_item("ITEM-1", 0)
    for status in ("maintenance", "occupied"):
        response = await client.put("/api/storage-layout/cells", json={**occupied, "status": status})
        assert response.status_code == 200, response.text
        assert (await layout_cell(client, 0))["status"] == status


async def test_a_status_whose_save_failed_is_written_by_the_retry(client, worker, grid_path, monkeypatch) -> None:
    disable = {"location": at(0), "status": "disabled"}
    with monkeypatch.context() as patch:
        patch.setattr(StorageGrid, "save", MagicMock(side_effect=OSError("disk full")))
        assert code(await client.put("/api/storage-layout/cells", json=disable)) == "hardware_io"

    assert (await client.put("/api/storage-layout/cells", json=disable)).status_code == 200
    assert StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[0].status == CellStatus.DISABLED


async def test_an_item_taken_out_by_hand_is_outside_and_its_record_stays(client, worker) -> None:
    item_id = await add_item("ITEM-1", 0)
    refused = await client.put("/api/storage-layout/cells", json={"location": at(0), "status": "available"})
    assert code(refused) == "cell_holds_item"
    assert code(await convert(client, 0)) == "cell_holds_item"
    assert worker.events == []

    response = await client.post("/api/storage-layout/cells/item-outside", json={"location": at(0)})
    assert response.status_code == 200, response.text
    # Other open screens refetch on this.
    assert worker.events == [{"kind": "inventory_changed"}]
    cell = await layout_cell(client, 0)
    assert (cell["item"], cell["block"]) == (None, None)
    async with AsyncSessionLocal() as session:
        assert await session.get(Item, item_id) is not None
        assert await session.scalar(select(func.count()).select_from(ItemLocation)) == 0


async def test_a_tray_goes_out_and_back_without_becoming_inventory(client, worker) -> None:
    deliver = {"location": at(0), "direction": "deliver"}
    back = {"location": at(0), "direction": "return", "placement_confirmed": True}
    assert code(await client.post("/api/storage-layout/tray-moves", json=back)) == "cell_tray_home"

    started = (await client.post("/api/storage-layout/tray-moves", json=deliver)).json()
    assert started["state"] == "moving"
    assert worker.commands[-1].requires_empty_io_box is True
    # From the moment it is queued, no store may pick the cell.
    assert key(0) in worker._robot._reserved_cell_locations
    await finish(worker)
    followed = await client.get(f"/api/storage-layout/tray-moves/{started['request_id']}")
    assert followed.json()["state"] == "completed"
    assert (await layout_cell(client, 0))["block"] == "tray_out"

    assert code(await client.post("/api/storage-layout/tray-moves", json=back)) == "io_box_empty"
    # With the scale offline the operator's word counts, but only when it was given.
    worker.is_scale_readable = False
    unconfirmed = {**back, "placement_confirmed": False}
    assert code(await client.post("/api/storage-layout/tray-moves", json=unconfirmed)) == "io_box_empty"
    assert (await client.post("/api/storage-layout/tray-moves", json=back)).status_code == 200
    await finish(worker)
    assert (await layout_cell(client, 0))["block"] is None
    async with AsyncSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(Item)) == 0
        assert await session.scalar(select(func.count()).select_from(ItemLocation)) == 0


async def test_no_item_or_bin_is_recorded_in_a_cell_whose_tray_is_out(client, worker) -> None:
    await add_item("ITEM-1")
    assert (await client.post("/api/storage-layout/tray-moves", json={"location": at(0), "direction": "deliver"})).status_code == 200
    await finish(worker)

    location = {"barcode": "ITEM-1", **at(0)}
    assert code(await client.post("/api/storage/items/locations/add", json=location)) == "cell_tray_out"
    tray = {"barcode": "BIN-1", "rows": 1, "columns": 2}
    assert code(await client.post("/api/storage/bins/tray", params=at(0), json=tray)) == "cell_tray_out"
    async with AsyncSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(ItemLocation)) == 0
        assert await session.scalar(select(func.count()).select_from(StorageBin)) == 0
    assert (await layout_cell(client, 0))["block"] == "tray_out"


@pytest.mark.parametrize(
    ("fault", "block"), [("io_box_occupied", None), ("fridge_off", None), ("motor_timeout", "tray_out")]
)
async def test_a_failed_delivery_frees_the_cell_only_when_the_tray_never_left(
    client, worker, fault: str, block: str | None
) -> None:
    body = {"location": at(0), "direction": "deliver"}
    started = (await client.post("/api/storage-layout/tray-moves", json=body)).json()
    await finish(worker, "failed", fault_code=fault)
    followed = (await client.get(f"/api/storage-layout/tray-moves/{started['request_id']}")).json()
    assert followed["state"] == "failed"
    assert (await layout_cell(client, 0))["block"] == block


async def test_a_tray_is_delivered_with_its_item_which_is_then_outside(client, worker, monkeypatch) -> None:
    item_id = await add_item("ITEM-1", 0)
    worker._robot._grid.store_item(
        StorageModuleCellLocation(**at(0)), CellItem(dimensions=Dimensions(width=10, height=10, length=10))
    )
    body = {"location": at(0), "direction": "deliver"}

    async def deliver(message: str, **extra) -> dict:
        assert (await client.post("/api/storage-layout/tray-moves", json=body)).status_code == 200
        await finish(worker, message, **extra)
        return await layout_cell(client, 0)

    # A tray that did not arrive may still be on its shelf, and its item with it.
    cell = await deliver("failed", fault_code="io_box_occupied")
    assert (cell["block"], cell["item"]["barcode"]) == (None, "ITEM-1")
    cell = await deliver("failed", fault_code="motor_timeout")
    assert (cell["block"], cell["item"]["barcode"]) == ("tray_out", "ITEM-1")
    worker.get_safety_status = lambda: {"bypassed": True}
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as refused:
            await robot_router._check_retrieve_admission(
                RetrieveItemCommand(barcode="ITEM-1", location=at(0)),
                worker,
                SimpleNamespace(id=1, role=SimpleNamespace(name="admin")),
                session,
            )
        assert refused.value.detail["code"] == "cell_tray_out"
    await storage_layout.record_trays_found(FRONT, 0, 0)

    # Open inventory views refetch on this event, so it must come after the item left its cell.
    held_by_cell: list[bool] = []

    async def published() -> None:
        async with AsyncSessionLocal() as session:
            location = await session.scalar(select(ItemLocation).where(ItemLocation.item_id == item_id))
        held_by_cell.append(location is not None)

    monkeypatch.setattr(robot_events, "publish_inventory_changed", published)
    cell = await deliver("success", weight=512.0)
    assert held_by_cell == [False]
    await finish(worker, "success")
    assert held_by_cell == [False, False]
    assert (cell["block"], cell["item"], cell["status"]) == ("tray_out", None, "available")
    async with AsyncSessionLocal() as session:
        item = await session.get(Item, item_id)
        # The scale read the tray and the item together.
        assert item is not None and item.weight is None
        assert await session.scalar(select(func.count()).select_from(Item)) == 1


async def test_one_bin_that_cannot_be_recorded_home_leaves_the_others_recorded(client, worker) -> None:
    await add_item("ITEM-1", 0)
    async with AsyncSessionLocal() as session:
        session.add_all(
            StorageBin(
                barcode=f"BIN-{cell_idx}",
                side=FRONT,
                shelf_idx=0,
                cell_idx=cell_idx,
                inner_dimensions=SIZE,
                max_items=2,
                status="outside",
            )
            for cell_idx in (0, 1)
        )
        await session.commit()

    await storage_layout.record_trays_found(FRONT, 0)

    async with AsyncSessionLocal() as session:
        status = {tray.cell_idx: tray.status for tray in await session.scalars(select(StorageBin))}
    assert status == {0: "outside", 1: "at_home"}


async def test_an_item_is_not_stored_while_its_old_tray_is_still_in_the_io_box(client, worker) -> None:
    await add_item("ITEM-1")
    command = StoreItemCommand(item={"barcode": "ITEM-1"})
    admin = SimpleNamespace(id=1)
    worker.is_tray_in_io_box = True
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as refused:
            await robot_router._prepare_store_command(command, worker, admin, session)
        assert refused.value.detail["code"] == "io_box_holds_tray"
        worker.is_tray_in_io_box = False
        await robot_router._prepare_store_command(command, worker, admin, session)


async def test_a_move_whose_result_cannot_be_recorded_ends_as_failed(client, worker, monkeypatch) -> None:
    body = {"location": at(0), "direction": "deliver"}
    started = (await client.post("/api/storage-layout/tray-moves", json=body)).json()
    with monkeypatch.context() as patched:
        patched.setattr(storage_layout, "sync_robot_cell_locations", AsyncMock(side_effect=RuntimeError("disk full")))
        with pytest.raises(RuntimeError, match="disk full"):
            await finish(worker)
    followed = (await client.get(f"/api/storage-layout/tray-moves/{started['request_id']}")).json()
    assert (followed["state"], followed["error"]) == ("failed", "tray_move_interrupted")


async def test_a_tray_stored_after_a_failed_delivery_goes_in_empty(client, worker) -> None:
    await add_item("ITEM-1", 0)
    body = {"location": at(0), "direction": "deliver"}
    assert (await client.post("/api/storage-layout/tray-moves", json=body)).status_code == 200
    await finish(worker, "failed", fault_code="motor_timeout")
    worker.is_io_box_occupied = True
    assert (
        await client.post("/api/storage-layout/tray-moves", json={**body, "direction": "return"})
    ).status_code == 200
    await finish(worker)
    cell = await layout_cell(client, 0)
    assert (cell["block"], cell["item"]) == (None, None)


async def test_a_tray_move_lost_to_a_restart_leaves_the_cell_blocked(client, worker) -> None:
    body = {"location": at(0), "direction": "deliver"}
    started = (await client.post("/api/storage-layout/tray-moves", json=body)).json()
    storage_layout._moves.clear()
    async with AsyncSessionLocal() as session:
        await recover_storage_layout(session)
    followed = await client.get(f"/api/storage-layout/tray-moves/{started['request_id']}")
    assert followed.status_code == 404
    assert (await layout_cell(client, 0))["block"] == "tray_out"
    assert await interrupted_cells(client) == [at(0)]
    # The robot starts stopped and without homing, so that the operator is asked about the tray.
    assert await robot_core._has_active_bin_workflow() is True
    assert await robot_core._interrupted_bin_crash_reason() is not None
    assert await robot_core._is_any_tray_out() is True

    assert (await client.post("/api/storage/bin-workflows/interrupted/recover")).status_code == 200
    assert await robot_core._has_active_bin_workflow() is False
    assert await robot_core._interrupted_bin_crash_reason() is None
    assert await robot_core._is_any_tray_out() is False


async def interrupted_cells(client) -> list[dict]:
    response = await client.get("/api/storage/bin-workflows/interrupted")
    assert response.status_code == 200, response.text
    return response.json()["empty_tray_cells"]


async def test_a_tray_put_back_after_a_crash_is_home_once_the_operator_confirms_it(client, worker) -> None:
    for cell_idx, fault in ((0, "motor_timeout"), (1, "execution_error")):
        body = {"location": at(cell_idx), "direction": "deliver"}
        assert (await client.post("/api/storage-layout/tray-moves", json=body)).status_code == 200
        # The stop is on screen before the move has its result; until then nothing is put back.
        assert await interrupted_cells(client) == [at(cell_idx)]
        assert (await client.post("/api/storage/bin-workflows/interrupted/recover")).status_code == 200
        assert (await layout_cell(client, cell_idx))["block"] == "tray_out"
        await finish(worker, "failed", code=fault)
    # Only the crash asks the operator to put the tray on its shelf.
    assert await interrupted_cells(client) == [at(1)]

    recovered = await client.post("/api/storage/bin-workflows/interrupted/recover")
    assert recovered.status_code == 200, recovered.text
    assert [(await layout_cell(client, index))["block"] for index in (0, 1)] == ["tray_out", None]
    assert key(1) not in worker._robot._reserved_cell_locations
    assert await interrupted_cells(client) == []


async def test_a_layout_change_waits_for_the_robot(client, worker) -> None:
    worker._current_command = object()
    assert code(await convert(client, 0)) == "robot_busy"
    refused = await client.put("/api/storage-layout/cells", json={"location": at(0), "status": "disabled"})
    assert code(refused) == "robot_busy"
    noted = await client.put("/api/storage-layout/cells", json={"location": at(0), "note": "Loose"})
    assert noted.status_code == 200


async def test_a_layout_change_waits_for_a_starting_robot_but_not_for_a_failed_or_absent_one(
    client, grid_path, monkeypatch
) -> None:
    monkeypatch.setattr(robot_core, "robot_worker", None)
    tracker = get_init_tracker()
    disable = {"location": at(0), "status": "disabled"}
    # The starting robot has its own copy of the grid and would save over the edit.
    monkeypatch.setattr(tracker, "_overall", OVERALL_INITIALIZING)
    refused = await client.put("/api/storage-layout/cells", json=disable)
    assert (refused.status_code, code(refused)) == (409, "robot_not_initialized")
    assert StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[0].status == CellStatus.AVAILABLE
    for phase in ("failed", "disabled"):
        monkeypatch.setattr(tracker, "_overall", phase)
        assert (await client.put("/api/storage-layout/cells", json=disable)).status_code == 200


async def test_a_new_bin_and_its_end_release_the_items_and_free_barcode_and_cell(client, worker, grid_path) -> None:
    response = await convert(client, 0, target="bin", new_tray="outside", **BIN)
    assert response.status_code == 200, response.text
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["bin"]["status"]) == ("bin", "outside")
    assert [entry.barcode for entry in settings.get_root_config().storage.bins] == ["BIN-1"]

    item_id = await add_item("ITEM-1")
    async with AsyncSessionLocal() as session:
        first = await session.scalar(select(StorageBin))
        session.add(StorageBinItem(bin_id=first.id, item_id=item_id))
        session.add(
            StorageBinWorkflow(id="open-task", operation="retrieve", state="awaiting_operator", bin_id=first.id)
        )
        await session.commit()
    assert code(await convert(client, 0)) == "bin_holds_items"
    assert code(await convert(client, 1, target="bin", **BIN)) == "bin_barcode_in_use"
    taken = {**BIN, "barcode": "ITEM-1", "dry_run": True}
    assert code(await convert(client, 1, target="bin", **taken)) == "bin_barcode_is_item"

    worker.events.clear()
    assert (await convert(client, 0, release_items=True)).status_code == 200
    # The kiosk reloads its tasks on this event; the bin's open task is over.
    ended = [event["payload"] for event in worker.events if event["kind"] == "bin_workflow_updated"]
    assert [(task["id"], task["state"]) for task in ended] == [("open-task", "cancelled")]
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["status"], cell["block"]) == ("single", "available", None)
    assert settings.get_root_config().storage.bins == []
    assert key(0) not in worker._robot._reserved_cell_locations

    # The label can be used again, and the new bin starts empty.
    assert (await convert(client, 0, target="bin", **BIN)).status_code == 200
    async with AsyncSessionLocal() as session:
        await BinStorageService(session).sync_config()
        assert await session.get(Item, item_id) is not None
        assert await session.scalar(select(func.count()).select_from(StorageBinItem)) == 0
        rows = (await session.scalars(select(StorageBin).order_by(StorageBin.id))).all()
        assert [row.active for row in rows] == [False, True]


async def test_another_width_keeps_the_robot_off_the_whole_shelf(client, worker, grid_path) -> None:
    response = await convert(client, 1, dimensions={**SIZE, "width": 110.0})
    assert response.status_code == 200, response.text
    saved = StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[1]
    assert saved.dimensions.width == 110.0
    shelf = {key(0), key(1), key(2)}
    assert worker._robot._stale_cell_locations == shelf
    assert shelf <= worker._robot._reserved_cell_locations

    # Every way to send the robot there is refused, before and inside the robot.
    await add_item("ITEM-1", 0)
    worker.get_safety_status = lambda: {"bypassed": True}
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as refused:
            await robot_router._check_retrieve_admission(
                RetrieveItemCommand(barcode="ITEM-1", location=at(0)), worker, SimpleNamespace(id=1), session
            )
    assert refused.value.detail["code"] == "cell_needs_recalibration"
    move = {"location": at(2), "direction": "deliver"}
    assert code(await client.post("/api/storage-layout/tray-moves", json=move)) == "cell_needs_recalibration"
    location = SimpleNamespace(side=StorageModuleSide.FRONT, shelf_idx=0, cell_idx=2)
    assert worker._robot._stale_cell_error("store_item", location).fault_code == "cell_needs_recalibration"
    assert worker.commands == []


async def test_a_stale_shelfs_surplus_cell_can_be_deleted_but_not_one_whose_tray_is_out(
    client, worker, grid_path
) -> None:
    assert (await convert(client, 1, dimensions={**SIZE, "width": 110.0})).status_code == 200
    assert worker._robot._stale_cell_locations == {key(0), key(1), key(2)}
    async with AsyncSessionLocal() as session:
        (await ensure_cell_state(session, key(1))).block = "tray_out"
        await session.commit()

    query = {"side": FRONT, "shelf_idx": 0}
    assert code(await client.delete("/api/storage/grid/cell", params={**query, "cell_idx": 1})) == "cell_occupied"
    response = await client.delete("/api/storage/grid/cell", params={**query, "cell_idx": 2})
    assert response.status_code == 200, response.text
    assert [cell.cell_idx for cell in StorageGrid.load_from_file(str(grid_path)).front_module[0].cells] == [0, 1]
    assert worker._robot._stale_cell_locations == {key(0), key(1)}


async def test_the_layout_editor_leaves_docked_racks_and_the_cherry_pickers_shelf_alone(
    client, worker, monkeypatch
) -> None:
    """A tray on that shelf sits under the cherry picker, and a docked rack's own cell is empty."""
    monkeypatch.setattr(cherry_picker_shelf, "cherry_picker_shelf", lambda config=None: 1)
    await add_item("RACK-1", 0)
    async with AsyncSessionLocal() as session:
        session.add(Rack(barcode="RACK-1", labware_key="labware_24well", occupancy_grid=[], dock_status="docked"))
        await session.commit()

    for location, refusal in ((at(0, shelf_idx=1), "cherry_picker_shelf_assigned"), (at(0), "rack_docked")):
        body = {"location": location, "direction": "deliver"}
        assert code(await client.post("/api/storage-layout/tray-moves", json=body)) == refusal
    assert worker.commands == []
    assert code(await client.post("/api/storage-layout/cells/item-outside", json={"location": at(0)})) == "rack_docked"
    on_shelf = await convert(client, 0, location=at(0, shelf_idx=1), target="bin", **BIN)
    assert code(on_shelf) == "cherry_picker_shelf_assigned"


@pytest.mark.parametrize("step", ["_save_conversion_size", "_save_conversion_bin", "finish_conversion"])
async def test_a_conversion_cut_short_by_a_crash_is_finished_at_startup(
    client, worker, grid_path, monkeypatch, step: str
) -> None:
    class Killed(BaseException):
        """The process stops here: nothing after this line runs, no undo either."""

    with monkeypatch.context() as patch:
        patch.setattr(storage_layout, step, MagicMock(side_effect=Killed))
        with pytest.raises(BaseException):  # noqa: B017, PT011 (the client may wrap it in a group)
            await convert(client, 0, target="bin", dimensions={**SIZE, "width": 90.0}, **BIN)
    async with AsyncSessionLocal() as session:
        # Until it is finished no store may use the cell.
        assert key(0) in await unavailable_cell_locations(session)

    async with AsyncSessionLocal() as session:
        await recover_storage_layout(session)
        await BinStorageService(session).sync_config()
        assert await session.scalar(select(func.count()).select_from(StorageCellConversion)) == 0
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["bin"]["barcode"], cell["block"]) == ("bin", "BIN-1", None)
    assert cell["dimensions"]["width"] == 90.0
    assert StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[0].dimensions.width == 90.0


async def resize(client, cell_idx: int, **changes):
    body = {"location": at(cell_idx), "dimensions": {**SIZE, **changes}}
    return await client.put("/api/storage-layout/cells", json=body)


async def test_a_corrected_size_keeps_the_contents_and_stales_the_shelf(client, worker, grid_path) -> None:
    assert (await convert(client, 0, target="bin", **BIN)).status_code == 200
    item_id = await add_item("IN-BIN")
    await add_item("IN-CELL", 1)
    async with AsyncSessionLocal() as session:
        bin_id = await session.scalar(select(StorageBin.id))
        session.add(StorageBinItem(bin_id=bin_id, item_id=item_id))
        await session.commit()

    # Neither the size it already has nor another height or length moves the holes the robot grips.
    for change in ({}, {"height": 90.0, "length": 90.0}):
        assert (await resize(client, 0, **change)).status_code == 200
        assert worker._robot._stale_cell_locations == set()
    assert (await layout_cell(client, 0))["dimensions"] == {"width": 80.0, "height": 90.0, "length": 90.0}

    for cell_idx in (0, 1):
        response = await resize(client, cell_idx, width=90.0)
        assert response.status_code == 200, response.text
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["bin"]["id"], cell["bin"]["item_count"]) == ("bin", bin_id, 1)
    assert cell["bin"]["compartment_dimensions"]["width"] == 44.0
    assert settings.get_root_config().storage.bins[0].inner_dimensions.width == 90.0
    assert (await layout_cell(client, 1))["item"]["barcode"] == "IN-CELL"
    saved = StorageGrid.load_from_file(str(grid_path)).front_module[0].cells
    assert [saved[index].dimensions.width for index in range(3)] == [90.0, 90.0, 80.0]
    assert worker._robot._stale_cell_locations == {key(0), key(1), key(2)}
    async with AsyncSessionLocal() as session:
        # The startup sync finds nothing to change in a loaded bin.
        await BinStorageService(session).sync_config()
        assert (await ensure_cell_state(session, key(2))).expected_shift_mm == 20.0


async def test_the_first_size_of_a_taught_cell_moves_nothing(client, worker) -> None:
    # Laser calibration leaves a new cell at width 0.
    worker._robot._grid.front_module[0].cells[1].dimensions = Dimensions(width=0.0, height=0.0, length=0.0)
    assert (await resize(client, 1)).status_code == 200
    assert worker._robot._stale_cell_locations == set()
    async with AsyncSessionLocal() as session:
        assert (await ensure_cell_state(session, key(2))).expected_shift_mm == 0.0

    assert (await resize(client, 1, width=90.0)).status_code == 200
    assert worker._robot._stale_cell_locations == {key(0), key(1), key(2)}


async def test_a_size_that_could_never_be_recalibrated_is_refused(client, worker, monkeypatch) -> None:
    async def refusals() -> set[str]:
        wide = {**SIZE, "width": 90.0}
        both = {"location": at(0), "status": "disabled", "dimensions": wide}
        return {
            code(await client.put("/api/storage-layout/cells", json=both)),
            code(await convert(client, 0, dimensions=wide)),
            code(await convert(client, 0, dimensions=wide, dry_run=True)),
        }

    with monkeypatch.context() as patch:
        patch.setattr(storage_layout, "_configured_taught_status", lambda *_: SimpleNamespace(xy_taught=False))
        assert await refusals() == {"side_not_calibrated"}
        # Another tray of the same width moves nothing.
        assert (await convert(client, 0, dimensions={**SIZE, "height": 90.0})).status_code == 200

    # A neighbour that was never taught would fail every scan of the shelf.
    untaught = worker._robot._grid.front_module[0].cells[2]
    untaught.calibration_point = CalibrationCoordinate(x=0.0, y=0.0, z_offset=0.0)
    assert await refusals() == {"shelf_not_set_up"}
    cell = await layout_cell(client, 0)
    assert (cell["status"], cell["dimensions"]["width"], cell["position_stale"]) == ("available", 80.0, False)


async def test_a_change_the_robot_or_the_items_could_not_use_is_refused(client, worker) -> None:
    narrow = {**SIZE, "width": 2.0}
    assert code(await convert(client, 0, target="bin", **BIN, dimensions=narrow)) == "bin_compartments_too_small"
    assert (await convert(client, 0, target="bin", **BIN)).status_code == 200
    assert code(await resize(client, 0, width=2.0)) == "bin_compartments_too_small"
    assert (await layout_cell(client, 0))["dimensions"] == SIZE

    label = {**BIN, "barcode": storage_layout.EMPTY_TRAY_BARCODE}
    assert code(await convert(client, 1, target="bin", **label)) == "bin_barcode_in_use"

    untaught = worker._robot._grid.front_module[0].cells[1]
    untaught.calibration_point = CalibrationCoordinate(x=0.0, y=0.0, z_offset=0.0)
    never_taught = await convert(client, 1, target="bin", **{**BIN, "barcode": "BIN-2"})
    assert code(never_taught) == "shelf_not_set_up"


async def test_a_resize_cut_short_or_refused_leaves_one_size_everywhere(
    client, worker, grid_path, monkeypatch
) -> None:
    await put_tray_out(0)
    with monkeypatch.context() as patch:
        patch.setattr(storage_layout, "update_root_config", MagicMock(side_effect=OSError("disk full")))
        assert code(await resize(client, 0, width=90.0)) == "grid_update_failed"
    cell = await layout_cell(client, 0)
    assert (cell["block"], cell["dimensions"]["width"], cell["position_stale"]) == ("tray_out", 80.0, False)

    class Killed(BaseException):
        """The process stops here."""

    with monkeypatch.context() as patch:
        patch.setattr(storage_layout, "finish_conversion", MagicMock(side_effect=Killed))
        with pytest.raises(BaseException):  # noqa: B017, PT011 (the client may wrap it in a group)
            await resize(client, 0, width=90.0)
    async with AsyncSessionLocal() as session:
        await recover_storage_layout(session)
    cell = await layout_cell(client, 0)
    assert (cell["block"], cell["dimensions"]["width"], cell["position_stale"]) == ("tray_out", 90.0, True)


async def test_a_conversion_whose_config_cannot_be_saved_changes_nothing(
    client, worker, grid_path, monkeypatch
) -> None:
    monkeypatch.setattr(storage_layout, "update_root_config", MagicMock(side_effect=OSError("disk full")))
    response = await convert(client, 0, target="bin", dimensions={**SIZE, "width": 90.0}, **BIN)
    assert code(response) == "grid_update_failed"
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["block"], cell["dimensions"]["width"]) == ("single", None, 80.0)
    assert StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[0].dimensions.width == 80.0


async def test_a_conversion_refused_for_an_unsaved_grid_is_not_carried_out_later(
    client, worker, grid_path, monkeypatch
) -> None:
    assert (await convert(client, 0, target="bin", **BIN)).status_code == 200
    live = worker._robot._grid.front_module[0].cells[0]
    live.status = CellStatus.OCCUPIED
    with monkeypatch.context() as patch:
        # The grid file refuses the change and then the undo too.
        patch.setattr(StorageGrid, "save", MagicMock(side_effect=OSError("disk full")))
        assert code(await convert(client, 0, release_items=True, dimensions={**SIZE, "width": 90.0})) == (
            "grid_update_failed"
        )

    noted = await client.put("/api/storage-layout/cells", json={"location": at(1), "note": "Loose"})
    assert noted.status_code == 200, noted.text
    async with AsyncSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(StorageCellConversion)) == 0
    cell = await layout_cell(client, 0)
    assert (cell["type"], cell["block"], cell["dimensions"]["width"], cell["position_stale"]) == (
        "bin",
        None,
        80.0,
        False,
    )
    assert live.status == CellStatus.OCCUPIED
    assert StorageGrid.load_from_file(str(grid_path)).front_module[0].cells[0].dimensions.width == 80.0


async def test_bins_and_imports_leave_cells_out_of_service_alone(client, worker) -> None:
    assert (await convert(client, 0, target="bin", **BIN)).status_code == 200
    small = {"width": 10, "height": 10, "length": 10}
    await add_item("ITEM-1")

    async def reasons() -> tuple[str | None, bool]:
        async with AsyncSessionLocal() as session:
            item = await session.scalar(select(Item))
            tray, reason = await BinStorageService(session).allocate_bin(item)
            trays = await BinStorageService(session).batch_trays(None)
            return (None if tray else reason), bool(trays)

    assert await reasons() == (None, True)
    status = {"location": at(0), "status": "maintenance"}
    assert (await client.put("/api/storage-layout/cells", json=status)).status_code == 200
    assert await reasons() == ("bins_out_of_service", False)

    # With every other cell blocked or stale, an import finds no cell for a single item.
    async with AsyncSessionLocal() as session:
        for shelf_idx in range(2):
            for cell_idx in range(3):
                state = await ensure_cell_state(session, key(cell_idx, shelf_idx))
                state.block, state.position_stale = (None, True) if shelf_idx else ("tray_out", False)
        await session.commit()
        assert await ImportJobService(session).free_cell_fits(small) is False


async def test_only_an_admin_at_the_machine_may_use_the_editor(client, worker) -> None:
    for role, is_system in (("operator", False), ("admin", True)):
        user = SimpleNamespace(id=1, role=SimpleNamespace(name=role), is_system=is_system)
        app.dependency_overrides[get_current_user] = lambda user=user: user
        try:
            assert (await client.get("/api/storage-layout/cells")).status_code == 403
            assert (await convert(client, 0)).status_code == 403
        finally:
            del app.dependency_overrides[get_current_user]


async def test_mock_mode_shows_the_machines_own_grid(client, grid_path, monkeypatch) -> None:
    monkeypatch.setattr(robot_core, "robot_worker", None)
    monkeypatch.setattr(storage_layout, "is_mock_mode", lambda: True)
    runtime = MockRobotRuntime()
    monkeypatch.setattr(storage_layout, "get_mock_robot_runtime", lambda: runtime)
    body = (await client.get("/api/storage-layout/cells")).json()
    assert len(body["cells"]) == 6
    await put_tray_out(0)
    async with AsyncSessionLocal() as session:
        blocked = await unavailable_cell_locations(session)
    item = CellItem(dimensions=Dimensions(width=10, height=10, length=10))
    assert MockRobotRuntime._store_location(None, blocked, item) != key(0)
    await add_item("ITEM-1", 1)
    body = {"location": at(1), "direction": "deliver"}
    assert (await client.post("/api/storage-layout/tray-moves", json=body)).status_code == 200
    cell = await layout_cell(client, 1)
    assert (cell["block"], cell["item"]) == ("tray_out", None)


@pytest.fixture
def mock_mode(monkeypatch) -> None:
    monkeypatch.setattr(robot_core, "robot_worker", None)
    monkeypatch.setattr(storage_layout, "is_mock_mode", lambda: True)
    monkeypatch.setattr(import_jobs, "is_mock_mode", lambda: True)
    runtime = MockRobotRuntime()
    monkeypatch.setattr(storage_layout, "get_mock_robot_runtime", lambda: runtime)


async def test_mock_mode_without_a_grid_file_keeps_an_edit(client, grid_path, mock_mode) -> None:
    grid_path.unlink()
    assert len((await client.get("/api/storage-layout/cells")).json()["cells"]) == 80
    assert not grid_path.exists()

    edit = {"location": at(0), "status": "maintenance", "dimensions": {**SIZE, "height": 120.0}}
    assert (await client.put("/api/storage-layout/cells", json=edit)).status_code == 200
    cell = await layout_cell(client, 0)
    assert (cell["status"], cell["dimensions"]["height"]) == ("maintenance", 120.0)


async def test_mock_mode_never_replaces_a_grid_file_it_cannot_read(client, grid_path, mock_mode) -> None:
    grid_path.write_text("{broken")
    edit = {"location": at(0), "status": "maintenance"}
    assert code(await client.put("/api/storage-layout/cells", json=edit)) == "hardware_io"
    assert grid_path.read_text() == "{broken"


async def test_calibration_waits_until_the_layout_allows_it(client, worker, monkeypatch) -> None:
    taught = SimpleNamespace(xy_taught=True)
    monkeypatch.setattr(storage_layout, "_configured_taught_status", lambda *_: taught)

    async def refusal(mode: str, **scope) -> str | None:
        side = None if mode == "all" else StorageModuleSide.FRONT
        async with AsyncSessionLocal() as session:
            try:
                await ensure_calibration_allowed(
                    session, worker, LaserAutoCalibrationScope(mode=mode, side=side, **scope)
                )
            except HTTPException as exc:
                return exc.detail["code"]
        return None

    shelf = {"mode": "shelf", "shelf_idx": 0, "expect_all": True}
    cell = {"mode": "cell", "shelf_idx": 0, "cell_idx": 1, "expect_all": True}
    for scope in (shelf, cell, {"mode": "side"}, {"mode": "all"}):
        assert await refusal(**scope) is None

    assert (
        await convert(client, 1, target="bin", dimensions={**SIZE, "width": 90.0}, new_tray="outside", **BIN)
    ).status_code == 200
    assert await refusal(**shelf) == "shelf_incomplete"
    assert await refusal(**cell) == "cell_needs_recalibration"
    assert await refusal("side") == await refusal("all") == "side_layout_unfinished"
    # Trays the operator put back count only once the scan found them.
    await put_tray_out(2)
    assert await refusal(**shelf, trays_returned=True) is None
    assert (await layout_cell(client, 1))["bin"]["status"] == "outside"
    await storage_layout.record_trays_found(FRONT, 0)
    assert (await layout_cell(client, 1))["bin"]["status"] == "at_home"
    assert (await layout_cell(client, 2))["block"] is None
    # The other shelf of that side is unaffected.
    assert await refusal(**{**shelf, "shelf_idx": 1}) is None

    assert await refusal(**shelf) is None

    # One cell: only its own tray has to be there, and only that one is recorded as back.
    bin_id = (await layout_cell(client, 1))["bin"]["id"]
    moved = await client.put(f"/api/storage/bins/{bin_id}/status", json={"status": "outside"})
    assert moved.status_code == 200, moved.text
    await put_tray_out(2)
    async with AsyncSessionLocal() as session:
        await mark_positions_current(session, [key(index) for index in range(3)])
    assert await refusal(**cell) == "cell_tray_out"
    assert await refusal(**{**cell, "cell_idx": 0}) is None
    assert await refusal(**cell, trays_returned=True) is None
    await storage_layout.record_trays_found(FRONT, 0, 1)
    assert (await layout_cell(client, 1))["bin"]["status"] == "at_home"
    assert (await layout_cell(client, 2))["block"] == "tray_out"
    await storage_layout.record_trays_found(FRONT, 0, 2)

    worker.is_io_box_occupied = True
    assert await refusal(**shelf) == "io_box_occupied"
    worker.is_io_box_occupied = False
    taught.xy_taught = False
    assert await refusal(**shelf) == "side_not_calibrated"
