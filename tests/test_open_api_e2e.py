"""端到端：真实 uvicorn 子进程（app.main:app，独立空闲端口）+ 临时 SQLite。

覆盖任务验收清单的真实 HTTP 断言：无 key 401、伪造 key 401、合法 key 拿到
真实数据、分页边界、限流触发、错误封装、/openapi.json 可用；另验证证据
内容响应头在真实中间件链下不被覆盖、304 补偿扣减、增量游标、schema 裁剪
与本地 /docs。

绝不触碰 127.0.0.1:8000 的生产实例（独立端口 + 独立临时库）；密钥运行期
随机生成，不落任何可用凭据字面量，不 git 提交。
"""
from __future__ import annotations

import gzip
import hashlib
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("openapi-e2e")
    db_path = tmp / "e2e.sqlite3"
    snapshot_dir = tmp / "snapshots"
    random_signing = "e2e-signing-" + secrets.token_urlsafe(32)
    random_encrypt = secrets.token_urlsafe(32) + secrets.token_urlsafe(8)
    random_admin_password = "E2e" + secrets.token_urlsafe(12) + "-Aa1"
    env = os.environ.copy()
    # env 变量优先级高于 .env：显式钉死会影响行为的键，保证不依赖宿主 .env。
    env.update({
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}",
        "APP_SECRET_KEY": random_signing,
        "FIELD_ENCRYPTION_KEY": random_encrypt,
        "BOOTSTRAP_ADMIN_PASSWORD": random_admin_password,
        "BOOTSTRAP_WORKSPACE_SLUG": "default",
        "TRUSTED_HOSTS": '["*"]',
        "SNAPSHOT_DIR": str(snapshot_dir),
        "IMPORT_DIR": str(tmp / "imports"),
        "ARTIFACT_DIR": str(tmp / "artifacts"),
        "REPORT_DIR": str(tmp / "reports"),
        "ENVIRONMENT": "test",
        "METRICS_ENABLED": "false",
        "OPEN_API_RATE_LIMIT_PER_HOUR": "20",
        "OPEN_API_MAX_SUBSCRIPTIONS_PER_KEY": "3",
        "NOTIFICATIONS_ENABLED": "false",
    })
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = tmp / "uvicorn.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 120
            last_error = "no attempt"
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(
                        "uvicorn 提前退出：\n" + log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                    )
                try:
                    with httpx.Client(timeout=3, trust_env=False) as probe:
                        response = probe.get(f"{base}/api/v1/ping")
                    if response.status_code == 200:
                        break
                    last_error = f"ping {response.status_code}"
                except httpx.HTTPError as exc:
                    last_error = repr(exc)
                time.sleep(0.5)
            else:
                raise RuntimeError(f"uvicorn 未在期限内就绪（{last_error}）：\n" + log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            yield SimpleNamespace(base=base, tmp=tmp, db_path=db_path, snapshot_dir=snapshot_dir, log_path=log_path)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _connect(server) -> sqlite3.Connection:
    conn = sqlite3.connect(server.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _insert_key(server, name: str) -> tuple[str, str]:
    """Insert a catalog:read key; returns (raw_key, key_id)."""
    raw = "psr_" + secrets.token_urlsafe(36)
    key_id = name + "-key-id"
    with _connect(server) as conn:
        workspace_id = conn.execute("SELECT id FROM workspaces WHERE slug = 'default'").fetchone()[0]
        conn.execute(
            "INSERT INTO api_keys (id, workspace_id, name, prefix, key_hash, is_active, scopes, created_at)"
            " VALUES (?, ?, ?, ?, ?, 1, '[\"catalog:read\"]', CURRENT_TIMESTAMP)",
            (key_id, workspace_id, name, raw[:12], hashlib.sha256(raw.encode()).hexdigest()),
        )
        conn.commit()
    return raw, key_id


def _seed_catalog(server) -> dict[str, str]:
    """经服务端 create_all 建表后直接写目录数据 + 一份真实 gz 快照文件。"""
    entity_id, listing_id, event_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    body = b"<html>e2e snapshot page</html>"
    sha256 = hashlib.sha256(body).hexdigest()
    snapshot_dir = server.snapshot_dir / "tencent" / "2026" / "10" / "20"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = snapshot_dir / f"{sha256}.html.gz"
    snapshot_path.write_bytes(gzip.compress(body))
    evidence_id = "e2e-evidence-" + "0" * 28
    with _connect(server) as conn:
        conn.execute(
            "INSERT INTO software_entities (id, canonical_name, normalized_name, publisher, verification_status, confidence, first_seen_at, last_seen_at)"
            " VALUES (?, 'E2E 会议', 'e2e 会议', 'E2E 腾讯', 'candidate', 0.9, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (entity_id,),
        )
        conn.execute(
            "INSERT INTO store_listings (id, software_id, source, store_item_id, name, normalized_name, publisher_claimed, version_claimed, category, content_fingerprint, first_seen_at, last_seen_at, is_active, raw_metadata)"
            " VALUES (?, ?, 'tencent', 'e2e-100', 'E2E 会议', 'e2e 会议', 'E2E 腾讯', '1.0.0', '办公', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1, '{}')",
            (listing_id, entity_id, "e2" * 32),
        )
        conn.execute(
            "INSERT INTO evidence_snapshots (id, listing_id, source, url, fetched_at, http_status, content_type, sha256, storage_path, response_headers)"
            " VALUES (?, ?, 'tencent', 'https://sdi.example.com/e2e', CURRENT_TIMESTAMP, 200, 'text/html', ?, ?, '{}')",
            (evidence_id, listing_id, sha256, str(snapshot_path)),
        )
        conn.execute(
            "INSERT INTO discovery_events (id, listing_id, event_type, old_version, new_version, changed_fields, created_at, evidence_snapshot_id)"
            " VALUES (?, ?, 'STORE_FIRST_SEEN', NULL, '1.0.0', '[]', CURRENT_TIMESTAMP, ?)",
            (event_id, listing_id, evidence_id),
        )
        conn.commit()
    return {"entity": entity_id, "listing": listing_id, "event": event_id, "evidence": evidence_id, "sha256": sha256}


def _key_header(raw: str) -> dict[str, str]:
    return {"X-API-Key": raw}


def test_e2e_open_api_contract(server, monkeypatch):
    # Local contract traffic must stay local even when the host uses a proxy.
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        monkeypatch.setenv(name, 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    with httpx.Client(timeout=30, base_url=server.base, trust_env=False) as client:
        seeded = _seed_catalog(server)
        good_key, good_key_id = _insert_key(server, "e2e-good")
        rate_key, _rate_key_id = _insert_key(server, "e2e-rate")

        # 1) 无 key → 401 + 统一封装 + WWW-Authenticate。
        missing = client.get("/api/v1/open/meta")
        assert missing.status_code == 401
        assert missing.headers["WWW-Authenticate"] == "ApiKey"
        assert missing.json() == {"detail": {"code": "unauthorized", "message": "缺少 API Key，请通过 X-API-Key 头提供"}}

        # 2) 伪造 key → 401。
        forged = client.get("/api/v1/open/meta", headers=_key_header("psr_" + secrets.token_urlsafe(36)))
        assert forged.status_code == 401
        assert forged.json() == {"detail": {"code": "unauthorized", "message": "无效 API Key"}}

        # 3) 合法 key → 真实数据。
        page = client.get("/api/v1/open/listings", headers=_key_header(good_key))
        assert page.status_code == 200
        body = page.json()
        assert body["total"] == 1 and body["limit"] == 50 and body["offset"] == 0
        assert body["items"][0]["id"] == seeded["listing"]
        assert body["items"][0]["name"] == "E2E 会议"
        assert body["generated_at"].endswith("Z")

        # 限流头三件套在真实响应上可见。
        assert page.headers["X-RateLimit-Limit"] == "20"
        assert page.headers["X-RateLimit-Remaining"].isdigit()
        assert int(page.headers["X-RateLimit-Reset"]) > int(time.time())

        # 4) 分页硬上限：越界 422（validation_error 封装），合法翻页可用。
        for params in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
            bad = client.get("/api/v1/open/listings", params=params, headers=_key_header(good_key))
            assert bad.status_code == 422, params
            assert bad.json()["detail"]["code"] == "validation_error", params
        paged = client.get("/api/v1/open/listings", params={"limit": 1, "offset": 0}, headers=_key_header(good_key))
        assert paged.status_code == 200 and paged.json()["has_more"] is False

        # 5) 错误封装：404 与不存在的条目。
        detail_missing = client.get(f"/api/v1/open/listings/{seeded['listing'][::-1]}", headers=_key_header(good_key))
        assert detail_missing.status_code == 404
        assert detail_missing.json()["detail"]["code"] == "listing_not_found"
        assert detail_missing.headers.get("X-Request-ID")

        # 6) ETag/304 在详情端点生效（content_fingerprint 为 ETag）。
        detail = client.get(f"/api/v1/open/listings/{seeded['listing']}", headers=_key_header(good_key))
        assert detail.status_code == 200
        etag = detail.headers["ETag"]
        conditional = client.get(
            f"/api/v1/open/listings/{seeded['listing']}", headers={**_key_header(good_key), "If-None-Match": etag}
        )
        assert conditional.status_code == 304

        # 7) 证据端点：真实中间件链下自定义 Cache-Control/CSP/Disposition 不被覆盖。
        meta = client.get(f"/api/v1/open/evidence/{seeded['evidence']}", headers=_key_header(good_key))
        assert meta.status_code == 200
        assert "storage_path" not in meta.json() and "response_headers" not in meta.json()
        content = client.get(f"/api/v1/open/evidence/{seeded['evidence']}/content", headers=_key_header(good_key))
        assert content.status_code == 200
        assert content.content == b"<html>e2e snapshot page</html>"
        assert content.headers["Cache-Control"] == "public, max-age=86400, immutable"
        assert content.headers["Content-Security-Policy"] == "sandbox"
        assert content.headers["Content-Disposition"].startswith("attachment;")

        # 8) 增量游标：记账 latest_cursor → 新事件落库 → 只拿增量。
        events = client.get("/api/v1/open/events", params={"limit": 50}, headers=_key_header(good_key))
        assert events.status_code == 200
        events_body = events.json()
        assert events_body["total"] == 1
        bookmark = events_body["latest_cursor"]
        assert bookmark
        late_event = str(uuid.uuid4())
        # 显式 +2 秒：CURRENT_TIMESTAMP 秒级精度下，与种子事件同秒且 uuid 更小
        # 的事件会被 (created_at,id) 严格大于谓词正确排除——这里要的是确定性增量。
        late_ts = (datetime.now(timezone.utc) + timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S.%f")
        with _connect(server) as conn:
            conn.execute(
                "INSERT INTO discovery_events (id, listing_id, event_type, new_version, changed_fields, created_at)"
                " VALUES (?, ?, 'STORE_VERSION_CHANGED', '2.0.0', '[]', ?)",
                (late_event, seeded["listing"], late_ts),
            )
            conn.commit()
        delta = client.get(
            "/api/v1/open/events", params={"cursor": bookmark, "limit": 50}, headers=_key_header(good_key)
        )
        assert delta.status_code == 200
        assert [item["id"] for item in delta.json()["items"]] == [late_event]

        # 9) /openapi.json：只暴露开放面路径 + 安全方案登记。
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        schema_body = schema.json()
        paths = set(schema_body["paths"])
        assert "/api/v1/ping" in paths and any(p.startswith("/api/v1/open") for p in paths)
        assert all(p.startswith(("/api/v1/open", "/api/v1/ping")) for p in paths)
        assert "/api/v1/api-keys" not in paths and "/channels" not in paths
        assert schema_body["components"]["securitySchemes"]["APIKeyHeader"]["type"] == "apiKey"

        # 10) /docs：本地 vendor 资产。
        docs = client.get("/docs")
        assert docs.status_code == 200
        assert "/static/vendor/swagger-ui/swagger-ui-bundle.js" in docs.text

        # 11) 限流触发：独立 key 打满 20 次 → 429 + Retry-After + rate_limited 封装。
        statuses: list[int] = []
        response_429 = None
        for _ in range(25):
            response = client.get("/api/v1/open/meta", headers=_key_header(rate_key))
            statuses.append(response.status_code)
            if response.status_code == 429:
                response_429 = response
                break
        assert statuses.count(200) == 20 and response_429 is not None
        assert response_429.headers["X-RateLimit-Limit"] == "20"
        assert response_429.headers["X-RateLimit-Remaining"] == "0"
        assert 1 <= int(response_429.headers["Retry-After"]) <= 3600
        assert response_429.json()["detail"]["code"] == "rate_limited"

        # 12) 304 补偿扣减：直接读服务端窗口表核对计数。
        # good_key 计费口径：listings、3 次 422（鉴权后校验失败，按设计计费）、
        # paged、404 详情、详情 200、详情 304（已补偿）、证据 ×2、事件 ×2
        # = 12 次计数 - 1 次 304 补偿 = 11。
        with _connect(server) as conn:
            row = conn.execute(
                "SELECT request_count FROM api_key_rate_windows WHERE api_key_id = ?", (good_key_id,)
            ).fetchone()
        assert row is not None
        assert row["request_count"] == 11, "304 必须经响应侧补偿不计费"


def test_e2e_ping_no_auth(server):
    with httpx.Client(timeout=30, base_url=server.base, trust_env=False) as client:
        response = client.get("/api/v1/ping")
        assert response.status_code == 200
        body = response.json()
        assert body["pong"] is True
        assert body["version"]
        assert body["generated_at"].endswith("Z")
