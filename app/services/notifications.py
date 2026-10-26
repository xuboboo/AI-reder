from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from urllib.parse import urljoin

from app.config import Settings, get_settings
from app.models import (
    ChannelType,
    DiscoveryEvent,
    EventType,
    NotificationChannel,
    NotificationOutbox,
    NotificationStatus,
    StoreListing,
    WatchRule,
)
from app.security import decrypt_secret
from app.source_registry import RETIRED_SOURCE_KEYS, active_source_names
from app.timeutil import utcnow
from app.services.api_access import subscription_delivery_allowed

logger = logging.getLogger(__name__)
# Webhook 渠道手动跟随重定向的上限：每一跳都要重新过 SSRF 校验，超限视为
# 配置错误。单行发送预算（_per_row_send_budget_seconds）也按它推算，因此
# 调整这个值会同步改变 claim 死线的长度。
WEBHOOK_MAX_REDIRECTS = 5
SOURCE_NAMES = active_source_names()
EVENT_NAMES = {
    EventType.STORE_FIRST_SEEN.value: "发现新软件",
    EventType.STORE_VERSION_CHANGED.value: "软件版本更新",
    EventType.STORE_METADATA_CHANGED.value: "软件信息变化",
    EventType.STORE_DISAPPEARED.value: "软件疑似下架",
    "library_version_changed": "监控库软件更新",
    "library_check_failed": "监控连续失败",
    "library_check_recovered": "监控恢复",
    "source_degraded": "数据源进入降级",
    "source_cooldown": "数据源开始冷却",
    "source_half_open": "数据源恢复探测",
    "source_blocked": "数据源访问阻断",
    "source_recovered": "数据源恢复可用",
    "source_disabled": "数据源已停用",
    "source_maintenance": "数据源进入维护",
    "report_failed": "邮件汇总报表发送失败",
    "heat_auth_expired": "软件热度登录态失效",
}


@dataclass(slots=True)
class DeliveryResult:
    status_code: int
    response_text: str


def _event_is_enabled(event_type: EventType, settings: Settings) -> bool:
    return {
        EventType.STORE_FIRST_SEEN: settings.notify_new_software,
        EventType.STORE_VERSION_CHANGED: settings.notify_version_changed,
        EventType.STORE_METADATA_CHANGED: settings.notify_metadata_changed,
        # 审计 D7：曾硬编码 False（疑似下架通知为死功能）；配置化后默认仍关。
        EventType.STORE_DISAPPEARED: settings.notify_disappeared,
    }.get(event_type, False)


def _matches_global_filters(listing: StoreListing, settings: Settings) -> bool:
    if listing.source in RETIRED_SOURCE_KEYS:
        return False
    if settings.notification_source_allowlist and listing.source not in settings.notification_source_allowlist:
        return False
    if settings.notification_name_keywords:
        haystack = " ".join(
            filter(None, [listing.name, listing.publisher_claimed, listing.category, listing.description])
        ).casefold()
        if not any(keyword.casefold() in haystack for keyword in settings.notification_name_keywords):
            return False
    return True


def should_notify(event: DiscoveryEvent, listing: StoreListing, settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return settings.notifications_enabled and _event_is_enabled(event.event_type, settings) and _matches_global_filters(listing, settings)


def rule_matches(rule: WatchRule, event: DiscoveryEvent, listing: StoreListing) -> bool:
    if not rule.is_enabled:
        return False
    if rule.event_types and event.event_type.value not in rule.event_types:
        return False
    if rule.sources and listing.source not in rule.sources:
        return False
    if rule.categories:
        category = (listing.category or "").casefold()
        if not any(value.casefold() in category for value in rule.categories):
            return False
    if rule.keywords:
        haystack = " ".join(
            filter(None, [listing.name, listing.publisher_claimed, listing.category, listing.description])
        ).casefold()
        if not any(value.casefold() in haystack for value in rule.keywords):
            return False
    return True


def build_event_payload(event: DiscoveryEvent, listing: StoreListing, settings: Settings) -> dict[str, Any]:
    return {
        "event_id": event.id,
        "event_type": event.event_type.value,
        "event_name": EVENT_NAMES.get(event.event_type.value, event.event_type.value),
        "source": listing.source,
        "source_name": SOURCE_NAMES.get(listing.source, listing.source),
        "store_item_id": listing.store_item_id,
        "software_id": listing.software_id,
        "name": listing.name,
        "publisher": listing.publisher_claimed,
        "category": listing.category,
        "old_version": event.old_version,
        "new_version": event.new_version,
        "store_date": listing.store_date.isoformat() if listing.store_date else None,
        "detected_at": (event.created_at or utcnow()).isoformat(),
        "detail_url": listing.detail_url,
        "dashboard_url": settings.dashboard_base_url.rstrip("/") + f"/?event={event.id}",
        "changed_fields": event.changed_fields,
    }


async def enqueue_event_notifications(
    session: AsyncSession,
    event: DiscoveryEvent,
    listing: StoreListing,
    settings: Settings | None = None,
) -> int:
    settings = settings or get_settings()
    if not settings.notifications_enabled or not _event_is_enabled(event.event_type, settings):
        return 0
    if not _matches_global_filters(listing, settings):
        return 0

    payload = build_event_payload(event, listing, settings)
    created = 0

    # Fastest zero-configuration path: environment-backed channels.
    for channel_type in settings.enabled_notification_channels():
        key = f"env:{channel_type}"
        existing = await session.scalar(
            select(NotificationOutbox.id).where(
                NotificationOutbox.event_id == event.id,
                NotificationOutbox.workspace_id.is_(None),
                NotificationOutbox.channel_key == key,
            )
        )
        if existing:
            continue
        session.add(
            NotificationOutbox(
                event_id=event.id,
                workspace_id=None,
                channel_id=None,
                channel_key=key,
                channel=channel_type,
                payload_json=payload,
            )
        )
        created += 1

    if not hasattr(session, "scalars"):
        return created
    rules = list((await session.scalars(select(WatchRule).where(WatchRule.is_enabled.is_(True)))).all())
    if not rules:
        return created
    channels = list(
        (await session.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True)))).all()
    )
    channels_by_workspace: dict[str, list[NotificationChannel]] = {}
    channels_by_id = {channel.id: channel for channel in channels}
    for channel in channels:
        channels_by_workspace.setdefault(channel.workspace_id, []).append(channel)

    queued_keys: set[tuple[str, str]] = set()
    api_key_allowed: dict[tuple[str, str], bool] = {}
    for rule in rules:
        if not rule_matches(rule, event, listing):
            continue
        if rule.created_by_api_key_id:
            identity = (rule.created_by_api_key_id, rule.workspace_id)
            if identity not in api_key_allowed:
                api_key_allowed[identity] = await subscription_delivery_allowed(session, *identity, settings)
            if not api_key_allowed[identity]:
                continue
        selected = (
            [channels_by_id[channel_id] for channel_id in rule.channel_ids if channel_id in channels_by_id]
            if rule.channel_ids
            else channels_by_workspace.get(rule.workspace_id, [])
        )
        for channel in selected:
            # The workspace's default all-events rule must not bypass an
            # external subscription's own filters or another tenant's rules.
            if (channel.workspace_id != rule.workspace_id
                    or channel.created_by_api_key_id != rule.created_by_api_key_id):
                continue
            unique = (rule.workspace_id, channel.id)
            if unique in queued_keys:
                continue
            queued_keys.add(unique)
            key = f"db:{channel.id}"
            existing = await session.scalar(
                select(NotificationOutbox.id).where(
                    NotificationOutbox.event_id == event.id,
                    NotificationOutbox.workspace_id == rule.workspace_id,
                    NotificationOutbox.channel_key == key,
                )
            )
            if existing:
                continue
            session.add(
                NotificationOutbox(
                    event_id=event.id,
                    workspace_id=rule.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json={**payload, "watch_rule": rule.name},
                )
            )
            created += 1
    return created


def _message_title(payload: dict[str, Any]) -> str:
    event_name = EVENT_NAMES.get(str(payload.get("event_type")), "软件动态")
    return f"{event_name} · {payload.get('name') or payload.get('source_name') or '未知对象'}"


def format_text(payload: dict[str, Any]) -> str:
    event_type = str(payload.get("event_type") or "")
    icon = {
        EventType.STORE_FIRST_SEEN.value: "🆕",
        EventType.STORE_VERSION_CHANGED.value: "⬆️",
        EventType.STORE_METADATA_CHANGED.value: "📝",
        EventType.STORE_DISAPPEARED.value: "⚠️",
        "library_version_changed": "🚀",
        "library_check_failed": "🚨",
        "library_check_recovered": "✅",
        "source_degraded": "⚠️",
        "source_cooldown": "⏸️",
        "source_half_open": "🧪",
        "source_blocked": "🛑",
        "source_recovered": "✅",
        "source_disabled": "⏹️",
        "source_maintenance": "🛠️",
        "report_failed": "📧",
        "heat_auth_expired": "🔑",
    }.get(event_type, "🔔")
    source_health_event = event_type.startswith("source_")
    subject = payload.get("source_name") if source_health_event else payload.get("name", "未知")
    lines = [f"{icon} {EVENT_NAMES.get(event_type, '软件动态')}", "", f"{'来源' if source_health_event else '名称'}：{subject or '未知'}"]
    if payload.get("publisher"):
        lines.append(f"开发商：{payload['publisher']}")
    if event_type in {EventType.STORE_VERSION_CHANGED.value, "library_version_changed"}:
        lines.append(f"版本：{payload.get('old_version') or '未知'} → {payload.get('new_version') or '未知'}")
    elif payload.get("new_version"):
        lines.append(f"版本：{payload['new_version']}")
    if event_type == "library_check_failed":
        lines.append(f"连续失败：{payload.get('failure_count') or 0} 次")
        if payload.get("error"):
            lines.append(f"错误：{str(payload['error'])[:500]}")
    elif event_type == "library_check_recovered":
        lines.append(f"此前连续失败：{payload.get('failure_count') or 0} 次")
    elif event_type == "report_failed":
        if payload.get("error"):
            lines.append(f"错误：{str(payload['error'])[:500]}")
    elif source_health_event:
        if payload.get("old_status") or payload.get("new_status"):
            lines.append(f"状态：{payload.get('old_status') or '未知'} → {payload.get('new_status') or '未知'}")
        if payload.get("reason"):
            lines.append(f"原因：{str(payload['reason'])[:500]}")
        if payload.get("last_http_status") is not None:
            lines.append(f"HTTP：{payload['last_http_status']}")
        if payload.get("health_score") is not None:
            lines.append(f"健康分：{payload['health_score']}")
        if payload.get("cooldown_until"):
            lines.append(f"冷却至：{payload['cooldown_until']}")
    if payload.get("category"):
        lines.append(f"分类：{payload['category']}")
    if not source_health_event and event_type != "heat_auth_expired":
        lines.append(f"来源：{payload.get('source_name') or payload.get('source')}")
    lines.append(f"检测时间：{payload.get('detected_at', '')}")
    if payload.get("watch_rule"):
        lines.append(f"匹配规则：{payload['watch_rule']}")
    if event_type == "heat_auth_expired" and payload.get("message"):
        lines.append(payload["message"])
    if payload.get("detail_url"):
        lines.extend(["", f"来源详情：{payload['detail_url']}"])
    if payload.get("dashboard_url"):
        lines.append(f"雷达后台：{payload['dashboard_url']}")
    return "\n".join(lines)


def _feishu_signature(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


async def _send_feishu(client: httpx.AsyncClient, payload: dict[str, Any], config: dict[str, Any]) -> DeliveryResult:
    webhook_url = str(config.get("webhook_url") or "")
    if not webhook_url:
        raise ValueError("飞书 Webhook 地址不能为空")
    timestamp = int(time.time())
    body: dict[str, Any] = {"msg_type": "text", "content": {"text": format_text(payload)}}
    secret = str(config.get("secret") or "")
    if secret:
        body["timestamp"] = str(timestamp)
        body["sign"] = _feishu_signature(secret, timestamp)
    from app.services.url_safety import safe_post
    response = await safe_post(client, webhook_url, json=body)
    response.raise_for_status()
    data = response.json()
    code = data.get("code", data.get("StatusCode", 0))
    if code not in (0, "0", None):
        raise RuntimeError(f"飞书拒绝了消息：{data}")
    return DeliveryResult(response.status_code, response.text[:2000])


async def _send_telegram(client: httpx.AsyncClient, payload: dict[str, Any], config: dict[str, Any]) -> DeliveryResult:
    bot_token = str(config.get("bot_token") or "")
    chat_id = str(config.get("chat_id") or "")
    if not bot_token or not chat_id:
        raise ValueError("Telegram Bot Token 和 Chat ID 不能为空")
    response = await client.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json={"chat_id": chat_id, "text": format_text(payload), "link_preview_options": {"is_disabled": True}},
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram 拒绝了消息：{data}")
    return DeliveryResult(response.status_code, response.text[:2000])


async def _send_ntfy(client: httpx.AsyncClient, payload: dict[str, Any], config: dict[str, Any]) -> DeliveryResult:
    server_url = str(config.get("server_url") or "https://ntfy.sh").rstrip("/")
    topic = str(config.get("topic") or "")
    if not topic:
        raise ValueError("ntfy Topic 不能为空")
    headers: dict[str, str] = {}
    if config.get("token"):
        headers["Authorization"] = f"Bearer {config['token']}"
    body: dict[str, Any] = {
        "topic": topic,
        "title": _message_title(payload),
        "message": format_text(payload),
        "priority": int(config.get("priority") or 3),
        "tags": ["package" if payload.get("event_type") == EventType.STORE_FIRST_SEEN.value else "arrow_up"],
    }
    if payload.get("detail_url"):
        body["click"] = payload["detail_url"]
    from app.services.url_safety import safe_post
    response = await safe_post(client, server_url, headers=headers, json=body)
    response.raise_for_status()
    return DeliveryResult(response.status_code, response.text[:2000])


async def _send_webhook(client: httpx.AsyncClient, payload: dict[str, Any], config: dict[str, Any], settings: Settings) -> DeliveryResult:
    url = str(config.get("url") or "")
    if not url:
        raise ValueError("Webhook URL 不能为空")
    # Reuse the SSRF guard so a misconfigured webhook cannot target private
    # networks, loopback or cloud metadata endpoints.
    from app.services.url_safety import UnsafeSourceUrl, assert_post_connect_safe, ensure_safe_source_url, same_origin

    await ensure_safe_source_url(url)
    timestamp = str(int(time.time()))
    delivery_id = str(payload.get("event_id") or payload.get("monitor_event_id") or payload.get("check_id") or hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24])
    body = {"type": "pc_software_radar.event", "version": "1", "delivery_id": delivery_id, "created_at": timestamp, "data": payload}
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-Radar-Timestamp": timestamp, "X-Radar-Delivery": delivery_id}
    if config.get("bearer_token"):
        headers["Authorization"] = f"Bearer {config['bearer_token']}"
    signing_secret = str(config.get("signing_secret") or settings.webhook_signing_secret or "")
    if signing_secret:
        signature = hmac.new(signing_secret.encode("utf-8"), timestamp.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
        headers["X-Radar-Signature"] = f"v1={signature}"
    # Manual redirect following: every hop must re-pass the SSRF guard. The
    # shared client runs with follow_redirects=True, which would otherwise
    # carry the signed POST body to whatever host a 30x points at without any
    # re-validation — the pre-checks below only screened the ORIGINAL URL.
    current = url
    redirects_left = WEBHOOK_MAX_REDIRECTS
    while True:
        await ensure_safe_source_url(current)
        response = await client.post(current, headers=headers, content=raw, follow_redirects=False)
        await assert_post_connect_safe(current)
        if response.status_code not in {301, 302, 303, 307, 308} or not response.headers.get("location"):
            break
        if redirects_left <= 0:
            await response.aclose()
            raise ValueError("Webhook 重定向次数过多")
        redirects_left -= 1
        target = urljoin(str(response.url), response.headers["location"])
        await response.aclose()
        if not same_origin(current, target):
            raise UnsafeSourceUrl("Webhook 跨来源重定向，已拒绝转发凭据")
        current = target
    response.raise_for_status()
    return DeliveryResult(response.status_code, response.text[:2000])


async def send_channel_config(
    channel_type: str,
    config: dict[str, Any],
    payload: dict[str, Any],
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> DeliveryResult:
    settings = settings or get_settings()
    owns_client = client is None
    if client is None:
        from app.services.url_safety import PublicNetworkTransport
        client = httpx.AsyncClient(timeout=settings.request_timeout_seconds, follow_redirects=True, transport=PublicNetworkTransport(), trust_env=False)
    try:
        if channel_type == ChannelType.FEISHU.value:
            return await _send_feishu(client, payload, config)
        if channel_type == ChannelType.TELEGRAM.value:
            return await _send_telegram(client, payload, config)
        if channel_type == ChannelType.NTFY.value:
            return await _send_ntfy(client, payload, config)
        if channel_type == ChannelType.WEBHOOK.value:
            return await _send_webhook(client, payload, config, settings)
        raise ValueError(f"未知通知渠道：{channel_type}")
    finally:
        if owns_client:
            await client.aclose()


async def send_channel(
    channel: str,
    payload: dict[str, Any],
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> DeliveryResult:
    settings = settings or get_settings()
    return await send_channel_config(
        channel, environment_channel_config(channel, settings), payload, settings=settings, client=client
    )


def environment_channel_config(channel_type: str, settings: Settings) -> dict[str, Any]:
    if channel_type == "feishu":
        return {"webhook_url": settings.feishu_webhook_url, "secret": settings.feishu_secret}
    if channel_type == "telegram":
        return {"bot_token": settings.telegram_bot_token, "chat_id": settings.telegram_chat_id}
    if channel_type == "ntfy":
        return {
            "server_url": settings.ntfy_server_url,
            "topic": settings.ntfy_topic,
            "token": settings.ntfy_token,
            "priority": settings.ntfy_priority,
        }
    if channel_type == "webhook":
        return {"url": settings.generic_webhook_url, "bearer_token": settings.generic_webhook_bearer_token, "signing_secret": settings.webhook_signing_secret}
    raise ValueError(f"未知通知渠道：{channel_type}")


def _per_row_send_budget_seconds(settings: Settings) -> float:
    # 单行发送的最坏耗时：httpx 标量超时作用于 connect/read/write/pool 各阶段
    # （现实上界按其中两段串行计），webhook 渠道手动跟随重定向每跳按完整预算
    # 计，另加 DB 往返与 SSRF/DNS 探测裕量。
    per_request = settings.request_timeout_seconds * 2
    return min(settings.notification_send_timeout_seconds, (WEBHOOK_MAX_REDIRECTS + 1) * per_request) + settings.notification_send_delay_seconds + 5.0


def _claim_stale_after_seconds(settings: Settings, position: int) -> float:
    # 批内第 position 行（0 起）的 crash 残留判定死线：批是串行发送的，行 i
    # 最坏要等前 i 行各自耗尽预算后才轮到它，死线必须随批内位置线性放宽，
    # 否则第二个 claimer（notify-once CLI 或双 notifier）会把正在发送的行
    # 当 crash 残留重发。
    return (position + 1) * _per_row_send_budget_seconds(settings) + 60.0


async def _claim_due(settings: Settings, *, newest: bool = False, excluded_ids: set[str] | None = None, attempts: dict[str, int] | None = None) -> list[str]:
    from app.db import SessionLocal

    now = utcnow()
    async with SessionLocal() as session:
        statement = (
            select(NotificationOutbox)
            .where(
                or_(
                    # Fresh work: due pending/retry rows.
                    and_(
                        NotificationOutbox.status.in_([NotificationStatus.PENDING, NotificationStatus.RETRY]),
                        NotificationOutbox.next_attempt_at <= now,
                    ),
                    # Crash recovery: a claimed row sits in SENDING with
                    # next_attempt_at as its position-aware stale marker
                    # (see _claim_stale_after_seconds). Without this branch
                    # a notifier killed between the claim commit and the
                    # result commit leaves rows in SENDING forever — never
                    # retried, never dead-lettered, silently lost.
                    and_(
                        NotificationOutbox.status == NotificationStatus.SENDING,
                        or_(
                            NotificationOutbox.next_attempt_at.is_(None),
                            NotificationOutbox.next_attempt_at <= now,
                        ),
                    ),
                )
            )
            .where(NotificationOutbox.id.not_in(excluded_ids or set()))
            .order_by(NotificationOutbox.created_at.desc() if newest else NotificationOutbox.created_at.asc(), NotificationOutbox.id)
            .limit(settings.notification_batch_size)
            .with_for_update(skip_locked=True)
        )
        rows = list((await session.scalars(statement)).all())
        ids: list[str] = []
        # 死线按批内位置线性放宽：串行投递下行 i 的合法在途时长包含前 i 行
        # 的全部预算（_claim_stale_after_seconds），固定死线会把在途行误判
        # 成 crash 残留。
        for position, row in enumerate(rows):
            row.status = NotificationStatus.SENDING
            row.attempt_count += 1
            row.next_attempt_at = now + timedelta(seconds=_claim_stale_after_seconds(settings, position))
            ids.append(row.id)
            if attempts is not None:
                attempts[row.id] = row.attempt_count
        await session.commit()
        return ids


async def _complete_outbox_row(
    session: AsyncSession, notification_id: str, expected_attempts: int, values: dict[str, Any]
) -> bool:
    # CAS 落结果（镜像 tasks.complete_task 惯例）：只有该行仍是本 claim
    # （status=SENDING 且 attempt_count 未被二次领取递增）时才允许写
    # SENT/RETRY/DEAD，后完成者不得覆盖先完成者——否则一封已送达的通知
    # 可能被另一方的失败结果标成 DEAD 而被人工重试三发。
    # no_autoflush 与 synchronize_session=False 同 complete_task：防止任何
    # 会话内残留变更抢在 WHERE 生效前落库，使守护形同虚设。
    with session.no_autoflush:
        claim = await session.execute(
            update(NotificationOutbox)
            .where(
                NotificationOutbox.id == notification_id,
                NotificationOutbox.status == NotificationStatus.SENDING,
                NotificationOutbox.attempt_count == expected_attempts,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
    won = bool(claim.rowcount)
    if won:
        await session.commit()
    else:
        await session.rollback()
    return won


async def process_pending_once(settings: Settings | None = None) -> dict[str, int]:
    from app.db import SessionLocal

    settings = settings or get_settings()
    if not settings.notifications_enabled:
        return {"claimed": 0, "sent": 0, "failed": 0, "dead": 0, "lost": 0}
    result = {"claimed": 0, "sent": 0, "failed": 0, "dead": 0, "lost": 0}
    started = time.monotonic()
    seen: set[str] = set()
    single = settings.model_copy(update={"notification_batch_size": 1})
    from app.services.url_safety import PublicNetworkTransport
    async with httpx.AsyncClient(timeout=settings.request_timeout_seconds, follow_redirects=True, transport=PublicNetworkTransport(), trust_env=False) as client:
        for position in range(max(1, settings.notification_batch_size)):
            if position and time.monotonic() - started >= settings.notification_batch_max_seconds:
                break
            attempts: dict[str, int] = {}
            # Alternate newest and oldest. New discoveries bypass an old
            # backlog; half the slots still drain old work. Claim just in time
            # so a slow provider cannot lock a hundred unattempted messages.
            ids = await _claim_due(single, newest=position % 2 == 0, excluded_ids=seen, attempts=attempts)
            if not ids:
                break
            notification_id = ids[0]
            seen.add(notification_id)
            result["claimed"] += 1
            async with SessionLocal() as session:
                row = await session.get(NotificationOutbox, notification_id)
                if row is None:
                    continue
                # 归属门：人工 /notifications/{id}/retry 重置或 crash 恢复
                # 重领可能已把行接走，此刻再发必然重复投递，直接放弃本 claim。
                if row.status != NotificationStatus.SENDING or row.attempt_count != attempts.get(notification_id):
                    continue
                # claim 时的 attempt_count 快照：下方 CAS 用它证明行没有被
                # 二次领取（二次领取会把它 +1）。
                expected_attempts = row.attempt_count
                if (row.payload_json or {}).get("source") in RETIRED_SOURCE_KEYS:
                    won = await _complete_outbox_row(session, row.id, expected_attempts, {
                        "status": NotificationStatus.DEAD,
                        "last_error": "source retired: delivery suppressed; historical payload retained",
                    })
                    result["dead" if won else "lost"] += 1
                    continue
                try:
                    if row.channel_id:
                        channel = await session.get(NotificationChannel, row.channel_id)
                        if channel is None or not channel.is_enabled:
                            raise RuntimeError("通知渠道已删除或停用")
                        if not await subscription_delivery_allowed(
                                session, channel.created_by_api_key_id, channel.workspace_id, settings):
                            won = await _complete_outbox_row(session, row.id, expected_attempts, {
                                "status": NotificationStatus.DEAD,
                                "last_error": "API subscription credential expired, disabled or unauthorized",
                            })
                            result["dead" if won else "lost"] += 1
                            continue
                        if channel.created_by_api_key_id:
                            # Recheck the current rule at send time as well:
                            # historical queue rows or older producers may
                            # have routed through a workspace-wide rule.
                            rules = (await session.scalars(select(WatchRule).where(
                                WatchRule.workspace_id == channel.workspace_id,
                                WatchRule.created_by_api_key_id == channel.created_by_api_key_id,
                                WatchRule.is_enabled.is_(True)))).all()
                            event = await session.get(DiscoveryEvent, row.event_id) if row.event_id else None
                            listing = await session.get(StoreListing, event.listing_id) if event else None
                            if not event or not listing or not any(
                                    channel.id in (rule.channel_ids or []) and rule_matches(rule, event, listing)
                                    for rule in rules):
                                won = await _complete_outbox_row(session, row.id, expected_attempts, {
                                    "status": NotificationStatus.DEAD,
                                    "last_error": "API subscription no longer matches the queued event",
                                })
                                result["dead" if won else "lost"] += 1
                                continue
                        config = json.loads(decrypt_secret(channel.config_encrypted, settings))
                        channel_type = channel.channel_type.value
                    else:
                        channel_type = row.channel
                        config = environment_channel_config(channel_type, settings)
                    delivery = await asyncio.wait_for(
                        send_channel_config(channel_type, config, row.payload_json, settings=settings, client=client),
                        timeout=min(settings.notification_send_timeout_seconds, _per_row_send_budget_seconds(settings)),
                    )
                    values = {
                        "status": NotificationStatus.SENT,
                        "sent_at": utcnow(),
                        "response_code": delivery.status_code,
                        "last_error": None,
                    }
                except Exception as exc:
                    logger.exception("notification delivery failed id=%s channel=%s", row.id, row.channel)
                    values = {"last_error": (str(exc) or type(exc).__name__)[:4000]}
                    if row.attempt_count >= settings.notification_max_attempts:
                        values["status"] = NotificationStatus.DEAD
                    else:
                        delay = min(
                            settings.notification_retry_base_seconds * (2 ** max(row.attempt_count - 1, 0)),
                            settings.notification_retry_max_seconds,
                        )
                        values["status"] = NotificationStatus.RETRY
                        values["next_attempt_at"] = utcnow() + timedelta(seconds=delay)
                # 结果全走 Core UPDATE 的 CAS 写，不做 ORM 结果性赋值：输掉
                # 竞争时内存对象上的覆盖写不会出现在数据库里。
                if await _complete_outbox_row(session, row.id, expected_attempts, values):
                    if values["status"] == NotificationStatus.SENT:
                        result["sent"] += 1
                    elif values["status"] == NotificationStatus.RETRY:
                        result["failed"] += 1
                    else:
                        result["dead"] += 1
                else:
                    # 回滚会把 session 内的行对象整体过期（rollback 不受
                    # expire_on_commit 豁免），这里只用循环变量取 id，避免
                    # 触发过期属性的同步懒加载。
                    logger.warning("notification claim lost id=%s", notification_id)
                    result["lost"] += 1
            if settings.notification_send_delay_seconds > 0:
                await asyncio.sleep(settings.notification_send_delay_seconds)
    return result


async def notification_worker_loop() -> None:
    settings = get_settings()
    from app.db import init_db
    from app.services.heartbeat import heartbeat_context

    await init_db()
    logger.info("notification worker started; env_channels=%s", settings.enabled_notification_channels())
    progress: dict[str, Any] = {}
    async with heartbeat_context("notifier", lane="delivery", metadata=progress):
        while True:
            progress["last_poll_at"] = utcnow().isoformat()
            progress["batch_deadline_at"] = (utcnow() + timedelta(
                seconds=settings.notification_batch_max_seconds + _per_row_send_budget_seconds(settings) + 30
            )).isoformat()
            try:
                stats = await process_pending_once(settings)
                if stats["claimed"]:
                    logger.info("notification delivery stats=%s", stats)
            except Exception:
                logger.exception("notification worker iteration failed")
            finally:
                progress["last_batch_finished_at"] = utcnow().isoformat()
                progress["batch_deadline_at"] = None
            await asyncio.sleep(settings.notification_poll_seconds)


async def send_test_notifications(settings: Settings | None = None) -> dict[str, str]:
    settings = settings or get_settings()
    channels = settings.enabled_notification_channels()
    if not channels:
        return {"status": "no_channels_configured"}
    payload = test_payload(settings)
    results: dict[str, str] = {}
    from app.services.url_safety import PublicNetworkTransport
    async with httpx.AsyncClient(timeout=settings.request_timeout_seconds, follow_redirects=True, transport=PublicNetworkTransport(), trust_env=False) as client:
        for channel in channels:
            try:
                await send_channel_config(
                    channel, environment_channel_config(channel, settings), payload, settings=settings, client=client
                )
                results[channel] = "sent"
            except Exception as exc:
                results[channel] = f"failed: {exc}"
    return results


def test_payload(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "event_id": "test",
        "event_type": EventType.STORE_VERSION_CHANGED.value,
        "source": "test",
        "source_name": "测试数据源",
        "store_item_id": "test-app",
        "software_id": None,
        "name": "PC Software Radar 通知测试",
        "publisher": "Your Company",
        "category": "测试",
        "old_version": "1.0.0",
        "new_version": "1.1.0",
        "store_date": None,
        "detected_at": utcnow().isoformat(),
        "detail_url": settings.dashboard_base_url,
        "dashboard_url": settings.dashboard_base_url,
        "changed_fields": ["version_claimed"],
    }
