from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import MonitorEvent, MonitoringCheck, NotificationChannel, NotificationOutbox, SoftwareLibraryItem, UpdateReviewCase, WatchRule


def _rule_matches(rule: WatchRule, item: SoftwareLibraryItem, payload: dict[str, object]) -> bool:
    if not rule.is_enabled:
        return False
    event_type = str(payload.get("event_type") or "")
    if rule.event_types and event_type not in rule.event_types:
        return False
    actual_source = str(payload.get("evidence_source") or payload.get("source") or "custom_library")
    if rule.sources and actual_source not in rule.sources and "custom_library" not in rule.sources:
        return False
    haystack = " ".join(filter(None, [item.name, item.publisher or "", " ".join(item.tags or []), item.official_url or ""])).casefold()
    if rule.keywords and not any(keyword.casefold() in haystack for keyword in rule.keywords):
        return False
    if rule.categories and not any(category.casefold() in haystack for category in rule.categories):
        return False
    return True


def _base_payload(item: SoftwareLibraryItem, settings: Settings) -> dict[str, object]:
    return {
        "source": "custom_library",
        "source_name": "自定义监控库",
        "name": item.name,
        "publisher": item.publisher,
        "category": "、".join(item.tags or []) or None,
        "detail_url": item.official_url,
        "dashboard_url": settings.dashboard_base_url.rstrip("/") + f"/#library?item={item.id}",
        "library_item_id": item.id,
    }


def build_monitor_payload(event: MonitorEvent, item: SoftwareLibraryItem, settings: Settings) -> dict[str, object]:
    payload = {
        **_base_payload(item, settings),
        "monitor_event_id": event.id,
        "event_type": "library_version_changed",
        "event_name": "监控库软件更新",
        "old_version": event.old_version,
        "new_version": event.new_version,
        "detected_at": event.created_at.isoformat(),
        "confidence": event.confidence,
    }
    payload.update(event.payload_json or {})
    return payload


async def _enqueue_payload(
    session: AsyncSession,
    *,
    item: SoftwareLibraryItem,
    event_key: str,
    payload: dict[str, Any],
    settings: Settings,
    include_environment_channels: bool = True,
) -> int:
    if not settings.notifications_enabled or not item.notify_on_update:
        return 0
    created = 0
    if include_environment_channels:
        for channel_type in settings.enabled_notification_channels():
            key = f"monitor:{event_key}:env:{channel_type}"
            if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
                continue
            session.add(NotificationOutbox(event_id=None, workspace_id=None, channel_id=None, channel_key=key, channel=channel_type, payload_json=payload))
            created += 1

    rules = list((await session.scalars(select(WatchRule).where(WatchRule.workspace_id == item.workspace_id, WatchRule.is_enabled.is_(True)))).all())
    channels = list((await session.scalars(select(NotificationChannel).where(NotificationChannel.workspace_id == item.workspace_id, NotificationChannel.is_enabled.is_(True)))).all())
    by_id = {channel.id: channel for channel in channels}
    queued: set[str] = set()
    for rule in rules:
        if not _rule_matches(rule, item, payload):
            continue
        selected = [by_id[channel_id] for channel_id in rule.channel_ids if channel_id in by_id] if rule.channel_ids else channels
        for channel in selected:
            if channel.id in queued:
                continue
            queued.add(channel.id)
            key = f"monitor:{event_key}:db:{channel.id}"
            if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
                continue
            session.add(
                NotificationOutbox(
                    event_id=None,
                    workspace_id=item.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json={**payload, "watch_rule": rule.name},
                )
            )
            created += 1
    return created


async def enqueue_monitor_event_notifications(
    session: AsyncSession,
    event: MonitorEvent,
    item: SoftwareLibraryItem,
    settings: Settings | None = None,
) -> int:
    settings = settings or get_settings()
    return await _enqueue_payload(
        session,
        item=item,
        event_key=event.id,
        payload=build_monitor_payload(event, item, settings),
        settings=settings,
    )


def build_review_payload(review: UpdateReviewCase, item: SoftwareLibraryItem, settings: Settings) -> dict[str, object]:
    return {
        **_base_payload(item, settings),
        "event_type": "review_pending",
        "event_name": "高风险更新等待复核",
        "review_id": review.id,
        "old_version": review.current_version,
        "new_version": review.proposed_version,
        "risk_score": review.risk_score,
        "severity": review.severity.value,
        "confidence": review.confidence,
        "evidence_source": review.selected_source_type,
        "source_name": review.selected_source_name,
        "source_url": review.selected_source_url,
        "detected_at": review.created_at.isoformat(),
        "dashboard_url": settings.dashboard_base_url.rstrip("/") + f"/?page=quality&review={review.id}",
    }


async def enqueue_review_required_notification(
    session: AsyncSession,
    review: UpdateReviewCase,
    item: SoftwareLibraryItem,
    settings: Settings | None = None,
) -> int:
    settings = settings or get_settings()
    return await _enqueue_payload(
        session,
        item=item,
        event_key=f"review:{review.id}",
        payload=build_review_payload(review, item, settings),
        settings=settings,
    )


async def enqueue_monitor_health_notification(
    session: AsyncSession,
    *,
    check: MonitoringCheck,
    item: SoftwareLibraryItem,
    event_type: str,
    error: str | None,
    failures: int,
    settings: Settings | None = None,
) -> int:
    settings = settings or get_settings()
    if not settings.notify_monitor_failures:
        return 0
    recovered = event_type == "library_check_recovered"
    payload: dict[str, Any] = {
        **_base_payload(item, settings),
        "event_type": event_type,
        "event_name": "监控恢复" if recovered else "监控连续失败",
        "detected_at": (check.finished_at or check.created_at).isoformat(),
        "check_id": check.id,
        "failure_count": failures,
        "error": error,
        "new_version": item.current_version,
    }
    return await _enqueue_payload(
        session,
        item=item,
        event_key=f"check:{check.id}:{event_type}",
        payload=payload,
        settings=settings,
    )
