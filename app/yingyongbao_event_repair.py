"""Preview or explicitly repair historical manual same-version event types.

Default is read-only. --apply reclassifies facts without deleting records or
changing their IDs, versions, timestamps or evidence. Each change is audited in
the same transaction. Run after backing up the intended database.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from app.algorithms.versions import versions_equal
from app.models import DiscoveryEvent, EventType, StoreListing, YingyongbaoImport
from app.services.audit import write_audit
from app.services.yingyongbao_daily import daily_version


async def repair_manual_events(session, *, apply=False, import_id=None):
    """Caller owns commit/rollback; preview performs no ORM mutations."""
    if apply and session.bind.dialect.name == 'postgresql':
        await session.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key':202610300025})
    query=select(DiscoveryEvent).join(StoreListing, StoreListing.id==DiscoveryEvent.listing_id).where(
        StoreListing.source=='yingyongbao',DiscoveryEvent.manual_import_id.is_not(None),
        DiscoveryEvent.event_type==EventType.STORE_VERSION_CHANGED).order_by(DiscoveryEvent.id)
    if import_id:
        query=query.where(DiscoveryEvent.manual_import_id==import_id)
    if apply:
        query=query.with_for_update(of=DiscoveryEvent)
    rows=(await session.scalars(query)).all()
    candidates=[row for row in rows if versions_equal(daily_version(row.old_version),daily_version(row.new_version))]
    by_batch=Counter(row.manual_import_id for row in candidates)
    plans=[]
    batches={}
    for batch_id,count in sorted(by_batch.items()):
        batch=await session.get(YingyongbaoImport,batch_id)
        facts=dict((await session.execute(select(DiscoveryEvent.event_type,func.count())
            .join(StoreListing,StoreListing.id==DiscoveryEvent.listing_id)
            .where(DiscoveryEvent.manual_import_id==batch_id,StoreListing.source=='yingyongbao')
            .group_by(DiscoveryEvent.event_type))).all())
        total=sum(facts.values())
        typed_total=facts.get(EventType.STORE_VERSION_CHANGED,0)+facts.get(EventType.STORE_METADATA_CHANGED,0)
        if batch is None or total!=typed_total or total!=batch.summary.get('events_created'):
            raise ValueError(f'Batch {batch_id} stored events do not reconcile with its original summary; no repair committed')
        plans.append({'import_id':batch_id,'events_created':total,
            'version_events_created':facts.get(EventType.STORE_VERSION_CHANGED,0)-count,
            'metadata_events_created':facts.get(EventType.STORE_METADATA_CHANGED,0)+count})
        batches[batch_id]=batch
    changes=[]
    for row in candidates:
        previous_fields=list(row.changed_fields or [])
        fields=[field for field in previous_fields if field!='version_claimed']
        if 'upstream_updated_on' not in fields:
            fields.append('upstream_updated_on')
        change={'event_id':row.id,'import_id':row.manual_import_id,
            'old_event_type':row.event_type.value,'new_event_type':EventType.STORE_METADATA_CHANGED.value,
            'old_changed_fields':previous_fields,'new_changed_fields':fields,
            'old_version':row.old_version,'new_version':row.new_version}
        changes.append(change)
        if apply:
            row.event_type=EventType.STORE_METADATA_CHANGED
            row.changed_fields=fields
            await write_audit(session,action='yingyongbao.manual_event_reclassified',
                resource_type='discovery_event',resource_id=row.id,metadata=change)
    if apply:
        for plan in plans:
            batch=batches[plan['import_id']]
            batch.summary={**batch.summary,'version_events_created':plan['version_events_created'],
                'metadata_events_created':plan['metadata_events_created']}
        await session.flush()
    return {'mode':'apply' if apply else 'preview','scanned':len(rows),'candidates':len(changes),
        'changed':len(changes) if apply else 0,'changes':changes,'batch_plans':plans}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true',help='Explicitly commit the previewed reclassification and audit records')
    parser.add_argument('--import-id',type=UUID)
    parser.add_argument('--report',type=Path)
    args=parser.parse_args()
    async def run():
        from app.db import SessionLocal,engine
        try:
            async with SessionLocal.begin() as session:
                return await repair_manual_events(session,apply=args.apply,
                    import_id=str(args.import_id) if args.import_id else None)
        finally:
            await engine.dispose()
    output=args.report or Path('outputs/yingyongbao-event-repair')/(datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid4().hex[:8]+'.json')
    try:
        result=asyncio.run(run())
        result['status']='passed'
        code=0
    except Exception as exc:
        result={'status':'failed','error':str(exc),'mode':'apply' if args.apply else 'preview'}
        code=1
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':result['status'],'mode':result['mode'],'candidates':result.get('candidates'),
        'changed':result.get('changed'),'report':str(output)},ensure_ascii=False))
    return code


if __name__=='__main__':
    raise SystemExit(main())
