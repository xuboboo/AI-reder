import pytest


from sqlalchemy import select
from app.collectors.base import CollectedItem
from app.models import DiscoveryEvent, StoreListing
from app.services import collector_runner as runner


def item(version=None, name="app"):
    return CollectedItem(source="yingyongbao", store_item_id="com.example.app", name=name,
        detail_url="https://sj.qq.com/appdetail/com.example.app", version_claimed=version,
        raw_metadata={"detail_verified": bool(version), "monitor_mode": "version_only",
          "huajun_mappings": [{"huajun_id":"123", "huajun_name":"app", "page_type":"安卓"}]})


@pytest.mark.asyncio
async def test_only_confirmed_version_upgrade_creates_event(db_session, monkeypatch):
    async def no_notify(*args, **kwargs):
        return 0
    monkeypatch.setattr(runner, "enqueue_event_notifications", no_notify)
    await runner._upsert_item(db_session, item(), notify=True)
    await runner._upsert_item(db_session, item("1.0.0"), notify=True)
    await runner._upsert_item(db_session, item("1.0.0", "renamed"), notify=True)
    assert list((await db_session.scalars(select(DiscoveryEvent))).all()) == []
    await runner._upsert_item(db_session, item("2.0.0", "renamed"), notify=True)
    await runner._upsert_item(db_session, item("2.0.0", "renamed"), notify=True)
    events = list((await db_session.scalars(select(DiscoveryEvent))).all())
    assert len(events) == 1
    assert events[0].event_type.value == "store_version_changed"
    assert events[0].old_version == "1.0.0"
    assert events[0].new_version == "2.0.0"
    row = await db_session.scalar(select(StoreListing))
    assert row.huajun_mappings[0]["huajun_id"] == "123"


@pytest.fixture(autouse=True)
def enable_legacy_automatic_unit_paths(monkeypatch):
    """Exercise the dormant automatic algorithm explicitly; production defaults to manual only."""
    from app.services import collector_runner
    monkeypatch.setattr(collector_runner, "settings", collector_runner.settings.model_copy(
        update={"yingyongbao_manual_import_only": False}))
