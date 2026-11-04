"""Third audit: authentication, proof integrity, filter and mapping boundaries."""
import pytest
from sqlalchemy import select,func

from test_yingyongbao_discoveries import feature,content  # noqa: F401
from test_open_api_v1 import harness,client,auth_header  # noqa: F401
from test_yingyongbao_corrected import corrected_bytes
from test_yingyongbao_daily import record
from app.models import User,UserRole,YingyongbaoDiscovery,YingyongbaoImport,DiscoveryEvent
from app.services.yingyongbao_daily import parse_daily_workbook,import_daily_workbook
from app.services.yingyongbao_discoveries import parse_discovery_workbook,import_discovery_workbook
from app.yingyongbao_api import MAX_MULTIPART_BYTES


async def test_viewer_full_key_cannot_import_shared_discoveries(feature,harness,client):
    async with harness.maker() as session:
        owner=await session.get(User,harness.owner_id);owner.role=UserRole.VIEWER;await session.commit()
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content())},headers=feature)
    assert response.status_code in {401,403}


async def test_revoked_key_and_bad_header_cannot_read_discoveries(feature,harness,client):
    from app.models import ApiKey
    async with harness.maker() as session:
        for key in (await session.scalars(select(ApiKey))).all():key.is_active=False
        await session.commit()
    assert (await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature)).status_code==401
    assert (await client.get('/api/v1/open/yingyongbao/discoveries',headers={'X-API-Key':'psr_invalid'})).status_code==401


async def test_discovery_upload_request_limit_is_enforced_before_body(feature,client):
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',content=b'x',
        headers={**feature,'Content-Length':str(MAX_MULTIPART_BYTES+1),'Content-Type':'multipart/form-data; boundary=x'})
    assert response.status_code==413


async def test_authoritative_id_cannot_be_reassigned_by_discovery_list(feature,harness,client):
    async with harness.maker() as session:
        await import_daily_workbook(session,parse_daily_workbook(corrected_bytes([record('1')])),'authority.xlsx')
        await session.commit()
    data=content([('com.audit.new','App','1.0',None,None,'1','测试应用','Android软件')])
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',data)},headers=feature)
    assert response.status_code==400 and '映射冲突' in response.text
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==0
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==1


async def test_latest_operator_mapping_authority_supersedes_stale_bundled_reference(db_session,monkeypatch):
    import app.services.yingyongbao_discoveries as service
    await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('1')])),'authority.xlsx')
    await db_session.commit()
    monkeypatch.setattr(service,'mapping_pair_valid',lambda *args:False)
    data=content([('com.example.app','测试应用','2.0',None,None,'1','测试应用','Android软件')])
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(data),'new.xlsx')
    assert batch.summary['events_created']==1


async def test_discovery_filters_share_total_paging_basis_and_escaped_sql(feature,client):
    rows=[(f'com.audit.app{i}',f'App {i}') for i in range(3)]
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content(rows))},headers=feature)
    assert response.status_code==200,response.text
    url='/api/v1/open/yingyongbao/discoveries'
    page=(await client.get(url,params={'format':'checks','limit':1},headers=feature)).json()
    assert page['total']==3 and len(page['items'])==1
    changed=await client.get(url,params={'cursor':page['next_cursor'],'format':'events'},headers=feature)
    assert changed.status_code==400
    for key in ['package_name','huajun_id']:
        result=await client.get(url,params={key:"' OR 1=1 --"},headers=feature)
        assert result.status_code==200 and result.json()['total']==0
    last=(await client.get(url,params={'offset':2,'limit':1},headers=feature)).json()
    assert last['total']==3 and not last['has_more'] and last['items'][0]['package_name']=='com.audit.app2'


async def test_archive_failure_is_retryable_without_partial_discoveries(feature,harness,client,monkeypatch):
    import app.yingyongbao_discovery_api as api
    original=api.archive_daily_workbook
    def reject(*args,**kwargs):raise OSError('injected archive outage')
    monkeypatch.setattr(api,'archive_daily_workbook',reject)
    with pytest.raises(OSError,match='archive outage'):
        await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content())},headers=feature)
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.manual_import_id.is_not(None)))==0
    monkeypatch.setattr(api,'archive_daily_workbook',original)
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',files={'file':('new.xlsx',content())},headers=feature)
    assert response.status_code==200 and not response.json()['duplicate']
