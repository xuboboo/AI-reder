"""Acknowledge column for library update ledger.

Revision ID: 20260806_0007
Revises: 20260806_0006
Create Date: 2026-08-09
"""
import sqlalchemy as sa
from alembic import op

revision = "20260806_0007"
down_revision = "20260806_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0006): 0001 create_all already made these columns
    # on fresh databases.
    bind = op.get_bind()
    existing = {col["name"] for col in sa.inspect(bind).get_columns("monitoring_checks")}
    if "acknowledged_at" in existing and "acknowledged_by" in existing:
        return
    if "acknowledged_at" not in existing:
        op.add_column("monitoring_checks", sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True))
    if "acknowledged_by" not in existing:
        op.add_column("monitoring_checks", sa.Column("acknowledged_by", sa.String(160), nullable=True))


def downgrade() -> None:
    op.drop_column("monitoring_checks", "acknowledged_by")
    op.drop_column("monitoring_checks", "acknowledged_at")