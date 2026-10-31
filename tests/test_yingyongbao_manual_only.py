"""Manual-only policy blocks automatic work, including queued observations."""
import pytest
from sqlalchemy import select

from app.collectors.base import CollectedItem, CollectorError
from app.collectors.yingyongbao import YingyongbaoCollector
from app.config import Settings
from app.models import SourceState, StoreListing
from app.services import collector_runner, source_health
from app.services.yingyongbao_daily import import_daily_workbook
from test_yingyongbao_daily import record, seed, workbook


@pytest.mark.asyncio
async def test_import_survives_queued_old_and_new_automatic_observations(db_session, monkeypatch):
    monkeypatch.setattr(collector_runner, "settings", Settings(_env_file=None))
    await seed(db_session)
    batch, _ = await import_daily_workbook(db_session, workbook([record(version="3.0")]), "daily.xlsx")
    await db_session.commit()
    listing = await db_session.scalar(select(StoreListing))
    metadata = dict(listing.raw_metadata)
    for version in ("2.0", "4.0"):
        outcome = await collector_runner._upsert_item(db_session, CollectedItem(
            source="yingyongbao", store_item_id=listing.store_item_id, name="old cache",
            version_claimed=version, raw_metadata={"detail_verified": True}), notify=True)
        assert outcome.status == "unchanged"
    await db_session.commit()
    await db_session.refresh(listing)
    assert listing.version_claimed == "3.0"
    assert listing.raw_metadata == metadata
    assert batch.summary["events_created"] == 1


@pytest.mark.asyncio
async def test_manual_override_cannot_bypass_pause(db_session):
    await seed(db_session)
    state = await db_session.get(SourceState, "yingyongbao")
    state.manually_overridden = True
    _, permit = await source_health.prepare_source_run(db_session, "yingyongbao",
        settings=Settings(_env_file=None, yingyongbao_enabled=True))
    assert not permit.allowed
    assert permit.reason == "manual import only"


@pytest.mark.asyncio
async def test_http_and_full_collection_are_blocked_before_network():
    collector = object.__new__(YingyongbaoCollector)
    collector.settings = Settings(_env_file=None)
    with pytest.raises(CollectorError, match="manual import only"):
        await collector._request("GET", "https://sj.qq.com/appdetail/com.example.app")
    assert [item async for item in collector.collect_iter()] == []


@pytest.mark.asyncio
async def test_manual_health_probe_is_blocked_without_database(monkeypatch):
    monkeypatch.setattr(source_health, "get_settings", lambda: Settings(_env_file=None))
    result = await source_health.run_source_probe("yingyongbao", manual=True)
    assert not result.success
    assert result.error == "manual import only"
