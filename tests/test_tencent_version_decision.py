from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select, func

from app.collectors.base import CollectedItem
from app.models import (
    DiscoveryEvent,
    EventType,
    EvidenceSnapshot,
    SoftwareEntity,
    SourceState,
    StoreListing,
    TencentVersionObservation,
    VersionChangeCandidate,
)
from app.services.normalization import normalize_name, stable_fingerprint
from app.services import collector_runner as runner
from app.config import Settings


@pytest.fixture(autouse=True)
def _shadow_default(monkeypatch):
    monkeypatch.setattr(runner.settings, "tencent_version_decision_mode", "strict")
    monkeypatch.setattr(runner, "store_snapshot", lambda source, body, suffix: type("Stored", (), {"sha256": __import__("hashlib").sha256(body).hexdigest(), "path": f"/tmp/{source}/test.gz"})())


async def _seed(session, sid: str, name: str, old: str, software: SoftwareEntity | None = None):
    if software is None:
        software = SoftwareEntity(canonical_name=name, normalized_name=normalize_name(name), first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc), last_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc))
        session.add(software)
        await session.flush()
    payload = {
        "source": "tencent", "store_item_id": sid, "name": name, "normalized_name": normalize_name(name),
        "publisher_claimed": None, "version_claimed": old, "category": "1", "license_type": None,
        "store_date": None, "detail_url": f"https://pc.qq.com/detail/1/detail_{sid}.html",
        "download_reference": None, "icon_url": None, "os_claimed": None, "description": None,
        "raw_metadata": {"first_seen_announced": True},
    }
    listing = StoreListing(**payload, software_id=software.id, content_fingerprint=stable_fingerprint({k: v for k, v in payload.items() if k != "raw_metadata"}), first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc), last_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc), detail_verified_at=datetime(2026, 9, 1, tzinfo=timezone.utc))
    session.add(listing)
    await session.flush()
    return listing


def _item(sid: str, name: str, list_version: str | None, detail_version: str | None):
    detail = detail_version is not None
    item = CollectedItem(
        source="tencent", store_item_id=sid, name=name, version_claimed=detail_version if detail else list_version,
        category="1", detail_url=f"https://pc.qq.com/detail/1/detail_{sid}.html",
        raw_metadata={"luban": True, "tencent_list_version": list_version, "tencent_detail_observed": detail, "tencent_detail_version": detail_version, "detail_verified": detail},
        evidence_url=f"https://pc.qq.com/detail/1/detail_{sid}.html" if detail else "https://luban.m.qq.com/api/public/softReportApi/getSoftList?offset=0",
        evidence_body=(f"<html>{sid}:{detail_version}</html>".encode() if detail else f"{{\"s\":{sid},\"ver\":\"{list_version}\"}}".encode()),
        evidence_status=200,
        evidence_content_type="text/html" if detail else "application/json",
    )
    if detail:
        item.list_evidence_body = f"{{\"s\":{sid},\"ver\":\"{list_version}\"}}".encode()
        item.list_evidence_status = 200
        item.list_evidence_content_type = "application/json"
        item.list_evidence_url = "https://luban.m.qq.com/api/public/softReportApi/getSoftList?offset=0"
    else:
        item.list_evidence_body = item.evidence_body
        item.list_evidence_status = 200
        item.list_evidence_content_type = "application/json"
        item.list_evidence_url = item.evidence_url
    return item


async def _ingest(session, item, run_id):
    result = await runner._upsert_item(session, item, notify=True, crawl_run_id=run_id)
    await session.flush()
    return result


async def _candidates(session, listing):
    return list((await session.scalars(select(VersionChangeCandidate).where(VersionChangeCandidate.listing_id == listing.id))).all())


async def _events(session, listing):
    return list((await session.scalars(select(DiscoveryEvent).where(DiscoveryEvent.listing_id == listing.id, DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED))).all())


async def test_list_new_detail_old_is_conflict_and_never_notifies(db_session):
    listing = await _seed(db_session, "11501", "梵讯房屋管理系统", "7.943")
    await _ingest(db_session, _item("11501", listing.name, "7.944", "7.943"), "run-a")
    await _ingest(db_session, _item("11501", listing.name, "7.944", "7.943"), "run-b")
    candidates = await _candidates(db_session, listing)
    assert len(candidates) == 1
    assert candidates[0].status == "conflict"
    assert candidates[0].conflict_count == 2
    assert listing.version_claimed == "7.943"
    assert await _events(db_session, listing) == []


async def test_detail_unavailable_stays_pending(db_session):
    listing = await _seed(db_session, "321", "Firefox", "156.0.0.3")
    await _ingest(db_session, _item("321", listing.name, "157.0.1.583", None), "run-a")
    candidate = (await _candidates(db_session, listing))[0]
    assert candidate.status == "pending"
    assert candidate.detail_observation_count == 0
    assert listing.version_claimed == "156.0.0.3"
    assert await _events(db_session, listing) == []


async def test_second_distinct_detail_run_confirms_with_evidence(db_session):
    listing = await _seed(db_session, "10770", "我的世界", "1.18.42.14")
    await _ingest(db_session, _item("10770", listing.name, "1.18", "1.18.44.2"), "run-a")
    await _ingest(db_session, _item("10770", listing.name, "1.18", "1.18.44.2"), "run-a")
    assert await _events(db_session, listing) == []
    await _ingest(db_session, _item("10770", listing.name, "1.18", "1.18.44.2"), "run-b")
    candidates = await _candidates(db_session, listing)
    assert candidates[0].status == "confirmed"
    assert candidates[0].matching_detail_count == 2
    events = await _events(db_session, listing)
    assert len(events) == 1
    assert events[0].old_version == "1.18.42.14"
    assert events[0].new_version == "1.18.44.2"
    assert events[0].version_candidate_id == candidates[0].id
    observations = list((await db_session.scalars(select(TencentVersionObservation).where(TencentVersionObservation.candidate_id == candidates[0].id))).all())
    assert len(observations) >= 2
    assert all(o.evidence_snapshot_id for o in observations if o.channel == "detail")


async def test_rollback_closes_candidate_without_version_event(db_session):
    listing = await _seed(db_session, "7788", "测试软件", "2.0.0")
    await _ingest(db_session, _item("7788", listing.name, "2.1.0", "2.1.0"), "run-a")
    await _ingest(db_session, _item("7788", listing.name, "2.0.0", "2.0.0"), "run-b")
    assert (await _candidates(db_session, listing))[0].status == "rolled_back"
    assert listing.version_claimed == "2.0.0"
    assert await _events(db_session, listing) == []


async def test_same_entity_two_listings_one_release_event(db_session):
    first = await _seed(db_session, "59516", "WorkBuddy", "5.3.8")
    second = await _seed(db_session, "61056", "WorkBuddy", "5.3.8", await db_session.get(SoftwareEntity, first.software_id))
    for run in ("run-a", "run-b"):
        await _ingest(db_session, _item(first.store_item_id, first.name, "5.6", "5.6.2"), run)
        await _ingest(db_session, _item(second.store_item_id, second.name, "5.6", "5.6.2"), run)
    events = list((await db_session.scalars(select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED))).all())
    assert len(events) == 1
    assert (await _candidates(db_session, second))[0].status == "deduplicated"
    assert first.version_claimed == second.version_claimed == "5.6.2"
