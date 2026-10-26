"""Read-only historical discovery validation; never sends notifications."""
import asyncio,json,math
from collections import Counter
from datetime import timedelta,timezone
from pathlib import Path
from sqlalchemy import select,func,text
from app.db import SessionLocal,engine
from app.models import CrawlRun,CrawlStatus,DiscoveryEvent,EventType,StoreListing,NotificationOutbox,SourceHealthSample,SourceHealthEvent
from app.timeutil import utcnow,ensure_utc
from app.source_registry import ACTIVE_SOURCE_KEYS

def iso(d):return ensure_utc(d).astimezone(timezone(timedelta(hours=8))).isoformat() if d else None
def dist(xs):
 xs=sorted(xs)
 def p(q):return round(xs[max(0,math.ceil(len(xs)*q)-1)],2) if xs else None
 return {'n':len(xs),'p50':p(.5),'p95':p(.95),'max':p(1)}
async def main():
 now=utcnow();cutoff=now-timedelta(days=30);out={'as_of':iso(now),'window_start':iso(cutoff),'sources':{}}
 async with SessionLocal() as db:
  await db.execute(text('SET TRANSACTION READ ONLY'))
  await db.execute(text("SET LOCAL statement_timeout = '60s'"))
  for source in ACTIVE_SOURCE_KEYS:
   span=(await db.execute(select(func.count(),func.min(CrawlRun.started_at),func.max(CrawlRun.started_at)).where(CrawlRun.source==source))).one()
   runs=list((await db.scalars(select(CrawlRun).where(CrawlRun.source==source,CrawlRun.started_at>=cutoff).order_by(CrawlRun.started_at))).all())
   complete=[r for r in runs if r.status==CrawlStatus.SUCCEEDED and (r.metadata_json or {}).get('list_walk',{}).get('completed') is True and r.finished_at]
   gaps=[]
   for a,b in zip(complete,complete[1:]):
    gaps.append({'hours':round((ensure_utc(b.finished_at)-ensure_utc(a.finished_at)).total_seconds()/3600,2),'from':iso(a.finished_at),'to':iso(b.finished_at)})
   daily={}
   for r in runs:
    key=iso(r.started_at)[:10];d=daily.setdefault(key,Counter());d[r.status.value]+=1
    if r in complete:d['complete_walk']+=1
   events=(await db.execute(select(DiscoveryEvent.created_at,StoreListing.first_seen_at,StoreListing.is_active,DiscoveryEvent.evidence_snapshot_id).join(StoreListing).where(StoreListing.source==source,DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN,DiscoveryEvent.created_at>=cutoff))).all()
   delays=[(ensure_utc(e[0])-ensure_utc(e[1])).total_seconds()/60 for e in events]
   historical=(await db.execute(select(func.count(),func.min(DiscoveryEvent.created_at),func.max(DiscoveryEvent.created_at)).join(StoreListing).where(StoreListing.source==source,DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN))).one()
   notices=(await db.execute(select(NotificationOutbox.status,NotificationOutbox.created_at,NotificationOutbox.sent_at,DiscoveryEvent.created_at,NotificationOutbox.attempt_count).join(DiscoveryEvent,DiscoveryEvent.id==NotificationOutbox.event_id).join(StoreListing).where(StoreListing.source==source,DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN,NotificationOutbox.created_at>=cutoff))).all()
   health=(await db.execute(select(SourceHealthSample.success,func.count(),func.min(SourceHealthSample.created_at),func.max(SourceHealthSample.created_at)).where(SourceHealthSample.source==source).group_by(SourceHealthSample.success))).all()
   transitions=(await db.execute(select(SourceHealthEvent.new_status,func.count()).where(SourceHealthEvent.source==source,SourceHealthEvent.created_at>=cutoff).group_by(SourceHealthEvent.new_status))).all()
   out['sources'][source]={'retained_runs':span[0],'oldest_run':iso(span[1]),'latest_run':iso(span[2]),'runs_30d':len(runs),'statuses_30d':dict(Counter(r.status.value for r in runs)),'complete_walks_30d':len(complete),'complete_days_30d':len({iso(r.finished_at)[:10] for r in complete}),'walk_duration_minutes':dist([(ensure_utc(r.finished_at)-ensure_utc(r.started_at)).total_seconds()/60 for r in complete]),'complete_gap_hours':dist([g['hours'] for g in gaps]),'longest_complete_gaps':sorted(gaps,key=lambda g:g['hours'],reverse=True)[:3],'daily':{k:dict(v) for k,v in daily.items()},'all_new_events':historical[0],'oldest_new_event':iso(historical[1]),'latest_new_event':iso(historical[2]),'new_events_30d':len(events),'new_event_days_30d':len({iso(e[0])[:10] for e in events}),'events_currently_active':sum(e[2] for e in events),'events_with_snapshot':sum(bool(e[3]) for e in events),'candidate_to_announcement_minutes':dist([d for d in delays if d>=0]),'negative_candidate_delays':sum(d<0 for d in delays),'new_events_7d':sum(ensure_utc(e[0])>=now-timedelta(days=7) for e in events),'new_events_24h':sum(ensure_utc(e[0])>=now-timedelta(hours=24) for e in events),'notice_statuses_30d':dict(Counter(n[0].value for n in notices)),'event_to_sent_seconds':dist([(ensure_utc(n[2])-ensure_utc(n[3])).total_seconds() for n in notices if n[2]]),'notice_attempts':dict(Counter(n[4] for n in notices)),'retained_health_samples':[{'success':r[0],'n':r[1],'from':iso(r[2]),'to':iso(r[3])} for r in health],'health_transitions_30d':{r[0].value:r[1] for r in transitions}}
  await db.rollback()
 await engine.dispose()
 Path('tmp/discovery_longterm_20261026.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
 concise={k:v for k,v in out.items() if k!='sources'};concise['sources']={s:{k:v for k,v in r.items() if k not in ['daily','retained_health_samples']} for s,r in out['sources'].items()}
 print(json.dumps(concise,ensure_ascii=True,indent=2))
if __name__ == "__main__":
 asyncio.run(main())
