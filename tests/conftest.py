"""跨测试文件共享的 fixture 与模型工厂。

既有测试文件各自携带同名文件级 fixture（session / db_session 等），pytest 的
就近遮蔽规则保证它们不受本文件影响；这里只提供一套“新名字”的基础设施，
供 v11 起的新测试复用，不回改旧测试。
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings

# Test collection imports modules with cached Settings objects. Disable dotenv
# loading BEFORE those imports so an operator's channels/DB/toggles cannot
# affect a test run. Config-loading tests explicitly supply their temp env file.
Settings.model_config = {**Settings.model_config, "env_file": None}

from app.models import Base, SoftwareLibraryItem, User, UserRole, Workspace
from app.services.normalization import normalize_name


@pytest.fixture()
async def db_session():
    """内存 SQLite 会话：单连接（StaticPool）+ 全量建表 + 读回不过期。"""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def make_workspace(session: AsyncSession, *, name: str = "测试工作区", slug: str | None = None) -> Workspace:
    row = Workspace(name=name, slug=slug or f"ws-{uuid4().hex[:8]}")
    session.add(row)
    await session.flush()
    return row


async def make_user(
    session: AsyncSession,
    workspace: Workspace,
    *,
    role: UserRole = UserRole.VIEWER,
    email: str | None = None,
    display_name: str = "测试用户",
) -> User:
    row = User(
        workspace_id=workspace.id,
        email=email or f"{uuid4().hex[:10]}@example.com",
        display_name=display_name,
        password_hash="test-password-hash",
        role=role,
    )
    session.add(row)
    await session.flush()
    return row


async def make_item(
    session: AsyncSession,
    workspace: Workspace,
    *,
    name: str = "演示软件",
    publisher: str | None = None,
    official_url: str | None = None,
) -> SoftwareLibraryItem:
    row = SoftwareLibraryItem(
        workspace_id=workspace.id,
        name=name,
        normalized_name=normalize_name(name),
        publisher=publisher,
        official_url=official_url,
    )
    session.add(row)
    await session.flush()
    return row


@pytest.fixture()
def api_app():
    """仅挂载 quality 路由的独立 FastAPI 实例。

    路由依赖（``app.db.get_session`` / ``app.security.get_current_user``）默认
    不覆盖；需要时由使用方测试往 ``app.dependency_overrides`` 注入替身，
    参见 test_review_scoring_v11.py 开头的冒烟用例。
    """
    from fastapi import FastAPI

    from app.quality_api import router as quality_router

    application = FastAPI()
    application.include_router(quality_router)
    yield application
    application.dependency_overrides.clear()
