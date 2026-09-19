"""software_heat: Baidu keyword PV heat settings, sweeps and per-software snapshots.

Revision ID: 20260830_0011
Revises: 20260830_0010
Create Date: 2026-08-30
"""
import sqlalchemy as sa
from alembic import op

revision = "20260830_0011"
down_revision = "20260830_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0006): 0001 create_all already made these tables on
    # fresh databases.
    bind = op.get_bind()
    heat_tables = {"software_heat_settings", "software_heat_runs", "software_heat_snapshots"}
    if heat_tables <= set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "software_heat_settings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.Column("interval_hours", sa.Integer(), nullable=False),
        sa.Column("cookie_encrypted", sa.Text(), nullable=False),
        sa.Column("user_id_encrypted", sa.Text(), nullable=False),
        sa.Column("token_encrypted", sa.Text(), nullable=False),
        sa.Column("batch_size", sa.Integer(), nullable=False),
        sa.Column("concurrency", sa.Integer(), nullable=False),
        sa.Column("delay_seconds", sa.Float(), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.Column("running", sa.Boolean(), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_status", sa.String(length=32), nullable=True),
        sa.Column("last_run_error", sa.Text(), nullable=True),
        sa.Column("last_run_total", sa.Integer(), nullable=False),
        sa.Column("last_run_with_data", sa.Integer(), nullable=False),
        sa.Column("last_run_zero", sa.Integer(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_expiry_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", name="uq_heat_settings_workspace"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_software_heat_settings_workspace_id", "software_heat_settings", ["workspace_id"])
    op.create_index("ix_software_heat_settings_is_enabled", "software_heat_settings", ["is_enabled"])

    op.create_table(
        "software_heat_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("total_keywords", sa.Integer(), nullable=False),
        sa.Column("with_data", sa.Integer(), nullable=False),
        sa.Column("zero", sa.Integer(), nullable=False),
        sa.Column("error_count", sa.Integer(), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_heat_run_workspace_started", "software_heat_runs", ["workspace_id", "started_at"])
    op.create_index("ix_software_heat_runs_workspace_id", "software_heat_runs", ["workspace_id"])
    op.create_index("ix_software_heat_runs_started_at", "software_heat_runs", ["started_at"])
    op.create_index("ix_software_heat_runs_status", "software_heat_runs", ["status"])

    op.create_table(
        "software_heat_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("software_id", sa.String(length=36), nullable=False),
        sa.Column("keyword", sa.String(length=300), nullable=False),
        sa.Column("monthly_pv", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("batch_no", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["run_id"], ["software_heat_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_heat_snap_software_created", "software_heat_snapshots", ["software_id", "created_at"])
    op.create_index("ix_software_heat_snapshots_workspace_id", "software_heat_snapshots", ["workspace_id"])
    op.create_index("ix_software_heat_snapshots_run_id", "software_heat_snapshots", ["run_id"])
    op.create_index("ix_software_heat_snapshots_software_id", "software_heat_snapshots", ["software_id"])
    op.create_index("ix_software_heat_snapshots_status", "software_heat_snapshots", ["status"])
    op.create_index("ix_software_heat_snapshots_created_at", "software_heat_snapshots", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_software_heat_snapshots_created_at", table_name="software_heat_snapshots")
    op.drop_index("ix_software_heat_snapshots_status", table_name="software_heat_snapshots")
    op.drop_index("ix_software_heat_snapshots_software_id", table_name="software_heat_snapshots")
    op.drop_index("ix_software_heat_snapshots_run_id", table_name="software_heat_snapshots")
    op.drop_index("ix_software_heat_snapshots_workspace_id", table_name="software_heat_snapshots")
    op.drop_index("ix_heat_snap_software_created", table_name="software_heat_snapshots")
    op.drop_table("software_heat_snapshots")
    op.drop_index("ix_software_heat_runs_status", table_name="software_heat_runs")
    op.drop_index("ix_software_heat_runs_started_at", table_name="software_heat_runs")
    op.drop_index("ix_software_heat_runs_workspace_id", table_name="software_heat_runs")
    op.drop_index("ix_heat_run_workspace_started", table_name="software_heat_runs")
    op.drop_table("software_heat_runs")
    op.drop_index("ix_software_heat_settings_is_enabled", table_name="software_heat_settings")
    op.drop_index("ix_software_heat_settings_workspace_id", table_name="software_heat_settings")
    op.drop_table("software_heat_settings")
