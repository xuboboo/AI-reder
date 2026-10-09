"""D4 审计整改回归：item 级错误 ≠ 整轮失败（v12）。

背景（2026-10-09 审计 D4）：旧逻辑 error_count>0 即 FAILED → 记源健康
失败（进熔断）→ baseline 闭合受阻 → 调度退避翻倍。实测 6~9 轮/天
（配置 120min 应为 ~12 轮）即此级联所致。

整改后语义（本文件钉死）：
① 少量 item 错误（≤ max(10, 1%·total)）→ SUCCEEDED，源健康记成功
   （metadata 带 item_errors），baseline 正常闭合；
② item 错误超阈值 → PARTIAL（不再 FAILED），源健康记失败，baseline
   仍按"走查完整即覆盖完整"闭合；
③ 退避解耦（scheduler 侧，:328/:437）按 result.status 判定——逻辑内联
   于调度闭包，由代码评审 + 冒烟覆盖，此处不打桩。

手法仿 test_tencent_run_collector_smoke：fake collector + monkeypatch
_upsert_item 定向抛错，离线内存库，绝不触网。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem
from app.models import (
    Base,
    CrawlStatus,
    SoftwareEntity,
    SourceHealthStatus,
    SourceState,
)
from app.services import collector_runner as runner
from app.services.normalization import normalize_name, stable_fingerprint


@pytest.fixture()
async def db_factory():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


def _stored(source, body, suffix):
    class Stored:
        pass

    stored = Stored()
    stored.sha256 = hashlib.sha256(body).hexdigest()
    stored.path = f"/tmp/{source}/v12.gz"
    return stored


def _make_collector(items: list[str], broken: set[str]):
    """产出 sid 列表对应的 item；broken 中的 sid 在 upsert 时抛错。"""

    class _FakeCollector:
        source = "tencent"

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def collect_iter(self):
            for sid in items:
                yield CollectedItem(
                    source="tencent",
                    store_item_id=sid,
                    name=f"状态测试{sid}",
                    version_claimed="1.0.0",
                    category="1",
                    detail_url=f"https://pc.qq.com/detail/1/detail_{sid}.html",
                    raw_metadata={"luban": True, "tencent_list_version": "1.0.0"},
                    evidence_url="https://luban.m.qq.com/api/public/softReportApi/getSoftList",
                    evidence_body=b'{"list":[]}',
                    evidence_status=200,
                    evidence_content_type="application/json",
                )

    return _FakeCollector


async def _seed_source(db_factory) -> None:
    async with db_factory() as session:
        session.add(
            SourceState(
                source="tencent",
                health_status=SourceHealthStatus.HEALTHY,
                base_rpm_limit=60.0,
                current_rpm_limit=60.0,
                base_concurrency=2,
                current_concurrency=2,
            )
        )
        await session.commit()


async def _run_with(db_factory, monkeypatch, items: list[str], broken: set[str]):
    real_upsert = runner._upsert_item

    async def fake_upsert(session, item, **kwargs):
        if item.store_item_id in broken:
            raise RuntimeError(f"injected failure {item.store_item_id}")
        return await real_upsert(session, item, **kwargs)

    monkeypatch.setattr(runner, "store_snapshot", lambda source, body, suffix: _stored(source, body, suffix))
    monkeypatch.setattr(runner, "SessionLocal", db_factory)
    monkeypatch.setitem(runner.COLLECTOR_TYPES, "tencent", _make_collector(items, broken))
    monkeypatch.setattr(runner, "_upsert_item", fake_upsert)
    await _seed_source(db_factory)
    return await runner.run_collector("tencent")


@pytest.mark.asyncio
async def test_few_item_errors_still_succeed_and_close_baseline(db_factory, monkeypatch):
    """① 2/4 条 item 失败（≤cap）→ SUCCEEDED + baseline 闭合 + 健康记成功。"""
    run = await _run_with(db_factory, monkeypatch, ["a1", "a2", "b1", "b2"], {"b1", "b2"})

    assert run.error_count == 2
    assert run.status is CrawlStatus.SUCCEEDED
    # fetched_count 只累计成功 upsert（每条坏 item 的 rollback 会把计数
    # 回退到上次提交值——既有语义，非 D4 引入）。
    assert run.fetched_count == 2
    async with db_factory() as session:
        state = await session.scalar(select(SourceState).where(SourceState.source == "tencent"))
        assert state.baseline_completed_at is not None  # 覆盖完整即闭合
        assert state.last_failure_at is None  # 少量错误不进熔断
        assert state.last_success_at is not None


@pytest.mark.asyncio
async def test_excessive_item_errors_partial_but_baseline_closes(db_factory, monkeypatch):
    """② 12/12 条 item 失败（>cap=10）→ PARTIAL（不再 FAILED），
    源健康记失败，baseline 仍闭合（走查完整=覆盖完整）。"""
    items = [f"s{i:02d}" for i in range(12)]
    run = await _run_with(db_factory, monkeypatch, items, set(items))

    assert run.error_count == 12
    assert run.status is CrawlStatus.PARTIAL  # 旧逻辑是 FAILED
    assert "over cap" in (run.message or "")
    async with db_factory() as session:
        state = await session.scalar(select(SourceState).where(SourceState.source == "tencent"))
        assert state.baseline_completed_at is not None  # 覆盖完整即闭合
        assert state.last_failure_at is not None  # 超阈才记失败


@pytest.mark.asyncio
async def test_zero_errors_succeeds(db_factory, monkeypatch):
    """③ 全部成功 → SUCCEEDED（回归锚：正常路径不受整改影响）。"""
    run = await _run_with(db_factory, monkeypatch, ["z1", "z2"], set())

    assert run.status is CrawlStatus.SUCCEEDED
    assert run.error_count == 0
    async with db_factory() as session:
        state = await session.scalar(select(SourceState).where(SourceState.source == "tencent"))
        assert state.baseline_completed_at is not None
        assert state.last_failure_at is None
