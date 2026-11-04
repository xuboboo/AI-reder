"""First successful observations establish a baseline without announcing updates."""
import io
from datetime import timedelta

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, func

from test_yingyongbao_api_contract import client  # noqa: F401
from test_yingyongbao_corrected import corrected_bytes
from test_yingyongbao_daily import record, seed, workbook, DAY
from app.collectors.base import CollectedItem
from app.models import DiscoveryEvent, StoreListing
from app.services import collector_runner as runner
from app.services.yingyongbao_daily import parse_daily_workbook, import_daily_workbook


def baseline_bytes(*, title='全部核对结果', legacy=False, version='2.0', baseline=None, count=1):
    book=load_workbook(io.BytesIO(corrected_bytes([record()],day='2026.10.30')))
    sheet=book['完整表(已补填)'];sheet.title=title
    sheet['G2']=version;sheet['H2']=baseline;sheet['I2']=None;sheet['J2']='新补核对(无昨日基线)'
    if legacy:sheet.delete_cols(4)
    summary=book['核对汇总'];summary.append(['去重后应用数',1]);summary.append(['新补核对(无昨日基线)',count]);summary.append(['本轮抓取失败',0])
    out=io.BytesIO();book.save(out);book.close();return out.getvalue()


@pytest.mark.parametrize('title,legacy',[('全部核对结果',False),('完整表',False),('完整表(已补填)',False),('全部核对结果',True)])
def test_new_baseline_has_its_own_status_and_keeps_null_update_date(title,legacy):
    parsed=parse_daily_workbook(baseline_bytes(title=title,legacy=legacy))
    assert parsed.rows[0]['status']=='baseline'
    assert parsed.rows[0]['status_text']=='新补核对(无昨日基线)'
    assert parsed.rows[0]['version']=='2.0'
    assert parsed.rows[0]['baseline_version'] is None and parsed.rows[0]['upstream_updated_on'] is None


@pytest.mark.parametrize('kwargs,message',[
    ({'version':None},'成功核对行必须有版本号'),
    ({'baseline':'1.0'},'无昨日基线'),
    ({'count':2},'汇总'),
])
def test_new_baseline_rejects_missing_version_or_false_summary(kwargs,message):
    with pytest.raises(ValueError,match=message):parse_daily_workbook(baseline_bytes(**kwargs))


async def test_new_baseline_writes_catalog_without_event_and_duplicate_then_later_upgrade(client,db_session):
    await seed(db_session)
    parsed=parse_daily_workbook(baseline_bytes())
    batch,duplicate=await import_daily_workbook(db_session,parsed,'baseline.xlsx')
    await db_session.commit()
    assert not duplicate and batch.summary['status_counts']=={'baseline':1}
    assert batch.summary['events_created']==0
    listing=await db_session.scalar(select(StoreListing))
    assert listing.version_claimed=='2.0'
    assert listing.raw_metadata['manual_daily_version_baseline']['status']=='baseline'
    assert (await import_daily_workbook(db_session,parsed,'renamed.xlsx'))[1]
    response=await client.get('/api/v1/open/yingyongbao',params={'status':'baseline'})
    assert response.status_code==200 and response.json()['total']==1
    assert response.json()['items'][0]['upstream_updated_on'] is None
    assert (await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()['total']==0
    later,_=await import_daily_workbook(db_session,workbook([record(version='3.0',baseline='2.0')],DAY+timedelta(days=2)),'later.xlsx')
    await db_session.commit()
    assert later.summary['version_events_created']==1
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==1


@pytest.mark.parametrize('legacy_proof',[False,True])
async def test_pending_to_baseline_then_failure_keeps_proof_for_automatic_upgrade(db_session,monkeypatch,legacy_proof):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record(version=None,status='pending')]),'pending.xlsx')
    await db_session.commit()
    await import_daily_workbook(db_session,parse_daily_workbook(baseline_bytes()),'baseline.xlsx')
    await db_session.commit()
    listing=await db_session.scalar(select(StoreListing))
    assert listing is not None and listing.version_claimed=='2.0'
    if legacy_proof:
        listing.raw_metadata={k:v for k,v in listing.raw_metadata.items() if k!='manual_daily_version_baseline'}
        await db_session.commit()
        probe=CollectedItem(source='yingyongbao',store_item_id='com.example.app',name='测试应用',version_claimed='3.0.0',raw_metadata={'detail_verified':True})
        assert not runner._first_build_reveal(probe,listing)
    await import_daily_workbook(db_session,workbook([record(version=None,baseline='2.0',status='failed')],DAY+timedelta(days=2)),'failed.xlsx')
    await db_session.commit()
    assert listing.raw_metadata['manual_daily_version_baseline']['version']=='2.0'
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    async def no_notify(*args,**kwargs):return 0
    monkeypatch.setattr(runner,'enqueue_event_notifications',no_notify)
    item=CollectedItem(source='yingyongbao',store_item_id='com.example.app',name='测试应用',version_claimed='3.0.0',raw_metadata={'detail_verified':True})
    await runner._upsert_item(db_session,item,notify=True)
    await runner._upsert_item(db_session,item,notify=True)
    events=(await db_session.scalars(select(DiscoveryEvent))).all()
    assert len(events)==1 and events[0].old_version=='2.0' and events[0].new_version=='3.0.0'


async def test_new_baseline_cannot_downgrade_existing_catalog(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record(version='9.0')]),'known.xlsx')
    await db_session.commit()
    batch,_=await import_daily_workbook(db_session,parse_daily_workbook(baseline_bytes()),'baseline.xlsx')
    await db_session.commit()
    listing=await db_session.scalar(select(StoreListing))
    assert listing.version_claimed=='9.0' and batch.summary['events_created']==0
