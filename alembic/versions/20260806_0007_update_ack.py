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
    op.add_column("monitoring_checks", sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("monitoring_checks", sa.Column("acknowledged_by", sa.String(160), nullable=True))


def downgrade() -> None:
    op.drop_column("monitoring_checks", "acknowledged_by")
    op.drop_column("monitoring_checks", "acknowledged_at")