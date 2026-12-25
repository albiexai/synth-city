"""Whether a linked chat still reaches its Supervisor, and what ends with that right (v4.7, #2742).

These are the delivery rules of the v4.7 conversation plan. The caller owns the transaction and commits.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import (
    AgentTeamPreset, ConversationConfirmation, ConversationLink, ConversationLinkCode, ConversationMessage,
    ConversationPart, FactoryUser, MailExternalActor, SupervisorSession,
)
from app.services.agent_team_supervisor_service import supervisor_observation
from app.services.conversation.notices import notify
from app.services.conversation.states import MOVES, move
from app.services.supervisor_ownership import acting_team

Situation = Literal["running", "starting", "stopping", "ended", "outside"]
LinkRefusal = Literal["link_removed", "user_removed", "no_team"]


@dataclass(frozen=True)
class DeliveryTarget:
    link_id: int
    actor_id: int
    session: SupervisorSession | None
    situation: Situation


def _checked_in_from_outside(team: AgentTeamPreset, last_start: datetime | None, now: datetime) -> bool:
    """A recent check-in with the actor's own token. One from before the last factory session proves nothing now."""
    checked = team.supervisor_checked_at
    if team.supervisor_checkin_via != "token" or checked is None or (last_start is not None and checked <= last_start):
        return False
    return checked + timedelta(seconds=supervisor_observation(team, now=now)["grace_seconds"]) > now


async def resolve_link(db: AsyncSession, link_id: int, *, now: datetime) -> DeliveryTarget | LinkRefusal:
    """Where a message of this chat goes now, or why it goes nowhere.

    It is one SELECT, so everything in the answer was true at the same time. It takes no lock and waits for nobody.
    """
    link, user, actor, team, session = (
        ConversationLink, FactoryUser, MailExternalActor, AgentTeamPreset, SupervisorSession)
    started = aliased(session)
    last_start = select(func.max(started.created_at)).where(started.actor_id == actor.id).correlate(
        actor).scalar_subquery()
    rows = (await db.execute(
        select(
            link.actor_id, link.removed_at.label("link_removed_at"), user.removed_at.label("user_removed_at"),
            and_(actor.owner_user_id == link.owner_user_id, actor.revoked_at.is_(None)).label("actor_is_theirs"),
            last_start.label("last_start"), team, session,
        ).select_from(link).join(user, user.id == link.owner_user_id).join(actor, actor.id == link.actor_id)
        .outerjoin(team, acting_team())
        # A launch that was lost while its pane is open also has no end time. It is no target.
        .outerjoin(session, and_(session.actor_id == actor.id, session.ended_at.is_(None),
                                 session.state.in_(("running", "starting", "stopping"))))
        .where(link.id == link_id).execution_options(populate_existing=True))).all()
    if not rows or rows[0].link_removed_at is not None:
        return "link_removed"
    first = rows[0]
    if first.user_removed_at is not None:
        return "user_removed"
    if not first.actor_is_theirs or first.AgentTeamPreset is None:
        return "no_team"
    situation: Situation = "ended"
    if first.SupervisorSession is not None:
        situation = first.SupervisorSession.state
    elif any(_checked_in_from_outside(row.AgentTeamPreset, first.last_start, now) for row in rows):
        situation = "outside"
    return DeliveryTarget(link_id, first.actor_id, first.SupervisorSession, situation)


async def cancel_for(
    db: AsyncSession, *, link_id: int | None = None, actor_id: int | None = None, reason: str, now: datetime,
) -> None:
    """End what a removed link (``link_id``) or a lost team (``actor_id``) leaves behind.

    The caller holds the policy lock and no savepoint. A lost team keeps the link and its replies, and the owner is
    told about each message that ends. A message in flight is only marked: its delivery ends it.
    """
    if (link_id is None) == (actor_id is None):
        raise ValueError("conversation_cancel_needs_one_target")
    message, confirmation, part, code = (
        ConversationMessage, ConversationConfirmation, ConversationPart, ConversationLinkCode)
    affected = message.actor_id == actor_id if link_id is None else message.link_id == link_id

    for waiting in (await db.scalars(
            select(message).where(affected, message.state == "waiting").order_by(message.id))).all():
        await move(db, message, waiting.id, from_="waiting", to="failed", reason=reason, now=now)
        if link_id is None:
            await notify(db, waiting, reason, now=now)
    await db.execute(update(message).where(
        affected, message.state == "delivering", message.cancel_requested_at.is_(None),
    ).values(cancel_requested_at=now, cancel_reason=reason))
    not_claimed = [state for state, targets in MOVES[confirmation].items() if "cancelled" in targets]
    requests = select(confirmation.id, confirmation.state).join(message, message.id == confirmation.message_id)
    for row in (await db.execute(requests.where(affected, confirmation.state.in_(not_claimed)))).all():
        await move(db, confirmation, row.id, from_=row.state, to="cancelled", reason=reason, now=now)
    if link_id is None:
        return

    for row in (await db.execute(select(part.id, part.state).join(message, message.id == part.message_id).where(
            affected, part.state.in_(("waiting", "sending"))))).all():
        await move(db, part, row.id, from_=row.state, to="failed", reason=reason, now=now)
    for queued in (await db.scalars(select(message.id).where(affected, message.state == "queued"))).all():
        await move(db, message, queued, from_="queued", to="failed", reason=reason, now=now)
    link = (await db.execute(select(ConversationLink.owner_user_id, ConversationLink.channel).where(
        ConversationLink.id == link_id))).one()
    await db.execute(update(code).where(
        code.user_id == link.owner_user_id, code.channel == link.channel, code.used_at.is_(None),
        code.cancelled_at.is_(None)).values(cancelled_at=now))
