"""Server-side cycle test runner.

The runner drives the device through its own public API over an in-process ASGI
transport, authenticated as the user who started the run, so every store, retrieve,
item create and delete takes the same admission, audit and inventory path the CLI
exercises over the network. Setting inventory aside and restoring it afterwards goes
straight to the database through the run's journal, because startup has to replay it
before the API serves requests. Progress is kept in one snapshot that subscribers receive
in full on every change.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select, text

from openshelf_os.config.motor_models import RotateLoc, XRotation
from openshelf_os.exceptions import ConfigError
from openshelf_os.operating_mode import OperatingMode
from openshelf_os.robot.core import DEMO_MAP_MISSING_SUFFIX
from openshelf_os_server.core import robot as robot_core
from openshelf_os_server.core.auth import AuthService
from openshelf_os_server.core.cell_states import blocked_cell_locations, stale_cell_locations
from openshelf_os_server.core.robot import get_robot_worker
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.base import engine
from openshelf_os_server.database.models import Item, ItemLocation
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.errors import CODE_MESSAGES, DEFAULT_STATUS_CODES
from openshelf_os_server.middleware.inventory_events import publish_inventory_changed
from openshelf_os_server.settings import get_operating_mode, get_root_config, get_settings

logger = logging.getLogger(__name__)

ALLOWED_MODES = {OperatingMode.development, OperatingMode.mock}
BARCODE_PREFIX = "999900"
COMMAND_TIMEOUT_S = 120.0
COMMAND_POLL_S = 1.0
DB_TIMEOUT_S = 8.0
DB_POLL_S = 0.1
HARDWARE_FAULT_SETTLE_S = 5.0
LOG_LIMIT = 300
TOKEN_REFRESH_S = 600.0
CORRELATION_HEADER = "X-Correlation-ID"

CycleMode = Literal["retrieve_store", "store_retrieve", "store_only", "retrieve_only", "quick", "motion"]
MotionMotor = Literal["x_axis", "y_axis", "rotate", "door"]
# In the order a cycle moves them; the labels name the moves in the results and the log.
MOTION_LABELS: dict[MotionMotor, str] = {"x_axis": "X", "y_axis": "Y", "rotate": "rotate", "door": "door"}
# The two ends of each selected motor's travel, in millimetres (degrees for rotate). The door has
# no entry: it only opens and closes.
MotionPlan = dict[MotionMotor, tuple[float, float]]
# Modes that create and delete items, so they set inventory aside and journal it.
INVENTORY_MODES = {"retrieve_store", "store_retrieve", "store_only", "retrieve_only"}
RunState = Literal["idle", "running", "paused", "completed", "failed", "cancelled"]
TERMINAL_STATES = {"idle", "completed", "failed", "cancelled"}
SIDES = ("F", "B")
SIDE_NAMES = {"F": "front_module", "B": "back_module"}

# (code, operator sentence): what a failed step, cell or run reports. The cause behind it
# goes to the module log.
Failure = tuple[str, str]
NO_CELLS: Failure = ("cycle_test_no_cells", CODE_MESSAGES["cycle_test_no_cells"])


def _parse_target(value: str) -> dict[str, Any]:
	parts = value.split(":")
	side: Optional[str] = None
	if parts[0].upper() in SIDES:
		side = parts.pop(0).upper()
	if len(parts) > 2 or (side is None and len(parts) == 0):
		raise ValueError("expected SIDE, SHELF, SIDE:SHELF, SHELF:CELL, or SIDE:SHELF:CELL")
	try:
		numbers = [int(part) for part in parts]
	except ValueError as exc:
		raise ValueError("expected SIDE, SHELF, SIDE:SHELF, SHELF:CELL, or SIDE:SHELF:CELL") from exc
	numbers += [None] * (2 - len(numbers))
	return {"side": side, "shelf": numbers[0], "cell": numbers[1]}


def _parse_skip(value: str) -> list[dict[str, Any]]:
	patterns = []
	for raw in value.split(","):
		parts = raw.strip().split(":")
		if parts[0].upper() not in SIDES or len(parts) not in (2, 3):
			raise ValueError(f"invalid skip pattern {raw.strip()!r}: expected SIDE:SHELF or SIDE:SHELF:CELL")
		try:
			numbers = [int(part) for part in parts[1:]]
		except ValueError as exc:
			raise ValueError(f"invalid skip pattern {raw.strip()!r}: expected SIDE:SHELF or SIDE:SHELF:CELL") from exc
		patterns.append({"side": parts[0].upper(), "shelf": numbers[0], "cell": numbers[1] if len(numbers) > 1 else None})
	return patterns


def _matches_skip(loc: dict[str, Any], patterns: list[dict[str, Any]]) -> bool:
	return any(
		loc["side"] == p["side"] and loc["shelf"] == p["shelf"] and (p["cell"] is None or loc["cell"] == p["cell"])
		for p in patterns
	)


def _parse_start(value: str) -> tuple[str, int, int]:
	parts = value.split(":")
	if len(parts) != 3 or parts[0].upper() not in SIDES:
		raise ValueError("expected SIDE:SHELF:CELL")
	try:
		return parts[0].upper(), int(parts[1]), int(parts[2])
	except ValueError as exc:
		raise ValueError("expected SIDE:SHELF:CELL") from exc


def _blank_to_none(value: Optional[str]) -> Optional[str]:
	if value is None or value.strip() == "":
		return None
	return value.strip()


class CycleTestConfig(BaseModel):
	mode: CycleMode = Field("retrieve_store", description="Cycle variant; mirrors the script's mode flags")
	target: Optional[str] = Field(None, description="SIDE, SHELF, SIDE:SHELF, SHELF:CELL, or SIDE:SHELF:CELL")
	start: Optional[str] = Field(None, description="First cell to test, SIDE:SHELF:CELL")
	skip: Optional[str] = Field(None, description="Comma-separated SIDE:SHELF or SIDE:SHELF:CELL patterns")
	shuffle: bool = False
	loop: Optional[int] = Field(None, ge=0, description="Omit to run once, 0 to repeat until aborted, N to repeat N times")
	step: bool = Field(False, description="Pause after every cell and continue past failures")
	motors: list[MotionMotor] = Field(
		default_factory=lambda: list(MOTION_LABELS),
		min_length=1,
		description="Motion mode only: the motors each cycle moves. Omit for all of them",
	)

	@field_validator("target", "start", "skip")
	@classmethod
	def _strip(cls, value: Optional[str]) -> Optional[str]:
		return _blank_to_none(value)

	@model_validator(mode="after")
	def _validate(self) -> "CycleTestConfig":
		if self.target is not None:
			_parse_target(self.target)
		if self.start is not None:
			_parse_start(self.start)
		if self.skip is not None:
			_parse_skip(self.skip)
		return self


class CellResult(BaseModel):
	cell: str
	barcode: Optional[str] = None
	steps: dict[str, bool] = Field(default_factory=dict)
	passed: bool = False
	error: Optional[str] = None
	code: Optional[str] = None
	correlation_id: Optional[str] = Field(None, description="Ref of the server log lines for this cell")
	duration_s: float = 0.0


class CycleTestSnapshot(BaseModel):
	state: RunState = "idle"
	run_id: Optional[str] = None
	config: Optional[CycleTestConfig] = None
	loop: int = 0
	loops_passed: int = 0
	cycles: int = Field(
		0,
		description=(
			"Store and retrieve commands (quick tests in quick mode, whole passes over the selected motors in "
			"motion mode) that succeeded, across all loops"
		),
	)
	failures: int = Field(0, description="Cells (motor moves in motion mode) that failed, across all loops")
	cycle_avg_s: Optional[float] = Field(None, description="Mean duration of a succeeded cycle")
	elapsed_s: float = Field(0.0, description="Run time so far; stops when the run ends")
	aborting: bool = Field(False, description="Abort requested; the run stops after the current cell")
	total: int = 0
	current: Optional[str] = None
	results: list[CellResult] = Field(default_factory=list, description="Cell results of the current loop")
	unsized_cells: list[str] = Field(default_factory=list)
	hardware_fault: Optional[str] = None
	error: Optional[str] = None
	code: Optional[str] = Field(None, description="Cause code of hardware_fault or error")
	correlation_id: Optional[str] = Field(None, description="Ref of the server log lines for hardware_fault or error")
	log: list[str] = Field(default_factory=list, description=f"Last {LOG_LIMIT} log lines")
	started_by: Optional[str] = None
	started_at: Optional[str] = None
	updated_at: Optional[str] = None


class CycleTestStartError(Exception):
	"""A refused start. The code names the served sentence; params carry its values."""

	def __init__(self, code: str, params: Optional[dict[str, Any]] = None):
		super().__init__(code)
		self.code = code
		self.params: dict[str, Any] = dict(params or {})


def _rotation_moves_stage() -> bool:
	"""Whether a turn extends the stage on this machine. The motion test only moves X, Y, rotate
	and the door, and a stage left out by a turn would block every later Y and door move."""
	try:
		stage = get_root_config().robot.tool.motors.by_name("stage")
	except KeyError:
		return False
	return stage.rotation_safe_stage_extension_enabled is True


def _now() -> str:
	return datetime.now(timezone.utc).isoformat()


def _cell_id(location: dict[str, Any]) -> str:
	return f"{location['side']}:{location['shelf']}:{location['cell']}"


def _failure(resp: httpx.Response) -> Failure:
	"""The API's own code and sentence for a failed loopback request."""
	try:
		data = resp.json()
	except ValueError:
		data = None
	detail = data.get("detail") if isinstance(data, dict) else None
	if isinstance(detail, dict) and isinstance(detail.get("message"), str):
		return str(detail.get("code") or "error"), detail["message"]
	code = DEFAULT_STATUS_CODES.get(resp.status_code, "error")
	logger.warning(
		"cycle test request answered %s without an error body: %.200s (correlation_id=%s)",
		resp.status_code,
		resp.text,
		resp.request.headers.get(CORRELATION_HEADER),
	)
	return code, CODE_MESSAGES[code]


def _describe_fault(status: dict[str, Any], ref: Optional[str] = None) -> Optional[Failure]:
	# The reasons stay raw in robot state (recovery parses motor ids out of them); the run
	# reports a sentence and logs the reason.
	axes = status.get("needs_home_axes")
	if status.get("is_emergency_stopped") is True:
		reason = status.get("emergency_stop_reason")
		if status.get("emergency_stop_code") == "remote_stop":
			# The remote stop reason names the user who pressed it; the run reports the sentence.
			failure: Failure = ("remote_stop", CODE_MESSAGES["remote_stop"])
		else:
			# The worker's reason is always an operator sentence: pressed, or the input could not be read.
			failure = ("emergency_stop", reason or CODE_MESSAGES["emergency_stop"])
	elif status.get("is_crashed") is True:
		failure = ("robot_crashed", CODE_MESSAGES["robot_crashed"])
		reason = status.get("crash_reason")
	elif status.get("needs_home") is True:
		failure = ("home_required", CODE_MESSAGES["home_required"])
		reason = status.get("needs_home_reason")
	else:
		return None
	logger.warning(
		"cycle test hardware fault %s: %s (needs home axes: %s) (correlation_id=%s)", failure[0], reason, axes, ref
	)
	return failure


# -- inventory journal ------------------------------------------------------
#
# A run leaves the logical inventory exactly as it found it. Before it touches anything it
# journals what it changes: the location rows it sets aside from the cells under test, and
# every test barcode before that item is created. The journal is written to disk ahead of
# each change, so a restart mid-run (dev APIs reload on source edits) is undone at startup
# by the same restore that ends every run.


def _journal_path() -> Path:
	# The file the engine is bound to, not the live runtime mode: a mode change under a running
	# process must not move the journal away from the database it describes.
	database = Path(engine.url.database or "")
	return database.with_name(f"{database.stem}.cycle-test-journal.json")


def _read_journal() -> Optional[dict[str, Any]]:
	try:
		return json.loads(_journal_path().read_text())
	except FileNotFoundError:
		return None


def _write_journal(journal: dict[str, Any]) -> None:
	path = _journal_path()
	tmp = path.with_name(f"{path.name}.tmp")
	with open(tmp, "w") as handle:
		json.dump(journal, handle)
		handle.flush()
		os.fsync(handle.fileno())
	os.replace(tmp, path)


# Raw column values, so a restored row is stored exactly as it was (SQLite keeps the
# timestamps as text, and an ORM round trip would rewrite them with microseconds).
LOCATION_COLUMNS = ("id", "item_id", "side", "shelf_idx", "cell_idx", "created_at", "updated_at")


async def _raw_location_rows(db: Any, ids: list[int]) -> list[dict[str, Any]]:
	result = await db.execute(
		text(f"SELECT {', '.join(LOCATION_COLUMNS)} FROM item_locations WHERE id IN ({', '.join(str(int(i)) for i in ids)})")
	)
	return [dict(row._mapping) for row in result]


def _cell_label(row: dict[str, Any]) -> str:
	side = next((short for short, name in SIDE_NAMES.items() if name == row["side"]), row["side"])
	return f"{side}:{row['shelf_idx']}:{row['cell_idx']}"


@dataclass
class RestoreResult:
	deleted: int = 0
	restored: int = 0
	# Set-aside locations that could not go back because their cell is taken now or their
	# item was deleted during the run; the item record itself is never touched.
	lost: list[str] = field(default_factory=list)


async def restore_inventory() -> Optional[RestoreResult]:
	"""Undo the journaled run: delete its test items, then put the set-aside locations back.

	Idempotent, so an interrupted restore is safe to repeat; the journal is removed only after
	the database commit. Returns None when there is no journal.
	"""
	journal = _read_journal()
	if journal is None:
		return None
	result = RestoreResult()
	async with AsyncSessionLocal() as db:
		storage = StorageService(db)
		for barcode in journal.get("created", []):
			if await storage.delete_item(barcode):
				result.deleted += 1
		for row in journal.get("stashed", []):
			holder = await db.get(ItemLocation, row["id"])
			if holder is not None and (holder.item_id, holder.side, holder.shelf_idx, holder.cell_idx) == (
				row["item_id"], row["side"], row["shelf_idx"], row["cell_idx"]
			):
				continue  # already put back by an earlier, interrupted restore
			# SQLite reuses freed ids, so another location may hold this one by now; the row
			# then goes back under a fresh id.
			columns = LOCATION_COLUMNS if holder is None else LOCATION_COLUMNS[1:]
			taken = await db.scalar(
				select(ItemLocation.id).where(
					ItemLocation.side == row["side"],
					ItemLocation.shelf_idx == row["shelf_idx"],
					ItemLocation.cell_idx == row["cell_idx"],
				)
			)
			item = await db.get(Item, row["item_id"])
			if taken is not None or item is None:
				result.lost.append(f"{item.barcode if item else row['item_id']} at {_cell_label(row)}")
				continue
			await db.execute(
				text(f"INSERT INTO item_locations ({', '.join(columns)}) VALUES ({', '.join(':' + column for column in columns)})"),
				{column: row[column] for column in columns},
			)
			result.restored += 1
		await db.commit()
	_journal_path().unlink(missing_ok=True)
	if result.lost:
		logger.warning("cycle test could not put back set-aside locations: %s", ", ".join(result.lost))
	return result


async def resync_robot_inventory() -> None:
	"""Rebuild the robot grid's occupancy from the database, as startup does, and tell clients.

	Store commands write items into the in-memory grid that allocation reads; after
	the database changes underneath it, the grid must follow or the next automatic store
	avoids, or picks, the wrong cells.
	"""
	worker = robot_core.robot_worker
	robot = getattr(worker, "_robot", None)
	if robot is not None:
		async with AsyncSessionLocal() as db:
			occupied = await StorageService(db).get_all_occupied_cells()
		robot.sync_occupied_cells([(side, shelf_idx, cell_idx) for side, shelf_idx, cell_idx, _ in occupied])
		try:
			await worker.get_status_snapshot(force_refresh=True)
		except Exception as exc:
			logger.warning("cycle test could not refresh robot status after inventory resync", exc_info=exc)
	await publish_inventory_changed()


class _UserTokenAuth(httpx.Auth):
	"""Signs each loopback request as the starting user, re-minting before expiry on long loops."""

	def __init__(self, user: Any):
		settings = get_settings()
		self._service = AuthService(settings.auth.jwt_secret or "", settings.auth.jwt_algorithm)
		self._user = user
		self._token = ""
		self._minted_at = float("-inf")

	def auth_flow(self, request: httpx.Request):
		if time.monotonic() - self._minted_at > TOKEN_REFRESH_S:
			user = self._user
			self._token = self._service.create_access_token(
				user_id=user.id,
				email=user.email,
				role=user.role.name,
				permissions=user.role.permissions,
				access_level=user.access_level.name if user.access_level else None,
				expires_minutes=30,
			)
			self._minted_at = time.monotonic()
		request.headers["Authorization"] = f"Bearer {self._token}"
		yield request


class _Aborted(Exception):
	pass


class CycleTestRunner:
	def __init__(self, manager: "CycleTestManager", app: Any, user: Any, config: CycleTestConfig):
		self.manager = manager
		self.config = config
		self.snapshot = manager.snapshot
		self.client = httpx.AsyncClient(
			transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
			base_url="http://cycle-test",
			auth=_UserTokenAuth(user),
			timeout=COMMAND_TIMEOUT_S + 10,
		)
		self.barcode_counter: Optional[int] = None
		# Submitted command that run_command stopped waiting for before its result; restore waits it out.
		self.unsettled_command_id: Optional[str] = None
		self.journal: dict[str, Any] = {"run_id": manager.snapshot.run_id, "stashed": [], "created": []}
		self.cycle_total_s = 0.0
		self.ref = ""
		self.new_ref()
		self.is_mock = get_operating_mode() == OperatingMode.mock
		# Motion mode: the two ends each motor travels between, worked out on the first loop.
		self.motion_plan: Optional[MotionPlan] = None
		# Motion mode: the run opened the IO door and has not closed it again.
		self.door_left_open = False

	def log(self, line: str) -> None:
		self.manager.log(line)

	def new_ref(self) -> str:
		"""Every loopback request carries this id, so the queued command, its worker log lines
		and the error handler's lines all log under the ref the dev UI shows for the failure."""
		self.ref = str(uuid4())
		self.client.headers[CORRELATION_HEADER] = self.ref
		return self.ref

	def set_hardware_fault(self, fault: Failure) -> None:
		self.snapshot.code, self.snapshot.hardware_fault = fault
		self.snapshot.correlation_id = self.ref

	def set_error(self, failure: Failure) -> None:
		self.snapshot.code, self.snapshot.error = failure
		self.snapshot.correlation_id = self.ref

	def count_cycle(self, started: float) -> None:
		snapshot = self.snapshot
		self.cycle_total_s += time.monotonic() - started
		snapshot.cycles += 1
		snapshot.cycle_avg_s = round(self.cycle_total_s / snapshot.cycles, 1)

	# -- robot state -------------------------------------------------------

	async def hardware_fault(self) -> Optional[Failure]:
		if self.is_mock:
			return None
		try:
			worker = await get_robot_worker()
		except ValueError:
			return "robot_not_initialized", CODE_MESSAGES["robot_not_initialized"]
		raw = await worker.get_status_snapshot(force_refresh=True)
		if raw is None:
			return None
		status = json.loads(raw) if isinstance(raw, str) else raw
		return _describe_fault(status, self.ref) if isinstance(status, dict) else None

	async def wait_for_hardware_fault(self) -> Optional[Failure]:
		# The worker publishes the failure before it enters the crash state.
		deadline = time.monotonic() + HARDWARE_FAULT_SETTLE_S
		while True:
			fault = await self.hardware_fault()
			if fault is not None or time.monotonic() >= deadline:
				return fault
			await asyncio.sleep(0.5)

	# -- inventory ---------------------------------------------------------

	async def item_at(self, side: str, shelf: int, cell: int) -> Optional[str]:
		async with AsyncSessionLocal() as db:
			result = await db.execute(
				select(Item.barcode)
				.join(ItemLocation, ItemLocation.item_id == Item.id)
				.where(ItemLocation.side == side, ItemLocation.shelf_idx == shelf, ItemLocation.cell_idx == cell)
			)
			return result.scalars().first()

	async def wait_for_location(self, barcode: str, side: str, shelf: int, cell: int, present: bool) -> tuple[bool, float]:
		start = time.monotonic()
		while True:
			elapsed = time.monotonic() - start
			current = await self.item_at(side, shelf, cell)
			if (current == barcode) is present:
				return True, elapsed
			if elapsed > DB_TIMEOUT_S:
				return False, elapsed
			await asyncio.sleep(DB_POLL_S)

	async def stash_cells(self, locations: list[dict[str, Any]]) -> None:
		"""Set aside every location in the cells under test that this run did not create.

		The test then always cycles its own items: real inventory is never moved or reweighed,
		and stores never find a test cell occupied. The rows go back when the run ends.
		"""
		cells = {(SIDE_NAMES[loc["side"]], loc["shelf"], loc["cell"]) for loc in locations}
		created = set(self.journal["created"])
		async with AsyncSessionLocal() as db:
			rows = (await db.execute(select(ItemLocation, Item.barcode).join(Item, Item.id == ItemLocation.item_id))).all()
			stash = [
				location for location, barcode in rows
				if (location.side, location.shelf_idx, location.cell_idx) in cells and barcode not in created
			]
			if not stash:
				return
			self.journal["stashed"].extend(await _raw_location_rows(db, [location.id for location in stash]))
			_write_journal(self.journal)
			await db.execute(delete(ItemLocation).where(ItemLocation.id.in_([location.id for location in stash])))
			await db.commit()
		await resync_robot_inventory()
		self.log(f"Set aside {len(stash)} stored item location(s) in the test cells; they go back when the test ends")

	async def settle_command(self) -> None:
		"""Wait for the last command a timeout or fault left running, then for its result event.

		A store that finishes after the restore would re-create the deleted test item, so there is
		no cap here; only a broken loopback ends the wait early.
		"""
		command_id = self.unsettled_command_id
		self.log("Waiting for the last robot command to finish before restoring the inventory...")
		try:
			while True:
				row = await self.client.get(f"/api/robot/commands/{command_id}")
				if row.status_code != 200 or row.json()["status"] in ("succeeded", "failed"):
					break
				await asyncio.sleep(COMMAND_POLL_S)
			self.unsettled_command_id = None
			if robot_core.event_listener is not None:
				await robot_core.event_listener.drain()
		except Exception as exc:
			logger.warning("cycle test could not wait for command %s (correlation_id=%s)", command_id, self.ref, exc_info=exc)

	async def restore(self) -> bool:
		"""Put the inventory back as the run found it; a failure keeps the journal for startup to retry."""
		failed = False
		result = None
		if self.unsettled_command_id is not None:
			await self.settle_command()
		try:
			result = await restore_inventory()
		except Exception as exc:
			logger.error("cycle test inventory restore failed (correlation_id=%s)", self.ref, exc_info=exc)
			self.set_error(("cycle_test_restore_failed", CODE_MESSAGES["cycle_test_restore_failed"]))
			self.log(f"Inventory restore failed: {self.snapshot.error}")
			failed = True
		try:
			await resync_robot_inventory()
		except Exception as exc:
			logger.warning("cycle test could not resync the robot grid (correlation_id=%s)", self.ref, exc_info=exc)
		if result is None:
			return not failed
		self.log(f"Restored inventory: deleted {result.deleted} test item(s), put back {result.restored} location(s)")
		for lost in result.lost:
			self.log(f"  Could not put back {lost}: the item is listed without a location")
		return True

	async def next_barcode(self) -> str:
		if self.barcode_counter is None:
			# Start past every leftover test barcode so a run never walks through old ones.
			async with AsyncSessionLocal() as db:
				existing = (await db.execute(select(Item.barcode).where(Item.barcode.startswith(BARCODE_PREFIX)))).scalars()
				suffixes = [b[len(BARCODE_PREFIX):] for b in existing]
			self.barcode_counter = 1 + max((int(x) for x in suffixes if x.isascii() and x.isdigit()), default=0)
		barcode = f"{BARCODE_PREFIX}{self.barcode_counter:06d}"
		self.barcode_counter += 1
		return barcode

	async def create_item(self, capacity: dict[str, float]) -> tuple[Optional[str], Optional[Failure]]:
		dimensions = {axis: int(capacity[axis] * 0.8) for axis in ("width", "height", "length")}
		for _ in range(100):
			barcode = await self.next_barcode()
			# Creating an existing barcode answers 200 and would reuse an item from an earlier
			# run, possibly still stored elsewhere, so only fresh barcodes are used.
			async with AsyncSessionLocal() as db:
				if (await db.execute(select(Item.id).where(Item.barcode == barcode))).first() is not None:
					continue
			# Journaled before the create, so a crash right after it still deletes the item.
			self.journal["created"].append(barcode)
			_write_journal(self.journal)
			resp = await self.client.post(
				"/api/storage/items",
				json={"barcode": barcode, "name": f"Test Item {barcode}", "dimensions": dimensions},
			)
			if resp.status_code in (200, 201):
				return barcode, None
			if resp.status_code != 409:
				return None, _failure(resp)
		logger.warning("cycle test found no free barcode after 100 tries (correlation_id=%s)", self.ref)
		return None, ("cycle_test_barcode_unavailable", CODE_MESSAGES["cycle_test_barcode_unavailable"])

	async def seed_location(self, barcode: str, side: str, shelf: int, cell: int) -> Optional[Failure]:
		resp = await self.client.post(
			"/api/storage/items/locations/add",
			json={"barcode": barcode, "side": side, "shelf_idx": shelf, "cell_idx": cell},
		)
		if resp.status_code in (200, 201):
			return None
		return _failure(resp)

	# -- robot commands ----------------------------------------------------

	async def run_command(self, payload: dict[str, Any]) -> Optional[Failure]:
		"""Submit a command and wait for its durable result; returns the failure or None."""
		resp = await self.client.post("/api/robot/commands", json=payload)
		if resp.status_code != 200:
			return _failure(resp)
		command_id = resp.json().get("command_id")
		self.unsettled_command_id = command_id
		start = time.monotonic()
		running_since: Optional[float] = None
		last_fault_check = start
		while True:
			now = time.monotonic()
			# Time queued behind the worker's scheduled full home is not this command's run time.
			if now - (running_since or start) > COMMAND_TIMEOUT_S:
				logger.warning(
					"cycle test command %s had no result after %ss (correlation_id=%s)", command_id, COMMAND_TIMEOUT_S, self.ref
				)
				return "timeout", CODE_MESSAGES["timeout"]
			if now - last_fault_check >= 1.0:
				last_fault_check = now
				fault = await self.hardware_fault()
				if fault is not None:
					self.set_hardware_fault(fault)
					return fault
			row = await self.client.get(f"/api/robot/commands/{command_id}")
			if row.status_code == 200:
				data = row.json()
				if running_since is None and data["status"] != "queued":
					running_since = time.monotonic()
				if data["status"] == "succeeded":
					self.unsettled_command_id = None
					return None
				if data["status"] == "failed":
					self.unsettled_command_id = None
					result = data.get("result") or {}
					error = str(result.get("error") or CODE_MESSAGES["execution_error"])
					if DEMO_MAP_MISSING_SUFFIX in error:
						return (
							"demo_map_missing",
							CODE_MESSAGES["demo_map_missing"],
						)
					return str(result.get("fault_code") or result.get("code") or "execution_error"), error
			await asyncio.sleep(COMMAND_POLL_S)

	async def store(self, barcode: str, side: str, shelf: int, cell: int) -> Optional[Failure]:
		location = {"side": side, "shelf_idx": shelf, "cell_idx": cell}
		started = time.monotonic()
		error = await self.run_command({"command": "store_item", "item": {"barcode": barcode, "location": location}})
		if error is not None:
			return error
		ok, _ = await self.wait_for_location(barcode, side, shelf, cell, True)
		if not ok:
			return "cycle_test_location_mismatch", CODE_MESSAGES["cycle_test_location_mismatch"]
		self.count_cycle(started)
		return None

	async def retrieve(self, barcode: str, side: str, shelf: int, cell: int) -> Optional[Failure]:
		location = {"side": side, "shelf_idx": shelf, "cell_idx": cell}
		started = time.monotonic()
		error = await self.run_command({"command": "retrieve_item", "barcode": barcode, "location": location})
		if error is not None:
			return error
		ok, _ = await self.wait_for_location(barcode, side, shelf, cell, False)
		if not ok:
			return "cycle_test_location_mismatch", CODE_MESSAGES["cycle_test_location_mismatch"]
		self.count_cycle(started)
		return None

	async def quick(self, side: str, shelf: int, cell: int) -> Optional[Failure]:
		started = time.monotonic()
		resp = await self.client.post(
			"/api/calibration/test",
			json={"side": side, "shelf_idx": shelf, "cell_idx": cell},
		)
		if resp.status_code != 200:
			return _failure(resp)
		self.count_cycle(started)
		return None

	# -- cells -------------------------------------------------------------

	async def locations(self) -> Optional[list[dict[str, Any]]]:
		resp = await self.client.get("/api/storage/grid")
		if resp.status_code != 200:
			self.log(f"Could not read the storage grid: {_failure(resp)[1]}")
			return None
		grid = resp.json()
		async with AsyncSessionLocal() as db:
			held = await blocked_cell_locations(db) | await stale_cell_locations(db)
		locations: list[dict[str, Any]] = []
		unsized: list[str] = []
		skipped = {"disabled": 0, "maintenance": 0, "deleted": 0, "blocked": 0}
		for side, key in (("F", "front_module"), ("B", "back_module")):
			for shelf_position, shelf in enumerate(grid.get(key) or []):
				if not isinstance(shelf, dict):
					continue
				shelf_idx = shelf.get("shelf_idx", shelf_position)
				for cell_position, cell in enumerate(shelf.get("cells") or []):
					if not isinstance(cell, dict):
						continue
					status = str(cell.get("status") or "").lower()
					if cell.get("deleted") is True or status == "deleted":
						skipped["deleted"] += 1
						continue
					if status in ("disabled", "maintenance"):
						skipped[status] += 1
						continue
					dims = cell.get("dimensions") or {}
					capacity = {
						"width": dims.get("width", 85),
						"height": dims.get("height", 200),
						"length": dims.get("length", 85),
					}
					cell_idx = cell.get("cell_idx", cell_position)
					# A laser-recalibrated cell keeps zero dimensions until sized by hand, and the
					# robot refuses an item that does not fit, so it cannot be cycled.
					if any(capacity[axis] <= 0 for axis in capacity):
						unsized.append(f"{side}:{shelf_idx}:{cell_idx}")
						continue
					if (key, shelf_idx, cell_idx) in held:
						skipped["blocked"] += 1
						continue
					locations.append({"side": side, "shelf": shelf_idx, "cell": cell_idx, "capacity": capacity})
		for kind, count in skipped.items():
			if count > 0:
				self.log(f"  Skipped {count} {kind} cells")
		if unsized:
			self.log(f"  Skipped {len(unsized)} cells with no dimensions set: {', '.join(unsized)}")
		self.snapshot.unsized_cells = unsized
		return locations

	def filter_locations(self, locations: list[dict[str, Any]]) -> Optional[list[dict[str, Any]]]:
		config = self.config
		if config.target is not None:
			target = _parse_target(config.target)
			locations = [
				loc for loc in locations
				if all(target[key] is None or loc[key] == target[key] for key in ("side", "shelf", "cell"))
			]
			if not locations:
				self.log(f"No matching cells for target: {config.target}")
				return None
		if config.skip is not None:
			patterns = _parse_skip(config.skip)
			before = len(locations)
			locations = [loc for loc in locations if not _matches_skip(loc, patterns)]
			if before != len(locations):
				self.log(f"  Skipped {before - len(locations)} cells matching skip patterns")
			if not locations:
				self.log("No cells remaining after applying skip patterns")
				return None
		if config.start is not None:
			start_key = (SIDES.index(_parse_start(config.start)[0]), *_parse_start(config.start)[1:])
			index = next(
				(i for i, loc in enumerate(locations) if (SIDES.index(loc["side"]), loc["shelf"], loc["cell"]) >= start_key),
				None,
			)
			if index is None:
				self.log(f"No enabled cells at or after: {config.start}")
				return None
			locations = locations[index:]
			self.log(f"Starting from {_cell_id(locations[0])} ({len(locations)} cells remaining)")
		if config.shuffle:
			random.shuffle(locations)
			self.log("Shuffle mode enabled - testing cells in random order")
		return locations

	async def test_cell(self, location: dict[str, Any], result: CellResult) -> None:
		side = SIDE_NAMES[location["side"]]
		shelf, cell = location["shelf"], location["cell"]
		mode = self.config.mode

		async def step(name: str, label: str, failure: Optional[Failure]) -> bool:
			result.steps[name] = failure is None
			if failure is not None:
				result.code, result.error = failure
				self.log(f"  - {label}: FAIL - {result.error}")
				return False
			self.log(f"  - {label}: OK")
			return True

		if mode == "quick":
			result.passed = await step(mode, "Quick pick/place", await self.quick(side, shelf, cell))
			return

		barcode = await self.item_at(side, shelf, cell)
		existing = barcode is not None
		if existing:
			self.log(f"  - Existing item at location: {barcode}")
		else:
			barcode, failure = await self.create_item(location["capacity"])
			if not await step("create", f"Create item{f' ({barcode})' if barcode else ''}", failure):
				return
		assert barcode is not None
		result.barcode = barcode
		self.manager.publish()

		if mode in ("store_retrieve", "store_only"):
			if not await step("store", "Store", await self.store(barcode, side, shelf, cell)):
				return
			if mode == "store_retrieve" and not await step("retrieve", "Retrieve", await self.retrieve(barcode, side, shelf, cell)):
				return
			result.passed = True
			return

		if not existing and not await step("seed_location", "Seed location", await self.seed_location(barcode, side, shelf, cell)):
			return
		if not await step("retrieve", "Retrieve", await self.retrieve(barcode, side, shelf, cell)):
			return
		if mode == "retrieve_only":
			result.passed = True
			return
		store_step = "re_store" if existing else "store"
		store_label = "Re-store" if existing else "Store"
		result.passed = await step(store_step, store_label, await self.store(barcode, side, shelf, cell))

	# -- motion mode -------------------------------------------------------
	#
	# One cycle moves each selected motor (X, Y, rotate, the IO door) once, through the same guarded debug
	# routes the motors page uses, so every interlock (tool retracted, crash latch, manual-motion
	# guard) applies. Odd cycles go to one end of each travel and even cycles come back. The
	# test never sends the routes' override flags: a refusal stops the run.

	async def plan_motion(self) -> Optional[MotionPlan]:
		"""The travel ends of the selected motors, or None after recording why they are missing.

		Only selected motors are looked up, so a motor this machine lacks can be left out. X stays
		inside the rotation window, so with rotate_loc "neither" the rotate move never has to shift X
		on its own (any other rotate_loc sends X to its set end first), and Y stays between the lowest
		and highest calibrated cells, heights the robot already visits.
		"""
		selected = self.config.motors
		plan: MotionPlan = {}
		try:
			robot = get_root_config().robot
			if "x_axis" in selected:
				x_motor = robot.tool.motors.by_name("x_axis")
				no_room = f"X travel {x_motor.lower_lim}-{x_motor.lim} mm leaves no room inside the rotation window"
				try:
					x_low, x_high = XRotation(
						lower_lim_mm=float(x_motor.lower_lim), lim_mm=float(x_motor.lim)
					).rotation_range(RotateLoc.NEITHER)
				except ConfigError as exc:
					logger.warning("motion cycle test X travel is too short (correlation_id=%s)", self.ref, exc_info=exc)
					self.log(no_room)
					return None
				if x_high <= x_low:
					self.log(no_room)
					return None
				plan["x_axis"] = (x_low, x_high)
			if "y_axis" in selected:
				y_motor = robot.tool.motors.by_name("y_axis")
				heights = await self.calibrated_heights()
				if not heights:
					self.log("No calibrated cells to take the Y travel from")
					return None
				plan["y_axis"] = (max(min(heights), float(y_motor.lower_lim)), min(max(heights), float(y_motor.lim)))
			if "rotate" in selected:
				robot.tool.motors.by_name("rotate")
				parameters = robot.tool.parameters
				plan["rotate"] = (float(parameters.ROTATION_FRONT), float(parameters.ROTATION_BACK))
			if "door" in selected:
				robot.io.motors.by_name("door")
		except (KeyError, AttributeError, TypeError, ValueError) as exc:
			logger.warning("motion cycle test is missing motor settings (correlation_id=%s)", self.ref, exc_info=exc)
			self.log("Could not read the settings of the selected motors")
			return None

		targets = [
			f"{MOTION_LABELS[motor]} {low:.1f} <-> {high:.1f} {'deg' if motor == 'rotate' else 'mm'}"
			for motor, (low, high) in plan.items()
		]
		if "door" in selected:
			targets.append("door open <-> close")
		self.log(f"Motion targets: {', '.join(targets)}")
		return plan

	async def calibrated_heights(self) -> list[float]:
		"""The y of every calibrated, in-service cell; empty when the grid cannot be read."""
		resp = await self.client.get("/api/storage/grid")
		if resp.status_code != 200:
			self.log(f"Could not read the storage grid: {_failure(resp)[1]}")
			return []
		heights: list[float] = []
		for key in ("front_module", "back_module"):
			for shelf in resp.json().get(key) or []:
				for cell in shelf.get("cells") or []:
					point = cell.get("calibration_point")
					status = str(cell.get("status") or "").lower()
					if not isinstance(point, dict) or point.get("y") is None:
						continue
					if cell.get("deleted") is True or status in ("deleted", "disabled", "maintenance"):
						continue
					# A cell added in the layout tab starts at the side origin until it is calibrated.
					if float(point.get("x") or 0.0) == 0.0 and float(point["y"]) == 0.0:
						continue
					heights.append(float(point["y"]))
		return heights

	async def move_motor(self, motor: str, position: float) -> Optional[Failure]:
		resp = await self.client.post(f"/api/robot/debug/motors/{motor}/move", json={"position_mm": position})
		return None if resp.status_code == 200 else _failure(resp)

	async def curtain_blocked(self) -> Optional[Failure]:
		"""Refuse to open the door onto a blocked light curtain: open_door waits for it to clear
		with no time limit, and an abort only lands between moves."""
		try:
			worker = await get_robot_worker()
		except ValueError:
			return "robot_not_initialized", CODE_MESSAGES["robot_not_initialized"]
		raw = await worker.get_status_snapshot(force_refresh=True)
		status = json.loads(raw) if isinstance(raw, str) else raw
		safety = status.get("safety") if isinstance(status, dict) else None
		sources = safety.get("sources") if isinstance(safety, dict) else None
		curtain = sources.get("light_curtain") if isinstance(sources, dict) else None
		if isinstance(curtain, dict) and curtain.get("blocked") is True and curtain.get("bypassed") is not True:
			return "cycle_test_motion_curtain", CODE_MESSAGES["cycle_test_motion_curtain"]
		return None

	async def move_door(self, action: Literal["open", "close"]) -> Optional[Failure]:
		if action == "open":
			blocked = await self.curtain_blocked()
			if blocked is not None:
				return blocked
		resp = await self.client.post("/api/robot/debug/door", params={"action": action})
		if resp.status_code != 200:
			return _failure(resp)
		self.door_left_open = action == "open"
		return None

	async def close_door_after_run(self) -> None:
		"""Leave the IO door shut when a run ends with it open and no fault to inspect."""
		if self.door_left_open is False or self.snapshot.hardware_fault is not None:
			return
		self.log("Closing the IO door")
		try:
			failure = await self.move_door("close")
		except httpx.HTTPError as exc:
			logger.warning("motion cycle test could not close the door (correlation_id=%s)", self.ref, exc_info=exc)
			failure = "cycle_test_request_failed", CODE_MESSAGES["cycle_test_request_failed"]
		if failure is not None:
			self.log(f"  - Close door: FAIL - {failure[1]}")

	async def run_motion_loop(self) -> bool:
		"""Run one motion cycle; returns whether every move succeeded."""
		snapshot = self.snapshot
		snapshot.results = []
		snapshot.total = 0

		fault = await self.hardware_fault()
		if fault is not None:
			self.set_hardware_fault(fault)
			self.log(f"Robot has a hardware fault: {fault[1]}")
			return False
		if self.motion_plan is None:
			self.motion_plan = await self.plan_motion()
			if self.motion_plan is None:
				self.set_error(("cycle_test_motion_setup", CODE_MESSAGES["cycle_test_motion_setup"]))
				return False
		plan = self.motion_plan

		# Odd cycles (end 1) go to the high ends and the back angle, then open the door; even cycles
		# (end 0) close the door first, then come back. So a run that cycles the door only moves
		# X, Y and rotate with it shut, and a curtain break cannot land in the middle of those moves.
		# With the door left out, the run leaves it as it found it.
		end = snapshot.loop % 2
		moves: list[tuple[str, str, Callable[[], Awaitable[Optional[Failure]]]]] = [
			(
				MOTION_LABELS[motor],
				f"{ends[end]:.2f} {'deg' if motor == 'rotate' else 'mm'}",
				partial(self.move_motor, motor, ends[end]),
			)
			for motor, ends in plan.items()
		]
		if "door" in self.config.motors:
			if end == 1:
				moves.append(("door", "open", partial(self.move_door, "open")))
			else:
				moves.insert(0, ("door", "close", partial(self.move_door, "close")))
		snapshot.total = len(moves)
		self.manager.publish()

		started = time.monotonic()
		for index, (label, target, move) in enumerate(moves, 1):
			self.manager.check_abort()
			self.log(f"[{index}/{len(moves)}] {label} -> {target}")
			snapshot.current = label
			result = CellResult(cell=label, correlation_id=self.new_ref())
			snapshot.results.append(result)
			self.manager.publish()

			move_started = time.monotonic()
			try:
				failure = await move()
			except httpx.HTTPError as exc:
				logger.warning("motion cycle test request failed (correlation_id=%s)", self.ref, exc_info=exc)
				failure = "cycle_test_request_failed", CODE_MESSAGES["cycle_test_request_failed"]
			result.duration_s = round(time.monotonic() - move_started, 1)
			result.passed = failure is None
			result.steps["move"] = result.passed
			snapshot.current = None
			if failure is not None:
				result.code, result.error = failure
				snapshot.failures += 1
				self.log(f"  - FAIL - {result.error}")
				self.manager.publish()
				# A failed move can leave the axis needing a home; report that as the fault.
				fault = await self.wait_for_hardware_fault()
				if fault is not None:
					self.set_hardware_fault(fault)
					self.log(f"HARDWARE FAULT at {label}: {snapshot.hardware_fault}")
				self.log(f"Stopping due to failure at {label}")
				return False
			self.log(f"  - OK ({result.duration_s}s)")
			self.manager.publish()
			if self.config.step and index < len(moves):
				await self.manager.pause()

		self.count_cycle(started)
		self.log(f"Cycle {snapshot.loop} done in {round(time.monotonic() - started, 1)}s")
		return True

	# -- run ---------------------------------------------------------------

	async def select_cells(self) -> Optional[list[dict[str, Any]]]:
		"""The cells for one pass, or None after recording why the pass cannot run."""
		fault = await self.hardware_fault()
		if fault is not None:
			self.set_hardware_fault(fault)
			self.log(f"Robot has a hardware fault: {fault[1]}")
			return None

		self.log("Getting storage locations...")
		locations = await self.locations()
		if locations is None:
			self.set_error(("grid_load_failed", CODE_MESSAGES["grid_load_failed"]))
			return None
		if not locations:
			self.log("Warning: no storage cells available, skipping cell tests")
			self.set_error(NO_CELLS)
			return None
		filtered = self.filter_locations(locations)
		if filtered is None:
			self.set_error(NO_CELLS)
		elif self.config.mode in INVENTORY_MODES:
			await self.stash_cells(filtered)
		return filtered

	async def run_loop(self) -> bool:
		"""Run one pass over the selected cells; returns whether every cell passed."""
		snapshot = self.snapshot
		snapshot.results = []
		snapshot.total = 0

		filtered = await self.select_cells()
		if filtered is None:
			return False

		snapshot.total = len(filtered)
		self.log(f"Found {len(filtered)} cells to test")
		self.manager.publish()

		for index, location in enumerate(filtered, 1):
			self.manager.check_abort()
			cell_id = _cell_id(location)
			capacity = location["capacity"]
			self.log(f"[{index}/{len(filtered)}] Cell {cell_id} ({capacity['width']}x{capacity['height']}x{capacity['length']}mm)")
			snapshot.current = cell_id
			result = CellResult(cell=cell_id, correlation_id=self.new_ref())
			snapshot.results.append(result)
			self.manager.publish()

			started = time.monotonic()
			try:
				await self.test_cell(location, result)
			except httpx.HTTPError as exc:
				logger.warning("cycle test request failed (correlation_id=%s)", self.ref, exc_info=exc)
				result.code, result.error = "cycle_test_request_failed", CODE_MESSAGES["cycle_test_request_failed"]
				self.log(f"  - FAIL - {result.error}")
			result.duration_s = round(time.monotonic() - started, 1)
			if not result.passed:
				snapshot.failures += 1
			snapshot.current = None
			self.manager.publish()

			if not result.passed and snapshot.hardware_fault is None:
				fault = await self.wait_for_hardware_fault()
				if fault is not None:
					self.set_hardware_fault(fault)
			if snapshot.hardware_fault is not None:
				self.log(f"HARDWARE FAULT at cell {cell_id}: {snapshot.hardware_fault}")
				self.log("Stopping test. Inspect the robot and home it before running again.")
				break
			if not result.passed and not self.config.step:
				self.log(f"Stopping due to failure at cell {cell_id}")
				break
			if self.config.step and index < len(filtered):
				await self.manager.pause()

		passed = sum(1 for r in snapshot.results if r.passed)
		failed = len(snapshot.results) - passed
		self.log(f"Summary: {passed}/{len(snapshot.results)} passed, {failed} failed")
		if failed:
			self.log(f"Failed cells: {', '.join(r.cell for r in snapshot.results if not r.passed)}")
		return failed == 0 and snapshot.hardware_fault is None

	async def run(self) -> None:
		snapshot = self.snapshot
		config = self.config
		if config.mode == "quick":
			name = "Quick Pick/Place Test"
		elif config.mode == "motion":
			name = f"Motion Cycle Test ({', '.join(label for motor, label in MOTION_LABELS.items() if motor in config.motors)})"
		else:
			name = f"Cycle Test ({config.mode})"
		final: RunState = "completed"
		# Quick and motion tests never touch inventory.
		journaled = config.mode in INVENTORY_MODES
		run_pass = self.run_motion_loop if config.mode == "motion" else self.run_loop
		restored = True
		try:
			if journaled and _read_journal() is not None:
				# A run must start from the inventory as the operator left it, never on top of
				# an earlier run's leftovers.
				self.log("Restoring the inventory an interrupted test left behind...")
				restored = await self.restore()
				if not restored:
					final = "failed"
					return
			while True:
				snapshot.loop += 1
				self.log(f"{name} - loop {snapshot.loop}" if config.loop is not None else name)
				if not await run_pass():
					final = "failed"
					if config.loop is not None:
						self.log(f"Stopping loop after failure on loop {snapshot.loop}")
					break
				snapshot.loops_passed += 1
				if config.loop is None:
					break
				if config.loop > 0 and snapshot.loop >= config.loop:
					self.log(f"Stopping after {snapshot.loop} loop(s)")
					break
				self.manager.check_abort()
		except _Aborted:
			final = "cancelled"
			self.log("Aborted by user")
		except Exception as exc:
			logger.error("cycle test run failed (correlation_id=%s)", self.ref, exc_info=exc)
			final = "failed"
			self.set_error(("internal_error", CODE_MESSAGES["internal_error"]))
			self.log(f"Stopped: {snapshot.error}")
		finally:
			if journaled and restored and not await self.restore():
				final = "failed"
			if config.mode == "motion":
				await self.close_door_after_run()
			await self.client.aclose()
			snapshot.state = final
			snapshot.current = None
			self.manager.publish()


class CycleTestManager:
	def __init__(self) -> None:
		self.snapshot = CycleTestSnapshot()
		self._log: deque[str] = deque(maxlen=LOG_LIMIT)
		self._subscribers: set[asyncio.Queue[str]] = set()
		self._task: Optional[asyncio.Task[None]] = None
		self._started = 0.0
		self._continue = asyncio.Event()
		self._abort = False
		self._lock = asyncio.Lock()

	def is_active(self) -> bool:
		return self._task is not None and not self._task.done()

	def log(self, line: str) -> None:
		self._log.append(line)
		self.publish()

	def serialize(self) -> str:
		self.snapshot.log = list(self._log)
		if self.is_active():
			self.snapshot.elapsed_s = round(time.monotonic() - self._started, 1)
		return self.snapshot.model_dump_json()

	def publish(self) -> None:
		self.snapshot.updated_at = _now()
		payload = self.serialize()
		for queue in self._subscribers:
			if queue.full():
				queue.get_nowait()
			queue.put_nowait(payload)

	def subscribe(self) -> tuple[asyncio.Queue[str], str]:
		queue: asyncio.Queue[str] = asyncio.Queue(maxsize=16)
		self._subscribers.add(queue)
		return queue, self.serialize()

	def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
		self._subscribers.discard(queue)

	def check_abort(self) -> None:
		if self._abort:
			raise _Aborted()

	async def pause(self) -> None:
		self.check_abort()
		self._continue.clear()
		self.snapshot.state = "paused"
		self.log("Paused; continue to test the next cell")
		await self._continue.wait()
		self.check_abort()
		self.snapshot.state = "running"
		self.publish()

	async def start(self, app: Any, user: Any, config: CycleTestConfig) -> CycleTestSnapshot:
		async with self._lock:
			if self.is_active():
				raise CycleTestStartError("cycle_test_running")
			# Store and retrieve modes create and delete items; quick and motion tests do not.
			if config.mode in INVENTORY_MODES and get_operating_mode() not in ALLOWED_MODES:
				raise CycleTestStartError("cycle_test_mode")
			if config.mode == "motion":
				# The motion test drives the real motors through the debug routes.
				if get_operating_mode() == OperatingMode.mock:
					raise CycleTestStartError("cycle_test_motion_mock")
				if "rotate" in config.motors and _rotation_moves_stage():
					raise CycleTestStartError("cycle_test_motion_stage")
			self._abort = False
			self._log.clear()
			now = _now()
			self.snapshot = CycleTestSnapshot(
				state="running",
				run_id=uuid4().hex,
				config=config,
				started_by=user.email,
				started_at=now,
				updated_at=now,
			)
			self._started = time.monotonic()
			runner = CycleTestRunner(self, app, user, config)
			self._task = asyncio.create_task(runner.run())
			return self.snapshot.model_copy(deep=True)

	def resume(self) -> bool:
		if self.snapshot.state != "paused":
			return False
		self.snapshot.state = "running"
		self.publish()
		self._continue.set()
		return True

	def abort(self) -> bool:
		if not self.is_active():
			return False
		self._abort = True
		self.snapshot.aborting = True
		self.log("Abort requested; stopping after the current cell")
		self._continue.set()
		return True

	async def wait(self) -> None:
		if self._task is not None:
			await self._task


_manager: Optional[CycleTestManager] = None


def get_cycle_test_manager() -> CycleTestManager:
	global _manager
	if _manager is None:
		_manager = CycleTestManager()
	return _manager
