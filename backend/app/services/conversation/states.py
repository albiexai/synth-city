"""Which state may follow which in a conversation, and how a delivery ends (v4.7, #2934).

These are the delivery rules of the v4.7 conversation plan as data. The caller owns the transaction and commits.
"""
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationConfirmation, ConversationMessage, ConversationPart
from app.services.team_directors_service import serialize_policy_write

Kind = type[ConversationMessage] | type[ConversationConfirmation] | type[ConversationPart]

MOVES: dict[Kind, dict[str, set[str]]] = {
    ConversationMessage: {
        # of the owner
        "waiting": {"delivering", "failed", "expired"},
        "delivering": {"waiting", "failed", "delivered", "may_not_have_arrived"},
        "delivered": {"answered"},
        "may_not_have_arrived": {"answered"},
        # to the owner: it follows its parts
        "queued": {"sent", "failed"},
    },
    ConversationConfirmation: {
        "sending": {"open", "cancelled"},
        "open": {"reserved", "cancelled"},
        "reserved": {"confirmed", "open", "cancelled"},
        "confirmed": {"claimed", "cancelled"},
    },
    ConversationPart: {
        "waiting": {"sending", "failed"},
        "sending": {"sent", "waiting", "failed"},
    },
}
# These depend on the cancel request and on the paste, so ``move`` refuses them.
ONLY_END_DELIVERY: dict[Kind, dict[str, set[str]]] = {
    ConversationMessage: {"delivering": MOVES[ConversationMessage]["delivering"]},
    ConversationConfirmation: {"reserved": {"confirmed", "open"}},
}


class IllegalMove(ValueError):
    """A move that the rules do not have. This is a mistake in the calling code."""


async def _change(db: AsyncSession, kind: Kind, *where, **values) -> bool:
    """One conditional UPDATE. Only a row that it changed is also changed in the session."""
    changed = await db.execute(
        update(kind).where(*where).values(**values).returning(kind.id),
        execution_options={"synchronize_session": "fetch"})
    return changed.scalar_one_or_none() is not None


async def move(
    db: AsyncSession, row: Kind, row_id: int, *, from_: str, to: str, reason: str | None = None, now: datetime,
) -> bool:
    """Change the state of one row. False when it was not in ``from_``. ``IllegalMove`` when the rules forbid it.

    The reason is a fixed code, never chat text. It is kept for a message, a cancelled confirmation and a failed part.
    """
    if (to not in MOVES[row].get(from_, ())
            or to in ONLY_END_DELIVERY.get(row, {}).get(from_, ())):
        raise IllegalMove(f"{row.__tablename__}: {from_} to {to}")
    notes = {}
    if row is ConversationMessage:
        notes = {"state_reason": reason, "state_changed_at": now}
    elif to == "cancelled":
        notes = {"cancel_reason": reason, "cancelled_at": now}
    elif to == "claimed":
        notes = {"claimed_at": now}
    elif row is ConversationPart and to == "failed":
        notes = {"failure_code": reason}
    return await _change(db, row, row.id == row_id, row.state == from_, state=to, **notes)


async def end_delivery(
    db: AsyncSession, message_id: int, *, delivered: bool, paste_started: bool, now: datetime,
) -> str:
    """The only way out of ``delivering``. The confirmation that this message reserved moves with it.

    Returns the state of the message. When somebody else ended the delivery before, nothing changes.
    """
    if delivered and not paste_started:
        raise ValueError("A delivery without a paste cannot have arrived")
    message, confirmation = ConversationMessage, ConversationConfirmation
    await serialize_policy_write(db)
    # Read under the lock, so no cancel request can come between this and the write.
    cancelled_at, cancel_reason, sent_at = (await db.execute(select(
        message.cancel_requested_at, message.cancel_reason, message.sent_at).where(message.id == message_id))).one()

    if delivered:
        to = "delivered"
    elif paste_started:
        to = "may_not_have_arrived"
    else:
        to = "waiting" if cancelled_at is None else "failed"
    if not await _change(
            db, message, message.id == message_id, message.state == "delivering", state=to, state_changed_at=now,
            state_reason=cancel_reason if to == "failed" else None):
        return await db.scalar(select(message.state).where(message.id == message_id))

    if cancelled_at is not None or to == "may_not_have_arrived":
        answer = {"state": "cancelled", "cancelled_at": now, "cancel_reason": cancel_reason or to}
    elif to == "delivered":
        # The time to claim runs from the "yes", not from its delivery.
        answer = {"state": "confirmed", "confirmed_at": sent_at}
    else:
        answer = {"state": "open", "answer_message_id": None}
    await _change(
        db, confirmation, confirmation.answer_message_id == message_id, confirmation.state == "reserved", **answer)
    return to
