"""Persistence queries used to reconcile managed Supervisor sessions."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import SupervisorSession


async def active_for_actor(db: AsyncSession, actor_id: int) -> SupervisorSession | None:
    return await db.scalar(select(SupervisorSession).where(
        SupervisorSession.actor_id == actor_id,
        SupervisorSession.ended_at.is_(None),
    ))
