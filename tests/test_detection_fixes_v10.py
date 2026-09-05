# Regression tests for the v10 review fixes:
#   1. precision-loss guard allows same-major shorter real upgrades
#   2. date-format guard allows forward date-versioned releases
#   3. evidence fusion: stale-authority override + suppressed-newer signal
#   4. review: newer_credible_suppressed reason
#   5. html no-capture-group version carving
#   6. winget right-edge version validation
#   7. version-bump confirmation window expiry
#   8. monitor scheduler duplicate-task pile-up cap
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import regex as regex_mod
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.algorithms.evidence import ALGORITHM_VERSION, CandidateObservation, fuse_observations
from app.algorithms.review import assess_update
from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, SoftwareLibraryItem, StoreListing, TaskRecord, TaskStatus, Workspace
from app.resolvers.html import version_from_match
from app.resolvers.winget import _parse_tokens_row
from app.services.collector_runner import _date_format_flip, _dateish_ym, _precision_reduced, _upsert_item


# ---------------------------------------------------------------------------
# 1. Precision-loss guard
# ---------------------------------------------------------------------------


def test_precision_loss_allows_same_major_upgrade() -> None:
    # 7.0.6.771 -> 7.1 is a real in-major upgrade spelled with fewer segments.
    assert not _precision_reduced("7.0.6.771", "7.1")
    assert not _precision_reduced("7.0.0.764", "7.1")
    # Still blocked: junk flaps and true downgrades.
    assert _precision_reduced("1.0", "2")
    assert _precision_reduced("1.8", "3")
    assert _precision_reduced("1.0", "2003")
    assert _precision_reduced("1.0 20090729", "20090729")
    assert _precision_reduced("7.0.6.771", "7.0")
    # Precision gain / equal segments unchanged.
    assert not _precision_reduced("4.34", "4.34.0.8979")
    assert not _precision_reduced("7.0.0.764", "7.0.6.771")
    assert not _precision_reduced(None, "1.0")


# ---------------------------------------------------------------------------
# 2. Date-format guard
# ---------------------------------------------------------------------------


def test_date_flip_allows_forward_date_bump() -> None:
    # Same-format dashed/dotted forward month change announces.
    assert not _date_format_flip("2012.01", "2012.03")
    assert not _date_format_flip("2012-01-01", "2012-03-01")
    # Cross-format flips and compact pairs stay blocked (legacy incident corpus).
    assert _date_format_flip("2019-04-02", "2019.3")
    assert _date_format_flip("2012-02-14", "2012.01")
    assert _date_format_flip("20090729", "20120214")
    assert _date_format_flip("20150302", "2015.04")
    # Slot switches between a real number and a date stay blocked.
    assert _date_format_flip("2.0", "2014.11")
    assert _date_format_flip("1987-08-01", "1.0")
    # Same-format day-precision re-rendering and backwards moves stay blocked.
    assert _date_format_flip("2019-04", "2019.04.02")
    assert _date_format_flip("2012.03", "2012.01")


def test_dateish_ym_handles_non_zero_padded_fields() -> None:
    # Non-zero-padded dashed fields must be split on the separator: slicing
    # the concatenated digits reads "2015-3-2" as (2015, 32) and poisons the
    # forward/backward ordering.
    assert _dateish_ym("2015-3-2") == (2015, 3)
    assert _dateish_ym("2015-3-12") == (2015, 3)
    assert _dateish_ym("2012-02-14") == (2012, 2)
    assert _dateish_ym("2012.01") == (2012, 1)
    assert _dateish_ym("20150302") == (2015, 3)
    # Out-of-range months are not date-shaped at all.
    assert _dateish_ym("2015-32") is None
    # A real forward month bump survives the guard; backwards stays blocked.
    assert not _date_format_flip("2015-3-2", "2015-05-01")
    assert _date_format_flip("2015-05-01", "2015-3-2")


# ---------------------------------------------------------------------------
# 3. Evidence fusion: stale-authority handling
# ---------------------------------------------------------------------------


def _obs(source_type: str, version: str, identity: float = 0.8) -> CandidateObservation:
    return CandidateObservation(
        source_type=source_type,
        source_name=source_type,
        version=version,
        identity_score=identity,
    )


def test_fusion_algorithm_version_bumped() -> None:
    assert ALGORITHM_VERSION == "evidence-fusion-v1.2"


def test_fusion_consensus_overrides_stale_authority() -> None:
    result = fuse_observations(
        [
            _obs("official_json", "1.0", identity=1.0),
            _obs("catalog", "2.0"),
            _obs("store_search", "2.0"),
        ]
    )
    assert result.selected.normalized_version == "2.0"
    assert result.explanation["suppressed_newer_version"] is None


def test_fusion_single_source_newer_is_suppressed_but_recorded() -> None:
    result = fuse_observations(
        [
            _obs("official_json", "1.0", identity=1.0),
            _obs("catalog", "2.0"),
        ]
    )
    assert result.selected.normalized_version == "1.0"
    assert result.explanation["suppressed_newer_version"] == "2.0"


def test_fusion_bogus_large_version_still_suppressed() -> None:
    result = fuse_observations(
        [
            _obs("official_json", "1.0", identity=1.0),
            _obs("catalog", "9026.05.18"),
        ]
    )
    assert result.selected.normalized_version == "1.0"
    assert result.explanation["suppressed_newer_version"]


def test_fusion_echo_pair_junk_version_not_overriding() -> None:
    # Two name-search echo families agreeing on a junk version must NOT
    # override the stale authoritative source (magnitude sanity gate).
    result = fuse_observations(
        [
            _obs("official_json", "1.0", identity=1.0),
            _obs("catalog", "9026.05.18"),
            _obs("store_search", "9026.05.18"),
        ]
    )
    assert result.selected.normalized_version == "1.0"
    assert result.explanation["suppressed_newer_version"]


# ---------------------------------------------------------------------------
# 4. Review risk: suppressed-newer signal
# ---------------------------------------------------------------------------


def test_review_reports_suppressed_newer_version() -> None:
    fusion = fuse_observations(
        [
            _obs("official_json", "1.0", identity=1.0),
            _obs("catalog", "9026.05.18"),
        ]
    )
    assessment = assess_update("0.9", "1.0", fusion)
    codes = {row["code"] for row in assessment.reasons}
    assert "newer_credible_suppressed" in codes


# ---------------------------------------------------------------------------
# 5. HTML version extraction
# ---------------------------------------------------------------------------


def test_html_version_from_capture_group() -> None:
    match = regex_mod.search(r"(?i)(?:version|版本|v)\s*[:：]?\s*([0-9]+(?:[._-][0-9A-Za-z]+){1,6})", "Version: 1.2.3")
    assert version_from_match(match) == "1.2.3"


def test_html_version_carved_from_no_group_match() -> None:
    match = regex_mod.search(r"Version:\s*[0-9.]+", "Version: 1.2.3 build 4")
    assert version_from_match(match) == "1.2.3"


def test_html_version_falls_back_to_full_match_without_digits() -> None:
    match = regex_mod.search(r"最新", "最新")
    assert version_from_match(match) == "最新"


# ---------------------------------------------------------------------------
# 6. WinGet search-row right-edge validation
# ---------------------------------------------------------------------------


def test_winget_row_rejects_non_version_right_edge_without_package_id() -> None:
    # "3.5" passes the dotted fallback but is not a package id (no letter);
    # the right-edge token "免费版" is neither a version nor unknown -> reject.
    assert _parse_tokens_row(["某某输入法", "3.5", "免费版"]) is None


def test_winget_row_accepts_valid_version() -> None:
    row = _parse_tokens_row(["企业微信", "Tencent.WeCom", "5.0.9.6063"])
    assert row is not None
    assert row.package_id == "Tencent.WeCom"
    assert row.version == "5.0.9.6063"


def test_winget_row_accepts_market_spelling_with_package_id() -> None:
    row = _parse_tokens_row(["企业微信", "Tencent.WeCom", "绿色版"])
    assert row is not None and row.version == "绿色版"


# ---------------------------------------------------------------------------
# 7. Version-bump confirmation window expiry
# ---------------------------------------------------------------------------


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _detail_item(version: str) -> CollectedItem:
    return CollectedItem(
        source="tencent",
        store_item_id="34454",
        name="微信输入法",
        version_claimed=version,
        category="2",
        detail_url="https://pc.qq.com/detail/34454.html",
        raw_metadata={"detail_verified": True},
    )


async def test_bump_candidate_expires_after_window(session) -> None:
    await _upsert_item(session, _detail_item("2.1.1.8"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    await _upsert_item(session, _detail_item("2.1.1.9"), notify=True)
    await session.commit()
    await session.refresh(listing)
    held = listing.pending_version_bump
    assert held is not None

    # Age the candidate past the confirmation window.
    stale = dict(held)
    stale["first_seen_at"] = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    listing.pending_version_bump = stale
    await session.commit()

    # Re-observation after expiry: the stale candidate is dropped and the
    # upgrade re-arms as a fresh first sighting (no bogus confirmation).
    await _upsert_item(session, _detail_item("2.1.1.9"), notify=True)
    await session.commit()
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.8"
    assert listing.pending_version_bump is not None
    assert listing.pending_version_bump != stale
    version_events = list(
        (
            await session.scalars(
                select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
            )
        ).all()
    )
    assert version_events == []


# ---------------------------------------------------------------------------
# 8. Monitor scheduler duplicate-task pile-up cap
# ---------------------------------------------------------------------------


@pytest.fixture()
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s, maker
    await engine.dispose()


async def test_scheduler_does_not_pile_up_active_tasks(db_session, monkeypatch) -> None:
    from app.workers import monitor_scheduler

    session, maker = db_session
    ws = Workspace(name="t", slug="t")
    session.add(ws)
    await session.flush()
    item = SoftwareLibraryItem(workspace_id=ws.id, name="演示软件", normalized_name="演示软件")
    session.add(item)
    await session.commit()

    monkeypatch.setattr(monitor_scheduler, "SessionLocal", maker)
    # Controllable clock: the dedupe bucket rotates every poll window, so the
    # "schedulable again" pass must land in a LATER bucket than the first.
    clock = {"now": datetime.now(timezone.utc)}
    monkeypatch.setattr(monitor_scheduler, "utcnow", lambda: clock["now"])

    first = await monitor_scheduler.schedule_due_once()
    assert first == 1
    # Second pass: the item MUST be due again (the enqueue lease from pass 1
    # is long past) so the pile-up cap itself is what keeps the second pass
    # from queueing a duplicate.
    item.next_check_at = clock["now"] - timedelta(minutes=1)
    await session.commit()
    clock["now"] += timedelta(seconds=60)
    second = await monitor_scheduler.schedule_due_once()
    assert second == 0
    tasks = list((await session.scalars(select(TaskRecord))).all())
    assert len(tasks) == 1

    # Once the task reaches a terminal state (and the item is due again, in a
    # later dedupe bucket) the item is schedulable again.
    task = tasks[0]
    task.status = TaskStatus.SUCCEEDED
    task.finished_at = datetime.now(timezone.utc)
    item.next_check_at = clock["now"] - timedelta(minutes=1)
    await session.commit()
    clock["now"] += timedelta(seconds=60)
    third = await monitor_scheduler.schedule_due_once()
    assert third == 1
