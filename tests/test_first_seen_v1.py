# Deferred STORE_FIRST_SEEN regression: a listing first observed on a coarse
# list page (no detail proof) is created silently (soft-404 guard) and must be
# announced exactly once — on the first pass that observes a detail-verified
# payload. Before the fix this pass took the fingerprint-equal early return
# and the announcement was lost forever (qihoo360: 321 rows added 8/29, 319
# detail-verified, zero STORE_FIRST_SEEN emitted).
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, SourceState, StoreListing
from app.services.collector_runner import _upsert_item


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _coarse(version: str) -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="演示软件",
        version_claimed=version,
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
    )


def _verified(version: str) -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="演示软件",
        version_claimed=version,
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
        raw_metadata={"detail_verified": True},
    )


async def _first_seen_count(session, listing) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(DiscoveryEvent)
                .where(
                    DiscoveryEvent.listing_id == listing.id,
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                )
            )
        ).scalar()
        or 0
    )


async def _seed_baseline(session, source: str) -> None:
    """Catalog baseline: the initial full walk completed BEFORE this test's
    rows appear (rows inside that walk are known products, not new software).
    10 days clears the 48h init-tail window (ece8639): a 1-day-old baseline
    made every test row look like bulk-import tail and silenced announcements."""
    session.add(SourceState(source=source, baseline_completed_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc) - __import__("datetime").timedelta(days=10)))
    await session.flush()


async def test_coarse_first_then_verified_announces_once(session) -> None:
    await _seed_baseline(session, "qihoo360")
    outcome = await _upsert_item(session, _coarse("1.106.3"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None
    assert outcome.status == "new"
    assert listing.detail_verified_at is None
    assert await _first_seen_count(session, listing) == 0

    # Verified detail pass with an unchanged fingerprint: before the fix this
    # returned "unchanged" and the deferred announcement never happened.
    outcome = await _upsert_item(session, _verified("1.106.3"), notify=True)
    assert outcome.status == "new"
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing.detail_verified_at is not None
    assert await _first_seen_count(session, listing) == 1
    event = await session.scalar(select(DiscoveryEvent))
    assert event.event_type is EventType.STORE_FIRST_SEEN
    assert event.new_version == "1.106.3"

    # Repeated verified observation must not duplicate the announcement.
    await _upsert_item(session, _verified("1.106.3"), notify=True)
    assert await _first_seen_count(session, listing) == 1


async def test_legacy_row_first_verified_does_not_announce(session, monkeypatch) -> None:
    """Catalog-backfill rows (first seen inside the initial full walk, i.e.
    before baseline_completed_at) are not 'new software': the first
    verification sweep must not flood the feed by re-discovering the legacy
    catalog (56k rows all carry first_seen_at on the rebuild day).

    审计 D6 后双口径：开关 OFF（本测试，防洪泛语义不变）→ 永久静默；
    开关 ON（见 test_legacy_row_deferred_announces_when_switch_on）→ 打
    window_deferred 并在墙钟过窗后补播一次。生产 .env 已置 ON，存量已
    全部标记 announced（实测无标记行仅 9 条），不会回灌。"""
    from datetime import datetime, timedelta, timezone
    from app.services import collector_runner as runner_mod

    # 生产镜像真实配置（.env 已置 ON）；本测试显式压回 OFF 钉住防洪泛旧语义。
    monkeypatch.setattr(runner_mod.settings, "first_seen_window_deferred", False)
    baseline = datetime.now(timezone.utc) - timedelta(days=30)
    session.add(SourceState(source="qihoo360", baseline_completed_at=baseline))
    await session.flush()

    outcome = await _upsert_item(session, _coarse("1.0.0.1"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None
    # The row appeared inside the initial walk (before the walk completed,
    # when baseline_completed_at was recorded).
    listing.first_seen_at = baseline - timedelta(seconds=30)
    await session.flush()

    outcome = await _upsert_item(session, _verified("1.0.0.1"), notify=True)
    assert outcome.status == "unchanged"
    assert await _first_seen_count(session, listing) == 0
    assert listing.raw_metadata.get("first_seen_announced") is True

    # A later pass must not reconsider it either.
    await _upsert_item(session, _verified("1.0.0.1"), notify=True)
    assert await _first_seen_count(session, listing) == 0


async def test_legacy_row_deferred_announces_when_switch_on(session, monkeypatch) -> None:
    """审计 D6/D16：开关 ON 时 legacy 行打 window_deferred，墙钟已过窗
    （baseline 30 天前）→ 首次 verified pass 即补播一次（去重/洪泛帽仍生效）。"""
    from datetime import datetime, timedelta, timezone
    from app.services import collector_runner as runner_mod

    monkeypatch.setattr(runner_mod.settings, "first_seen_window_deferred", True)
    baseline = datetime.now(timezone.utc) - timedelta(days=30)
    session.add(SourceState(source="qihoo360", baseline_completed_at=baseline))
    await session.flush()

    outcome = await _upsert_item(session, _coarse("1.0.0.2"), notify=False)
    listing = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "2000001234")
    )
    listing.first_seen_at = baseline - timedelta(seconds=30)
    await session.flush()

    # 第一拍：打 window_deferred 标（两段式语义——标在第一拍，播在第二拍）
    outcome = await _upsert_item(session, _verified("1.0.0.2"), notify=True)
    assert outcome.status == "unchanged"
    assert listing.raw_metadata.get("first_seen_window_deferred") is True
    assert await _first_seen_count(session, listing) == 0

    # 第二拍：墙钟已过窗 → 补播一次
    outcome = await _upsert_item(session, _verified("1.0.0.2"), notify=True)
    assert outcome.status == "new"
    assert await _first_seen_count(session, listing) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True


async def test_without_baseline_nothing_announces(session) -> None:
    """No baseline yet (catalog still backfilling): no row is established as
    known, so the deferred path stays silent rather than guessing."""
    outcome = await _upsert_item(session, _coarse("3.2.1.0"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None

    outcome = await _upsert_item(session, _verified("3.2.1.0"), notify=True)
    assert outcome.status == "unchanged"
    assert await _first_seen_count(session, listing) == 0


async def test_new_row_with_detail_verified_announces_on_create(session) -> None:
    """The direct-verified path (first sighting with detail proof) still
    announces once and is not re-announced by the deferred path."""
    outcome = await _upsert_item(session, _verified("2.0.0.1"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert outcome.status == "new"
    assert await _first_seen_count(session, listing) == 1

    await _upsert_item(session, _verified("2.0.0.1"), notify=True)
    assert await _first_seen_count(session, listing) == 1


async def test_control_keys_survive_metadata_overwrite(session) -> None:
    """P4 regression: every changed-field pass replaces raw_metadata with the
    collector payload; the runner-owned first_seen_announced flag must be
    carried over, not silently wiped (the DB event check is only the
    backstop - a wiped flag forces a baseline re-query on every rotation)."""
    await _seed_baseline(session, "qihoo360")
    await _upsert_item(session, _coarse("1.0.0.1"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    await _upsert_item(session, _verified("1.0.0.1"), notify=True)
    assert await _first_seen_count(session, listing) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True

    # A changed pass (description added) takes the full-overwrite branch.
    changed = _verified("1.0.0.1")
    changed.description = "新描述"
    await _upsert_item(session, changed, notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert listing.raw_metadata.get("first_seen_baseline") is not None
    assert await _first_seen_count(session, listing) == 1


async def test_baseline_reset_does_not_swallow_pending_first_seen(session) -> None:
    """P3 regression: the row was created AFTER the standing baseline
    (anchor pinned at creation) but had no detail proof yet. When ops resets
    the baseline in the meantime, the deferred pass must announce against
    the CREATION anchor, not the fresh (later) baseline - otherwise the
    genuinely new row is retroactively reclassified as initialization tail
    and silenced forever."""
    from datetime import datetime, timedelta, timezone

    await _seed_baseline(session, "qihoo360")
    await _upsert_item(session, _coarse("9.1.0.0"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None
    assert await _first_seen_count(session, listing) == 0

    # Operator resets the baseline and a new walk closes it "now".
    state = await session.scalar(select(SourceState).where(SourceState.source == "qihoo360"))
    state.baseline_completed_at = datetime.now(timezone.utc)
    await session.flush()

    await _upsert_item(session, _verified("9.1.0.0"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert await _first_seen_count(session, listing) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True


async def test_flood_cap_holds_announcement_and_retries(session, monkeypatch) -> None:
    """P2 regression: when the rolling-window STORE_FIRST_SEEN budget is
    exhausted the new row still enters the catalog, but the announcement goes
    on hold (NOT silenced): a later detail-verified pass retries and announces
    once the budget frees up.

    v11 语义收紧：hold 行必须有 detail 证据才补发（轮转保证 detail poll 会
    到达），纯列表页证据不再补发——与 soft-404 门同一个证据标准，补发绝不
    低于首次创建的要求。"""
    from app.services import collector_runner

    await _seed_baseline(session, "qihoo360")
    monkeypatch.setattr(collector_runner.settings, "first_seen_announce_window_cap", 1)
    monkeypatch.setattr(collector_runner.settings, "first_seen_announce_window_minutes", 360)

    first = _verified("3.0.0.1")
    first.store_item_id = "7000000001"
    outcome = await _upsert_item(session, first, notify=True)
    assert outcome.status == "new"

    second = _verified("3.0.0.2")
    second.store_item_id = "7000000002"
    # 审计 D2：同名产品会被跨 sid 去重先行拦截——洪泛帽测试需独立产品名。
    second.name = "演示软件二"
    outcome = await _upsert_item(session, second, notify=True)
    assert outcome.status == "new"
    held = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "7000000002")
    )
    assert held is not None
    assert held.raw_metadata.get("first_seen_hold") is True
    assert held.raw_metadata.get("first_seen_announced") is not True
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(DiscoveryEvent).where(
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN
                )
            )
        ).scalar()
        or 0
    )
    assert total == 1

    # Budget frees (window raises above the burst), but v11: a plain coarse
    # pass (no detail proof) must NOT complete the held announcement any
    # more — the row stays on hold, silently unchanged.
    monkeypatch.setattr(collector_runner.settings, "first_seen_announce_window_cap", 5)
    coarse_retry = _coarse("3.0.0.2")
    coarse_retry.store_item_id = "7000000002"
    coarse_retry.name = "演示软件二"  # 与种子行同名，保持指纹一致
    outcome = await _upsert_item(session, coarse_retry, notify=True)
    assert outcome.status == "unchanged"
    held = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "7000000002")
    )
    assert held.raw_metadata.get("first_seen_hold") is True
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(DiscoveryEvent).where(
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN
                )
            )
        ).scalar()
        or 0
    )
    assert total == 1

    # The next detail-verified pass brings the evidence the hold was waiting
    # for and announces exactly once.
    retry = _verified("3.0.0.2")
    retry.store_item_id = "7000000002"
    retry.name = "演示软件二"  # 与种子行同名
    outcome = await _upsert_item(session, retry, notify=True)
    assert outcome.status == "new"
    held = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "7000000002")
    )
    assert held.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_hold" not in held.raw_metadata
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(DiscoveryEvent).where(
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN
                )
            )
        ).scalar()
        or 0
    )
    assert total == 2
