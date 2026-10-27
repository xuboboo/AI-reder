"""Create deterministic audit resources in an explicitly isolated SQLite database."""
import asyncio
import gzip
import hashlib
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from app.config import get_settings
from app.db import SessionLocal
from app.models import (AuditLog, ArtifactStatus, ArtifactVerification, DiscoveryEvent,
                        EmailReportLog, EvidenceSnapshot, EventType, MonitoringCheck,
                        NotificationOutbox, NotificationStatus, SoftwareEntity, StoreListing,
                        TaskRecord, TaskStatus, UpdateReviewCase, SoftwareHeatRun, SoftwareHeatSnapshot)
from app.timeutil import utcnow

async def main():
    workspace_id, item_id, isolated_dir = sys.argv[1:]
    root=Path(isolated_dir).resolve()
    assert root.name.startswith('radar-soft-audit-')
    assert get_settings().database_url == 'sqlite+aiosqlite:///'+(root/'audit.db').as_posix()
    snapshot_dir=(root/'snapshots'); snapshot_dir.mkdir(exist_ok=True)
    payload=b'<html>isolated audit evidence</html>'
    digest=hashlib.sha256(payload).hexdigest()
    path=snapshot_dir/(digest+'.html.gz')
    with gzip.open(path,'wb') as file: file.write(payload)
    output={'lanes':{}}
    async with SessionLocal() as session:
        entity=SoftwareEntity(canonical_name='Audit Software',normalized_name='audit software')
        session.add(entity); await session.flush()
        listing=StoreListing(software_id=entity.id,source='tencent',store_item_id='audit-123',name='Audit Software',normalized_name='audit software',content_fingerprint='a'*64,detail_verified_at=utcnow())
        session.add(listing);await session.flush()
        evidence=EvidenceSnapshot(listing_id=listing.id,source='tencent',url='https://example.com/audit',http_status=200,content_type='text/html',sha256=digest,storage_path=str(path))
        session.add(evidence);await session.flush()
        session.add(DiscoveryEvent(listing_id=listing.id,event_type=EventType.STORE_FIRST_SEEN,evidence_snapshot_id=evidence.id))
        heat=SoftwareHeatRun(workspace_id=workspace_id,status='succeeded',finished_at=utcnow(),total_keywords=1,with_data=1)
        session.add(heat);await session.flush()
        session.add(SoftwareHeatSnapshot(run_id=heat.id,workspace_id=workspace_id,software_id=entity.id,keyword='Audit Software',monthly_pv=100))
        output.update(entity=entity.id,listing=listing.id,evidence=evidence.id)
        for label in ('internal','business'):
            data={'reviews':{}}
            for outcome in ('approve','reject','ignore'):
                check=MonitoringCheck(workspace_id=workspace_id,library_item_id=item_id,status=TaskStatus.SUCCEEDED,selected_version='2.0')
                session.add(check);await session.flush()
                review=UpdateReviewCase(workspace_id=workspace_id,library_item_id=item_id,check_id=check.id,proposed_version='2.0',confidence=.95)
                session.add(review);await session.flush();data['reviews'][outcome]=review.id
            check=MonitoringCheck(workspace_id=workspace_id,library_item_id=item_id,status=TaskStatus.SUCCEEDED,selected_version='1.5')
            session.add(check);await session.flush();data['check']=check.id
            artifact=ArtifactVerification(workspace_id=workspace_id,library_item_id=item_id,url=f'https://example.com/{label}/failed.exe',status=ArtifactStatus.FAILED)
            task=TaskRecord(workspace_id=workspace_id,task_type='monitor.check',subject='radar.task.monitor',dedupe_key='audit:'+str(uuid4()),status=TaskStatus.FAILED)
            notification=NotificationOutbox(workspace_id=workspace_id,channel='webhook',channel_key='audit-'+label,status=NotificationStatus.DEAD)
            email=EmailReportLog(workspace_id=workspace_id,window_start=utcnow(),window_end=utcnow())
            audit=AuditLog(workspace_id=workspace_id,action='isolated.fixture')
            session.add_all([artifact,task,notification,email,audit]);await session.flush()
            data.update(artifact=artifact.id,task=task.id,notification=notification.id,email=email.id,audit=audit.id)
            output['lanes'][label]=data
        await session.commit()
    print(json.dumps(output))
asyncio.run(main())
