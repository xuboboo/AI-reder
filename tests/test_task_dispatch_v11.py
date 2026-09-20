# 任务派发自愈 v11：dispatch_once 的自愈从"无差别 bulk FAILED"改为两档语义——
# lane 有存活心跳却 30min 无人认领 = 认领缺陷（保留原快速失败）；lane 无存活心跳 =
# worker 停机，消息仍在 JetStream 里排队等（不得失败，由 task_unclaimed_hard_failure_hours
# 硬顶兜底，30min 的 worker 重启不再永久放弃 import/search 积压）。同时回归同事务
# 复活 bug：bulk UPDATE（synchronize_session=False）判 FAILED 后，身份映射里未同步的
# 旧 DISPATCHED 值会在 commit 时覆盖回去——必须逐行镜像内存态且派发循环跳过 doomed。
# 离线内存 SQLite + 假 nc 记录 publish 调用。心跳行的 lane 值用 worker 实际写入的
# subject 形态（runtime.py: heartbeat_context(name, lane=subject)）。
from __future__ import annotations

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import Base, ServiceHeartbeat, TaskRecord, TaskStatus
from app.routing import subject_matches_lane
from app.services.heartbeat import live_lanes
from app.tasks import dispatch_once, utcnow


@pytest.fixture
async def db_engine() -> AsyncEngine:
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
def db_factory(db_engine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False：与生产 SessionLocal 一致——复活 bug 恰恰依赖
    # "commit 后身份映射不过期"这一行为，测试必须复现同样的会话语义。
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


def make_settings(**overrides) -> Settings:
    # 显式钉住时间阈值：不依赖运行环境的同名变量，断言才稳定。
    return Settings(
        _env_file=None,
        task_unclaimed_failure_minutes=30,
        task_unclaimed_hard_failure_hours=24,
        service_heartbeat_stale_seconds=45,
        **overrides,
    )


class FakeJetStream:
    def __init__(self, published: list[dict]) -> None:
        self._published = published

    async def publish(self, subject: str, payload: bytes, headers: dict | None = None) -> None:
        self._published.append(
            {
                "subject": subject,
                "payload": json.loads(payload.decode("utf-8")),
                "message_id": (headers or {}).get("Nats-Msg-Id"),
            }
        )


class FakeNats:
    """publish_json 只走 nc.jetstream().publish(...)，记录调用即可断言派发行为。"""

    def __init__(self) -> None:
        self.published: list[dict] = []

    def jetstream(self) -> FakeJetStream:
        return FakeJetStream(self.published)

    def publishes_for(self, task_id: str) -> list[dict]:
        return [call for call in self.published if call["payload"].get("task_id") == task_id]


def make_task(
    subject: str,
    *,
    created_minutes_ago: float,
    status: TaskStatus = TaskStatus.QUEUED,
    dispatched_minutes_ago: float | None = None,
) -> TaskRecord:
    now = utcnow()
    created_at = now - timedelta(minutes=created_minutes_ago)
    return TaskRecord(
        task_type="excel.import",
        subject=subject,
        dedupe_key=f"dispatch-v11:{uuid4().hex}",
        payload_json={},
        status=status,
        attempt_count=0,
        # not_before=创建时刻（已过期）→ 任务同时可被派发 SELECT 命中，模拟真实积压。
        not_before=created_at,
        dispatched_at=now - timedelta(minutes=dispatched_minutes_ago) if dispatched_minutes_ago is not None else None,
        created_at=created_at,
    )


def make_heartbeat(
    lane: str,
    *,
    seen_seconds_ago: float = 0.0,
    service_name: str = "monitor-worker",
) -> ServiceHeartbeat:
    now = utcnow()
    return ServiceHeartbeat(
        id=f"{service_name}:test-host:{uuid4().hex[:8]}",
        service_name=service_name,
        lane=lane,
        hostname="test-host",
        process_id=1234,
        metadata_json={},
        started_at=now,
        last_seen_at=now - timedelta(seconds=seen_seconds_ago),
    )


async def read_back(db_factory: async_sessionmaker[AsyncSession], task_id: str) -> TaskRecord:
    # 用全新会话读库：身份映射里的镜像值不可信，必须看落库终态。
    async with db_factory() as verify:
        row = await verify.get(TaskRecord, task_id)
        assert row is not None
        return row


def test_subject_matches_lane_wildcards() -> None:
    assert subject_matches_lane("radar.task.monitor.default", "radar.task.monitor.*")
    assert subject_matches_lane("radar.task.import.default", "radar.task.>")
    assert subject_matches_lane("radar.task.monitor.default", "radar.task.monitor.default")
    assert not subject_matches_lane("radar.task.import.default", "radar.task.monitor.*")
    assert not subject_matches_lane("radar.task.monitor.default", "radar.task.monitor")


async def test_live_lanes_fresh_vs_stale_cutoff(db_factory) -> None:
    # stale 窗口 = max(45*3, 180)=180s：1 小时前的心跳是死 lane，不得判存活。
    settings = make_settings()
    async with db_factory() as session:
        session.add_all(
            [
                make_heartbeat("radar.task.monitor.*"),
                make_heartbeat("radar.task.monitor.default", seen_seconds_ago=3600),
            ]
        )
        await session.commit()
        assert await live_lanes(session, settings) == {"radar.task.monitor.*"}


async def test_worker_down_backlog_survives_and_publishes(db_factory) -> None:
    # 场景①：worker 停机 40min，无心跳行，QUEUED attempt=0。旧实现会直接 FAILED
    # 永久放弃；新实现 lane 判死且 40min < 24h 硬顶 → 不失败，消息照常发布，
    # 停在 JetStream 里等 worker 回来认领（认领后 attempt_count 才 >0）。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        task = make_task("radar.task.import.default", created_minutes_ago=40)
        session.add(task)
        await session.commit()
        task_id = task.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is not TaskStatus.FAILED
    # 已发布即进入派发态：消息在 JetStream 排队，等 worker 恢复后消费。
    assert row.status is TaskStatus.DISPATCHED
    assert len(nc.publishes_for(task_id)) == 1


async def test_no_heartbeat_past_hard_cap_failed(db_factory) -> None:
    # 场景②：无心跳、created 25h 前（超 24h 硬顶）→ FAILED，文案区分"无存活消费者"。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        task = make_task("radar.task.import.default", created_minutes_ago=25 * 60)
        session.add(task)
        await session.commit()
        task_id = task.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is TaskStatus.FAILED
    assert "无存活消费者" in (row.last_error or "")
    # 判死即不得再投递，否则 JetStream 里会留下永远无人认领的孤儿消息。
    assert nc.publishes_for(task_id) == []


async def test_live_lane_unclaimed_fast_fail(db_factory) -> None:
    # 场景③：lane 有存活心跳却 40min 无人认领 = 认领缺陷，保留原快速失败与原文案。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        doomed = make_task("radar.task.monitor.default", created_minutes_ago=40)
        session.add_all([make_heartbeat("radar.task.monitor.default"), doomed])
        await session.commit()
        task_id = doomed.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is TaskStatus.FAILED
    assert row.last_error == "任务多次投递后仍无消费者领取，已自动失败"
    assert nc.publishes_for(task_id) == []


async def test_dispatched_unclaimed_with_live_heartbeat_failed(db_factory) -> None:
    # 场景④：DISPATCHED attempt=0 超 30min + 心跳在 → 原自愈场景不丢，仍 FAILED。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        doomed = make_task(
            "radar.task.monitor.default",
            created_minutes_ago=60,
            status=TaskStatus.DISPATCHED,
            dispatched_minutes_ago=40,
        )
        session.add_all([make_heartbeat("radar.task.monitor.default"), doomed])
        await session.commit()
        task_id = doomed.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is TaskStatus.FAILED
    assert row.last_error == "任务多次投递后仍无消费者领取，已自动失败"


async def test_wildcard_lane_heartbeat_counts_as_live(db_factory) -> None:
    # 场景⑤：subject=radar.task.monitor.default 与心跳 lane=radar.task.monitor.*
    # 通配匹配 → 判存活 → 40min 未认领按认领缺陷快速失败。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        doomed = make_task("radar.task.monitor.default", created_minutes_ago=40)
        session.add_all([make_heartbeat("radar.task.monitor.*"), doomed])
        await session.commit()
        task_id = doomed.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is TaskStatus.FAILED
    assert nc.publishes_for(task_id) == []


async def test_stale_heartbeat_lane_not_alive(db_factory) -> None:
    # 补充场景：心跳行存在但已过期（1 小时前）= worker 停机而非存活，40min 的
    # 任务必须活过自愈（这也是 live_lanes 用 stale 窗口而非删除阈值的意义）。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        task = make_task("radar.task.monitor.default", created_minutes_ago=40)
        session.add_all([make_heartbeat("radar.task.monitor.default", seen_seconds_ago=3600), task])
        await session.commit()
        task_id = task.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is not TaskStatus.FAILED
    assert len(nc.publishes_for(task_id)) == 1


async def test_doomed_row_not_resurrected_and_not_published(db_factory) -> None:
    # 场景⑥（复活 bug 回归核心）：同一任务同批命中派发 SELECT 与 doomed 判定。
    # 旧实现：bulk UPDATE 判 FAILED（synchronize_session=False 不回写身份映射）→
    # 派发循环对同一行赋 DISPATCHED → commit 时把 FAILED 行复活成 DISPATCHED。
    # 新实现：内存镜像 FAILED + 派发循环跳过 → 落库终态必须是 FAILED 且不发布。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        doomed = make_task("radar.task.monitor.default", created_minutes_ago=40)
        session.add_all([make_heartbeat("radar.task.monitor.default"), doomed])
        await session.commit()
        task_id = doomed.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, task_id)
    assert row.status is TaskStatus.FAILED
    assert nc.publishes_for(task_id) == []


async def test_healthy_task_in_same_batch_dispatched_once(db_factory) -> None:
    # 场景⑦：同批里的正常新任务不受 doomed 逻辑影响——恰好一次发布且进入派发态。
    settings = make_settings()
    nc = FakeNats()
    async with db_factory() as session:
        doomed = make_task("radar.task.monitor.default", created_minutes_ago=40)
        healthy = make_task("radar.task.monitor.default", created_minutes_ago=0.5)
        session.add_all([make_heartbeat("radar.task.monitor.default"), doomed, healthy])
        await session.commit()
        healthy_id = healthy.id
        await dispatch_once(session, nc, settings)
    row = await read_back(db_factory, healthy_id)
    assert row.status is TaskStatus.DISPATCHED
    assert len(nc.publishes_for(healthy_id)) == 1
