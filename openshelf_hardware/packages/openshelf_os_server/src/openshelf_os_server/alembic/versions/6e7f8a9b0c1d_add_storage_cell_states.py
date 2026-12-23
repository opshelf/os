"""add storage cell states and let a removed bin's barcode and cell be used again

Revision ID: 6e7f8a9b0c1d
Revises: 5d6e7f8a9b0c
"""

from alembic import op
import sqlalchemy as sa

revision = "6e7f8a9b0c1d"
down_revision = "5d6e7f8a9b0c"
branch_labels = None
depends_on = None

ACTIVE_BARCODE = "uq_storage_bins_active_barcode"
ACTIVE_HOME = "uq_storage_bins_active_home"


def upgrade() -> None:
	inspector = sa.inspect(op.get_bind())
	if not inspector.has_table("storage_cell_states"):
		op.create_table(
			"storage_cell_states",
			sa.Column("id", sa.Integer(), primary_key=True),
			sa.Column("side", sa.String(length=20), nullable=False),
			sa.Column("shelf_idx", sa.Integer(), nullable=False),
			sa.Column("cell_idx", sa.Integer(), nullable=False),
			sa.Column("note", sa.String(length=200), nullable=True),
			sa.Column("block", sa.String(length=16), nullable=True),
			sa.Column("position_stale", sa.Boolean(), nullable=False, server_default="0"),
			sa.Column("expected_shift_mm", sa.Float(), nullable=False, server_default="0"),
			sa.Column("pending_request_id", sa.String(length=36), nullable=True),
			sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
			sa.UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_cell_states_cell"),
		)
	if not inspector.has_table("storage_cell_conversions"):
		op.create_table(
			"storage_cell_conversions",
			sa.Column("id", sa.String(length=36), primary_key=True),
			sa.Column("side", sa.String(length=20), nullable=False),
			sa.Column("shelf_idx", sa.Integer(), nullable=False),
			sa.Column("cell_idx", sa.Integer(), nullable=False),
			sa.Column("plan", sa.JSON(), nullable=False),
			sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
			sa.UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_cell_conversions_cell"),
		)
	if not inspector.has_table("storage_bins"):
		return
	if ACTIVE_HOME in {index["name"] for index in inspector.get_indexes("storage_bins")}:
		return
	_rebuild_bins(unique_rows=False)


def downgrade() -> None:
	inspector = sa.inspect(op.get_bind())
	if inspector.has_table("storage_bins"):
		_rebuild_bins(unique_rows=True)
	for table in ("storage_cell_conversions", "storage_cell_states"):
		if inspector.has_table(table):
			op.drop_table(table)


def _rebuild_bins(*, unique_rows: bool) -> None:
	"""Swap the table-wide unique constraints for ones on active bins only, or back.

	SQLite cannot drop a constraint in place, so the table is copied. Dropping the old copy
	would cascade into the bins' contents with foreign keys enforced, which the migration
	connection never turns on; refuse rather than lose them if that ever changes.
	"""
	bind = op.get_bind()
	if bind.dialect.name == "sqlite" and bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
		raise RuntimeError("storage_bins cannot be rebuilt while foreign keys are enforced")

	table = sa.Table("storage_bins", sa.MetaData(), autoload_with=bind)
	for constraint in [c for c in table.constraints if isinstance(c, sa.UniqueConstraint)]:
		table.constraints.remove(constraint)
	for index in list(table.indexes):
		op.drop_index(index.name, table_name="storage_bins")
		table.indexes.remove(index)
	if unique_rows:
		table.append_constraint(
			sa.UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_bins_home_cell")
		)

	with op.batch_alter_table("storage_bins", copy_from=table, recreate="always"):
		pass

	op.create_index("ix_storage_bins_status", "storage_bins", ["status"])
	op.create_index("ix_storage_bins_barcode", "storage_bins", ["barcode"], unique=unique_rows)
	if unique_rows:
		return
	active = {"sqlite_where": sa.text("active = 1"), "postgresql_where": sa.text("active")}
	op.create_index(ACTIVE_BARCODE, "storage_bins", ["barcode"], unique=True, **active)
	op.create_index(ACTIVE_HOME, "storage_bins", ["side", "shelf_idx", "cell_idx"], unique=True, **active)
