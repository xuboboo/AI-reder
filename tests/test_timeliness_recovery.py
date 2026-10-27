from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import subprocess
import shutil
import pytest
from sqlalchemy import select,func
from sqlalchemy.ext.asyncio import async_sessionmaker
from app.config import Settings
from app.models import NotificationOutbox,NotificationStatus,ServiceHeartbeat,StoreListing,DiscoveryEvent,EventType,SourceState
from app.services import notifications,collector_runner
from app.service_health import snapshot
from app.timeutil import utcnow

ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture
async def delivery_db(db_session,monkeypatch):
    factory=async_sessionmaker(db_session.bind,expire_on_commit=False)
    monkeypatch.setattr('app.db.SessionLocal',factory)
    return factory

def pending(name, *, hours=0, **kwargs):
    return NotificationOutbox(channel='webhook',channel_key='env:webhook',
        payload_json={'name':name},created_at=utcnow()-timedelta(hours=hours),
        next_attempt_at=utcnow()-timedelta(seconds=1),**kwargs)

def config(**kwargs):
    return Settings(_env_file=None,notifications_enabled=True,notification_send_delay_seconds=0,
                    generic_webhook_url='https://example.test/hook',**kwargs)

async def test_fresh_arrivals_bypass_backlog_and_old_work_still_drains(db_session,delivery_db,monkeypatch):
    db_session.add_all([pending(f'old{i}',hours=20-i) for i in range(10)]+[pending('fresh')]);await db_session.commit()
    sent=[]
    async def send(_channel,_config,payload,**kwargs):
        sent.append(payload['name'])
        if len(sent)==1:
            async with delivery_db() as db:
                db.add(pending('arrived_during_send'));await db.commit()
        return notifications.DeliveryResult(200,'ok')
    monkeypatch.setattr(notifications,'send_channel_config',send)
    result=await notifications.process_pending_once(config(notification_batch_size=6))
    assert result['sent']==6
    assert sent[:4]==['fresh','old0','arrived_during_send','old1']
    assert sum(x.startswith('old') for x in sent)==4

async def test_batch_deadline_does_not_preclaim_unattempted_rows(db_session,delivery_db,monkeypatch):
    db_session.add_all([pending(f'app{i}',hours=i) for i in range(5)]);await db_session.commit()
    ticks=iter([0.0,100.0])
    monkeypatch.setattr(notifications,'time',SimpleNamespace(monotonic=lambda:next(ticks)))
    monkeypatch.setattr(notifications,'send_channel_config',lambda *a,**k:asyncio.sleep(0,result=notifications.DeliveryResult(200,'ok')))
    result=await notifications.process_pending_once(config(notification_batch_size=5,notification_batch_max_seconds=1))
    assert result['sent']==1
    async with delivery_db() as db:
        remaining=(await db.scalars(select(NotificationOutbox).where(NotificationOutbox.status==NotificationStatus.PENDING))).all()
        assert len(remaining)==4 and all(r.attempt_count==0 for r in remaining)

async def test_send_has_total_deadline_and_expired_claim_recovers(db_session,delivery_db,monkeypatch):
    row=pending('crashed',status=NotificationStatus.SENDING,attempt_count=1)
    db_session.add(row);await db_session.commit()
    monkeypatch.setattr(notifications,'_per_row_send_budget_seconds',lambda settings:0.01)
    async def stuck(*args,**kwargs):await asyncio.Event().wait()
    monkeypatch.setattr(notifications,'send_channel_config',stuck)
    result=await notifications.process_pending_once(config(notification_batch_size=1))
    assert result['failed']==1
    async with delivery_db() as db:
        saved=await db.get(NotificationOutbox,row.id)
        assert saved.status==NotificationStatus.RETRY and saved.attempt_count==2

async def test_reclaimed_between_claim_and_read_is_not_sent(db_session,delivery_db,monkeypatch):
    row=pending('raced');db_session.add(row);await db_session.commit()
    claim=notifications._claim_due
    async def rival(settings,**kwargs):
        ids=await claim(settings,**kwargs)
        if ids:
            async with delivery_db() as db:
                saved=await db.get(NotificationOutbox,ids[0]);saved.attempt_count+=1;await db.commit()
        return ids
    monkeypatch.setattr(notifications,'_claim_due',rival)
    async def forbidden(*args,**kwargs):raise AssertionError('lost claim must not send')
    monkeypatch.setattr(notifications,'send_channel_config',forbidden)
    result=await notifications.process_pending_once(config(notification_batch_size=2))
    assert result['claimed']==1 and result['sent']==0

async def test_watchdog_snapshot_excludes_foreign_hosts_and_exited_instances(db_session):
    now=utcnow()
    for n,host,exited in [('local','local',None),('foreign','foreign',None),('dead','local',now)]:
        db_session.add(ServiceHeartbeat(id=n,service_name='notifier',hostname=host,process_id=len(n),
            started_at=now,last_seen_at=now,exited_at=exited,metadata_json={'last_poll_at':now.isoformat(),'secret':'must not leak'}))
    await db_session.commit()
    result=await snapshot(db_session,hostname='local')
    assert len(result['instances'])==1
    assert 'secret' not in json.dumps(result)

@pytest.mark.parametrize('scenario,expected',[
    ('missing','process_missing'),('fresh',None),('stale','heartbeat_stale'),('starting',None),
    ('db_down',None),('reused_pid','heartbeat_stale'),('stuck','delivery_progress_stalled'),('crawl_stuck','collector_pass_exceeded_lease'),
])
@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows PowerShell service guard")
def test_guard_decisions_and_foreign_process_isolation(scenario,expected):
    program=r'''
. scripts/_service_guard.ps1
$root=(Get-Location).Path
$now=Get-Date
$process=[pscustomobject]@{ProcessId=123;ParentProcessId=0;CreationDate=$now.AddMinutes(-10);ExecutablePath=(Join-Path $root '.venv\Scripts\python.exe');CommandLine='python -m app.notifier'}
$foreign=[pscustomobject]@{ProcessId=124;ParentProcessId=0;CreationDate=$now.AddMinutes(-10);ExecutablePath='C:\other\python.exe';CommandLine='python -m app.notifier'}
$child=[pscustomobject]@{ProcessId=125;ParentProcessId=123;CreationDate=$now.AddMinutes(-10);ExecutablePath='C:\base\python.exe';CommandLine='python -m app.notifier'}
$selected=@(Select-RadarServiceProcesses @($process,$foreign,$child) $root 'app.notifier')
if (($selected.ProcessId -join ',') -ne '123,125') {throw 'ownership failed'}
$metadata=[pscustomobject]@{}
$instance=[pscustomobject]@{pid=123;age_seconds=1;started_at=$now.AddMinutes(-9).ToUniversalTime().ToString('o');metadata=$metadata}
$health=[pscustomobject]@{available=$true;instances=@($instance)}
$targets=@($process)
$previous=[pscustomobject]@{pid=123;age_seconds=1;started_at=$now.AddHours(-1).ToUniversalTime().ToString('o');metadata=[pscustomobject]@{batch_deadline_at=$now.AddHours(-1).ToUniversalTime().ToString('o')}}
$health.instances=@($instance,$previous)
if (Get-RadarRecoveryReason $targets $health) {throw 'previous PID owner metadata must not restart new boot'}
$health.instances=@($instance)
switch ($env:GUARD_CASE) {
 'missing' {$targets=@()}
 'stale' {$instance.age_seconds=200}
 'starting' {$instance.age_seconds=200;$process.CreationDate=$now}
 'db_down' {$health.available=$false;$instance.age_seconds=200}
 'reused_pid' {$instance.started_at=$now.AddHours(-1).ToUniversalTime().ToString('o')}
 'stuck' {$metadata | Add-Member -NotePropertyName batch_deadline_at -NotePropertyValue $now.AddMinutes(-1).ToUniversalTime().ToString('o')}
 'crawl_stuck' {$metadata | Add-Member -NotePropertyName catalog_deadlines -NotePropertyValue ([pscustomobject]@{tencent=$now.AddMinutes(-2).ToUniversalTime().ToString('o')})}
}
@{reason=(Get-RadarRecoveryReason $targets $health)} | ConvertTo-Json -Compress
'''
    import os
    result=subprocess.run(['powershell','-NoProfile','-Command',program],cwd=ROOT,env={**os.environ,'GUARD_CASE':scenario},capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['reason']==expected

async def test_new_discovery_gets_bounded_rotation_priority(db_session):
    now=utcnow()
    for i in range(20):
        db_session.add(StoreListing(source='lenovo',store_item_id=str(i),name=str(i),normalized_name=str(i),
            content_fingerprint='x',detail_url=f'https://example.test/{i}',first_seen_at=now-timedelta(hours=1),
            detail_verified_at=now-timedelta(days=20) if i>=5 else None,
            raw_metadata={'first_seen_hold':True} if i<5 else {'first_seen_announced':True}))
    await db_session.commit()
    counts=select(DiscoveryEvent.listing_id,func.count().label('cnt')).group_by(DiscoveryEvent.listing_id).subquery()
    query=collector_runner._detail_poll_query('lenovo',counts,hot_names=set(),auto_hot_sids=set(),excluded_ids={'0'},limit=10)
    rows=list((await db_session.scalars(query)).all())
    assert len(rows)==10 and rows[0] in {'1','2','3','4'} and '0' not in rows
    # Only one of ten reserved slots; ordinary rotation still gets nine slots.
    # Null-first FIFO may then also select other pending discoveries.
    assert any(int(sid)>=5 for sid in rows)

async def test_backfill_cannot_spend_reserved_fresh_announcement_budget(db_session,monkeypatch):
    now=utcnow();monkeypatch.setattr(collector_runner,'settings',Settings(_env_file=None,first_seen_announce_window_cap=10))
    db_session.add(SourceState(source='lenovo',baseline_completed_at=now-timedelta(days=30)))
    listing=StoreListing(source='lenovo',store_item_id='1',name='one',normalized_name='one',content_fingerprint='x')
    db_session.add(listing);await db_session.flush()
    for _ in range(9):db_session.add(DiscoveryEvent(listing_id=listing.id,event_type=EventType.STORE_FIRST_SEEN,created_at=now))
    await db_session.commit()
    assert not await collector_runner._first_seen_announce_allowed(db_session,'lenovo',first_seen_at=now-timedelta(days=5))
    assert await collector_runner._first_seen_announce_allowed(db_session,'lenovo',first_seen_at=now)

async def test_success_rate_does_not_hide_delayed_global_notifications(db_session):
    from conftest import make_workspace
    from app.services.runtime_monitoring import collect_notification_health,build_runtime_alerts
    one=await make_workspace(db_session);other=await make_workspace(db_session)
    now=utcnow()
    db_session.add_all([
        NotificationOutbox(channel='webhook',channel_key='global',workspace_id=None,status=NotificationStatus.SENT,
            created_at=now-timedelta(hours=9),sent_at=now),
        NotificationOutbox(channel='webhook',channel_key='own',workspace_id=one.id,status=NotificationStatus.SENT,
            created_at=now-timedelta(seconds=5),sent_at=now),
        NotificationOutbox(channel='webhook',channel_key='foreign',workspace_id=other.id,status=NotificationStatus.SENT,
            created_at=now-timedelta(days=2),sent_at=now),
    ]);await db_session.commit()
    summary=await collect_notification_health(db_session,SimpleNamespace(workspace_id=one.id),24)
    assert summary['delivery_success_rate']==100
    assert summary['sent_in_window']==2 and summary['delivery_over_60s']==1
    assert summary['delivery_latency_max_seconds']==32400
    assert any(row['code']=='notifications.timeliness' for row in build_runtime_alerts({'notifications':summary}))

def test_total_send_timeout_caps_slow_redirect_budget():
    settings=config(request_timeout_seconds=300,notification_send_timeout_seconds=30)
    assert notifications._per_row_send_budget_seconds(settings)==35
    assert notifications._claim_stale_after_seconds(settings,0)==95

async def test_drain_matches_process_creation_not_random_per_run_token(db_session,monkeypatch):
    import app.scheduler as scheduler
    factory=async_sessionmaker(db_session.bind,expire_on_commit=False)
    monkeypatch.setattr(scheduler,'SessionLocal',factory)
    identities={'tencent':'HOST:123:1000.000:run1','lenovo':'HOST:123:1000.000:run2','qihoo360':'HOST:123:2000.000:reused'}
    for source,identity in identities.items():
        db_session.add(SourceState(source=source,lease_owner=identity,lease_expires_at=utcnow()+timedelta(hours=2)))
        from app.models import CrawlRun,CrawlStatus
        db_session.add(CrawlRun(source=source,status=CrawlStatus.RUNNING,metadata_json={'lease_owner':identity}))
    await db_session.commit()
    assert await scheduler._graceful_drain('HOST:123:1000.000:scheduler')==2
    async with factory() as db:
        assert (await db.get(SourceState,'tencent')).lease_owner is None
        assert (await db.get(SourceState,'lenovo')).lease_owner is None
        assert (await db.get(SourceState,'qihoo360')).lease_owner==identities['qihoo360']
        assert len((await db.scalars(select(CrawlRun).where(CrawlRun.status==CrawlStatus.RUNNING))).all())==1

@pytest.mark.parametrize('source',['tencent','qihoo360'])
async def test_new_software_is_verified_and_yielded_before_catalog_tail(source,monkeypatch):
    import httpx
    from urllib.parse import urlparse,parse_qs
    from app.collectors.tencent import TencentCollector
    from app.collectors.qihoo360 import Qihoo360Collector
    from app.collectors.base import CollectedItem
    from app.config import Settings
    calls=[]
    real_write=Path.write_text
    def isolated_write(path,data,*args,**kwargs):
        if path.name=='hot_luban_top.txt':return len(data)
        return real_write(path,data,*args,**kwargs)
    monkeypatch.setattr(Path,'write_text',isolated_write)
    if source=='tencent':
        collector=TencentCollector(settings=Settings(_env_file=None,tencent_request_delay_seconds=0,tencent_sitemap_detail_budget=0),known_ids={'2'})
    else:
        collector=Qihoo360Collector(settings=Settings(_env_file=None,qihoo360_detail_budget=0),known_ids={'2000000002'})
        def parse_list(_html,url):
            page=int(parse_qs(urlparse(url).query)['page'][0]);sid='2000000001' if page==1 else '2000000002'
            return [CollectedItem(source='qihoo360',store_item_id=sid,name='new' if page==1 else 'known',detail_url=f'https://baoku.360.cn/xtgj/{sid}.html')],[]
        monkeypatch.setattr(collector,'parse_list_page',parse_list)
        monkeypatch.setattr(collector,'_total_from_html',lambda html:2)
        monkeypatch.setattr(collector,'_snapshot_poll_candidates',lambda ids:{})
    async def fetch(url):
        calls.append(url)
        if 'getSoftList' in url:
            offset=int(parse_qs(urlparse(url).query)['offset'][0])
            sid='1' if offset==0 else '2'
            return httpx.Response(200,json={'total':2,'list':[{'s':sid,'sn':'new' if sid=='1' else 'known','ver':'1.0','detailUrl':f'https://pc.qq.com/detail/{sid}.html'}]},request=httpx.Request('GET',url))
        if '/soft/list?' in url:return httpx.Response(200,text='<html>list</html>',request=httpx.Request('GET',url))
        fixture=ROOT/'tests'/'fixtures'/('tencent_detail.html' if source=='tencent' else 'qihoo360_detail.html')
        return httpx.Response(200,text=fixture.read_text(encoding='utf-8'),request=httpx.Request('GET',url))
    monkeypatch.setattr(collector,'fetch',fetch)
    stream=collector.collect_iter()
    first=await anext(stream)
    assert first.store_item_id==('1' if source=='tencent' else '2000000001')
    assert first.raw_metadata['detail_verified'] is True
    assert not any('offset=1&' in c or 'page=2' in c for c in calls)
    rest=[item async for item in stream]
    assert len(rest)==1 and rest[0].store_item_id in {'2','2000000002'}
    assert collector.walk_report['completed'] is True
    detail_calls=[c for c in calls if 'getSoftList' not in c and '/soft/list?' not in c]
    assert len(detail_calls)==1  # No second enrichment after the list walk.

async def test_new_boot_with_reused_pid_preserves_old_outage_record(db_session,monkeypatch):
    from app.services import heartbeat
    factory=async_sessionmaker(db_session.bind,expire_on_commit=False)
    monkeypatch.setattr(heartbeat,'SessionLocal',factory)
    monkeypatch.setattr(heartbeat,'_BOOT_ID','oldboot')
    old=await heartbeat.write_heartbeat('notifier')
    row=await db_session.get(ServiceHeartbeat,old);row.exited_at=utcnow();await db_session.commit()
    monkeypatch.setattr(heartbeat,'_BOOT_ID','newboot')
    new=await heartbeat.write_heartbeat('notifier')
    assert new!=old
    async with factory() as db:
        assert (await db.get(ServiceHeartbeat,old)).exited_at is not None
        assert (await db.get(ServiceHeartbeat,new)).exited_at is None
