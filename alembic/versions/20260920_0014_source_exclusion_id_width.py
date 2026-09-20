"""source_exclusions: widen store_item_id to String(300).

Revision ID: 20260920_0014
Revises: 20260920_0013
Create Date: 2026-09-20
"""
import sqlalchemy as sa
from alembic import op

revision = "20260920_0014"
down_revision = "20260920_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0012): fresh databases were create_all'd from the
    # current models and already carry String(300) — batch recreate is pure
    # waste there.
    bind = op.get_bind()
    columns = {col["name"]: col for col in sa.inspect(bind).get_columns("source_exclusions")}
    if getattr(columns.get("store_item_id", {}).get("type"), "length", None) == 300:
        return
    # PG 上 VARCHAR(64) -> VARCHAR(300) 是纯元数据变更：不重写表、不重建索引、
    # 瞬时完成；SQLite 走 batch recreate（该表行数极小，代价可忽略）。
    with op.batch_alter_table("source_exclusions") as batch_op:
        batch_op.alter_column(
            "store_item_id",
            existing_type=sa.String(length=64),
            type_=sa.String(length=300),
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("source_exclusions") as batch_op:
        batch_op.alter_column(
            "store_item_id",
            existing_type=sa.String(length=300),
            type_=sa.String(length=64),
            existing_nullable=False,
        )
