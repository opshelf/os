"""add cherry picker racks and their dock and undock moves

A rack is one cherry picker labware rack, keyed by its barcode, with its labware and which wells
hold a tube. Its tray is stored like any single item, under the rack's barcode, in a cell of type
Labware (config storage.labware_cells); while the tray is docked under a cherry picker slot, the
rack's dock_status and docked_* columns say where. Each dock or undock is a row of rack_moves.

Revision ID: e3f4a5b6c7d8
Revises: 6e7f8a9b0c1d
"""

import sqlalchemy as sa
from alembic import op
from openshelf_os.config.settings import BARCODE_MAX_LENGTH

revision = "e3f4a5b6c7d8"
down_revision = "6e7f8a9b0c1d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create racks and rack_moves; a table that already exists is left as it is."""
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("racks"):
        op.create_table(
            "racks",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("barcode", sa.String(length=BARCODE_MAX_LENGTH), nullable=False),
            sa.Column("labware_key", sa.String(length=100), nullable=False),
            sa.Column("occupancy_grid", sa.JSON(), nullable=False),
            sa.Column("dock_status", sa.String(length=24), nullable=True),
            sa.Column("docked_side", sa.String(length=20), nullable=True),
            sa.Column("docked_shelf_idx", sa.Integer(), nullable=True),
            sa.Column("docked_cell_idx", sa.Integer(), nullable=True),
            sa.Column("docked_slot_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_racks_barcode", "racks", ["barcode"], unique=True)
    if not inspector.has_table("rack_moves"):
        op.create_table(
            "rack_moves",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("rack_id", sa.Integer(), nullable=False),
            sa.Column("operation", sa.String(length=12), nullable=False),
            sa.Column("state", sa.String(length=32), nullable=False),
            sa.Column("slot_id", sa.Integer(), nullable=True),
            sa.Column("source", sa.JSON(), nullable=False),
            sa.Column("destination", sa.JSON(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("history", sa.JSON(), nullable=False),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("detail", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["rack_id"], ["racks.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_rack_moves_state", "rack_moves", ["state"])


def downgrade() -> None:
    """Drop rack_moves, then racks."""
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("rack_moves"):
        op.drop_index("ix_rack_moves_state", table_name="rack_moves")
        op.drop_table("rack_moves")
    if inspector.has_table("racks"):
        op.drop_index("ix_racks_barcode", table_name="racks")
        op.drop_table("racks")
