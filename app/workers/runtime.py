from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from collections.abc import Awaitable, Callable
from typing import Any

from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import AckPolicy, ConsumerConfig

from app.config import Settings, get_settings
from app.db import SessionLocal, init_db
from app.messaging import connect_nats, ensure_streams
from app.models import TaskRecord
from app.tasks import claim_task, complete_task, fail_or_retry_task, renew_task_lease
from app.services.heartbeat import heartbeat_context

logger = logging.getLogger(__name__)
Handler = Callable[[Any, TaskRecord, Settings], Awaitable[dict[str, Any]]]


def worker_id(name: str) -> str:
    return f"{name}:{socket.gethostname()}:{os.getpid()}"


async def run_subject_worker(
    subject: str,
    durable: str,
    handler: Handler,
    *,
    name: str,
    concurrency: int | None = None,
) -> None:
    settings = get_settings()
    await init_db()
    nc = await connect_nats(settings, name=name, worker=True)
    await ensure_streams(nc, settings, cleanup_legacy=False)
    js = nc.jetstream()
    limit = max(1, concurrency or settings.worker_concurrency)
    consumer_config = ConsumerConfig(
        durable_name=durable,
        ack_policy=AckPolicy.EXPLICIT,
        ack_wait=max(settings.task_lease_seconds, int(settings.resolver_timeout_seconds * 4)),
        max_ack_pending=limit * 2,
        max_deliver=settings.task_max_attempts + 2,
        filter_subject=subject,
    )
    subscription = await js.pull_subscribe(
        subject,
        durable=durable,
        stream=settings.nats_task_stream,
        config=consumer_config,
    )
    identity = worker_id(name)
    in_flight: set[asyncio.Task[None]] = set()
    logger.info("worker started name=%s subject=%s durable=%s concurrency=%s", name, subject, durable, limit)

    async def process_message(message) -> None:
        try:
            payload = json.loads(message.data.decode("utf-8"))
            task_id = str(payload["task_id"])
            async with SessionLocal() as session:
                task = await claim_task(session, task_id, identity, settings)
                if task is None:
                    await message.ack()
                    return
                async def heartbeat() -> None:
                    interval = max(15, settings.task_lease_seconds // 3)
                    while True:
                        await asyncio.sleep(interval)
                        try:
                            await message.in_progress()
                            async with SessionLocal() as heartbeat_session:
                                if not await renew_task_lease(heartbeat_session, task_id, identity, settings):
                                    return
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.warning("task heartbeat failed worker=%s task=%s", name, task_id, exc_info=True)

                heartbeat_task = asyncio.create_task(heartbeat())
                try:
                    result = await handler(session, task, settings)
                    if not await complete_task(session, task, result, identity):
                        logger.warning("task ownership lost on complete worker=%s task=%s", name, task_id)
                except Exception as exc:
                    logger.exception("task failed worker=%s task=%s", name, task_id)
                    if not await fail_or_retry_task(session, task, exc, settings, identity):
                        logger.warning("task ownership lost on fail worker=%s task=%s", name, task_id)
                finally:
                    heartbeat_task.cancel()
                    await asyncio.gather(heartbeat_task, return_exceptions=True)
            # Database is the task source of truth. A failed task is acknowledged and
            # re-published by the dispatcher only after its retry delay expires.
            await message.ack()
        except Exception:
            logger.exception("message processing failed worker=%s", name)
            try:
                await message.nak()
            except Exception:
                pass

    try:
        async with heartbeat_context(
            name,
            lane=subject,
            metadata={"durable": durable, "concurrency": limit},
        ):
            while True:
                if len(in_flight) >= limit:
                    done, _ = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    continue
                capacity = limit - len(in_flight)
                try:
                    messages = await subscription.fetch(batch=min(settings.worker_fetch_batch, capacity), timeout=1)
                except (NatsTimeoutError, asyncio.TimeoutError, TimeoutError):
                    # Idle queue: fetch timed out with no pending messages. Normal polling, keep looping.
                    continue
                for message in messages:
                    task = asyncio.create_task(process_message(message))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
    finally:
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)
        await nc.drain()
