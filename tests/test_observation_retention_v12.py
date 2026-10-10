# 版本观测表保留策略回归（v12，审计 V3）。
# maintenance.prune_version_observations 删除超过保留期（默认 90 天）的
# 腾讯版本观测行；新行不受影响。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base, SoftwareEntity, StoreListing, TencentVersionObservation
from app.workers.maintenance import prune_version_observations


@pytest.fixture()
async def db_factory():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def test_prune_deletes_only_expired_observations(db_factory, monkeypatch):
    monkeypatch.setattr("app.workers.maintenance.SessionLocal", db_factory)
    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr("app.workers.maintenance.get_settings", lambda: settings)

    now = datetime.now(timezone.utc)
    async with db_factory() as session:
        software = SoftwareEntity(canonical_name="留存测试", normalized_name="留存测试")
        session.add(software)
        await session.flush()
        listing = StoreListing(
            source="tencent",
            store_item_id="42",
            name="留存测试",
            normalized_name="留存测试",
            software_id=software.id,
            content_fingerprint="fp-42",
        )
        session.add(listing)
        await session.flush()
        session.add(TencentVersionObservation(
            source="tencent", listing_id=listing.id, software_id=software.id,
            channel="list", observed_version="1.0",
            observed_at=now - timedelta(days=200),
        ))
        session.add(TencentVersionObservation(
            source="tencent", listing_id=listing.id, software_id=software.id,
            channel="list", observed_version="2.0",
            observed_at=now,
        ))
        await session.commit()

    pruned = await prune_version_observations()

    assert pruned == 1
    async with db_factory() as session:
        rows = (await session.scalars(select(TencentVersionObservation))).all()
        assert len(rows) == 1
        assert rows[0].observed_version == "2.0"
