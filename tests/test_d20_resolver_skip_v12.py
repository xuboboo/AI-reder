# D20/S6 回归：resolver 跳过本 pass 刚记录的候选（skip_candidate_id），
# 避免 record+resolve 在同一 pass 用同一份 detail 证据二次写观测、翻转状态。
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem
from app.models import Base, StoreListing, VersionChangeCandidate
from app.services.collector_runner import _resolve_tencent_candidate_on_rollback

NOW = datetime.now(timezone.utc)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _seed(session):
    listing = StoreListing(
        source="tencent", store_item_id="42", name="测试",
        normalized_name="测试", content_fingerprint="fp",
        version_claimed="5.6.2",
    )
    session.add(listing)
    await session.flush()
    keep = VersionChangeCandidate(
        source="tencent", listing_id=listing.id, software_id=None,
        old_version="5.3.8", candidate_version="7.2", status="pending",
        first_observed_at=NOW, last_observed_at=NOW,
    )
    other = VersionChangeCandidate(
        source="tencent", listing_id=listing.id, software_id=None,
        old_version="5.3.8", candidate_version="8.0", status="pending",
        first_observed_at=NOW, last_observed_at=NOW,
    )
    session.add(keep)
    session.add(other)
    await session.flush()
    return listing, keep, other


def _item(detail_version="5.6.2"):
    return CollectedItem(
        source="tencent", store_item_id="42", name="测试",
        version_claimed=detail_version,
        raw_metadata={"tencent_detail_observed": True, "tencent_detail_version": detail_version,
                      "tencent_list_version": "5.7"},
    )


async def test_resolver_skips_candidate_recorded_this_pass(session):
    listing, keep, other = await _seed(session)
    item = _item()

    await _resolve_tencent_candidate_on_rollback(
        session, listing, item, crawl_run_id="t", snapshot=None,
        skip_candidate_id=keep.id,
    )

    await session.refresh(keep)
    await session.refresh(other)
    # 刚记录的候选被跳过：状态保持 pending，无二次观测
    assert keep.status == "pending"
    # 其他版本的候选照常按证据收敛（detail==stored 5.6.2 < 8.0 → conflict）
    assert other.status == "conflict"


async def test_resolver_without_skip_still_resolves(session):
    listing, keep, other = await _seed(session)
    item = _item()

    await _resolve_tencent_candidate_on_rollback(
        session, listing, item, crawl_run_id="t", snapshot=None,
    )

    await session.refresh(keep)
    assert keep.status in {"rolled_back", "conflict"}
