"""Update review gate and artifact verification.

Revision ID: 20260806_0003
Revises: 20260806_0002
Create Date: 2026-08-06
"""
from __future__ import annotations

from alembic import context, op

from app.models import ArtifactVerification, UpdateReviewCase

revision = "20260806_0003"
down_revision = "20260806_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        return
    bind = op.get_bind()
    UpdateReviewCase.__table__.create(bind=bind, checkfirst=True)
    ArtifactVerification.__table__.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    if context.is_offline_mode():
        return
    bind = op.get_bind()
    ArtifactVerification.__table__.drop(bind=bind, checkfirst=True)
    UpdateReviewCase.__table__.drop(bind=bind, checkfirst=True)
