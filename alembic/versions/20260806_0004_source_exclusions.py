"""Source exclusion list for permanent collector-side filtering.

Revision ID: 20260806_0004
Revises: 20260806_0003
Create Date: 2026-08-08
"""
from alembic import op

from app.models import SourceExclusion

revision = "20260806_0004"
down_revision = "20260806_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    SourceExclusion.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    op.drop_table("source_exclusions")