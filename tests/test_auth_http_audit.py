"""认证审计的离线 HTTP 回归：真实 router/认证/哈希/审计写入 + 临时 SQLite。

不导入 app.main、不运行应用 lifespan、不读取 .env 或部署环境配置。
只替换配置来源、数据库工厂和禁止触达的外部副作用；不覆盖认证/CSRF/
角色依赖或路由函数。特别保留生产中两条数据库依赖的会话边界，避免
把共享 fixture 会话当成成功证据，掩盖改密后用户字段没有提交的问题。
安全期望使用普通断言：当前实现的漏洞必须真实失败，修复后自然变绿。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from types import ModuleType
from uuid import uuid4

import httpx
import pytest
import secrets
from fastapi import Depends, FastAPI
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import config, security
from app.config import Settings
from app.models import (
    ApiKey,
    AuditLog,
    Base,
    ChannelType,
    CrawlRun,
    LoginAttempt,
    NotificationChannel,
    SoftwareLibraryItem,
    User,
    UserRole,
    WatchRule,
    Workspace,
)

PREFIX = "/api/v1"
CLIENT_IP = "192.0.2.10"
# 口令运行时生成（项目约定）：不把可用的凭据字面量写进源码
PASSWORD = "Aa" + secrets.token_urlsafe(12)
VIEWER_PASSWORD = "Aa" + secrets.token_urlsafe(12)
NEW_PASSWORD = "Bb" + secrets.token_urlsafe(12)
OWNER_EMAIL = "owner@example.com"
VIEWER_EMAIL = "viewer@example.com"
ADMIN_EMAIL = "admin@example.com"
OTHER_EMAIL = "other@example.com"


def _forbid_external_io(*_args, **_kwargs):
    raise AssertionError("认证回归测试禁止访问真实数据库、采集器、HTTP 外网或 NATS")


async def _forbid_external_async_io(*_args, **_kwargs):
    _forbid_external_io()


@dataclass
class AuthHarness:
    application: FastAPI
    api: ModuleType
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    owner_id: str
    viewer_id: str
    admin_id: str
    other_id: str
    workspace_id: str
    other_workspace_id: str

    def client(self, *, ip: str = CLIENT_IP, application: FastAPI | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=application or self.application,
                client=(ip, 54321),
            ),
            base_url="https://auth-audit.test",
        )

    def second_application(self) -> FastAPI:
        """独立路由实例，共享持久化账本，但不共享 HTTP 客户端或会话。"""
        application = FastAPI()
        application.include_router(self.api.router)
        application.dependency_overrides.update(self.application.dependency_overrides)
        return application


@pytest.fixture(scope="module")
def audit_password_hashes() -> tuple[str, str]:
    # Real Argon2, computed once for seeding only; HTTP verification is unpatched.
    return security.hash_password(PASSWORD), security.hash_password(VIEWER_PASSWORD)


@pytest.fixture()
async def auth_harness(tmp_path, monkeypatch, audit_password_hashes) -> AsyncIterator[AuthHarness]:
    # model_construct never invokes BaseSettings' .env/environment readers.
    settings = Settings.model_construct(
        environment="test",
        app_secret_key="auth-http-audit-" + secrets.token_urlsafe(48),
        field_encryption_key="",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'auth-audit.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        access_token_minutes=60,
        login_max_attempts=3,
        login_window_seconds=300,
        cookie_secure=True,
        cookie_domain="",
        notifications_enabled=False,
    )

    # Importing api.py imports app.db and collector_runner, whose module-level
    # get_settings() would otherwise read .env. Preserve the actual Settings
    # class/get_settings function identities while supplying synthetic sources.
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})

    def isolated_sources(_cls, _settings_cls, **_sources):
        return (lambda: settings.model_dump(),)

    monkeypatch.setattr(Settings, "settings_customise_sources", classmethod(isolated_sources))
    config.get_settings.cache_clear()
    engine = create_async_engine(settings.database_url)
    application = FastAPI()
    try:
        from app import api, db, library_api, messaging
        from app.services import collector_runner

        @event.listens_for(engine.sync_engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

        # security._get_session_dependency is deliberately NOT overridden: it
        # invokes the real db.get_session and opens its own request session,
        # exactly as production does. Only its database factory is temporary.
        monkeypatch.setattr(db, "SessionLocal", maker)
        monkeypatch.setattr(collector_runner, "SessionLocal", _forbid_external_io)
        monkeypatch.setattr(api, "run_collector", _forbid_external_async_io)
        monkeypatch.setattr(api, "make_lease_owner", _forbid_external_io)
        monkeypatch.setattr(api, "run_source_probe", _forbid_external_async_io)
        monkeypatch.setattr(messaging, "connect_nats", _forbid_external_async_io)
        if messaging.nats is not None:
            monkeypatch.setattr(messaging.nats, "connect", _forbid_external_async_io)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_external_async_io)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_external_io)

        async def request_session():
            async with maker() as session:
                yield session

        application.include_router(api.router)
        application.include_router(library_api.router)
        application.dependency_overrides[api.get_session] = request_session
        application.dependency_overrides[config.get_settings] = lambda: settings

        workspace_id, other_workspace_id = str(uuid4()), str(uuid4())
        owner_id, viewer_id, admin_id, other_id = [str(uuid4()) for _ in range(4)]
        owner_hash, viewer_hash = audit_password_hashes
        async with maker() as session:
            session.add_all([
                Workspace(id=workspace_id, name="Audit workspace", slug="auth-audit", is_active=True),
                Workspace(id=other_workspace_id, name="Other workspace", slug="other-audit", is_active=True),
            ])
            await session.flush()
            for user_id, email, role, wid, hashed in (
                (owner_id, OWNER_EMAIL, UserRole.OWNER, workspace_id, owner_hash),
                (viewer_id, VIEWER_EMAIL, UserRole.VIEWER, workspace_id, viewer_hash),
                (admin_id, ADMIN_EMAIL, UserRole.ADMIN, workspace_id, owner_hash),
                (other_id, OTHER_EMAIL, UserRole.OWNER, other_workspace_id, owner_hash),
            ):
                session.add(User(
                    id=user_id,
                    workspace_id=wid,
                    email=email,
                    display_name=email.split("@", 1)[0],
                    password_hash=hashed,
                    role=role,
                    is_active=True,
                    token_version=0,
                ))
            await session.commit()

        yield AuthHarness(
            application=application,
            api=api,
            maker=maker,
            settings=settings,
            owner_id=owner_id,
            viewer_id=viewer_id,
            admin_id=admin_id,
            other_id=other_id,
            workspace_id=workspace_id,
            other_workspace_id=other_workspace_id,
        )
    finally:
        application.dependency_overrides.clear()
        await engine.dispose()
        config.get_settings.cache_clear()


@pytest.fixture()
async def auth_client(auth_harness) -> AsyncIterator[httpx.AsyncClient]:
    # ASGITransport runs no startup/shutdown hooks and makes no socket calls.
    async with auth_harness.client() as client:
        yield client


async def login(client: httpx.AsyncClient, email: str = OWNER_EMAIL, password: str = PASSWORD) -> httpx.Response:
    return await client.post(f"{PREFIX}/auth/login", json={"email": email, "password": password})


async def authenticated_login(client, email=OWNER_EMAIL, password=PASSWORD) -> tuple[str, str]:
    response = await login(client, email, password)
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"], response.cookies[security.COOKIE_NAME]


def parse_cookies(response: httpx.Response) -> SimpleCookie:
    parsed = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        parsed.load(header)
    return parsed


async def create_key(client, *, name="audit-api-key") -> dict:
    csrf, _ = await authenticated_login(client)
    response = await client.post(
        f"{PREFIX}/api-keys",
        headers={"X-CSRF-Token": csrf},
        json={"name": name, "expires_in_days": 1},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def seed_key(auth_harness, *, creator_id=None, expires_at=None, active=True) -> tuple[str, str]:
    raw = "psr_audit_only_" + uuid4().hex
    async with auth_harness.maker() as session:
        row = ApiKey(
            workspace_id=auth_harness.workspace_id,
            created_by_user_id=creator_id,
            name="fixture-key",
            prefix=raw[:12],
            key_hash=security.hash_api_key(raw),
            expires_at=expires_at,
            is_active=active,
        )
        session.add(row)
        await session.commit()
        return row.id, raw


async def test_login_success_sets_root_cookies_and_commits_audit(auth_client, auth_harness):
    response = await login(auth_client, OWNER_EMAIL.upper())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["id"] == auth_harness.owner_id
    assert body["workspace"]["id"] == auth_harness.workspace_id
    assert "password_hash" not in body["user"]
    cookies = parse_cookies(response)
    for name in (security.COOKIE_NAME, security.CSRF_COOKIE_NAME):
        assert cookies[name]["path"] == "/"
        assert cookies[name]["secure"]
        assert cookies[name]["samesite"] == "lax"
        assert cookies[name]["max-age"] == str(auth_harness.settings.access_token_minutes * 60)
        assert cookies[name]["domain"] == ""
    assert cookies[security.COOKIE_NAME]["httponly"]
    assert not cookies[security.CSRF_COOKIE_NAME]["httponly"]
    assert cookies[security.CSRF_COOKIE_NAME].value == body["csrf_token"]
    token = security.decode_access_token(cookies[security.COOKIE_NAME].value, auth_harness.settings)
    assert (token["sub"], token["wid"], token["ver"]) == (auth_harness.owner_id, auth_harness.workspace_id, 0)
    async with auth_harness.maker() as session:
        user = await session.get(User, auth_harness.owner_id)
        assert user.last_login_at is not None
        audits = list((await session.scalars(select(AuditLog))).all())
        assert len(audits) == 1
        audit = audits[0]
        assert (audit.action, audit.user_id, audit.workspace_id, audit.ip_address) == (
            "auth.login", auth_harness.owner_id, auth_harness.workspace_id, CLIENT_IP,
        )
        assert await session.scalar(select(func.count()).select_from(LoginAttempt)) == 0


@pytest.mark.parametrize("account", ["wrong-password", "unknown-email", "inactive-user"])
async def test_login_failure_is_indistinguishable_and_persisted(auth_client, auth_harness, account):
    email = OWNER_EMAIL if account == "wrong-password" else "missing@example.com"
    if account == "inactive-user":
        email = VIEWER_EMAIL
        async with auth_harness.maker() as session:
            user = await session.get(User, auth_harness.viewer_id)
            user.is_active = False
            await session.commit()
    response = await login(auth_client, email.upper(), "Wrong-Password123!")
    assert response.status_code == 401
    assert response.json() == {"detail": "邮箱或密码错误"}
    assert "set-cookie" not in response.headers
    async with auth_harness.maker() as session:
        attempts = list((await session.scalars(select(LoginAttempt))).all())
        assert len(attempts) == 1
        assert (attempts[0].email, attempts[0].client_ip) == (email, CLIENT_IP)
        audit = (await session.scalars(select(AuditLog))).one()
        assert audit.action == "auth.login_failed"
        assert audit.user_id is None and audit.workspace_id is None
        assert audit.metadata_json == {"email": email, "client_ip": CLIENT_IP}
        assert "password" not in str(audit.metadata_json)
        owner = await session.get(User, auth_harness.owner_id)
        assert owner.last_login_at is None


async def test_login_rate_limit_survives_fresh_client_and_application(auth_client, auth_harness):
    auth_harness.settings.login_max_attempts = 2
    response = await login(auth_client, OWNER_EMAIL.upper(), "Wrong-Password123!")
    assert response.status_code == 401
    second_application = auth_harness.second_application()
    async with auth_harness.client(application=second_application) as worker_client:
        response = await login(worker_client, OWNER_EMAIL, "Wrong-Password123!")
        assert response.status_code == 401
        # Even the correct password is blocked while the shared failure window
        # is exhausted. A process-local limiter cannot satisfy this regression.
        blocked = await login(worker_client)
        assert blocked.status_code == 429
        assert "set-cookie" not in blocked.headers
    second_application.dependency_overrides.clear()
    async with auth_harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(LoginAttempt)) == 2
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 2
        assert (await session.get(User, auth_harness.owner_id)).last_login_at is None


async def test_login_rate_limit_is_scoped_to_normalized_email_and_client_ip(auth_client, auth_harness):
    auth_harness.settings.login_max_attempts = 1
    assert (await login(auth_client, OWNER_EMAIL, "Wrong-Password123!")).status_code == 401
    assert (await login(auth_client, OWNER_EMAIL.upper())).status_code == 429
    assert (await login(auth_client, VIEWER_EMAIL, VIEWER_PASSWORD)).status_code == 200
    async with auth_harness.client(ip="192.0.2.11") as other_ip_client:
        assert (await login(other_ip_client)).status_code == 200
    async with auth_harness.maker() as session:
        row = (await session.scalars(select(LoginAttempt))).one()
        assert (row.email, row.client_ip) == (OWNER_EMAIL, CLIENT_IP)


async def test_successful_login_clears_only_matching_failure_records(auth_client, auth_harness):
    async with auth_harness.maker() as session:
        session.add_all([
            LoginAttempt(email=OWNER_EMAIL, client_ip=CLIENT_IP),
            LoginAttempt(email=OWNER_EMAIL, client_ip="192.0.2.11"),
            LoginAttempt(email=VIEWER_EMAIL, client_ip=CLIENT_IP),
        ])
        await session.commit()
    assert (await login(auth_client)).status_code == 200
    async with auth_harness.maker() as session:
        rows = list((await session.scalars(select(LoginAttempt))).all())
        assert {(row.email, row.client_ip) for row in rows} == {
            (OWNER_EMAIL, "192.0.2.11"), (VIEWER_EMAIL, CLIENT_IP),
        }


async def test_expired_failure_window_is_ignored_and_pruned(auth_client, auth_harness):
    auth_harness.settings.login_max_attempts = 1
    expired = datetime.now(timezone.utc) - timedelta(seconds=auth_harness.settings.login_window_seconds + 60)
    async with auth_harness.maker() as session:
        session.add(LoginAttempt(email=OWNER_EMAIL, client_ip=CLIENT_IP, created_at=expired))
        await session.commit()
    response = await login(auth_client, OWNER_EMAIL, "Wrong-Password123!")
    assert response.status_code == 401, response.text
    async with auth_harness.maker() as session:
        row = (await session.scalars(select(LoginAttempt))).one()
        assert auth_harness.api.ensure_utc(row.created_at) > expired


async def test_inactive_workspace_login_is_rejected_without_session_cookie(auth_client, auth_harness):
    async with auth_harness.maker() as session:
        (await session.get(Workspace, auth_harness.workspace_id)).is_active = False
        await session.commit()
    response = await login(auth_client)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers
    async with auth_harness.maker() as session:
        assert (await session.get(User, auth_harness.owner_id)).last_login_at is None
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 0


@pytest.mark.parametrize("credential", ["absent", "invalid-jwt", "expired-jwt", "inactive-user"])
async def test_me_rejects_missing_invalid_expired_or_disabled_user(auth_client, auth_harness, credential):
    headers = {}
    if credential in {"expired-jwt", "inactive-user"}:
        _, token = await authenticated_login(auth_client)
        auth_client.cookies.clear()
        if credential == "expired-jwt":
            async with auth_harness.maker() as session:
                user = await session.get(User, auth_harness.owner_id)
                expired_settings = auth_harness.settings.model_copy(update={"access_token_minutes": -1})
                token = security.create_access_token(user, expired_settings)
        else:
            async with auth_harness.maker() as session:
                (await session.get(User, auth_harness.owner_id)).is_active = False
                await session.commit()
        headers = {"Authorization": f"Bearer {token}"}
    elif credential == "invalid-jwt":
        headers = {"Authorization": "Bearer not-a-valid-jwt"}
    response = await auth_client.get(f"{PREFIX}/auth/me", headers=headers)
    assert response.status_code == 401, response.text
    assert "set-cookie" not in response.headers


async def test_me_rotates_root_csrf_cookie_and_logout_deletes_same_cookie_paths(auth_client, auth_harness):
    old_csrf, _ = await authenticated_login(auth_client)
    me = await auth_client.get(f"{PREFIX}/auth/me")
    assert me.status_code == 200
    csrf = me.json()["csrf_token"]
    assert csrf != old_csrf
    cookies = parse_cookies(me)
    assert cookies[security.CSRF_COOKIE_NAME].value == csrf
    assert cookies[security.CSRF_COOKIE_NAME]["path"] == "/"
    assert not cookies[security.CSRF_COOKIE_NAME]["httponly"]
    stale = await auth_client.post(f"{PREFIX}/auth/logout", headers={"X-CSRF-Token": old_csrf})
    assert stale.status_code == 403
    logout = await auth_client.post(f"{PREFIX}/auth/logout", headers={"X-CSRF-Token": csrf})
    assert logout.status_code == 200, logout.text
    deleted = parse_cookies(logout)
    for name in (security.COOKIE_NAME, security.CSRF_COOKIE_NAME):
        assert deleted[name]["path"] == "/"
        assert deleted[name]["max-age"] == "0"
        assert name not in auth_client.cookies
    assert (await auth_client.get(f"{PREFIX}/auth/me")).status_code == 401
    async with auth_harness.maker() as session:
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "auth.logout"))
        assert audit.user_id == auth_harness.owner_id


MUTATIONS = [
    pytest.param("/api-keys", {"name": "csrf-audit-key"}, ApiKey, 200, id="require-csrf"),
    pytest.param(
        "/library/items", {"name": "CSRF audit item", "check_now": False}, SoftwareLibraryItem, 201,
        id="require-role-csrf",
    ),
]


@pytest.mark.parametrize("path,payload,model,success_status", MUTATIONS)
@pytest.mark.parametrize("csrf_problem", ["missing-header", "missing-cookie", "mismatch"])
async def test_cookie_mutations_reject_invalid_csrf(
    auth_client, auth_harness, path, payload, model, success_status, csrf_problem,
):
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    if csrf_problem == "missing-header":
        headers = {}
    elif csrf_problem == "missing-cookie":
        auth_client.cookies.delete(security.CSRF_COOKIE_NAME)
    else:
        headers = {"X-CSRF-Token": "forged-csrf-token"}
    response = await auth_client.post(PREFIX + path, json=payload, headers=headers)
    assert response.status_code == 403, response.text
    assert "CSRF" in response.json()["detail"]
    async with auth_harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert list((await session.scalars(select(AuditLog.action))).all()) == ["auth.login"]


@pytest.mark.parametrize("path,payload,model,success_status", MUTATIONS)
@pytest.mark.parametrize("mode", ["cookie", "bearer"])
async def test_real_cookie_and_bearer_mutations_succeed_with_correct_csrf_policy(
    auth_client, auth_harness, path, payload, model, success_status, mode,
):
    csrf, token = await authenticated_login(auth_client)
    if mode == "cookie":
        headers = {"X-CSRF-Token": csrf}
    else:
        auth_client.cookies.clear()
        headers = {"Authorization": f"Bearer {token}"}
    response = await auth_client.post(PREFIX + path, json=payload, headers=headers)
    assert response.status_code == success_status, response.text
    async with auth_harness.maker() as session:
        row = await session.get(model, response.json()["id"])
        assert row.workspace_id == auth_harness.workspace_id


@pytest.mark.parametrize("path,payload,model,success_status", MUTATIONS)
async def test_forged_non_bearer_authorization_cannot_bypass_cookie_csrf(
    auth_client, auth_harness, path, payload, model, success_status,
):
    await authenticated_login(auth_client)
    # get_current_user ignores Basic; both CSRF dependencies must therefore
    # still require the double-submit token for the access-cookie identity.
    response = await auth_client.post(
        PREFIX + path,
        json=payload,
        headers={"Authorization": "Basic forged-not-an-authenticated-credential"},
    )
    async with auth_harness.maker() as session:
        persisted = await session.scalar(select(func.count()).select_from(model))
    assert response.status_code == 403, f"Cookie CSRF bypass: HTTP {response.status_code}, rows persisted={persisted}"
    assert persisted == 0


@pytest.mark.parametrize("header", [
    {"Authorization": "Bearer invalid-explicit-token"},
    {"X-API-Key": "psr_invalid_explicit_key"},
])
async def test_invalid_explicit_credentials_never_fall_back_to_valid_cookie(auth_client, auth_harness, header):
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(
        f"{PREFIX}/api-keys", json={"name": "must-not-exist"}, headers={**header, "X-CSRF-Token": csrf},
    )
    assert response.status_code == 401, response.text
    async with auth_harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(ApiKey)) == 0


@pytest.mark.parametrize("current_password,new_password", [
    ("Wrong-Password123!", NEW_PASSWORD), (PASSWORD, PASSWORD),
])
async def test_password_change_rejects_wrong_current_or_unchanged_password(
    auth_client, auth_harness, current_password, new_password,
):
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(
        f"{PREFIX}/auth/change-password",
        headers={"X-CSRF-Token": csrf},
        json={"current_password": current_password, "new_password": new_password},
    )
    assert response.status_code == 400, response.text
    async with auth_harness.maker() as session:
        user = await session.get(User, auth_harness.owner_id)
        assert user.token_version == 0
        assert security.verify_password(PASSWORD, user.password_hash)
        assert await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "auth.password_changed")
        ) == 0


@pytest.mark.parametrize("old_credential", ["cookie", "bearer"])
async def test_password_change_commits_version_and_revokes_old_http_token(auth_client, auth_harness, old_credential):
    csrf, old_token = await authenticated_login(auth_client)
    changed = await auth_client.post(
        f"{PREFIX}/auth/change-password",
        headers={"X-CSRF-Token": csrf},
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"status": "password_changed"}
    async with auth_harness.maker() as session:
        user = await session.get(User, auth_harness.owner_id)
        version, new_hash_matches = user.token_version, security.verify_password(NEW_PASSWORD, user.password_hash)
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "auth.password_changed"))
        assert audit is not None and audit.resource_id == auth_harness.owner_id
    if old_credential == "bearer":
        auth_client.cookies.clear()
        response = await auth_client.get(f"{PREFIX}/auth/me", headers={"Authorization": f"Bearer {old_token}"})
    else:
        response = await auth_client.get(f"{PREFIX}/auth/me")
    assert response.status_code == 401, (
        f"Old {old_credential} token still accepted: HTTP {response.status_code}; "
        f"persisted token_version={version}, new password persisted={new_hash_matches}"
    )
    assert version == 1 and new_hash_matches
    auth_client.cookies.clear()
    assert (await login(auth_client, password=PASSWORD)).status_code == 401
    assert (await login(auth_client, password=NEW_PASSWORD)).status_code == 200


async def test_db_token_version_check_is_enforced_on_real_http_auth(auth_client, auth_harness):
    _, old_token = await authenticated_login(auth_client)
    async with auth_harness.maker() as session:
        user = await session.get(User, auth_harness.owner_id)
        user.token_version += 1
        await session.commit()
        fresh_token = security.create_access_token(user, auth_harness.settings)
    assert (await auth_client.get(f"{PREFIX}/auth/me")).status_code == 401
    auth_client.cookies.clear()
    stale = await auth_client.get(f"{PREFIX}/auth/me", headers={"Authorization": f"Bearer {old_token}"})
    assert stale.status_code == 401
    fresh = await auth_client.get(f"{PREFIX}/auth/me", headers={"Authorization": f"Bearer {fresh_token}"})
    assert fresh.status_code == 200, fresh.text


TEAM_CREATE = {
    "email": "created-by-audit@example.com", "display_name": "Audit member",
    "password": "Audit-Member-Password123!", "role": "viewer",
}
FORBIDDEN_VIEWER_OPERATIONS = [
    pytest.param("POST", "/crawl/tencent", None, id="crawl"),
    pytest.param("POST", "/source-health/tencent/probe", None, id="probe"),
    pytest.param("POST", "/team", TEAM_CREATE, id="team-create"),
    pytest.param("PATCH", "/team/{owner_id}", {"role": "owner"}, id="team-update"),
    pytest.param("GET", "/api-keys", None, id="key-list"),
    pytest.param("POST", "/api-keys", {"name": "forbidden-viewer-key"}, id="key-create"),
    pytest.param("DELETE", "/api-keys/nonexistent-key", None, id="key-revoke"),
]


@pytest.mark.parametrize("method,path,payload", FORBIDDEN_VIEWER_OPERATIONS)
async def test_viewer_cannot_crawl_probe_manage_team_or_api_keys(auth_client, auth_harness, method, path, payload):
    csrf, _ = await authenticated_login(auth_client, VIEWER_EMAIL, VIEWER_PASSWORD)
    response = await auth_client.request(
        method, PREFIX + path.format(owner_id=auth_harness.owner_id),
        json=payload, headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 403, response.text
    assert "CSRF" not in response.json()["detail"], "Expected role denial with valid CSRF"
    async with auth_harness.maker() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 4
        assert await session.scalar(select(func.count()).select_from(ApiKey)) == 0
        assert await session.scalar(select(func.count()).select_from(CrawlRun)) == 0
        assert list((await session.scalars(select(AuditLog.action))).all()) == ["auth.login"]
        assert (await session.get(User, auth_harness.owner_id)).role == UserRole.OWNER


@pytest.mark.parametrize("method,path,payload", [
    ("POST", "/team", TEAM_CREATE),
    ("PATCH", "/team/{viewer_id}", {"role": "admin"}),
])
async def test_admin_still_cannot_perform_owner_only_team_management(auth_client, auth_harness, method, path, payload):
    csrf, _ = await authenticated_login(auth_client, ADMIN_EMAIL)
    response = await auth_client.request(
        method, PREFIX + path.format(viewer_id=auth_harness.viewer_id), json=payload, headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 403, response.text
    async with auth_harness.maker() as session:
        assert (await session.get(User, auth_harness.viewer_id)).role == UserRole.VIEWER
        assert await session.scalar(select(func.count()).select_from(User)) == 4


async def test_owner_team_creation_is_persisted_scoped_and_duplicate_safe(auth_client, auth_harness):
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    response = await auth_client.post(f"{PREFIX}/team", json=TEAM_CREATE, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["workspace_id"] == auth_harness.workspace_id and body["role"] == "viewer"
    assert "password_hash" not in body
    async with auth_harness.maker() as session:
        member = await session.get(User, body["id"])
        assert security.verify_password(TEAM_CREATE["password"], member.password_hash)
        assert member.password_hash != TEAM_CREATE["password"]
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "team.user_created"))
        assert (audit.resource_id, audit.workspace_id) == (member.id, auth_harness.workspace_id)
    duplicate = await auth_client.post(
        f"{PREFIX}/team", json={**TEAM_CREATE, "email": TEAM_CREATE["email"].upper()}, headers=headers,
    )
    assert duplicate.status_code == 409
    team = await auth_client.get(f"{PREFIX}/team")
    assert {member["email"] for member in team.json()} == {
        OWNER_EMAIL, VIEWER_EMAIL, ADMIN_EMAIL, TEAM_CREATE["email"],
    }


@pytest.mark.parametrize("resource", ["team-member", "api-key"])
async def test_workspace_owner_cannot_mutate_other_workspace_resource(auth_client, auth_harness, resource):
    if resource == "api-key":
        async with auth_harness.client() as other_client:
            csrf, _ = await authenticated_login(other_client, OTHER_EMAIL)
            created = await other_client.post(
                f"{PREFIX}/api-keys", json={"name": "other-workspace-key"}, headers={"X-CSRF-Token": csrf},
            )
            assert created.status_code == 200
            resource_id = created.json()["id"]
    else:
        resource_id = auth_harness.other_id
    csrf, _ = await authenticated_login(auth_client)
    if resource == "team-member":
        response = await auth_client.patch(
            f"{PREFIX}/team/{resource_id}", json={"display_name": "Cross-workspace attack"},
            headers={"X-CSRF-Token": csrf},
        )
    else:
        response = await auth_client.delete(f"{PREFIX}/api-keys/{resource_id}", headers={"X-CSRF-Token": csrf})
        keys = await auth_client.get(f"{PREFIX}/api-keys")
        assert keys.status_code == 200 and keys.json() == []
    assert response.status_code == 404, response.text
    async with auth_harness.maker() as session:
        if resource == "team-member":
            assert (await session.get(User, resource_id)).display_name == "other"
        else:
            assert (await session.get(ApiKey, resource_id)).is_active


@pytest.mark.parametrize("credential", ["cookie", "bearer"])
async def test_owner_password_reset_revokes_members_old_http_token(auth_client, auth_harness, credential):
    async with auth_harness.client() as member_client:
        _, old_token = await authenticated_login(member_client, VIEWER_EMAIL, VIEWER_PASSWORD)
        csrf, _ = await authenticated_login(auth_client)
        response = await auth_client.patch(
            f"{PREFIX}/team/{auth_harness.viewer_id}", json={"password": NEW_PASSWORD},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200, response.text
        async with auth_harness.maker() as session:
            member = await session.get(User, auth_harness.viewer_id)
            assert security.verify_password(NEW_PASSWORD, member.password_hash)
            version = member.token_version
        headers = {}
        if credential == "bearer":
            member_client.cookies.clear()
            headers = {"Authorization": f"Bearer {old_token}"}
        stale = await member_client.get(f"{PREFIX}/auth/me", headers=headers)
        assert stale.status_code == 401, f"Member reset left {credential} token valid; token_version={version}"
        assert version == 1
        member_client.cookies.clear()
        assert (await login(member_client, VIEWER_EMAIL, NEW_PASSWORD)).status_code == 200


async def test_api_key_http_lifecycle_auth_scope_usage_and_self_revocation(auth_client, auth_harness):
    key = await create_key(auth_client)
    async with auth_harness.maker() as session:
        row = await session.get(ApiKey, key["id"])
        assert row.workspace_id == auth_harness.workspace_id
        assert row.created_by_user_id == auth_harness.owner_id
        assert row.key_hash == security.hash_api_key(key["key"]) and row.key_hash != key["key"]
        assert row.prefix == key["key"][:12]
        assert row.last_used_at is None
        created_audit = await session.scalar(select(AuditLog).where(AuditLog.action == "api_key.created"))
        assert (created_audit.resource_id, created_audit.workspace_id) == (row.id, auth_harness.workspace_id)
    async with auth_harness.client() as key_client:
        key_client.headers["X-API-Key"] = key["key"]
        me = await key_client.get(f"{PREFIX}/auth/me")
        assert me.status_code == 200, me.text
        assert me.json()["workspace"]["id"] == auth_harness.workspace_id
        team = await key_client.get(f"{PREFIX}/team")
        assert team.status_code == 200
        assert {user["email"] for user in team.json()} == {OWNER_EMAIL, ADMIN_EMAIL, VIEWER_EMAIL}
        keys = await key_client.get(f"{PREFIX}/api-keys")
        assert keys.status_code == 200
        assert {row["id"] for row in keys.json()} == {key["id"]}
        assert all("key" not in row and "key_hash" not in row for row in keys.json())
        async with auth_harness.maker() as session:
            assert (await session.get(ApiKey, key["id"])).last_used_at is not None
        # Valid API-key authentication is explicitly CSRF-exempt even though
        # /auth/me has issued a CSRF cookie to this otherwise cookieless client.
        revoked = await key_client.delete(f"{PREFIX}/api-keys/{key['id']}")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json() == {"status": "revoked"}
        assert (await key_client.get(f"{PREFIX}/auth/me")).status_code == 401
    async with auth_harness.maker() as session:
        assert not (await session.get(ApiKey, key["id"])).is_active
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "api_key.revoked"))
        assert (audit.resource_id, audit.workspace_id) == (key["id"], auth_harness.workspace_id)


@pytest.mark.parametrize("state", ["expired", "revoked", "inactive-creator"])
async def test_api_key_rejects_expired_revoked_or_inactive_creator(auth_client, auth_harness, state):
    _, raw = await seed_key(
        auth_harness, creator_id=auth_harness.owner_id, active=state != "revoked",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=60) if state == "expired" else None,
    )
    if state == "inactive-creator":
        async with auth_harness.maker() as session:
            (await session.get(User, auth_harness.owner_id)).is_active = False
            await session.commit()
    response = await auth_client.get(f"{PREFIX}/auth/me", headers={"X-API-Key": raw})
    assert response.status_code == 401, response.text


async def test_api_key_orphan_creator_falls_back_only_to_own_workspace_owner(auth_client, auth_harness):
    _, raw = await seed_key(auth_harness, creator_id=None)
    me = await auth_client.get(f"{PREFIX}/auth/me", headers={"X-API-Key": raw})
    assert me.status_code == 200, me.text
    assert me.json()["user"]["id"] == auth_harness.owner_id
    assert me.json()["workspace"]["id"] == auth_harness.workspace_id
    team = await auth_client.get(f"{PREFIX}/team", headers={"X-API-Key": raw})
    assert OTHER_EMAIL not in {user["email"] for user in team.json()}


async def test_api_key_creator_moving_workspaces_cannot_redirect_key_scope(auth_client, auth_harness):
    key = await create_key(auth_client)
    async with auth_harness.maker() as session:
        # All rows start valid and the DB permits this change. The key remains
        # bound to workspace A while its creator moves to workspace B.
        (await session.get(User, auth_harness.owner_id)).workspace_id = auth_harness.other_workspace_id
        await session.commit()
    auth_client.cookies.clear()
    response = await auth_client.get(f"{PREFIX}/team", headers={"X-API-Key": key["key"]})
    observed = response.json()
    assert response.status_code == 401, f"Old workspace key was redirected into another workspace: {observed}"


@pytest.mark.parametrize("credential", ["cookie", "bearer", "api-key"])
async def test_workspace_deactivation_revokes_existing_http_credentials(auth_client, auth_harness, credential):
    if credential == "api-key":
        key = await create_key(auth_client)
        headers = {"X-API-Key": key["key"]}
        auth_client.cookies.clear()
    else:
        _, token = await authenticated_login(auth_client)
        headers = {}
        if credential == "bearer":
            auth_client.cookies.clear()
            headers = {"Authorization": f"Bearer {token}"}
    async with auth_harness.maker() as session:
        (await session.get(Workspace, auth_harness.workspace_id)).is_active = False
        await session.commit()
    response = await auth_client.get(f"{PREFIX}/auth/me", headers=headers)
    assert response.status_code in {401, 403}, f"Inactive workspace still accessible using {credential}: {response.text}"

@pytest.mark.parametrize("resource", ["team", "audit-logs"])
@pytest.mark.parametrize("email,password", [(ADMIN_EMAIL, PASSWORD), (VIEWER_EMAIL, VIEWER_PASSWORD)])
async def test_only_owner_can_delete_team_or_audits(auth_client, email, password, resource):
    csrf, _ = await authenticated_login(auth_client, email, password)
    response = await auth_client.delete(f"{PREFIX}/{resource}/{uuid4()}", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 403


@pytest.mark.parametrize("resource", ["team", "audit-logs"])
async def test_deletion_requires_csrf(auth_client, resource):
    await authenticated_login(auth_client)
    response = await auth_client.delete(f"{PREFIX}/{resource}/{uuid4()}")
    assert response.status_code == 403


async def test_member_deletion_revokes_access_and_preserves_history(auth_client, auth_harness):
    async with auth_harness.client() as member_client:
        _, token = await authenticated_login(member_client, VIEWER_EMAIL, VIEWER_PASSWORD)
    key_id, raw_key = await seed_key(auth_harness, creator_id=auth_harness.viewer_id)
    other_key_id, _ = await seed_key(auth_harness, creator_id=auth_harness.owner_id)
    async with auth_harness.maker() as session:
        own_channel = NotificationChannel(workspace_id=auth_harness.workspace_id, name="member channel", channel_type=ChannelType.WEBHOOK, config_encrypted="fixture", is_enabled=True, created_by_api_key_id=key_id)
        other_channel = NotificationChannel(workspace_id=auth_harness.workspace_id, name="owner channel", channel_type=ChannelType.WEBHOOK, config_encrypted="fixture", is_enabled=True, created_by_api_key_id=other_key_id)
        own_rule = WatchRule(workspace_id=auth_harness.workspace_id, name="member rule", is_enabled=True, created_by_api_key_id=key_id)
        other_rule = WatchRule(workspace_id=auth_harness.workspace_id, name="owner rule", is_enabled=True, created_by_api_key_id=other_key_id)
        session.add_all([own_channel, other_channel, own_rule, other_rule])
        await session.commit()
        own_channel_id, other_channel_id, own_rule_id, other_rule_id = own_channel.id, other_channel.id, own_rule.id, other_rule.id
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.delete(f"{PREFIX}/team/{auth_harness.viewer_id}", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 204, response.text
    async with auth_harness.maker() as session:
        assert await session.get(User, auth_harness.viewer_id) is None
        key = await session.get(ApiKey, key_id)
        assert key.is_active is False
        assert key.created_by_user_id is None
        assert key.key_hash != security.hash_api_key(raw_key)
        assert not (await session.get(NotificationChannel, own_channel_id)).is_enabled
        assert not (await session.get(WatchRule, own_rule_id)).is_enabled
        assert (await session.get(NotificationChannel, other_channel_id)).is_enabled
        assert (await session.get(WatchRule, other_rule_id)).is_enabled
        assert (await session.get(ApiKey, other_key_id)).is_active
        history = (await session.scalars(select(AuditLog).where(AuditLog.action == "auth.login"))).all()
        assert any(log.user_id is None for log in history)
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "team.user_deleted"))
        assert audit.resource_id == auth_harness.viewer_id
        assert audit.metadata_json["invalidated_api_keys"] == 1
    # Re-enabling the orphaned record must never restore the deleted member's
    # old secret, even though orphaned full keys otherwise act as an owner.
    enabled = await auth_client.post(f"{PREFIX}/api-keys/{key_id}/enable", headers={"X-CSRF-Token": csrf})
    assert enabled.status_code == 200, enabled.text
    async with auth_harness.client() as old_client:
        for headers in ({"Authorization": f"Bearer {token}"}, {"X-API-Key": raw_key}):
            result = await old_client.get(f"{PREFIX}/team", headers=headers)
            assert result.status_code == 401


async def test_member_deletion_protects_self_and_workspace(auth_client, auth_harness):
    csrf, _ = await authenticated_login(auth_client)
    for target, expected in [(auth_harness.owner_id, 400), (auth_harness.other_id, 404), (str(uuid4()), 404)]:
        response = await auth_client.delete(f"{PREFIX}/team/{target}", headers={"X-CSRF-Token": csrf})
        assert response.status_code == expected
    async with auth_harness.maker() as session:
        assert await session.get(User, auth_harness.owner_id) is not None
        assert await session.get(User, auth_harness.other_id) is not None


async def test_audit_deletion_scoped_and_recorded(auth_client, auth_harness):
    async with auth_harness.maker() as session:
        own = AuditLog(workspace_id=auth_harness.workspace_id, action="fixture.own")
        other = AuditLog(workspace_id=auth_harness.other_workspace_id, action="fixture.other")
        session.add_all([own, other])
        await session.commit()
        own_id, other_id = own.id, other.id
    csrf, _ = await authenticated_login(auth_client)
    for target, expected in [(other_id, 404), (own_id, 204), (own_id, 404)]:
        response = await auth_client.delete(f"{PREFIX}/audit-logs/{target}", headers={"X-CSRF-Token": csrf})
        assert response.status_code == expected, response.text
    async with auth_harness.maker() as session:
        assert await session.get(AuditLog, own_id) is None
        assert await session.get(AuditLog, other_id) is not None
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "audit_log.deleted"))
        assert audit.resource_id == own_id
        assert audit.metadata_json == {"deleted_action": "fixture.own"}


@pytest.mark.parametrize("creator", ["owner", "orphan"])
async def test_admin_cannot_manage_keys_that_authenticate_as_owner(auth_client, auth_harness, creator):
    creator_id = auth_harness.owner_id if creator == "owner" else None
    key_id, raw = await seed_key(auth_harness, creator_id=creator_id, active=False)
    csrf, _ = await authenticated_login(auth_client, ADMIN_EMAIL, PASSWORD)
    headers = {"X-CSRF-Token": csrf}
    # A known revoked secret must not be reactivated as the owner's identity;
    # rotation must not reveal a new secret and scope/expiry edits must not
    # turn a previously shared credential into an owner credential.
    for method, suffix, data in [
        ("POST", "/enable", None),
        ("POST", "/rotate", None),
        ("PATCH", "", {"scope": "full"}),
        ("PATCH", "", {"expires_in_days": 30}),
    ]:
        response = await auth_client.request(method, f"{PREFIX}/api-keys/{key_id}{suffix}", headers=headers, json=data)
        assert response.status_code == 403, response.text
    async with auth_harness.maker() as session:
        key = await session.get(ApiKey, key_id)
        assert not key.is_active
        assert key.key_hash == security.hash_api_key(raw)


async def test_admin_can_manage_own_key(auth_client, auth_harness):
    key_id, _ = await seed_key(auth_harness, creator_id=auth_harness.admin_id)
    csrf, _ = await authenticated_login(auth_client, ADMIN_EMAIL, PASSWORD)
    headers = {"X-CSRF-Token": csrf}
    assert (await auth_client.patch(f"{PREFIX}/api-keys/{key_id}", headers=headers, json={"name": "renamed"})).status_code == 200
    rotated = await auth_client.post(f"{PREFIX}/api-keys/{key_id}/rotate", headers=headers)
    assert rotated.status_code == 200, rotated.text
    async with auth_harness.client() as key_client:
        result = await key_client.get(f"{PREFIX}/auth/me", headers={"X-API-Key": rotated.json()["key"]})
        assert result.status_code == 200 and result.json()["user"]["role"] == "admin"


async def test_key_management_capabilities_match_server_guards(auth_client, auth_harness):
    owner_key, _ = await seed_key(auth_harness, creator_id=auth_harness.owner_id, active=False)
    orphan_key, _ = await seed_key(auth_harness, creator_id=None, active=False)
    admin_key, _ = await seed_key(auth_harness, creator_id=auth_harness.admin_id, active=False)
    expired_key, _ = await seed_key(auth_harness, creator_id=auth_harness.admin_id, active=False,
                                    expires_at=datetime.now(timezone.utc)-timedelta(days=1))
    inactive_key, _ = await seed_key(auth_harness, creator_id=auth_harness.viewer_id, active=False)
    async with auth_harness.maker() as session:
        (await session.get(User, auth_harness.viewer_id)).is_active = False
        await session.commit()
    await authenticated_login(auth_client, ADMIN_EMAIL, PASSWORD)
    for endpoint in ("/api-keys", "/api-keys/usage"):
        response = await auth_client.get(PREFIX + endpoint)
        assert response.status_code == 200, response.text
        keys = {key["id"]: key for key in response.json()}
        assert not keys[owner_key]["can_manage"] and not keys[owner_key]["can_enable"]
        assert not keys[orphan_key]["can_manage"] and not keys[orphan_key]["can_enable"]
        assert keys[admin_key]["can_manage"] and keys[admin_key]["can_enable"]
        assert keys[expired_key]["can_manage"] and not keys[expired_key]["can_enable"]
        assert keys[inactive_key]["can_manage"] and not keys[inactive_key]["can_enable"]
    await authenticated_login(auth_client, OWNER_EMAIL, PASSWORD)
    owner_view = {key["id"]: key for key in (await auth_client.get(f"{PREFIX}/api-keys")).json()}
    assert owner_view[owner_key]["can_manage"] and owner_view[owner_key]["can_enable"]
    assert owner_view[orphan_key]["can_manage"] and owner_view[orphan_key]["can_enable"]
    assert not owner_view[inactive_key]["can_enable"]


async def test_open_api_and_subscription_reject_inactive_or_moved_key_creator(auth_client, auth_harness):
    from app.services.api_access import subscription_delivery_allowed

    @auth_harness.application.get("/test-open-identity")
    async def open_identity(key: ApiKey = Depends(security.get_open_api_key)):
        return {"id": key.id}

    key_id, raw = await seed_key(auth_harness, creator_id=auth_harness.viewer_id)
    async with auth_harness.maker() as session:
        key = await session.get(ApiKey, key_id)
        key.scopes = ["catalog:webhook"]
        creator = await session.get(User, auth_harness.viewer_id)
        creator.is_active = False
        await session.commit()
        assert not await subscription_delivery_allowed(session, key_id, auth_harness.workspace_id, auth_harness.settings.model_copy(update={"open_api_subscriptions_enabled": True}))
    assert (await auth_client.get("/test-open-identity", headers={"X-API-Key": raw})).status_code == 401
    async with auth_harness.maker() as session:
        creator = await session.get(User, auth_harness.viewer_id)
        creator.is_active = True
        await session.commit()
    assert (await auth_client.get("/test-open-identity", headers={"X-API-Key": raw})).status_code == 200
    async with auth_harness.maker() as session:
        creator = await session.get(User, auth_harness.viewer_id)
        creator.workspace_id = auth_harness.other_workspace_id
        await session.commit()
        assert not await subscription_delivery_allowed(session, key_id, auth_harness.workspace_id, auth_harness.settings.model_copy(update={"open_api_subscriptions_enabled": True}))
    assert (await auth_client.get("/test-open-identity", headers={"X-API-Key": raw})).status_code == 401


async def test_audit_pagination_and_workspace_cleanup(auth_client, auth_harness):
    now = datetime.now(timezone.utc)
    async with auth_harness.maker() as session:
        session.add_all([
            AuditLog(workspace_id=auth_harness.workspace_id, action=f"old.{i}", created_at=now-timedelta(days=60, seconds=i))
            for i in range(105)
        ])
        session.add(AuditLog(workspace_id=auth_harness.workspace_id, action="recent", created_at=now))
        session.add(AuditLog(workspace_id=auth_harness.other_workspace_id, action="other.old", created_at=now-timedelta(days=60)))
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    first = await auth_client.get(f"{PREFIX}/audit-logs?limit=100&offset=0")
    second = await auth_client.get(f"{PREFIX}/audit-logs?limit=100&offset=100")
    assert first.status_code == second.status_code == 200
    assert len(first.json()) == 100 and len(second.json()) >= 6
    assert not ({row["id"] for row in first.json()} & {row["id"] for row in second.json()})
    assert all(row["action"] != "other.old" for row in first.json() + second.json())
    preview = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json={"older_than_days": 30})
    assert preview.status_code == 200 and preview.json()["matched"] == 105
    cutoff = preview.json()["cutoff"]
    missing_preview = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json={"older_than_days": 30, "dry_run": False})
    assert missing_preview.status_code == 422
    done = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json={"older_than_days": 30, "dry_run": False, "cutoff": cutoff})
    assert done.status_code == 200 and done.json()["deleted"] == 105
    async with auth_harness.maker() as session:
        actions = (await session.scalars(select(AuditLog.action))).all()
        assert "recent" in actions and "other.old" in actions
        assert "old.0" not in actions
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "audit_logs.cleaned"))
        assert audit.metadata_json["deleted"] == 105
        assert audit.workspace_id == auth_harness.workspace_id


@pytest.mark.parametrize("email,password", [(ADMIN_EMAIL, PASSWORD), (VIEWER_EMAIL, VIEWER_PASSWORD)])
async def test_audit_cleanup_requires_owner(auth_client, email, password):
    csrf, _ = await authenticated_login(auth_client, email, password)
    response = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers={"X-CSRF-Token": csrf}, json={})
    assert response.status_code == 403


async def test_audit_cleanup_requires_csrf_and_valid_cutoff(auth_client):
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", json={})
    assert response.status_code == 403
    response = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers={"X-CSRF-Token": csrf}, json={"older_than_days": 30, "cutoff": datetime.now(timezone.utc).isoformat()})
    assert response.status_code == 422


async def test_audit_cleanup_all_preserves_records_after_preview(auth_client, auth_harness):
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    preview = (await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json={})).json()
    assert preview["matched"] >= 1
    cutoff = datetime.fromisoformat(preview["cutoff"])
    async with auth_harness.maker() as session:
        session.add(AuditLog(workspace_id=auth_harness.workspace_id, action="after_preview", created_at=cutoff + timedelta(seconds=1)))
        await session.commit()
    response = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers,
                                      json={"dry_run": False, "cutoff": preview["cutoff"]})
    assert response.status_code == 200 and response.json()["deleted"] == preview["matched"]
    async with auth_harness.maker() as session:
        actions = (await session.scalars(select(AuditLog.action).where(AuditLog.workspace_id == auth_harness.workspace_id))).all()
        assert sorted(actions) == ["after_preview", "audit_logs.cleaned"]


async def test_audit_cleanup_batches_share_one_record_and_fixed_cutoff(auth_client, auth_harness, monkeypatch):
    monkeypatch.setattr(auth_harness.api, "AUDIT_CLEANUP_BATCH", 2)
    now = datetime.now(timezone.utc)
    async with auth_harness.maker() as session:
        session.add_all(AuditLog(workspace_id=auth_harness.workspace_id, action=f"batch.{i}",
                                 created_at=now-timedelta(days=60, seconds=i)) for i in range(5))
        session.add(AuditLog(workspace_id=auth_harness.other_workspace_id, action="other.batch",
                             created_at=now-timedelta(days=60)))
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    preview = (await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers,
                                      json={"older_than_days": 30})).json()
    assert preview["matched"] == 5 and preview["batch_size"] == 2
    body = {"older_than_days": 30, "dry_run": False, "cutoff": preview["cutoff"]}
    first = (await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json=body)).json()
    assert first["deleted"] == 2 and first["remaining"] == 3 and first["operation_id"]
    body["operation_id"] = first["operation_id"]
    mismatched = await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers,
                                        json={**body, "older_than_days": 7})
    assert mismatched.status_code == 409
    second = (await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json=body)).json()
    third = (await auth_client.post(f"{PREFIX}/audit-logs/cleanup", headers=headers, json=body)).json()
    assert (second["deleted"], second["remaining"], third["deleted"], third["remaining"]) == (2, 1, 1, 0)
    assert first["operation_id"] == second["operation_id"] == third["operation_id"]
    async with auth_harness.maker() as session:
        operations = (await session.scalars(select(AuditLog).where(AuditLog.action == "audit_logs.cleaned"))).all()
        assert len(operations) == 1 and operations[0].metadata_json["deleted"] == 5
        assert await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "other.batch")) == 1
