"""Second/third audit: interrupted writes, source handoff and cursor boundaries."""
import asyncio

import pytest
from sqlalchemy import select,func

from test_yingyongbao_discoveries import feature,content  # noqa: F401
from test_open_api_v1 import harness,client,auth_header  # noqa: F401
from test_yingyongbao_daily import record,workbook
from app.models import StoreListing, DiscoveryEvent, EventType, YingyongbaoImport, YingyongbaoDiscovery
from app.services.yingyongbao_daily import import_daily_workbook
from app.services.yingyongbao_discoveries import parse_discovery_workbook, import_discovery_workbook


async def test_discovery_then_automatic_upgrade_preserves_provenance_and_no_second_discovery(db_session,monkeypatch):
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(content()),'new.xlsx')
    await db_session.commit()
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    async def no_notify(*args,**kwargs):return 0
    monkeypatch.setattr(runner,'enqueue_event_notifications',no_notify)
    item=CollectedItem(source='yingyongbao',store_item_id='com.audit.new',name='新软件',version_claimed='3.0',
        raw_metadata={'detail_verified':True,'manual_discovery':{'import_id':'stale'},
                      'first_seen_announced':False,'manual_daily_version_baseline':{'version':'999'}})
    await runner._upsert_item(db_session,item,notify=True)
    await runner._upsert_item(db_session,item,notify=True)
    listing=await db_session.scalar(select(StoreListing))
    events=(await db_session.scalars(select(DiscoveryEvent))).all()
    assert sum(e.event_type==EventType.STORE_FIRST_SEEN for e in events)==1
    assert sum(e.event_type==EventType.STORE_VERSION_CHANGED for e in events)==1
    assert listing.raw_metadata['manual_discovery']['import_id']==batch.id
    assert listing.raw_metadata['manual_daily_version_baseline']['version']=='2.0'


async def test_equivalent_catalog_version_gains_manual_proof_without_losing_precision(db_session):
    listing=StoreListing(source='yingyongbao',store_item_id='com.audit.new',name='New',normalized_name='new',
        version_claimed='2.0.0',content_fingerprint='seed',raw_metadata={})
    db_session.add(listing);await db_session.commit()
    await import_discovery_workbook(db_session,parse_discovery_workbook(content()),'new.xlsx')
    await db_session.commit()
    assert listing.version_claimed=='2.0.0'
    assert listing.raw_metadata['manual_daily_version_baseline']['version']=='2.0'


async def test_discovery_status_reports_manual_import_time_and_actual_new_count(db_session):
    from app.services.discovery_status import discovery_status
    from app.config import Settings
    await import_discovery_workbook(db_session,parse_discovery_workbook(content()),'new.xlsx')
    await db_session.commit()
    data=await discovery_status(db_session,Settings(_env_file=None))
    row=next(r for r in data['sources'] if r['source']=='yingyongbao')
    assert row['manual_discoveries'] is True and row['last_discovery_import_at'] is not None and row['new_24h']==1


@pytest.mark.parametrize('cancel',[False,True])
async def test_cancel_or_failure_after_new_events_leaves_no_partial_import(feature,harness,client,monkeypatch,cancel):
    import app.yingyongbao_discovery_api as api
    original=api.import_discovery_workbook;reached=asyncio.Event()
    async def injected(*args,**kwargs):
        await original(*args,**kwargs);reached.set()
        if cancel:await asyncio.Event().wait()
        raise RuntimeError('injected before commit')
    monkeypatch.setattr(api,'import_discovery_workbook',injected)
    pending=asyncio.create_task(client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content())},headers=feature))
    if cancel:
        await asyncio.wait_for(reached.wait(),timeout=10);pending.cancel()
        with pytest.raises(asyncio.CancelledError):await pending
    else:
        with pytest.raises(RuntimeError,match='before commit'):await pending
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==0
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await session.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source=='yingyongbao'))==0


async def test_version_and_discovery_cursors_and_ids_are_not_interchangeable(feature,harness,client):
    async with harness.maker() as session:
        daily,_=await import_daily_workbook(session,workbook([record()]),'daily.xlsx')
        await session.commit();daily_id=daily.id
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content())},headers=feature)
    discovery_id=response.json()['snapshot']['id']
    assert (await client.get('/api/v1/open/yingyongbao/discoveries',params={'import_id':daily_id},headers=feature)).status_code==404
    assert (await client.get('/api/v1/open/yingyongbao',params={'import_id':discovery_id},headers=feature)).status_code==404
    assert (await client.get('/api/v1/open/yingyongbao',params={'cursor':'yyb:'+discovery_id},headers=feature)).status_code==400
    daily=(await client.get('/api/v1/open/yingyongbao',headers=feature)).json()
    assert daily['snapshot']['id']==daily_id and daily['total']==1


@pytest.mark.parametrize('day',['0001-01-01','9999-12-31'])
async def test_extreme_discovery_dates_are_not_server_errors(feature,client,day):
    response=await client.get('/api/v1/open/yingyongbao/discoveries',params={'check_date':day},headers=feature)
    assert response.status_code==200


async def test_empty_skipped_batch_does_not_end_replay_before_later_imports(feature,client):
    for data in [content(),content(salt='repeated application'),content([('com.audit.next','Next')],salt='third')]:
        response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',data)},headers=feature)
        assert response.status_code==200,response.text
    first=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':'start'},headers=feature)).json()
    assert first['has_more'] and first['total']==1
    skipped=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':first['next_cursor']},headers=feature)).json()
    assert skipped['total']==0 and not skipped['items'] and skipped['has_more']
    last=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':skipped['next_cursor']},headers=feature)).json()
    assert last['total']==1 and not last['has_more'] and last['items'][0]['package_name']=='com.audit.next'


async def test_empty_initial_sync_keeps_start_checkpoint_for_all_future_imports(feature,client):
    url='/api/v1/open/yingyongbao/discoveries'
    empty=(await client.get(url,params={'cursor':'start'},headers=feature)).json()
    assert empty['resume_cursor']=='start' and not empty['items'] and not empty['has_more']
    for data in [content(),content([('com.audit.later','Later')])]:
        r=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',data)},headers=feature)
        assert r.status_code==200
    page=(await client.get(url,params={'cursor':empty['resume_cursor']},headers=feature)).json()
    assert page['items'][0]['package_name']=='com.audit.new' and page['has_more']


async def test_archived_discovery_integrity_and_duplicate_can_repair_interrupted_archive(feature,harness,client):
    data=content();r=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',data)},headers=feature)
    snapshot=r.json()['snapshot'];path=harness.settings.import_dir/'yingyongbao'/(snapshot['sha256']+'.xlsx')
    path.write_bytes(b'broken archive')
    url=f'/api/v1/open/yingyongbao/imports/{snapshot["id"]}/content'
    assert (await client.get(url,headers=feature)).status_code==409
    retry=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('renamed.xlsx',data)},headers=feature)
    assert retry.json()['duplicate']
    assert (await client.get(url,headers=feature)).content==data
