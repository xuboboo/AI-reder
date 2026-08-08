"""Shared login failure ledger for cross-worker rate limiting.

Revision ID: 20260806_0005
Revises: 20260806_0004
Create Date: 2026-08-08
"""
from alembic import op

from app.models import LoginAttempt

revision = "20260806_0005"
down_revision = "20260806_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    LoginAttempt.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    op.drop_table("login_attempts")