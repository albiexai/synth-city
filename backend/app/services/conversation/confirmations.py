"""Ask the owner to confirm an action, and decide when a "yes" counts (v4.7, #2753).

These are the delivery rules of the v4.7 conversation plan. The caller owns the transaction and commits.
"""
import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import channels, limits
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.conversation.states import MOVES, move
from app.services.conversation.store import guarded_write

YesRefusal = Literal[
    "not_text", "not_typed", "forwarded", "edited", "no_open_request", "other_thread", "too_early", "too_late",
    "other_message", "later_reply", "connection_gap"]

_YES = re.compile(limits.ACCEPTED_YES_PATTERN)
NOT_CLAIMED = tuple(state for state, targets in MOVES[ConversationConfirmation].items() if "cancelled" in targets)
_NOT_CONFIRMED = ("sending", "open", "reserved")


class RequestRefused(ValueError):
    """A request that cannot be stored. It has a fixed code, never the text."""


def _second(time: datetime) -> datetime:
    return time.replace(microsecond=0)


def _connected_since_before(channel: str, stored_at: datetime, now: datetime) -> bool:
    """Whether the channel has had no gap since the request was stored, and so none since it was sent.

    Both times are on the factory's clock. The channel's clock cannot tell when a connection began. A start in the
    same second, and a time that is still to come, prove nothing.
    """
    since = channels.connected_since(channel)
    return since is not None and stored_at <= now and _second(since) < _second(stored_at)


async def evaluate(
    db: AsyncSession, message: ConversationMessage, *, now: datetime,
) -> ConversationConfirmation | YesRefusal | None:
    """The open request; or why this "yes" does not count; or None for a text that is not of the accepted form.

    It only reads. The caller holds the policy lock, so the answer is true until the commit. The times of the messages
    are the channel's, in whole seconds: the same second is too early, or in between.
    """
    if not _YES.fullmatch(message.body or ""):
        return None
    if message.content_kind != "text":
        return "not_text"
    if message.entry_method != "typed":
        return "not_typed"
    if message.forwarded:
        return "forwarded"
    if message.edited:
        return "edited"

    row, confirmation = ConversationMessage, ConversationConfirmation
    requests = (await db.execute(
        select(confirmation, row.created_at).join(row, row.id == confirmation.message_id)
        .where(row.link_id == message.link_id, confirmation.state == "open")
        .execution_options(populate_existing=True))).all()
    if len(requests) != 1:
        return "no_open_request"
    request, stored_at = requests[0]
    part = ConversationPart
    if message.thread_id is not None and await db.scalar(select(part.id).where(
            part.message_id == request.message_id, part.state == "sent",
            part.external_message_id == message.thread_id)) is None:
        return "other_thread"  # it answers something else
    asked, answered = _second(request.fully_sent_at), _second(message.sent_at)
    if answered <= asked:
        return "too_early"
    if answered - asked > limits.CONFIRMATION_MAX_AGE:
        return "too_late"

    of_chat = select(row.id).where(
        row.channel == message.channel, row.account_key == message.account_key, row.chat_key == message.chat_key)
    if await db.scalar(of_chat.where(
            row.speaker == "owner", row.id != message.id, row.sent_at >= asked,
            row.sent_at < answered + timedelta(seconds=1)).limit(1)) is not None:
        return "other_message"
    # The id is the order in which the rows were created. Notices of the factory do not count.
    if await db.scalar(of_chat.where(
            row.speaker == "supervisor", row.id > request.message_id).limit(1)) is not None:
        return "later_reply"
    return request if _connected_since_before(message.channel, stored_at, now) else "connection_gap"


async def _cancel(db: AsyncSession, link_id: int, states: Iterable[str], *, reason: str, now: datetime) -> None:
    confirmation = ConversationConfirmation
    for request in (await db.execute(
            select(confirmation.id, confirmation.state)
            .join(ConversationMessage, ConversationMessage.id == confirmation.message_id)
            .where(ConversationMessage.link_id == link_id, confirmation.state.in_(states)))).all():
        await move(db, confirmation, request.id, from_=request.state, to="cancelled", reason=reason, now=now)


async def cancel_open(db: AsyncSession, link_id: int, *, reason: str, now: datetime) -> None:
    """The Supervisor sends something else to this chat, so a "yes" would not be clear. A confirmed request stays."""
    await lock_transaction(db)
    await _cancel(db, link_id, _NOT_CONFIRMED, reason=reason, now=now)


def request_text(body: str, action: str, target: str) -> str:
    """The Supervisor's text of a request that can be shown. The action and the target follow it in a part of their own.
    """
    if not body.strip():
        raise RequestRefused("conversation_body_empty")
    for value, most, code in ((action, limits.ACTION_MAX_CHARS, "conversation_action_invalid"),
                              (target, limits.TARGET_MAX_CHARS, "conversation_target_invalid")):
        # A line break or a hidden character could show the owner something else.
        if not value.strip() or len(value) > most or not value.isprintable():
            raise RequestRefused(code)
    if len(body) > limits.REPLY_MAX_CHARS:
        raise RequestRefused("conversation_body_too_long")
    return body


async def create_request(
    db: AsyncSession, link: ConversationLink, *, body: str, action: str, target: str, idempotency_key: str | None,
    request_sha256: str | None, in_reply_to: ConversationMessage | None, now: datetime,
) -> ConversationMessage:
    """Store a request and its message. The link's older request ends, also one that was confirmed and not claimed.

    ``RequestRefused`` and ``MessageExists`` leave everything as it was. After another error, roll back.
    """
    message = await enqueue(
        db, link, kind="confirmation_request", body=request_text(body, action, target), in_reply_to=in_reply_to,
        now=now, idempotency_key=idempotency_key, request_sha256=request_sha256)
    await _cancel(db, link.id, NOT_CLAIMED, reason="newer_request", now=now)
    await guarded_write(db, lambda connection: connection.execute(insert(ConversationConfirmation).values(
        message_id=message.id, state="sending", action=action, target=target, created_at=now)))
    # The last part shows the action and the target. Its span of the text is empty.
    part, end = ConversationPart, len(message.body)
    number = await db.scalar(select(func.max(part.part_no)).where(part.message_id == message.id)) + 1
    await guarded_write(db, lambda connection: connection.execute(insert(part).values(
        message_id=message.id, part_no=number, start=end, end=end, state="waiting", created_at=now)))
    return message
