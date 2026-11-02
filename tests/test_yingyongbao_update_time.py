"""Workbook update dates are observations, independent of import/event clocks."""
from datetime import datetime

import pytest
from sqlalchemy import select

from test_yingyongbao_api_contract import client  # noqa: F401
from test_yingyongbao_daily import record, seed, workbook
from test_yingyongbao_corrected import corrected_bytes
from app.models import DiscoveryEvent, YingyongbaoCheck
from app.services.yingyongbao_daily import import_daily_workbook, parse_daily_workbook
from app.timeutil import ensure_utc
from scripts.verify_yingyongbao_page_types import validate_item


@pytest.mark.parametrize('query',[
    {'format':'checks','limit':1},
    {'format':'checks','dedupe':'package'},
    {'format':'events'},
    {'format':'events','huajun_id':'2'},
])
@pytest.mark.parametrize('updated_on',['2026.10.29',None])
async def test_workbook_update_time_survives_all_response_shapes(client,db_session,query,updated_on):
    await seed(db_session)
    rows=[record('1'),record('2')]
    for r in rows:r['upstream_updated_on']=updated_on
    rows[1]['page_type']='移动电脑版'
    parsed=parse_daily_workbook(corrected_bytes(rows))
    assert all(r['upstream_updated_on']==updated_on for r in parsed.rows)
    await import_daily_workbook(db_session,parsed,'dates.xlsx')
    await db_session.commit()
    params=dict(query);seen=set()
    while True:
        response=await client.get('/api/v1/open/yingyongbao',params=params)
        assert response.status_code==200
        data=response.json()
        assert data['snapshot']['checked_at']
        for item in data['items']:
            assert 'upstream_updated_on' in item
            assert item['upstream_updated_on']==updated_on
            assert item['id'] not in seen
            seen.add(item['id'])
        if not data['has_more']:break
        params['cursor']=data['next_cursor']
    assert len(seen)==(2 if query['format']=='checks' and not query.get('dedupe') else 1)


async def test_reused_event_takes_corrected_workbook_date_without_rewriting_original_fact(client,db_session):
    await seed(db_session)
    old,_=await import_daily_workbook(db_session,workbook([record()]),'original.xlsx')
    await db_session.commit()
    event=await db_session.scalar(select(DiscoveryEvent))
    event_id,event_time=event.id,ensure_utc(event.created_at)
    corrected=record('2');corrected['upstream_updated_on']='2026.10.28'
    batch,_=await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([corrected])),'corrected.xlsx')
    await db_session.commit()
    assert batch.summary['events_reused']==1 and batch.summary['events_created']==0
    data=(await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()
    item=data['items'][0]
    assert item['id']==event_id and item['upstream_updated_on']=='2026.10.28'
    assert datetime.fromisoformat(item['created_at'].replace('Z','+00:00'))==event_time
    original=await db_session.scalar(select(YingyongbaoCheck).where(YingyongbaoCheck.import_id==old.id))
    assert original.upstream_updated_on=='2026.10.29'


def verifier_item():
    return {'huajun_id':'1','package_name':'com.test.app','page_type':'未注明','huajun_ids':['1'],
        'huajun_mappings':[{'huajun_id':'1','page_type':'未注明'}]}


def test_verifier_rejects_missing_update_time():
    with pytest.raises(AssertionError,match='update time'):
        validate_item(verifier_item(),events=False)


@pytest.mark.parametrize('value',[None,'2026.10.30','2026-10-29T00:00:00Z'])
def test_verifier_rejects_date_substitution(value):
    item={**verifier_item(),'upstream_updated_on':value}
    observations={('1','com.test.app'):{'upstream_updated_on':'2026.10.29'}}
    with pytest.raises(AssertionError,match='update time'):
        validate_item(item,events=False,observations=observations)


@pytest.mark.parametrize('response_date,exit_code',[('2026.10.30',0),('2026.10.29',1)])
def test_http_verifier_uses_current_observation_evidence_not_older_mapping_reference(tmp_path,monkeypatch,response_date,exit_code):
    import hashlib
    import io
    import json
    import secrets
    import sys
    from uuid import uuid4
    import httpx
    from openpyxl import Workbook
    import scripts.verify_yingyongbao_page_types as verifier
    from app.services.yingyongbao_daily import HEADERS

    reference_content=corrected_bytes([record('1')])
    reference=parse_daily_workbook(reference_content)
    row=record('1');row['upstream_updated_on']='2026.10.30'
    book=Workbook();sheet=book.active;sheet.title='核对汇总'
    sheet.append(['核对（2026.10.30 08:00-08:30）'])
    sheet.append(['核对基准日期','2026.10.30'])
    sheet=book.create_sheet('全部核对结果');sheet.append(HEADERS)
    sheet.append([row['huajun_id'],row['huajun_name'],row['package_name'],row['detail_url'],row['app_name'],
        row['version'],row['baseline_version'],row['upstream_updated_on'],'今日有更新/升级'])
    out=io.BytesIO();book.save(out);book.close();observation_content=out.getvalue()
    observation=parse_daily_workbook(observation_content)
    snapshot_id,reference_id=str(uuid4()),str(uuid4())
    def evidence(batch,content):
        return {'id':batch,'sha256':hashlib.sha256(content).hexdigest(),
            'content_url':f'/soft/api/v1/open/yingyongbao/imports/{batch}/content'}
    current_evidence=evidence(snapshot_id,observation_content)
    mapping_evidence=evidence(reference_id,reference_content)
    downloaded=[]
    mappings=[{'huajun_id':'1','huajun_name':row['huajun_name'],'page_type':'Android软件'}]
    def handler(request):
        if request.url.path.endswith('/content'):
            downloaded.append(request.url.path)
            content=observation_content if snapshot_id in request.url.path else reference_content
            return httpx.Response(200,content=content)
        item={'id':'record','huajun_id':'1','huajun_ids':['1'],'package_name':row['package_name'],
            'page_type':'Android软件','huajun_mappings':mappings,'upstream_updated_on':response_date}
        if request.url.params.get('format')=='events':item['listing']={'huajun_mappings':mappings}
        return httpx.Response(200,json={'snapshot':{'id':snapshot_id},'items':[item],'total':1,
            'has_more':False,'next_cursor':None,'mapping_revision':reference.mapping_revision,
            'evidence':current_evidence,'mapping_reference':mapping_evidence})
    original_client=httpx.Client
    monkeypatch.setattr(verifier.httpx,'Client',lambda *args,**kwargs:original_client(*args,**kwargs,transport=httpx.MockTransport(handler)))
    monkeypatch.setenv('RADAR_API_KEY',secrets.token_urlsafe(32))
    report=tmp_path/'verification.json'
    monkeypatch.setattr(sys,'argv',['verify','--base-url','https://audit.example.com/soft','--full-checks','--report',str(report)])
    assert verifier.main()==exit_code
    result=json.loads(report.read_text(encoding='utf-8'))
    assert result['observation_source_sha256']==observation.sha256!=reference.sha256
    assert len(downloaded)==2
    if exit_code==0:
        assert result['status']=='passed' and all(x['update_times_match_workbook'] for x in result['checks'])
    else:
        assert result['status']=='failed' and 'update time differs' in result['error']
