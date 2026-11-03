"""Rate-limited complete exports retain pending observations and version proof."""
import io
from datetime import timedelta

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, func

from test_yingyongbao_api_contract import client  # noqa: F401
from test_yingyongbao_corrected import corrected_bytes
from test_yingyongbao_daily import record, seed, workbook, DAY
from app.models import StoreListing, DiscoveryEvent
from app.services.yingyongbao_daily import parse_daily_workbook, import_daily_workbook


def pending_bytes(*, title='完整表', version=None, declared=1, label='本轮未覆盖(限流待补)'):
    book=load_workbook(io.BytesIO(corrected_bytes([record()],day='2026.10.30')))
    sheet=book['完整表(已补填)'];sheet.title=title
    sheet['G2']=version;sheet['J2']=label
    summary=book['核对汇总'];summary.append(['去重后应用数',1]);summary.append(['本轮未覆盖(限流待补)',declared]);summary.append(['本轮已核对',0])
    out=io.BytesIO();book.save(out);book.close();return out.getvalue()


@pytest.mark.parametrize('title',['完整表','全部核对结果','完整表(已补填)'])
def test_pending_complete_export_keeps_original_status(title):
    parsed=parse_daily_workbook(pending_bytes(title=title))
    assert parsed.authoritative_mappings
    assert parsed.rows[0]['status']=='pending'
    assert parsed.rows[0]['status_text']=='本轮未覆盖(限流待补)'
    assert parsed.rows[0]['version'] is None


@pytest.mark.parametrize('kwargs,message',[
    ({'version':'2.0'},'成功版本'),
    ({'declared':2},'汇总'),
    ({'label':'未知状态'},'未知核对结果'),
])
def test_pending_export_rejects_false_success_and_inconsistent_summary(kwargs,message):
    with pytest.raises(ValueError,match=message):parse_daily_workbook(pending_bytes(**kwargs))


async def test_pending_import_preserves_baseline_is_idempotent_and_later_upgrade_works(client,db_session):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record()]),'baseline.xlsx')
    await db_session.commit()
    parsed=parse_daily_workbook(pending_bytes())
    batch,duplicate=await import_daily_workbook(db_session,parsed,'pending.xlsx')
    await db_session.commit()
    assert not duplicate and batch.summary['status_counts']=={'pending':1}
    assert batch.summary['events_created']==0
    listing=await db_session.scalar(select(StoreListing))
    assert listing.version_claimed=='2.0' and listing.is_active
    assert listing.raw_metadata['manual_daily_version_baseline']['version']=='2.0'
    again,duplicate=await import_daily_workbook(db_session,parsed,'renamed.xlsx')
    assert duplicate and again.id==batch.id
    response=await client.get('/api/v1/open/yingyongbao',params={'status':'pending'})
    assert response.status_code==200 and response.json()['total']==1
    assert response.json()['items'][0]['status_text']=='本轮未覆盖(限流待补)'
    assert (await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()['total']==0
    next_batch,_=await import_daily_workbook(db_session,workbook([record(version='3.0',baseline='2.0')],DAY+timedelta(days=2)),'recovered.xlsx')
    await db_session.commit()
    assert next_batch.summary['events_created']==1
    assert listing.version_claimed=='3.0'
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==2
