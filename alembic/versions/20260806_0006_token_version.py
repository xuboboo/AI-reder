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
    # Existence guard: 0001 rebuilds the CURRENT models.py wholesale
    # (create_all), so a fresh database already carries every later column and
    # table. Each incremental step after 0005 must skip what create_all made,
    # or a clean `alembic upgrade head` dies here with "column already exists".
    bind = op.get_bind()
    existing = {col["name"] for col in sa.inspect(bind).get_columns("users")}
    if "token_version" in existing:
        return
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("users", "token_version")