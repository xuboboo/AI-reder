"""Real auth/upload/query/events path with generated OOXML input fixtures."""
# ruff: noqa: F811 - imported pytest fixtures are intentionally requested by name
import io
import zipfile
from xml.sax.saxutils import escape

import pytest
from test_open_api_v1 import auth_header, client, harness  # noqa: F401

from app.services.yingyongbao_daily import HEADERS, parse_daily_workbook
from app.yingyongbao_api import router


def xlsx_bytes(*, formula=False, conflicting=False, same_version=False):
    def sheet(rows):
        text = []
        for ri, row in enumerate(rows, 1):
            cells = []
            for ci, value in enumerate(row):
                if value is not None:
                    ref = f"{chr(65+ci)}{ri}"
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>')
            text.append(f'<row r="{ri}">{"".join(cells)}</row>')
        return '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'+''.join(text)+'</sheetData></worksheet>'
    summary = sheet([['核对（2026.10.29 15:00-16:30）'], ['核对基准日期','2026.10.29']])
    row = ['1','测试应用','com.example.daily','https://sj.qq.com/appdetail/com.example.daily','测试应用',
           '=1+1' if formula else '2.0', '2.0' if same_version else '1.0','2026.10.29','今日有更新/升级']
    rows = [list(HEADERS),row]
    if conflicting:
        rows.append([*row[:5],'3.0',*row[6:]])
    output = io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr('xl/workbook.xml','<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="核对汇总" sheetId="1" r:id="rId1"/><sheet name="全部核对结果" sheetId="2" r:id="rId2"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/></Relationships>')
        z.writestr('xl/worksheets/sheet1.xml',summary)
        z.writestr('xl/worksheets/sheet2.xml',sheet(rows))
    return output.getvalue()


def test_parser_and_conflicting_rows():
    parsed = parse_daily_workbook(xlsx_bytes())
    assert parsed.checked_at.isoformat() == '2026-10-29T08:30:00+00:00'
    assert parsed.rows[0]['version'] == '2.0'
    with pytest.raises(ValueError,match='公式'):
        parse_daily_workbook(xlsx_bytes(formula=True))


@pytest.mark.asyncio
async def test_page_type_source_failure_rolls_back_import_and_can_retry(harness,client,monkeypatch):
    from sqlalchemy import select,func
    from app.models import YingyongbaoImport,YingyongbaoCheck,DiscoveryEvent
    from app.services import yingyongbao_page_types as types
    harness.application.include_router(router)
    harness.settings.bootstrap_workspace_slug='open-api'
    key=await harness.seed_key(scopes=['full'])
    original=types.load_page_types
    def unavailable():raise types.PageTypeRegistryError('private internal filename')
    monkeypatch.setattr(types,'load_page_types',unavailable)
    response=await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',xlsx_bytes())},headers=auth_header(key))
    assert response.status_code==503
    assert response.json()['detail']['code']=='page_type_registry_unavailable'
    assert 'private internal filename' not in response.text
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await session.scalar(select(func.count()).select_from(YingyongbaoCheck))==0
        assert await session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.manual_import_id.is_not(None)))==0
    monkeypatch.setattr(types,'load_page_types',original)
    retried=await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',xlsx_bytes())},headers=auth_header(key))
    assert retried.status_code==200 and not retried.json()['duplicate']
    with pytest.raises(ValueError,match='冲突'):
        parse_daily_workbook(xlsx_bytes(conflicting=True))
    with pytest.raises(ValueError,match='xlsx'):
        parse_daily_workbook(b'not xlsx')


@pytest.mark.asyncio
async def test_real_auth_upload_api_and_version_activity(harness, client):
    harness.application.include_router(router)
    harness.settings.bootstrap_workspace_slug = 'open-api'
    read_key = await harness.seed_key(scopes=['catalog:read'])
    full_key = await harness.seed_key(scopes=['full'])
    payload = xlsx_bytes()
    assert (await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',payload)},headers=auth_header(read_key))).status_code == 403
    headers = auth_header(full_key)
    uploaded = await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',payload)},headers=headers)
    assert uploaded.status_code == 200, uploaded.text
    data = uploaded.json()
    assert data['snapshot']['summary']['events_created'] == 1
    result = await client.get('/api/v1/open/yingyongbao',params={'huajun_id':'1'},headers=auth_header(read_key))
    assert result.status_code == 200, result.text
    assert result.json()['items'][0]['version'] == '2.0'
    events = await client.get('/api/v1/events',params={'source':'yingyongbao','event_type':'store_version_changed'},headers=headers)
    assert events.status_code == 200
    assert events.json()[0]['manual_import_id'] == data['snapshot']['id']
    opened = await client.get('/api/v1/open/events',params={'source':'yingyongbao'},headers=auth_header(read_key))
    assert opened.status_code == 400
    assert opened.json()['detail']['code'] == 'source_not_in_catalog_stream'
    repeat = await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',payload)},headers=headers)
    assert repeat.json()['duplicate'] is True
    invalid = await client.post('/api/v1/yingyongbao/imports',files={'file':('bad.xlsx',xlsx_bytes(conflicting=True))},headers=headers)
    assert invalid.status_code == 400
    assert (await client.get('/api/v1/open/yingyongbao',headers=auth_header(read_key))).json()['total'] == 1


@pytest.mark.asyncio
async def test_same_version_upstream_refresh_is_visible(harness, client):
    harness.application.include_router(router)
    harness.settings.bootstrap_workspace_slug = 'open-api'
    key = await harness.seed_key(scopes=['full'])
    result = await client.post('/api/v1/yingyongbao/imports',files={'file':('daily.xlsx',xlsx_bytes(same_version=True))},headers=auth_header(key))
    assert result.status_code == 200, result.text
    assert result.json()['snapshot']['summary']['events_created'] == 1
    events = (await client.get('/api/v1/events',params={'source':'yingyongbao'},headers=auth_header(key))).json()
    assert events[0]['old_version'] == events[0]['new_version'] == '2.0'
    assert 'upstream_updated_on' in events[0]['changed_fields']
