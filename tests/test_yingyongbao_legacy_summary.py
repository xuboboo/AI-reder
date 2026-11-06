"""Legacy nine-column uploads must enforce the same summary boundaries."""
import io
from datetime import datetime
import pytest
from openpyxl import load_workbook
from sqlalchemy import select,func
from test_open_api_v1 import harness,client,auth_header  # noqa: F401
from test_yingyongbao_daily_upload import xlsx_bytes
from app.services.yingyongbao_daily import parse_daily_workbook
from app.models import YingyongbaoImport,YingyongbaoCheck
from app.yingyongbao_api import router


def legacy_summary_bytes(case):
    w=load_workbook(io.BytesIO(xlsx_bytes()));s=w['核对汇总']
    s.append(['原表行数',1])
    if case=='duplicate_count':s.append(['原表行数',999])
    elif case=='duplicate_day':s.append(['核对基准日期','2026.10.28'])
    elif case=='late_count':s.cell(101,1,'原表行数');s.cell(101,2,999)
    elif case=='blank_count':s.append(['去重后应用数',None])
    elif case=='equal':s.append([' 核对基准日期 ',datetime(2026,10,29)]);s.cell(800,1,'原表行数');s.cell(800,2,1)
    elif case.startswith('limit_'):s.cell(int(case[6:]),1,'超限')
    elif case in {'dated','bad_current'}:
        s.append(['最近三日对比','2026.10.27','2026.10.28','2026.10.29'])
        s.append(['今日有更新/升级',999,999,1 if case=='dated' else 2])
    stream=io.BytesIO();w.save(stream);w.close();return stream.getvalue()


@pytest.mark.parametrize('case',['duplicate_count','duplicate_day','late_count','blank_count','bad_current'])
async def test_legacy_invalid_summary_never_commits(harness,client,case):
    harness.application.include_router(router);harness.settings.bootstrap_workspace_slug='open-api'
    headers=auth_header(await harness.seed_key(scopes=['full']))
    async def upload(data):
        return await client.post('/api/v1/yingyongbao/imports',headers=headers,files={'file':('legacy.xlsx',data)})
    invalid=legacy_summary_bytes(case)
    rejected=await upload(invalid);assert rejected.status_code==400,rejected.text
    assert '汇总' in rejected.text
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==0
    valid=legacy_summary_bytes('equal');first=await upload(valid);assert first.status_code==200,first.text
    rejected=await upload(invalid);assert rejected.status_code==400
    retry=await upload(valid);assert retry.status_code==200 and retry.json()['duplicate']
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==1
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==1


@pytest.mark.parametrize('case',['equal','dated'])
def test_legacy_consistent_summary_and_date_columns_remain_compatible(case):
    parsed=parse_daily_workbook(legacy_summary_bytes(case));assert len(parsed.rows)==1
    assert parsed.checked_at.isoformat()=='2026-10-29T08:30:00+00:00'


@pytest.mark.parametrize('row',[1001,1000000])
def test_legacy_summary_limit_rejects_sparse_or_trailing_content(row):
    with pytest.raises(ValueError,match='汇总.*1000'):
        parse_daily_workbook(legacy_summary_bytes('limit_'+str(row)))
