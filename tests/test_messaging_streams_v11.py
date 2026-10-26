"""RADAR_EVENTS 死流删除（Q5）后的 messaging 行为回归。

radar.event.> 全仓零发布零订阅，事件流只占磁盘；本文件锁定三件事：
1. ensure_streams 只创建 RADAR_TASKS（subjects=radar.task.>），并在建完任务流
   之后清理遗留的事件流；
2. 事件流不存在时清理是静默 no-op（NotFoundError 被吞掉）；
3. publish_json 任务派发路径不回归（tasks.py 唯一调用点的形状）。
"""

from __future__ import annotations

import json
from typing import Any

from app import messaging
from app.config import Settings


class FakeJetStream:
    """记录 add/delete 调用的 JetStream 假件；existing 模拟服务端已有的流。"""

    def __init__(self, existing: set[str]) -> None:
        self.existing = set(existing)
        self.added: list[str] = []
        self.added_configs: list[Any] = []
        self.deleted: list[str] = []
        self.calls: list[str] = []
        self.published: list[dict[str, Any]] = []

    async def stream_info(self, name: str) -> Any:
        self.calls.append(f"info:{name}")
        if name not in self.existing:
            # 与 messaging.py 捕获的是同一个类对象（模块级导入）。
            raise messaging.NotFoundError
        return object()

    async def add_stream(self, config: Any) -> None:
        self.calls.append(f"add:{config.name}")
        self.added.append(config.name)
        self.added_configs.append(config)
        self.existing.add(config.name)

    async def delete_stream(self, name: str) -> None:
        self.calls.append(f"delete:{name}")
        if name not in self.existing:
            raise messaging.NotFoundError
        self.deleted.append(name)
        self.existing.discard(name)

    async def publish(self, subject: str, payload: bytes, headers: dict[str, str] | None = None) -> None:
        self.published.append({"subject": subject, "payload": payload, "headers": headers})


class FakeNATS:
    def __init__(self, js: FakeJetStream) -> None:
        self._js = js

    def jetstream(self) -> FakeJetStream:
        return self._js


def _settings() -> Settings:
    return Settings(_env_file=None)


async def test_ensure_streams_creates_only_task_stream_and_removes_event_stream() -> None:
    js = FakeJetStream(existing={"RADAR_EVENTS"})  # 老部署遗留的事件流仍在
    settings = _settings()

    await messaging.ensure_streams(FakeNATS(js), settings)  # 不应抛异常

    # 恰好创建 1 个流：RADAR_TASKS，subjects=radar.task.>
    assert js.added == [settings.nats_task_stream]
    created = js.added_configs[0]
    assert created.name == settings.nats_task_stream
    assert list(created.subjects) == ["radar.task.>"]
    # 事件流被 delete_stream 清理，且发生在任务流建完之后
    assert js.deleted == [settings.nats_event_stream]
    assert js.calls.index(f"delete:{settings.nats_event_stream}") > js.calls.index(f"add:{settings.nats_task_stream}")
    assert settings.nats_event_stream not in js.existing


async def test_ensure_streams_silent_when_event_stream_absent() -> None:
    js = FakeJetStream(existing=set())  # 全新部署：事件流从未存在
    settings = _settings()

    await messaging.ensure_streams(FakeNATS(js), settings)  # NotFoundError 被吞掉

    assert js.added == [settings.nats_task_stream]
    assert js.deleted == []
    # 清理 no-op 后也不应出现任何以事件流名为目标的新流
    assert settings.nats_event_stream not in js.added
    assert settings.nats_event_stream not in js.existing


async def test_ensure_streams_skips_existing_task_stream() -> None:
    js = FakeJetStream(existing={"RADAR_TASKS"})
    settings = _settings()

    await messaging.ensure_streams(FakeNATS(js), settings)

    assert js.added == []  # 幂等：任务流已存在则不重建
    assert js.deleted == []


async def test_worker_never_attempts_privileged_stream_cleanup():
    js = FakeJetStream(existing={"RADAR_TASKS", "RADAR_EVENTS"})
    await messaging.ensure_streams(FakeNATS(js), _settings(), cleanup_legacy=False)
    assert js.calls == ["info:RADAR_TASKS"]


async def test_publish_json_task_dispatch_shape() -> None:
    js = FakeJetStream(existing=set())
    nc = FakeNATS(js)

    # 与 app/tasks.py 派发循环逐字段对齐（含 message_id 去重头）
    await messaging.publish_json(
        nc,
        "radar.task.import.run",
        {"task_id": "t1", "task_type": "import"},
        message_id="t1:0:1726800000",
    )
    sent = js.published[0]
    assert sent["subject"] == "radar.task.import.run"
    assert json.loads(sent["payload"]) == {"task_id": "t1", "task_type": "import"}
    assert sent["headers"] == {"Nats-Msg-Id": "t1:0:1726800000"}

    # 无 message_id 时不得带空去重头
    await messaging.publish_json(nc, "radar.task.search.run", {"task_id": "t2", "task_type": "search"})
    assert js.published[1]["headers"] is None
    assert json.loads(js.published[1]["payload"]) == {"task_id": "t2", "task_type": "search"}
