"""Active-source, historical-read and bounded-export HTTP contracts."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app import api, db, monitoring_api
from app.config import Settings
from app.models import (
    Base, DiscoveryEvent, EventType, NotificationOutbox, NotificationStatus,
    SoftwareEntity, SourceHealthEvent, SourceHealthStatus, SourceState,
    StoreListing, User, UserRole,
)
from app.services import collector_runner, notifications, source_health
from app.services.email_report import collect_report_events
from app.source_registry import ACTIVE_SOURCE_KEYS
from app.timeutil import utcnow
from app.workers import source_health_worker


@pytest.fixture()
async def runtime_harness(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings.model_construct(microsoft_enabled=True, yingyongbao_enabled=True, notification_send_delay_seconds=0)
    user = User(id="audit-owner", workspace_id="audit-workspace", role=UserRole.OWNER)
    application = FastAPI()
    application.include_router(api.router)
    application.include_router(monitoring_api.router)

    async def session_dependency():
        async with maker() as session:
            yield session

    application.dependency_overrides[api.get_session] = session_dependency
    application.dependency_overrides[api.get_current_user] = lambda: user
    application.dependency_overrides[api.require_csrf] = lambda: user
    application.dependency_overrides[api.get_settings] = lambda: settings
    monkeypatch.setattr(db, "SessionLocal", maker)
    monkeypatch.setattr(source_health_worker, "SessionLocal", maker)
    monkeypatch.setattr(source_health_worker, "get_settings", lambda: settings)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://audit.test") as client:
            yield SimpleNamespace(client=client, maker=maker, settings=settings)
    finally:
        application.dependency_overrides.clear()
        await engine.dispose()


async def seed_catalog(harness, count=3):
    now = utcnow()
    async with harness.maker() as session:
        for source in (*ACTIVE_SOURCE_KEYS, "microsoft"):
            entity = SoftwareEntity(canonical_name=f"{source} product", normalized_name=source)
            session.add(entity)
            await session.flush()
            for index in range(count):
                listing = StoreListing(
                    id=f"{source}-{index:05d}", source=source, store_item_id=f"{index:010d}",
                    software_id=entity.id, name=f"={source} {index}", normalized_name=f"{source} {index}",
                    version_claimed="1.0", category=source, content_fingerprint="audit",
                    first_seen_at=now, last_seen_at=now,
                    # The events feed hides rows whose detail_url was cleared
                    # as a verified-dead link (2026-12-16 change). Seeded live
                    # listings need a URL to represent healthy catalog rows.
                    detail_url=f"https://example.test/{source}/{index}",
                    raw_metadata={"large_unused_blob": "x" * 1000},
                )
                session.add(listing)
                await session.flush()
                session.add(DiscoveryEvent(listing_id=listing.id, event_type=EventType.STORE_FIRST_SEEN, created_at=now))
        await session.commit()


async def test_state_initialization_never_creates_a_retired_row(runtime_harness):
    response = await runtime_harness.client.get("/api/v1/source-states")
    assert response.status_code == 200
    assert {row["source"] for row in response.json()} == set(ACTIVE_SOURCE_KEYS)
    async with runtime_harness.maker() as session:
        assert await session.get(SourceState, "microsoft") is None


@pytest.mark.parametrize("path", [
    "/crawl/microsoft", "/source-health/microsoft/probe", "/source-health/microsoft/half-open",
])
async def test_retired_mutations_are_rejected_before_external_io(runtime_harness, monkeypatch, path):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("retired source must not execute")
    monkeypatch.setattr(api, "run_collector", forbidden)
    monkeypatch.setattr(api, "run_source_probe", forbidden)
    response = await runtime_harness.client.post("/api/v1" + path)
    assert response.status_code == 404


@pytest.mark.parametrize("service", [collector_runner.run_collector, source_health.run_source_probe])
async def test_retired_services_reject_direct_invocation(service):
    with pytest.raises(ValueError, match="unknown source"):
        await service("microsoft")


async def test_probe_worker_ignores_retired_even_with_legacy_enabled_setting(runtime_harness):
    async with runtime_harness.maker() as session:
        session.add(SourceState(source="microsoft", health_status=SourceHealthStatus.HEALTHY, next_probe_at=utcnow()))
        await session.commit()
    await source_health_worker._ensure_states()
    due = await source_health_worker._due_sources()
    assert "microsoft" not in due
    # Curated availability is normally observed by version checks, without
    # an extra healthy probe; the recovery lane still covers degradation.
    assert set(due) == set(ACTIVE_SOURCE_KEYS) - {"yingyongbao"}
    async with runtime_harness.maker() as session:
        curated = await session.get(SourceState, "yingyongbao")
        curated.health_status = SourceHealthStatus.DEGRADED
        curated.next_probe_at = utcnow()
        await session.commit()
    assert set(await source_health_worker._due_sources()) == set(ACTIVE_SOURCE_KEYS)


async def test_probe_worker_honors_disabled_active_source(runtime_harness):
    runtime_harness.settings.yingyongbao_enabled = False
    await source_health_worker._ensure_states()
    async with runtime_harness.maker() as session:
        curated = await session.get(SourceState, "yingyongbao")
        curated.health_status = SourceHealthStatus.DEGRADED
        curated.next_probe_at = utcnow()
        await session.commit()
    due = await source_health_worker._due_sources()
    assert set(due) == set(ACTIVE_SOURCE_KEYS) - {"yingyongbao"}


@pytest.mark.parametrize("endpoint", ["listings", "events"])
async def test_live_reads_hide_retired_and_explicit_audit_reads_keep_history(runtime_harness, endpoint):
    await seed_catalog(runtime_harness, count=1)
    client = runtime_harness.client
    live = await client.get(f"/api/v1/{endpoint}")
    assert live.status_code == 200, live.text
    sources = {row["listing"]["source"] if endpoint == "events" else row["source"] for row in live.json()}
    assert sources == set(ACTIVE_SOURCE_KEYS)
    history = await client.get(f"/api/v1/{endpoint}?source=microsoft&include_retired=true")
    assert history.status_code == 200 and len(history.json()) == 1
    hidden = await client.get(f"/api/v1/{endpoint}?source=microsoft")
    assert hidden.status_code == 200 and hidden.json() == []
    async with runtime_harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "microsoft")) == 1


async def test_dashboard_trend_buckets_by_app_timezone(runtime_harness):
    """北京 00:00-08:00 的事件必须落在当天的柱子上，而不是前一根。"""
    await seed_catalog(runtime_harness, count=1)
    tz = ZoneInfo("Asia/Shanghai")
    now_local = datetime.now(tz)
    # 昨天北京时间 00:30 → 其 UTC 日期是“前天”，旧实现会记错一根柱子
    target_local = (now_local - timedelta(days=1)).replace(hour=0, minute=30, second=0, microsecond=0)
    expected_day = target_local.date().isoformat()
    previous_day = (target_local.date() - timedelta(days=1)).isoformat()
    async with runtime_harness.maker() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
        session.add(DiscoveryEvent(
            listing_id=listing.id, event_type=EventType.STORE_VERSION_CHANGED,
            created_at=target_local.astimezone(timezone.utc),
        ))
        await session.commit()
    response = await runtime_harness.client.get("/api/v1/dashboard/stats")
    assert response.status_code == 200, response.text
    trend = {row["date"]: row for row in response.json()["trend"]}
    assert expected_day in trend, f"{expected_day} missing from {sorted(trend)}"
    assert trend[expected_day]["updates"] >= 1
    assert trend.get(previous_day, {}).get("updates", 0) == 0


async def test_dashboard_and_reports_share_active_source_scope(runtime_harness):
    await seed_catalog(runtime_harness, count=1)
    response = await runtime_harness.client.get("/api/v1/dashboard/stats")
    assert response.status_code == 200, response.text
    stats = response.json()
    assert stats["source_total"] == len(ACTIVE_SOURCE_KEYS)
    assert stats["total_software"] == stats["total_listings"] == len(ACTIVE_SOURCE_KEYS)
    assert {row["source"] for row in stats["source_breakdown"]} == set(ACTIVE_SOURCE_KEYS)
    assert "microsoft" not in {row["category"] for row in stats["top_categories"]}
    async with runtime_harness.maker() as session:
        now = utcnow()
        report = await collect_report_events(session, now - timedelta(days=1), now + timedelta(days=1))
    assert {row["source"] for row in report} == set(ACTIVE_SOURCE_KEYS)


async def test_export_pages_are_bounded_stable_and_formula_safe(runtime_harness):
    await seed_catalog(runtime_harness)
    client = runtime_harness.client
    pages = []
    for offset in (0, 2, 4):
        response = await client.get(f"/api/v1/listings/export?source=tencent&limit=2&offset={offset}")
        assert response.status_code == 200, response.text
        assert response.headers["x-export-limit"] == "2"
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert len(rows) <= 2
        assert all(row["name"].startswith("'=") for row in rows)
        pages.extend(row["store_item_id"] for row in rows)
    assert pages == ["0000000000", "0000000001", "0000000002"]
    history = await client.get("/api/v1/listings/export?source=microsoft&include_retired=true")
    assert len(list(csv.DictReader(io.StringIO(history.text)))) == 3
    hidden = await client.get("/api/v1/listings/export?source=microsoft")
    assert list(csv.DictReader(io.StringIO(hidden.text))) == []


@pytest.mark.parametrize("query", ["limit=10001", "limit=0", "offset=-1"])
async def test_export_rejects_unbounded_or_invalid_pages(runtime_harness, query):
    response = await runtime_harness.client.get(f"/api/v1/listings/export?{query}")
    assert response.status_code == 422


async def test_retired_events_and_health_transitions_never_enqueue(runtime_harness):
    listing = StoreListing(source="microsoft", name="Archived", store_item_id="archived")
    event = DiscoveryEvent(event_type=EventType.STORE_FIRST_SEEN)
    assert notifications.should_notify(event, listing, runtime_harness.settings) is False
    async with runtime_harness.maker() as session:
        assert await notifications.enqueue_event_notifications(session, event, listing, runtime_harness.settings) == 0
        state = SourceState(source="microsoft")
        transition = SourceHealthEvent(source="microsoft", new_status=SourceHealthStatus.DEGRADED)
        assert await source_health._enqueue_transition_notifications(session, transition, state, runtime_harness.settings) == 0
        assert await session.scalar(select(func.count()).select_from(NotificationOutbox)) == 0


async def test_retired_pending_delivery_is_preserved_as_dead_without_sending(runtime_harness, monkeypatch):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("retired notification must never reach a provider")
    monkeypatch.setattr(notifications, "send_channel_config", forbidden)
    async with runtime_harness.maker() as session:
        row = NotificationOutbox(channel="webhook", channel_key="env:webhook", payload_json={"source": "microsoft"})
        session.add(row)
        await session.commit()
        row_id = row.id
    stats = await notifications.process_pending_once(runtime_harness.settings)
    assert stats["dead"] == 1 and stats["sent"] == 0 and stats["failed"] == 0
    async with runtime_harness.maker() as session:
        row = await session.get(NotificationOutbox, row_id)
        assert row.status == NotificationStatus.DEAD
        assert row.payload_json == {"source": "microsoft"}
        assert "retired" in row.last_error


async def test_software_and_crawl_history_require_explicit_opt_in(runtime_harness):
    from app.models import CrawlRun
    await seed_catalog(runtime_harness, count=1)
    async with runtime_harness.maker() as session:
        session.add_all(CrawlRun(source=key) for key in (*ACTIVE_SOURCE_KEYS, "microsoft"))
        await session.commit()
    software = await runtime_harness.client.get("/api/v1/software")
    assert software.status_code == 200 and len(software.json()) == len(ACTIVE_SOURCE_KEYS)
    history = await runtime_harness.client.get("/api/v1/software?include_retired=true")
    assert history.status_code == 200 and len(history.json()) == len(ACTIVE_SOURCE_KEYS) + 1
    for include_retired, expected in ((False, set(ACTIVE_SOURCE_KEYS)), (True, {*ACTIVE_SOURCE_KEYS, "microsoft"})):
        response = await runtime_harness.client.get(f"/api/v1/crawl-runs?include_retired={str(include_retired).lower()}")
        assert response.status_code == 200
        assert {row["source"] for row in response.json()} == expected


async def test_runtime_health_metrics_and_timeline_exclude_retired(runtime_harness):
    from app.models import SourceHealthSample, SourceProbeType
    from app.services.runtime_monitoring import collect_source_health
    from app.services.prometheus_snapshot import render_database_metrics
    async with runtime_harness.maker() as session:
        session.add_all(SourceState(source=key, health_status=SourceHealthStatus.HEALTHY, health_score=100) for key in ACTIVE_SOURCE_KEYS)
        session.add(SourceState(source="microsoft", health_status=SourceHealthStatus.BLOCKED, health_score=0))
        await session.flush()
        session.add_all(SourceHealthSample(source=key, probe_type=SourceProbeType.NETWORK,
            health_status=SourceHealthStatus.HEALTHY, success=key != "microsoft") for key in (*ACTIVE_SOURCE_KEYS, "microsoft"))
        await session.commit()
        health = await collect_source_health(session)
        metrics = await render_database_metrics(session)
        assert health["healthy_count"] == len(ACTIVE_SOURCE_KEYS) and health["unhealthy_count"] == 0
        assert health["average_health_score"] == 100
        assert {row["source"] for row in health["sources"]} == set(ACTIVE_SOURCE_KEYS)
        assert 'source="microsoft"' not in metrics
        assert all(f'source="{key}"' in metrics for key in ACTIVE_SOURCE_KEYS)
        assert await session.get(SourceState, "microsoft") is not None
    response = await runtime_harness.client.get("/api/v1/system/monitoring/timeline")
    assert response.status_code == 200, response.text
    assert sum(point["source_probes_failed"] for point in response.json()["points"]) == 0
    assert sum(point["source_probes_ok"] for point in response.json()["points"]) == len(ACTIVE_SOURCE_KEYS)


async def test_catalog_resolution_and_heat_exclude_retired_only_products(runtime_harness):
    from app.models import SoftwareLibraryItem
    from app.resolvers.base import ResolverContext
    from app.resolvers.catalog import CatalogResolver
    from app.services.software_heat import collect_keywords
    await seed_catalog(runtime_harness, count=1)
    async with runtime_harness.maker() as session:
        for listing in (await session.scalars(select(StoreListing))).all():
            listing.name = "Audit Shared Product"
            listing.normalized_name = "auditsharedproduct"
        manual = SoftwareEntity(canonical_name="Independent product", normalized_name="independentproduct")
        session.add(manual)
        await session.flush()
        item = SoftwareLibraryItem(name="Audit Shared Product", normalized_name="auditsharedproduct")
        context = ResolverContext(session=session, settings=runtime_harness.settings,
            client=runtime_harness.client, item=item)
        observations = await CatalogResolver().resolve(context)
        assert {row.source_name for row in observations} == set(ACTIVE_SOURCE_KEYS)
        keywords = await collect_keywords(session)
        assert {name for _, name in keywords} == {*(f"{key} product" for key in ACTIVE_SOURCE_KEYS), "Independent product"}
        # A shared entity still belongs to the live catalog if another source is active.
        retired = await session.scalar(select(StoreListing).where(StoreListing.source == "microsoft"))
        active = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
        active.software_id = retired.software_id
        await session.flush()
        assert "microsoft product" in {name for _, name in await collect_keywords(session)}


async def test_large_catalog_export_uses_default_cap_and_final_page(runtime_harness):
    from sqlalchemy import event, insert
    total = 10005
    async with runtime_harness.maker() as session:
        await session.execute(insert(StoreListing), [
            {"id": f"large-{index:06d}", "source": "tencent", "store_item_id": str(index),
             "name": f"Product {index}", "normalized_name": f"product{index}", "content_fingerprint": "audit",
             "last_seen_at": utcnow(), "raw_metadata": {"unused": "x" * 1000}}
            for index in range(total)
        ])
        await session.commit()
        engine = session.bind
    selected = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT") and "store_listings" in statement:
            selected.append(statement)
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        first = await runtime_harness.client.get("/api/v1/listings/export")
        tail = await runtime_harness.client.get("/api/v1/listings/export?offset=10000")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert first.status_code == tail.status_code == 200
    first_rows = list(csv.DictReader(io.StringIO(first.text)))
    tail_rows = list(csv.DictReader(io.StringIO(tail.text)))
    assert first.headers["x-export-limit"] == "10000"
    assert len(first_rows) == 10000 and len(tail_rows) == 5
    assert {row["store_item_id"] for row in first_rows}.isdisjoint({row["store_item_id"] for row in tail_rows})
    assert selected and all("raw_metadata" not in statement and "description" not in statement for statement in selected)
