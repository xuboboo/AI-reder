from datetime import datetime, timedelta, timezone

import pytest

from app.config import Settings
from app.models import SourceHealthStatus, SourceState, StoreListing, TargetedWatchEntry, TargetedWatchMatch
from app.services import targeted_watch
from conftest import make_workspace


@pytest.mark.parametrize("age,expected", [(None, "unverified"), (10, "fresh"), (120, "fresh"), (121, "overdue")])
def test_verification_boundary(age, expected):
    now = datetime(2026, 10, 26, tzinfo=timezone.utc)
    checked = now - timedelta(minutes=age) if age is not None else None
    assert targeted_watch.verification_status(checked, now=now, interval_minutes=120) == expected
    assert targeted_watch.verification_status(datetime(1970, 1, 1), now=now, interval_minutes=120) == "unverified"


async def test_health_counts_actual_details_once_and_scopes_workspace(db_session, monkeypatch):
    now = datetime(2026, 10, 26, tzinfo=timezone.utc)
    monkeypatch.setattr(targeted_watch, "utcnow", lambda: now)
    monkeypatch.setattr(targeted_watch, "get_settings", lambda: Settings(_env_file=None, watch_recheck_minutes=120))
    workspace = await make_workspace(db_session)
    other = await make_workspace(db_session)
    entries = [TargetedWatchEntry(workspace_id=w.id, name=f"target{i}", canonical_name=f"target{i}", is_active=active)
               for i, (w, active) in enumerate([(workspace, True), (workspace, True), (other, True), (workspace, False)])]
    db_session.add_all(entries)
    await db_session.flush()
    # Fresh, overdue, never checked, sentinel, inactive listing, retired source,
    # foreign workspace, and disabled entry. last_seen_at is fresh on all rows:
    # catalog sightings must never be counted as successful detail verification.
    cases = [(0, 10, True, "tencent"), (0, 121, True, "tencent"), (0, None, True, "tencent"),
             (0, "sentinel", True, "qihoo360"), (0, 5, False, "tencent"),
             (0, 5, True, "microsoft"), (2, 5, True, "tencent"), (3, 5, True, "tencent")]
    for i, (entry_index, age, active, source) in enumerate(cases):
        checked = datetime(1970, 1, 1, tzinfo=timezone.utc) if age == "sentinel" else (
            now - timedelta(minutes=age) if age is not None else None)
        listing = StoreListing(source=source, store_item_id=str(i), name=f"app{i}", normalized_name=f"app{i}",
                               content_fingerprint=str(i) * 64, is_active=active, last_seen_at=now,
                               detail_verified_at=checked)
        db_session.add(listing)
        await db_session.flush()
        for entry in ([entries[0], entries[1]] if i == 0 else [entries[entry_index]]):
            db_session.add(TargetedWatchMatch(entry_id=entry.id, listing_id=listing.id, source=source,
                                              store_item_id=str(i), listing_name=listing.name))
    db_session.add(SourceState(source="tencent", health_status=SourceHealthStatus.COOLDOWN,
                               cooldown_until=now + timedelta(minutes=20)))
    await db_session.commit()
    result = await targeted_watch.verification_health(db_session, workspace.id)
    assert {key: result[key] for key in ("total", "fresh", "overdue", "unverified")} == {
        "total": 4, "fresh": 1, "overdue": 1, "unverified": 2}
    assert result["interval_minutes"] == 120 and result["watch_enabled"] is True
    assert result["missing_detail_links"] == 4
    tencent = next(row for row in result["sources"] if row["source"] == "tencent")
    assert tencent["health_status"] == "cooldown"
    assert tencent["cooldown_until"] == now + timedelta(minutes=20)
    # Full summary is independent of name pagination/filter.
    page = await targeted_watch.dashboard(db_session, workspace.id, limit=1, match_status="unmatched")
    assert page["items"] == []
    assert page["verification"] == result


async def test_empty_health_reports_disabled_watch(db_session, monkeypatch):
    monkeypatch.setattr(targeted_watch, "get_settings", lambda: Settings(_env_file=None, watch_recheck_minutes=0))
    result = await targeted_watch.verification_health(db_session, "missing")
    assert result["watch_enabled"] is False
    assert result["total"] == 0 and result["sources"] == []
