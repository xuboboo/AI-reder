"""Deployment-only contracts; these tests never use the production .env or stack."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.validate_deployment import validate_environment

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
NATS_CONF = ROOT / "deploy" / "nats.conf"
DOCKERIGNORE = ROOT / ".dockerignore"
START_NATS = ROOT / "scripts" / "start-nats.ps1"
START_WINDOWS = ROOT / "scripts" / "start-windows.ps1"


def _good_environment() -> dict[str, str]:
    return {
        "POSTGRES_USER": "radar",
        "POSTGRES_DB": "radar",
        "POSTGRES_PASSWORD": "db-strong-2026-password",
        "NATS_USER": "radar_system",
        "NATS_PASSWORD": "system-strong-2026-password",
        "NATS_WORKER_PASSWORD": "worker-strong-2026-password",
    }


def test_compose_keeps_services_on_common_nats_and_database_environment() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    common = text[text.index("x-app-common:"):text.index("services:")]
    assert "NATS_USER: radar_system" in common
    assert "NATS_URL: nats://radar_system:" in common
    assert "NATS_WORKER_URL: nats://radar_worker:" in common
    assert "NATS_MONITOR_URL: http://nats:8222" in common
    # collector-scheduler must inherit the anchor, not replace environment.
    collector = text[text.index("  collector-scheduler:"):text.index("  heat-worker:")]
    assert "<<: *app-common" in collector
    assert "    environment:" not in collector
    assert "  heat-worker:" in text
    assert "command: [\"python\", \"-m\", \"app.workers.heat_worker\"]" in text


def test_compose_has_read_only_preflight_before_infrastructure() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "  deployment-preflight:" in text
    assert "validate_deployment.py" in text
    assert "network_mode: none" in text
    assert "read_only: true" in text
    assert "condition: service_completed_successfully" in text
    assert "NATS_PASSWORD: ${NATS_PASSWORD:?NATS_PASSWORD must be set}" in text
    assert "NATS_WORKER_PASSWORD: ${NATS_WORKER_PASSWORD:?NATS_WORKER_PASSWORD must be set}" in text
    assert "NATS_USER: ${NATS_USER" not in text


def test_preflight_rejects_weak_shared_or_placeholder_credentials_without_echoing_values(capsys: pytest.CaptureFixture[str]) -> None:
    bad = _good_environment()
    bad["NATS_PASSWORD"] = "CHANGE_ME_NATS_SYSTEM_PASSWORD"
    bad["NATS_WORKER_PASSWORD"] = bad["NATS_PASSWORD"]
    errors = validate_environment(bad)
    assert any("placeholder" in error for error in errors)
    assert any("different" in error for error in errors)
    assert "CHANGE_ME_NATS_SYSTEM_PASSWORD" not in "\n".join(errors)
    assert capsys.readouterr().out == ""


def test_preflight_rejects_empty_worker_password_and_non_system_user() -> None:
    environment = _good_environment()
    environment["NATS_WORKER_PASSWORD"] = ""
    environment["NATS_USER"] = "legacy"
    errors = validate_environment(environment)
    assert any("NATS_WORKER_PASSWORD" in error and "non-empty" in error for error in errors)
    assert any("NATS_USER" in error and "radar_system" in error for error in errors)


def test_nats_config_has_fixed_system_account_and_worker_cannot_publish_tasks() -> None:
    text = NATS_CONF.read_text(encoding="utf-8")
    assert "user: radar_system" in text
    assert "user: radar_worker" in text
    assert "subscribe: [\"radar.task.>\", \"_INBOX.>\"]" in text
    assert 'publish: ["$JS.API.CONSUMER.>", "$JS.API.STREAM.INFO.>", "$JS.API.STREAM.CREATE.>", "$JS.ACK.>"]' in text
    assert "publish: [\"radar.task.>\"]" not in text
    assert "$NATS_PASSWORD" in text and "$NATS_WORKER_PASSWORD" in text


def test_dockerignore_excludes_secrets_state_and_development_assets() -> None:
    text = DOCKERIGNORE.read_text(encoding="utf-8")
    for entry in (".env", "data/", "logs/", "tools/", "tests/", "docs/", "requirements-dev.txt", ".venv/"):
        assert entry in text


def test_local_nats_script_validates_before_port_reuse_and_never_falls_back() -> None:
    text = START_NATS.read_text(encoding="utf-8")
    assert "validate_deployment.py" in text
    assert "--scope" in text and "nats" in text  # validate the intended scope
    assert "if ($probe)" in text
    assert text.index("validate_deployment.py") < text.index("if ($probe)")
    assert "Get-DotEnvValue \"NATS_WORKER_PASSWORD\" $env:NATS_PASSWORD" not in text

    windows = START_WINDOWS.read_text(encoding="utf-8")
    assert "function Test-ProjectServiceProcess" in windows
    assert "$projectServices = @($allProcesses | Where-Object { Test-ProjectServiceProcess $_ })" in windows
    assert "param([switch]$PlanOnly)" in windows and "if ($PlanOnly)" in windows
    assert "_run_service.ps1" in windows and "start-windows.ps1" in windows
    assert "Name like '%python%'" not in windows
    assert "CommandLine.Substring" not in windows


def test_compose_config_accepts_strong_temporary_credentials_without_reading_dotenv() -> None:
    """Exercise Docker's interpolation and service graph with a temp env file."""
    if not shutil_which("docker"):
        pytest.skip("Docker is not installed")
    env_path = ROOT / "tests" / ".deployment-contract-temp.env"
    env_path.write_text("\n".join(f"{key}={value}" for key, value in _good_environment().items()) + "\n", encoding="utf-8")
    try:
        result = subprocess.run(
            ["docker", "compose", "--env-file", str(env_path), "config", "--no-env-resolution", "--quiet"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "COMPOSE_PROJECT_NAME": "radar_contract_test"},
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    finally:
        env_path.unlink(missing_ok=True)


def shutil_which(command: str) -> str | None:
    """Small local helper so tests do not need another production dependency."""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / (command + (".exe" if os.name == "nt" else ""))
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None
