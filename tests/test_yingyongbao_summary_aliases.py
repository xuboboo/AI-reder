"""Keep complete report metrics strict across the 2026-11-05 summary layout."""
import io
from datetime import datetime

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


def dated_comparison_bytes(dates=('2026.10.27','2026.10.28','2026.10.29'), *, edit=None):
    def build(w):
        sheet=w['核对汇总']
        start=next(row[0].row for row in sheet if str(row[0].value).startswith('与昨日对比'))
        sheet.delete_rows(start,sheet.max_row-start+1)
        sheet.append(['与前几日对比（均为唯一包名口径）',*dates,'本轮与上一轮差值'])
        for label,count in [('今日有更新/升级',1),('在架(有版本号)',3),
                ('应用宝未收录/已下架',1),('抓取失败(待重跑)',1),('新补核对(无昨日基线)',1)]:
            values=[count if (d.date() if isinstance(d,datetime) else d) in
                ('2026.10.29','2026-10-29','2026/10/29','2026年10月29日',datetime(2026,10,29).date()) else 999 for d in dates]
            sheet.append([label,*values,-998])
        if edit:edit(w)
    return report_bytes(build)


@pytest.mark.parametrize('dates',[
    ('2026.10.27','2026.10.28','2026.10.29'),
    ('2026.10.29','2026.10.27','2026.10.28'),
    ('2026.10.28','2026-10-29','2026.10.27'),
    ('2026.10.28',datetime(2026,10,29),'2026.10.27')])
def test_comparison_selects_report_date_not_historical_or_delta_columns(dates):
    assert len(parse_daily_workbook(dated_comparison_bytes(dates)).rows)==7


@pytest.mark.parametrize('current',['2026/10/29','2026年10月29日'])
def test_common_date_header_spellings_select_the_same_calendar_day(current):
    assert len(parse_daily_workbook(dated_comparison_bytes(('2026.10.27','2026.10.28',current))).rows)==7


@pytest.mark.parametrize('dates',[
    ('2026.10.27','2026.10.28','2026.10.30'),
    ('2026.10.29','2026-10-29','2026.10.28'),
    ('2026.02.30','2026.10.28','2026.10.29')])
def test_ambiguous_missing_or_invalid_comparison_date_is_rejected(dates):
    with pytest.raises(ValueError,match='对比'):
        parse_daily_workbook(dated_comparison_bytes(dates))


@pytest.mark.parametrize('value',[2,None,'=1+1'])
@pytest.mark.parametrize('label',['今日有更新/升级','在架(有版本号)'])
def test_invalid_current_comparison_value_is_not_replaced_by_history(value,label):
    def change(w):
        for row in w['核对汇总']:
            if row[0].value==label:
                row[1].value=1 if label=='今日有更新/升级' else 3
                row[3].value=value
    with pytest.raises(ValueError,match='汇总'):
        parse_daily_workbook(dated_comparison_bytes(edit=change))


def test_zero_current_comparison_value_and_following_notes_remain_valid():
    def change(w):
        for row in w['全部核对结果']:
            if row[2].value=='com.compat.failed':row[9].value='本轮未覆盖(限流待补)'
        for row in w['核对汇总']:
            if row[0].value=='抓取失败(待重跑)（唯一包名）':row[1].value=0
            if row[0].value=='本轮未覆盖(限流待补)（唯一包名）':row[1].value=2
            if row[0].value=='抓取失败(待重跑)':row[3].value=0
        w['核对汇总'].append(['口径说明'])
        w['核对汇总'].append(['原表总行数',7])
    assert len(parse_daily_workbook(dated_comparison_bytes(edit=change)).rows)==7


@pytest.mark.parametrize('current',[1,2])
def test_repeated_comparison_blocks_validate_current_values_only(current):
    def change(w):
        sheet=w['核对汇总']
        sheet.append(['与另一历史范围对比','2026.10.29','2026.10.20'])
        sheet.append(['今日有更新/升级',current,888])
    content=dated_comparison_bytes(edit=change)
    if current==1:assert len(parse_daily_workbook(content).rows)==7
    else:
        with pytest.raises(ValueError,match='重复'):
            parse_daily_workbook(content)


def test_undated_legacy_comparison_keeps_second_column():
    def change(w):
        for row in w['核对汇总']:
            if str(row[0].value).startswith('与昨日对比'):
                row[1].value='本轮';row[2].value='昨日'
    assert len(parse_daily_workbook(report_bytes(change)).rows)==7


@pytest.mark.parametrize('headings',[('本轮','当前','昨日'),(46323,46324,46325)])
def test_ambiguous_undated_comparison_is_not_guessed(headings):
    def edit(w):
        for row in w['核对汇总']:
            if str(row[0].value).startswith('与前几日对比'):
                for cell,value in zip(row[1:4],headings):cell.value=value
    with pytest.raises(ValueError,match='对比'):
        parse_daily_workbook(dated_comparison_bytes(edit=edit))


def test_explicit_undated_current_column_can_move():
    def edit(w):
        for row in w['核对汇总']:
            if str(row[0].value).startswith('与昨日对比'):
                row[1].value='昨日';row[2].value='本轮'
            elif row[0].value=='今日有更新/升级':row[1].value=999;row[2].value=1
            elif row[0].value=='在架(有版本号)':row[1].value=999;row[2].value=3
    assert len(parse_daily_workbook(report_bytes(edit)).rows)==7


def latent_summary_bytes(case):
    expected={'今日有更新/升级':1,'在架(有版本号)':3,'应用宝未收录/已下架':1,
              '抓取失败(待重跑)':1,'新补核对(无昨日基线)':1}
    def change(w):
        sheet=w['核对汇总']
        for row in sheet:
            if row[0].value in expected:
                row[1].value=expected[row[0].value]
                if row[0].value=='今日有更新/升级':row[3].value=2
        if case in {'blank','blank_space'}:
            number=next(row[0].row for row in sheet if row[0].value=='今日有更新/升级')
            sheet.insert_rows(number)
            if case=='blank_space':sheet.cell(number,1,'   ')
        elif case=='header_space':
            for row in sheet:
                if str(row[0].value).startswith('与前几日对比'):row[0].value='  '+row[0].value
        elif case=='bad_header':
            for row in sheet:
                if str(row[0].value).startswith('与前几日对比'):
                    for cell,value in zip(row[1:4],['bad-date-1','bad-date-2','bad-date-3']):cell.value=value
        elif case=='duplicate_day':sheet.append(['核对基准日期','2026.10.27'])
        elif case=='late_metric':
            for row in sheet:
                if row[0].value=='今日有更新/升级':row[3].value=1
            sheet.cell(100,1,'口径说明')
            sheet.cell(101,1,'今日有更新/升级（唯一包名）');sheet.cell(101,2,999)
    return dated_comparison_bytes(edit=change)


@pytest.mark.parametrize('case',['blank','blank_space','header_space','bad_header','duplicate_day','late_metric'])
async def test_latent_summary_errors_are_rejected_before_any_commit(harness,client,case):
    harness.application.include_router(router);harness.settings.bootstrap_workspace_slug='open-api'
    headers=auth_header(await harness.seed_key(scopes=['full']))
    async def upload(data):
        return await client.post('/api/v1/yingyongbao/imports',headers=headers,
            files={'file':('latent-summary.xlsx',data)})
    invalid=latent_summary_bytes(case)
    rejected=await upload(invalid)
    assert rejected.status_code==400,rejected.text
    assert '汇总' in rejected.text
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==0
    valid=dated_comparison_bytes();first=await upload(valid);assert first.status_code==200,first.text
    rejected=await upload(invalid);assert rejected.status_code==400
    current=(await client.get('/api/v1/open/yingyongbao',headers=headers)).json()
    assert current['snapshot']['id']==first.json()['snapshot']['id']


def test_blank_rows_and_padded_caption_keep_current_date_column():
    def edit(w):
        sheet=w['核对汇总']
        for row in sheet:
            if str(row[0].value).startswith('与前几日对比'):row[0].value='  最近三日对比  '
        number=next(row[0].row for row in sheet if row[0].value=='今日有更新/升级')
        sheet.insert_rows(number,2)
    assert len(parse_daily_workbook(dated_comparison_bytes(edit=edit)).rows)==7


def test_equivalent_repeated_report_dates_are_allowed():
    def edit(w):
        w['核对汇总'].append([' 核对基准日期 ',datetime(2026,10,29)])
    assert len(parse_daily_workbook(dated_comparison_bytes(edit=edit)).rows)==7


def test_late_consistent_metrics_are_read_and_validated():
    def edit(w):
        sheet=w['核对汇总'];sheet.cell(799,1,'口径说明')
        sheet.cell(800,1,'原表总行数');sheet.cell(800,2,7)
    assert len(parse_daily_workbook(dated_comparison_bytes(edit=edit)).rows)==7


@pytest.mark.parametrize('row',[1001,1000000])
def test_summary_row_limit_rejects_instead_of_silently_truncating(row):
    def edit(w):w['核对汇总'].cell(row,1,'超出汇总范围')
    with pytest.raises(ValueError,match='汇总.*1000'):
        parse_daily_workbook(dated_comparison_bytes(edit=edit))


async def test_multi_day_report_import_and_bad_current_count_preserve_snapshot(harness,client):
    harness.application.include_router(router);harness.settings.bootstrap_workspace_slug='open-api'
    headers=auth_header(await harness.seed_key(scopes=['full']))
    async def upload(data):
        return await client.post('/api/v1/yingyongbao/imports',headers=headers,
            files={'file':('multi-day.xlsx',data)})
    content=dated_comparison_bytes();first=await upload(content)
    assert first.status_code==200,first.text
    def corrupt(w):
        for row in w['核对汇总']:
            if row[0].value=='今日有更新/升级':row[3].value=2
    rejected=await upload(dated_comparison_bytes(edit=corrupt))
    assert rejected.status_code==400
    retry=await upload(content);assert retry.status_code==200 and retry.json()['duplicate']
    response=(await client.get('/api/v1/open/yingyongbao',headers=headers)).json()
    assert response['snapshot']['id']==first.json()['snapshot']['id']
    async with harness.maker() as s:
        assert await s.scalar(select(func.count()).select_from(YingyongbaoImport))==1
        assert await s.scalar(select(func.count()).select_from(YingyongbaoCheck))==7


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
