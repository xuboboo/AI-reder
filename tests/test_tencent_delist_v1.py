# 腾讯 walk-miss 下架扫描回归（v12，审计 D5）。
#
# 钉死语义（全部对齐 lenovo 骨架）：
# ① 首轮缺席 + 判死 → 仅计数（未达阈值不下架）；
# ② 计数达阈值 + 判死 → dry_run 下只记日志（行不被动）；
# ③ dry_run=False → is_active=False + STORE_DISAPPEARED 事件；
# ④ 判活 → 计数清零 + 7 天豁免戳；
# ⑤ 预算耗尽 → 顺延下轮（budget_exhausted 计数）；
# ⑥ 死链行（tencent_dead_detail 且无 URL）不进候选。
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import SourceHTTPError
from app.models import (
    Base,
    DiscoveryEvent,
    EventType,
    StoreListing,
)
from app.services import collector_runner
from app.services.collector_runner import _scan_tencent_walk_misses

NOW = datetime.now(timezone.utc)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


class _FakeTencentCollector:
    """fetch 按 url 里的 sid 返回预置响应；未预置默认判活页。"""

    def __init__(self, responses: dict[str, object] | None = None, **kwargs):
        self.responses = responses or {}
        self.calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def fetch(self, url: str):
        self.calls.append(url)
        sid = url.rsplit("_", 1)[-1].split(".")[0]
        spec = self.responses.get(sid, "alive")
        if isinstance(spec, SourceHTTPError):
            raise spec
        if spec == "dead":
            return SimpleNamespace(status_code=200, text="<html><title>404</title></html>")
        if spec == "blocked":
            raise SourceHTTPError("challenge page", kind="blocked")
        return SimpleNamespace(status_code=200, text="<html>正常软件页</html>")


@pytest.fixture()
def wire(session, monkeypatch):
    def _wire(responses: dict[str, object], **settings_kwargs):
        collector_type = _FakeTencentCollector
        collector_type._responses = responses
        monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": collector_type})
        for key, value in settings_kwargs.items():
            monkeypatch.setattr(collector_runner.settings, key, value)
        return collector_runner.settings

    return _wire


# 让 fake collector 在被 scan 以 settings= 实例化时带上响应表
def _patch_instantiation(monkeypatch, responses):
    original_init = _FakeTencentCollector.__init__

    def patched_init(self, responses_override=None, **kwargs):
        original_init(self, responses)

    monkeypatch.setattr(_FakeTencentCollector, "__init__", patched_init)


async def _seed(session, sid: str, *, misses: int = 0, dead_link: bool = False, age_days: int = 30) -> StoreListing:
    meta: dict = {"luban": True}
    if misses:
        meta["walk_miss_count"] = misses
        meta["walk_last_miss_at"] = NOW.isoformat()
    listing = StoreListing(
        source="tencent",
        store_item_id=sid,
        name=f"下架测试{sid}",
        normalized_name=f"下架测试{sid}",
        content_fingerprint=f"fp-{sid}",
        version_claimed="1.0.0",
        detail_url=None if dead_link else f"https://pc.qq.com/detail/{int(sid) % 20}/detail_{sid}.html",
        first_seen_at=NOW - timedelta(days=age_days),
        last_seen_at=NOW - timedelta(days=1),
        raw_metadata=meta,
    )
    if dead_link:
        listing.raw_metadata["tencent_dead_detail"] = NOW.isoformat()
    session.add(listing)
    await session.flush()
    return listing


async def _scan(session, monkeypatch, responses, **kwargs):
    _patch_instantiation(monkeypatch, responses)
    settings = collector_runner.settings
    return await _scan_tencent_walk_misses(
        session,
        known_ids=kwargs["known_ids"],
        seen_ids=kwargs.get("seen_ids", set()),
        excluded_ids=kwargs.get("excluded_ids", set()),
        notify=kwargs.get("notify", True),
        settings=settings,
    )


async def test_first_absence_counts_once_never_delists(session, monkeypatch):
    wire = None  # noqa: F841
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({"60001": "dead"})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_dry_run", True)
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    listing = await _seed(session, "60001")

    stats = await _scan(session, monkeypatch, {"60001": "dead"}, known_ids={"60001"})

    assert stats["incremented"] == 1
    assert stats["delisted"] == 0
    await session.refresh(listing)
    assert listing.is_active is True
    assert listing.raw_metadata.get("walk_miss_count") == 1


def _make_type(responses: dict[str, object]):
    class _BoundFakeCollector:
        def __init__(self, *args, **kwargs):
            self._responses = responses
            self.calls: list[str] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def fetch(self, url: str):
            self.calls.append(url)
            sid = url.rsplit("_", 1)[-1].split(".")[0]
            spec = responses.get(sid, "alive")
            if isinstance(spec, SourceHTTPError):
                raise spec
            if spec == "dead":
                return SimpleNamespace(status_code=200, text="<html><title>404</title></html>")
            if spec == "blocked":
                raise SourceHTTPError("challenge page", kind="blocked")
            return SimpleNamespace(status_code=200, text="<html>正常软件页</html>")

    return _BoundFakeCollector


async def test_threshold_reached_dry_run_logs_only(session, monkeypatch):
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({"60002": "dead"})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_dry_run", True)
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    listing = await _seed(session, "60002", misses=2)

    stats = await _scan(session, monkeypatch, {"60002": "dead"}, known_ids={"60002"})

    assert stats["confirmed_dead"] == 1
    assert stats["delisted"] == 0
    await session.refresh(listing)
    assert listing.is_active is True


async def test_threshold_reached_real_run_deactivates_with_event(session, monkeypatch):
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({"60003": "dead"})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_dry_run", False)
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    listing = await _seed(session, "60003", misses=2)

    stats = await _scan(session, monkeypatch, {"60003": "dead"}, known_ids={"60003"}, notify=True)

    assert stats["delisted"] == 1
    await session.refresh(listing)
    assert listing.is_active is False
    event = await session.scalar(
        select(DiscoveryEvent).where(DiscoveryEvent.listing_id == listing.id)
    )
    assert event is not None
    assert event.event_type is EventType.STORE_DISAPPEARED


async def test_alive_verdict_resets_counter(session, monkeypatch):
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({"60004": "alive"})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_dry_run", False)
    listing = await _seed(session, "60004", misses=2)

    stats = await _scan(session, monkeypatch, {"60004": "alive"}, known_ids={"60004"})

    assert stats["reset"] == 1
    await session.refresh(listing)
    assert listing.is_active is True
    assert "walk_miss_count" not in listing.raw_metadata
    assert "walk_miss_alive_at" in listing.raw_metadata


async def test_probe_budget_defers_extra_rows(session, monkeypatch):
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({"60005": "dead"})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_probe_budget", 1)
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    await _seed(session, "60005")
    await _seed(session, "60006")
    await _seed(session, "60007")

    stats = await _scan_tencent_walk_misses(
        session,
        known_ids={"60005", "60006", "60007"},
        seen_ids=set(),
        excluded_ids=set(),
        notify=True,
        settings=collector_runner.settings,
    )

    assert stats["detail_checks"] == 1
    assert stats["budget_exhausted"] == 2
    assert stats["incremented"] == 1  # 60005 判死计 1；60006/60007 顺延下轮


async def test_dead_link_rows_never_enter_candidates(session, monkeypatch):
    monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {"tencent": _make_type({})})
    monkeypatch.setattr(collector_runner.settings, "tencent_delist_miss_runs", 3)
    listing = await _seed(session, "60008", dead_link=True)

    stats = await _scan(session, monkeypatch, {}, known_ids={"60008"})

    assert stats["missing"] == 1
    assert stats["detail_checks"] == 0
    assert stats["incremented"] == 0
    await session.refresh(listing)
    assert listing.raw_metadata.get("walk_miss_count") is None
