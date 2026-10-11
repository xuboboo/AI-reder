# Task MS1: microsoft enrichment health must reach the source-health circuit
# breaker WITHOUT touching the deliberate "completed is always True" design
# (binding completion to enrichment health would hold runs PARTIAL on a
# transient 429, keep the baseline open forever and suppress all
# notifications — that design is asserted as unbroken here).
#
#   1. _enrichment_escalation: pure two-in-a-row gate; a single degraded run
#      is noise and must stay a plain success
#   2. collector level: a full displaycatalog outage still reports
#      completed=True while enrich_failed / enrich_failed_reason=
#      displaycatalog_outage / batches_total travel in walk_report, and every
#      known-but-unenriched id is still blanked (blanking regression)
#   3. collector level: a detail-fallback-only failure reports
#      detail_fallback_failed, still completed=True
#   4. runner level: two consecutive degraded runs escalate to
#      record_source_failure (and the health state actually worsens); a single
#      degraded run stays record_source_success with enrich_failed=True in the
#      health metadata
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem, CollectorError, SourceHTTPError
from app.collectors.microsoft import NEW_RELEASES_URL, MicrosoftStoreCollector
from app.config import Settings
from app.models import (
    Base,
    CrawlStatus,
    SourceHealthStatus,
    SourceState,
    StoreListing,
)
from app.services import collector_runner
from app.services.collector_runner import UpsertOutcome, _enrichment_escalation, run_collector

# Unknown source: the health gate allows it and no confirm_client is built.
SOURCE = "v11enrich"


# ----------------------------------------------------------------------
# Collector-level helpers (scripted fake fetch, no network)
# ----------------------------------------------------------------------
def build_workbook(tmp_path: Path, rows: list[tuple]) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["微软应用商店发现源 —— 清单模板（每行一个软件）", None])
    sheet.append(["带 * 为必填", None])
    sheet.append([None, None])
    sheet.append(["软件名*", "唯一ID*", "版本号", "图标URL", "详情/商店URL", "类目", "发布者"])
    for row in rows:
        sheet.append(list(row))
    path = tmp_path / "list.xlsx"
    workbook.save(path)
    return path


def make_product(
    pid: str = "9MSMJQD017X7",
    title: str = "Raft WSL",
    versions: tuple[str, ...] = ("23.4.0.0", "26.5.0.0", "26.5.1.0"),
) -> dict:
    return {
        "ProductId": pid,
        "LastModifiedDate": "2026-05-28T00:04:40.0000000Z",
        "LocalizedProperties": [
            {
                "Language": "zh-cn",
                "ProductTitle": title,
                "PublisherName": "Whitewater Foundry",
                "ShortDescription": "Run WSL distros on Windows",
                "Images": [
                    {"ImageType": "Logo", "SourceUrl": "https://img.example/logo.png", "Height": 256},
                ],
            }
        ],
        "DisplaySkuAvailabilities": [
            {
                "Sku": {
                    "Properties": {
                        "VersionString": "",
                        "LastUpdateDate": "2026-05-28T00:04:40.0000000Z",
                        "Packages": [{"PackageFullName": f"WhitewaterFoundry.App_{versions[-1]}_neutral_xx"}],
                    }
                }
            }
        ],
    }


def payload_text(products: list[dict]) -> str:
    return json.dumps({"Products": products})


class _FakeResponse:
    def __init__(self, text: str, url: str):
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url


def make_collector(
    tmp_path: Path,
    rows: list[tuple],
    *,
    known_ids: set[str],
    poll_ids: list[str],
    fetch,
) -> MicrosoftStoreCollector:
    build_workbook(tmp_path, rows)
    settings = Settings(_env_file=None,
        microsoft_list_file=str(tmp_path / "list.xlsx"),
        # No real pacing wanted in tests; the fallback delay would otherwise
        # sleep 2s per detail page.
        microsoft_detail_page_delay_seconds=0.0,
    )
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    collector.settings = settings
    collector.traffic_policy = {}
    collector.known_ids = known_ids
    ordered = list(poll_ids)
    collector.poll_ids = set(ordered)
    collector.poll_rank = {sid: rank for rank, sid in enumerate(ordered)}
    collector.fetch = fetch
    return collector


async def _drain(collector: MicrosoftStoreCollector) -> dict[str, Any]:
    return {item.store_item_id: item async for item in collector.collect_iter()}


# ----------------------------------------------------------------------
# 1. _enrichment_escalation: the two-in-a-row gate
# ----------------------------------------------------------------------
def test_escalation_fires_only_when_both_runs_degraded() -> None:
    assert _enrichment_escalation({"enrich_failed": True}, {"enrich_failed": True}) is True


def test_escalation_single_degraded_run_is_noise() -> None:
    # No previous run / previous was healthy / this run recovered.
    assert _enrichment_escalation(None, {"enrich_failed": True}) is False
    assert _enrichment_escalation({}, {"enrich_failed": True}) is False
    assert _enrichment_escalation({"enrich_failed": False}, {"enrich_failed": True}) is False
    assert _enrichment_escalation({"enrich_failed": True}, {"enrich_failed": False}) is False
    assert _enrichment_escalation({"enrich_failed": True}, None) is False


# ----------------------------------------------------------------------
# 2. Collector level: full displaycatalog outage
# ----------------------------------------------------------------------
async def test_full_displaycatalog_outage_keeps_completed_and_reports_reason(tmp_path: Path) -> None:
    calls: list[str] = []

    async def fake_fetch(url: str):
        if url == NEW_RELEASES_URL:
            return _FakeResponse("<html></html>", url)
        calls.append(url)
        raise SourceHTTPError(
            "displaycatalog 429 too many requests",
            kind="rate_limit",
            url=url,
            status_code=429,
        )

    collector = make_collector(
        tmp_path,
        [
            ("App A", "aaaaaaaaaaaa", "0.9.0.0", None, None, None, None),
            ("App B", "bbbbbbbbbbbb", "0.9.0.0", None, None, None, None),
        ],
        known_ids={"aaaaaaaaaaaa", "bbbbbbbbbbbb"},
        poll_ids=["aaaaaaaaaaaa"],
        fetch=fake_fetch,
    )

    items = await _drain(collector)
    report = collector.walk_report

    # The deliberate anti-degradation design is untouched: the workbook walk
    # itself cannot truncate, so completed stays True even on a full outage.
    assert report["completed"] is True
    assert report["enrich_failed"] is True
    assert report["enrich_failed_reason"] == "displaycatalog_outage"
    assert report["batches_total"] == 1
    assert report["interrupted_reason"] == "batch_failed"
    # Outage signature: the detail fallback never fired — only displaycatalog
    # batch URLs were requested, never a store detail page.
    assert calls and all("bigIds=" in url for url in calls)
    assert report["detail_fallback"] == 0
    assert report["fallback_deferred"] == 1
    # Blanking regression: every known id went unenriched this run, so the
    # stale workbook values must be blanked (the runner keeps stored values
    # instead of regressing them with weeks-old workbook copies).
    for sid in ("aaaaaaaaaaaa", "bbbbbbbbbbbb"):
        assert items[sid].name is None
        assert items[sid].version_claimed is None
        assert items[sid].icon_url is None
        assert items[sid].publisher_claimed is None
    # The attempted id carries the batch error; the untried one stays clean.
    assert "detail_error" in items["aaaaaaaaaaaa"].raw_metadata
    assert "detail_error" not in items["bbbbbbbbbbbb"].raw_metadata


# ----------------------------------------------------------------------
# 3. Collector level: fallback-only failure (batches healthy)
# ----------------------------------------------------------------------
async def test_fallback_only_failure_reports_detail_fallback_reason(tmp_path: Path) -> None:
    async def fake_fetch(url: str):
        if url == NEW_RELEASES_URL:
            return _FakeResponse("<html></html>", url)
        if "bigIds=" in url:
            # The batch succeeds and resolves one of the two requested ids;
            # resolved_any=True means this is NOT an empty-batch outage.
            return _FakeResponse(
                payload_text([make_product(pid="aaaaaaaaaaaa", title="App A")]),
                url,
            )
        raise CollectorError("detail page unreachable")

    collector = make_collector(
        tmp_path,
        [
            ("App A", "aaaaaaaaaaaa", None, None, None, None, None),
            ("App B", "bbbbbbbbbbbb", None, None, None, None, None),
        ],
        known_ids=set(),
        poll_ids=[],
        fetch=fake_fetch,
    )

    items = await _drain(collector)
    report = collector.walk_report

    assert report["completed"] is True
    assert report["enrich_failed"] is True
    assert report["enrich_failed_reason"] == "detail_fallback_failed"
    assert report["batches_total"] == 1
    assert report["failed_batches"] == []
    assert report["detail_fallback"] == 1
    # A genuinely NEW id keeps its workbook values even when its enrichment
    # failed (blanking only guards KNOWN ids against stale-workbook
    # regressions).
    assert items["bbbbbbbbbbbb"].name == "App B"
    assert items["bbbbbbbbbbbb"].raw_metadata["detail_error"]
    assert items["aaaaaaaaaaaa"].version_claimed == "26.5.1.0"


# ----------------------------------------------------------------------
# 4. Runner level: escalation on the second consecutive degraded run
# ----------------------------------------------------------------------
@pytest.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
def wire_runner(db_factory, monkeypatch):
    """Point run_collector's module-level deps at the test DB / fakes."""
    monkeypatch.setattr(collector_runner, "settings", Settings(_env_file=None))

    def _wire(collector_type, upsert) -> None:
        monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {SOURCE: collector_type})
        monkeypatch.setattr(collector_runner, "SessionLocal", db_factory)
        monkeypatch.setattr(collector_runner, "_upsert_item", upsert)

    return _wire


@pytest.fixture
def health_spy(monkeypatch):
    """Capture the runner's health calls while the REAL recorders still run,
    so the asserted health degradation is an actual state transition, not a
    stubbed one."""
    calls: list[dict] = []
    real_success = collector_runner.record_source_success
    real_failure = collector_runner.record_source_failure

    async def spy_success(session, state, **kwargs):
        calls.append({"kind": "success", "exc": None, "metadata": kwargs.get("metadata")})
        await real_success(session, state, **kwargs)

    async def spy_failure(session, state, exc, **kwargs):
        calls.append({"kind": "failure", "exc": exc, "metadata": kwargs.get("metadata")})
        await real_failure(session, state, exc, **kwargs)

    monkeypatch.setattr(collector_runner, "record_source_success", spy_success)
    monkeypatch.setattr(collector_runner, "record_source_failure", spy_failure)
    return calls


def _make_collector_type(walk_reports: list[dict]):
    """Each run pops the next scripted walk_report (read by the wrap-up)."""
    created: list = []

    class _Type:
        instances = created

        def __init__(self, **kwargs):
            self.closed = False
            created.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            self.closed = True
            return False

        async def collect_iter(self):
            self.walk_report = dict(walk_reports.pop(0) if walk_reports else {"completed": True})
            yield CollectedItem(
                source=SOURCE,
                store_item_id="enrich-item",
                name="Enrich App",
                version_claimed="1.0",
            )

    return _Type


async def _upsert_once(session, item, **kwargs):
    # Both rounds stream the same id; the unique (source, store_item_id)
    # constraint makes the second upsert a deliberate no-op.
    existing = await session.scalar(
        select(StoreListing).where(
            StoreListing.source == item.source,
            StoreListing.store_item_id == item.store_item_id,
        )
    )
    if existing is None:
        session.add(
            StoreListing(
                source=item.source,
                store_item_id=item.store_item_id,
                name=item.name,
                normalized_name=item.name,
                content_fingerprint=f"fp:{item.store_item_id}",
            )
        )
    return UpsertOutcome(status="new")


async def test_two_consecutive_degraded_runs_escalate_to_source_failure(
    wire_runner, health_spy, db_factory
) -> None:
    degraded = {
        "completed": True,
        "enrich_failed": True,
        "enrich_failed_reason": "displaycatalog_outage",
        "batches_total": 2,
    }
    wire_runner(_make_collector_type([degraded, dict(degraded)]), _upsert_once)

    run1 = await run_collector(SOURCE)
    run2 = await run_collector(SOURCE)

    # run.status stays SUCCEEDED in both rounds by design: completion must
    # never bind to enrichment health (baseline + notifications unaffected).
    assert run1.status == CrawlStatus.SUCCEEDED
    assert run2.status == CrawlStatus.SUCCEEDED
    # Round one passed as noise (no previous run to compare against), round
    # two escalated.
    assert [call["kind"] for call in health_spy] == ["success", "failure"]
    escalated = health_spy[1]
    assert "two runs in a row" in str(escalated["exc"])
    assert escalated["metadata"]["enrich_failed_reason"] == "displaycatalog_outage"
    # The breaker now actually sees the degradation.
    async with db_factory() as check:
        state = await check.scalar(select(SourceState).where(SourceState.source == SOURCE))
        assert state.health_status == SourceHealthStatus.DEGRADED
        assert state.last_error is not None and "two runs in a row" in state.last_error
    # The walk reports persisted in run metadata are what let round two see
    # round one's degradation.
    assert run1.metadata_json["list_walk"]["enrich_failed"] is True
    assert run2.metadata_json["list_walk"]["enrich_failed"] is True
    assert "enrichment degraded (displaycatalog_outage)" in run2.message


async def test_single_degraded_run_stays_success_with_enrich_metadata(
    wire_runner, health_spy, db_factory
) -> None:
    clean = {
        "completed": True,
        "enrich_failed": False,
        "enrich_failed_reason": None,
        "batches_total": 1,
    }
    degraded = {
        "completed": True,
        "enrich_failed": True,
        "enrich_failed_reason": "batches_failed",
        "batches_total": 1,
    }
    wire_runner(_make_collector_type([clean, degraded]), _upsert_once)

    run1 = await run_collector(SOURCE)
    run2 = await run_collector(SOURCE)

    assert run1.status == CrawlStatus.SUCCEEDED
    assert run2.status == CrawlStatus.SUCCEEDED
    # Single-run noise passes: no failure was ever recorded.
    assert [call["kind"] for call in health_spy] == ["success", "success"]
    assert health_spy[0]["metadata"]["enrich_failed"] is False
    assert health_spy[1]["metadata"]["enrich_failed"] is True
    async with db_factory() as check:
        state = await check.scalar(select(SourceState).where(SourceState.source == SOURCE))
        assert state.health_status == SourceHealthStatus.HEALTHY
    assert "enrichment degraded (batches_failed)" in run2.message
