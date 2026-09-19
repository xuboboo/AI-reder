"""watched_items: operator-defined priority list for fast build verification.

Revision ID: 20260828_0009
Revises: 20260806_0008
Create Date: 2026-08-28
"""
import sqlalchemy as sa
from alembic import op

revision = "20260828_0009"
down_revision = "20260806_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0006): 0001 create_all already made this table on
    # fresh databases.
    bind = op.get_bind()
    if sa.inspect(bind).has_table("watched_items"):
        return
    op.create_table(
        "watched_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("store_item_id", sa.String(length=300), nullable=False),
        sa.Column("name", sa.String(length=500), nullable=False),
        sa.Column("listing_id", sa.String(length=36), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "store_item_id", name="uq_watched_source_item"),
        sa.ForeignKeyConstraint(["listing_id"], ["store_listings.id"]),
    )
    op.create_index("ix_watched_source_active", "watched_items", ["source", "is_active"])


def downgrade() -> None:
    op.drop_index("ix_watched_source_active", table_name="watched_items")
    op.drop_table("watched_items")
