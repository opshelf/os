"""add storage cell states and let a removed bin's barcode and cell be used again

Revision ID: 6e7f8a9b0c1d
Revises: 5d6e7f8a9b0c
"""

from alembic import op
import sqlalchemy as sa

from openshelf_os_server.core.migrations import ensure_active_only_storage_bins, rebuild_storage_bins

revision = "6e7f8a9b0c1d"
down_revision = "5d6e7f8a9b0c"
branch_labels = None
depends_on = None


def upgrade() -> None:
	# The bins are rebuilt before the new tables exist, so a run interrupted during the rebuild
	# leaves tables missing and is replayed instead of being stamped as complete. The startup
	# path in `main._run_migrations` re-runs the same helper for a rebuild that failed once.
	ensure_active_only_storage_bins(op.get_bind())
	_create_cell_tables()


def _create_cell_tables() -> None:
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


def downgrade() -> None:
	inspector = sa.inspect(op.get_bind())
	if inspector.has_table("storage_bins"):
		rebuild_storage_bins(op.get_bind(), unique_rows=True)
	for table in ("storage_cell_conversions", "storage_cell_states"):
		if inspector.has_table(table):
			op.drop_table(table)
