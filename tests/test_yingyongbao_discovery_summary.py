"""Discovery formats must not truncate or overwrite declared summary evidence."""
import io
import pytest
from openpyxl import load_workbook
from sqlalchemy import select,func
from test_open_api_v1 import harness,client  # noqa: F401
from test_yingyongbao_discoveries import feature,content  # noqa: F401
from test_yingyongbao_discovery_reports import source
from app.services.yingyongbao_discoveries import parse_discovery_workbook
from app.models import YingyongbaoImport,YingyongbaoDiscovery

CASES=[('manual','duplicate_count'),('manual','duplicate_day'),('manual','late_count'),
       ('manual','blank_count'),('manual','limit'),('report','late_count'),
       ('report','limit')]


def discovery_summary_bytes(fmt,case):
    w=load_workbook(io.BytesIO(content() if fmt=='manual' else source()));s=w['核对汇总']
    if fmt=='manual':
        if case=='duplicate_count':s.append(['原表行数',999]);s.append(['原表行数',1])
        elif case=='duplicate_day':s.append(['核对基准日期','2026.10.28'])
        elif case=='blank_count':s.append(['原表行数',None])
        elif case=='late_count':s.cell(101,1,'原表行数');s.cell(101,2,999)
        elif case=='valid':s.cell(800,1,'原表行数');s.cell(800,2,1)
    else:
        label='今日新上架（高置信）'
        if case=='late_count':s.cell(101,1,label);s.cell(101,2,999)
        elif case in {'blank_count','valid'}:
            for row in s:
                if row[0].value==label:
                    row[1].value=None
                    if case=='valid':s.delete_rows(row[0].row)
                    break
            if case=='valid':s.cell(800,1,label);s.cell(800,2,1)
    if case=='limit':s.cell(1001,1,'超限')
    b=io.BytesIO();w.save(b);w.close();return b.getvalue()


@pytest.mark.parametrize('fmt,case',CASES)
async def test_discovery_summary_rejection_is_atomic_and_retry_safe(feature,harness,client,fmt,case):
    async def upload(data):
        return await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('discovery.xlsx',data)})
    bad=discovery_summary_bytes(fmt,case);r=await upload(bad)
    assert r.status_code==400,r.text
    assert '汇总' in r.text
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await s.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==0
    good=discovery_summary_bytes(fmt,'valid');r=await upload(good);assert r.status_code==200,r.text
    batch=r.json()['snapshot']['id'];r=await upload(bad);assert r.status_code==400
    r=await upload(good);assert r.status_code==200 and r.json()['duplicate'] and r.json()['snapshot']['id']==batch
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==1


@pytest.mark.parametrize('fmt',['manual','report'])
def test_discovery_summary_consistent_tail_remains_compatible(fmt):
    assert parse_discovery_workbook(discovery_summary_bytes(fmt,'valid')).rows


def test_report_optional_counter_blank_keeps_template_contract():
    parsed=parse_discovery_workbook(discovery_summary_bytes('report','blank_count'))
    assert len(parsed.rows)==389 and sum(r['announcement_eligible'] for r in parsed.rows)==5
