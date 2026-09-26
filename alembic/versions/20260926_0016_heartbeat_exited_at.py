"""service_heartbeats: exited_at tombstone replaces the 900s hard delete.

Revision ID: 20260926_0016
Revises: 20260926_0015
Create Date: 2026-09-26
"""
import sqlalchemy as sa
from alembic import op

revision = "20260926_0016"
down_revision = "20260926_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see be6f5ccf4395): fresh databases were create_all'd
    # from the current models and already carry the column.
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("service_heartbeats")}
    if "exited_at" not in columns:
        op.add_column(
            "service_heartbeats",
            sa.Column("exited_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("service_heartbeats")}
    if "exited_at" in columns:
        op.drop_column("service_heartbeats", "exited_at")
