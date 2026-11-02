"""Operator-corrected identities/types must survive same-day version dedupe."""
import io
from datetime import timedelta

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import select,func

from test_yingyongbao_api_contract import client  # noqa: F401
from test_yingyongbao_daily import record,seed,workbook,DAY
from app.models import DiscoveryEvent,StoreListing,YingyongbaoCheck
from app.services.yingyongbao_daily import HEADERS,parse_daily_workbook,import_daily_workbook


def corrected_bytes(rows, *, day='2026.10.29', subset=False):
    book=Workbook();s=book.active;s.title='核对汇总'
    s.append(['手工订正版（基准 '+day+'）']);s.append(['核对基准日期',day]);s.append(['原表总行数',len(rows)])
    s=book.create_sheet('本次新增核对明细' if subset else '完整表(已补填)')
    s.append([*HEADERS[:3],'页面类型',*HEADERS[3:]])
    for r in rows:
        status={'updated':'今日有更新/升级','unchanged':'无更新（记录版本号）','unavailable':'应用宝未收录/已下架','failed':'抓取失败(待重跑)'}[r['status']]
        s.append([r['huajun_id'],r['huajun_name'],r['package_name'],r.get('page_type','Android软件'),
            r['detail_url'],r['app_name'],r['version'],r['baseline_version'],r['upstream_updated_on'],status])
    out=io.BytesIO();book.save(out);book.close();return out.getvalue()


def test_corrected_complete_workbook_preserves_actual_type_names():
    r=record();r['page_type']='Android软件'
    parsed=parse_daily_workbook(corrected_bytes([r]))
    assert parsed.authoritative_mappings
    assert parsed.rows[0]['page_type']=='Android软件'
    with pytest.raises(ValueError):parse_daily_workbook(corrected_bytes([r],subset=True))


async def test_corrected_ids_reuse_same_day_facts_and_remove_old_mappings(client,db_session):
    await seed(db_session)
    old,_=await import_daily_workbook(db_session,workbook([record()]),'wrong-id.xlsx')
    await db_session.commit()
    original=await db_session.scalar(select(DiscoveryEvent))
    first,second=record('2'),record('3');second['page_type']='移动电脑版'
    parsed=parse_daily_workbook(corrected_bytes([first,second]))
    batch,_=await import_daily_workbook(db_session,parsed,'corrected.xlsx')
    await db_session.commit()
    assert batch.summary['events_created']==0 and batch.summary['events_reused']==1
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==1
    response=await client.get('/api/v1/open/yingyongbao',params={'format':'events'})
    item=response.json()['items'][0]
    assert item['id']==original.id
    assert item['huajun_ids']==['2','3']
    assert [x['page_type'] for x in item['huajun_mappings']]==['Android软件','移动电脑版']
    assert item['event_import_id']==old.id and item['mapping_correction']
    assert response.json()['schema_version']=='3'
    listing=await db_session.scalar(select(StoreListing))
    assert {x['huajun_id'] for x in listing.huajun_mappings}=={'2','3'}
    stale=await client.get('/api/v1/open/yingyongbao',params={'import_id':old.id})
    assert stale.status_code==409 and stale.json()['detail']['code']=='mapping_revision_changed'
    assert (await import_daily_workbook(db_session,parsed,'again.xlsx'))[1]
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoCheck))==3


async def test_same_day_date_only_correction_is_latest_without_faking_capture_time(client,db_session):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record()],day=DAY+timedelta(hours=1)),'precise.xlsx')
    await db_session.commit()
    r=record('2')
    parsed=parse_daily_workbook(corrected_bytes([r]))
    batch,_=await import_daily_workbook(db_session,parsed,'date-only.xlsx')
    await db_session.commit()
    assert batch.checked_at==parsed.checked_at
    page=(await client.get('/api/v1/open/yingyongbao')).json()
    assert page['snapshot']['id']==batch.id


async def test_legacy_file_cannot_reintroduce_wrong_id_after_correction(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('2')])),'corrected.xlsx')
    await db_session.commit()
    with pytest.raises(ValueError,match='映射'):
        await import_daily_workbook(db_session,workbook([record()],day=DAY+timedelta(days=1)),'old-identities.xlsx')


@pytest.mark.parametrize('cell,value,message',[
    ('D2','桌面版','未知页面类型'),
    ('A2','not-id','正整数'),
    ('G2','=1+1','公式'),
    ('E2','https://sj.qq.com/appdetail/com.other.app','URL与包名不一致'),
])
def test_corrected_invalid_cells_are_rejected(cell,value,message):
    book=load_workbook(io.BytesIO(corrected_bytes([record()])))
    book['完整表(已补填)'][cell]=value
    out=io.BytesIO();book.save(out);book.close()
    with pytest.raises(ValueError,match=message):parse_daily_workbook(out.getvalue())


async def test_automatic_detail_cannot_restore_ids_or_types_from_before_correction(db_session,monkeypatch):
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record()]),'old.xlsx')
    await db_session.commit()
    listing=await db_session.scalar(select(StoreListing))
    stale=dict(listing.raw_metadata)
    corrected=parse_daily_workbook(corrected_bytes([record('2')]))
    await import_daily_workbook(db_session,corrected,'corrected.xlsx')
    await db_session.commit()
    async def no_notify(*args,**kwargs):return 0
    monkeypatch.setattr(runner,'enqueue_event_notifications',no_notify)
    item=CollectedItem(source='yingyongbao',store_item_id='com.example.app',name='测试应用',
        version_claimed='3.0',detail_url='https://sj.qq.com/appdetail/com.example.app',
        raw_metadata={**stale,'detail_verified':True})
    await runner._upsert_item(db_session,item,notify=True)
    assert listing.detail_verified_at is not None
    assert listing.huajun_mappings==[{'huajun_id':'2','huajun_name':record()['huajun_name'],'page_type':'Android软件'}]
    assert listing.raw_metadata['mapping_revision']==corrected.mapping_revision
    assert listing.raw_metadata['manual_daily_check']['source_sha256']==corrected.sha256


async def test_correction_removes_absent_package_ids_without_inventing_delisting(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record(),record('9',package='com.removed.app')]),'old.xlsx')
    await db_session.commit()
    await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('2')])),'corrected.xlsx')
    removed=await db_session.scalar(select(StoreListing).where(StoreListing.store_item_id=='com.removed.app'))
    assert removed.huajun_mappings==[] and removed.raw_metadata['manual_mapping_status']=='removed'
    assert removed.is_active and removed.version_claimed=='2.0'


async def test_correction_transaction_failure_restores_previous_ids_and_event_links(db_session,monkeypatch):
    from app.models import YingyongbaoImport,YingyongbaoImportEvent
    await seed(db_session)
    original,_=await import_daily_workbook(db_session,workbook([record()]),'old.xlsx')
    original_id=original.id
    await db_session.commit()
    execute=db_session.execute
    async def reject_checks(statement,*args,**kwargs):
        if getattr(getattr(statement,'table',None),'name',None)=='yingyongbao_checks':
            raise ValueError('injected check insert failure')
        return await execute(statement,*args,**kwargs)
    monkeypatch.setattr(db_session,'execute',reject_checks)
    with pytest.raises(ValueError,match='injected'):
        async with db_session.begin():
            await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('2')])),'corrected.xlsx')
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoImport))==1
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoImportEvent))==0
    listing=await db_session.scalar(select(StoreListing))
    assert [m['huajun_id'] for m in listing.huajun_mappings]==['1']
    assert listing.raw_metadata['manual_daily_check']['import_id']==original_id


async def test_approved_legacy_followup_keeps_types_revision_and_same_day_events(client,db_session):
    await seed(db_session)
    corrected,_=await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('2')])),'full.xlsx')
    await db_session.commit()
    following,_=await import_daily_workbook(db_session,workbook([record('2')]),'daily.xlsx')
    await db_session.commit()
    assert following.summary['mapping_revision']==corrected.summary['mapping_revision']
    assert following.summary['ambiguous_mapping_rows']==0
    assert following.summary['events_created']==0 and following.summary['events_reused']==1
    data=(await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()
    assert data['total']==1 and data['items'][0]['page_type']=='Android软件'
    assert data['mapping_reference']['id']==corrected.id
