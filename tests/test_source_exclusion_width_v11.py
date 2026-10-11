"""source_exclusions.store_item_id 拓宽到 String(300)（v11）。

覆盖：
- 模型契约：列宽 == 300；
- 全链迁移后的列宽 == 300；
- 存量库收敛：VARCHAR(64) 旧表里已存的 200 字符 id（SQLite 从不强制长度）在
  单跑 0014 后列宽变 300 且行原值不变、唯一约束不丢；
- 已是 300 的库单跑 0014 幂等（守卫直接返回，不做无谓 batch recreate）。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy import create_engine, inspect, text

from app.config import get_settings
from app.models import Base, SourceExclusion

ROOT = Path(__file__).resolve().parents[1]

LONG_ID = "x" * 200  # 200 字符：装进 String(300)，装不进 String(64)


def _file_url(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


@pytest.fixture()
def alembic_env(tmp_path, monkeypatch):
    """数据库切换器（与 test_detail_verified_index_v11 同款基础设施）。

    env.py 只认 get_settings().database_url（lru_cache），setenv 后必须清缓存；
    teardown 恢复 env 后再清一次，防止 tmp 地址泄漏给后续测试。
    """
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("script_location", str(ROOT / "alembic"))

    class _Env:
        config = cfg
        url: str = ""

        @classmethod
        def switch(cls, name: str) -> str:
            cls.url = _file_url(tmp_path / name)
            monkeypatch.setenv("DATABASE_URL", cls.url)
            get_settings.cache_clear()
            return cls.url

        @classmethod
        def upgrade(cls, target: str) -> None:
            command.upgrade(cfg, target)

        @classmethod
        def stamp(cls, target: str) -> None:
            command.stamp(cfg, target)

    yield _Env
    monkeypatch.undo()
    get_settings.cache_clear()


def _store_item_id_length(url: str) -> int | None:
    engine = create_engine(url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        for col in inspect(engine).get_columns("source_exclusions"):
            if col["name"] == "store_item_id":
                return getattr(col["type"], "length", None)
    finally:
        engine.dispose()
    return None


def test_model_contract_width_300() -> None:
    assert SourceExclusion.__table__.c.store_item_id.type.length == 300


def test_full_chain_migration_widens_column(alembic_env) -> None:
    alembic_env.switch("fresh.db")
    alembic_env.upgrade("head")
    assert _store_item_id_length(alembic_env.url) == 300


def test_legacy_64_table_converges_and_keeps_rows(alembic_env) -> None:
    """旧形态：VARCHAR(64) 表 + 已有 200 字符 id 行 → 单跑 0014 收敛。"""
    legacy_url = alembic_env.switch("legacy.db")

    # 用独立 MetaData 复刻旧 schema（列宽 64，约束/索引名与现役一致），
    # 不经 Base.metadata——当前模型已经是 300，造不出旧形态。
    legacy_meta = sa.MetaData()
    sa.Table(
        "source_exclusions",
        legacy_meta,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("store_item_id", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source", "store_item_id", name="uq_source_exclusion"),
    )
    legacy_engine = create_engine(legacy_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        legacy_meta.create_all(legacy_engine)
        with legacy_engine.begin() as conn:
            # SQLite 不强制 VARCHAR 长度：旧库现实里就是这样塞进来的。
            conn.execute(
                text(
                    "INSERT INTO source_exclusions (id, source, store_item_id, reason, created_at) "
                    "VALUES ('row-1', 'microsoft', :sid, 'delisted', '2026-09-01 00:00:00.000000')"
                ),
                {"sid": LONG_ID},
            )
    finally:
        legacy_engine.dispose()

    alembic_env.stamp("20260920_0013")
    alembic_env.upgrade("20260920_0014")

    assert _store_item_id_length(legacy_url) == 300

    engine = create_engine(legacy_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with engine.connect() as conn:
            stored = conn.execute(
                text("SELECT store_item_id FROM source_exclusions WHERE id = 'row-1'")
            ).scalar_one()
            uqs = {uq["name"] for uq in inspect(engine).get_unique_constraints("source_exclusions")}
    finally:
        engine.dispose()
    # batch recreate 不得改动行数据，也不得丢唯一约束。
    assert stored == LONG_ID
    assert "uq_source_exclusion" in uqs, uqs


def test_rerun_on_widened_db_is_idempotent(alembic_env) -> None:
    """已是 300 的库（create_all 形状）单跑 0014：守卫直接返回。"""
    url = alembic_env.switch("already-wide.db")
    engine = create_engine(url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()

    alembic_env.stamp("20260920_0013")
    alembic_env.upgrade("20260920_0014")

    assert _store_item_id_length(url) == 300
