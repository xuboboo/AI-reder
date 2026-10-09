# Regression tests for the v11 runner stopgaps:
#   1. a poisoned item must not abort the whole round (rollback expires the
#      ORM run; the error branch re-fetches it and commits the counter)
#   2. _reap_producer must drain the full queue so the parked producer (and
#      the collector's httpx client) can actually finish
#   3. cancelling a mid-stream run_collector leaves no leaked producer task
#   4. a clean round still lands as SUCCEEDED
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem
from app.config import Settings
from app.models import Base, CrawlRun, CrawlStatus, StoreListing
from app.services import collector_runner
from app.services.collector_runner import UpsertOutcome, _reap_producer, run_collector

# Unknown source: the health gate allows it and no confirm_client is built.
SOURCE = "v11stream"
# Must mirror the streaming queue capacity in run_collector.
QUEUE_CAP = 384
BAD_ID = "bad-item"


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


def _item(item_id: str) -> CollectedItem:
    return CollectedItem(
        source=SOURCE,
        store_item_id=item_id,
        name=f"软件 {item_id}",
        version_claimed="1.0",
    )


def _listing_row(item: CollectedItem) -> StoreListing:
    return StoreListing(
        source=item.source,
        store_item_id=item.store_item_id,
        name=item.name,
        normalized_name=item.name,
        content_fingerprint=f"fp:{item.store_item_id}",
    )


def _make_collector_type(items=(), *, infinite: bool = False):
    """Fresh collector class per test; `.instances` exposes what was built.

    run_collector instantiates it with keyword-only policy kwargs and uses it
    as an async context manager, then streams `collect_iter()` if present.
    """
    created: list = []

    class _Type:
        instances = created

        def __init__(self, **kwargs):
            self._items = list(items)
            self._infinite = infinite
            self.produced = 0
            self.closed = False
            created.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            self.closed = True
            return False

        async def collect_iter(self):
            for item in self._items:
                self.produced += 1
                yield item
            n = 0
            while self._infinite:
                self.produced += 1
                yield _item(f"stream-{n}")
                n += 1

    return _Type


# ---------------------------------------------------------------------------
# 1. Poisoned item: the round survives and the error counter persists
# ---------------------------------------------------------------------------


async def test_bad_item_keeps_round_alive_and_persists_error_count(wire_runner, db_factory) -> None:
    collector_type = _make_collector_type([_item("good-1"), _item(BAD_ID), _item("good-2")])

    async def fake_upsert(session, item, **kwargs):
        if item.store_item_id == BAD_ID:
            raise RuntimeError("poisoned item")
        session.add(_listing_row(item))
        return UpsertOutcome(status="new", notification_count=0)

    wire_runner(collector_type, fake_upsert)

    run = await run_collector(SOURCE)

    # 审计 D4：1/3 条 item 失败（远低于 max(10, 1%) 阈值）→ 整轮 SUCCEEDED
    #（旧语义是 FAILED 并触发源健康失败 + 调度退避翻倍）。本轮恰逢 baseline
    # 首次闭合，message 取 baseline 分支；error_count 的持久化断言在下方。
    assert run.status == CrawlStatus.SUCCEEDED
    assert run.fetched_count == 3  # the round streamed past the bad item
    # Fresh session: the compensating commit after rollback made error_count
    # durable. Without it a last-item failure died with the session and the
    # wrap-up mis-judged the FAILED run as SUCCEEDED.
    async with db_factory() as check:
        persisted = await check.get(CrawlRun, run.id)
        assert persisted is not None
        assert persisted.error_count == 1
        ids = set(
            (
                await check.scalars(
                    select(StoreListing.store_item_id).where(StoreListing.source == SOURCE)
                )
            ).all()
        )
        assert ids == {"good-1", "good-2"}


# ---------------------------------------------------------------------------
# 2. _reap_producer: drain the full queue so the parked producer can finish
# ---------------------------------------------------------------------------


class _ClosedTrackingCollector:
    def __init__(self) -> None:
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True
        return False


async def test_reap_producer_drains_parked_sentinel_and_finishes() -> None:
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    collector = _ClosedTrackingCollector()

    async def producer():
        try:
            async with collector:
                await queue.put("first")   # fills the single slot
                await queue.put("second")  # parks: queue full (cancelled here)
        finally:
            # Sentinel parks too — the cancel was already consumed by the
            # first park, so only draining the queue can free this put.
            await queue.put(None)

    task = asyncio.create_task(producer())
    for _ in range(200):
        if queue.qsize() == 1 and not task.done():
            break
        await asyncio.sleep(0.01)
    assert queue.qsize() == 1
    assert not task.done()  # producer parked on the full-queue put

    await asyncio.wait_for(_reap_producer(task, queue), timeout=5)

    assert task.done()
    assert collector.closed


# ---------------------------------------------------------------------------
# 3. Cancelling a mid-stream run must not leak the producer task
# ---------------------------------------------------------------------------


async def test_cancelled_run_reaps_parked_producer_and_closes_collector(wire_runner) -> None:
    collector_type = _make_collector_type(infinite=True)
    consumed = 0

    async def fake_upsert(session, item, **kwargs):
        nonlocal consumed
        consumed += 1
        await asyncio.sleep(0.002)  # slower than the producer → queue fills up
        return UpsertOutcome(status="new", notification_count=0)

    wire_runner(collector_type, fake_upsert)

    task = asyncio.create_task(run_collector(SOURCE))
    # produced - consumed == capacity means the queue is full and the producer
    # is parked on queue.put — exactly the state the reaper has to survive.
    for _ in range(2000):
        if collector_type.instances and collector_type.instances[0].produced - consumed >= QUEUE_CAP:
            break
        await asyncio.sleep(0.01)
    (collector,) = collector_type.instances
    assert collector.produced - consumed >= QUEUE_CAP

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert collector.closed
    leftovers = [
        t for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and not t.done()
    ]
    assert leftovers == []


# ---------------------------------------------------------------------------
# 4. Counter-example: a clean round still succeeds
# ---------------------------------------------------------------------------


async def test_clean_round_succeeds(wire_runner, db_factory) -> None:
    collector_type = _make_collector_type([_item("a"), _item("b")])

    async def fake_upsert(session, item, **kwargs):
        session.add(_listing_row(item))
        return UpsertOutcome(status="new", notification_count=0)

    wire_runner(collector_type, fake_upsert)

    run = await run_collector(SOURCE)

    assert run.status == CrawlStatus.SUCCEEDED
    assert run.fetched_count == 2
    assert run.error_count == 0
    async with db_factory() as check:
        ids = set(
            (
                await check.scalars(
                    select(StoreListing.store_item_id).where(StoreListing.source == SOURCE)
                )
            ).all()
        )
        assert ids == {"a", "b"}
