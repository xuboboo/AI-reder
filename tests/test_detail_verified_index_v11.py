"""store_listings 的 detail_verified_at 索引统一（v11）。

覆盖：
- 全链迁移后的索引形态：复合 (source, detail_verified_at) 存在且列序正确，
  旧的单列默认名索引被移除；
- 模型契约：detail_verified_at 不再带单列索引，复合索引进入 __table_args__
  且名字沿用 0008（保证 create_all 与迁移守卫按名去重）；
- 存量形态收敛：只带单列索引的旧库单跑 0013 后，索引集合与 fresh 库一致。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.config import get_settings
from app.models import Base, StoreListing

ROOT = Path(__file__).resolve().parents[1]

COMPOSITE = "ix_listing_detail_verified"
SINGLE = "ix_store_listings_detail_verified_at"


def _file_url(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


@pytest.fixture()
def alembic_env(tmp_path, monkeypatch):
    """数据库切换器：每次 switch 指向一个新的 tmp 文件库并升级到目标版本。

    env.py 只认 get_settings().database_url（lru_cache），setenv 后必须清缓存；
    teardown 恢复 env 后再清一次，防止 tmp 地址泄漏给后续测试。
    """
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    # env.py 默认 fileConfig(alembic.ini)，其 disable_existing_loggers=True
    # 会把本进程里已创建的全部 logger（app.services.notifications 等）置为
    # disabled，污染同一 pytest 会话里后续测试的 caplog。进程内跑迁移一律
    # 不配日志；CLI 路径不经过这里，行为不变。
    cfg.attributes["configure_logger"] = False
    urls: list[str] = []

    class _Env:
        config = cfg
        url: str = ""

        @classmethod
        def switch(cls, name: str) -> str:
            cls.url = _file_url(tmp_path / name)
            urls.append(cls.url)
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


def _listing_indexes(url: str) -> dict[str, list[str]]:
    """store_listings 的索引名 -> 有序列名列表。"""
    engine = create_engine(url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        return {ix["name"]: list(ix["column_names"]) for ix in inspect(engine).get_indexes("store_listings")}
    finally:
        engine.dispose()


def test_fresh_migration_has_composite_only(alembic_env) -> None:
    alembic_env.switch("fresh.db")
    alembic_env.upgrade("head")
    indexes = _listing_indexes(alembic_env.url)
    assert indexes.get(COMPOSITE) == ["source", "detail_verified_at"], indexes
    assert SINGLE not in indexes, f"旧单列索引应已移除: {indexes}"


def test_model_contract_no_single_column_index() -> None:
    # 模型侧：detail_verified_at 上不允许再出现单列索引（index=True 已删）。
    singles = [
        ix.name
        for ix in StoreListing.__table__.indexes
        if [c.name for c in ix.columns] == ["detail_verified_at"]
    ]
    assert singles == [], f"detail_verified_at 不应再有单列索引: {singles}"
    # 复合索引在 __table_args__ 里，名字沿用 0008、列序 (source, detail_verified_at)。
    composite = next(ix for ix in StoreListing.__table__.indexes if ix.name == COMPOSITE)
    assert [c.name for c in composite.columns] == ["source", "detail_verified_at"]
    assert composite in StoreListing.__table_args__


def test_legacy_single_index_db_converges_to_fresh_shape(alembic_env) -> None:
    # 存量形态：0001 的语义就是"按当前模型 create_all"（复合索引随模型生成）。
    # 先 create_all 还原那个库，再手工把复合换成单列得到真实旧库形状，
    # 打标到 0012 后单跑 0013，索引集合必须与 fresh 库收敛一致。
    legacy_url = alembic_env.switch("legacy.db")
    legacy_engine = create_engine(legacy_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        Base.metadata.create_all(legacy_engine)
        with legacy_engine.begin() as conn:
            conn.execute(text(f"DROP INDEX {COMPOSITE}"))
            conn.execute(text(f"CREATE INDEX {SINGLE} ON store_listings (detail_verified_at)"))
    finally:
        legacy_engine.dispose()

    alembic_env.stamp("20260920_0012")

    before = _listing_indexes(legacy_url)
    assert before.get(SINGLE) == ["detail_verified_at"] and COMPOSITE not in before

    alembic_env.upgrade("20260920_0013")
    legacy_shape = _listing_indexes(legacy_url)

    # fresh 库：同一迁移链从零升到 head，索引集合必须与收敛后的旧库一致。
    alembic_env.switch("fresh.db")
    alembic_env.upgrade("head")
    fresh_shape = _listing_indexes(alembic_env.url)

    assert legacy_shape == fresh_shape, (legacy_shape, fresh_shape)
    assert legacy_shape.get(COMPOSITE) == ["source", "detail_verified_at"]
    assert SINGLE not in legacy_shape
