from __future__ import annotations

from starlette._utils import get_route_path

import base64
import hashlib
import hmac
import logging
import secrets
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Cookie, Depends, Header, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import (
    API_KEY_SCOPE_CATALOG_READ,
    API_KEY_SCOPE_CATALOG_WEBHOOK,
    API_KEY_SCOPE_FULL,
    ApiKey,
    ApiKeyRateWindow,
    User,
    UserRole,
    Workspace,
)
from app.timeutil import ensure_utc, utcnow

logger = logging.getLogger(__name__)

password_hash = PasswordHasher()
COOKIE_NAME = "radar_access"
CSRF_COOKIE_NAME = "radar_csrf"

API_KEY_PREFIX = "psr_"


async def _get_session_dependency():
    from app.db import get_session

    # Closing an outer async generator does not await closure of an inner
    # async-for iterator. Release the DB session before request teardown ends.
    async with aclosing(get_session()) as sessions:
        async for session in sessions:
            yield session


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return password_hash.verify(hashed, password)
    except (VerificationError, ValueError):
        return False


def create_access_token(user: User, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    now = utcnow()
    payload = {
        "sub": user.id,
        "wid": user.workspace_id,
        "role": user.role.value,
        "ver": getattr(user, "token_version", 0),
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_minutes),
        "type": "access",
    }
    return jwt.encode(payload, settings.app_secret_key, algorithm="HS256")


def decode_access_token(token: str, settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    try:
        payload = jwt.decode(token, settings.app_secret_key, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录状态已失效") from exc
    if payload.get("type") != "access" or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效登录凭证")
    return payload


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _fernet(settings: Settings | None = None) -> Fernet:
    settings = settings or get_settings()
    raw = settings.field_encryption_key or settings.app_secret_key
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str, settings: Settings | None = None) -> str:
    return _fernet(settings).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str, settings: Settings | None = None) -> str:
    try:
        return _fernet(settings).decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise RuntimeError("无法解密通知渠道配置，请检查 FIELD_ENCRYPTION_KEY") from exc


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


# Fixed stand-in hash for the "key not found" path of the open-data API: both
# the hit and the miss branch run the same hmac.compare_digest so their timings
# line up (same anti-enumeration trick as the dummy argon2 verify on login).
_OPEN_API_DUMMY_HASH = hashlib.sha256(b"psr_open_api_dummy_key_not_a_real_secret").hexdigest()


def _constant_time_key_matches(raw_key: str, stored_hash: str | None) -> bool:
    return hmac.compare_digest(hash_api_key(raw_key), stored_hash or _OPEN_API_DUMMY_HASH)


def api_key_scopes(row: ApiKey) -> list[str]:
    """Normalize the scopes column; NULL (pre-0018 rows) means full access."""
    if not row.scopes:
        return [API_KEY_SCOPE_FULL]
    return list(row.scopes)


def extract_api_key(
    authorization: str | None,
    x_api_key: str | None,
) -> str | None:
    """Pull a raw API key from X-API-Key or a Bearer header.

    The Bearer slot is shared with session JWTs, so only tokens carrying the
    ``psr_`` key prefix are treated as API keys; anything else falls through
    (the caller decides whether that is an error or a cookie session).
    """
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token.startswith(API_KEY_PREFIX):
            return token
    return None


async def _require_active_workspace(session: AsyncSession, workspace_id: str) -> None:
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or not workspace.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="工作区不存在或已停用")


async def _user_from_token(token: str, session: AsyncSession, settings: Settings) -> User:
    payload = decode_access_token(token, settings)
    user = await session.get(User, str(payload["sub"]))
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已停用")
    try:
        token_version = int(payload.get("ver", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效登录凭证") from None
    # Moving a user between workspaces or changing their password invalidates
    # credentials issued for the previous identity scope.
    if payload.get("wid") != user.workspace_id or token_version != (user.token_version or 0):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录状态已失效，请重新登录")
    await _require_active_workspace(session, user.workspace_id)
    return user


async def get_current_user(
    request: Request = None,
    session: AsyncSession = Depends(_get_session_dependency),
    settings: Settings = Depends(get_settings),
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
    radar_access: Annotated[str | None, Cookie(alias=COOKIE_NAME)] = None,
) -> User:
    if request is not None and get_route_path(request.scope).startswith('/api/v1/open/business/'):
        user = getattr(request.state,'open_business_user',None)
        if user is None:
            raise HTTPException(status_code=403,detail='必须通过开放业务 API 权限校验')
        return user
    if x_api_key:
        key_hash = hash_api_key(x_api_key)
        row = await session.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True)))
        if row is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效 API Key")
        expires_at = ensure_utc(row.expires_at)
        if expires_at is not None and expires_at <= utcnow():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效 API Key")
        if API_KEY_SCOPE_FULL not in api_key_scopes(row):
            # Scoped keys (e.g. catalog:read) must never act as a user on
            # internal endpoints; their surface is app/open_api.py only.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="此 API Key 仅限开放数据接口使用",
            )
        await _require_active_workspace(session, row.workspace_id)
        # A key remains bound to its original workspace even if its creator
        # later moves. Only an orphaned key can use an owner of THAT workspace.
        user = await session.get(User, row.created_by_user_id) if row.created_by_user_id else None
        if user is None:
            user = await session.scalar(
                select(User).where(
                    User.workspace_id == row.workspace_id,
                    User.role == UserRole.OWNER,
                    User.is_active.is_(True),
                ).order_by(User.id).limit(1)
            )
        if user is None or not user.is_active or user.workspace_id != row.workspace_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效 API Key")
        row.last_used_at = utcnow()
        await session.commit()
        return user

    token = radar_access
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录")
    return await _user_from_token(token, session, settings)


async def _load_active_api_key(raw_key: str, session: AsyncSession) -> ApiKey:
    """Resolve an API key for the open data API (constant-time verify).

    The unique ``key_hash`` equality lookup only ever runs on a one-way hash,
    so it leaks no byte-by-byte oracle; the row it selects is then re-checked
    with ``hmac.compare_digest`` and the miss branch compares against a fixed
    dummy hash, keeping both paths' work identical. Every failure says exactly
    "无效 API Key" — no existence/expiry/revocation distinction to enumerate.
    """
    key_hash = hash_api_key(raw_key)
    row = await session.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True)))
    if row is None:
        hmac.compare_digest(key_hash, _OPEN_API_DUMMY_HASH)
        raise _unauthorized("无效 API Key")
    if not hmac.compare_digest(key_hash, row.key_hash):
        raise _unauthorized("无效 API Key")
    expires_at = ensure_utc(row.expires_at)
    if expires_at is not None and expires_at <= utcnow():
        raise _unauthorized("无效 API Key")
    await _require_active_workspace(session, row.workspace_id)
    if row.created_by_user_id:
        creator = await session.get(User, row.created_by_user_id)
        if creator is None or not creator.is_active or creator.workspace_id != row.workspace_id:
            raise _unauthorized("无效 API Key")
    return row


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "ApiKey"},
    )


# Declared as a FastAPI security scheme (not a bare Header) so the OpenAPI
# document renders the padlock and shows integrators the exact header name.
open_api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="开放数据 API Key（psr_ 前缀；catalog:read / catalog:webhook / full scope）",
)


async def get_open_api_key(
    request: Request,
    session: AsyncSession = Depends(_get_session_dependency),
    settings: Settings = Depends(get_settings),
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Security(open_api_key_header)] = None,
) -> ApiKey:
    """Auth dependency for the public read-only data API (app/open_api.py,
    app/external_api.py).

    Accepts only API keys carrying ``catalog:read`` (the default handed to
    external consumers), ``catalog:webhook`` (that plus subscription
    management) or ``full`` (internal superset); session cookies are
    deliberately not an authentication path here so external consumers get one
    predictable contract. Also enforces the per-key hourly quota and records
    the accounting snapshot on ``request.state`` so the global middleware can
    add the X-RateLimit-* headers and compensate 304 responses.
    """
    raw_key = extract_api_key(authorization, x_api_key)
    if not raw_key:
        raise _unauthorized("缺少 API Key，请通过 X-API-Key 头提供")
    row = await _load_active_api_key(raw_key, session)
    scopes = api_key_scopes(row)
    allowed_scopes = {API_KEY_SCOPE_CATALOG_READ, API_KEY_SCOPE_CATALOG_WEBHOOK, API_KEY_SCOPE_FULL,
                      'business:read','business:write','operations:manage'}
    if not allowed_scopes.intersection(scopes):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="此 API Key 无权访问开放数据接口")

    limit = row.rate_limit_per_hour if row.rate_limit_per_hour is not None else settings.open_api_rate_limit_per_hour
    request.state.open_rate_limit = {
        "key_id": row.id, "limit": limit, "count": 0,
        "window_started_at": utcnow().replace(minute=0, second=0, microsecond=0),
    }
    try:
        allowed, retry_after, count, window_start = await _consume_rate_window(session, row.id, limit)
        request.state.open_rate_limit.update(count=count, window_started_at=window_start)
        row.last_used_at = utcnow()
        await session.commit()
    except Exception:
        await session.rollback()
        # Never return an expired ORM instance after rollback or serve a
        # request whose durable quota accounting failed.
        logger.exception("open-api quota accounting unavailable")
        raise HTTPException(status_code=503, detail="调用配额暂不可用，请稍后重试",
                            headers={"Retry-After": "1"}) from None
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="API Key 已达每小时调用上限，请稍后重试",
            headers={"Retry-After": str(retry_after)},
        )
    return row


async def _consume_rate_window(
    session: AsyncSession,
    api_key_id: str,
    limit_per_hour: int,
) -> tuple[bool, int, int, datetime]:
    """Bump the fixed-hour counter for a key.

    Returns (allowed, retry_after, current_count, window_started_at): the
    count and window feed the X-RateLimit-* headers and the 304 compensation
    in app.external_api. Windows align to clock hours so the reset point is
    predictable for consumers. The upsert increments in the database, so
    concurrent API workers cannot overwrite each other's accounting.
    """
    now = utcnow()
    window_start = now.replace(minute=0, second=0, microsecond=0)
    if limit_per_hour <= 0:
        return True, 0, 0, window_start
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    statement = insert(ApiKeyRateWindow).values(
        api_key_id=api_key_id, window_started_at=window_start, request_count=1,
    ).on_conflict_do_update(
        index_elements=[ApiKeyRateWindow.api_key_id],
        set_={
            "window_started_at": window_start,
            "request_count": case((ApiKeyRateWindow.window_started_at < window_start, 1),
                                  else_=ApiKeyRateWindow.request_count + 1),
        },
    ).returning(ApiKeyRateWindow.request_count)
    count = (await session.execute(statement)).scalar_one()
    if count <= limit_per_hour:
        return True, 0, count, window_start
    retry_after = max(1, int((window_start + timedelta(hours=1) - now).total_seconds()))
    return False, retry_after, count, window_start


def require_role(*roles: UserRole):
    async def dependency(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前账号没有此操作权限")
        return user

    return dependency


def _uses_header_credentials(request: Request) -> bool:
    # Match the authentication parser, not merely the presence of a header:
    # an ignored Basic/unknown scheme still authenticates through the cookie.
    authorization = request.headers.get("authorization", "")
    return bool(request.headers.get("x-api-key")) or authorization.lower().startswith("bearer ")


def require_role_csrf(*roles: UserRole):
    """Role check + CSRF check for mutating endpoints (role first, then CSRF)."""

    async def dependency(
        request: Request,
        user: User = Depends(require_role(*roles)),
        csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE_NAME)] = None,
        csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    ) -> User:
        # Bearer/API-key clients are not vulnerable to browser cookie CSRF.
        if _uses_header_credentials(request):
            return user
        if not csrf_cookie or not csrf_header or not secrets.compare_digest(csrf_cookie, csrf_header):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败，请刷新页面后重试")
        return user

    return dependency


async def require_csrf(
    request: Request,
    user: User = Depends(get_current_user),
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE_NAME)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> User:
    # Bearer/API-key clients are not vulnerable to browser cookie CSRF.
    if _uses_header_credentials(request):
        return user
    if not csrf_cookie or not csrf_header or not secrets.compare_digest(csrf_cookie, csrf_header):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败，请刷新页面后重试")
    return user
