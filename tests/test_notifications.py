from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import Settings
from app.models import Base, DiscoveryEvent, EventType, NotificationOutbox, StoreListing
from app.services.notifications import (
    _feishu_signature,
    enqueue_event_notifications,
    format_text,
    send_channel,
    should_notify,
)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        notifications_enabled=True,
        generic_webhook_url="https://example.test/hook",
        notification_name_keywords=[],
        notification_source_allowlist=[],
    )


def make_listing() -> StoreListing:
    now = datetime.now(timezone.utc)
    return StoreListing(
        source="tencent",
        store_item_id="123",
        name="Example App",
        normalized_name="example app",
        publisher_claimed="Example Inc.",
        version_claimed="2.0.0",
        content_fingerprint="a" * 64,
        first_seen_at=now,
        last_seen_at=now,
        is_active=True,
        raw_metadata={},
    )


def make_event(listing: StoreListing) -> DiscoveryEvent:
    return DiscoveryEvent(
        listing=listing,
        listing_id=listing.id,
        event_type=EventType.STORE_VERSION_CHANGED,
        old_version="1.0.0",
        new_version="2.0.0",
        changed_fields=["version_claimed"],
    )


def test_format_text_contains_versions(settings: Settings) -> None:
    listing = make_listing()
    event = make_event(listing)
    payload = {
        "event_type": event.event_type.value,
        "name": listing.name,
        "publisher": listing.publisher_claimed,
        "old_version": event.old_version,
        "new_version": event.new_version,
        "source_name": "腾讯软件中心",
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    text = format_text(payload)
    assert "1.0.0 → 2.0.0" in text
    assert "Example App" in text


def test_filter_keywords(settings: Settings) -> None:
    listing = make_listing()
    event = make_event(listing)
    settings.notification_name_keywords = ["browser"]
    assert should_notify(event, listing, settings) is False
    settings.notification_name_keywords = ["example"]
    assert should_notify(event, listing, settings) is True


def test_feishu_signature_is_stable() -> None:
    assert _feishu_signature("secret", 1700000000) == _feishu_signature("secret", 1700000000)
    assert _feishu_signature("secret", 1700000000) != _feishu_signature("other", 1700000000)


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_without_duplicate_query(settings: Settings) -> None:
    listing = make_listing()
    event = make_event(listing)

    class FakeSession:
        def __init__(self):
            self.rows = []
            self.exists = False
        async def scalar(self, _statement):
            return "existing" if self.exists else None
        def add(self, row):
            self.rows.append(row)
            self.exists = True
        async def flush(self):
            return None

    session = FakeSession()
    assert await enqueue_event_notifications(session, event, listing, settings) == 1
    assert await enqueue_event_notifications(session, event, listing, settings) == 0
    assert len(session.rows) == 1


@pytest.mark.asyncio
async def test_generic_webhook_delivery(settings: Settings) -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["json"] = request.content.decode()
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    payload = {
        "event_type": EventType.STORE_FIRST_SEEN.value,
        "name": "Example App",
        "source_name": "测试",
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    # The SSRF guard resolves the host; mock it so the test stays offline.
    with patch("app.services.url_safety.ensure_safe_source_url", new=AsyncMock()):
        result = await send_channel("webhook", payload, settings, client)
    await client.aclose()
    assert result.status_code == 200
    assert "pc_software_radar.event" in captured["json"]
