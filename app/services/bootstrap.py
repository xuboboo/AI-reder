from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import SessionLocal
from app.models import EmailReportSettings, EventType, User, UserRole, WatchRule, Workspace
from app.security import hash_password

logger = logging.getLogger(__name__)


async def bootstrap_default_workspace() -> None:
    settings = get_settings()
    async with SessionLocal() as session:
        try:
            workspace = await session.scalar(select(Workspace).where(Workspace.slug == settings.bootstrap_workspace_slug))
            if workspace is None:
                workspace = Workspace(name=settings.bootstrap_workspace_name, slug=settings.bootstrap_workspace_slug)
                session.add(workspace)
                await session.flush()
                logger.info("created bootstrap workspace slug=%s", workspace.slug)

            email = settings.bootstrap_admin_email.strip().lower()
            user = await session.scalar(select(User).where(User.email == email))
            if user is None:
                user = User(
                    workspace_id=workspace.id,
                    email=email,
                    display_name=settings.bootstrap_admin_name,
                    password_hash=hash_password(settings.bootstrap_admin_password),
                    role=UserRole.OWNER,
                )
                session.add(user)
                logger.info("created bootstrap owner email=%s", email)

            default_rule = await session.scalar(
                select(WatchRule).where(WatchRule.workspace_id == workspace.id, WatchRule.name == "全部新软件与版本更新")
            )
            if default_rule is None:
                session.add(
                    WatchRule(
                        workspace_id=workspace.id,
                        name="全部新软件与版本更新",
                        event_types=[
                            EventType.STORE_FIRST_SEEN.value,
                            EventType.STORE_VERSION_CHANGED.value,
                            "library_version_changed",
                            "library_check_failed",
                            "library_check_recovered",
                        ],
                        sources=[],
                        keywords=[],
                        categories=[],
                        channel_ids=[],
                        is_enabled=True,
                    )
                )

            report_settings = await session.scalar(
                select(EmailReportSettings).where(EmailReportSettings.workspace_id == workspace.id)
            )
            if report_settings is None:
                session.add(EmailReportSettings(workspace_id=workspace.id))
                logger.info("created email report settings workspace_id=%s", workspace.id)
            await session.commit()
        except IntegrityError:
            # Multiple API workers may start simultaneously. Unique constraints make
            # bootstrap idempotent; the loser of the race reuses the committed rows.
            await session.rollback()
            logger.info("bootstrap already completed by another process")
