"""New-software lists are explicit, independently paged, atomic and immutable."""
import io
import hashlib
import zipfile
from datetime import timedelta

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import select, func

from test_open_api_v1 import auth_header, client, harness  # noqa: F401
from test_yingyongbao_daily import record, workbook, DAY
from app.models import DiscoveryEvent, EventType, StoreListing, YingyongbaoImport, YingyongbaoDiscovery
from app.services.yingyongbao_daily import import_daily_workbook, parse_daily_workbook
from app.services.yingyongbao_discoveries import HEADERS, parse_discovery_workbook, import_discovery_workbook
from app.yingyongbao_discovery_api import router
from app.yingyongbao_api import router as daily_router


def content(rows=None,*,day='2026.10.29',salt='',headers=HEADERS):
    book=Workbook();summary=book.active;summary.title='核对汇总'
    summary.append(['核对基准日期',day]);summary.append(['说明',salt])
    sheet=book.create_sheet('新软件名单');sheet.append(headers)
    for r in rows if rows is not None else [('com.audit.new','新软件','2.0',None,None,None,None,None)]:sheet.append(r)
    stream=io.BytesIO();book.save(stream);book.close();return stream.getvalue()


@pytest.fixture
async def feature(harness):
    harness.application.include_router(router);harness.application.include_router(daily_router)
    harness.settings.bootstrap_workspace_slug='open-api'
    key=await harness.seed_key(scopes=['full'])
    return auth_header(key)


def test_discovery_parser_minimal_columns_unknown_version_and_no_invented_ids():
    parsed=parse_discovery_workbook(content([('com.audit.new','新软件')],headers=HEADERS[:2]))
    assert parsed.rows[0]['mapping'] is None and parsed.rows[0]['version'] is None
    assert parsed.rows[0]['detail_url']=='https://sj.qq.com/appdetail/com.audit.new'
    assert not parsed.authoritative_mappings


@pytest.mark.parametrize('row,message',[
    (('bad','新软件'),'有效包名'),
    (('com.audit.new','=1+1'),'公式'),
    (('com.audit.new','新软件',2.0),'版本号必须使用文本'),
    (('com.audit.new','新软件','2.0','https://evil.example'),'URL'),
    (('com.audit.new','新软件',None,None,None,'12',None,None),'华军映射'),
    (('com.audit.new','新软件',None,None,None,'0','测试','Android软件'),'华军映射'),
])
def test_discovery_parser_rejects_bad_identity_and_cells(row,message):
    with pytest.raises(ValueError,match=message):parse_discovery_workbook(content([row]))


def test_discovery_parser_rejects_conflicting_package_and_does_not_accept_daily_tables():
    with pytest.raises(ValueError,match='同一包名'):
        parse_discovery_workbook(content([('com.audit.new','新软件','2.0'),('com.audit.new','另一个名称','2.0')]))
    from test_yingyongbao_daily_upload import xlsx_bytes
    with pytest.raises(ValueError,match='不要上传版本核对表'):parse_discovery_workbook(xlsx_bytes())
    with pytest.raises(ValueError):parse_daily_workbook(content())


def test_discovery_corrupt_sheet_xml_is_a_validation_error():
    original=content();out=io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as src,zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            value=src.read(info.filename)
            if info.filename=='xl/worksheets/sheet2.xml':value=value.replace(b'</sheetData>',b'</broken>')
            dst.writestr(info.filename,value)
    with pytest.raises(ValueError):parse_discovery_workbook(out.getvalue())


async def test_discovery_upload_real_auth_template_evidence_and_new_event(feature,harness,client):
    template=await client.get('/api/v1/yingyongbao/discoveries/template',headers=feature)
    assert template.status_code==200
    book=load_workbook(io.BytesIO(template.content),read_only=True)
    assert tuple(next(book['新软件名单'].values))==HEADERS;book.close()
    payload=content()
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',payload)},headers=feature)
    assert response.status_code==200,response.text
    snapshot=response.json()['snapshot'];assert snapshot['summary']['events_created']==1
    page=(await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature)).json()
    assert page['total']==1 and page['items'][0]['event_type']=='store_first_seen'
    item=page['items'][0];assert item['new_version']=='2.0' and item['old_version'] is None
    assert item['huajun_id'] is None and item['huajun_mappings']==[]
    evidence=await client.get(item['evidence']['content_url'],headers=feature)
    assert evidence.status_code==200 and evidence.content==payload
    assert evidence.headers['x-checksum-sha256']==hashlib.sha256(payload).hexdigest()
    repeat=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('renamed.xlsx',payload)},headers=feature)
    assert repeat.json()['duplicate'] and repeat.json()['snapshot']['id']==snapshot['id']
    updates=(await client.get('/api/v1/open/yingyongbao',headers=feature)).json()
    assert updates['snapshot'] is None and not updates['items']


async def test_discovery_multiple_ids_one_event_and_mapping_filter(feature,harness,client):
    payload=content([('com.audit.new','新软件','2.0',None,None,'900000001','软件安卓','Android软件'),
                     ('com.audit.new','新软件','2.0',None,None,'900000002','软件电脑版','移动电脑版')])
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',payload)},headers=feature)
    assert response.status_code==200,response.text
    page=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'huajun_id':'900000002'},headers=feature)).json()
    assert page['total']==1 and len(page['items'][0]['huajun_mappings'])==2
    assert page['items'][0]['huajun_id']=='900000002' and page['items'][0]['page_type']=='移动电脑版'


async def test_old_catalog_can_be_explicitly_announced_once_without_downgrade(db_session):
    await import_daily_workbook(db_session,workbook([record(version='9.0')]),'daily.xlsx');await db_session.commit()
    parsed=parse_discovery_workbook(content([('com.example.app','旧目录的软件','2.0')]))
    first,_=await import_discovery_workbook(db_session,parsed,'new.xlsx');await db_session.commit()
    assert first.summary['events_created']==1 and first.summary['new_listings']==0
    listing=await db_session.scalar(select(StoreListing));assert listing.version_claimed=='9.0'
    second,_=await import_discovery_workbook(db_session,parse_discovery_workbook(content([('com.example.app','改名也不重发','3.0')],salt='next')),'next.xlsx')
    await db_session.commit();assert second.summary['events_created']==0 and second.summary['already_announced']==1
    assert listing.raw_metadata['manual_discovery']['import_id']==first.id
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN))==1


async def test_cursor_pages_pinned_filters_tampering_and_all_imports_consumed(feature,harness,client):
    async def upload(data):
        r=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',data)},headers=feature)
        assert r.status_code==200,r.text
        return r.json()['snapshot']
    first=await upload(content([('com.audit.a','A','1.0'),('com.audit.b','B','1.0')]))
    page=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':'start','limit':1},headers=feature)).json()
    assert page['has_more'] and page['items'][0]['package_name']=='com.audit.a'
    await upload(content([('com.audit.c','C')],day='2026.10.28')) # Late, backdated source must not be skipped.
    nxt=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':page['next_cursor'],'limit':1},headers=feature)).json()
    assert nxt['snapshot']['id']==first['id'] and nxt['items'][0]['package_name']=='com.audit.b'
    third=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':nxt['next_cursor']},headers=feature)).json()
    assert third['items'][0]['package_name']=='com.audit.c'
    end=(await client.get('/api/v1/open/yingyongbao/discoveries',params={'cursor':third['resume_cursor']},headers=feature)).json()
    assert not end['items'] and not end['has_more'] and end['resume_cursor']==third['resume_cursor']
    for params in [{'cursor':page['next_cursor'],'package_name':'com.audit.b'},
                   {'cursor':page['next_cursor']+'bad'}, {'cursor':page['next_cursor'],'offset':1}]:
        bad=await client.get('/api/v1/open/yingyongbao/discoveries',params=params,headers=feature)
        assert bad.status_code==400
    bad=await client.get('/api/v1/open/yingyongbao',params={'cursor':third['resume_cursor']},headers=feature)
    assert bad.status_code==400


async def test_independent_snapshot_order_does_not_block_next_version_import(db_session):
    first,_=await import_daily_workbook(db_session,workbook([record()]),'daily.xlsx');await db_session.commit()
    await import_discovery_workbook(db_session,parse_discovery_workbook(content(day='2026.10.31')),'new.xlsx');await db_session.commit()
    second,_=await import_daily_workbook(db_session,workbook([record(version='3.0',baseline='2.0')],DAY+timedelta(days=1)),'next.xlsx')
    await db_session.commit();assert second.summary['events_created']==1
    assert first.kind==second.kind=='updates'


async def test_permissions_and_invalid_upload_leave_no_partial_catalog(feature,harness,client):
    payload=content()
    assert (await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',payload)})).status_code in {401,403}
    read=auth_header(await harness.seed_key(scopes=['catalog:read']))
    assert (await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',payload)},headers=read)).status_code==403
    assert (await client.get('/api/v1/open/yingyongbao/discoveries')).status_code==401
    bad=content([('com.audit.good','Good'),('com.audit.bad','=1+1')])
    assert (await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',bad)},headers=feature)).status_code==400
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==0
