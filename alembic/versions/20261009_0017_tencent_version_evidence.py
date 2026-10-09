"""Tencent version evidence observations and candidates.

Revision ID: 20261009_0017
Revises: 20260926_0016
Create Date: 2026-10-09
"""
from alembic import op
import sqlalchemy as sa

revision = "20261009_0017"
down_revision = "20260926_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "version_change_candidates" not in tables:
        op.create_table(
            "version_change_candidates",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("listing_id", sa.String(length=36), sa.ForeignKey("store_listings.id", ondelete="CASCADE"), nullable=False),
            sa.Column("software_id", sa.String(length=36), sa.ForeignKey("software_entities.id", ondelete="SET NULL"), nullable=True),
            sa.Column("old_version", sa.String(length=200), nullable=True),
            sa.Column("candidate_version", sa.String(length=200), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("first_crawl_run_id", sa.String(length=120), nullable=True),
            sa.Column("last_crawl_run_id", sa.String(length=120), nullable=True),
            sa.Column("observation_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("detail_observation_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("matching_detail_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("first_matching_detail_run_id", sa.String(length=120), nullable=True),
            sa.Column("last_matching_detail_run_id", sa.String(length=120), nullable=True),
            sa.Column("pending_since", sa.DateTime(timezone=True), nullable=True),
            sa.Column("conflict_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("first_observation_id", sa.String(length=36), nullable=True),
            sa.Column("last_observation_id", sa.String(length=36), nullable=True),
            sa.Column("confirmation_observation_id", sa.String(length=36), nullable=True),
            sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolution_reason", sa.String(length=500), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=False),
        )
        for name, columns in (
            ("ix_version_change_candidates_source", ["source"]),
            ("ix_version_change_candidates_listing_id", ["listing_id"]),
            ("ix_version_change_candidates_software_id", ["software_id"]),
            ("ix_version_change_candidates_candidate_version", ["candidate_version"]),
            ("ix_version_change_candidates_status", ["status"]),
            ("ix_version_change_candidates_first_observed_at", ["first_observed_at"]),
            ("ix_version_change_candidates_last_observed_at", ["last_observed_at"]),
            ("ix_version_change_candidates_first_crawl_run_id", ["first_crawl_run_id"]),
            ("ix_version_change_candidates_last_crawl_run_id", ["last_crawl_run_id"]),
            ("ix_version_candidate_active", ["source", "listing_id", "status"]),
            ("ix_version_candidate_entity", ["source", "software_id", "candidate_version", "status"]),
        ):
            op.create_index(name, "version_change_candidates", columns)

    if "tencent_version_observations" not in tables:
        op.create_table(
            "tencent_version_observations",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("listing_id", sa.String(length=36), sa.ForeignKey("store_listings.id", ondelete="CASCADE"), nullable=False),
            sa.Column("software_id", sa.String(length=36), sa.ForeignKey("software_entities.id", ondelete="SET NULL"), nullable=True),
            sa.Column("crawl_run_id", sa.String(length=120), nullable=True),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("observed_version", sa.String(length=200), nullable=True),
            sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("http_status", sa.Integer(), nullable=True),
            sa.Column("evidence_snapshot_id", sa.String(length=36), sa.ForeignKey("evidence_snapshots.id", ondelete="SET NULL"), nullable=True),
            sa.Column("parser_available", sa.Boolean(), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=False),
            sa.Column("candidate_id", sa.String(length=36), sa.ForeignKey("version_change_candidates.id", ondelete="SET NULL"), nullable=True),
        )
        for name, columns in (
            ("ix_tencent_version_observations_source", ["source"]),
            ("ix_tencent_version_observations_listing_id", ["listing_id"]),
            ("ix_tencent_version_observations_software_id", ["software_id"]),
            ("ix_tencent_version_observations_crawl_run_id", ["crawl_run_id"]),
            ("ix_tencent_version_observations_channel", ["channel"]),
            ("ix_tencent_version_observations_observed_at", ["observed_at"]),
            ("ix_tencent_version_observations_evidence_snapshot_id", ["evidence_snapshot_id"]),
            ("ix_tencent_version_observations_candidate_id", ["candidate_id"]),
            ("ix_tencent_version_observation_listing_seen", ["listing_id", "observed_at"]),
            ("ix_tencent_version_observation_source_seen", ["source", "observed_at"]),
            ("ix_tencent_version_observation_candidate", ["candidate_id", "observed_at"]),
        ):
            op.create_index(name, "tencent_version_observations", columns)

    columns = {column["name"] for column in sa.inspect(bind).get_columns("discovery_events")}
    if "version_candidate_id" not in columns:
        # Plain string reference (no FK): ALTER TABLE ADD CONSTRAINT is not
        # supported by the SQLite dialect and the repo's migration chain must
        # stay runnable on SQLite for the CI schema-parity gate. The audit
        # link is informational; first_observation_id follows the same style.
        op.add_column("discovery_events", sa.Column("version_candidate_id", sa.String(length=36), nullable=True))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("discovery_events")}
    if "ix_discovery_events_version_candidate_id" not in indexes:
        op.create_index("ix_discovery_events_version_candidate_id", "discovery_events", ["version_candidate_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "discovery_events" in inspector.get_table_names():
        indexes = {index["name"] for index in inspector.get_indexes("discovery_events")}
        if "ix_discovery_events_version_candidate_id" in indexes:
            op.drop_index("ix_discovery_events_version_candidate_id", table_name="discovery_events")
        columns = {column["name"] for column in inspector.get_columns("discovery_events")}
        if "version_candidate_id" in columns:
            op.drop_column("discovery_events", "version_candidate_id")
    if "tencent_version_observations" in inspector.get_table_names():
        op.drop_table("tencent_version_observations")
    if "version_change_candidates" in inspector.get_table_names():
        op.drop_table("version_change_candidates")
