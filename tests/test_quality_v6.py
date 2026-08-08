from __future__ import annotations

import hashlib
import hmac
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.algorithms.evidence import CandidateObservation, fuse_observations
from app.algorithms.review import assess_update
from app.config import Settings
from app.services.notifications import send_channel_config


def test_low_risk_official_consensus_auto_passes():
    fusion = fuse_observations([
        CandidateObservation(source_type="official_json", source_name="官网", version="2.1.0", identity_score=0.99, source_url="https://vendor.example/update.json"),
        CandidateObservation(source_type="github_release", source_name="GitHub", version="2.1.0", identity_score=0.95, source_url="https://github.com/vendor/app/releases/tag/v2.1.0"),
    ])
    assessment = assess_update("2.0.4", "2.1.0", fusion)
    assert assessment.requires_review is False
    assert assessment.risk_score < 45


def test_conflicting_weak_large_jump_requires_review():
    fusion = fuse_observations([
        CandidateObservation(source_type="html", source_name="页面", version="9.0.0", identity_score=0.57, source_url="https://example.com/page"),
        CandidateObservation(source_type="catalog", source_name="目录", version="3.2.0", identity_score=0.72, source_url="https://store.example/item"),
    ])
    assessment = assess_update("1.4.0", fusion.selected.observation.version, fusion)
    assert assessment.requires_review is True
    assert assessment.severity in {"high", "critical"}
    assert any(row["code"] in {"large_major_jump", "weak_source", "credible_conflict"} for row in assessment.reasons)


@pytest.mark.asyncio
async def test_generic_webhook_is_hmac_signed():
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        captured["body"] = request.content
        return httpx.Response(200, text="ok")

    settings = Settings(webhook_signing_secret="global-secret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # The SSRF guard resolves the host; mock it so the test stays offline.
        with patch("app.services.url_safety.ensure_safe_source_url", new=AsyncMock()):
            result = await send_channel_config(
                "webhook",
                {"url": "https://receiver.example/hook", "signing_secret": "channel-secret"},
                {"event_id": "event-123", "name": "Example", "event_type": "library_version_changed"},
                settings=settings,
                client=client,
            )
    assert result.status_code == 200
    headers = captured["headers"]
    body = captured["body"]
    timestamp = headers["x-radar-timestamp"]
    expected = hmac.new(b"channel-secret", timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    assert headers["x-radar-signature"] == f"v1={expected}"
    assert headers["x-radar-delivery"] == "event-123"

from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.monitor_notifications import build_review_payload


def test_review_notification_has_deep_link_and_risk_context():
    item = SimpleNamespace(
        id="item-1",
        name="Example App",
        publisher="Example Ltd",
        tags=["开发工具"],
        official_url="https://example.com",
    )
    review = SimpleNamespace(
        id="review-1",
        current_version="1.0.0",
        proposed_version="9.0.0",
        risk_score=78,
        severity=SimpleNamespace(value="critical"),
        confidence=0.61,
        selected_source_type="html",
        selected_source_name="候选页面",
        selected_source_url="https://example.com/download",
        created_at=datetime(2026, 8, 6, tzinfo=timezone.utc),
    )
    settings = Settings(dashboard_base_url="https://radar.example")
    payload = build_review_payload(review, item, settings)
    assert payload["event_type"] == "review_pending"
    assert payload["risk_score"] == 78
    assert payload["dashboard_url"] == "https://radar.example/?page=quality&review=review-1"


from app.services.artifacts import public_artifact_metadata


def test_artifact_public_metadata_redacts_internal_storage_path():
    payload = public_artifact_metadata({"storage_path": "/app/data/artifacts/secret", "platform": "Windows"})
    assert "storage_path" not in payload
    assert payload["platform"] == "Windows"
