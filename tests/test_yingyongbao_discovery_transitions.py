"""Cross-batch identity and pinned-stream transition regressions."""
import pytest
from sqlalchemy import select, func
from test_open_api_v1 import harness, client  # noqa: F401
from test_yingyongbao_discoveries import feature, content  # noqa: F401
from test_yingyongbao_corrected import corrected_bytes
from test_yingyongbao_daily import record
from app.models import YingyongbaoImport
from app.services.yingyongbao_discoveries import import_discovery_workbook, parse_discovery_workbook
from app.services.yingyongbao_daily import import_daily_workbook, parse_daily_workbook
from app.services.yingyongbao_page_types import load_reference


def reference_identity():
    package, mappings = next(iter(load_reference()['package_mappings'].items()))
    return package, mappings[0]


async def test_bundled_mapping_page_type_is_enforced_without_daily_import(db_session):
    package, mapping = reference_identity()
    wrong = '移动电脑版' if mapping['page_type'] != '移动电脑版' else 'Android软件'
    data = content([(package, 'App', '1.0', None, None, mapping['huajun_id'], 'App', wrong)])
    with pytest.raises(ValueError, match='映射冲突'):
        await import_discovery_workbook(db_session, parse_discovery_workbook(data), 'bad.xlsx')
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoImport)) == 0


async def test_zero_padded_known_id_cannot_be_reassigned(db_session):
    _, mapping = reference_identity()
    data = content([('com.deepaudit.wrong', 'Wrong', '1.0', None, None, '00'+mapping['huajun_id'], 'Wrong', mapping['page_type'])])
    with pytest.raises(ValueError, match='映射冲突'):
        await import_discovery_workbook(db_session, parse_discovery_workbook(data), 'bad.xlsx')


@pytest.mark.parametrize('package,kind', [('com.deepaudit.other','Android软件'), ('com.deepaudit.first','移动电脑版')])
async def test_prior_discovery_mapping_cannot_be_reassigned_across_files(db_session, package, kind):
    first = content([('com.deepaudit.first','First','1.0',None,None,'990000001','First','Android软件')])
    await import_discovery_workbook(db_session,parse_discovery_workbook(first),'first.xlsx')
    await db_session.commit()
    second = content([(package,'Next','1.0',None,None,'990000001','Next',kind)],salt='second')
    with pytest.raises(ValueError,match='映射冲突'):
        await import_discovery_workbook(db_session,parse_discovery_workbook(second),'second.xlsx')
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoImport)) == 1


async def test_latest_full_authority_can_correct_prior_discovery_identity(db_session):
    first=content([('com.deepaudit.old','Old','1.0',None,None,'990000001','Old','Android软件')])
    await import_discovery_workbook(db_session,parse_discovery_workbook(first),'old.xlsx')
    await db_session.commit()
    await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('990000001',package='com.deepaudit.correct')])),'authority.xlsx')
    await db_session.commit()
    fixed=content([('com.deepaudit.correct','Correct','2.0',None,None,'990000001','Correct','Android软件')])
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(fixed),'fixed.xlsx')
    assert batch.summary['events_created']==1


async def test_fixed_import_checkpoint_can_resume_without_leaking_later_batches(feature,client):
    url='/api/v1/open/yingyongbao/discoveries'
    first=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('first.xlsx',content([('com.deepaudit.a','A'),('com.deepaudit.b','B')]))})
    fixed=first.json()['snapshot']['id']
    await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('later.xlsx',content([('com.deepaudit.c','C')]))})
    page=(await client.get(url,headers=feature,params={'import_id':fixed,'limit':1})).json()
    second=(await client.get(url,headers=feature,params={'import_id':fixed,'limit':1,'cursor':page['next_cursor']})).json()
    assert second['items'][0]['package_name']=='com.deepaudit.b' and not second['has_more']
    for _ in range(2):
        response=await client.get(url,headers=feature,params={'import_id':fixed,'cursor':second['resume_cursor']})
        assert response.status_code==200,response.text
        caught=response.json()
        assert not caught['items'] and not caught['has_more'] and caught['snapshot']['id']==fixed
        assert caught['resume_cursor']==second['resume_cursor']


async def test_import_id_filter_is_bound_to_signed_cursor(feature,client):
    url='/api/v1/open/yingyongbao/discoveries'
    r=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('first.xlsx',content([('com.deepaudit.a','A'),('com.deepaudit.b','B')]))})
    fixed=r.json()['snapshot']['id']
    global_page=(await client.get(url,headers=feature,params={'cursor':'start','limit':1})).json()
    fixed_page=(await client.get(url,headers=feature,params={'import_id':fixed,'limit':1})).json()
    for params in [{'cursor':global_page['next_cursor'],'import_id':fixed}, {'cursor':fixed_page['next_cursor']}]:
        response=await client.get(url,headers=feature,params=params)
        assert response.status_code==400,response.text


async def test_stale_collector_session_cannot_erase_later_manual_provenance(harness,monkeypatch):
    from app.models import StoreListing
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    async def silent(*args,**kwargs):return 0
    monkeypatch.setattr(runner,'enqueue_event_notifications',silent)
    async with harness.maker() as owner:
        owner.add(StoreListing(source='yingyongbao',store_item_id='com.deepaudit.stale',name='Stale',normalized_name='stale',
            version_claimed='1.0',content_fingerprint='seed',raw_metadata={}))
        await owner.commit()
    async with harness.maker() as worker:
        cached=await worker.scalar(select(StoreListing).where(StoreListing.store_item_id=='com.deepaudit.stale'))
        await worker.commit()  # Retain the ORM identity while releasing the old transaction.
        async with harness.maker() as owner:
            data=content([('com.deepaudit.stale','Stale','1.0')])
            batch,_=await import_discovery_workbook(owner,parse_discovery_workbook(data),'operator.xlsx')
            await owner.commit();batch_id=batch.id
        assert not cached.raw_metadata.get('manual_discovery')
        await runner._upsert_item(worker,CollectedItem(source='yingyongbao',store_item_id='com.deepaudit.stale',
            name='Stale',version_claimed='1.0',raw_metadata={'detail_verified':True}),notify=True)
        await worker.commit()
    async with harness.maker() as owner:
        actual=await owner.scalar(select(StoreListing).where(StoreListing.store_item_id=='com.deepaudit.stale'))
        assert actual.raw_metadata.get('manual_discovery',{}).get('import_id')==batch_id
        assert actual.raw_metadata.get('first_seen_announced') is True
        assert actual.raw_metadata.get('manual_daily_version_baseline',{}).get('version')=='1.0'


async def test_legacy_zero_padded_discovery_identity_is_still_protected(db_session):
    from app.models import YingyongbaoDiscoveryMapping
    first=content([('com.deepaudit.legacy','Legacy','1.0',None,None,'990000002','Legacy','Android软件')])
    await import_discovery_workbook(db_session,parse_discovery_workbook(first),'legacy.xlsx')
    await db_session.commit()
    mapping=await db_session.scalar(select(YingyongbaoDiscoveryMapping))
    mapping.huajun_id='00990000002'  # Simulate a snapshot accepted before ID normalization.
    await db_session.commit()
    conflicting=content([('com.deepaudit.other','Other','1.0',None,None,'990000002','Other','Android软件')])
    with pytest.raises(ValueError,match='映射冲突'):
        await import_discovery_workbook(db_session,parse_discovery_workbook(conflicting),'conflicting.xlsx')


async def test_zero_padded_authority_id_is_still_protected(db_session):
    await import_daily_workbook(db_session,parse_daily_workbook(corrected_bytes([record('00990000005',package='com.deepaudit.authority')])),'authority.xlsx')
    await db_session.commit()
    conflicting=content([('com.deepaudit.other','Other','1.0',None,None,'990000005','Other','Android软件')])
    with pytest.raises(ValueError,match='映射冲突'):
        await import_discovery_workbook(db_session,parse_discovery_workbook(conflicting),'conflicting.xlsx')


async def test_legacy_padded_mapping_filter_keeps_original_evidence(feature,harness,client):
    from app.models import YingyongbaoDiscoveryMapping
    data=content([('com.deepaudit.filter','Filter','1.0',None,None,'990000006','Filter','Android软件'),
                  ('com.deepaudit.filter','Filter','1.0',None,None,'990000007','Filter PC','移动电脑版')])
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('original.xlsx',data)})
    fixed=response.json()['snapshot']['id']
    async with harness.maker() as session:
        row=await session.scalar(select(YingyongbaoDiscoveryMapping).where(YingyongbaoDiscoveryMapping.huajun_id=='990000007'))
        row.huajun_id='00990000007';await session.commit()
    for hid in ['990000007','00990000007']:
        response=await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature,params={'import_id':fixed,'huajun_id':hid})
        assert response.status_code==200,response.text
        page=response.json();assert page['total']==1
        assert page['items'][0]['huajun_id']=='00990000007' and page['items'][0]['page_type']=='移动电脑版'


async def test_valid_bundled_identity_accepts_normalized_id_without_inventing_facts(db_session):
    package,mapping=reference_identity()
    data=content([(package,'Valid','1.0',None,None,'00'+mapping['huajun_id'],'Valid',mapping['page_type'])])
    parsed=parse_discovery_workbook(data)
    assert parsed.rows[0]['mapping']['huajun_id']==mapping['huajun_id']
    batch,_=await import_discovery_workbook(db_session,parsed,'valid.xlsx')
    assert batch.summary['events_created']==1 and batch.summary['mapping_rows']==1


def test_padded_and_canonical_ids_cannot_conflict_inside_one_workbook():
    data=content([('com.deepaudit.a','A','1.0',None,None,'990000008','A','Android软件'),
                  ('com.deepaudit.b','B','1.0',None,None,'00990000008','B','Android软件')])
    with pytest.raises(ValueError,match='同一华军ID映射冲突'):parse_discovery_workbook(data)


async def test_previous_unpinned_signed_cursor_remains_valid(feature,harness,client):
    import hashlib,json
    from app.yingyongbao_discovery_api import token
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('first.xlsx',content([('com.deepaudit.a','A'),('com.deepaudit.b','B')]))})
    fixed=response.json()['snapshot']['id']
    fingerprint=hashlib.sha256(json.dumps(['discoveries-v1','events',None,None,'None'],separators=(',',':')).encode()).hexdigest()
    old=token(fixed,'com.deepaudit.a',fingerprint,harness.settings.app_secret_key)
    page=await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature,params={'cursor':old})
    assert page.status_code==200,page.text
    assert [i['package_name'] for i in page.json()['items']]==['com.deepaudit.b']


async def test_previous_padded_filter_checkpoint_remains_valid(feature,harness,client):
    import hashlib,json
    from app.yingyongbao_discovery_api import token
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('first.xlsx',content())})
    fixed=response.json()['snapshot']['id']
    fingerprint=hashlib.sha256(json.dumps(['discoveries-v1','events',None,'00990000009','None'],separators=(',',':')).encode()).hexdigest()
    old=token(fixed,'',fingerprint,harness.settings.app_secret_key,checkpoint=True)
    response=await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature,params={'cursor':old,'huajun_id':'00990000009'})
    assert response.status_code==200,response.text
    assert response.json()['resume_cursor']==old and not response.json()['items']


@pytest.mark.parametrize('fast',[False,True])
async def test_legacy_daily_proof_is_not_replaced_by_stale_detail(db_session,monkeypatch,fast):
    from datetime import timedelta
    from app.models import StoreListing
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    from app.services.normalization import stable_fingerprint
    from test_yingyongbao_daily import workbook,DAY
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    await import_daily_workbook(db_session,workbook([record(version='2.0')]),'old.xlsx');await db_session.commit()
    listing=await db_session.scalar(select(StoreListing));stale=dict(listing.raw_metadata)
    latest,_=await import_daily_workbook(db_session,workbook([record(version='3.0')],DAY+timedelta(days=1)),'new.xlsx')
    await db_session.commit()
    assert not listing.raw_metadata.get('mapping_revision') and not listing.raw_metadata.get('manual_discovery')
    item=CollectedItem(source='yingyongbao',store_item_id=listing.store_item_id,name=listing.name if fast else 'Updated detail',
        version_claimed='3.0',raw_metadata={**stale,'detail_verified':True})
    if fast:
        listing.content_fingerprint=stable_fingerprint(runner._fingerprint_view(runner._item_payload(item),listing))
        await db_session.commit()
    await runner._upsert_item(db_session,item,notify=False);await db_session.commit()
    assert listing.raw_metadata['manual_daily_check']['import_id']==latest.id
    assert listing.raw_metadata['manual_daily_version_baseline']['version']=='3.0'
