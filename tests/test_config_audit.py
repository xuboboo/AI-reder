"""Configuration diagnostics, release-version and UTC utility contracts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.timeutil import ensure_utc, to_iso_utc, utcnow
from app.version import __version__


def test_utf8_settings_load_bootstrap_keys_independently(tmp_path):
    env = tmp_path / "settings.env"
    env.write_text("BOOTSTRAP_WORKSPACE_NAME=我的软件雷达\nBOOTSTRAP_WORKSPACE_SLUG=default\n", encoding="utf-8")
    settings = Settings(_env_file=env, _env_file_encoding="utf-8")
    assert settings.bootstrap_workspace_name == "我的软件雷达"
    assert settings.bootstrap_workspace_slug == "default"


def test_unknown_key_diagnostics_handle_dotenv_syntax_and_never_show_values(tmp_path):
    env = tmp_path / "settings.env"
    env.write_text(
        "POSTGRES_USER=radar\nAPP_PORT=8000\nNATS_PASSWORD=private-value\n"
        "export APP_NAME='示例应用'\nexport TENCNET_ENABLED=true\n"
        "UNKNOWN_SECRET=never-show-me\nunknown_secret=still-secret\n", encoding="utf-8",
    )
    settings = Settings(_env_file=None)
    unknown = settings.unknown_env_keys(env)
    assert unknown == ["TENCNET_ENABLED", "UNKNOWN_SECRET"]
    assert "never-show-me" not in str(unknown) and "private-value" not in str(unknown)


def test_example_contains_only_app_or_compose_keys():
    root = Path(__file__).resolve().parents[1]
    assert Settings(_env_file=None).unknown_env_keys(root / ".env.example") == []


def test_invalid_utf8_is_reported_without_file_contents(tmp_path):
    env = tmp_path / "broken.env"
    env.write_bytes(b"APP_NAME=\xff\nSECRET=hidden")
    assert Settings(_env_file=None).unknown_env_keys(env) == ["<invalid UTF-8 .env>"]


def test_release_version_has_one_authority():
    assert Settings(_env_file=None).app_version == __version__
    assert Settings(_env_file=None, app_version=__version__).app_version == __version__
    with pytest.raises(ValidationError, match="APP_VERSION must match"):
        Settings(_env_file=None, app_version="0.0.0")


def test_reserved_configuration_is_explicit_in_diagnostics(monkeypatch):
    settings = Settings(_env_file=None, allow_public_registration=True, tencent_sitemap_url="https://example.com/sitemap.xml", tencent_version_decision_mode="shadow")
    monkeypatch.setattr(Settings, "unknown_env_keys", lambda _self, *_args: [])
    warnings = "\n".join(settings.production_warnings())
    assert "ALLOW_PUBLIC_REGISTRATION" in warnings
    assert "TENCENT_SITEMAP_URL" in warnings
    assert "TENCENT_VERSION_DECISION_MODE=shadow" in warnings
    assert "软件动态页查看" in warnings


@pytest.mark.parametrize("value", [
    None,
    datetime(2026, 10, 11, 12),
    datetime(2026, 10, 11, 20, tzinfo=timezone(timedelta(hours=8))),
    datetime(2026, 10, 11, 12, tzinfo=timezone.utc),
])
def test_utc_normalization_is_consistent(value):
    normalized = ensure_utc(value)
    if value is None:
        assert normalized is None and to_iso_utc(value) is None
    else:
        assert normalized == datetime(2026, 10, 11, 12, tzinfo=timezone.utc)
        assert to_iso_utc(value) == "2026-10-11T12:00:00.000000Z"


def test_utc_clock_is_aware():
    assert utcnow().utcoffset() == timedelta(0)
