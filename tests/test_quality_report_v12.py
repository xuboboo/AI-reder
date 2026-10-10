# 播报质量日报回归（v12，审计整改后续）。
#
# _compute_quality_stats 指标口径钉死：
#   announced=4 / dead_at_announce=1（播报时已死）/ dead_now=2（当前已死）/
#   duplicate_extra=1（同名 2 条多 1 条）/ version_events=1 /
#   latency 中位 5h 最大 8h / crawls_ok=1 crawl_item_errors=3 /
#   conflict=1 pending=1 / silenced=1
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
    CrawlRun,
    CrawlStatus,
    DiscoveryEvent,
    EventType,
    SoftwareEntity,
    StoreListing,
    VersionChangeCandidate,
)
from app.workers.maintenance import _compute_quality_stats

NOW = datetime.now(timezone.utc)
END = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
START = END - timedelta(days=1)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _listing(session, sid: str, name: str, *, dead: bool = False,
                   silenced: bool = False, first_seen: datetime | None = None) -> StoreListing:
    meta: dict = {}
    url = None if dead else "https://pc.qq.com/detail/1/detail_" + sid + ".html"
    if dead:
        meta["tencent_dead_detail"] = (NOW - timedelta(hours=1)).isoformat()
    if silenced:
        meta["first_seen_dead_silenced_at"] = NOW.isoformat()
    ent = SoftwareEntity(canonical_name=name, normalized_name=name)
    session.add(ent)
    await session.flush()
    listing = StoreListing(
        source="tencent", store_item_id=sid, name=name, normalized_name=name,
        software_id=ent.id, content_fingerprint="fp-" + sid, version_claimed="1.0",
        detail_url=url, raw_metadata=meta,
        first_seen_at=first_seen or START,  # 出生在窗口起点（默认"现在"会算出负时延）
        last_seen_at=NOW,
    )
    session.add(listing)
    await session.flush()
    return listing


async def _first_seen(session, listing, at: datetime) -> None:
    session.add(DiscoveryEvent(
        listing_id=listing.id, event_type=EventType.STORE_FIRST_SEEN,
        new_version=listing.version_claimed, changed_fields=["version_claimed"],
        created_at=at,
    ))
    await session.flush()


async def test_quality_stats_metrics(session):
    a = await _listing(session, "A1", "产品甲")
    b = await _listing(session, "A2", "产品甲")   # 同名：重复播报样本
    c = await _listing(session, "B1", "产品乙", dead=True)
    d = await _listing(session, "C1", "产品丙", dead=True, silenced=True)

    t = lambda h: START + timedelta(hours=h)
    await _first_seen(session, a, t(6))   # 时延 6h
    await _first_seen(session, b, t(8))   # 时延 8h（同名重复）
    await _first_seen(session, c, t(4))   # 死链：播报时页面已死（死戳 t(3)）
    c.raw_metadata = {**c.raw_metadata, "tencent_dead_detail": t(3).isoformat()}
    await session.flush()
    d.first_seen_at = t(19)               # 播报后才死（时延 1h）
    await session.flush()
    await _first_seen(session, d, t(20))

    session.add(DiscoveryEvent(
        listing_id=a.id, event_type=EventType.STORE_VERSION_CHANGED,
        old_version="1.0", new_version="2.0", changed_fields=["version_claimed"],
        created_at=t(9),
    ))
    session.add(CrawlRun(source="tencent", status=CrawlStatus.SUCCEEDED,
                         started_at=t(1), finished_at=t(2), fetched_count=10,
                         error_count=3))
    session.add(VersionChangeCandidate(
        source="tencent", listing_id=a.id, software_id=None,
        old_version="1.0", candidate_version="2.0", status="conflict",
        first_observed_at=t(3), last_observed_at=t(4),
    ))
    session.add(VersionChangeCandidate(
        source="tencent", listing_id=a.id, software_id=None,
        old_version="1.0", candidate_version="2.1", status="pending",
        first_observed_at=t(3), last_observed_at=t(4),
    ))
    await session.flush()

    stats = await _compute_quality_stats(session, START, END)

    assert stats["announced"] == 4
    assert stats["dead_at_announce"] == 1      # C：死戳早于播报
    assert stats["dead_now"] == 2              # C + D 当前均已死
    assert stats["duplicate_extra"] == 1       # 产品甲 2 条 → 多 1
    assert stats["version_events"] == 1
    # 时延集合：甲 6h、乙 8h、丙 4h、丁 1h → 中位 (4+6)/2 = 5.0、最大 8.0
    assert stats["latency_median_h"] == 5.0
    assert stats["latency_max_h"] == 8.0
    assert stats["crawls_ok"] == 1
    assert stats["crawl_item_errors"] == 3
    assert stats["conflict"] == 1
    assert stats["pending"] == 1
    assert stats["silenced"] == 1
