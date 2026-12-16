from __future__ import annotations

from datetime import timedelta

import pytest

from app.api import list_events, list_version_candidates
from app.models import DiscoveryEvent, EventType, StoreListing, VersionChangeCandidate
from app.timeutil import utcnow
from conftest import make_user, make_workspace


async def _listing(session, *, source: str, name: str, sid: str) -> StoreListing:
    row = StoreListing(
        source=source,
        store_item_id=sid,
        name=name,
        normalized_name=name.casefold(),
        version_claimed="1.0.0",
        content_fingerprint=(sid + "0" * 64)[:64],
        detail_url=f"https://example.com/{sid}",
        is_active=True,
    )
    session.add(row)
    await session.flush()
    return row


@pytest.mark.asyncio
async def test_important_feed_hides_metadata_but_full_feed_keeps_it(db_session):
    workspace = await make_workspace(db_session)
    user = await make_user(db_session, workspace)
    version_listing = await _listing(db_session, source="tencent", name="更新软件", sid="10001")
    metadata_listing = await _listing(db_session, source="qihoo360", name="分类变化", sid="10002")
    db_session.add_all(
        [
            DiscoveryEvent(listing_id=version_listing.id, event_type=EventType.STORE_VERSION_CHANGED, old_version="1.0", new_version="2.0"),
            DiscoveryEvent(listing_id=metadata_listing.id, event_type=EventType.STORE_METADATA_CHANGED, changed_fields=["category"]),
        ]
    )
    await db_session.flush()

    important = await list_events(user=user, session=db_session, limit=100, offset=0, important_only=True)
    full = await list_events(user=user, session=db_session, limit=100, offset=0, important_only=False)

    assert [row["event_type"] for row in important] == [EventType.STORE_VERSION_CHANGED]
    assert {row["event_type"] for row in full} == {EventType.STORE_VERSION_CHANGED, EventType.STORE_METADATA_CHANGED}


@pytest.mark.asyncio
async def test_version_candidate_queue_is_active_source_only_and_reports_age(db_session):
    workspace = await make_workspace(db_session)
    user = await make_user(db_session, workspace)
    now = utcnow()
    active = await _listing(db_session, source="tencent", name="候选软件", sid="10003")
    retired = await _listing(db_session, source="microsoft", name="历史软件", sid="old-product")
    db_session.add_all(
        [
            VersionChangeCandidate(
                source="tencent", listing_id=active.id, candidate_version="2.0", old_version="1.0",
                status="pending", first_observed_at=now - timedelta(hours=8),
                pending_since=now - timedelta(hours=4), observation_count=3,
                detail_observation_count=2, matching_detail_count=1,
            ),
            VersionChangeCandidate(
                source="microsoft", listing_id=retired.id, candidate_version="2.0", old_version="1.0",
                status="conflict", first_observed_at=now, pending_since=now,
            ),
        ]
    )
    await db_session.flush()

    rows = await list_version_candidates(user=user, session=db_session, status_filter=None, limit=100)

    assert len(rows) == 1
    assert rows[0]["name"] == "候选软件"
    assert rows[0]["status"] == "pending"
    assert rows[0]["age_hours"] == pytest.approx(4, abs=0.1)
    assert rows[0]["matching_detail_count"] == 1

