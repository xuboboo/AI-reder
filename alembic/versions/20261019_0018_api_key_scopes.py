"""api_keys.scopes + api_key_rate_windows (open data API)

Revision ID: 20261019_0018
Revises: 20261009_0017
Create Date: 2026-10-19

Adds per-key access scopes for the public read-only data API and the
fixed-hour counter table that enforces the per-key quota. Existence guards
follow the 0006/0008 convention: fresh databases created by create_all
already carry the column and table, so only re-create what is missing.
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "20261019_0018"
down_revision: Union[str, None] = "20261009_0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    api_key_columns = {col["name"] for col in inspector.get_columns("api_keys")}
    if "scopes" not in api_key_columns:
        op.add_column("api_keys", sa.Column("scopes", sa.JSON(), nullable=True))
    # Legacy keys keep their historical "acts as creator" behaviour.
    op.execute("UPDATE api_keys SET scopes = '[\"full\"]' WHERE scopes IS NULL")
    if "api_key_rate_windows" not in inspector.get_table_names():
        op.create_table(
            "api_key_rate_windows",
            sa.Column("api_key_id", sa.String(length=36), nullable=False),
            sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("request_count", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("api_key_id"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "api_key_rate_windows" in inspector.get_table_names():
        op.drop_table("api_key_rate_windows")
    api_key_columns = {col["name"] for col in inspector.get_columns("api_keys")}
    if "scopes" in api_key_columns:
        op.drop_column("api_keys", "scopes")
