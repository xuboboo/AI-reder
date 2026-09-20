# first_seen_window_deferred（v11）：48h init-tail 盲窗的可选软化，开关语义。
# 默认关闭：窗口内出生的行维持"永久静默"（锁定 ece8639 的防洪水取舍）；
# 打开后：窗口内出生的行盖 first_seen_window_deferred 标记，墙钟越过
# anchor+48h 后的第一个 detail-verified pass 补发 STORE_FIRST_SEEN
# （仍受 already-announced 与 flood cap 门控；hold 期间标记保留）。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.collector_runner as runner
from app.collectors.base import CollectedItem
from app.config import Settings
from app.models import Base, DiscoveryEvent, EventType, SourceState, StoreListing
from app.services.collector_runner import _upsert_item

T0 = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)
URL = "https://baoku.360.cn/soft/1/{sid}"


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _coarse(version: str, sid: str = "2000001234") -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id=sid,
        name="演示软件" if sid == "2000001234" else "其他软件",
        version_claimed=version,
        category="1",
        detail_url=URL.format(sid=sid),
    )


def _verified(version: str, sid: str = "2000001234") -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id=sid,
        name="演示软件" if sid == "2000001234" else "其他软件",
        version_claimed=version,
        category="1",
        detail_url=URL.format(sid=sid),
        raw_metadata={"detail_verified": True},
    )


async def _seed_baseline(session, at: datetime) -> None:
    # 行在 at+1h 出生：落在 (at, at+48h] 盲窗内。
    session.add(SourceState(source="qihoo360", baseline_completed_at=at))
    await session.flush()


async def _listing(session, sid: str = "2000001234") -> StoreListing:
    return await session.scalar(select(StoreListing).where(StoreListing.store_item_id == sid))


async def _first_seen_count(session, listing) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(DiscoveryEvent)
                .where(
                    DiscoveryEvent.listing_id == listing.id,
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                )
            )
        ).scalar()
        or 0
    )


async def _pin_event_created_at(session, listing, at: datetime) -> None:
    # DiscoveryEvent.created_at 的列默认值用的是未打桩的时钟；flood cap 的
    # 滚动窗按 patched utcnow 计龄，这里把种子事件钉到指定时刻。
    event = await session.scalar(select(DiscoveryEvent).where(DiscoveryEvent.listing_id == listing.id))
    await session.execute(update(DiscoveryEvent).where(DiscoveryEvent.id == event.id).values(created_at=at))
    await session.flush()


@pytest.mark.asyncio
async def test_default_off_keeps_permanent_silence(session, monkeypatch):
    """开关默认关闭：窗内出生的行在首个 verified pass 被判为初始化尾巴、
    永久静默，墙钟过窗也不补发（锁定 ece8639 现状）。"""
    monkeypatch.setattr(runner, "settings", Settings(_env_file=None))
    monkeypatch.setattr(runner, "utcnow", lambda: T0)
    await _seed_baseline(session, T0 - timedelta(hours=1))
    outcome = await _upsert_item(session, _coarse("1.0.0"), notify=False)
    assert outcome.status == "new"

    # 窗内 verified pass：盖 announced 永久静默。
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    listing = await _listing(session)
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_window_deferred" not in (listing.raw_metadata or {})
    assert await _first_seen_count(session, listing) == 0

    # 墙钟过窗后同样不补发。
    monkeypatch.setattr(runner, "utcnow", lambda: T0 + timedelta(hours=49))
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    assert await _first_seen_count(session, listing) == 0


@pytest.mark.asyncio
async def test_switch_on_defers_in_window_birth(session, monkeypatch):
    """开关打开：窗内出生盖 deferred 标记而非 announced；窗口未闭合前
    verified pass 也不宣布。"""
    monkeypatch.setattr(
        runner, "settings", Settings(_env_file=None, first_seen_window_deferred=True)
    )
    monkeypatch.setattr(runner, "utcnow", lambda: T0)
    await _seed_baseline(session, T0 - timedelta(hours=1))
    outcome = await _upsert_item(session, _coarse("1.0.0"), notify=False)
    assert outcome.status == "new"
    listing = await _listing(session)
    assert listing.raw_metadata.get("first_seen_window_deferred") is True
    assert "first_seen_announced" not in (listing.raw_metadata or {})
    assert await _first_seen_count(session, listing) == 0

    # 窗口未闭合（utcnow 仍在 anchor+48h 内）：verified pass 只等待。
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    assert await _first_seen_count(session, listing) == 0
    refreshed = await _listing(session)
    assert refreshed.raw_metadata.get("first_seen_window_deferred") is True


@pytest.mark.asyncio
async def test_switch_on_announces_after_window_closes(session, monkeypatch):
    """墙钟越过 anchor+48h 后的第一个 detail-verified pass 恰好补发一次。"""
    monkeypatch.setattr(
        runner, "settings", Settings(_env_file=None, first_seen_window_deferred=True)
    )
    monkeypatch.setattr(runner, "utcnow", lambda: T0)
    await _seed_baseline(session, T0 - timedelta(hours=1))
    await _upsert_item(session, _coarse("1.0.0"), notify=False)

    monkeypatch.setattr(runner, "utcnow", lambda: T0 + timedelta(hours=49))
    outcome = await _upsert_item(session, _verified("1.0.0"), notify=True)
    assert outcome.status == "new"
    listing = await _listing(session)
    assert await _first_seen_count(session, listing) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_window_deferred" not in (listing.raw_metadata or {})

    # 幂等：再次 verified 观察不得重复宣布。
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    assert await _first_seen_count(session, listing) == 1


@pytest.mark.asyncio
async def test_switch_on_cap_hold_keeps_flag_then_announces(session, monkeypatch):
    """补发撞上 flood cap：hold 且 deferred 标记保留；预算释放后下一个
    verified pass 完成 announcements。"""
    monkeypatch.setattr(
        runner,
        "settings",
        Settings(_env_file=None, first_seen_window_deferred=True, first_seen_announce_window_cap=1),
    )
    monkeypatch.setattr(runner, "utcnow", lambda: T0)
    await _seed_baseline(session, T0 - timedelta(hours=1))
    await _upsert_item(session, _coarse("1.0.0"), notify=False)

    # 窗外出生的同行立即宣布，消耗 cap=1；把该事件钉在 T0+49h。
    monkeypatch.setattr(runner, "utcnow", lambda: T0 + timedelta(hours=49))
    outcome = await _upsert_item(session, _verified("2.0.0", sid="other-1"), notify=True)
    assert outcome.status == "new"
    other = await _listing(session, sid="other-1")
    await _pin_event_created_at(session, other, T0 + timedelta(hours=49))

    # 主角的补发请求被 cap 压住：hold，且 deferred 标记不丢。
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    listing = await _listing(session)
    assert await _first_seen_count(session, listing) == 0
    assert listing.raw_metadata.get("first_seen_hold") is True
    assert listing.raw_metadata.get("first_seen_window_deferred") is True

    # 滚动窗（6h）滑过种子事件 → 预算释放 → 补发成功。
    monkeypatch.setattr(runner, "utcnow", lambda: T0 + timedelta(hours=56))
    await _upsert_item(session, _verified("1.0.0"), notify=True)
    listing = await _listing(session)
    assert await _first_seen_count(session, listing) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_window_deferred" not in (listing.raw_metadata or {})
