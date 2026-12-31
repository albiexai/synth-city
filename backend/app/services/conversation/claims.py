"""Let a Supervisor use its owner's "yes" once, right before it acts (v4.7, #2754).

These are the delivery rules of the v4.7 conversation plan. What makes a "yes" wrong later, such as a late message or a
lost team, cancels it under the same lock.
"""
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationConfirmation, ConversationMessage
from app.services.conversation import limits
from app.services.conversation.authority import DeliveryTarget, resolve_link
from app.services.conversation.confirmations import NOT_CLAIMED
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.states import move
from app.services.conversation.store import READABLE_ALPHABET
from app.services.supervisor_caller import SupervisorCaller

logger = logging.getLogger(__name__)
Clock = Callable[[], datetime]

_REFERENCE = re.compile(rf"[{READABLE_ALPHABET}]{{6}}")
_EXPIRED = "expired"
# Whether a request from before the start of this controller can still be there. Then no "yes" can be claimed.
_old_requests_left = False


class ClaimRefused(ValueError):
    """The Supervisor must not act. It has a fixed code, never the action or the target."""


@dataclass(frozen=True)
class Claim:
    """What the owner confirmed, exactly as they saw it."""

    action: str = field(repr=False)
    target: str = field(repr=False)
    confirmed_at: datetime


async def _refusal(db: AsyncSession, confirmation_id: int, earliest: datetime) -> str:
    row = ConversationConfirmation
    state, reason, confirmed_at = (await db.execute(
        select(row.state, row.cancel_reason, row.confirmed_at).where(row.id == confirmation_id))).one()
    if state in ("sending", "open", "reserved"):
        return "conversation_confirmation_open"
    if state == "claimed":
        return "conversation_confirmation_claimed"
    if reason == _EXPIRED or state == "confirmed" and confirmed_at < earliest:
        return "conversation_confirmation_old"
    return "conversation_confirmation_cancelled"  # Also when only the chat has ended.


async def claim(db: AsyncSession, caller: SupervisorCaller, reference: str, *, clock: Clock) -> Claim:
    """Take the "yes" to this request, or raise ``ClaimRefused``. The caller commits before it answers."""
    await lock_transaction(db)
    now = clock()  # after the wait for the lock
    earliest = now - limits.CLAIM_DEADLINE
    row, message = ConversationConfirmation, ConversationMessage
    request = (await db.execute(
        select(row.id, message.link_id).join(message, message.id == row.message_id)
        .where(message.reference == reference, message.actor_id == caller.actor_id),
    )).one_or_none() if _REFERENCE.fullmatch(reference) else None
    if request is None:  # Every unknown reference gets this one answer, so a guess learns nothing.
        raise ClaimRefused("conversation_confirmation_missing")

    # The caller waited for the lock. Its session, its team and the link can have ended since it was checked.
    target, claimed = await resolve_link(db, request.link_id, now=now), None
    if isinstance(target, DeliveryTarget):
        if target.situation != "running" or target.session.id != caller.session_id:
            raise ClaimRefused("supervisor_pane_not_bound")
        if not _old_requests_left:
            # One statement checks and takes it, so there is no moment between the two.
            claimed = (await db.execute(
                update(row).where(row.id == request.id, row.state == "confirmed", row.confirmed_at >= earliest)
                .values(state="claimed", claimed_at=now, claimed_session_id=caller.session_id)
                .returning(row.action, row.target, row.confirmed_at)
                .execution_options(synchronize_session=False))).one_or_none()
    if claimed is None:
        raise ClaimRefused(await _refusal(db, request.id, earliest))
    return Claim(*claimed)


async def expire_unclaimed(sessions: async_sessionmaker[AsyncSession], *, clock: Clock) -> None:
    """End each "yes" that was not claimed in time, and tell the owner.

    One that fails does not stop the others. It stays until the next sweep, and cannot be claimed in the meantime.
    """
    row = ConversationConfirmation
    async with sessions() as db:
        late = (await db.execute(select(row.id, row.message_id).where(
            row.state == "confirmed", row.confirmed_at < clock() - limits.CLAIM_DEADLINE).order_by(row.id))).all()
    for number, message_id in late:
        try:
            async with sessions.begin() as db:
                await lock_transaction(db)
                now = clock()
                if await move(db, row, number, from_="confirmed", to="cancelled", reason=_EXPIRED, now=now):
                    await notify(db, await db.get_one(ConversationMessage, message_id), "confirmation_expired", now=now)
        except Exception as error:
            # Only the type. The error of a database can quote the text.
            logger.error("Confirmation %s was not ended (%s)", number, type(error).__name__)


def old_requests_left() -> bool:
    return _old_requests_left


async def _unclaimed(db: AsyncSession) -> Sequence[int]:
    row = ConversationConfirmation
    return (await db.scalars(select(row.id).where(row.state.in_(NOT_CLAIMED)).order_by(row.id))).all()


async def _end_old_request(
    sessions: async_sessionmaker[AsyncSession], number: int, *, clock: Clock, tell: bool,
) -> None:
    row = ConversationConfirmation
    async with sessions.begin() as db:
        await lock_transaction(db)
        now = clock()
        state, message_id = (await db.execute(select(row.state, row.message_id).where(row.id == number))).one()
        if state not in NOT_CLAIMED:  # It ended since the look.
            return
        await move(db, row, number, from_=state, to="cancelled", reason="controller_restart", now=now)
        if tell and state == "confirmed":
            await notify(db, await db.get_one(ConversationMessage, message_id), "confirmation_restarted", now=now)


async def end_old_requests(sessions: async_sessionmaker[AsyncSession], *, clock: Clock) -> None:
    """After a start, end every request that was not claimed. The owner is told when it had a "yes".

    The database can be an older copy, and then somebody may have claimed that "yes" already. A restore needs a start
    of the controller, so each start counts as one. No "yes" can be claimed until every request has ended here. One
    that fails does not stop the others, and the sweep calls this again.
    """
    global _old_requests_left
    _old_requests_left = True
    async with sessions() as db:
        numbers = await _unclaimed(db)
    failed = False
    for number in numbers:
        try:
            await _end_old_request(sessions, number, clock=clock, tell=True)
        except Exception as error:
            # Only the type. The error of a database can quote the text.
            logger.error("Confirmation %s was not ended with its notice (%s)", number, type(error).__name__)
            try:  # The end matters more than the notice.
                await _end_old_request(sessions, number, clock=clock, tell=False)
            except Exception as again:
                logger.error("Confirmation %s was not ended (%s)", number, type(again).__name__)
                failed = True
    _old_requests_left = failed
