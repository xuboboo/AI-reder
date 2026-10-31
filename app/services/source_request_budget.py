"""Atomic durable request reservation; database failures fail closed."""
from datetime import timedelta
from sqlalchemy import case, or_, update
from app.models import SourceRequestBudget as Budget
from app.timeutil import utcnow


async def reserve_request(session, source: str, *, gap: float = 30, daily_limit: int = 2000, now=None) -> bool:
    now = now or utcnow()
    day = now.date().isoformat()
    dialect = session.bind.dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise RuntimeError("Unsupported request-budget database")
    await session.execute(insert(Budget).values(source=source, day_key="", used=0).on_conflict_do_nothing(index_elements=["source"]))
    result = await session.execute(update(Budget).where(
        Budget.source == source,
        or_(Budget.next_request_at.is_(None), Budget.next_request_at <= now),
        or_(Budget.cooldown_until.is_(None), Budget.cooldown_until <= now),
        or_(Budget.day_key != day, Budget.used < max(1, min(2000, daily_limit))),
    ).values(day_key=day, used=case((Budget.day_key == day, Budget.used + 1), else_=1),
             next_request_at=now + timedelta(seconds=max(30, gap))))
    await session.commit()
    return result.rowcount == 1


async def impose_cooldown(session, source: str, seconds: float, *, now=None):
    until = (now or utcnow()) + timedelta(seconds=max(3600, seconds))
    await session.execute(update(Budget).where(Budget.source == source).values(
        cooldown_until=case((or_(Budget.cooldown_until.is_(None), Budget.cooldown_until < until), until), else_=Budget.cooldown_until)))
    await session.commit()
