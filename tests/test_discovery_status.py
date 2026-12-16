from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.api import router
from app.config import Settings, get_settings
from app.db import get_session
from app.models import CrawlRun, CrawlStatus, DiscoveryEvent, EventType, SourceHealthStatus, SourceState, StoreListing
from app.security import get_current_user
from app.services.discovery_status import discovery_status
from app.timeutil import utcnow


async def seed_source(db, *, age=30, duration=10, health=SourceHealthStatus.HEALTHY,
                      completed=True, status=CrawlStatus.SUCCEEDED, baseline=True):
    now = utcnow()
    db.add(SourceState(source='tencent', baseline_completed_at=now if baseline else None,
                       last_success_at=now, health_status=health))
    db.add(CrawlRun(source='tencent', started_at=now-timedelta(minutes=age),
                    finished_at=now-timedelta(minutes=age-duration), status=status,
                    metadata_json={'list_walk': {'completed': completed}}))
    await db.commit()


@pytest.mark.parametrize('age,completed,status,expected', [
    (30, True, CrawlStatus.SUCCEEDED, 'fresh'),
    (300, True, CrawlStatus.SUCCEEDED, 'stale'),
    (30, False, CrawlStatus.PARTIAL, 'unknown'),
    (30, False, CrawlStatus.SUCCEEDED, 'unknown'),
    (30, True, CrawlStatus.FAILED, 'unknown'),
])
async def test_full_walk_required_even_when_source_recently_succeeded(db_session, age, completed, status, expected):
    await seed_source(db_session, age=age, completed=completed, status=status)
    result = await discovery_status(db_session, Settings(_env_file=None))
    assert result['sources'][0]['status'] == expected
    assert {r['source'] for r in result['sources']} == {'tencent','qihoo360','lenovo','yingyongbao'}
    assert result['sources'][1]['status'] == 'baseline'


@pytest.mark.parametrize('health,baseline,enabled,expected', [
    (SourceHealthStatus.COOLDOWN, True, True, 'blocked'),
    (SourceHealthStatus.BLOCKED, True, True, 'blocked'),
    (SourceHealthStatus.MAINTENANCE, True, True, 'paused'),
    (SourceHealthStatus.HEALTHY, True, False, 'paused'),
    (SourceHealthStatus.HEALTHY, False, True, 'baseline'),
    (SourceHealthStatus.DEGRADED, True, True, 'degraded'),
])
async def test_health_and_baseline_take_precedence(db_session, health, baseline, enabled, expected):
    await seed_source(db_session, health=health, baseline=baseline)
    result = await discovery_status(db_session, Settings(_env_file=None, tencent_enabled=enabled))
    assert result['sources'][0]['status'] == expected


async def test_partial_cannot_hide_stale_complete_walk(db_session):
    await seed_source(db_session, age=300)
    db_session.add(CrawlRun(source='tencent', started_at=utcnow()-timedelta(minutes=5),
                           finished_at=utcnow(), status=CrawlStatus.PARTIAL,
                           metadata_json={'list_walk':{'completed':False}}))
    await db_session.commit()
    result=await discovery_status(db_session, Settings(_env_file=None))
    assert result['sources'][0]['status']=='stale'
    assert result['sources'][0]['coverage_age_minutes'] >= 300


async def test_http_counts_filters_pagination_and_evidence(db_session):
    now=utcnow()
    for n, (source, active, hours) in enumerate([
        ('tencent',True,1),('lenovo',True,2),('tencent',True,48),
        ('microsoft',True,1),('tencent',False,1),
    ]):
        row=StoreListing(source=source,store_item_id=str(n),name=f'软件{n}',normalized_name=f'app{n}',
                         content_fingerprint=str(n)*64,is_active=active,first_seen_at=now-timedelta(hours=hours),
                         detail_verified_at=now-timedelta(minutes=2),version_claimed='2.0',detail_url=f'https://example.com/{n}')
        db_session.add(row);await db_session.flush()
        db_session.add(DiscoveryEvent(listing_id=row.id,event_type=EventType.STORE_FIRST_SEEN,
                                      new_version='1.0',created_at=now-timedelta(hours=hours)))
    await db_session.commit()
    application=FastAPI();application.include_router(router)
    async def session_override(): yield db_session
    application.dependency_overrides[get_session]=session_override
    application.dependency_overrides[get_settings]=lambda:Settings(_env_file=None)
    # The real auth dependency must reject an unauthenticated request first.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application),base_url='http://test') as client:
        denied=await client.get('/api/v1/discovery/status')
        assert denied.status_code==401
        application.dependency_overrides[get_current_user]=lambda:SimpleNamespace(workspace_id='test')
        result=(await client.get('/api/v1/discovery/status')).json()
        assert result['new_24h']==2
        assert result['fresh_sources']==0
        params={'event_type':'store_first_seen','since':(now-timedelta(hours=24)).isoformat(),'limit':1}
        first=await client.get('/api/v1/events',params=params)
        assert first.status_code==200
        data=first.json();assert len(data)==1
        assert data[0]['listing']['name']=='软件0'
        assert data[0]['new_version']=='1.0'
        assert data[0]['listing']['detail_verified_at']
        assert data[0]['listing']['first_seen_at']
        second=(await client.get('/api/v1/events',params={**params,'offset':1})).json()
        assert second[0]['id']!=data[0]['id']
        assert second[0]['listing']['name']=='软件1'
        assert (await client.get('/api/v1/events',params={**params,'source':'qihoo360'})).json()==[]
        assert (await client.get('/api/v1/events',params={**params,'offset':2})).json()==[]

async def test_tied_event_times_and_new_arrivals_keep_pages_stable(db_session):
    from app.api import list_events
    now = utcnow()
    row=StoreListing(source='tencent',store_item_id='tie',name='Tie',normalized_name='tie',content_fingerprint='a'*64)
    db_session.add(row);await db_session.flush()
    for event_id in ['a','b','c']:
        db_session.add(DiscoveryEvent(id=event_id,listing_id=row.id,event_type=EventType.STORE_FIRST_SEEN,created_at=now))
    await db_session.commit()
    params=dict(user=SimpleNamespace(workspace_id='test'),session=db_session,event_type='store_first_seen',limit=2,until=now)
    first=await list_events(**params,offset=0)
    assert [e['id'] for e in first]==['c','b']
    db_session.add(DiscoveryEvent(id='d',listing_id=row.id,event_type=EventType.STORE_FIRST_SEEN,created_at=now+timedelta(seconds=1)))
    await db_session.commit()
    second=await list_events(**params,offset=2)
    assert [e['id'] for e in second]==['a']


async def test_curated_source_reports_baseline_coverage_without_new_discoveries(db_session, monkeypatch):
    from app.collectors.base import CollectedItem
    from app.services import collector_runner
    from app.services.collector_runner import _upsert_item
    # Seed legacy automatic inventory explicitly; the default manual-only
    # status view must still report its historical baseline coverage.
    monkeypatch.setattr(collector_runner, "settings", collector_runner.settings.model_copy(
        update={"yingyongbao_manual_import_only": False}))
    await _upsert_item(db_session, CollectedItem(source="yingyongbao", store_item_id="com.example.app", name="app", version_claimed="1.0.0", raw_metadata={"detail_verified": True}), notify=False)
    await db_session.commit()
    data = await discovery_status(db_session, Settings(_env_file=None))
    row = next(r for r in data["sources"] if r["source"] == "yingyongbao")
    assert row["monitor_mode"] == "version_only"
    assert row["inventory_count"] == 1
    assert row["version_baseline_count"] == 1
    assert row["new_24h"] == 0
