"""store_listings: converge detail_verified_at indexes onto the composite form.

Revision ID: 20260920_0013
Revises: 20260920_0012
Create Date: 2026-09-20
"""
import sqlalchemy as sa
from alembic import op

revision = "20260920_0013"
down_revision = "20260920_0012"
branch_labels = None
depends_on = None

# 复合索引沿用 0008 的名字：models 的 __table_args__ 现在也建同名索引，0008 的
# 守卫按名判断（"ix_listing_detail_verified" in index_names），fresh 库上
# create_all 建过之后这里的守卫会跳过，不会重复建。
COMPOSITE = "ix_listing_detail_verified"
# index=True 时代的单列默认名（ix_<table>_<column>），只存在于旧库。
SINGLE = "ix_store_listings_detail_verified_at"


def _index_names(bind: sa.engine.Connection) -> set[str]:
    return {ix["name"] for ix in sa.inspect(bind).get_indexes("store_listings")}


def upgrade() -> None:
    # Existence guard (see 0008): fresh databases (0001 create_all of the
    # current models) already carry the composite and never the single-column
    # index, so both guards no-op there; only legacy databases converge.
    # 先建复合再删单列：任何时刻至少有一个索引能服务轮转查询
    # （source 等值 + detail_verified_at ASC NULLS FIRST）。
    bind = op.get_bind()
    if COMPOSITE not in _index_names(bind):
        op.create_index(COMPOSITE, "store_listings", ["source", "detail_verified_at"])
    if SINGLE in _index_names(bind):
        op.drop_index(SINGLE, table_name="store_listings")


def downgrade() -> None:
    # 反向收敛回旧形态：先建单列（沿用 create_all 的默认名，保持 downgrade 后
    # 与更旧代码的预期一致）再删复合，同样保证任意时刻有可用索引。
    bind = op.get_bind()
    if SINGLE not in _index_names(bind):
        op.create_index(SINGLE, "store_listings", ["detail_verified_at"])
    if COMPOSITE in _index_names(bind):
        op.drop_index(COMPOSITE, table_name="store_listings")
