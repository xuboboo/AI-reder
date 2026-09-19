"""detail_verified_at for store_listings (detail-page poll scheduling).

Revision ID: 20260806_0008
Revises: 20260806_0007
Create Date: 2026-08-11
"""
import sqlalchemy as sa
from alembic import op

revision = "20260806_0008"
down_revision = "20260806_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guards (see 0006): 0001 create_all already made the column on
    # fresh databases; the composite index is migration-only, so it must be
    # created even when the column already exists.
    bind = op.get_bind()
    existing = {col["name"] for col in sa.inspect(bind).get_columns("store_listings")}
    if "detail_verified_at" not in existing:
        op.add_column("store_listings", sa.Column("detail_verified_at", sa.DateTime(timezone=True), nullable=True))
    index_names = {ix["name"] for ix in sa.inspect(bind).get_indexes("store_listings")}
    if "ix_listing_detail_verified" not in index_names:
        op.create_index("ix_listing_detail_verified", "store_listings", ["source", "detail_verified_at"])


def downgrade() -> None:
    op.drop_index("ix_listing_detail_verified", table_name="store_listings")
    op.drop_column("store_listings", "detail_verified_at")