"""targeted watch: entries + matches for the standalone targeted-watch module

Revision ID: 20261020_0021
Revises: 20261020_0020
Create Date: 2026-10-20

定向监控版块：TargetedWatchEntry（运营名单条目，workspace+canonical 唯一）
与 TargetedWatchMatch（条目→商店条目绑定，entry+listing 唯一，listing 删除
级联）。存在性守卫惯例（0006/0008/0018/0019/0020）：create_all 建的新库自带
表，迁移只补缺失的表。
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "20261020_0021"
down_revision: Union[str, None] = "20261020_0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in inspector.get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not _table_exists(inspector, "targeted_watch_entries"):
        op.create_table(
            "targeted_watch_entries",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "workspace_id",
                sa.String(length=36),
                sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(length=500), nullable=False),
            sa.Column("canonical_name", sa.String(length=500), nullable=False),
            sa.Column("aliases_json", sa.JSON(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "workspace_id", "canonical_name", name="uq_targeted_entry_ws_canonical"
            ),
        )
        op.create_index(
            "ix_targeted_watch_entries_workspace_id", "targeted_watch_entries", ["workspace_id"]
        )
        op.create_index(
            "ix_targeted_watch_entries_is_active", "targeted_watch_entries", ["is_active"]
        )
    if not _table_exists(inspector, "targeted_watch_matches"):
        op.create_table(
            "targeted_watch_matches",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "entry_id",
                sa.String(length=36),
                sa.ForeignKey("targeted_watch_entries.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "listing_id",
                sa.String(length=36),
                sa.ForeignKey("store_listings.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("store_item_id", sa.String(length=300), nullable=False),
            sa.Column("listing_name", sa.String(length=500), nullable=False),
            sa.Column("match_type", sa.String(length=16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "entry_id", "listing_id", name="uq_targeted_match_entry_listing"
            ),
        )
        op.create_index("ix_targeted_watch_matches_entry_id", "targeted_watch_matches", ["entry_id"])
        op.create_index("ix_targeted_match_listing", "targeted_watch_matches", ["listing_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    # 先子表后父表：matches 的 FK 指向 entries。
    if _table_exists(inspector, "targeted_watch_matches"):
        for index_name in ("ix_targeted_watch_matches_entry_id", "ix_targeted_match_listing"):
            existing = {i["name"] for i in inspector.get_indexes("targeted_watch_matches")}
            if index_name in existing:
                op.drop_index(index_name, table_name="targeted_watch_matches")
        op.drop_table("targeted_watch_matches")
    if _table_exists(inspector, "targeted_watch_entries"):
        for index_name in ("ix_targeted_watch_entries_workspace_id", "ix_targeted_watch_entries_is_active"):
            existing = {i["name"] for i in inspector.get_indexes("targeted_watch_entries")}
            if index_name in existing:
                op.drop_index(index_name, table_name="targeted_watch_entries")
        op.drop_table("targeted_watch_entries")
