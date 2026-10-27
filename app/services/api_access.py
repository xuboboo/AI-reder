"""Small shared guards for API log visibility and subscription delivery."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import ApiKey, User, UserRole, Workspace
from app.security import api_key_scopes
from app.timeutil import ensure_utc, utcnow


async def lock_key_operator(session: AsyncSession, user: User) -> User:
    """Serialize key issuance/mutation with membership role changes."""
    await session.scalar(select(Workspace.id).where(Workspace.id == user.workspace_id).with_for_update())
    actor = await session.scalar(select(User).where(
        User.id == user.id, User.workspace_id == user.workspace_id, User.is_active.is_(True),
    ).execution_options(populate_existing=True))
    if actor is None or actor.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return actor


def can_manage_api_key(key: ApiKey, user: User, creator: User | None) -> bool:
    return user.role == UserRole.OWNER or (
        user.role == UserRole.ADMIN and creator is not None
        and creator.workspace_id == key.workspace_id and creator.role != UserRole.OWNER
    )


async def key_management_permissions(session: AsyncSession, keys: list[ApiKey], user: User) -> dict[str, tuple[bool, bool]]:
    creator_ids = {key.created_by_user_id for key in keys if key.created_by_user_id}
    creators = {creator.id: creator for creator in (await session.scalars(
        select(User).where(User.id.in_(creator_ids))
    )).all()} if creator_ids else {}
    permissions = {}
    for key in keys:
        creator = creators.get(key.created_by_user_id)
        can_manage = can_manage_api_key(key, user, creator)
        creator_ok = not key.created_by_user_id or bool(creator and creator.is_active and creator.workspace_id == key.workspace_id)
        expires = ensure_utc(key.expires_at)
        can_enable = can_manage and not key.is_active and creator_ok and (expires is None or expires > utcnow())
        permissions[key.id] = (can_manage, bool(can_enable))
    return permissions


async def require_key_management_access(session: AsyncSession, key: ApiKey, user: User) -> None:
    """Avoid granting an administrator control of an owner's full identity.

    Rotating a key reveals its new secret, and changing scope or expiry can
    make an existing secret authenticate as the key's creator. Orphaned keys
    fall back to the workspace owner, so those require owner access too.
    """
    creator = await session.get(User, key.created_by_user_id) if key.created_by_user_id else None
    if not can_manage_api_key(key, user, creator):
        raise HTTPException(status_code=403, detail="仅所有者可管理所有者或无创建者的 API Key")


async def can_view_anonymous_logs(session: AsyncSession, user: User, settings: Settings) -> bool:
    # Unattributed requests are platform data, not a tenant's data. Only the
    # deployment bootstrap workspace's OWNER can inspect raw IP/path records.
    if user.role != UserRole.OWNER:
        return False
    workspace = await session.get(Workspace, user.workspace_id)
    return bool(workspace and workspace.slug == settings.bootstrap_workspace_slug)


async def can_manage_shared_runtime(session: AsyncSession, user: User, settings: Settings) -> bool:
    """Only the deployment workspace owner may mutate global work."""
    return await can_view_anonymous_logs(session, user, settings)


async def subscription_delivery_allowed(session: AsyncSession, key_id: str | None,
                                        workspace_id: str, settings: Settings) -> bool:
    if key_id is None:
        return True
    if not settings.open_api_subscriptions_enabled:
        return False
    key = await session.get(ApiKey, key_id)
    if key is None or key.workspace_id != workspace_id or not key.is_active:
        return False
    if key.created_by_user_id:
        creator = await session.get(User, key.created_by_user_id)
        if creator is None or not creator.is_active or creator.workspace_id != workspace_id:
            return False
    if key.expires_at is not None and ensure_utc(key.expires_at) <= utcnow():
        return False
    if not {"full", "catalog:webhook", "business:write", "operations:manage"}.intersection(api_key_scopes(key)):
        return False
    if not {'full','catalog:webhook'}.intersection(api_key_scopes(key)):
        if not key.created_by_user_id or creator.role not in {UserRole.OWNER,UserRole.ADMIN}:
            return False
    workspace = await session.get(Workspace, workspace_id)
    return bool(workspace and workspace.is_active)
