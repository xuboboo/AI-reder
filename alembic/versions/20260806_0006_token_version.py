"""User token_version column for JWT revocation on password change.

Revision ID: 20260806_0006
Revises: 20260806_0005
Create Date: 2026-08-08
"""
from alembic import op
import sqlalchemy as sa

revision = "20260806_0006"
down_revision = "20260806_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("users", "token_version")