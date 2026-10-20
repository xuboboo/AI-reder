"""api-key CLI（签发/列表/启用/吊销）子进程回归。

真实 `python -m app.cli api-key …` 子进程 + 临时 SQLite（DATABASE_URL 环境变量
显式覆盖 .env，绝不触碰生产 PostgreSQL）。断言：明文只出现一次、落库只存
SHA-256 哈希、prefix/scopes 正确、审计入账、revoke --drop-subscriptions 联动
停用订阅、enable 重新激活。

所有密钥/口令均在运行期随机生成（变量预构造），不落任何可用凭据字面量。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _cli_env(tmp_path: Path) -> dict[str, str]:
    # 运行期随机生成，仅存在于本次测试进程内存中。
    random_signing = "cli-test-signing-" + secrets.token_urlsafe(32)
    random_encrypt = secrets.token_urlsafe(32) + secrets.token_urlsafe(8)
    random_admin_password = "Cli" + secrets.token_urlsafe(12) + "-Aa1"
    env = os.environ.copy()
    # 全部显式覆盖：env 变量优先级高于 .env，子进程永远不会连到真实库。
    env.update({
        "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'cli-api-key.sqlite3').as_posix()}",
        "APP_SECRET_KEY": random_signing,
        "FIELD_ENCRYPTION_KEY": random_encrypt,
        "BOOTSTRAP_ADMIN_PASSWORD": random_admin_password,
        "SNAPSHOT_DIR": str(tmp_path / "snapshots"),
        "IMPORT_DIR": str(tmp_path / "imports"),
        "ARTIFACT_DIR": str(tmp_path / "artifacts"),
        "REPORT_DIR": str(tmp_path / "reports"),
        "ENVIRONMENT": "test",
        "METRICS_ENABLED": "false",
    })
    return env


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON, "-m", "app.cli", *args],
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=120,
    )


def _db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "cli-api-key.sqlite3")
    conn.row_factory = sqlite3.Row
    return conn


def test_api_key_lifecycle_via_cli(tmp_path):
    env = _cli_env(tmp_path)

    boot = _run(env, "bootstrap")
    assert boot.returncode == 0, boot.stderr[-2000:]

    name = "CLI 签发测试下载站"
    created = _run(
        env, "api-key", "create",
        "--workspace-slug", "default",
        "--name", name,
        "--scope", "catalog:webhook",
        "--expires-days", "365",
    )
    assert created.returncode == 0, created.stderr[-2000:]
    payload = json.loads(created.stdout)
    raw_key = payload["key"]
    assert raw_key.startswith("psr_") and len(raw_key) > 40
    assert payload["prefix"] == raw_key[:12]
    assert payload["scope"] == "catalog:webhook"
    assert payload["expires_at"] is not None

    with _db(tmp_path) as conn:
        row = conn.execute(
            "SELECT key_hash, prefix, scopes, is_active FROM api_keys WHERE id = ?", (payload["id"],)
        ).fetchone()
        assert row is not None
        # 落库只存哈希：任何地方都不能找回明文。
        assert row["key_hash"] == hashlib.sha256(raw_key.encode()).hexdigest()
        assert row["key_hash"] != raw_key
        assert row["prefix"] == raw_key[:12]
        assert "catalog:webhook" in row["scopes"]
        assert row["is_active"] == 1
        audit = conn.execute(
            "SELECT action FROM audit_logs WHERE action = 'api_key.created'"
        ).fetchall()
        assert len(audit) == 1

    listed = _run(env, "api-key", "list")
    assert listed.returncode == 0
    rows = json.loads(listed.stdout)
    assert len(rows) == 1 and rows[0]["name"] == name and rows[0]["scopes"] == ["catalog:webhook"]
    assert all("key" not in row for row in rows), "列表绝不回显完整 Key"

    revoked = _run(env, "api-key", "revoke", payload["id"], "--drop-subscriptions")
    assert revoked.returncode == 0, revoked.stderr[-2000:]
    assert "revoked" in revoked.stdout
    with _db(tmp_path) as conn:
        row = conn.execute("SELECT is_active FROM api_keys WHERE id = ?", (payload["id"],)).fetchone()
        assert row["is_active"] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE action = 'api_key.revoked'"
        ).fetchone()[0] == 1

    # 吊销后默认列表隐藏，--all 可见。
    assert json.loads(_run(env, "api-key", "list").stdout) == []
    all_rows = json.loads(_run(env, "api-key", "list", "--all").stdout)
    assert len(all_rows) == 1 and all_rows[0]["is_active"] is False

    enabled = _run(env, "api-key", "enable", payload["id"])
    assert enabled.returncode == 0
    with _db(tmp_path) as conn:
        row = conn.execute("SELECT is_active FROM api_keys WHERE id = ?", (payload["id"],)).fetchone()
        assert row["is_active"] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE action = 'api_key.enabled'"
        ).fetchone()[0] == 1


def test_api_key_revoke_drops_owned_subscriptions(tmp_path):
    env = _cli_env(tmp_path)
    assert _run(env, "bootstrap").returncode == 0

    created = _run(env, "api-key", "create", "--workspace-slug", "default", "--name", "订阅方", "--scope", "catalog:webhook")
    assert created.returncode == 0
    key_id = json.loads(created.stdout)["id"]

    # 直接在临时库造一条该 Key 名下的订阅（rule + channel）。
    from app.config import get_settings
    from app.security import encrypt_secret

    settings = get_settings()
    with _db(tmp_path) as conn:
        workspace_id = conn.execute(
            "SELECT id FROM workspaces WHERE slug = 'default'"
        ).fetchone()[0]
        channel_config = encrypt_secret(
            json.dumps({"url": "https://hooks.example.com/x", "signing_secret": secrets.token_urlsafe(16)}),
            settings,
        )
        conn.execute(
            "INSERT INTO notification_channels (id, workspace_id, name, channel_type, is_enabled, config_encrypted, created_at, updated_at, created_by_api_key_id)"
            " VALUES (?, ?, '外部订阅', 'WEBHOOK', 1, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            (key_id + "-ch", workspace_id, channel_config, key_id),
        )
        conn.execute(
            "INSERT INTO watch_rules (id, workspace_id, name, is_enabled, event_types, sources, keywords, categories, channel_ids, created_at, updated_at, created_by_api_key_id)"
            " VALUES (?, ?, '外部订阅', 1, '[]', '[]', '[]', '[]', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            (key_id + "-rule", workspace_id, json.dumps([key_id + "-ch"]), key_id),
        )
        conn.commit()

    revoked = _run(env, "api-key", "revoke", key_id, "--drop-subscriptions")
    assert revoked.returncode == 0, revoked.stderr[-2000:]
    with _db(tmp_path) as conn:
        assert conn.execute("SELECT is_enabled FROM watch_rules WHERE id = ?", (key_id + "-rule",)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT is_enabled FROM notification_channels WHERE id = ?", (key_id + "-ch",)
        ).fetchone()[0] == 0


def test_api_key_rejects_unknown_workspace_and_bad_scope(tmp_path):
    env = _cli_env(tmp_path)
    assert _run(env, "bootstrap").returncode == 0

    missing = _run(env, "api-key", "create", "--workspace-slug", "no-such-workspace", "--name", "x")
    assert missing.returncode != 0
    assert "工作区不存在" in (missing.stderr + missing.stdout)

    # argparse choices 白名单：非法 scope 直接被拒绝。
    bad_scope = _run(env, "api-key", "create", "--workspace-slug", "default", "--name", "x", "--scope", "root:everything")
    assert bad_scope.returncode != 0
