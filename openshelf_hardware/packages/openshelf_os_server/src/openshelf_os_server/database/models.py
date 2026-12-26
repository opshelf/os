from typing import List, Dict, Any, Optional
from sqlalchemy import Integer, String, Boolean, DateTime, Text, JSON, ForeignKey, func, Index, Float, UniqueConstraint, TypeDecorator, text
from sqlalchemy.orm import relationship, Mapped, mapped_column
from datetime import datetime, timezone
from .base import Base
from pydantic import ConfigDict
from openshelf_os.config.settings import BARCODE_MAX_LENGTH
from ..utils.audit_constants import LEGACY_COMMAND_RECORDS_FIELD


class UTCDateTime(TypeDecorator[datetime]):
	impl = DateTime(timezone=True)
	cache_ok = True

	def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
		if value is None:
			return None
		if value.tzinfo is None:
			return value.replace(tzinfo=timezone.utc)
		return value.astimezone(timezone.utc)

	def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
		if value is None:
			return None
		if value.tzinfo is None:
			return value.replace(tzinfo=timezone.utc)
		return value.astimezone(timezone.utc)

class Role(Base):
	"""Role model for RBAC."""
	__tablename__ = "roles"

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	name: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
	permissions: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	users: Mapped[List["User"]] = relationship("User", back_populates="role")


class AccessLevel(Base):
	"""Access level model for tier-based access control."""
	__tablename__ = "access_levels"

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	name: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	users: Mapped[List["User"]] = relationship("User", back_populates="access_level")
	items: Mapped[List["Item"]] = relationship("Item", back_populates="access_level")


class User(Base):
	"""User model for authentication."""
	__tablename__ = "users"

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	email: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
	first_name: Mapped[str] = mapped_column(String(50), nullable=False)
	last_name: Mapped[str] = mapped_column(String(50), nullable=False)
	pin_hash: Mapped[str] = mapped_column(String(255), nullable=False)
	login_barcode: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True, index=True)
	role_id: Mapped[int] = mapped_column(Integer, ForeignKey("roles.id"), nullable=False)
	access_level_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("access_levels.id"), nullable=True)
	is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
	is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	role: Mapped["Role"] = relationship("Role", back_populates="users")
	access_level: Mapped[Optional["AccessLevel"]] = relationship("AccessLevel", back_populates="users")
	audit_logs: Mapped[List["AuditLog"]] = relationship("AuditLog", back_populates="user")

class AuditLog(Base):
	"""Audit log model for tracking all API operations."""
	__tablename__ = "audit_logs"
	__table_args__ = (
		Index("ix_audit_logs_timestamp", "timestamp"),
		Index("ix_audit_logs_user_id_timestamp", "user_id", "timestamp"),
		Index("ix_audit_logs_endpoint_timestamp", "endpoint", "timestamp"),
		Index("ix_audit_logs_method_endpoint_timestamp", "method", "endpoint", "timestamp"),
		Index("ix_audit_logs_response_status_timestamp", "response_status", "timestamp"),
	)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
	timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	method: Mapped[str] = mapped_column(String(10), nullable=False)
	endpoint: Mapped[str] = mapped_column(String(255), nullable=False)
	request_body: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	response_status: Mapped[int] = mapped_column(Integer, nullable=False)
	response_body: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	command_records: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(LEGACY_COMMAND_RECORDS_FIELD, JSON, nullable=True)
	error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
	ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
	user_agent: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	request_duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	correlation_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)

	seq_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
	prev_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
	entry_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
	hmac: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
	hmac_key_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

	user: Mapped[Optional["User"]] = relationship("User", back_populates="audit_logs")


class RobotCommand(Base):
	"""Durable lifecycle for commands accepted by either robot runtime."""
	__tablename__ = "robot_commands"
	__table_args__ = (
		UniqueConstraint("runtime", "request_id", name="uq_robot_commands_runtime_request_id"),
		Index("ix_robot_commands_status_created", "status", "created_at"),
		Index("ix_robot_commands_completed_at", "completed_at"),
	)

	command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
	runtime: Mapped[str] = mapped_column(String(20), nullable=False, default="mock")
	request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	payload: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	status: Mapped[str] = mapped_column(String(20), nullable=False)
	result: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	correlation_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	visibility: Mapped[str] = mapped_column(String(20), nullable=False, default="public")
	created_at: Mapped[datetime] = mapped_column(
		UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc)
	)
	started_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
	completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


# Compatibility for code and third-party tests written against the original
# mock-only name. The persisted table is now shared by both runtimes.
MockRobotCommand = RobotCommand

class RobotEvent(Base):
	"""Durable append-only log of the events streamed on `/api/robot/events`.

	`seq` is monotonic per device; `Last-Event-ID` resumption and
	`/api/robot/events/log` replay rely on it.
	"""
	__tablename__ = "robot_events"
	__table_args__ = (
		Index("ix_robot_events_command_id", "command_id"),
	)

	seq: Mapped[int] = mapped_column(Integer, primary_key=True)
	created_at: Mapped[datetime] = mapped_column(
		UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc)
	)
	command_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
	payload: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)

class Item(Base):
	"""Item model for storing inventory items."""
	__tablename__ = "items"

	model_config = ConfigDict(arbitrary_types_allowed=True)

	def __init__(self, **kwargs: Any) -> None:
		super().__init__(**kwargs)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	barcode: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
	name: Mapped[str] = mapped_column(String(255), nullable=False)
	dimensions: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	tare_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	full_net_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	enrollment_storage_completed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="1")
	enrollment_weight_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
	processed_mass_commands: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)

	@property
	def net_weight(self) -> Optional[float]:
		if self.weight is None or self.tare_weight is None or self.weight < self.tare_weight:
			return None
		return self.weight - self.tare_weight

	item_metadata: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True, default=dict)
	access_level_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("access_levels.id"), nullable=True)
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	locations: Mapped[List["ItemLocation"]] = relationship(
		"ItemLocation",
		back_populates="item",
		order_by="ItemLocation.updated_at.desc()"
	)
	sizer_measurements: Mapped[List["ItemSizerMeasurement"]] = relationship("ItemSizerMeasurement", back_populates="item", passive_deletes=True)
	access_level: Mapped[Optional["AccessLevel"]] = relationship("AccessLevel", back_populates="items")

class ItemSizerMeasurement(Base):
	"""Auto-sizer measurement captured during store requests."""
	__tablename__ = "item_sizer_measurements"
	__table_args__ = (
		Index("ix_item_sizer_measurements_item_id", "item_id"),
		Index("ix_item_sizer_measurements_barcode", "barcode"),
		Index("ix_item_sizer_measurements_request_correlation_id", "request_correlation_id"),
		Index("ix_item_sizer_measurements_created_at", "created_at"),
	)

	model_config = ConfigDict(arbitrary_types_allowed=True)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	item_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("items.id", ondelete="SET NULL"), nullable=True)
	barcode: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	item_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
	request_correlation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

	manual_dimensions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	manual_dimensions_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
	auto_dimensions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	raw_measurement: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	command_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

	detected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
	error_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
	error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

	measurement_timestamp: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))

	item: Mapped[Optional["Item"]] = relationship("Item", back_populates="sizer_measurements")


class ItemLocation(Base):
	"""ItemLocation model for tracking where items are stored."""
	__tablename__ = "item_locations"

	model_config = ConfigDict(arbitrary_types_allowed=True)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	item_id: Mapped[int] = mapped_column(Integer, ForeignKey("items.id"), nullable=False)
	side: Mapped[str] = mapped_column(String(20), nullable=False, default="front_module")
	shelf_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	cell_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	item: Mapped["Item"] = relationship("Item", back_populates="locations")

	__table_args__ = (
		UniqueConstraint('side', 'shelf_idx', 'cell_idx', name='uq_item_locations_cell'),
		Index('idx_item_locations_item_id', 'item_id'),
	)


class StorageBin(Base):
	"""A configured multi-item bin with a fixed home cell.

	A removed bin keeps its row, inactive, for the workflows that name it, so a barcode and a
	home cell are unique only among active bins.
	"""
	__tablename__ = "storage_bins"
	__table_args__ = (
		Index("ix_storage_bins_status", "status"),
		Index("ix_storage_bins_barcode", "barcode"),
		Index("uq_storage_bins_active_barcode", "barcode", unique=True, sqlite_where=text("active = 1"), postgresql_where=text("active")),
		Index("uq_storage_bins_active_home", "side", "shelf_idx", "cell_idx", unique=True, sqlite_where=text("active = 1"), postgresql_where=text("active")),
	)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	barcode: Mapped[str] = mapped_column(String(BARCODE_MAX_LENGTH), nullable=False)
	side: Mapped[str] = mapped_column(String(20), nullable=False)
	shelf_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	cell_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	inner_dimensions: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	max_item_dimensions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	compartment_layout: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	max_items: Mapped[int] = mapped_column(Integer, nullable=False)
	status: Mapped[str] = mapped_column(String(24), nullable=False, default="at_home")
	gross_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class StorageBinItem(Base):
	"""Membership of an inventory item in a storage bin."""
	__tablename__ = "storage_bin_items"
	__table_args__ = (
		UniqueConstraint("item_id", name="uq_storage_bin_items_item"),
		UniqueConstraint("bin_id", "compartment", name="uq_storage_bin_items_compartment"),
		Index("ix_storage_bin_items_bin_id", "bin_id"),
	)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	bin_id: Mapped[int] = mapped_column(Integer, ForeignKey("storage_bins.id", ondelete="CASCADE"), nullable=False)
	item_id: Mapped[int] = mapped_column(Integer, ForeignKey("items.id", ondelete="CASCADE"), nullable=False)
	compartment: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))


class Rack(Base):
	"""A cherry picker labware rack: its own barcode, the labware definition it is built to, and
	which wells hold a tube. Its tray is stored like any single item, under the rack's barcode,
	in a Labware cell: the item's location is the rack's home. While the tray is away from home
	on the cherry picker's shelf, dock_status and the docked_* columns say where."""
	__tablename__ = "racks"

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	barcode: Mapped[str] = mapped_column(String(BARCODE_MAX_LENGTH), unique=True, nullable=False, index=True)
	# the cherry picker labware definition's key, such as labware_24well
	labware_key: Mapped[str] = mapped_column(String(100), nullable=False)
	# rows A, B, ... each holding columns 1, 2, ...: 1 for a well with a tube, 0 for an empty one
	occupancy_grid: Mapped[List[List[int]]] = mapped_column(JSON, nullable=False)
	# null while the tray is in its home cell (or not stored); docking, docked or undocking
	# while it is on its way to, at, or on its way back from the cherry picker's shelf;
	# transfer_failed when such a move stopped with the tray's place unknown
	dock_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
	# the cell under the cherry picker slot the tray is docked in, and that slot
	docked_side: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
	docked_shelf_idx: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	docked_cell_idx: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	docked_slot_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class RackMove(Base):
	"""One dock or undock of a rack's tray: from its Labware cell to the cell under a cherry
	picker slot, or back. `state` is moving until the robot's result arrives, then completed,
	failed or cancelled; `id` is the robot command's request id."""
	__tablename__ = "rack_moves"
	__table_args__ = (
		Index("ix_rack_moves_state", "state"),
	)

	id: Mapped[str] = mapped_column(String(36), primary_key=True)
	rack_id: Mapped[int] = mapped_column(Integer, ForeignKey("racks.id", ondelete="CASCADE"), nullable=False)
	# dock or undock
	operation: Mapped[str] = mapped_column(String(12), nullable=False)
	state: Mapped[str] = mapped_column(String(32), nullable=False)
	slot_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	source: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	destination: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
	history: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
	error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
	detail: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
	completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class StorageBinWorkflow(Base):
	"""Durable tray checkout or barcode return interaction."""
	__tablename__ = "storage_bin_workflows"
	__table_args__ = (
		Index("ix_storage_bin_workflows_state", "state"),
		Index("ix_storage_bin_workflows_created_at", "created_at"),
	)

	id: Mapped[str] = mapped_column(String(36), primary_key=True)
	compartment: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	operation: Mapped[str] = mapped_column(String(12), nullable=False)
	state: Mapped[str] = mapped_column(String(32), nullable=False)
	bin_id: Mapped[int] = mapped_column(Integer, ForeignKey("storage_bins.id"), nullable=False)
	item_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("items.id"), nullable=True)
	user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
	history: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
	error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
	resolution: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
	completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class StorageCellState(Base):
	"""What is known about a grid cell beyond its geometry; the grid file stays unchanged by it."""
	__tablename__ = "storage_cell_states"
	__table_args__ = (
		UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_cell_states_cell"),
	)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	side: Mapped[str] = mapped_column(String(20), nullable=False)
	shelf_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	cell_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	note: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
	# "tray_out" while the cell's tray is not on the shelf, so no item may be stored here.
	block: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
	# The taught position no longer matches the trays, so the robot must not move to the cell.
	position_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
	# How far the declared width changes may have moved this cell's tray since it was last taught.
	expected_shift_mm: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
	# The tray move under way for this cell, or the one a crash or a restart interrupted.
	pending_request_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class StorageCellConversion(Base):
	"""A cell change that spans the grid file, the config and the database; startup finishes it."""
	__tablename__ = "storage_cell_conversions"
	__table_args__ = (
		UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_cell_conversions_cell"),
	)

	id: Mapped[str] = mapped_column(String(36), primary_key=True)
	side: Mapped[str] = mapped_column(String(20), nullable=False)
	shelf_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	cell_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	plan: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))


class ImportJob(Base):
	"""A relay-created inventory import that the kiosk walks through unit by unit."""
	__tablename__ = "import_jobs"
	__table_args__ = (
		Index("ix_import_jobs_state", "state"),
		Index("ix_import_jobs_created_at", "created_at"),
	)

	id: Mapped[str] = mapped_column(String(36), primary_key=True)
	state: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
	filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	cancel_source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
	tray_workflow_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
	created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
	completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class ImportJobUnit(Base):
	"""One physical unit of an import job; a CSV row with quantity N expands to N units."""
	__tablename__ = "import_job_units"
	__table_args__ = (
		UniqueConstraint("job_id", "position", name="uq_import_job_units_position"),
		UniqueConstraint("job_id", "barcode", name="uq_import_job_units_barcode"),
		Index("ix_import_job_units_job_status", "job_id", "status"),
		Index("ix_import_job_units_request_id", "request_id"),
	)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	job_id: Mapped[str] = mapped_column(String(36), ForeignKey("import_jobs.id", ondelete="CASCADE"), nullable=False)
	position: Mapped[int] = mapped_column(Integer, nullable=False)
	row_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	barcode: Mapped[str] = mapped_column(String(BARCODE_MAX_LENGTH), nullable=False)
	name: Mapped[str] = mapped_column(String(255), nullable=False)
	small: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
	# The machine generated `barcode`; a scanned label may replace it before the item is stored.
	barcode_generated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
	access_level_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	expires_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
	tare_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	net_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	full_net_weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
	# `metadata` is reserved on declarative classes, as for Item.item_metadata.
	unit_metadata: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
	status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
	stage: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
	error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
	request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
	attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
	# Millimetre dimensions the import file supplied (any subset of width/height/length); `dimensions` is what was measured.
	planned_dimensions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	dimensions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
	item_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("items.id", ondelete="SET NULL"), nullable=True)
	bin_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	compartment: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
	updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class Telemetry(Base):
	__tablename__ = "telemetry"

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
	motor_movement_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())



class StorageCell(Base):
	"""StorageCell model for defining available storage locations."""
	__tablename__ = "storage_cells"

	model_config = ConfigDict(arbitrary_types_allowed=True)

	id: Mapped[int] = mapped_column(Integer, primary_key=True)
	shelf_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	cell_idx: Mapped[int] = mapped_column(Integer, nullable=False)
	capacity: Mapped[str] = mapped_column(String(50), nullable=False)
	status: Mapped[str] = mapped_column(String(50), nullable=False, default="available")
	created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
	updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

	__table_args__ = (
		Index('idx_storage_cells_shelf_cell', 'shelf_idx', 'cell_idx', unique=True),
	)
