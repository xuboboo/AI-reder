from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import ApiKey, User, UserRole, Workspace
from app.timeutil import ensure_utc, utcnow

password_hash = PasswordHasher()
COOKIE_NAME = "radar_access"
CSRF_COOKIE_NAME = "radar_csrf"


async def _get_session_dependency():
    from app.db import get_session

    async for session in get_session():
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
    session: AsyncSession = Depends(_get_session_dependency),
    settings: Settings = Depends(get_settings),
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
    radar_access: Annotated[str | None, Cookie(alias=COOKIE_NAME)] = None,
) -> User:
    if x_api_key:
        key_hash = hash_api_key(x_api_key)
        row = await session.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True)))
        if row is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效 API Key")
        expires_at = ensure_utc(row.expires_at)
        if expires_at is not None and expires_at <= utcnow():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效 API Key")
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
