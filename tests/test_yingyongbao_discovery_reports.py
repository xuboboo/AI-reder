"""The operator discovery report is the import contract, not a manual list conversion."""
from pathlib import Path
from collections import Counter
import hashlib,io
import pytest
from openpyxl import load_workbook
from sqlalchemy import select,func
from test_open_api_v1 import harness,client  # noqa: F401
from test_yingyongbao_discoveries import feature  # noqa: F401
from app.models import DiscoveryEvent,EventType,StoreListing,YingyongbaoDiscovery,YingyongbaoImport
from app.services.yingyongbao_discoveries import parse_discovery_workbook,import_discovery_workbook

FIXTURE=Path(__file__).parent/'fixtures/yingyongbao_discovery_report_20261104.xlsx'
SOURCE_SHA='e1f00e3039dd45b11843b480a53be94240db15c39a4d91f212d250079a363e31'

def source():
    data=FIXTURE.read_bytes();assert hashlib.sha256(data).hexdigest()==SOURCE_SHA;return data

def mutate(edit):
    w=load_workbook(io.BytesIO(source()));edit(w);b=io.BytesIO();w.save(b);w.close();return b.getvalue()


def test_original_report_selects_five_and_preserves_384_baselines():
    parsed=parse_discovery_workbook(source())
    assert parsed.source_format=='android_discovery_report_v1'
    assert len(parsed.rows)==389 and len({r['package_name'] for r in parsed.rows})==389
    assert sum(r['announcement_eligible'] for r in parsed.rows)==5
    assert Counter(r['source_metadata']['source_status'] for r in parsed.rows)=={
        '今日新上架（高置信）':1,'今日首次发现（库外·今日更新）':2,'清单内今日新出现':2,'应用宝有·华军库无（存量）':384}
    assert all(r['source_metadata']['page_type']=='Android软件' for r in parsed.rows)
    assert sum(r['mapping'] is None for r in parsed.rows)==387
    assert sum(r['version'] is None for r in parsed.rows)==113
    assert sum(r['upstream_updated_on'] is None for r in parsed.rows)==48


async def test_original_report_import_keeps_stock_silent_and_source_types(db_session):
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(source()),FIXTURE.name)
    await db_session.commit()
    assert batch.summary['packages']==389 and batch.summary['announcement_packages']==5
    assert batch.summary['events_created']==5 and batch.summary['baseline_packages']==384
    assert batch.summary['mapping_type_overrides']==1
    events=(await db_session.scalars(select(DiscoveryEvent))).all()
    assert len(events)==5 and all(e.event_type==EventType.STORE_FIRST_SEEN for e in events)
    rows=(await db_session.scalars(select(YingyongbaoDiscovery))).all()
    assert Counter(r.status for r in rows)=={'new':5,'baseline':384}
    stock=next(r for r in rows if r.status=='baseline')
    listing=await db_session.get(StoreListing,stock.listing_id)
    assert not listing.raw_metadata.get('manual_discovery')
    assert listing.raw_metadata.get('manual_discovery_baseline')


async def test_original_report_api_reconciles_every_row_and_duplicate(feature,harness,client):
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':(FIXTURE.name,source())})
    assert response.status_code==200,response.text
    batch=response.json()['snapshot']
    events=(await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature,params={'limit':2000})).json()
    assert events['total']==5 and len(events['items'])==5
    assert Counter(i['source_status'] for i in events['items'])=={'今日新上架（高置信）':1,'今日首次发现（库外·今日更新）':2,'清单内今日新出现':2}
    assert all(i['page_type']=='Android软件' and i['upstream_updated_on']=='2026.11.4' for i in events['items'])
    assert sum(i['huajun_id'] is None and not i['huajun_mappings'] for i in events['items'])==3
    mapped=next(i for i in events['items'] if i['huajun_id']=='10086093')
    assert mapped['huajun_mappings'][0]['page_type']=='Android软件'
    page=(await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature,params={'format':'checks','limit':2000})).json()
    assert page['total']==389 and Counter(i['status'] for i in page['items'])=={'new':5,'baseline':384}
    book=load_workbook(io.BytesIO(source()),read_only=True)
    raw_rows=iter(book['全部核对结果'].values);headers=next(raw_rows)
    originals={r[2]:dict(zip(headers,r)) for r in raw_rows if any(v is not None for v in r)}
    book.close()
    for item in page['items']:
        raw=originals[item['package_name']]
        for field,column in {'app_name':'应用宝名称','version':'应用宝最新版本号',
                'baseline_version':'昨日版本号','upstream_updated_on':'应用宝更新时间',
                'source_status':'核对结果','page_type':'页面类型','detail_url':'应用宝URL'}.items():
            assert item[field]==raw[column],(item['package_name'],field,item[field],raw[column])
    evidence=await client.get(page['evidence']['content_url'],headers=feature);assert evidence.content==source()
    repeated=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('renamed.xlsx',source())})
    assert repeated.status_code==200 and repeated.json()['duplicate'] and repeated.json()['snapshot']['id']==batch['id']
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.manual_import_id==batch['id']))==5


async def test_event_ui_api_preserves_source_classification(feature,client):
    r=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':(FIXTURE.name,source())})
    assert r.status_code==200,r.text
    r=await client.get('/api/v1/events',headers=feature,params={'source':'yingyongbao','event_type':'store_first_seen'})
    assert r.status_code==200,r.text
    items=r.json();assert len(items)==5
    assert Counter(i['source_status'] for i in items)=={'今日新上架（高置信）':1,'今日首次发现（库外·今日更新）':2,'清单内今日新出现':2}
    assert all(i['source_page_type']=='Android软件' for i in items)


def edit_report(w,kind):
    today=w['今日新软件'];full=w['全部核对结果']
    if kind=='subset_omission':today.delete_rows(2);return
    if kind=='subset_version':today['G2']='9.0';return
    if kind=='stock_in_today':today.append([c.value for c in full[5]]);return
    if kind=='count':
        for row in w['核对汇总']:
            if row[0].value=='今日新上架（高置信）':row[1].value=2
        return
    if kind=='duplicate':full.append([c.value for c in full[2]]);return
    if kind=='mixed':w.create_sheet('新软件名单');return
    changes={'unknown_status':('J2','未知发现状态'),'wrong_type':('D2','移动电脑版'),
      'partial_id':('A2','12345'),'url_mismatch':('E2','https://sj.qq.com/appdetail/com.wrong.app'),
      'path_id':('C2','../../bad'),'formula':('G2','=1+1'),'numeric_version':('G2',1.0),
      'old_date':('I2','2026.11.3'),'missing_time':('I2',None),'baseline_in_today':('H2','0.9')}
    cell,value=changes[kind]
    for sheet in (today,full):sheet[cell]=value


@pytest.mark.parametrize('kind',['subset_omission','subset_version','stock_in_today','count','duplicate','mixed',
    'unknown_status','wrong_type','partial_id','url_mismatch','path_id','formula','numeric_version','old_date','missing_time','baseline_in_today'])
def test_report_validation_rejects_inconsistent_or_unsafe_source(kind):
    with pytest.raises(ValueError):parse_discovery_workbook(mutate(lambda w:edit_report(w,kind)))


async def test_report_source_type_does_not_allow_id_reassignment(feature,harness,client):
    def edit(w):
        for name in ('今日新软件','全部核对结果'):
            for row in w[name]:
                if row[0].value=='10086093':row[2].value='com.wrong.identity';row[4].value='https://sj.qq.com/appdetail/com.wrong.identity'
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':('wrong.xlsx',mutate(edit))})
    assert response.status_code==400 and '映射冲突' in response.text
    async with harness.maker() as session:assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==0


async def test_report_reimport_reuses_events_and_does_not_call_stock_announced(db_session):
    first,_=await import_discovery_workbook(db_session,parse_discovery_workbook(source()),'first.xlsx');await db_session.commit()
    changed=mutate(lambda w:w['核对汇总'].append(['备注','同一报告另存']))
    second,_=await import_discovery_workbook(db_session,parse_discovery_workbook(changed),'second.xlsx');await db_session.commit()
    assert second.summary['events_created']==0 and second.summary['already_announced']==5 and second.summary['baseline_packages']==384
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==5
    assert first.summary['events_created']==5


async def test_report_filter_paging_and_frozen_classification(feature,harness,client):
    r=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':(FIXTURE.name,source())});fixed=r.json()['snapshot']['id']
    url='/api/v1/open/yingyongbao/discoveries';params={'import_id':fixed,'format':'checks','source_status':'应用宝有·华军库无（存量）','limit':7}
    page=(await client.get(url,headers=feature,params=params)).json();assert page['total']==384 and page['has_more']
    seen=list(page['items'])
    while page['has_more']:
        page=(await client.get(url,headers=feature,params={**params,'cursor':page['next_cursor']})).json();seen.extend(page['items'])
    assert len(seen)==384 and len({i['package_name'] for i in seen})==384
    assert all(i['status']=='baseline' and not i['announcement_eligible'] for i in seen)
    opaque=next(i for i in seen if i['package_name']=='2345kantuwang');assert opaque['source_metadata']['identifier_kind']=='store_identifier'
    bad=await client.get(url,headers=feature,params={**params,'source_status':'今日新上架（高置信）','cursor':page['resume_cursor']});assert bad.status_code==400
    async with harness.maker() as session:
        listing=await session.scalar(select(StoreListing).where(StoreListing.source=='yingyongbao',StoreListing.store_item_id=='com.tencent.tmgp.rg.ljjy'))
        listing.name='Later name';listing.version_claimed='99.0';await session.commit()
    event=(await client.get(url,headers=feature,params={'import_id':fixed,'package_name':'com.tencent.tmgp.rg.ljjy'})).json()['items'][0]
    assert event['app_name']=='灵剑诀意' and event['new_version']=='1.0.1' and event['source_status']=='今日新上架（高置信）'
    assert (await client.get(url,headers=feature,params={'source_status':'未定义分类'})).status_code==422


def stock_only(w):
    w['今日新软件'].delete_rows(2,w['今日新软件'].max_row)
    full=w['全部核对结果']
    for row in range(full.max_row,1,-1):
        if full.cell(row,10).value!='应用宝有·华军库无（存量）':full.delete_rows(row)
    for row in w['核对汇总']:
        if row[0].value in ('今日新上架（高置信）','今日新上架（待确认）','今日首次发现（库外·今日更新）','清单内今日新出现'):row[1].value=0


async def test_valid_stock_only_report_records_baselines_without_announcements(db_session):
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(mutate(stock_only)),'stock.xlsx');await db_session.commit()
    assert batch.summary['events_created']==0 and batch.summary['announcement_packages']==0 and batch.summary['baseline_packages']==384
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==0


async def test_report_stock_unknown_version_then_auto_upgrade_keeps_provenance(db_session,monkeypatch):
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    monkeypatch.setattr(runner,'settings',runner.settings.model_copy(update={'yingyongbao_manual_import_only':False}))
    async def silent(*args,**kwargs):return 0
    monkeypatch.setattr(runner,'enqueue_event_notifications',silent)
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(source()),'report.xlsx');await db_session.commit()
    package='com.tencent.xsgryzq'
    for index,version in enumerate(('2.0','3.0','3.0','3.0')):
        await runner._upsert_item(db_session,CollectedItem(source='yingyongbao',store_item_id=package,name='Stock',version_claimed=version,
            raw_metadata={'detail_verified':True}),notify=True);await db_session.commit()
        if index==1:
            pending=await db_session.scalar(select(StoreListing).where(StoreListing.source=='yingyongbao',StoreListing.store_item_id==package))
            assert pending.version_claimed=='2.0' and pending.pending_version_bump['candidate']=='3.0'
            assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.listing_id==pending.id))==0
    listing=await db_session.scalar(select(StoreListing).where(StoreListing.source=='yingyongbao',StoreListing.store_item_id==package))
    assert listing.raw_metadata['manual_discovery_baseline']['import_id']==batch.id
    assert not listing.raw_metadata.get('manual_discovery')
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.listing_id==listing.id,DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN))==0
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.listing_id==listing.id,DiscoveryEvent.event_type==EventType.STORE_VERSION_CHANGED))==1


async def test_report_baseline_can_later_be_explicitly_announced_once(db_session):
    first,_=await import_discovery_workbook(db_session,parse_discovery_workbook(source()),'first.xlsx');await db_session.commit()
    def edit(w):
        full=w['全部核对结果'];values=None
        for row in full:
            if row[2].value=='com.tencent.tmgp.osgame':
                row[8].value='2026.11.4';row[9].value='今日首次发现（库外·今日更新）';values=[c.value for c in row]
        w['今日新软件'].append(values)
        for row in w['核对汇总']:
            if row[0].value=='今日首次发现（库外·今日更新）':row[1].value=3
            if row[0].value=='应用宝有·华军库无（安卓存量）':row[1].value=383
    second,_=await import_discovery_workbook(db_session,parse_discovery_workbook(mutate(edit)),'later.xlsx');await db_session.commit()
    assert second.summary['events_created']==1 and second.summary['already_announced']==5
    listing=await db_session.scalar(select(StoreListing).where(StoreListing.source=='yingyongbao',StoreListing.store_item_id=='com.tencent.tmgp.osgame'))
    assert listing.raw_metadata['manual_discovery']['import_id']==second.id
    assert listing.raw_metadata['manual_discovery_baseline']['import_id']==first.id


@pytest.mark.parametrize('cancel',[False,True])
async def test_report_failure_or_cancellation_rolls_back_389_rows(feature,harness,client,monkeypatch,cancel):
    import asyncio
    import app.yingyongbao_discovery_api as api
    original=api.import_discovery_workbook;reached=asyncio.Event()
    async def fail(*args,**kwargs):
        await original(*args,**kwargs);reached.set()
        if cancel:await asyncio.Event().wait()
        raise RuntimeError('injected report transaction failure')
    monkeypatch.setattr(api,'import_discovery_workbook',fail)
    task=asyncio.create_task(client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,files={'file':(FIXTURE.name,source())}))
    if cancel:
        await asyncio.wait_for(reached.wait(),15);task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
    else:
        with pytest.raises(RuntimeError,match='injected report'):await task
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==0
        assert await session.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==0
        assert await session.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source=='yingyongbao'))==0


async def test_report_read_key_cannot_import_and_report_template_is_available(feature,harness,client):
    from test_open_api_v1 import auth_header
    read=auth_header(await harness.seed_key(scopes=['catalog:read']))
    r=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=read,files={'file':(FIXTURE.name,source())});assert r.status_code==403
    r=await client.get('/api/v1/yingyongbao/discoveries/template',headers=feature,params={'format':'report'});assert r.status_code==200
    book=load_workbook(io.BytesIO(r.content),read_only=True)
    assert book.sheetnames==['核对汇总','今日新软件','全部核对结果']
    assert '页面类型独立' in book['核对汇总']['B3'].value;book.close()
    with pytest.raises(ValueError,match='空白模板'):parse_discovery_workbook(r.content)
    manual=await client.get('/api/v1/yingyongbao/discoveries/template',headers=feature)
    assert 'filename="yingyongbao-new-software-template.xlsx"' in manual.headers['content-disposition']



def test_incremental_metadata_migration_preserves_legacy_rows_and_is_idempotent():
    import importlib.util
    from sqlalchemy import create_engine,text,inspect
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    path=Path(__file__).resolve().parents[1]/'alembic/versions/20261104_0028_yingyongbao_discovery_metadata.py'
    spec=importlib.util.spec_from_file_location('discovery_metadata_migration',path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    engine=create_engine('sqlite://')
    try:
        with engine.begin() as conn:
            conn.execute(text('CREATE TABLE yingyongbao_discoveries (id VARCHAR(36) PRIMARY KEY, app_name VARCHAR(500) NOT NULL)'))
            conn.execute(text("INSERT INTO yingyongbao_discoveries VALUES ('legacy-id','Legacy app')"))
            with Operations.context(MigrationContext.configure(conn)):
                m.upgrade();m.upgrade()
            assert conn.execute(text('SELECT id,app_name,source_metadata FROM yingyongbao_discoveries')).one()==('legacy-id','Legacy app','{}')
            assert 'source_metadata' in {c['name'] for c in inspect(conn).get_columns('yingyongbao_discoveries')}
    finally:engine.dispose()


async def test_report_page_type_is_scoped_and_does_not_poison_manual_reference(db_session):
    from test_yingyongbao_discoveries import content
    await import_discovery_workbook(db_session,parse_discovery_workbook(source()),'report.xlsx');await db_session.commit()
    manual=content([('com.slanissue.apps.mobile.erge','贝瓦儿歌','7.7.5',None,None,'10086093','贝瓦儿歌儿童早教电脑版','移动电脑版')])
    batch,_=await import_discovery_workbook(db_session,parse_discovery_workbook(manual),'manual.xlsx')
    assert batch.summary['events_created']==0 and batch.summary['already_announced']==1



def test_blank_report_cannot_replace_a_real_discovery_snapshot():
    def empty(w):
        for name in ('今日新软件','全部核对结果'):w[name].delete_rows(2,w[name].max_row)
        for row in w['核对汇总']:
            if row[0].value in ('今日新上架（高置信）','今日新上架（待确认）','今日首次发现（库外·今日更新）','清单内今日新出现','应用宝有·华军库无（安卓存量）'):row[1].value=0
    with pytest.raises(ValueError,match='空'):
        parse_discovery_workbook(mutate(empty))


@pytest.mark.parametrize('column,value',[(8,'not-a-version'),(9,'2026.02.30'),(9,'2099.01.01')])
async def test_invalid_stock_observation_does_not_replace_import(feature,harness,client,column,value):
    first=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,
        files={'file':(FIXTURE.name,source())})
    assert first.status_code==200,first.text
    before=(await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature)).json()
    def invalid(w):
        sheet=w['全部核对结果']
        number=next(i for i in range(2,sheet.max_row+1)
            if sheet.cell(i,10).value=='应用宝有·华军库无（存量）')
        sheet.cell(number,column).value=value
    response=await client.post('/api/v1/yingyongbao/discoveries/imports',headers=feature,
        files={'file':('invalid-stock.xlsx',mutate(invalid))})
    assert response.status_code==400,response.text
    after=(await client.get('/api/v1/open/yingyongbao/discoveries',headers=feature)).json()
    assert after['snapshot']==before['snapshot'] and after['items']==before['items']
    async with harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(YingyongbaoImport))==1
        assert await session.scalar(select(func.count()).select_from(YingyongbaoDiscovery))==389
