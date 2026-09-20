# MonitorEvent 执行级幂等（audit 2026-09 H1 修复）：租约过期重投会让同一更新
# 被并发执行两次，旧实现各自 uuid4 主键 → 两套 MonitorEvent + 两轮通知
# （monitor_notifications 的去重键含 event.id，事件不同则全放行）。
# 现在事件主键由 uuid5(item, version, 时间窗) 派生：双执行撞主键后复用既有
# 事件，只宣布一次。离线内存 SQLite，fake resolve 不发网络请求。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.algorithms.evidence import CandidateObservation, FusionResult, fuse_observations
from app.config import Settings
from app.models import (
    Base,
    MonitorEvent,
    MonitoringCheck,
    NotificationOutbox,
    SoftwareLibraryItem,
    TaskRecord,
    Workspace,
)
from app.monitoring import monitor_event_dedupe_id, process_monitor_task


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


def make_settings(**overrides) -> Settings:
    # review_enabled=False：低风险更新直接走“自动宣布”路径（MonitorEvent 产生处）。
    return Settings(
        _env_file=None,
        review_enabled=False,
        notifications_enabled=True,
        feishu_webhook_url="https://feishu.example/hook",
        **overrides,
    )


@pytest.fixture
def monitor_settings() -> Settings:
    return make_settings()


def official_fusion(version: str) -> tuple[FusionResult, list[dict]]:
    fusion = fuse_observations(
        [
            CandidateObservation(
                source_type="official_json",
                source_name="官网更新源",
                version=version,
                identity_score=0.99,
                source_url="https://vendor.example/update.json",
            ),
            CandidateObservation(
                source_type="github_release",
                source_name="GitHub Releases",
                version=version,
                identity_score=0.95,
                source_url=f"https://github.com/vendor/app/releases/tag/v{version}",
            ),
        ]
    )
    return fusion, [{"resolver": "official_json"}]


def install_switchable_fusion(monkeypatch, holder: dict) -> None:
    async def fake_resolve(session, settings, item, *, allow_discovery=False):
        return holder["fusion"], holder.get("diagnostics") or []

    monkeypatch.setattr("app.monitoring.resolve_latest_version", fake_resolve)


async def seed_monitor_item(db_factory, *, current_version: str | None = None) -> tuple[str, str]:
    async with db_factory() as session:
        workspace = Workspace(name="演示工作区", slug="demo")
        session.add(workspace)
        await session.flush()
        item = SoftwareLibraryItem(
            workspace_id=workspace.id,
            name="演示软件",
            normalized_name="演示软件",
            current_version=current_version,
        )
        session.add(item)
        await session.flush()
        task = TaskRecord(
            task_type="library.check",
            subject="radar.task.monitor",
            dedupe_key=f"monitor:{item.id}",
            payload_json={"library_item_id": item.id, "trigger": "scheduled"},
            workspace_id=workspace.id,
        )
        session.add(task)
        await session.commit()
        return item.id, task.id


async def run_monitor(db_factory, item_id: str, task_id: str, settings: Settings) -> dict:
    async with db_factory() as session:
        task = await session.scalar(select(TaskRecord).where(TaskRecord.id == task_id))
        return await process_monitor_task(session, task, settings)


# ---------------------------------------------------------------------------
# ① 纯函数：确定性 + 区分度
# ---------------------------------------------------------------------------


def test_dedupe_id_stable_within_same_bucket(monitor_settings) -> None:
    at = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)
    first = monitor_event_dedupe_id("item-1", "2.0.0", at, monitor_settings)
    second = monitor_event_dedupe_id("item-1", "2.0.0", at + timedelta(minutes=30), monitor_settings)
    assert first == second
    assert len(first) == 36


def test_dedupe_id_varies_by_version_item_and_bucket(monitor_settings) -> None:
    at = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)
    base = monitor_event_dedupe_id("item-1", "2.0.0", at, monitor_settings)
    assert base != monitor_event_dedupe_id("item-1", "2.1.0", at, monitor_settings)
    assert base != monitor_event_dedupe_id("item-2", "2.0.0", at, monitor_settings)
    # 缩小窗口跨过 bucket 边界 → 派生新 id（不同窗口大小本身也参与 uuid5）。
    hourly = make_settings(monitor_event_dedupe_window_minutes=1)
    assert base != monitor_event_dedupe_id("item-1", "2.0.0", at, hourly)
    assert monitor_event_dedupe_id("item-1", "2.0.0", at, hourly) != monitor_event_dedupe_id(
        "item-1", "2.0.0", at + timedelta(seconds=61), hourly
    )


# ---------------------------------------------------------------------------
# ② 核心复现：双执行只宣布一次
# ---------------------------------------------------------------------------


async def test_duplicate_execution_reuses_same_event_and_outbox(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    holder = {"fusion": official_fusion("2.0.0")[0]}
    install_switchable_fusion(monkeypatch, holder)

    first = await run_monitor(db_factory, item_id, task_id, monitor_settings)
    assert first["changed"] is True
    assert first["event_id"]
    async with db_factory() as session:
        assert len((await session.scalars(select(NotificationOutbox))).all()) == 1
        assert len((await session.scalars(select(MonitorEvent))).all()) == 1

    # 等价并发执行 2 持过期视图：重投后读到的 current_version 仍是 1.0.0。
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        item.current_version = "1.0.0"
        item.normalized_version = "1.0.0"
        await session.commit()

    second = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert second["changed"] is True
    assert second["event_id"] == first["event_id"]
    async with db_factory() as session:
        events = (await session.scalars(select(MonitorEvent))).all()
        assert len(events) == 1
        assert events[0].id == first["event_id"]
        assert events[0].new_version == "2.0.0"
        # 通知 outbox 不新增行（channel_key 含 event.id，复用事件天然去重）。
        assert len((await session.scalars(select(NotificationOutbox))).all()) == 1
        # 执行级记录允许重复：两次执行各留一行 MonitoringCheck。
        checks = (await session.scalars(select(MonitoringCheck))).all()
        assert len(checks) == 2
        assert all(check.status.name == "SUCCEEDED" for check in checks)
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"


# ---------------------------------------------------------------------------
# ③ 反例防过杀：同 item 随后升到新版本仍产生新事件
# ---------------------------------------------------------------------------


async def test_next_real_update_gets_fresh_event(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    holder = {"fusion": official_fusion("2.0.0")[0]}
    install_switchable_fusion(monkeypatch, holder)

    first = await run_monitor(db_factory, item_id, task_id, monitor_settings)
    assert first["event_id"]

    holder["fusion"] = official_fusion("3.0.0")[0]
    second = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert second["event_id"]
    assert second["event_id"] != first["event_id"]
    async with db_factory() as session:
        events = (await session.scalars(select(MonitorEvent))).all()
        assert len(events) == 2
        assert {event.new_version for event in events} == {"2.0.0", "3.0.0"}
        assert len((await session.scalars(select(NotificationOutbox))).all()) == 2
