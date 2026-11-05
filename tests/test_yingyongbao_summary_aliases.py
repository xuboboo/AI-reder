"""Keep complete report metrics strict across the 2026-11-05 summary layout."""
import io

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import select, func

from test_open_api_v1 import harness, client, auth_header  # noqa: F401
from test_yingyongbao_daily import record
from test_yingyongbao_corrected import corrected_bytes
from app.models import YingyongbaoImport, YingyongbaoCheck, DiscoveryEvent
from app.services.yingyongbao_daily import HEADERS, STATUSES, parse_daily_workbook
from app.yingyongbao_api import router


def report_bytes(edit=None):
    rows=[record('1'),record('2'),
        record('3',package='com.compat.same',version='1.0',status='unchanged'),
        record('4',package='com.compat.baseline',version='1.0',baseline=None,status='baseline'),
        record('5',package='com.compat.unavailable',version=None,status='unavailable'),
        record('6',package='com.compat.failed',version=None,status='failed'),
        record('7',package='com.compat.pending',version=None,status='pending')]
    w=Workbook();s=w.active;s.title='核对汇总'
    for row in [('应用宝全量核对（对比汇总）',),('指标','数值'),('核对基准日期','2026.10.29'),
            ('原表行数（明细保留全部行）',7),('去重后应用数 / 本轮核对范围',6),
            ('成功抓取 / 在架（唯一包名）',3),('全部核对结果 明细行数',7),
            *[(label+'（唯一包名）',1) for label in STATUSES],
            ('与昨日对比（均为唯一包名口径）','2026.10.29','2026.10.28','差值'),
            ('今日有更新/升级',1,99999,-99998),
            ('在架(有版本号)',3,99999,-99996)]:s.append(row)
    sheet=w.create_sheet('全部核对结果');sheet.append([*HEADERS[:3],'页面类型',*HEADERS[3:]])
    labels={value:key for key,value in STATUSES.items()}
    for r in rows:
        sheet.append([r['huajun_id'],r['huajun_name'],r['package_name'],'Android软件',
            r['detail_url'],r['app_name'],r['version'],r['baseline_version'],r['upstream_updated_on'],labels[r['status']]])
    if edit:edit(w)
    stream=io.BytesIO();w.save(stream);w.close();return stream.getvalue()


def test_new_summary_labels_preserve_all_rows_and_package_statuses():
    parsed=parse_daily_workbook(report_bytes())
    assert parsed.authoritative_mappings and len(parsed.rows)==7
    assert len({r['package_name'] for r in parsed.rows})==6
    assert {r['status'] for r in parsed.rows}==set(STATUSES.values())
    assert [r['huajun_id'] for r in parsed.rows[:2]]==['1','2']


@pytest.mark.parametrize('label',[
    '原表行数（明细保留全部行）','全部核对结果 明细行数',
    '去重后应用数 / 本轮核对范围','成功抓取 / 在架（唯一包名）',
    *[label+'（唯一包名）' for label in STATUSES]])
def test_new_metrics_cannot_bypass_count_validation(label):
    def change(w):
        for row in w['核对汇总']:
            if row[0].value==label:row[1].value=999
    with pytest.raises(ValueError,match='汇总'):
        parse_daily_workbook(report_bytes(change))


@pytest.mark.parametrize('legacy_label',['原表总行数','原表行数'])
def test_legacy_row_count_and_strict_validation_are_preserved(legacy_label):
    w=load_workbook(io.BytesIO(corrected_bytes([record()])))
    w['核对汇总']['A3']=legacy_label
    stream=io.BytesIO();w.save(stream)
    assert len(parse_daily_workbook(stream.getvalue()).rows)==1
    w['核对汇总']['B3']=2;stream=io.BytesIO();w.save(stream);w.close()
    with pytest.raises(ValueError,match='汇总原表总行数'):
        parse_daily_workbook(stream.getvalue())


def test_conflicting_legacy_and_new_total_is_rejected():
    with pytest.raises(ValueError,match='汇总'):
        parse_daily_workbook(report_bytes(lambda w:w['核对汇总'].append(['原表总行数',6])))


@pytest.mark.parametrize('label,expected',[
    ('原表行数（明细保留全部行）',7),
    ('今日有更新/升级（唯一包名）',1),
    ('去重后应用数 / 本轮核对范围',6)])
async def test_duplicate_conflicting_metric_cannot_replace_snapshot(harness,client,label,expected):
    harness.application.include_router(router);harness.settings.bootstrap_workspace_slug='open-api'
    headers=auth_header(await harness.seed_key(scopes=['full']))
    async def upload(data):
        return await client.post('/api/v1/yingyongbao/imports',headers=headers,
            files={'file':('report.xlsx',data)})
    first=await upload(report_bytes());assert first.status_code==200,first.text
    def edit(w):
        sheet=w['核对汇总']
        for row in sheet:
            if row[0].value==label:row[1].value=999
        sheet.append([label,expected])
    response=await upload(report_bytes(edit))
    assert response.status_code==400,response.text
    assert '重复' in response.text
    snapshot=(await client.get('/api/v1/open/yingyongbao',headers=headers)).json()
    assert snapshot['snapshot']['id']==first.json()['snapshot']['id']
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==1
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==7


def test_matching_repeated_metrics_and_unrelated_notes_remain_compatible():
    def edit(w):
        sheet=w['核对汇总']
        for row in [('原表行数（明细保留全部行）',7),('今日有更新/升级',1),
                ('今日有更新/升级（唯一包名）',1),('去重后应用数 / 本轮核对范围',6),
                ('备注','第一段说明'),('备注','第二段说明')]:sheet.append(row)
    assert len(parse_daily_workbook(report_bytes(edit)).rows)==7


async def test_new_report_http_import_retry_and_invalid_followup_preserve_snapshot(harness,client):
    harness.application.include_router(router);harness.settings.bootstrap_workspace_slug='open-api'
    headers=auth_header(await harness.seed_key(scopes=['full']))
    async def upload(content):
        return await client.post('/api/v1/yingyongbao/imports',headers=headers,
            files={'file':('full-report.xlsx',content)})
    content=report_bytes()
    first=await upload(content);assert first.status_code==200,first.text
    assert first.json()['snapshot']['summary']['rows']==7
    repeated=await upload(content);assert repeated.status_code==200 and repeated.json()['duplicate']
    invalid=await upload(report_bytes(lambda w:w['核对汇总'].append(['原表总行数',6])))
    assert invalid.status_code==400
    snapshot=(await client.get('/api/v1/open/yingyongbao',headers=headers,params={'updated_only':'false'})).json()
    assert snapshot['snapshot']['id']==first.json()['snapshot']['id'] and snapshot['total']==7
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==1
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==7
        assert await s.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.manual_import_id.is_not(None)))==1
