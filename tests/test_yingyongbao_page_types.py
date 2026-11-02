"""Each Huajun ID has its own type, including existing nine-column imports."""
import gzip
import io
import json

import pytest
from openpyxl import Workbook
from sqlalchemy import select, func

from test_yingyongbao_api_contract import client  # noqa: F401
from test_yingyongbao_daily import record, seed, workbook
from app.models import StoreListing, DiscoveryEvent, YingyongbaoCheck
from app.services.yingyongbao_daily import import_daily_workbook
from app.services import yingyongbao_page_types as types
from scripts.build_yingyongbao_page_types import parse_page_types, build_reference
from scripts.verify_yingyongbao_page_types import validate_item


def source_bytes(rows, header=('华军ID','页面类型')):
    book=Workbook();sheet=book.active;sheet.append(header)
    for row in rows:sheet.append(row)
    result=io.BytesIO();book.save(result);book.close()
    return result.getvalue()


@pytest.fixture
def mapped(monkeypatch):
    mapping={'1':'安卓','2':'移动电脑版'}
    monkeypatch.setattr(types,'load_page_types',lambda:mapping)
    return mapping


def test_source_validation_and_reproducible_atomic_reference(tmp_path):
    payload=source_bytes([(1,'安卓'),('2','移动电脑版')])
    output=tmp_path/'types.json.gz'
    result=build_reference(payload,output)
    before=output.read_bytes()
    assert result['mapping_count']==2
    assert json.loads(gzip.decompress(before))['page_types']=={'1':'安卓','2':'移动电脑版'}
    build_reference(payload,output)
    assert output.read_bytes()==before
    with pytest.raises(ValueError,match='重复'):
        build_reference(source_bytes([(1,'安卓'),(1,'移动电脑版')]),output)
    assert output.read_bytes()==before and not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('rows',[
    [(True,'安卓')],[(0,'安卓')],[(-1,'安卓')],[(1.5,'安卓')],
    [('=1+1','安卓')],[(1,'=1+1')],[(1,'Windows')],[(1,None)],
    [(1,'安卓'),(1,'安卓')],[],[(1,'安卓','extra')],
])
def test_invalid_reference_is_rejected(rows):
    with pytest.raises(ValueError):parse_page_types(source_bytes(rows))


def test_registry_failure_is_not_silently_treated_as_unknown(tmp_path,monkeypatch):
    types.load_page_types.cache_clear()
    types.load_reference.cache_clear()
    monkeypatch.setattr(types,'REGISTRY_PATH',tmp_path/'missing.gz')
    with pytest.raises(types.PageTypeRegistryError):types.load_page_types()
    (tmp_path/'missing.gz').write_bytes(gzip.compress(b'{"schema_version":1,"mapping_count":2,"page_types":{"1":"x","1":"y"}}'))
    with pytest.raises(types.PageTypeRegistryError):types.load_page_types()
    types.load_page_types.cache_clear()
    types.load_reference.cache_clear()


def test_shipped_reference_matches_operator_counts_and_example_types():
    mapping=types.load_page_types()
    assert len(mapping)==52918
    assert sum(v=='Android软件' for v in mapping.values())==30116
    assert sum(v=='移动电脑版' for v in mapping.values())==22802
    assert types.page_type_for('20271528')=='Android软件'
    assert types.page_type_for('unlisted-id')=='未注明'


def test_deployment_verifier_rejects_shared_type_for_different_ids(mapped):
    item={'huajun_id':'1','page_type':'安卓','upstream_updated_on':None,'huajun_ids':['1','2'],
        'huajun_mappings':[{'huajun_id':'1','page_type':'安卓'},{'huajun_id':'2','page_type':'安卓'}]}
    with pytest.raises(AssertionError,match='per-ID'):
        validate_item(item,events=False)
    item['huajun_mappings'][1]['page_type']='移动电脑版'
    validate_item(item,events=False)


async def test_each_mapping_has_its_own_type_in_both_formats(client,db_session,mapped):
    await seed(db_session)
    batch,_=await import_daily_workbook(db_session,workbook([record(),record('2')]),'legacy-nine-column.xlsx')
    await db_session.commit()
    checks=(await client.get('/api/v1/open/yingyongbao')).json()['items']
    assert [(x['huajun_id'],x['page_type']) for x in checks]==[('1','安卓'),('2','移动电脑版')]
    expected=[{'huajun_id':'1','huajun_name':'测试应用','page_type':'安卓'},
              {'huajun_id':'2','huajun_name':'测试应用','page_type':'移动电脑版'}]
    merged=(await client.get('/api/v1/open/yingyongbao',params={'dedupe':'package'})).json()['items'][0]
    assert merged['huajun_mappings']==expected
    event=(await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()['items'][0]
    assert event['page_type']=='安卓'
    assert event['huajun_mappings']==event['listing']['huajun_mappings']==expected
    assert event['manual_import_id']==batch.id
    filtered=(await client.get('/api/v1/open/yingyongbao',params={'format':'events','huajun_id':'2'})).json()['items'][0]
    assert filtered['page_type']=='移动电脑版' and filtered['huajun_mappings']==expected[1:]
    listing=await db_session.scalar(select(StoreListing))
    assert listing.huajun_mappings==expected
    assert (await import_daily_workbook(db_session,workbook([record(),record('2')]),'duplicate.xlsx'))[1]
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==1


async def test_legacy_reads_do_not_depend_on_mutable_listing_types_or_write_events(client,db_session,mapped):
    await seed(db_session)
    batch,_=await import_daily_workbook(db_session,workbook([record()]),'old.xlsx')
    await db_session.commit()
    listing=await db_session.scalar(select(StoreListing))
    listing.raw_metadata={'huajun_mappings':[{'huajun_id':'1','huajun_name':'old','page_type':'未注明'}]}
    listing.version_claimed='99.0'
    await db_session.commit()
    item=(await client.get('/api/v1/open/yingyongbao',params={'import_id':batch.id,'format':'events'})).json()['items'][0]
    assert item['page_type']=='安卓' and item['new_version']=='2.0'
    assert item['listing']['huajun_mappings'][0]['page_type']=='安卓'
    assert listing.raw_metadata['huajun_mappings'][0]['page_type']=='未注明'
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent))==1
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoCheck))==1


async def test_unknown_id_does_not_borrow_another_type_and_ambiguous_mapping_stays_excluded(client,db_session,mapped):
    await seed(db_session)
    bad=record('3');bad['huajun_name']='不相关的软件'
    await import_daily_workbook(db_session,workbook([record(),record('999'),bad]),'mixed.xlsx')
    await db_session.commit()
    event=(await client.get('/api/v1/open/yingyongbao',params={'format':'events'})).json()['items'][0]
    assert event['huajun_ids']==['1','999']
    assert [x['page_type'] for x in event['huajun_mappings']]==['安卓','未注明']
    checks=(await client.get('/api/v1/open/yingyongbao')).json()['items']
    assert next(x for x in checks if x['huajun_id']=='3')['mapping_status']=='ambiguous'


async def test_missing_registry_returns_actionable_503(client,db_session,mapped,monkeypatch):
    await seed(db_session)
    await import_daily_workbook(db_session,workbook([record()]),'before-failure.xlsx')
    await db_session.commit()
    def unavailable():raise types.PageTypeRegistryError('internal path must not leak')
    monkeypatch.setattr(types,'load_page_types',unavailable)
    import app.yingyongbao_api as api
    monkeypatch.setattr(api,'load_page_types',unavailable)
    for params in ({},{'format':'events'}):
        response=await client.get('/api/v1/open/yingyongbao',params=params)
        assert response.status_code==503
        assert response.json()['detail']['code']=='page_type_registry_unavailable'
        assert 'internal path' not in response.text
