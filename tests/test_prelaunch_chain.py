"""Isolated regressions for priority checks, fresh evidence and dead bindings."""
from datetime import timedelta
import gzip
import hashlib
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import (Base, AuditLog, EvidenceSnapshot, SourceHealthStatus, SourceState, StoreListing,
                        TargetedWatchEntry, TargetedWatchMatch, WatchedItem, Workspace)
from app.services import collector_runner as runner
from app.services import snapshots, targeted_watch
from app.timeutil import utcnow


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'chain.sqlite').as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(_env_file=None, notifications_enabled=False, snapshot_dir=tmp_path / "snapshots")
    monkeypatch.setattr(runner, "SessionLocal", factory)
    monkeypatch.setattr(runner, "settings", settings)
    monkeypatch.setattr(snapshots, "get_settings", lambda: settings)
    yield factory, settings
    await engine.dispose()


def listing(source, sid, **kwargs):
    return StoreListing(source=source, store_item_id=sid, name="Same Product", normalized_name="same product",
                        version_claimed="1.0.0", content_fingerprint="initial",
                        detail_url=f"https://example.org/{sid}", **kwargs)


@pytest.mark.parametrize("source", ["tencent", "qihoo360", "lenovo"])
@pytest.mark.parametrize("lane", ["hot", "watch"])
async def test_recheck_preserves_fresh_response(isolated, monkeypatch, source, lane):
    factory, settings = isolated
    body = f"fresh detail {source} {lane}".encode()
    class Collector:
        def __init__(self, **kwargs):
            self.client = SimpleNamespace(aclose=self.close)
        async def close(self):
            pass
        async def fetch_detail_for_recheck(self, row):
            return httpx.Response(200, content=body, headers={"content-type": "text/html"},
                                  request=httpx.Request("GET", row.detail_url)), SimpleNamespace(version_claimed="1.0.0")
    monkeypatch.setattr(runner, "COLLECTOR_TYPES", {source: Collector})
    monkeypatch.setattr(runner, "_load_auto_hot_sids", lambda: {"1001"} if lane == "hot" else set())
    async def hot(*args):
        return ["1001"] if lane == "hot" else []
    monkeypatch.setattr(runner, "_hot_candidates", hot)
    async with factory() as session:
        row = listing(source, "1001")
        session.add_all([row, SourceState(source=source, baseline_completed_at=utcnow())])
        await session.flush()
        session.add(WatchedItem(source=source, store_item_id="1001", name=row.name, listing_id=row.id))
        await session.commit()
    result = await getattr(runner, f"recheck_{lane}_source")(source, settings)
    assert result["checked"] == 1 and result["failed"] == 0
    async with factory() as session:
        evidence = await session.scalar(select(EvidenceSnapshot))
        assert evidence is not None
        assert evidence.sha256 == hashlib.sha256(body).hexdigest()
        with gzip.open(evidence.storage_path, "rb") as handle:
            assert handle.read() == body


@pytest.mark.parametrize("kind,live,expected", [("exact", True, 1), ("manual", True, 0),
                                                ("fuzzy", True, 0), ("exact", False, 0)])
async def test_dead_binding_repair_preserves_manual_and_history(isolated, kind, live, expected):
    factory, _ = isolated
    async with factory() as session:
        workspace = Workspace(name="test", slug="repair")
        dead = listing("tencent", "dead")
        dead.detail_url = None
        dead.raw_metadata = {"tencent_dead_detail": utcnow().isoformat()}
        good = listing("tencent", "good", detail_verified_at=utcnow() if live else None)
        session.add_all([workspace, dead, good]); await session.flush()
        entry = TargetedWatchEntry(workspace_id=workspace.id, name=dead.name, canonical_name="sameproduct")
        session.add(entry); await session.flush()
        old = TargetedWatchMatch(entry_id=entry.id, listing_id=dead.id, source="tencent",
                                store_item_id="dead", listing_name=dead.name, match_type=kind)
        good_binding = TargetedWatchMatch(entry_id=entry.id, listing_id=good.id, source="tencent",
                                         store_item_id="good", listing_name=good.name, match_type="exact")
        session.add_all([old, good_binding]); await session.commit()
        count = await targeted_watch.prune_unverifiable_auto_bindings(session, workspace.id)
        await session.commit()
        assert count == expected
        assert await session.get(StoreListing, dead.id) is not None
        assert await session.get(TargetedWatchMatch, good_binding.id) is not None
        assert (await session.get(TargetedWatchMatch, old.id) is None) == bool(expected)
        audits = list(await session.scalars(select(AuditLog)))
        assert len(audits) == expected
        if expected:
            assert audits[0].metadata_json["removed_listing_id"] == dead.id
            assert await targeted_watch.prune_unverifiable_auto_bindings(session, workspace.id) == 0


async def test_request_checkpoint_shares_throttle_and_does_not_recurse():
    from app.collectors.tencent import TencentCollector
    settings = Settings(_env_file=None, respect_robots=False, max_retries=1,
                        tencent_request_delay_seconds=0)
    async with TencentCollector(settings=settings) as collector:
        calls = []
        async def checkpoint():
            calls.append("priority")
        collector.request_checkpoint = checkpoint
        await collector.client.aclose()
        collector.client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="ok")))
        async def throttle():
            calls.append("throttle")
        collector._throttle = throttle
        await collector.fetch("https://example.org/list")
        assert calls == ["priority", "throttle"]


@pytest.mark.parametrize("gate", ["owned", "other_owner", "expired", "cooldown", "blocked", "disabled", "cooldown_until"])
async def test_full_crawl_priority_obeys_owner_and_health(isolated, monkeypatch, gate):
    from app.services.crawl_priority import CrawlPriorityRechecks, request_owner
    from app.models import SourceHealthStatus
    factory, settings = isolated
    async with factory() as session:
        row = listing("qihoo360", "1001", detail_verified_at=utcnow()-timedelta(hours=8))
        state = SourceState(source="qihoo360", lease_owner="mine", lease_expires_at=utcnow()+timedelta(hours=2))
        if gate == "other_owner": state.lease_owner = "other"
        if gate == "expired": state.lease_expires_at = utcnow()-timedelta(seconds=1)
        if gate == "cooldown": state.health_status = SourceHealthStatus.COOLDOWN
        if gate == "blocked": state.health_status = SourceHealthStatus.BLOCKED
        if gate == "disabled": state.health_status = SourceHealthStatus.DISABLED
        if gate == "cooldown_until": state.cooldown_until = utcnow()+timedelta(minutes=10)
        session.add_all([row, state]); await session.flush()
        session.add(WatchedItem(source="qihoo360", store_item_id="1001", name=row.name, listing_id=row.id))
        await session.commit()
    emitted = []
    class Collector:
        source = "qihoo360"
        poll_ids = {"1001"}
        async def fetch_detail_for_recheck(self, row):
            # Same request checkpoint is reached by nested detail requests.
            await priority()
            return httpx.Response(200, text="fresh", request=httpx.Request("GET", row.detail_url)), SimpleNamespace(version_claimed="1.0.1")
    async def emit(item):
        emitted.append(item)
    async def no_hot(*args): return []
    monkeypatch.setattr(runner, "_hot_candidates", no_hot)
    collector = Collector()
    priority = CrawlPriorityRechecks(collector, settings=settings, owner="mine", session_factory=factory,
                                     enqueue=emit, auto_hot_sids=set())
    # Ingestion/confirmation requests must never enqueue into their own queue.
    await priority()
    assert not emitted
    token = request_owner.set("mine")
    try:
        await priority()
    finally:
        request_owner.reset(token)
    assert len(emitted) == (1 if gate == "owned" else 0)
    if emitted:
        assert emitted[0].item.evidence_body == b"fresh"
        assert emitted[0].item.version_claimed == "1.0.1"
        assert "1001" not in collector.poll_ids
        token = request_owner.set("mine")
        try:
            await priority()  # Not rescheduled while persistence is queued.
        finally:
            request_owner.reset(token)
        assert len(emitted) == 1


@pytest.mark.parametrize("source", ["tencent", "qihoo360", "lenovo"])
async def test_real_crawl_priority_event_evidence_outbox_and_delivery(isolated, monkeypatch, source):
    from app.collectors.qihoo360 import Qihoo360Collector
    from app.collectors.base import CollectedItem
    from app.models import DiscoveryEvent, EventType, NotificationOutbox, NotificationStatus
    from app.services import notifications
    import app.db
    import app.collectors.qihoo360 as qihoo
    factory, original = isolated
    settings = original.model_copy(update={"notifications_enabled": True,
        "generic_webhook_url": "https://example.test/hook", "respect_robots": False,
        "feishu_webhook_url": "", "dingtalk_webhook_url": "", "ntfy_topic": "",
        "notification_send_delay_seconds": 0, "max_retries": 1, "notify_metadata_changed": False})
    assert settings.enabled_notification_channels() == ["webhook"]
    monkeypatch.setattr(runner, "settings", settings)
    monkeypatch.setattr(notifications, "get_settings", lambda: settings)
    monkeypatch.setattr(app.db, "SessionLocal", factory)
    monkeypatch.setattr(qihoo, "_latest_complete_snapshot", lambda **kwargs: {})
    monkeypatch.setattr(qihoo, "_debug_write", lambda *args, **kwargs: None)
    async def no_hot(*args): return []
    monkeypatch.setattr(runner, "_hot_candidates", no_hot)
    monkeypatch.setattr(runner, "_load_auto_hot_sids", lambda: set())
    monkeypatch.setattr(runner, "_load_hot_software", lambda: set())
    requests = []
    class Collector(Qihoo360Collector):
        @property
        def request_delay_seconds(self): return 0
        async def __aenter__(self):
            await self.client.aclose()
            self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
            return self
        def respond(self, request):
            requests.append(request.url.path)
            return httpx.Response(200, content=b"fresh verified version 1.0.1")
        async def fetch_detail_for_recheck(self, row):
            return await self.fetch(row.detail_url), SimpleNamespace(version_claimed="1.0.1")
        async def collect_iter(self):
            await self.fetch("https://example.org/list")
            assert requests == ["/list"]  # Discovery cannot wait behind checks.
            self.priority_rechecks_ready = True
            await self.fetch("https://example.org/rotation")
            yield CollectedItem(source=source, store_item_id="tail", name="Unrelated Tail",
                                version_claimed="1.0.0", detail_url="https://example.org/tail")
    Collector.source = source
    monkeypatch.setattr(runner, "COLLECTOR_TYPES", {source: Collector})
    async with factory() as session:
        row = listing(source, "1001", detail_verified_at=utcnow()-timedelta(hours=8),
                      pending_version_bump={"candidate": "1.0.1", "old": "1.0.0",
                                            "first_seen_at": (utcnow()-timedelta(minutes=5)).isoformat()},
                      raw_metadata={"first_seen_announced": True})
        tail = listing(source, "tail")
        tail.name, tail.normalized_name = "Unrelated Tail", "unrelated tail"
        tail.raw_metadata = {"first_seen_announced": True}
        session.add_all([row, tail, SourceState(source=source, baseline_completed_at=utcnow()-timedelta(days=1),
                         health_status=SourceHealthStatus.HEALTHY, current_rpm_limit=60000, base_rpm_limit=60000)])
        await session.flush()
        session.add(WatchedItem(source=source, store_item_id="1001", name=row.name, listing_id=row.id))
        await session.commit()
    run = await runner.run_collector(source)
    assert run.error_count == 0
    assert requests == ["/list", "/1001", "/rotation"]
    assert run.fetched_count == 1  # Detail checks cannot invent list coverage.
    assert run.metadata_json["priority_rechecks"] == {"checked": 1, "failed": 0}
    async with factory() as session:
        watch = await session.scalar(select(WatchedItem))
        assert watch.last_checked_at is not None
        event = await session.scalar(select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED))
        assert event is not None and event.evidence_snapshot_id is not None
        evidence = await session.get(EvidenceSnapshot, event.evidence_snapshot_id)
        assert evidence.sha256 == hashlib.sha256(b"fresh verified version 1.0.1").hexdigest()
        outbox = await session.scalar(select(NotificationOutbox).where(NotificationOutbox.event_id == event.id))
        assert outbox is not None and outbox.status == NotificationStatus.PENDING
        assert outbox.created_at >= event.created_at
        all_outbox = list(await session.scalars(select(NotificationOutbox)))
        assert len(all_outbox) == 1, [(o.channel_key, o.event_id, o.workspace_id) for o in all_outbox]
    # Real claiming/CAS completion, with the external channel isolated.
    sent = []
    async def deliver(channel, config, payload, **kwargs):
        sent.append(payload)
        return notifications.DeliveryResult(200, "ok")
    monkeypatch.setattr(notifications, "send_channel_config", deliver)
    result = await notifications.process_pending_once(settings)
    assert result["sent"] == 1 and len(sent) == 1
    assert (await notifications.process_pending_once(settings))["sent"] == 0
    async with factory() as session:
        outbox = await session.scalar(select(NotificationOutbox))
        assert outbox.status == NotificationStatus.SENT and outbox.attempt_count == 1
        assert (outbox.sent_at-outbox.created_at).total_seconds() < 60


@pytest.mark.parametrize("guard", ["operator_alias", "other_product", "publisher", "platform", "other_source", "stale", "excluded"])
async def test_binding_cleanup_requires_trustworthy_existing_same_software(isolated, monkeypatch, guard):
    from app.models import SourceExclusion
    from app.services import watchlist
    factory, _ = isolated
    monkeypatch.setattr(watchlist, "_load_aliases", lambda: {"Same Product": [("tencent", "dead")]} if guard == "operator_alias" else {})
    async with factory() as session:
        workspace = Workspace(name="safe cleanup", slug="safe")
        dead = listing("tencent", "dead", raw_metadata={"tencent_dead_detail": "confirmed"})
        dead.detail_url = None
        good = listing("tencent", "good", detail_verified_at=utcnow())
        if guard == "other_product": good.name = "Same Product Teacher Edition"
        if guard == "publisher": good.publisher_claimed = "Other Publisher"
        if guard == "platform": good.os_claimed = "Android"
        if guard == "other_source": good.source = "lenovo"
        if guard == "stale": good.detail_verified_at = utcnow()-timedelta(days=30)
        session.add_all([workspace, dead, good]); await session.flush()
        entry = TargetedWatchEntry(workspace_id=workspace.id, name="Same Product", canonical_name="sameproduct")
        session.add(entry); await session.flush()
        for row in (dead, good):
            session.add(TargetedWatchMatch(entry_id=entry.id, listing_id=row.id, source=row.source,
                       store_item_id=row.store_item_id, listing_name=row.name, match_type="exact"))
        if guard == "excluded":
            session.add(SourceExclusion(source="tencent", store_item_id="good", reason="excluded"))
        await session.commit()
        assert await targeted_watch.prune_unverifiable_auto_bindings(session, workspace.id) == 0
        assert not list(await session.scalars(select(AuditLog)))


async def test_dead_shell_not_automatically_rebound(isolated, monkeypatch):
    factory, _ = isolated
    async with factory() as session:
        dead = listing("tencent", "dead", raw_metadata={"tencent_dead_detail": "confirmed"})
        dead.detail_url = None
        live = listing("tencent", "live")
        session.add_all([dead, live]); await session.commit()
        index = await targeted_watch._load_listing_hits(session)
        assert ("tencent", "dead") not in index.by_key
        assert ("tencent", "live") in index.by_key
        from app.services import watchlist
        monkeypatch.setattr(watchlist, "_load_aliases", lambda: {"same product": [("tencent", "dead")]})
        protected = await targeted_watch._load_listing_hits(session)
        assert ("tencent", "dead") in protected.by_key  # Operator choice is retained, including unavailable targets.


@pytest.mark.parametrize("source", ["tencent", "qihoo360", "lenovo"])
async def test_priority_and_rotation_share_budget_without_capping_new_ids(source):
    from app.collectors import COLLECTOR_TYPES
    collector = COLLECTOR_TYPES[source](settings=Settings(_env_file=None), known_ids={"known"})
    try:
        collector.known_detail_budget = 2
        assert collector.claim_known_detail("known")
        assert collector.claim_known_detail("known")
        assert not collector.claim_known_detail("known")
        for _ in range(10):
            assert collector.claim_known_detail("genuinely-new")
        assert collector.known_detail_requests == 2
        from app.collectors.base import detail_request_id
        seen = []
        async def enrich(row):
            with collector.detail_request(row.store_item_id):
                assert detail_request_id.get() == (source, row.store_item_id)
                assert collector.priority_rechecks_ready == (row.store_item_id == "known")
                seen.append(row.store_item_id)
            return row
        rows = [listing(source, "known"), listing(source, "genuinely-new")]
        result = [row async for row in collector.enrich_in_priority_order(enrich, lambda: iter(rows), limit=2)]
        assert seen == ["genuinely-new", "known"]
        assert [row.store_item_id for row in result] == seen
        assert collector.priority_rechecks_ready is False
        assert detail_request_id.get() is None
    finally:
        await collector.client.aclose()


@pytest.mark.parametrize("source", ["tencent", "qihoo360", "lenovo"])
async def test_recheck_missing_version_cannot_reuse_catalog_version(source, monkeypatch):
    from app.collectors import COLLECTOR_TYPES
    collector = COLLECTOR_TYPES[source](settings=Settings(_env_file=None))
    async def html(url):
        body = ('<html><title>Same Product</title><h1 class="soft-name">Same Product</h1>'
                + ('x' * 3200) + '</html>')
        return httpx.Response(200, text=body, request=httpx.Request("GET", url))
    async def api(*args):
        return httpx.Response(200, json={"status": 0, "data": {"softID": "1001", "softName": "Same Product"}},
                              request=httpx.Request("POST", "https://example.org/detail"))
    monkeypatch.setattr(collector, "fetch", html)
    if source == "lenovo": monkeypatch.setattr(collector, "_api", api)
    try:
        _, parsed = await collector.fetch_detail_for_recheck(listing(source, "1001"))
        assert parsed.version_claimed is None
    finally:
        await collector.client.aclose()
