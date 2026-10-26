"""通知投递可靠性 v11：位置感知 claim 死线 + CAS 结果写。

覆盖 services/notifications.py 的三类竞态：
1. 固定 5 分钟 stale 死线会把串行批内仍在发送的行当 crash 残留，被第二个
   claimer（notify-once CLI 或双 notifier）重复领取 → 死线按批内位置线性放宽；
2. SENT/RETRY/DEAD 结果写从无条件 ORM 覆盖改为 CAS（status=SENDING 且
   attempt_count 未变），后完成者不得覆盖先完成者；
3. 处理前发现行已被人工 /notifications/{id}/retry 拨回 PENDING 时放弃
   归属，避免重复发送。

全部离线：渠道发送 monkeypatch 掉 send_channel_config，DB 用内存 sqlite
（StaticPool 单连接）+ app.db.SessionLocal 打桩（notifications.py 是函数内
`from app.db import SessionLocal` 导入，monkeypatch 目标必须是 app.db）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.services.notifications as notifications
from app.config import Settings
from app.models import Base, NotificationOutbox, NotificationStatus
from app.services.notifications import (
    DeliveryResult,
    WEBHOOK_MAX_REDIRECTS,
    _claim_due,
    _claim_stale_after_seconds,
    _per_row_send_budget_seconds,
    process_pending_once,
)


def make_settings(**overrides) -> Settings:
    kwargs = dict(
        _env_file=None,
        notifications_enabled=True,
        request_timeout_seconds=1.0,
        notification_send_delay_seconds=0.0,
        notification_batch_size=10,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def ensure_utc(value: datetime) -> datetime:
    # sqlite 方言落库会丢弃 tzinfo，读回是 naive 的 UTC 墙钟时间
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def outbox_row(*, created_at: datetime | None = None) -> NotificationOutbox:
    return NotificationOutbox(
        event_id=None,
        workspace_id=None,
        channel_id=None,
        channel_key="env:webhook",
        channel="webhook",
        status=NotificationStatus.PENDING,
        attempt_count=0,
        # 显式拨到过去：模型默认 utcnow() 与断言用的 now 之间存在竞态
        next_attempt_at=utcnow() - timedelta(seconds=5),
        created_at=created_at or utcnow(),
        payload_json={"event_type": "store.version_changed", "name": "Example App"},
    )


def utcnow() -> datetime:
    return notifications.utcnow()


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
def patch_session_local(db_factory, monkeypatch):
    # notifications.py 在函数体内 `from app.db import SessionLocal`，模块级
    # 打桩必须落在 app.db 上才能被每次调用时的导入命中。
    monkeypatch.setattr("app.db.SessionLocal", db_factory)


async def fetch_row(db_factory, notification_id: str) -> NotificationOutbox:
    async with db_factory() as session:
        row = await session.get(NotificationOutbox, notification_id)
        assert row is not None
        return row


# ① 死线公式：纯函数，秒级化 settings 直接断言公式值与线性性。
def test_claim_deadline_formula_is_position_aware() -> None:
    settings = make_settings(request_timeout_seconds=1.0, notification_send_delay_seconds=0.5)
    budget = _per_row_send_budget_seconds(settings)
    assert budget == (WEBHOOK_MAX_REDIRECTS + 1) * 2.0 + 0.5 + 5.0
    assert _claim_stale_after_seconds(settings, 0) == budget + 60.0
    # 批内第 99 行的合法在途时长是首行的 100 倍预算 + 裕量
    assert _claim_stale_after_seconds(settings, 99) == 100 * budget + 60.0
    assert _claim_stale_after_seconds(settings, 99) > _claim_stale_after_seconds(settings, 0)
    # 线性增长：单一输入各加 Δ，预算增量恰为对应系数 × Δ
    slower = make_settings(request_timeout_seconds=3.0, notification_send_delay_seconds=0.5, notification_send_timeout_seconds=120)
    assert _per_row_send_budget_seconds(slower) - budget == (WEBHOOK_MAX_REDIRECTS + 1) * 2.0 * 2.0
    delayed = make_settings(request_timeout_seconds=1.0, notification_send_delay_seconds=2.5)
    assert _per_row_send_budget_seconds(delayed) - budget == 2.0


# ② 第二 claimer 跳过在途批：SENTING + 未来死线的行不可再领；把首行死线拨回
# 过去模拟真 crash，下一次 claim 才能领走且 attempt_count 再 +1。
@pytest.mark.asyncio
async def test_second_claimer_skips_in_flight_batch(db_factory, patch_session_local) -> None:
    settings = make_settings()
    before = datetime.now(timezone.utc)
    base = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)
    async with db_factory() as session:
        session.add(outbox_row(created_at=base))
        session.add(outbox_row(created_at=base + timedelta(seconds=60)))
        await session.commit()

    first = await _claim_due(settings)
    assert len(first) == 2

    async with db_factory() as session:
        rows = list(
            (await session.scalars(select(NotificationOutbox).order_by(NotificationOutbox.created_at))).all()
        )
    budget = timedelta(seconds=_per_row_send_budget_seconds(settings))
    for row in rows:
        assert row.status == NotificationStatus.SENDING
        assert row.attempt_count == 1
        # sqlite 读回是 naive，死线必须大于 claim 前捕获的 now
        assert ensure_utc(row.next_attempt_at) > before
    # 死线随批内位置线性放宽：相邻两行差恰好一行预算
    assert rows[1].next_attempt_at - rows[0].next_attempt_at == budget

    # 在途批不可重入：第二个 claimer 领不到任何行
    assert await _claim_due(settings) == []

    # 模拟首行真 crash：死线拨回过去后，下次 claim 只领走它
    async with db_factory() as session:
        crashed = await session.get(NotificationOutbox, first[0])
        crashed.next_attempt_at = utcnow() - timedelta(seconds=1)
        await session.commit()
    third = await _claim_due(settings)
    assert third == [first[0]]
    recovered = await fetch_row(db_factory, first[0])
    assert recovered.attempt_count == 2
    assert recovered.status == NotificationStatus.SENDING


# ③ CAS 成功：发送成功后结果经 CAS 落库，行进入 SENT。
@pytest.mark.asyncio
async def test_cas_success_marks_row_sent(db_factory, patch_session_local, monkeypatch) -> None:
    settings = make_settings()
    async with db_factory() as session:
        row = outbox_row()
        session.add(row)
        await session.commit()
        notification_id = row.id

    async def fake_send(channel_type, config, payload, *, settings, client):
        return DeliveryResult(200, "ok")

    monkeypatch.setattr(notifications, "send_channel_config", fake_send)
    result = await process_pending_once(settings)
    assert result == {"claimed": 1, "sent": 1, "failed": 0, "dead": 0, "lost": 0}

    final = await fetch_row(db_factory, notification_id)
    assert final.status == NotificationStatus.SENT
    assert final.sent_at is not None
    assert final.attempt_count == 1
    assert final.response_code == 200
    assert final.last_error is None


# ④ CAS 反例：claimer-2 在本 claimer 发送期间二次领取（attempt_count+1），
# 本 claimer 的成功结果必须落空——不得覆盖，也不计入 sent。
@pytest.mark.asyncio
async def test_lost_claim_does_not_overwrite_winner(db_factory, patch_session_local, monkeypatch, caplog) -> None:
    settings = make_settings()
    async with db_factory() as session:
        row = outbox_row()
        session.add(row)
        await session.commit()
        notification_id = row.id

    async def rival_reclaims_then_send(channel_type, config, payload, *, settings, client):
        # 模拟 claimer-2 重领：行仍是 SENDING，attempt_count +1 并提交
        async with db_factory() as rival_session:
            rival = await rival_session.get(NotificationOutbox, notification_id)
            assert rival.status == NotificationStatus.SENDING
            rival.attempt_count += 1
            await rival_session.commit()
        return DeliveryResult(200, "ok")

    monkeypatch.setattr(notifications, "send_channel_config", rival_reclaims_then_send)
    with caplog.at_level(logging.WARNING, logger="app.services.notifications"):
        result = await process_pending_once(settings)

    assert result["claimed"] == 1
    assert result["sent"] == 0
    assert result["lost"] == 1
    assert any("claim lost" in record.getMessage() for record in caplog.records)

    final = await fetch_row(db_factory, notification_id)
    # 本 claimer 的 SENT 覆盖未发生：sent_at 保持空，行仍归 claimer-2
    assert final.sent_at is None
    assert final.attempt_count == 2
    assert final.status == NotificationStatus.SENDING


# ⑤ 外部重置跳过：真实领取后、处理前，人工 /notifications/{id}/retry 把行拨
# 回 PENDING（api.py retry_notification 的写法）→ 放弃归属，不发送、不覆盖。
@pytest.mark.asyncio
async def test_externally_reset_row_is_skipped(db_factory, patch_session_local, monkeypatch) -> None:
    settings = make_settings()
    async with db_factory() as session:
        row = outbox_row()
        session.add(row)
        await session.commit()
        notification_id = row.id

    real_claim = notifications._claim_due

    async def claim_then_human_reset(s, **kwargs):
        ids = await real_claim(s, **kwargs)
        # 站在 retry_notification 的位置：status=PENDING + next_attempt_at=now
        async with db_factory() as human_session:
            reset = await human_session.get(NotificationOutbox, notification_id)
            reset.status = NotificationStatus.PENDING
            reset.next_attempt_at = utcnow()
            reset.last_error = None
            await human_session.commit()
        return ids

    monkeypatch.setattr(notifications, "_claim_due", claim_then_human_reset)
    calls: list[str] = []

    async def must_not_send(channel_type, config, payload, *, settings, client):
        calls.append(notification_id)
        return DeliveryResult(200, "ok")

    monkeypatch.setattr(notifications, "send_channel_config", must_not_send)
    result = await process_pending_once(settings)

    assert calls == []
    assert result["claimed"] == 1
    assert result["sent"] == 0
    assert result["lost"] == 0
    final = await fetch_row(db_factory, notification_id)
    assert final.status == NotificationStatus.PENDING
    assert final.attempt_count == 1
    assert final.sent_at is None


# ⑥ 重试预算耗尽：max_attempts=1 时首败即死信。
@pytest.mark.asyncio
async def test_failure_at_max_attempts_dead_letters(db_factory, patch_session_local, monkeypatch) -> None:
    settings = make_settings(notification_max_attempts=1)
    async with db_factory() as session:
        row = outbox_row()
        session.add(row)
        await session.commit()
        notification_id = row.id

    async def boom(channel_type, config, payload, *, settings, client):
        raise RuntimeError("目标不可达")

    monkeypatch.setattr(notifications, "send_channel_config", boom)
    result = await process_pending_once(settings)
    assert result["claimed"] == 1
    assert result["dead"] == 1
    assert result["sent"] == 0
    assert result["failed"] == 0
    assert result["lost"] == 0

    final = await fetch_row(db_factory, notification_id)
    assert final.status == NotificationStatus.DEAD
    assert final.attempt_count == 1
    assert "目标不可达" in (final.last_error or "")
    assert final.sent_at is None
