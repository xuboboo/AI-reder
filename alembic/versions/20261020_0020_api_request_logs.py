"""api_request_logs: per-request access log for the open data API console

Revision ID: 20261020_0020
Revises: 20261020_0019
Create Date: 2026-10-20

One row per request served by /api/v1/open (ping exempt; anonymous attempts
kept with a NULL key). Written best-effort by the open-surface middleware
(app/external_api.py) and pruned by the maintenance worker after
open_api_log_retention_days. Existence-guard convention (0006/0008/0018/0019):
fresh databases created by create_all already carry the table, so only create
what is missing. UUID string PK follows the codebase convention (schema-parity
gate runs the chain on SQLite; no autoincrement BigInteger anywhere else).
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "20261020_0020"
down_revision: Union[str, None] = "20261020_0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "api_request_logs"
_INDEXES = (
    "ix_api_request_logs_api_key_id",
    "ix_api_request_logs_status_code",
    "ix_api_request_logs_created_at",
    "ix_api_request_logs_key_created",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE in inspector.get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(length=36), primary_key=True),
        # Inline REFERENCES: SQLite cannot ADD CONSTRAINT out-of-band, and the
        # schema-parity gate runs this chain on SQLite (0019 precedent).
        sa.Column(
            "api_key_id",
            sa.String(length=36),
            sa.ForeignKey("api_keys.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("method", sa.String(length=8), nullable=False),
        sa.Column("path", sa.String(length=500), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("client_ip", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_api_request_logs_api_key_id", _TABLE, ["api_key_id"])
    op.create_index("ix_api_request_logs_status_code", _TABLE, ["status_code"])
    op.create_index("ix_api_request_logs_created_at", _TABLE, ["created_at"])
    op.create_index("ix_api_request_logs_key_created", _TABLE, ["api_key_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE not in inspector.get_table_names():
        return
    for index_name in _INDEXES:
        existing = {i["name"] for i in inspector.get_indexes(_TABLE)}
        if index_name in existing:
            op.drop_index(index_name, table_name=_TABLE)
    op.drop_table(_TABLE)
