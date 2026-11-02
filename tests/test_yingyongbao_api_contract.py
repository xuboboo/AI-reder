"""Reported client failures, using isolated imports and the actual HTTP route."""
from uuid import uuid4
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.db import get_session
from app.security import get_open_api_key
from app.yingyongbao_api import router
from tests.test_yingyongbao_daily import DAY, record, seed, workbook
from app.services.yingyongbao_daily import import_daily_workbook
from app.timeutil import ensure_utc


def test_version_normalization_preserves_build_parentheses():
    from app.services.yingyongbao_daily import daily_version
    assert daily_version(' Ｖ１.２.３(456) ') == '1.2.3(456)'


@pytest.fixture
async def client(db_session):
    app = FastAPI()
    app.include_router(router)
    async def session():
        yield db_session
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.parametrize("cursor", [str(uuid4()), "yyb:" + str(uuid4())])
async def test_unknown_well_formed_cursor_rejected_even_without_snapshot(client, cursor):
    response = await client.get('/api/v1/open/yingyongbao', params={'cursor': cursor})
    assert response.status_code == 400


async def test_event_pagination_pins_snapshot_binds_filters_and_resumes(client, db_session):
    await seed(db_session)
    batch, _ = await import_daily_workbook(db_session, workbook([
        record(str(n), package=f'com.test.app{n}') for n in range(5)
    ]), 'first.xlsx')
    await db_session.commit()
    params = {'format': 'events', 'limit': 2}
    first = (await client.get('/api/v1/open/yingyongbao', params=params)).json()
    assert first['has_more'] and first['next_cursor']
    assert first['resume_cursor'] == first['next_cursor']
    seen = [row['id'] for row in first['items']]
    page = first
    while page['has_more']:
        page = (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': page['next_cursor']})).json()
        seen.extend(row['id'] for row in page['items'])
    assert len(seen) == len(set(seen)) == batch.summary['events_created'] == 5
    assert page['resume_cursor'] == page['latest_cursor']
    changed = await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': first['next_cursor'], 'package_name': 'other'})
    assert changed.status_code == 400
    tampered = await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': first['next_cursor'] + 'x'})
    assert tampered.status_code == 400


async def test_event_identity_timestamp_evidence_and_summary_follow_stored_events(client, db_session):
    from sqlalchemy import select
    from app.models import DiscoveryEvent
    await seed(db_session)
    batch, _ = await import_daily_workbook(db_session, workbook([record(), record('2')]), 'first.xlsx')
    await db_session.commit()
    event = await db_session.scalar(select(DiscoveryEvent))
    page = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()
    item = page['items'][0]
    assert item['id'] == event.id
    assert item['created_at'].startswith(str(event.created_at.date()))
    from datetime import datetime
    assert datetime.fromisoformat(item['created_at'].replace('Z', '+00:00')) == ensure_utc(event.created_at)
    assert item['evidence_id'] == batch.id
    assert page['total'] == batch.summary['events_created'] == 1
    assert item['huajun_ids'] == ['1', '2']


async def test_normalized_equal_versions_are_metadata_updates(client, db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(version=' Ｖ２.０ ', baseline='2.0')]), 'equal.xlsx')
    await db_session.commit()
    page = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()
    assert page['items'][0]['event_type'] == 'store_metadata_changed'
    assert page['items'][0]['changed_fields'] == ['upstream_updated_on']
    assert page['snapshot']['summary']['version_events_created'] == 0
    assert page['snapshot']['summary']['metadata_events_created'] == 1


async def test_ambiguous_mapping_remains_auditable_but_cannot_emit_events(client, db_session):
    await seed(db_session)
    bad = record()
    bad.update(app_name='药帮忙', huajun_name='门店会员管理表')
    await import_daily_workbook(db_session, workbook([bad]), 'ambiguous.xlsx')
    await db_session.commit()
    events = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()
    assert events['total'] == 0
    checks = (await client.get('/api/v1/open/yingyongbao')).json()
    assert checks['items'][0]['mapping_status'] == 'ambiguous'


async def test_default_reads_updates_and_explicit_full_snapshot_is_available(client, db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(), record('2', package='com.other', status='unchanged')]), 'all.xlsx')
    await db_session.commit()
    assert (await client.get('/api/v1/open/yingyongbao')).json()['total'] == 1
    assert (await client.get('/api/v1/open/yingyongbao', params={'updated_only': False})).json()['total'] == 2


async def test_evidence_url_honors_mounted_prefix(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), 'prefix.xlsx')
    await db_session.commit()
    child = FastAPI()
    child.include_router(router)
    async def session():
        yield db_session
    child.dependency_overrides[get_session] = session
    child.dependency_overrides[get_open_api_key] = lambda: object()
    parent = FastAPI()
    parent.mount('/soft', child)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=parent), base_url='http://test') as c:
        response = await c.get('/soft/api/v1/open/yingyongbao')
    assert response.json()['evidence']['content_url'].startswith('/soft/api/')


async def test_revision_does_not_invent_events_from_updated_check_rows(client, db_session):
    await seed(db_session)
    original, _ = await import_daily_workbook(db_session, workbook([record()]), 'original.xlsx')
    await db_session.commit()
    revised, _ = await import_daily_workbook(db_session, workbook([record(), record('2')]), 'revised.xlsx')
    await db_session.commit()
    assert original.summary['events_created'] == 1 and revised.summary['events_created'] == 0
    page = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()
    assert page['snapshot']['id'] == revised.id
    assert page['total'] == 0 and page['summary']['events_available'] == 0


async def test_new_import_during_pagination_and_incremental_backlog(client, db_session):
    await seed(db_session)
    first, _ = await import_daily_workbook(db_session, workbook([record('1'), record('2', package='com.second')]), 'first.xlsx')
    await db_session.commit()
    params = {'format': 'events', 'limit': 1}
    page = (await client.get('/api/v1/open/yingyongbao', params=params)).json()
    second, _ = await import_daily_workbook(db_session, workbook([record(version='3.0', baseline='2.0')], DAY+timedelta(days=1)), 'second.xlsx')
    third, _ = await import_daily_workbook(db_session, workbook([record(version='4.0', baseline='3.0')], DAY+timedelta(days=2)), 'third.xlsx')
    await db_session.commit()
    pinned = (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': page['next_cursor']})).json()
    assert pinned['snapshot']['id'] == first.id and not pinned['has_more']
    assert len({page['items'][0]['id'], pinned['items'][0]['id']}) == 2
    new = (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': pinned['resume_cursor']})).json()
    assert new['snapshot']['id'] == second.id
    newest = (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': new['resume_cursor']})).json()
    assert newest['snapshot']['id'] == third.id
    caught = (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': newest['resume_cursor']})).json()
    assert caught['items'] == [] and not caught['has_more']
    assert caught['summary']['events_available'] == 0


@pytest.mark.parametrize('dedupe', ['none', 'package'])
async def test_checks_keyset_pagination_is_complete(client, db_session, dedupe):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(str(n), package=f'com.pkg.app{n // 2}') for n in range(6)]), 'checks.xlsx')
    await db_session.commit()
    params = {'format': 'checks', 'dedupe': dedupe, 'limit': 1}
    ids = []
    for _ in range(8):
        page = (await client.get('/api/v1/open/yingyongbao', params=params)).json()
        ids.extend(row['id'] for row in page['items'])
        if not page['has_more']:
            break
        params['cursor'] = page['next_cursor']
    assert len(ids) == len(set(ids)) == (3 if dedupe == 'package' else 6)


async def test_mixed_mappings_quarantine_bad_ids_and_preserve_valid_ids(client, db_session):
    await seed(db_session)
    good, bad = record(), record('2')
    bad['huajun_name'] = '完全不同的产品'
    await import_daily_workbook(db_session, workbook([good, bad]), 'mixed.xlsx')
    await db_session.commit()
    item = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()['items'][0]
    assert item['huajun_ids'] == ['1']
    assert [row['huajun_id'] for row in item['listing']['huajun_mappings']] == ['1']
    from sqlalchemy import select
    from app.models import StoreListing
    listing = await db_session.scalar(select(StoreListing))
    assert [row['huajun_id'] for row in listing.huajun_mappings] == ['1']


async def test_event_id_and_missing_snapshot_cannot_be_used_as_checkpoint(client, db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), 'one.xlsx')
    await db_session.commit()
    event_id = (await client.get('/api/v1/open/yingyongbao', params={'format': 'events'})).json()['items'][0]['id']
    for cursor in (event_id, str(uuid4()), 'yyb:' + str(uuid4())):
        assert (await client.get('/api/v1/open/yingyongbao', params={'cursor': cursor})).status_code == 400


async def test_pagination_cursor_rejects_offset_and_snapshot_conflict(client, db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(), record('2', package='com.other')]), 'one.xlsx')
    await db_session.commit()
    params = {'format': 'events', 'limit': 1}
    token = (await client.get('/api/v1/open/yingyongbao', params=params)).json()['next_cursor']
    for extra in ({'offset': 1}, {'import_id': str(uuid4())}, {'check_date': '2026-10-28'}):
        assert (await client.get('/api/v1/open/yingyongbao', params={**params, 'cursor': token, **extra})).status_code == 400
