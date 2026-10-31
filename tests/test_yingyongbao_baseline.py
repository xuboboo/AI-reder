import pytest


from sqlalchemy import select
from app.collectors.base import CollectedItem
from app.models import StoreListing, DiscoveryEvent
from app.services import collector_runner as runner
from app.services.yingyongbao_baseline import import_baselines


@pytest.mark.asyncio
async def test_import_is_silent_preserves_observed_versions_and_compares_manual_baseline(db_session, monkeypatch):
    mapping=[{"huajun_id":"1","huajun_name":"app","page_type":"安卓"}]
    def item(sid, version=None):
        return CollectedItem(source="yingyongbao",store_item_id=sid,name=sid,version_claimed=version,
            raw_metadata={"detail_verified":bool(version),"huajun_mappings":mapping})
    for sid in ["com.example.a","com.example.b","com.example.c"]:
        await runner._upsert_item(db_session,item(sid,"9.0.0" if sid.endswith("b") else None),notify=False)
    apps=[{"store_item_id":sid,"huajun_mappings":mapping} for sid in ["com.example.a","com.example.b","com.example.c"]]
    result=await import_baselines(db_session,apps,{"com.example.a":"1.0.0","com.example.b":"1.0.0"},"test-digest")
    assert result["inserted_baselines"]==1
    assert result["protected_existing"]==1
    row=await db_session.scalar(select(StoreListing).where(StoreListing.store_item_id=="com.example.a"))
    await db_session.refresh(row)
    assert row.detail_verified_at is None
    assert row.raw_metadata["manual_version_baseline"]["observed_at"] is None
    assert not list((await db_session.scalars(select(DiscoveryEvent))).all())
    async def no_notify(*args,**kwargs):return 0
    monkeypatch.setattr(runner,"enqueue_event_notifications",no_notify)
    await runner._upsert_item(db_session,item("com.example.a","2.0.0"),notify=True)
    await runner._upsert_item(db_session,item("com.example.a","2.0.0"),notify=True)
    events=list((await db_session.scalars(select(DiscoveryEvent))).all())
    assert len(events)==1
    assert events[0].old_version=="1.0.0"
    assert events[0].new_version=="2.0.0"


@pytest.fixture(autouse=True)
def enable_legacy_automatic_unit_paths(monkeypatch):
    """Exercise the dormant automatic algorithm explicitly; production defaults to manual only."""
    from app.services import collector_runner
    monkeypatch.setattr(collector_runner, "settings", collector_runner.settings.model_copy(
        update={"yingyongbao_manual_import_only": False}))
