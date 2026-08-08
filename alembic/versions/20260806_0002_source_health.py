"""Distributed source cooldown, circuit breaker and availability history.

Revision ID: 20260806_0002
Revises: 20260806_0001
Create Date: 2026-08-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

from app.models import SourceHealthEvent, SourceHealthSample

revision = "20260806_0002"
down_revision = "20260806_0001"
branch_labels = None
depends_on = None


health_enum = sa.Enum(
    "UNKNOWN", "HEALTHY", "DEGRADED", "COOLDOWN", "HALF_OPEN", "BLOCKED", "DISABLED", "MAINTENANCE",
    name="sourcehealthstatus",
)
probe_enum = sa.Enum("NETWORK", "BUSINESS", "COLLECTION", "MANUAL", name="sourceprobetype")


def _column_names(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return set()
    return {row["name"] for row in inspector.get_columns(table)}


def _index_names(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return set()
    return {row["name"] for row in inspector.get_indexes(table)}


def upgrade() -> None:
    # Revision 0001 intentionally creates the current metadata for clean installs.
    # In offline SQL mode those new columns/tables are already emitted by 0001.
    if context.is_offline_mode():
        return
    bind = op.get_bind()
    health_enum.create(bind, checkfirst=True)
    probe_enum.create(bind, checkfirst=True)
    columns = _column_names(bind, "source_states")
    additions: list[sa.Column] = [
        sa.Column("health_status", health_enum, nullable=False, server_default="UNKNOWN"),
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_probe_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_probe_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("last_latency_ms", sa.Float(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("http_available", sa.Boolean(), nullable=True),
        sa.Column("parser_available", sa.Boolean(), nullable=True),
        sa.Column("robots_allowed", sa.Boolean(), nullable=True),
        sa.Column("last_probe_records", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("health_score", sa.Float(), nullable=False, server_default="100"),
        sa.Column("cooldown_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cooldown_reason", sa.String(length=500), nullable=True),
        sa.Column("retry_after_raw", sa.String(length=200), nullable=True),
        sa.Column("consecutive_rate_limits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consecutive_successes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("half_open_remaining", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("recovery_stage", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("base_rpm_limit", sa.Float(), nullable=False, server_default="4"),
        sa.Column("current_rpm_limit", sa.Float(), nullable=False, server_default="4"),
        sa.Column("base_concurrency", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("current_concurrency", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("policy_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("manually_overridden", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("next_probe_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("probe_lease_owner", sa.String(length=120), nullable=True),
        sa.Column("probe_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_transition_reason", sa.String(length=500), nullable=True),
    ]
    for column in additions:
        if column.name not in columns:
            op.add_column("source_states", column)

    SourceHealthSample.__table__.create(bind=bind, checkfirst=True)
    SourceHealthEvent.__table__.create(bind=bind, checkfirst=True)

    indexes = _index_names(bind, "source_states")
    for name, cols in [
        ("ix_source_health_status", ["health_status"]),
        ("ix_source_health_probe_due", ["health_status", "next_probe_at"]),
        ("ix_source_health_cooldown", ["cooldown_until"]),
        ("ix_source_states_last_probe_at", ["last_probe_at"]),
        ("ix_source_states_next_probe_at", ["next_probe_at"]),
    ]:
        if name not in indexes:
            op.create_index(name, "source_states", cols, unique=False)


def downgrade() -> None:
    if context.is_offline_mode():
        return
    bind = op.get_bind()
    SourceHealthEvent.__table__.drop(bind=bind, checkfirst=True)
    SourceHealthSample.__table__.drop(bind=bind, checkfirst=True)
    columns = _column_names(bind, "source_states")
    for name in [
        "last_transition_reason", "probe_lease_expires_at", "probe_lease_owner", "next_probe_at",
        "manually_overridden", "policy_json", "current_concurrency", "base_concurrency",
        "current_rpm_limit", "base_rpm_limit", "recovery_stage", "half_open_remaining",
        "consecutive_successes", "consecutive_rate_limits", "retry_after_raw", "cooldown_reason",
        "cooldown_until", "cooldown_started_at", "health_score", "last_probe_records", "robots_allowed",
        "parser_available", "http_available", "last_error", "last_latency_ms", "last_http_status",
        "last_failure_at", "last_probe_success_at", "last_probe_at", "status_changed_at", "health_status",
    ]:
        if name in columns:
            op.drop_column("source_states", name)
    probe_enum.drop(bind, checkfirst=True)
    health_enum.drop(bind, checkfirst=True)
