"""Release documentation must agree with code, migrations and Compose."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.config import Settings
from app.models import Base
from app.source_registry import ACTIVE_SOURCE_KEYS, RETIRED_SOURCE_KEYS
from app.version import __version__

ROOT = Path(__file__).resolve().parents[1]
FACTS = json.loads((ROOT / "docs" / "RELEASE_FACTS_20261011.json").read_text(encoding="utf-8"))


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_release_version_documents_match_single_authority():
    assert FACTS["version"] == Settings(_env_file=None).app_version == __version__
    project = tomllib.loads(read("pyproject.toml"))
    assert project["project"]["dynamic"] == ["version"]
    assert project["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "app.version.__version__"
    for path in ("BUILD_INFO.txt", "VALIDATION.md", "README.md", "README.zh-CN.md", "docs/AUDIT_20261011.md", "docs/CHANGELOG.md"):
        assert __version__ in read(path), path
    assert f"Version: {__version__}" in read("BUILD_INFO.txt")


def test_documented_migrations_and_tables_match_repository():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == [FACTS["alembic_head"]]
    assert len(list(scripts.walk_revisions())) == FACTS["migration_revisions"]
    assert len(Base.metadata.tables) == FACTS["orm_tables"]
    assert f"Alembic head: {FACTS['alembic_head']}" in read("BUILD_INFO.txt")
    assert f"Database tables: {FACTS['orm_tables']}" in read("BUILD_INFO.txt")
    for path in ("VALIDATION.md", "docs/AUDIT_20261011.md"):
        assert FACTS["alembic_head"] in read(path), path


def test_documented_compose_inventory_matches_all_profiles():
    services = yaml.safe_load(read("docker-compose.yml"))["services"]
    assert sorted(services) == sorted(FACTS["compose_services"])
    assert len(services) == FACTS["compose_services_total"]
    assert sum(not row.get("profiles") for row in services.values()) == FACTS["compose_services_default"]
    assert f"Compose services: {len(services)} total / {FACTS['compose_services_default']} default" in read("BUILD_INFO.txt")
    assert services["prometheus"]["profiles"] == ["observability"]
    assert services["caddy"]["profiles"] == ["https"]
    assert "heat-worker" in services and "deployment-preflight" in services


def test_documented_sources_match_lifecycle_and_history_contract():
    assert FACTS["active_sources"] == list(ACTIVE_SOURCE_KEYS)
    assert FACTS["retired_sources"] == list(RETIRED_SOURCE_KEYS)
    for path in ("README.zh-CN.md", "docs/SOURCE_HEALTH.md", "docs/ARCHITECTURE.md", "docs/AUDIT_20261011.md"):
        content = read(path)
        assert "微软" in content and "retired" in content, path
    assert "Microsoft Store is retired" in read("README.md")
    assert "include_retired=true" in read("README.zh-CN.md")
    assert "微软永久 retired" in read("docs/CHANGELOG.md")


def test_current_deployment_docs_describe_loopback_and_postgres_backup():
    content = read("docs/PUBLIC_DEPLOYMENT.md")
    assert "默认 0.0.0.0" not in content
    assert "127.0.0.1:8000" in content and "PostgreSQL 数据卷" in content
    assert "不能替代 PostgreSQL 备份" in content
    assert "NATS_WORKER_PASSWORD" in content and "两个密码必须不同" in content


@pytest.mark.parametrize("path", [
    "docs/AUDIT_BASELINE_20261011.md", "docs/SYSTEM_AUDIT.md",
    "docs/AUDIT_20260902.md", "docs/AUDIT_TENCENT_NEW_SOFTWARE_20261009.md",
    "docs/DATA_QUALITY_AUDIT_20260824.md",
])
def test_historical_reports_link_current_audit(path):
    introduction = "\n".join(read(path).splitlines()[:8])
    assert "历史" in introduction and "AUDIT_20261011.md" in introduction


def test_recorded_pytest_count_matches_collectable_tests():
    # Collection executes no tests/lifespans and conftest prevents real .env use.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider", "-p", "no:warnings"],
        cwd=ROOT, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr[-1500:]
    match = re.search(r"(\d+) tests? collected", result.stdout)
    assert match is not None, result.stdout[-500:]
    # Release facts are a historical baseline; new tests may be added without
    # rewriting the original release result as if it were measured today.
    assert int(match.group(1)) >= FACTS["pytest_passed"]
    assert f"Automated tests: {FACTS['pytest_passed']} passed / 0 failed / 0 skipped" in read("BUILD_INFO.txt")
    assert f"{FACTS['pytest_passed']} passed" in read("VALIDATION.md")
