"""Historical same-version facts: preview, audit, idempotency and rollback."""
from copy import deepcopy

import pytest
from sqlalchemy import func,select

from app.models import AuditLog,DiscoveryEvent,EventType,StoreListing
import app.yingyongbao_event_repair as repair
from app.services.yingyongbao_daily import import_daily_workbook
from tests.test_yingyongbao_daily import record,seed,workbook


async def legacy(session):
    await seed(session)
    batch,_=await import_daily_workbook(session,workbook([record(version='1.0',baseline='1.0')]),'legacy.xlsx')
    event=await session.scalar(select(DiscoveryEvent))
    event.event_type=EventType.STORE_VERSION_CHANGED
    event.old_version=' Ｖ１.０ '
    event.changed_fields=['manual_daily_import','version_claimed']
    await session.commit()
    return batch,event


async def test_repair_preview_apply_isolation_and_idempotency(db_session):
    batch,event=await legacy(db_session)
    original=(event.id,event.created_at,event.old_version,event.new_version,event.manual_import_id)
    summary=deepcopy(batch.summary)
    # An automatic YYB event and another source must never be reclassified.
    listing=await db_session.scalar(select(StoreListing))
    automatic=DiscoveryEvent(listing_id=listing.id,event_type=EventType.STORE_VERSION_CHANGED,
        old_version='1.0',new_version='1.0',changed_fields=['version_claimed'])
    pc=StoreListing(source='tencent',store_item_id='audit-pc',name='PC',normalized_name='pc',content_fingerprint='audit')
    db_session.add(pc); await db_session.flush()
    other=DiscoveryEvent(listing_id=pc.id,event_type=EventType.STORE_VERSION_CHANGED,
        old_version='1.0',new_version='1.0',changed_fields=['version_claimed'])
    db_session.add_all([automatic,other]); await db_session.commit()
    preview=await repair.repair_manual_events(db_session)
    assert preview['candidates']==1 and preview['changed']==0
    assert event.event_type==EventType.STORE_VERSION_CHANGED and batch.summary==summary
    assert await db_session.scalar(select(func.count()).select_from(AuditLog))==0
    applied=await repair.repair_manual_events(db_session,apply=True,import_id=batch.id)
    await db_session.commit()
    assert applied['changed']==1 and event.event_type==EventType.STORE_METADATA_CHANGED
    assert (event.id,event.created_at,event.old_version,event.new_version,event.manual_import_id)==original
    assert event.changed_fields==['manual_daily_import','upstream_updated_on']
    assert batch.summary['events_created']==summary['events_created']==1
    assert batch.summary['version_events_created']==0 and batch.summary['metadata_events_created']==1
    assert automatic.event_type==other.event_type==EventType.STORE_VERSION_CHANGED
    audit=await db_session.scalar(select(AuditLog))
    assert audit.resource_id==event.id and audit.metadata_json['old_event_type']=='store_version_changed'
    assert (await repair.repair_manual_events(db_session,apply=True))['changed']==0
    assert await db_session.scalar(select(func.count()).select_from(AuditLog))==1


async def test_repair_audit_failure_rolls_back_event_and_summary(db_session,monkeypatch):
    batch,event=await legacy(db_session)
    event_id=event.id
    original=deepcopy(batch.summary)
    async def fail(*args,**kwargs):
        raise RuntimeError('injected audit failure')
    monkeypatch.setattr(repair,'write_audit',fail)
    with pytest.raises(RuntimeError,match='injected audit failure'):
        await repair.repair_manual_events(db_session,apply=True)
    await db_session.rollback()
    saved=await db_session.get(DiscoveryEvent,event_id)
    assert saved.event_type==EventType.STORE_VERSION_CHANGED
    await db_session.refresh(batch)
    assert batch.summary==original
    assert await db_session.scalar(select(func.count()).select_from(AuditLog))==0


async def test_repair_refuses_unreconciled_history(db_session):
    batch,event=await legacy(db_session)
    batch.summary={**batch.summary,'events_created':2}
    await db_session.commit()
    with pytest.raises(ValueError,match='do not reconcile'):
        await repair.repair_manual_events(db_session,apply=True)
    assert event.event_type==EventType.STORE_VERSION_CHANGED
    assert await db_session.scalar(select(func.count()).select_from(AuditLog))==0
