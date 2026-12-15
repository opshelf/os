from __future__ import annotations

import asyncio
import logging
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from openshelf_os.exceptions import ToolError
from openshelf_os.operating_mode import OperatingMode
from openshelf_os.robot.core import DEMO_MAP_MISSING_SUFFIX, Robot
from openshelf_os.storage import CellStatus, StorageModuleCellLocation, StorageModuleSide
from openshelf_os_server.core import cycle_test, robot as robot_core
from openshelf_os_server.database.models import Item, ItemLocation
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.errors import CODE_MESSAGES
from test_calibration_test_queue import build_grid, build_worker, patch_worker


@pytest.mark.asyncio
async def test_store_run_is_refused_outside_development_and_mock(client, monkeypatch) -> None:
	# The run creates and deletes items and sets inventory aside; a production device must keep its inventory.
	async with AsyncSessionLocal() as db:
		db.add(Item(barcode="KEEP-1", name="keep", dimensions={"width": 10, "height": 10, "length": 10}))
		await db.commit()
	monkeypatch.setattr(cycle_test, "get_operating_mode", lambda: OperatingMode.production)

	resp = await client.post("/api/calibration/cycle-test", json={"mode": "store_retrieve"})

	assert resp.status_code == 409
	assert resp.json()["detail"]["code"] == "cycle_test_mode"
	async with AsyncSessionLocal() as db:
		assert (await db.execute(select(Item).where(Item.barcode == "KEEP-1"))).scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_quick_run_is_allowed_in_production(client, monkeypatch) -> None:
	# Quick tests only pick and place trays, so a customer device can run them.
	grid = build_grid()
	pick = AsyncMock()
	worker = build_worker(grid, pick)
	worker.get_status_snapshot = AsyncMock(return_value=None)
	monkeypatch.setattr(robot_core, "robot_worker", worker)
	monkeypatch.setattr(cycle_test, "get_robot_worker", AsyncMock(return_value=worker))
	monkeypatch.setattr(cycle_test, "get_operating_mode", lambda: OperatingMode.production)
	manager = cycle_test.CycleTestManager()
	monkeypatch.setattr(cycle_test, "_manager", manager)

	with patch_worker(worker)[0], patch_worker(worker)[1]:
		resp = await client.post("/api/calibration/cycle-test", json={"mode": "quick", "target": "F:0:0"})
		assert resp.status_code == 200
		await manager.wait()

	snapshot = (await client.get("/api/calibration/cycle-test")).json()
	assert snapshot["state"] == "completed"
	assert [r["cell"] for r in snapshot["results"]] == ["F:0:0"]
	assert pick.await_count == 1


@pytest.mark.asyncio
async def test_run_stops_moving_after_the_first_failing_cell(client, monkeypatch, caplog) -> None:
	# A failed cell may leave the tool in an unknown state; the run must not go on to the next cell.
	grid = build_grid()
	pick = AsyncMock(side_effect=ToolError("gripper lost the tray"))
	worker = build_worker(grid, pick)
	worker.get_status_snapshot = AsyncMock(return_value=None)
	monkeypatch.setattr(robot_core, "robot_worker", worker)
	monkeypatch.setattr(cycle_test, "get_robot_worker", AsyncMock(return_value=worker))
	monkeypatch.setattr(cycle_test, "HARDWARE_FAULT_SETTLE_S", 0)
	manager = cycle_test.CycleTestManager()
	monkeypatch.setattr(cycle_test, "_manager", manager)

	with patch_worker(worker)[0], patch_worker(worker)[1], patch(
		"openshelf_os_server.routers.calibration._raise_motor_error",
		AsyncMock(side_effect=lambda *_: (_ for _ in ()).throw(RuntimeError("motor error"))),
	):
		resp = await client.post("/api/calibration/cycle-test", json={"mode": "quick", "target": "F:0"})
		assert resp.status_code == 200
		await manager.wait()

	snapshot = (await client.get("/api/calibration/cycle-test")).json()
	assert snapshot["state"] == "failed"
	assert pick.await_count == 1
	assert [r["cell"] for r in snapshot["results"]] == ["F:0:0"]
	assert snapshot["results"][0]["passed"] is False
	# The ref shown with the failure is the id the server logged the cause under.
	ref = snapshot["results"][0]["correlation_id"]
	assert ref
	assert any(f"correlation_id={ref}" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_create_item_skips_past_many_leftover_test_items(client, monkeypatch, tmp_path) -> None:
	# Runs before the inventory journal left their items behind; a later run must still get a fresh barcode, not give up.
	monkeypatch.setattr(cycle_test, "_journal_path", lambda: tmp_path / "journal.json")
	dims = {"width": 10, "height": 10, "length": 10}
	async with AsyncSessionLocal() as db:
		db.add_all(
			Item(barcode=f"{cycle_test.BARCODE_PREFIX}{n:06d}", name="old", dimensions=dims) for n in range(1, 151)
		)
		await db.commit()
	runner = object.__new__(cycle_test.CycleTestRunner)
	runner.barcode_counter = None
	runner.journal = {"stashed": [], "created": []}
	runner.client = AsyncMock()
	runner.client.post.return_value.status_code = 200

	barcode, error = await runner.create_item({"width": 10, "height": 10, "length": 10})

	assert error is None
	assert barcode == f"{cycle_test.BARCODE_PREFIX}000151"


@pytest.mark.asyncio
async def test_demo_map_refusal_gets_the_disable_demo_hint() -> None:
	# The hint keys off the robot's refusal text; a reworded refusal must not silently drop it.
	refusal = f"Barcode 999900000001{DEMO_MAP_MISSING_SUFFIX}"
	runner = object.__new__(cycle_test.CycleTestRunner)
	runner.client = AsyncMock()
	runner.client.post.return_value = SimpleNamespace(status_code=200, json=lambda: {"command_id": "c1"})
	runner.client.get.return_value = SimpleNamespace(
		status_code=200, json=lambda: {"status": "failed", "result": {"error": refusal}}
	)

	code, error = await runner.run_command({"command": "store_item"})

	assert code == "demo_map_missing"
	assert "Turn off demo mode" in error


@pytest.mark.asyncio
async def test_abort_during_a_step_cell_does_not_leave_the_run_paused() -> None:
	# Abort while a cell runs must end the run at the next pause; a hung pause keeps the run active and blocks new starts.
	manager = cycle_test.CycleTestManager()
	manager._abort = True

	with pytest.raises(cycle_test._Aborted):
		await asyncio.wait_for(manager.pause(), timeout=1)

	assert manager.snapshot.state != "paused"


def _motion_runner(post, **config) -> cycle_test.CycleTestRunner:
	manager = cycle_test.CycleTestManager()
	manager.snapshot.loop = 1
	runner = object.__new__(cycle_test.CycleTestRunner)
	runner.manager = manager
	runner.snapshot = manager.snapshot
	runner.config = cycle_test.CycleTestConfig(mode="motion", **config)
	runner.client = AsyncMock()
	runner.client.post.side_effect = post
	runner.ref = ""
	runner.cycle_total_s = 0.0
	runner.door_left_open = False
	runner.motion_plan = {"x_axis": (200.0, 750.0), "y_axis": (40.0, 860.0), "rotate": (181.0, 0.75)}
	runner.hardware_fault = AsyncMock(return_value=None)
	runner.wait_for_hardware_fault = AsyncMock(return_value=None)
	return runner


@pytest.mark.asyncio
async def test_motion_cycle_stops_moving_after_a_refused_move() -> None:
	# A refused Y move means the tool is not clear; turning or opening the door next could hit it.
	posted: list[str] = []

	async def post(url, **_):
		posted.append(url)
		if "y_axis" in url:
			body = {"detail": {"code": "y_axis_tool_not_retracted", "message": "Retract the tool."}}
			return SimpleNamespace(status_code=409, json=lambda: body)
		return SimpleNamespace(status_code=200, json=lambda: {"success": True})

	runner = _motion_runner(post)

	assert await runner.run_motion_loop() is False
	assert posted == ["/api/robot/debug/motors/x_axis/move", "/api/robot/debug/motors/y_axis/move"]
	assert runner.snapshot.results[-1].code == "y_axis_tool_not_retracted"
	assert runner.snapshot.cycles == 0


@pytest.mark.asyncio
async def test_motion_cycle_does_not_open_the_door_onto_a_blocked_curtain(monkeypatch) -> None:
	# open_door waits for the curtain with no time limit, which would hang the run past any abort.
	posted: list[str] = []

	async def post(url, **_):
		posted.append(url)
		return SimpleNamespace(status_code=200, json=lambda: {"success": True})

	runner = _motion_runner(post)
	status = {"safety": {"sources": {"light_curtain": {"blocked": True, "bypassed": False}}}}
	worker = SimpleNamespace(get_status_snapshot=AsyncMock(return_value=status))
	monkeypatch.setattr(cycle_test, "get_robot_worker", AsyncMock(return_value=worker))

	assert await runner.run_motion_loop() is False
	assert "/api/robot/debug/door" not in posted
	assert runner.snapshot.results[-1].code == "cycle_test_motion_curtain"
	assert runner.door_left_open is False


@pytest.mark.asyncio
async def test_motion_cycle_never_moves_a_deselected_motor(monkeypatch) -> None:
	# A motor is deselected because it must not move, for example a door with a faulty curtain.
	posted: list[str] = []

	async def post(url, **_):
		posted.append(url)
		return SimpleNamespace(status_code=200, json=lambda: {"success": True})

	motor = SimpleNamespace(lower_lim=0, lim=950)
	tool = SimpleNamespace(
		motors=SimpleNamespace(by_name=lambda name: motor),
		parameters=SimpleNamespace(ROTATION_FRONT=181.0, ROTATION_BACK=0.75),
	)
	monkeypatch.setattr(cycle_test, "get_root_config", lambda: SimpleNamespace(robot=SimpleNamespace(tool=tool)))
	runner = _motion_runner(post, motors=["rotate", "x_axis"])
	runner.motion_plan = None

	for loop in (1, 2):
		runner.snapshot.loop = loop
		assert await runner.run_motion_loop() is True

	x, rotate = (f"/api/robot/debug/motors/{name}/move" for name in ("x_axis", "rotate"))
	assert posted == [x, rotate, x, rotate]


def test_loopback_token_is_minted_on_a_freshly_booted_host(monkeypatch) -> None:
	# monotonic() starts near zero after boot; an empty bearer would drop the run's identity to the dev auto-user or a 401.
	monkeypatch.setattr(cycle_test.time, "monotonic", lambda: 120.0)
	role = SimpleNamespace(name="admin", permissions=["robot:control"])
	auth = cycle_test._UserTokenAuth(SimpleNamespace(id=1, email="a@b.c", role=role, access_level=None))
	request = httpx.Request("GET", "http://test/api/storage/grid")

	next(auth.auth_flow(request))

	assert request.headers["Authorization"].removeprefix("Bearer ")


def test_cycle_test_estop_fault_reports_the_workers_reason() -> None:
	unreadable = "The emergency stop could not be read. Check the robot before continuing."
	status = {"is_emergency_stopped": True, "emergency_stop_reason": unreadable}
	assert cycle_test._describe_fault(status) == ("emergency_stop", unreadable)
	assert cycle_test._describe_fault({"is_emergency_stopped": True}) == (
		"emergency_stop",
		CODE_MESSAGES["emergency_stop"],
	)


DIMS = {"width": 10, "height": 10, "length": 10}


@pytest_asyncio.fixture
async def shelf_zero():
	"""These tests store real items on F:0:0-2; the session database is shared with other modules."""

	async def clear() -> None:
		async with AsyncSessionLocal() as db:
			await db.execute(delete(ItemLocation).where(ItemLocation.side == "front_module", ItemLocation.shelf_idx == 0))
			await db.execute(
				delete(Item).where(Item.barcode.like("REAL-RESTORE-%") | Item.barcode.like("OTHER-RESTORE-%") | Item.barcode.like(f"{cycle_test.BARCODE_PREFIX}%"))
			)
			await db.commit()

	await clear()
	yield
	await clear()


async def _locations_at(side: str, shelf: int, cell: int) -> list[tuple]:
	async with AsyncSessionLocal() as db:
		rows = (
			await db.execute(
				select(ItemLocation).where(
					ItemLocation.side == side, ItemLocation.shelf_idx == shelf, ItemLocation.cell_idx == cell
				)
			)
		).scalars()
		return [(row.id, row.item_id, row.created_at, row.updated_at) for row in rows]


async def _store_real_item(barcode: str, cell: int) -> list[tuple]:
	async with AsyncSessionLocal() as db:
		item = Item(barcode=barcode, name="real", dimensions=DIMS)
		db.add(item)
		await db.flush()
		db.add(ItemLocation(item_id=item.id, side="front_module", shelf_idx=0, cell_idx=cell))
		await db.commit()
	return await _locations_at("front_module", 0, cell)


async def _item_exists(barcode: str) -> bool:
	async with AsyncSessionLocal() as db:
		return (await db.execute(select(Item.id).where(Item.barcode == barcode))).first() is not None


@pytest.mark.asyncio
async def test_run_puts_the_inventory_back_however_it_ends(client, monkeypatch, tmp_path, shelf_zero) -> None:
	# A test item left in a bin home blocked every return of that bin (lb4a-3, 2026-11-29); a run
	# must end with exactly the inventory it started with, also when a cell fails.
	journal = tmp_path / "journal.json"
	monkeypatch.setattr(cycle_test, "_journal_path", lambda: journal)
	before = await _store_real_item("REAL-RESTORE-1", 0)
	grid = build_grid()
	worker = build_worker(grid, AsyncMock())
	worker._robot._logger = logging.getLogger(__name__)
	worker._robot.sync_occupied_cells = MethodType(Robot.sync_occupied_cells, worker._robot)
	worker.get_status_snapshot = AsyncMock(return_value=None)
	monkeypatch.setattr(robot_core, "robot_worker", worker)
	monkeypatch.setattr(cycle_test, "get_robot_worker", AsyncMock(return_value=worker))
	monkeypatch.setattr(cycle_test, "HARDWARE_FAULT_SETTLE_S", 0)
	monkeypatch.setattr(cycle_test.CycleTestRunner, "retrieve", AsyncMock(return_value=("execution_error", "Retrieve failed.")))
	manager = cycle_test.CycleTestManager()
	monkeypatch.setattr(cycle_test, "_manager", manager)

	with patch_worker(worker)[0], patch_worker(worker)[1]:
		resp = await client.post("/api/calibration/cycle-test", json={"mode": "retrieve_store", "target": "F:0:0"})
		assert resp.status_code == 200
		await manager.wait()

	snapshot = (await client.get("/api/calibration/cycle-test")).json()
	result = snapshot["results"][0]
	assert snapshot["state"] == "failed"
	# The test item could take the cell only because the real location was set aside.
	assert result["steps"] == {"create": True, "seed_location": True, "retrieve": False}
	assert await _locations_at("front_module", 0, 0) == before
	assert await _item_exists(result["barcode"]) is False
	assert journal.exists() is False
	# Store allocation reads the robot grid, so it must show the real item back in its cell.
	cell = grid.get_cell(StorageModuleCellLocation(side=StorageModuleSide.FRONT, shelf_idx=0, cell_idx=0))
	assert cell.status == CellStatus.OCCUPIED


@pytest.mark.asyncio
async def test_startup_restore_undoes_a_run_cut_short_by_a_restart(monkeypatch, tmp_path, shelf_zero) -> None:
	# Dev APIs reload on source edits mid-run; without the journal the set-aside real locations
	# would be lost for good. SQLite hands a freed id to the next new row, so the restore must
	# not take an id match for "already restored".
	journal = tmp_path / "journal.json"
	monkeypatch.setattr(cycle_test, "_journal_path", lambda: journal)
	before = await _store_real_item("REAL-RESTORE-2", 1)
	async with AsyncSessionLocal() as db:
		real = (await db.execute(select(ItemLocation).where(ItemLocation.id == before[0][0]))).scalar_one()
		stashed = (await cycle_test._raw_location_rows(db, [real.id]))[0]
		await db.delete(real)
		await db.flush()
		test_item = Item(barcode="999900777001", name="Test Item 999900777001", dimensions=DIMS)
		other = Item(barcode="OTHER-RESTORE-2", name="other", dimensions=DIMS)
		db.add_all([test_item, other])
		await db.flush()
		db.add(ItemLocation(id=stashed["id"], item_id=other.id, side="front_module", shelf_idx=0, cell_idx=2))
		await db.flush()
		db.add(ItemLocation(item_id=test_item.id, side="front_module", shelf_idx=0, cell_idx=1))
		await db.commit()
	# The second barcode was journaled but the restart came before its create.
	cycle_test._write_journal({"stashed": [stashed], "created": ["999900777001", "999900777002"]})

	result = await cycle_test.restore_inventory()

	assert result is not None and result.lost == []
	[(_, item_id, created_at, updated_at)] = await _locations_at("front_module", 0, 1)
	assert (item_id, created_at, updated_at) == before[0][1:]
	assert len(await _locations_at("front_module", 0, 2)) == 1
	assert await _item_exists("999900777001") is False
	assert journal.exists() is False


@pytest.mark.asyncio
async def test_restore_waits_for_a_command_the_run_gave_up_on(monkeypatch) -> None:
	# A store held past the poll timeout completes later and re-creates its deleted test item,
	# so the restore must come after the command's terminal status and its result event.
	order: list[str] = []
	statuses = iter(["running", "running", "succeeded"])

	async def get(_url):
		status = next(statuses)
		order.append(status)
		return SimpleNamespace(status_code=200, json=lambda: {"status": status})

	runner = object.__new__(cycle_test.CycleTestRunner)
	runner.unsettled_command_id = "cmd-1"
	runner.ref = "ref"
	runner.snapshot = SimpleNamespace(error=None)
	runner.manager = SimpleNamespace(log=lambda _line: None)
	runner.client = SimpleNamespace(get=get)
	monkeypatch.setattr(cycle_test, "COMMAND_POLL_S", 0)
	monkeypatch.setattr(
		cycle_test, "restore_inventory", AsyncMock(side_effect=lambda: order.append("restore") or cycle_test.RestoreResult())
	)
	monkeypatch.setattr(cycle_test, "resync_robot_inventory", AsyncMock())
	monkeypatch.setattr(
		robot_core, "event_listener", SimpleNamespace(drain=AsyncMock(side_effect=lambda: order.append("drain")))
	)

	assert await runner.restore() is True

	assert order == ["running", "running", "succeeded", "drain", "restore"]
	assert runner.unsettled_command_id is None
