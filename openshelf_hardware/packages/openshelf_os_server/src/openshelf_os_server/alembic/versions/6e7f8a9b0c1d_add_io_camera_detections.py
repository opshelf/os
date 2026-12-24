"""add io camera detections

Revision ID: 6e7f8a9b0c1d
Revises: 5d6e7f8a9b0c
"""

from alembic import op
import sqlalchemy as sa

revision = "6e7f8a9b0c1d"
down_revision = "5d6e7f8a9b0c"
branch_labels = None
depends_on = None

TABLE_NAME = "io_camera_detections"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE_NAME):
        return
    op.create_table(
        TABLE_NAME,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("items.id", ondelete="SET NULL"), nullable=True),
        sa.Column("barcode", sa.String(length=255), nullable=True),
        sa.Column("item_name", sa.String(length=255), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("request_correlation_id", sa.String(length=64), nullable=True),
        sa.Column("manual_dimensions", sa.JSON(), nullable=True),
        sa.Column("manual_dimensions_source", sa.String(length=32), nullable=True),
        sa.Column("detected", sa.Boolean(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    for column in ("item_id", "barcode", "created_at"):
        op.create_index(f"ix_{TABLE_NAME}_{column}", TABLE_NAME, [column])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE_NAME):
        op.drop_table(TABLE_NAME)
