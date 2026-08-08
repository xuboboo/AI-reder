"""Optional UI-only demo fixtures.

This module is NOT used by collectors, schedulers, or the default API startup path.
It only runs when an operator explicitly executes:

    python -m app.cli seed-demo --i-know-this-is-fake

Real catalog data comes from HTTP crawlers (tencent/qihoo360).
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from sqlalchemy import select

from app.db import SessionLocal
from app.models import (
    CrawlRun,
    CrawlStatus,
    DiscoveryEvent,
    EventType,
    SoftwareEntity,
    SourceState,
    StoreListing,
    VerificationStatus,
    utcnow,
)
from app.services.notifications import enqueue_event_notifications


# Explicitly fake rows for offline UI screenshots. Never mixed into production crawls.
DEMO_ROWS = [
    ("tencent", "qq-1001", "Cherry Studio", "1.7.2", "上海千彗科技", "AI 工具"),
    ("qihoo360", "360-1002", "Visual Studio Code", "1.103.0", "Microsoft Corporation", "开发工具"),
    ("tencent", "qq-1004", "OBS Studio", "31.1.2", "OBS Project", "影音工具"),
    ("qihoo360", "360-1005", "LocalSend", "1.17.0", "LocalSend", "网络工具"),
]


async def seed_demo_data() -> dict[str, int]:
    created_listings = 0
    created_events = 0
    now = utcnow()
    async with SessionLocal() as session:
        for index, (source, item_id, name, version, publisher, category) in enumerate(DEMO_ROWS):
            existing = await session.scalar(
                select(StoreListing).where(StoreListing.source == source, StoreListing.store_item_id == item_id)
            )
            if existing:
                continue
            entity = SoftwareEntity(
                canonical_name=name,
                normalized_name=name.casefold(),
                publisher=publisher,
                verification_status=VerificationStatus.CANDIDATE,
                confidence=0.45 + index * 0.05,
                first_seen_at=now - timedelta(days=index + 1),
                last_seen_at=now,
            )
            session.add(entity)
            await session.flush()
            fingerprint = hashlib.sha256(f"{source}:{item_id}:{version}".encode()).hexdigest()
            listing = StoreListing(
                software_id=entity.id,
                source=source,
                store_item_id=item_id,
                name=name,
                normalized_name=name.casefold(),
                publisher_claimed=publisher,
                version_claimed=version,
                category=category,
                detail_url="https://example.com/demo/" + item_id,
                description=f"{name} 的演示目录数据。真实采集后会被实际商店信息替代。",
                content_fingerprint=fingerprint,
                first_seen_at=now - timedelta(days=index + 1),
                last_seen_at=now,
                raw_metadata={"demo": True},
            )
            session.add(listing)
            await session.flush()
            event = DiscoveryEvent(
                listing_id=listing.id,
                event_type=EventType.STORE_VERSION_CHANGED if index % 2 else EventType.STORE_FIRST_SEEN,
                old_version="1.0.0" if index % 2 else None,
                new_version=version,
                changed_fields=["version_claimed"] if index % 2 else [],
                created_at=now - timedelta(hours=index * 5),
            )
            session.add(event)
            await session.flush()
            await enqueue_event_notifications(session, event, listing)
            created_listings += 1
            created_events += 1

        for source in ("tencent", "qihoo360"):
            state = await session.get(SourceState, source)
            if state is None:
                state = SourceState(
                    source=source,
                    baseline_completed_at=now - timedelta(days=2),
                    last_success_at=now - timedelta(minutes=15),
                )
                session.add(state)
            if not await session.scalar(select(CrawlRun.id).where(CrawlRun.source == source).limit(1)):
                session.add(
                    CrawlRun(
                        source=source,
                        status=CrawlStatus.SUCCEEDED,
                        started_at=now - timedelta(minutes=16),
                        finished_at=now - timedelta(minutes=15),
                        fetched_count=128,
                        new_count=2,
                        changed_count=6,
                        error_count=0,
                        message="demo run",
                    )
                )
        await session.commit()
    return {"listings": created_listings, "events": created_events}
