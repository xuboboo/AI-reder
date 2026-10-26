"""Small shared guards for API log visibility and subscription delivery."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import ApiKey, User, UserRole, Workspace
from app.security import api_key_scopes
from app.timeutil import ensure_utc, utcnow


async def can_view_anonymous_logs(session: AsyncSession, user: User, settings: Settings) -> bool:
    # Unattributed requests are platform data, not a tenant's data. Only the
    # deployment bootstrap workspace's OWNER can inspect raw IP/path records.
    if user.role != UserRole.OWNER:
        return False
    workspace = await session.get(Workspace, user.workspace_id)
    return bool(workspace and workspace.slug == settings.bootstrap_workspace_slug)


async def subscription_delivery_allowed(session: AsyncSession, key_id: str | None,
                                        workspace_id: str, settings: Settings) -> bool:
    if key_id is None:
        return True
    if not settings.open_api_subscriptions_enabled:
        return False
    key = await session.get(ApiKey, key_id)
    if key is None or key.workspace_id != workspace_id or not key.is_active:
        return False
    if key.expires_at is not None and ensure_utc(key.expires_at) <= utcnow():
        return False
    if not {"full", "catalog:webhook"}.intersection(api_key_scopes(key)):
        return False
    workspace = await session.get(Workspace, workspace_id)
    return bool(workspace and workspace.is_active)
