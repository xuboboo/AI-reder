"""Offline reproductions for the 2026-10-26 audit; no live service writes."""
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from openpyxl import load_workbook

from app.config import Settings
from app.services.notifications import send_channel_config
from app.services.url_safety import UnsafeSourceUrl, safe_get
from app.timeutil import utcnow


@pytest.mark.parametrize("channel,config", [
    ("feishu", {"webhook_url": "http://127.0.0.1/admin"}),
    ("ntfy", {"server_url": "http://169.254.169.254/", "topic": "test"}),
])
async def test_notification_private_target_never_reaches_transport(channel, config):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"code": 0})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UnsafeSourceUrl):
            await send_channel_config(channel, config, {}, settings=Settings(_env_file=None), client=client)
    assert not calls


async def test_webhook_redirect_must_not_forward_credentials_to_other_origin(monkeypatch):
    monkeypatch.setattr("app.services.url_safety.ensure_safe_source_url", AsyncMock())
    monkeypatch.setattr("app.services.url_safety.assert_post_connect_safe", AsyncMock())
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(307, headers={"location": "https://other.test/hook"})
        return httpx.Response(200)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UnsafeSourceUrl):
            await send_channel_config("webhook", {"url": "https://original.test/hook", "bearer_token": "test-only"}, {}, settings=Settings(_env_file=None), client=client)
    assert len(calls) == 1


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self):
        self.reads = 0
        self.closed = False
    async def __aiter__(self):
        for _ in range(10):
            self.reads += 1
            yield b"x" * 1024
    async def aclose(self):
        self.closed = True


async def test_safe_get_stops_reading_at_response_budget():
    stream = ChunkStream()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=stream))) as client:
        with pytest.raises(ValueError, match="大小限制"):
            await safe_get(client, "https://93.184.216.34/", max_response_bytes=1500)
    assert stream.reads < 10
    assert stream.closed


async def test_safe_get_small_response_remains_readable():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"version": "1.2"}))) as client:
        response = await safe_get(client, "https://93.184.216.34/", max_response_bytes=100)
    assert response.json() == {"version": "1.2"}


@pytest.fixture
def main_module(monkeypatch):
    from app import main
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_secret_key="audit-page-only-" + "x" * 48))
    return main


async def test_unknown_urls_share_one_metrics_series(main_module):
    from app.metrics import HTTP_REQUESTS
    app = FastAPI()
    app.middleware("http")(main_module.security_and_observability)
    paths = [f"/audit-nonexistent/{i}" for i in range(4)]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in paths:
            assert (await client.get(path)).status_code == 404
        for method in ["AUDIT0", "AUDIT1"]:
            assert (await client.request(method, paths[0])).status_code == 404
    labels = {s.labels.get("path") for metric in HTTP_REQUESTS.collect() for s in metric.samples}
    assert not set(paths).intersection(labels)
    assert "__unmatched__" in labels
    methods = {s.labels.get("method") for metric in HTTP_REQUESTS.collect() for s in metric.samples}
    assert "__other__" in methods
    assert not {"AUDIT0", "AUDIT1"}.intersection(methods)


async def test_revoked_cookie_can_reach_login(main_module, db_session, monkeypatch):
    from conftest import make_user, make_workspace
    from app.security import COOKIE_NAME, create_access_token
    workspace = await make_workspace(db_session)
    user = await make_user(db_session, workspace)
    token = create_access_token(user, main_module.settings)
    user.token_version = (user.token_version or 0) + 1
    await db_session.commit()
    @asynccontextmanager
    async def session_factory():
        yield db_session
    monkeypatch.setattr(main_module, "SessionLocal", session_factory)
    app = FastAPI()
    app.add_api_route("/login", main_module.login_page)
    app.add_api_route("/", main_module.dashboard)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", cookies={COOKIE_NAME: token}) as client:
        assert (await client.get("/login")).status_code == 200
        response = await client.get("/")
        assert response.status_code == 302
        assert response.headers["location"] == "/login"


async def test_heat_export_keeps_untrusted_name_as_text(db_session, monkeypatch):
    from app import heat_api
    from app.models import SoftwareHeatSnapshot
    now = utcnow()
    run = SimpleNamespace(id="audit-run", started_at=now)
    row = SoftwareHeatSnapshot(run_id=run.id, workspace_id="audit", software_id="", keyword="=1+1", monthly_pv=5, status="ok", batch_no=1, created_at=now)
    monkeypatch.setattr(heat_api, "latest_completed_run", AsyncMock(return_value=run))
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))
    response = await heat_api.export_heat_excel(user=SimpleNamespace(workspace_id="audit"), session=session)
    workbook = load_workbook(BytesIO(response.body), data_only=False)
    try:
        cell = workbook.active["B3"]
        assert cell.data_type == "s"
        assert cell.value == "=1+1"
    finally:
        workbook.close()


async def test_safe_get_decodes_compressed_response_once():
    import gzip
    body = b'{"version":"1.2"}'
    def handler(request):
        return httpx.Response(200, content=gzip.compress(body), headers={"content-encoding": "gzip", "content-type": "application/json"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await safe_get(client, "https://93.184.216.34/", max_response_bytes=100)
    assert response.content == body
    assert response.json()["version"] == "1.2"


def test_concurrent_identical_snapshots_use_independent_temporary_files(tmp_path, monkeypatch):
    import gzip
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.services import snapshots
    monkeypatch.setattr(snapshots, "get_settings", lambda: SimpleNamespace(snapshot_dir=tmp_path))
    real_open = gzip.open
    barrier = Barrier(2)
    def concurrent_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        barrier.wait(timeout=10)
        return handle
    monkeypatch.setattr(snapshots.gzip, "open", concurrent_open)
    body = b"snapshot contents" * 1024
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(snapshots.store_snapshot, "audit", body) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert results[0] == results[1]
    with real_open(results[0].path, "rb") as handle:
        assert handle.read() == body
    assert not list(tmp_path.rglob("*.tmp"))
    monkeypatch.setattr(snapshots.gzip, "open", real_open)
    def winner_published_before_replace(temporary, target):
        target.write_bytes(temporary.read_bytes())
        raise PermissionError("destination temporarily held by concurrent publisher")
    monkeypatch.setattr(snapshots.Path, "replace", winner_published_before_replace)
    winner = snapshots.store_snapshot("audit", b"another complete snapshot")
    with real_open(winner.path, "rb") as handle:
        assert handle.read() == b"another complete snapshot"
    def genuinely_denied(temporary, target):
        raise PermissionError("no published destination")
    monkeypatch.setattr(snapshots.Path, "replace", genuinely_denied)
    with pytest.raises(PermissionError):
        snapshots.store_snapshot("audit", b"must not hide a real permission failure")
    assert not list(tmp_path.rglob("*.tmp"))


async def test_dns_rebinding_is_blocked_before_loopback_receives_request():
    from tools.audit_20261026_probes import dns_probe
    result = await dns_probe()
    assert result["blocked"]
    assert not result["loopback_received_request"]


async def test_concurrent_quota_counts_every_request():
    from tools.audit_20261026_probes import quota_probe
    result = await quota_probe()
    assert sorted(result["allowed"]) == [False, True]
    assert result["stored_count"] == 2


async def test_transport_connects_to_validated_numeric_ip(monkeypatch):
    import asyncio
    from app.services.url_safety import _PublicNetworkBackend
    backend = SimpleNamespace(connect_tcp=AsyncMock(return_value=object()))
    lookup = AsyncMock(return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    await _PublicNetworkBackend(backend).connect_tcp("original.test", 443, timeout=2)
    assert backend.connect_tcp.call_args.args == ("93.184.216.34", 443)
    assert lookup.await_count == 1


async def test_pinned_transport_preserves_tls_hostname_and_http_host(monkeypatch):
    import asyncio
    from app.services.url_safety import PublicNetworkTransport, _PublicNetworkBackend
    class Stream:
        hostname = None
        written = b""
        async def read(self, max_bytes, timeout=None):
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK"
        async def write(self, data, timeout=None):
            self.written += data
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            self.hostname = server_hostname
            return self
        async def aclose(self):
            pass
        def get_extra_info(self, name):
            return None
    stream = Stream()
    lookup = AsyncMock(return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    transport = PublicNetworkTransport()
    backend = SimpleNamespace(connect_tcp=AsyncMock(return_value=stream))
    transport._pool._network_backend = _PublicNetworkBackend(backend)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        response = await client.get("https://original.test/probe")
    assert response.text == "OK"
    assert stream.hostname == "original.test"
    assert b"Host: original.test\r\n" in stream.written
