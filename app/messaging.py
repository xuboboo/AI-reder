from __future__ import annotations

import json
import logging
from typing import Any

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)
TASK_SUBJECTS = ["radar.task.>"]

try:
    import nats
    from nats.aio.client import Client as NATS
    from nats.js.api import RetentionPolicy, StorageType, StreamConfig
    from nats.js.errors import NotFoundError
except ImportError:  # Allows API/schema tooling to start before optional worker dependencies are installed.
    nats = None
    NATS = Any  # type: ignore[misc,assignment]
    RetentionPolicy = StorageType = StreamConfig = NotFoundError = None  # type: ignore[assignment]


async def connect_nats(settings: Settings | None = None, *, name: str = "radar-service", worker: bool = False) -> NATS:
    if nats is None:
        raise RuntimeError("缺少 nats-py 依赖；请执行 pip install -r requirements.txt")
    settings = settings or get_settings()
    servers = [settings.nats_worker_url or settings.nats_url] if worker else [settings.nats_url]
    return await nats.connect(
        servers=servers,
        name=name,
        connect_timeout=5,
        max_reconnect_attempts=-1,
        reconnect_time_wait=1,
    )


async def ensure_streams(nc: NATS, settings: Settings | None = None, *, cleanup_legacy: bool = True) -> None:
    if StreamConfig is None:
        raise RuntimeError("缺少 nats-py 依赖")
    settings = settings or get_settings()
    js = nc.jetstream()
    configs = [
        StreamConfig(
            name=settings.nats_task_stream,
            subjects=TASK_SUBJECTS,
            retention=RetentionPolicy.WORK_QUEUE,
            storage=StorageType.FILE,
            num_replicas=1,
            max_age=7 * 24 * 3600,
            duplicate_window=120,
        ),
    ]
    for config in configs:
        try:
            await js.stream_info(config.name)
        except NotFoundError:
            await js.add_stream(config=config)
            logger.info("created nats stream=%s", config.name)

    if not cleanup_legacy:
        return  # Consumer credentials must never attempt administrative deletion.

    # Transition cleanup: the event stream never had a publisher or consumer.
    # Remove once every deployment has run this build. Best-effort by design:
    # the radar_worker account is consume-only and may not manage streams, so
    # worker-side attempts fail with an authorization error — they log and
    # move on; a system-account process (api/dispatcher) performs the actual
    # deletion, and a missing stream is the steady state.
    try:
        await js.delete_stream(settings.nats_event_stream)
        logger.info("deleted unused nats stream=%s", settings.nats_event_stream)
    except NotFoundError:
        pass
    except Exception as exc:  # best-effort transition cleanup, never fatal
        logger.info("skipping nats stream=%s cleanup: %s", settings.nats_event_stream, exc)


async def publish_json(nc: NATS, subject: str, payload: dict[str, Any], *, message_id: str | None = None) -> None:
    headers = {"Nats-Msg-Id": message_id} if message_id else None
    await nc.jetstream().publish(subject, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), headers=headers)
