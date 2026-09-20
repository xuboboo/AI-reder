# 基线审核门（audit 2026-09 H1 修复）首次端到端验证：首次基线没有旧版本可比，
# changed 恒 False，旧实现直接落库 current_version 完全绕过审核门——错误身份
# 匹配可静默污染基线。现在弱证据基线（confidence/identity 任一低于审核阈值）
# 一律不落库：review_enabled=True 建 PENDING case，False 则保持无基线等下次重试，
# 批准后版本才落库。离线内存 SQLite，fake resolve 返回真实 fuse_observations 结果。
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.algorithms.evidence import CandidateObservation, FusionResult, fuse_observations
from app.config import Settings
from app.models import (
    AuditLog,
    Base,
    LibraryItemStatus,
    MonitorEvent,
    MonitoringCheck,
    ReviewStatus,
    SoftwareLibraryItem,
    TaskRecord,
    UpdateReviewCase,
    User,
    UserRole,
    VersionObservation,
    Workspace,
)
from app.monitoring import process_monitor_task
from app.quality_api import ReviewDecisionIn, approve_review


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
    return Settings(_env_file=None, notifications_enabled=True, **overrides)


@pytest.fixture
def monitor_settings() -> Settings:
    return make_settings()


def strong_official_fusion(version: str) -> tuple[FusionResult, list[dict]]:
    """单条强官方证据（identity 0.9）：confidence≥0.72 且 identity≥0.68，
    通过基线门槛，直接落库。"""
    fusion = fuse_observations(
        [
            CandidateObservation(
                source_type="official_json",
                source_name="官网更新源",
                version=version,
                identity_score=0.9,
                source_url="https://vendor.example/update.json",
            )
        ]
    )
    return fusion, [{"resolver": "official_json"}]


def weak_html_fusion(version: str) -> tuple[FusionResult, list[dict]]:
    """单条弱 html 证据 identity 0.6：confidence<0.72 且 identity<0.68，
    触发基线门槛。"""
    fusion = fuse_observations(
        [
            CandidateObservation(
                source_type="html",
                source_name="下载页",
                version=version,
                identity_score=0.6,
                source_url="https://example.com/download",
            )
        ]
    )
    return fusion, []


def install_fusion(monkeypatch, fusion: FusionResult, diagnostics: list[dict] | None = None) -> None:
    async def fake_resolve(session, settings, item, *, allow_discovery=False):
        return fusion, diagnostics or []

    monkeypatch.setattr("app.monitoring.resolve_latest_version", fake_resolve)


async def seed_monitor_item(db_factory) -> tuple[str, str]:
    async with db_factory() as session:
        workspace = Workspace(name="演示工作区", slug="demo")
        session.add(workspace)
        await session.flush()
        item = SoftwareLibraryItem(
            workspace_id=workspace.id,
            name="演示软件",
            normalized_name="演示软件",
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
# ① 强证据基线直接落库
# ---------------------------------------------------------------------------


async def test_strong_baseline_lands_version_without_review(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *strong_official_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["baseline"] is True
    assert result["baseline_deferred"] is False
    assert result["review_pending"] is False
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"
        assert item.normalized_version == "2.0.0"
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.evidence_summary["baseline_deferred"] is False
        assert (await session.scalars(select(UpdateReviewCase))).all() == []
        assert (await session.scalars(select(MonitorEvent))).all() == []


# ---------------------------------------------------------------------------
# ② 弱证据基线进审核门，版本不落库
# ---------------------------------------------------------------------------


async def test_weak_baseline_deferred_into_review_case(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *weak_html_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert result["baseline"] is True
    assert result["baseline_deferred"] is True
    assert result["review_pending"] is True
    assert result["review_id"]
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        # 反例断言：弱基线不得推进 current_version。
        assert item.current_version is None
        assert item.normalized_version is None
        assert item.status == LibraryItemStatus.ACTIVE
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.evidence_summary["baseline_deferred"] is True
        review = await session.get(UpdateReviewCase, result["review_id"])
        assert review is not None
        assert review.status == ReviewStatus.PENDING
        assert review.proposed_version == "2.0.0"
        # 基线 case：current_version 本就为空（该列 nullable）。
        assert review.current_version is None
        assert review.evidence_json["baseline_deferred"] is True
        assert (await session.scalars(select(MonitorEvent))).all() == []


# ---------------------------------------------------------------------------
# ③ 连续弱基线只建一条 case（proposed+PENDING 天然去重）
# ---------------------------------------------------------------------------


async def test_repeated_weak_baseline_creates_single_case(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *weak_html_fusion("2.0.0"))

    first = await run_monitor(db_factory, item_id, task_id, monitor_settings)
    second = await run_monitor(db_factory, item_id, task_id, monitor_settings)

    assert first["review_id"]
    assert second["review_pending"] is True
    assert second["review_id"] == first["review_id"]
    async with db_factory() as session:
        reviews = (await session.scalars(select(UpdateReviewCase))).all()
        assert len(reviews) == 1
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version is None


# ---------------------------------------------------------------------------
# ④ review_enabled=False：弱基线仍不落库（宁可无基线不静默收养）
# ---------------------------------------------------------------------------


async def test_review_disabled_weak_baseline_stays_unseeded(db_factory, monkeypatch) -> None:
    settings = make_settings(review_enabled=False)
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *weak_html_fusion("2.0.0"))

    result = await run_monitor(db_factory, item_id, task_id, settings)

    assert result["review_pending"] is False
    assert result["review_id"] is None
    assert result["baseline_deferred"] is True
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version is None
        assert item.status == LibraryItemStatus.ACTIVE
        check = (await session.scalars(select(MonitoringCheck))).one()
        assert check.evidence_summary["baseline_deferred"] is True
        assert (await session.scalars(select(UpdateReviewCase))).all() == []


# ---------------------------------------------------------------------------
# ⑤ 批准基线 case：版本落库 + audit 记录
# ---------------------------------------------------------------------------


async def test_approve_baseline_case_applies_proposed_version(db_factory, monitor_settings, monkeypatch) -> None:
    item_id, task_id = await seed_monitor_item(db_factory)
    install_fusion(monkeypatch, *weak_html_fusion("2.0.0"))

    first = await run_monitor(db_factory, item_id, task_id, monitor_settings)
    assert first["review_id"]

    async def fake_notify(session, event, item, settings=None):
        return 0

    monkeypatch.setattr("app.quality_api.enqueue_monitor_event_notifications", fake_notify)

    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        admin = User(
            workspace_id=item.workspace_id,
            email="admin@example.com",
            display_name="管理员",
            password_hash="test-hash",
            role=UserRole.ADMIN,
        )
        session.add(admin)
        await session.commit()
        review = await session.get(UpdateReviewCase, first["review_id"])
        assert review is not None

        # write_audit 只读 request.client.host 与 request.headers，桩即可。
        request_stub = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"user-agent": "baseline-gate-test"},
        )
        outcome = await approve_review(
            review.id,
            ReviewDecisionIn(note="确认基线"),
            request_stub,
            user=admin,
            session=session,
        )

    assert outcome["status"] == "approved"
    assert outcome["new_version"] == "2.0.0"
    async with db_factory() as session:
        item = await session.get(SoftwareLibraryItem, item_id)
        assert item.current_version == "2.0.0"
        assert item.normalized_version == "2.0.0"
        review = await session.get(UpdateReviewCase, first["review_id"])
        assert review.status == ReviewStatus.APPROVED
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "quality.review_approved",
                    AuditLog.resource_id == first["review_id"],
                )
            )
        ).all()
        assert len(audits) == 1
        assert audits[0].metadata_json["old_version"] is None
        assert audits[0].metadata_json["new_version"] == "2.0.0"
        # 批准会补发一条 MonitorEvent（quality_api 内 uuid4 默认主键）。
        assert len((await session.scalars(select(MonitorEvent))).all()) == 1
        # 基线检查没有产生选中观测落库以外的意外：观测仍有记录。
        assert (await session.scalars(select(VersionObservation))).all()
