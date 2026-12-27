"""Persistence queries used to reconcile managed Supervisor sessions."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import MailExternalActor, SupervisorSession

ENDED_WITHOUT_STOP = ("failed", "lost")


async def active_for_actor(db: AsyncSession, actor_id: int) -> SupervisorSession | None:
    return await db.scalar(select(SupervisorSession).where(
        SupervisorSession.actor_id == actor_id,
        SupervisorSession.ended_at.is_(None),
    ))


async def ended_without_stop(
    db: AsyncSession, *, owner_user_id: int | None = None, actor_id: int | None = None,
) -> list[SupervisorSession]:
    """The `failed` and `lost` sessions of one actor, or of every actor that a user owns now."""
    query = select(SupervisorSession).where(SupervisorSession.state.in_(ENDED_WITHOUT_STOP))
    if actor_id is not None:
        query = query.where(SupervisorSession.actor_id == actor_id)
    else:
        query = query.join(MailExternalActor, MailExternalActor.id == SupervisorSession.actor_id).where(
            MailExternalActor.owner_user_id == owner_user_id)
    return list((await db.scalars(query.execution_options(populate_existing=True))).all())
