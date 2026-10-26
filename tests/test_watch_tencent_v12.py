# watch 车道腾讯分支回归（v12，审计 D15）。
#
# 背景：collector_runner 的 watch 车道腾讯分支（:826-830 一带）引用了未定义的
# `response`（:817 解构名曾是 `_resp`），导致 recheck_watch_source("tencent")
# 每次成功抓取必抛 NameError 并被 except Exception 捕获计 failed——腾讯 watch
# 车道从未成功 upsert 过任何条目。修复：统一解构名为 response。
#
# 本文件钉死：
# ① 正例：watched tencent 软件复查成功（failed==0、checked≥1、listing 的
#    detail_verified_at 被盖戳、证据字段写入 raw_metadata）；
# ② fake response 携带 content/status_code/headers/url，确保腾讯分支的
#    证据赋值行被真实执行（变量名回退时本测试必红）。
# 手法仿 test_watch_lenovo_v11：fake collector + monkeypatch，离线内存库。
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import (
    Base,
    SourceHealthStatus,
    SourceState,
    StoreListing,
    WatchedItem,
)
from app.services import collector_runner
from app.services.collector_runner import recheck_watch_source

SOURCE = "tencent"


@pytest.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


def make_collector_type():
    """fake collector：fetch_detail_for_recheck 返回 (response, parsed) 契约，
    response 携带腾讯分支要读的全部证据属性。"""
    created: list = []

    class _FakeCollectorType:
        instances = created

        def __init__(self, settings=None, **kwargs):
            self.client = SimpleNamespace(aclose=self._aclose)
            self.closed = False
            self.calls = 0
            created.append(self)

        async def _aclose(self) -> None:
            self.closed = True

        async def fetch_detail_for_recheck(self, listing):
            self.calls += 1
            response = SimpleNamespace(
                status_code=200,
                content=b"<html>tencent detail</html>",
                headers={"content-type": "text/html; charset=utf-8"},
                url="https://pc.qq.com/detail/1/detail_1001.html",
            )
            parsed = SimpleNamespace(version_claimed=listing.version_claimed)
            return response, parsed

    return _FakeCollectorType


@pytest.fixture
def wire(db_factory, monkeypatch):
    def _wire(collector_type, **settings_kwargs) -> Settings:
        settings = Settings(_env_file=None, **settings_kwargs)
        monkeypatch.setattr(collector_runner, "settings", settings)
        monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {SOURCE: collector_type})
        monkeypatch.setattr(collector_runner, "SessionLocal", db_factory)
        return settings

    return _wire


async def seed_tencent_watch(db_factory, *, sid: str) -> None:
    async with db_factory() as session:
        listing = StoreListing(
            source=SOURCE,
            store_item_id=sid,
            name="腾讯测试软件",
            normalized_name="腾讯测试软件",
            content_fingerprint=f"fp-{sid}",
            version_claimed="1.0.0",
            detail_url=f"https://pc.qq.com/detail/1/detail_{sid}.html",
            detail_verified_at=None,
            raw_metadata={},
        )
        session.add(listing)
        await session.flush()
        session.add(SourceState(source=SOURCE))
        session.add(
            WatchedItem(source=SOURCE, store_item_id=sid, name=listing.name, listing_id=listing.id)
        )
        await session.commit()


async def test_tencent_watch_upserts_without_name_error(wire, db_factory) -> None:
    """D15 回归：腾讯 watch 车道成功复查不再抛 NameError。

    修复前：:826-830 引用未定义的 response → NameError → except Exception →
    stats["failed"]==1 且 listing 永不更新。修复后必须 failed==0 且
    detail_verified_at 被盖戳（upsert 真实发生）。"""
    collector_type = make_collector_type()
    settings = wire(collector_type)
    await seed_tencent_watch(db_factory, sid="1001")

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats.get("failed", 0) == 0
    assert stats.get("checked", 0) >= 1
    assert collector_type.instances[0].calls == 1
    assert collector_type.instances[0].closed is True
    async with db_factory() as session:
        listing = await session.scalar(
            select(StoreListing).where(
                StoreListing.source == SOURCE, StoreListing.store_item_id == "1001"
            )
        )
        assert listing is not None
        # upsert 真实发生：verified pass 盖轮转戳（修复前该行永远不变）
        assert listing.detail_verified_at is not None
        assert (listing.raw_metadata or {}).get("detail_verified") is True
        assert (listing.raw_metadata or {}).get("tencent_detail_observed") is True


async def test_tencent_watch_still_gated_by_cooldown(wire, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    async with db_factory() as session:
        session.add(SourceState(source=SOURCE, health_status=SourceHealthStatus.COOLDOWN))
        await session.commit()

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["skipped"] == -4
    assert collector_type.instances[0].calls == 0


async def test_unlinked_stale_hot_item_is_repaired_and_checked(wire, db_factory, monkeypatch):
    collector_type = make_collector_type()
    settings = wire(collector_type)
    await seed_tencent_watch(db_factory, sid="1001")
    async with db_factory() as session:
        watch = await session.scalar(select(WatchedItem))
        watch.listing_id = None
        await session.commit()
    monkeypatch.setattr(collector_runner, "_load_auto_hot_sids", lambda: {"1001"})
    stats = await recheck_watch_source(SOURCE, settings)
    assert stats["checked"] == 1
    async with db_factory() as session:
        watch = await session.scalar(select(WatchedItem))
        assert watch.listing_id is not None and watch.last_checked_at is not None
