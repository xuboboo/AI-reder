from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.collectors.base import BaseCollector, CollectedItem, SourceHTTPError
from app.config import Settings
from app.models import SourceHealthStatus, SourceProbeType, SourceState
from app.services import source_health
from app.services.source_health import (
    _probe_once,
    format_source_error,
    parse_retry_after,
    prepare_source_run,
    record_source_failure,
    record_source_success,
)


class DummyCollector(BaseCollector):
    source = "dummy"

    @property
    def request_delay_seconds(self) -> float:
        return 0

    async def collect(self):
        return []


class FakeSession:
    def __init__(self, state: SourceState):
        self.state = state
        self.added = []

    async def get(self, model, key):
        return self.state if key == self.state.source else None

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        return None

    async def scalar(self, statement):
        return self.state


def test_retry_after_supports_seconds_and_http_date():
    now = datetime(2026, 8, 6, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("120", now) == 120
    assert parse_retry_after("Thu, 06 Aug 2026 00:02:00 GMT", now) == 120
    assert parse_retry_after("invalid", now) is None


@pytest.mark.asyncio
async def test_collector_surfaces_rate_limit_without_retrying():
    settings = Settings(respect_robots=False, max_retries=3)
    collector = DummyCollector(settings=settings)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "90"}, text="rate limited", request=request)

    await collector.client.aclose()
    collector.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(SourceHTTPError) as info:
        await collector.fetch("https://example.test/list")
    assert info.value.kind == "rate_limit"
    assert info.value.retry_after_seconds == 90
    assert calls == 1
    await collector.client.aclose()


@pytest.mark.asyncio
async def test_shared_cooldown_gate_blocks_collection():
    settings = Settings(
        notifications_enabled=False,
        tencent_enabled=True,
        source_health_429_base_seconds=60,
        source_health_max_cooldown_seconds=600,
        source_health_jitter_ratio=0,
    )
    state = SourceState(
        source="tencent",
        health_status=SourceHealthStatus.HEALTHY,
        base_rpm_limit=30,
        current_rpm_limit=30,
        base_concurrency=2,
        current_concurrency=2,
        policy_json={"failure_threshold": 3, "success_threshold": 2},
    )
    session = FakeSession(state)
    error = SourceHTTPError(
        "HTTP 429",
        kind="rate_limit",
        url="https://pc.qq.com/",
        status_code=429,
        retry_after_seconds=120,
        retry_after_raw="120",
    )
    await record_source_failure(session, state, error, probe_type=SourceProbeType.COLLECTION, settings=settings)
    assert state.health_status == SourceHealthStatus.COOLDOWN
    assert state.cooldown_until is not None
    assert state.cooldown_until > datetime.now(timezone.utc) + timedelta(seconds=100)

    state2, permit = await prepare_source_run(session, "tencent", settings=settings)
    assert state2.health_status == SourceHealthStatus.COOLDOWN
    assert permit.allowed is False
    assert permit.reason == "source cooldown"


@pytest.mark.asyncio
async def test_half_open_success_moves_to_gradual_recovery():
    settings = Settings(notifications_enabled=False, source_health_success_threshold=1, source_health_recovery_ratios=[0.1, 0.3, 0.6, 1.0])
    state = SourceState(
        source="tencent",
        health_status=SourceHealthStatus.HALF_OPEN,
        base_rpm_limit=30,
        current_rpm_limit=3,
        base_concurrency=4,
        current_concurrency=1,
        recovery_stage=0,
        policy_json={"success_threshold": 1},
    )
    session = FakeSession(state)
    await record_source_success(
        session,
        state,
        probe_type=SourceProbeType.BUSINESS,
        parsed_records=10,
        settings=settings,
    )
    assert state.health_status == SourceHealthStatus.DEGRADED
    assert 0 < state.current_rpm_limit < state.base_rpm_limit


@pytest.mark.asyncio
async def test_microsoft_detail_channel_failure_is_exposed_without_main_api_failure(monkeypatch):
    settings = Settings(
        respect_robots=False,
        microsoft_probe_ids="aaaaaaaaaaaa,bbbbbbbbbbbb",
        microsoft_request_delay_seconds=0,
    )
    requested: list[str] = []

    class _Collector:
        def __init__(self, **kwargs):
            self.network_time_seconds = 0.01

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def products_url(self, ids):
            return "https://displaycatalog.test/products?bigIds=" + ",".join(ids)

        async def fetch(self, url):
            requested.append(url)
            if "displaycatalog.test" in url:
                return type("Response", (), {"status_code": 200, "text": '{"Products":[]}', "url": url})()
            raise SourceHTTPError(
                "HTTP 403 from apps.microsoft.com",
                kind="blocked",
                url=url,
                status_code=403,
            )

        def parse_products_payload(self, text, page_url):
            return {}

        def parse_detail_page(self, html, detail_url, base):
            raise AssertionError("403 detail response must not reach parser")

    monkeypatch.setattr(source_health, "COLLECTOR_TYPES", {"microsoft": _Collector})
    status, records, latency, meta = await _probe_once("microsoft", {}, settings)

    assert status == 200
    assert records == 0
    assert latency == pytest.approx(10)
    assert meta["detail_channel_success"] is False
    assert "403" in meta["detail_channel_error"]
    assert requested[0].startswith("https://displaycatalog.test/products")
    assert requested[1].startswith("https://apps.microsoft.com/detail/")


    assert format_source_error(TimeoutError()) == "TimeoutError"
    assert format_source_error(httpx.ConnectError("")) == "ConnectError"
    assert format_source_error(httpx.ReadTimeout("timed out")) == "ReadTimeout: timed out"


@pytest.mark.asyncio
async def test_record_source_failure_surfaces_exception_class():
    settings = Settings(notifications_enabled=False, source_health_jitter_ratio=0)
    state = SourceState(
        source="tencent",
        health_status=SourceHealthStatus.HEALTHY,
        base_rpm_limit=30,
        current_rpm_limit=30,
        base_concurrency=2,
        current_concurrency=2,
        policy_json={"failure_threshold": 3, "success_threshold": 2},
    )
    session = FakeSession(state)

    await record_source_failure(session, state, TimeoutError(), probe_type=SourceProbeType.BUSINESS, settings=settings)
    assert state.last_error == "TimeoutError"
    assert "TimeoutError" in state.last_transition_reason
    assert session.added[-1].error == "TimeoutError"

    await record_source_failure(session, state, httpx.ConnectError(""), probe_type=SourceProbeType.BUSINESS, settings=settings)
    assert state.last_error == "ConnectError"
