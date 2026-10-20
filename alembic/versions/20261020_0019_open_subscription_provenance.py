"""subscription provenance: created_by_api_key_id on channels/rules

Revision ID: 20261020_0019
Revises: 20261019_0018
Create Date: 2026-10-20

Marks notification_channels / watch_rules rows created through the open-API
subscription surface (app/external_api.py). The internal panel refuses to
mutate marked rows (409) and `api-key revoke --drop-subscriptions` disables
them. Nullable FK with ON DELETE SET NULL, plus one index per table, following
the 0006/0008/0018 existence-guard convention: fresh databases created by
create_all already carry the columns, so only re-create what is missing.

The FK rides inline on ADD COLUMN (`... REFERENCES api_keys (id) ON DELETE SET
NULL`): SQLite cannot ALTER TABLE ADD CONSTRAINT, and the schema-parity gate
runs the whole migration chain on SQLite; both PG and SQLite accept the inline
REFERENCES form.
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "20261020_0019"
down_revision: Union[str, None] = "20261019_0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 匿名 FK + inline_references=True：alembic 会把 REFERENCES 渲染进
# ADD COLUMN 本体（SQLite 唯一支持的加列加 FK 形态，PG 同样接受该语法，
# 约束由数据库自动命名）。否则 alembic 会拆出独立的 ADD CONSTRAINT，
# SQLite 直接 NotImplementedError。
_FK = lambda: sa.ForeignKey("api_keys.id", ondelete="SET NULL")
_TABLES = ("notification_channels", "watch_rules")
_INDEXES = {
    "notification_channels": "ix_notification_channels_created_by_key",
    "watch_rules": "ix_watch_rules_created_by_key",
}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in _TABLES:
        columns = {col["name"] for col in inspector.get_columns(table)}
        if "created_by_api_key_id" not in columns:
            op.add_column(
                table,
                sa.Column("created_by_api_key_id", sa.String(length=36), _FK(), nullable=True),
                inline_references=True,
            )
        existing_indexes = {index["name"] for index in inspector.get_indexes(table)}
        index_name = _INDEXES[table]
        if index_name not in existing_indexes:
            op.create_index(index_name, table, ["created_by_api_key_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in _TABLES:
        # 先索引后列：SQLite 的 DROP COLUMN 拒绝仍被索引引用的列。
        index_name = _INDEXES[table]
        existing_indexes = {index["name"] for index in inspector.get_indexes(table)}
        if index_name in existing_indexes:
            op.drop_index(index_name, table_name=table)
        columns = {col["name"] for col in inspector.get_columns(table)}
        if "created_by_api_key_id" in columns:
            # batch 模式在 SQLite 上重建整表（裸 DROP COLUMN 会撞上"列被本表
            # FK 定义引用"的限制）；PG/MySQL 下 batch 只是普通 DROP COLUMN。
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_column("created_by_api_key_id")
