"""CI schema 闸门：迁移链终态必须与 models 元数据逐项一致（v11）。

同步测试（alembic/env.py 内部自己 asyncio.run，与 asyncio_mode=auto 兼容）：
- DATABASE_URL 指向 tmp 文件库 + get_settings.cache_clear()：alembic/env.py 只认
  get_settings().database_url 且包了 lru_cache，setenv 后必须先清缓存才会生效；
  teardown 恢复环境后再清一次，防止 tmp 库地址残留在缓存里污染后续测试。
- 测试1：upgrade head 后，库内 alembic_version 必须等于迁移链当前 head。
- 测试2：compare_metadata 空差异：迁移终态 vs Base.metadata。任何一侧的漂移
  （漏建列/索引形状不一致/类型不符/多余的索引）都会在此红灯。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from app.config import get_settings
from app.models import Base

ROOT = Path(__file__).resolve().parents[1]


def _file_url(db_path: Path) -> str:
    # Windows 绝对路径用 posix 斜杠，避免 sqlite URL 里反斜杠被当转义。
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


@pytest.fixture()
def migrated_db_url(tmp_path, monkeypatch) -> str:
    db_path = tmp_path / "migrated.db"
    url = _file_url(db_path)
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    yield url
    # 先 undo 再清缓存：保证恢复真实 env 后，缓存里残留的不是 tmp 库地址。
    monkeypatch.undo()
    get_settings.cache_clear()


def _alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    # script_location 写绝对路径，让测试不依赖 pytest 的启动目录。
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def _upgrade_head() -> None:
    command.upgrade(_alembic_config(), "head")


def test_migrations_reach_current_head(migrated_db_url: str) -> None:
    _upgrade_head()
    expected = ScriptDirectory.from_config(_alembic_config()).get_current_head()
    sync_engine = create_engine(migrated_db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with sync_engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        sync_engine.dispose()
    assert version == expected, f"库内版本 {version!r} != 迁移链 head {expected!r}"


def test_migrated_schema_matches_models_metadata(migrated_db_url: str) -> None:
    _upgrade_head()
    sync_engine = create_engine(migrated_db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with sync_engine.connect() as conn:
            # compare_type=True 与 env.py 的迁移上下文一致（alembic>=1.12 已是
            # 默认值，这里显式写出表达意图）。
            ctx = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(ctx, Base.metadata)
    finally:
        sync_engine.dispose()
    assert diffs == [], f"迁移终态与 models 元数据存在漂移（共 {len(diffs)} 处）:\n" + "\n".join(
        f"  - {d}" for d in diffs
    )


def test_api_governance_incremental_migration_preserves_legacy_rows(tmp_path):
    import importlib.util
    from alembic.operations import Operations
    from sqlalchemy import inspect
    path=ROOT/"alembic"/"versions"/"20261026_0022_api_governance.py"
    spec=importlib.util.spec_from_file_location("governance_migration",path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=create_engine(f"sqlite:///{(tmp_path/'legacy.sqlite').as_posix()}")
    try:
        with engine.begin() as conn:
            for table in ("workspaces","api_keys","api_request_logs"):
                conn.execute(text(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)"))
                conn.execute(text(f"INSERT INTO {table} (id) VALUES ('preserve-me')"))
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()
                for table,columns in migration.COLUMNS.items():
                    actual={c["name"] for c in inspect(conn).get_columns(table)}
                    assert {c.name for c in columns}<=actual
                    assert conn.execute(text(f"SELECT id FROM {table}")).scalar_one()=="preserve-me"
                migration.downgrade()
                for table in migration.COLUMNS:
                    assert {c["name"] for c in inspect(conn).get_columns(table)}=={"id"}
                    assert conn.execute(text(f"SELECT id FROM {table}")).scalar_one()=="preserve-me"
    finally:
        engine.dispose()
