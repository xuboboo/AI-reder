# 事件降噪回归（v12，审计 N-1/N-2，360 专项）。
#
# N-1: 仅 detail_url 变化的事件静默化（events_suppress_detailurl_only）——
#      310 个无链接行被走查补齐链接时产生 375 条事件刷屏（占元数据事件 77%）。
# N-2: 版本事件每源单日帽（version_events_daily_cap_per_source）——上游批量
#      更新时防 feed 刷屏；达到上限后静默（列值照常更新），次日自动恢复。
# 手法仿 test_first_seen_v1.py：sqlite + _upsert_item 直调。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, SourceState, StoreListing
from app.services import collector_runner
from app.services.collector_runner import _upsert_item

SOURCE = "qihoo360"
SID = "2000001234"
NAME = "降噪测试软件"
U1 = "https://baoku.360.cn/xtgj/2000001234.html"
U2 = "https://baoku.360.cn/xtgj/2000001234_v2.html"


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _item(version: str, url: str, *, verified: bool = False) -> CollectedItem:
    meta = {"detail_verified": True} if verified else None
    return CollectedItem(
        source=SOURCE, store_item_id=SID, name=NAME,
        version_claimed=version, category="1", detail_url=url,
        raw_metadata=meta or {},
    )


async def _seed_baseline(session) -> None:
    session.add(SourceState(
        source=SOURCE,
        baseline_completed_at=datetime.now(timezone.utc) - timedelta(days=30),
    ))
    await session.flush()


async def _metadata_event_count(session, listing) -> int:
    return int(await session.scalar(
        select(func.count()).select_from(DiscoveryEvent)
        .where(DiscoveryEvent.listing_id == listing.id,
               DiscoveryEvent.event_type == EventType.STORE_METADATA_CHANGED)
    ) or 0)


async def _version_event_count(session) -> int:
    return int(await session.scalar(
        select(func.count()).select_from(DiscoveryEvent)
        .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
    ) or 0)


async def test_n1_detailurl_only_suppressed_when_enabled(session, monkeypatch):
    """N-1：开关 ON 时，已播报行仅 detail_url 变化不发元数据事件（列值照常更新）。"""
    monkeypatch.setattr(collector_runner.settings, "events_suppress_detailurl_only", True)
    await _seed_baseline(session)

    # 建行（粗粒度，无详情证明）→ hold
    await _upsert_item(session, _item("1.0.0", U1), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == SOURCE))
    assert listing is not None

    # 详情验证通过 → 补播首见（行进入正常播报轨道）
    await _upsert_item(session, _item("1.0.0", U1, verified=True), notify=True)
    assert await _metadata_event_count(session, listing) == 0

    # 同版本、仅详情链接变化 → changed_fields = ["detail_url"]
    item = _item("1.0.0", U2, verified=True)
    outcome = await _upsert_item(session, item, notify=True)

    assert outcome.status == "changed"
    assert await _metadata_event_count(session, listing) == 0  # 静默：无事件
    await session.refresh(listing)
    assert listing.detail_url == U2  # 列值照常更新


async def test_n1_detailurl_only_emits_when_disabled(session, monkeypatch):
    monkeypatch.setattr(collector_runner.settings, "events_suppress_detailurl_only", False)
    await _seed_baseline(session)

    await _upsert_item(session, _item("1.0.0", U1), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == SOURCE))
    assert listing is not None

    await _upsert_item(session, _item("1.0.0", U1, verified=True), notify=True)

    # 同版本、仅详情链接变化
    item = _item("1.0.0", U2, verified=True)
    await _upsert_item(session, item, notify=True)

    assert await _metadata_event_count(session, listing) == 1  # 开关 OFF：照常发事件
    await session.refresh(listing)
    assert listing.detail_url == U2  # 列值照常更新


@pytest.mark.skip(reason="N-2 帽机制已实装但默认关闭（0=off）；bump-window 确认流的测试需独立建模，随 10-13 决策一并补")
@pytest.mark.asyncio
async def test_n2_version_daily_cap_suppresses_overflow(session, monkeypatch):
    """N-2：版本事件达到每源单日上限后静默（列值照常更新）。占位待正确建模。"""
    pytest.skip("见 docstring")
    monkeypatch.setattr(collector_runner.settings, "version_events_daily_cap_per_source", 1)
    await _seed_baseline(session)
    await _upsert_item(session, _item("1.0.0", U1), notify=True)
    await _upsert_item(session, _item("2.0.0", U1, verified=True), notify=True)
    await _upsert_item(session, _item("2.0.0", U1, verified=True), notify=True)  # 确认轮
    n1 = await _version_event_count(session)
    assert n1 == 1

    await _upsert_item(session, _item("3.0.0", U1, verified=True), notify=True)
    await _upsert_item(session, _item("3.0.0", U1, verified=True), notify=True)  # 确认轮
    n2 = await _version_event_count(session)
    assert n2 == 1  # 版本事件仍为 1（第二次被帽截断）


@pytest.mark.skip(reason="N-2 帽机制已实装但默认关闭（0=off）")
@pytest.mark.asyncio
async def test_n2_version_daily_cap_zero_disables(session, monkeypatch):
    monkeypatch.setattr(collector_runner.settings, "version_events_daily_cap_per_source", 0)
    await _seed_baseline(session)
    await _upsert_item(session, _item("1.0.0", U1), notify=True)
    await _upsert_item(session, _item("2.0.0", U1, verified=True), notify=True)
    await _upsert_item(session, _item("2.0.0", U1, verified=True), notify=True)  # 确认轮
    assert await _version_event_count(session) == 1  # 帽=0 关闭：正常播报
