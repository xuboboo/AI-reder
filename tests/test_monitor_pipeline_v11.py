# 审核门主线 wiring 首次被验证：此前只有算法层（fuse_observations/assess_update）
# 的单测，process_monitor_task 的任务主线——MonitoringCheck/VersionObservation 落库、
# MonitorEvent 与 UpdateReviewCase 分流、通知 outbox、租约接管/释放、失败路径——
# 从未有端到端测试。本文件在内存 SQLite 中离线跑通完整管线（fake resolve，
# 不发任何网络请求），并回归 v11 修复：租约冲突 skip 路径 rollback 后必须
# refresh(task)，否则 runtime 的 complete_task 读 task.id 抛 MissingGreenlet。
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
    LibraryItemStatus,
    MonitorEvent,
    MonitoringCheck,
    NotificationOutbox,
    ReviewStatus,
    SoftwareLibraryItem,
    TaskRecord,
    TaskStatus,
    UpdateReviewCase,
    VersionObservation,
    Workspace,
)
from app.monitoring import process_monitor_task, utcnow
from app.services.runtime_monitoring import ensure_utc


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
    return Settings(
        _env_file=None,
        notifications_enabled=True,
        feishu_webhook_url="https://feishu.example/hook",
        **overrides,
    )


@pytest.fixture
def monitor_settings() -> Settings:
    return make_settings()


def official_fusion(version: str) -> tuple[FusionResult, list[dict]]:
    """双官方源一致：低风险，自动通过，无需复核。"""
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


def weak_html_fusion(version: str) -> tuple[FusionResult, list[dict]]:
    """单条弱 html 证据 identity≈0.65：risk≥45，必须进审核门。"""
    fusion = fuse_observations(
        [
            CandidateObservation(
                source_type="html",
                source_name="下载页",
                version=version,
                identity_score=0.65,
                source_url="https://example.com/download",
            )
        ]
    )
    return fusion, []


def install_fusion(monkeypatch, fusion: FusionResult, diagnostics: list[dict] | None = None) -> list[str]:
    calls: list[str] = []

    async def fake_resolve(session, settings, item, *, allow_discovery=False):
        calls.append(item.id)
        return fusion, diagnostics or []

    monkeypatch.setattr("app.monitoring.resolve_latest_version", fake_resolve)
    return calls


def install_failure(monkeypatch, exc: Exception) -> None:
    async def fake_resolve(session, settings, item, *, allow_discovery=False):
        raise exc

    monkeypatch.setattr("app.monitoring.resolve_latest_version", fake_resolve)


async def seed_monitor_item(
    db_factory,
    *,
    current_version: str | None = None,
    lease_owner: str | None = None,
    lease_expires_at: datetime | None = None,
) -> tuple[str, str]:
    async with db_factory() as session:
        workspace = Workspace(name="演示工作区", slug="demo")
        session.add(workspace)
        await session.flush()
        item = SoftwareLibraryItem(
            workspace_id=workspace.id,
            name="演示软件",
            normalized_name="演示软件",
            current_version=current_version,
            check_lease_owner=lease_owner,
            check_lease_expires_at=lease_expires_at,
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
# 1. 基线首查
# ---------------------------------------------------------------------------


async def test_baseline_first_check_applies_selected_version(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *official_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["baseline"] is True
    assert result["changed"] is False
    assert result["selected_version"] == "2.0.0"
    assert result["review_pending"] is False
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"
        checks = (await session.scalars(select(MonitoringCheck))).all()
        assert len(checks) == 1
        assert checks[0].status == TaskStatus.SUCCEEDED
        selected_rows = (
            await session.scalars(select(VersionObservation).where(VersionObservation.is_selected.is_(True)))
        ).all()
        assert len(selected_rows) == 1
        assert selected_rows[0].observed_version == "2.0.0"
        assert (await session.scalars(select(MonitorEvent))).all() == []
        assert (await session.scalars(select(UpdateReviewCase))).all() == []


# ---------------------------------------------------------------------------
# 2. 低风险更新自动通过
# ---------------------------------------------------------------------------


async def test_low_risk_update_auto_applies_and_notifies(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, *official_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["changed"] is True
    assert result["review_pending"] is False
    assert result["event_id"]
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"
        events = (await session.scalars(select(MonitorEvent))).all()
        assert len(events) == 1
        assert events[0].id == result["event_id"]
        assert events[0].old_version == "1.0.0"
        assert events[0].new_version == "2.0.0"
        outbox = (await session.scalars(select(NotificationOutbox))).all()
        assert {row.channel_key for row in outbox} == {f"monitor:{result['event_id']}:env:feishu"}
        assert (await session.scalars(select(UpdateReviewCase))).all() == []


# ---------------------------------------------------------------------------
# 3. 审核门拦截（核心）
# ---------------------------------------------------------------------------


async def test_risky_update_blocked_into_review_case(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, *weak_html_fusion("9.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["risk_score"] >= 45
    assert result["review_pending"] is True
    assert result["review_id"]
    assert result["event_id"] is None
    async with db_factory() as session:
        # 反例断言：审核门拦截后 current_version 不得被推进。
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "1.0.0"
        assert (await session.scalars(select(MonitorEvent))).all() == []
        reviews = (await session.scalars(select(UpdateReviewCase))).all()
        assert len(reviews) == 1
        review = reviews[0]
        assert review.id == result["review_id"]
        assert review.status == ReviewStatus.PENDING
        assert review.current_version == "1.0.0"
        assert review.proposed_version == "9.0.0"
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.evidence_summary["review_pending"] is True
        assert check.evidence_summary["review_id"] == result["review_id"]
        outbox = (await session.scalars(select(NotificationOutbox))).all()
        assert {row.channel_key for row in outbox} == {f"monitor:review:{review.id}:env:feishu"}
        assert outbox[0].payload_json["event_type"] == "review_pending"


# ---------------------------------------------------------------------------
# 4. 同候选复核去重
# ---------------------------------------------------------------------------


async def test_same_candidate_review_deduplicated(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, *weak_html_fusion("9.0.0"))

    first = await run_monitor(db_factory, item_id, task_id, monitor_settings)
    second = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert first["review_id"]
    assert second["review_pending"] is True
    assert second["review_id"] == first["review_id"]
    async with db_factory() as session:
        reviews = (await session.scalars(select(UpdateReviewCase))).all()
        assert len(reviews) == 1
        outbox = (await session.scalars(select(NotificationOutbox))).all()
        assert len(outbox) == 1


# ---------------------------------------------------------------------------
# 5. review_enabled=False 直接推进
# ---------------------------------------------------------------------------


async def test_review_disabled_applies_weak_update_directly(db_factory, monkeypatch) -> None:
    settings = make_settings(review_enabled=False)
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, *weak_html_fusion("9.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, settings)

    assert result["review_pending"] is False
    assert result["review_id"] is None
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "9.0.0"
        assert (await session.scalars(select(UpdateReviewCase))).all() == []
        events = (await session.scalars(select(MonitorEvent))).all()
        assert len(events) == 1
        assert events[0].new_version == "9.0.0"


# ---------------------------------------------------------------------------
# 6. 租约冲突跳过 / 过期接管
# ---------------------------------------------------------------------------


async def test_active_lease_conflict_skips_and_keeps_task_usable(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(
        db_factory,
        current_version="1.0.0",
        lease_owner="worker-other",
        lease_expires_at=utcnow() + timedelta(minutes=10),
    )
    install_fusion(monkeypatch, *official_fusion("2.0.0"))

    async with db_factory() as session:
        task = await session.scalar(select(TaskRecord).where(TaskRecord.id == task_id))
        result = await process_monitor_task(session, task, monitor_settings)
        # v11 回归：rollback 使 task 过期后必须已 refresh，runtime 的
        # complete_task（读 task.id）才能继续，否则任务空转至 FAILED。
        assert task.id == task_id

    assert result["skipped"] is True
    assert result["reason"] == "another_check_is_running"
    assert result["item_id"] == item_id
    assert result["lease_expires_at"]
    async with db_factory() as session:
        assert (await session.scalars(select(MonitoringCheck))).all() == []
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "1.0.0"
        assert item.check_lease_owner == "worker-other"


async def test_expired_lease_is_taken_over(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(
        db_factory,
        current_version="1.0.0",
        lease_owner="worker-stale",
        lease_expires_at=utcnow() - timedelta(minutes=10),
    )
    install_fusion(monkeypatch, *official_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result.get("skipped") is not True
    assert result["selected_version"] == "2.0.0"
    async with db_factory() as session:
        checks = (await session.scalars(select(MonitoringCheck))).all()
        assert len(checks) == 1
        assert checks[0].status == TaskStatus.SUCCEEDED
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"


# ---------------------------------------------------------------------------
# 7. 失败路径
# ---------------------------------------------------------------------------


async def test_resolver_failure_marks_item_error_and_reraises(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_failure(monkeypatch, RuntimeError("网络不可达"))

    with pytest.raises(RuntimeError, match="网络不可达"):
        await run_monitor(db_factory, item_id, task_id, monitor_settings)

    async with db_factory() as session:
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.status == TaskStatus.FAILED
        assert "网络不可达" in check.error
        assert check.finished_at is not None
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.status == LibraryItemStatus.ERROR
        assert item.consecutive_failures == 1
        assert "网络不可达" in item.last_error
        assert ensure_utc(item.next_check_at) > utcnow()


async def test_empty_fusion_reports_missing_evidence_error(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, fuse_observations([]), [])

    with pytest.raises(RuntimeError, match="未找到可验证的版本证据"):
        await run_monitor(db_factory, item_id, task_id, monitor_settings)

    async with db_factory() as session:
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.status == TaskStatus.FAILED
        assert "未找到可验证的版本证据" in check.error
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.status == LibraryItemStatus.ERROR


# ---------------------------------------------------------------------------
# 8. 成功后租约释放
# ---------------------------------------------------------------------------


async def test_success_releases_check_lease(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory, current_version="1.0.0")
    install_fusion(monkeypatch, *official_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["changed"] is True
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.check_lease_owner is None
        assert item.check_lease_expires_at is None
        assert item.status == LibraryItemStatus.ACTIVE
        assert item.consecutive_failures == 0
        assert item.last_error is None
        assert ensure_utc(item.next_check_at) > utcnow()
