"""API governance: workspace retention, key configuration, request correlation.

Revision ID: 20261026_0022
Revises: 20261020_0021
"""
from alembic import op
import sqlalchemy as sa

revision = "20261026_0022"
down_revision = "20261020_0021"
branch_labels = None
depends_on = None

COLUMNS = {
    "workspaces": [sa.Column("api_log_retention_days", sa.Integer(), nullable=True),
                   sa.Column("api_log_last_cleanup_at", sa.DateTime(timezone=True), nullable=True)],
    "api_keys": [sa.Column("description", sa.String(500), nullable=True),
                 sa.Column("rate_limit_per_hour", sa.Integer(), nullable=True),
                 sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True)],
    "api_request_logs": [sa.Column("request_id", sa.String(128), nullable=True)],
}


def upgrade():
    for table, columns in COLUMNS.items():
        existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column)


def downgrade():
    for table, columns in reversed(list(COLUMNS.items())):
        existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for column in reversed(columns):
            if column.name in existing:
                op.drop_column(table, column.name)
