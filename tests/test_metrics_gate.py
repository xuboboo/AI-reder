"""/metrics 认证门禁（fail-closed）回归。

历史缺口：`if settings.admin_api_key:` 只在显式配置了管理 Key 时才校验
Bearer，默认部署（无 ADMIN_API_KEY）直接无认证暴露服务拓扑/库规模。修复后
语义：未配置 ADMIN_API_KEY → 恒 404（fail-closed，未带凭据不得 200）；
配置了 → 错误凭据 401、正确凭据 200。

本文件是全进程中第一个 import app.main 的测试（按字母序 test_m* < test_o*），
import 发生在本文件 monkeypatch 出的隔离 Settings 之后；audit-confirmed 的
200 无认证响应在修复后的默认配置下不可能复现。
"""
from __future__ import annotations

import importlib
import secrets
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app import config
from app.config import Settings

SIGNING_KEY = "metrics-gate-" + secrets.token_urlsafe(32)


@pytest.fixture()
def metrics_app(tmp_path, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    settings = Settings.model_construct(
        environment="test",
        app_secret_key=SIGNING_KEY,
        field_encryption_key="",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'metrics-gate.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        metrics_enabled=True,
        admin_api_key="",  # 默认部署：未配置管理 Key
        api_docs_enabled=True,
    )
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})

    def isolated_sources(_cls, _settings_cls, **_sources):
        return (lambda: settings.model_dump(),)

    monkeypatch.setattr(Settings, "settings_customise_sources", classmethod(isolated_sources))
    config.get_settings.cache_clear()

    from app import main as app_main  # 首次 import：settings 即上面的隔离副本

    yield SimpleNamespace(module=app_main, settings=settings)

    monkeypatch.undo()
    config.get_settings.cache_clear()


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 54321)),
        base_url="https://metrics-gate.test",
    )


async def test_metrics_404_without_configured_admin_key(metrics_app):
    """fail-closed：未配置 ADMIN_API_KEY 时 /metrics 恒 404，带任何凭据也一样。"""
    async with client_for(metrics_app.module.app) as http:
        bare = await http.get("/metrics")
        assert bare.status_code == 404
        assert not bare.content  # 404 不携带任何指标正文
        with_creds = await http.get("/metrics", headers={"Authorization": "Bearer guess"})
        assert with_creds.status_code == 404


async def test_metrics_requires_and_honors_admin_key(metrics_app):
    """配置 ADMIN_API_KEY 后：无凭据 401、错误凭据 401、正确凭据 200。"""
    key = "admin-" + secrets.token_urlsafe(16)
    metrics_app.settings.admin_api_key = key
    config.get_settings.cache_clear()
    app_main = importlib.reload(metrics_app.module)  # 以新 settings 重建路由闭包
    try:
        async with client_for(app_main.app) as http:
            missing = await http.get("/metrics")
            assert missing.status_code == 401
            wrong = await http.get("/metrics", headers={"Authorization": "Bearer " + key + "-wrong"})
            assert wrong.status_code == 401
            ok = await http.get("/metrics", headers={"Authorization": f"Bearer {key}"})
            assert ok.status_code == 200
            assert b"python_info" in ok.content  # prometheus_client 正文特征
    finally:
        config.get_settings.cache_clear()


async def test_metrics_disabled_flag_still_wins(metrics_app):
    settings = metrics_app.settings
    settings.metrics_enabled = False
    config.get_settings.cache_clear()
    app_main = importlib.reload(metrics_app.module)
    try:
        async with client_for(app_main.app) as http:
            disabled = await http.get("/metrics")
            assert disabled.status_code == 404
    finally:
        config.get_settings.cache_clear()
