"""email_report: periodic Excel digest settings + send history.

Revision ID: 20260830_0010
Revises: 20260828_0009
Create Date: 2026-08-30
"""
import sqlalchemy as sa
from alembic import op

revision = "20260830_0010"
down_revision = "20260828_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0006): 0001 create_all already made these tables on
    # fresh databases.
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    if {"email_report_settings", "email_report_logs"} <= existing_tables:
        return
    op.create_table(
        "email_report_settings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.Column("smtp_host", sa.String(length=200), nullable=False),
        sa.Column("smtp_port", sa.Integer(), nullable=False),
        sa.Column("smtp_use_ssl", sa.Boolean(), nullable=False),
        sa.Column("smtp_username", sa.String(length=320), nullable=False),
        sa.Column("smtp_password_encrypted", sa.Text(), nullable=False),
        sa.Column("sender", sa.String(length=500), nullable=False),
        sa.Column("recipients", sa.JSON(), nullable=False),
        sa.Column("interval_hours", sa.Integer(), nullable=False),
        sa.Column("archive_days", sa.Integer(), nullable=False),
        sa.Column("subject_prefix", sa.String(length=200), nullable=False),
        sa.Column("last_report_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_report_status", sa.String(length=32), nullable=True),
        sa.Column("last_report_error", sa.Text(), nullable=True),
        sa.Column("last_report_new_count", sa.Integer(), nullable=False),
        sa.Column("last_report_version_count", sa.Integer(), nullable=False),
        sa.Column("last_report_disappeared_count", sa.Integer(), nullable=False),
        sa.Column("last_report_path", sa.Text(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", name="uq_email_report_workspace"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_email_report_settings_workspace_id", "email_report_settings", ["workspace_id"])
    op.create_index("ix_email_report_settings_is_enabled", "email_report_settings", ["is_enabled"])

    op.create_table(
        "email_report_logs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("new_count", sa.Integer(), nullable=False),
        sa.Column("version_count", sa.Integer(), nullable=False),
        sa.Column("disappeared_count", sa.Integer(), nullable=False),
        sa.Column("major_count", sa.Integer(), nullable=False),
        sa.Column("recipients", sa.JSON(), nullable=False),
        sa.Column("storage_path", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_report_log_workspace_created", "email_report_logs", ["workspace_id", "created_at"])
    op.create_index("ix_email_report_logs_status", "email_report_logs", ["status"])
    op.create_index("ix_email_report_logs_created_at", "email_report_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_email_report_logs_created_at", table_name="email_report_logs")
    op.drop_index("ix_email_report_logs_status", table_name="email_report_logs")
    op.drop_index("ix_report_log_workspace_created", table_name="email_report_logs")
    op.drop_table("email_report_logs")
    op.drop_index("ix_email_report_settings_is_enabled", table_name="email_report_settings")
    op.drop_index("ix_email_report_settings_workspace_id", table_name="email_report_settings")
    op.drop_table("email_report_settings")
