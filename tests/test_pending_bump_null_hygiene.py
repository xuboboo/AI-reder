"""pending_version_bump 存 SQL NULL（2026-09-26 审计修复）。

背景：SQLAlchemy JSON 默认 none_as_null=False，ORM 把 ``= None`` 序列化成
jsonb 'null' 字面量而非 SQL NULL——lenovo 274 行、microsoft 1459 行全部变成
"非空幽灵候选"，任何 ``IS NOT NULL`` 统计都被误导。模型改为
``JSON(none_as_null=True)`` 后，``= None`` 必须落成 SQL NULL。
"""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base, StoreListing


@pytest.fixture
async def db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield maker
    await engine.dispose()


async def _make_listing(db_factory) -> int:
    async with db_factory() as session:
        listing = StoreListing(
            source="lenovo",
            store_item_id="L1",
            name="测试软件",
            normalized_name="测试软件",
            content_fingerprint="f" * 64,
        )
        session.add(listing)
        await session.commit()
        return listing.id


async def _ghost_null_rows(db_factory) -> int:
    """SQL 非空、但值是 JSON 'null' 字面量的行数（幽灵候选）。"""
    async with db_factory() as session:
        row = await session.execute(
            text(
                "SELECT COUNT(*) FROM store_listings "
                "WHERE pending_version_bump IS NOT NULL "
                "AND CAST(pending_version_bump AS TEXT) = 'null'"
            )
        )
        return int(row.scalar_one())


@pytest.mark.asyncio
async def test_none_assignment_stores_sql_null(db_factory) -> None:
    """回滚/消费路径的 ``= None`` 必须落 SQL NULL，不得留 jsonb 'null' 幽灵行。"""
    listing_id = await _make_listing(db_factory)
    async with db_factory() as session:
        listing = await session.get(StoreListing, listing_id)
        # 挂起候选（bump window 首次目击的落库形态）
        listing.pending_version_bump = {
            "candidate": "2.1.1.9",
            "old": "2.1.1.8",
            "first_seen_at": "2026-09-26T00:00:00+00:00",
        }
        await session.commit()
        # 二次确认 / 回滚 / 过期路径的清场形态
        listing.pending_version_bump = None
        await session.commit()

    assert await _ghost_null_rows(db_factory) == 0

    async with db_factory() as session:
        listing = await session.get(StoreListing, listing_id)
        assert listing.pending_version_bump is None


@pytest.mark.asyncio
async def test_column_declares_none_as_null() -> None:
    """列类型必须是 none_as_null=True：这是 '= None 落 SQL NULL' 的前提。"""
    column = StoreListing.__table__.c.pending_version_bump
    assert column.type.none_as_null is True
