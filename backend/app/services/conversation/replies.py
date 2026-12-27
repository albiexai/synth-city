"""What a Supervisor sends to its owner (v4.7, #2752).

These are the delivery rules of the v4.7 conversation plan. The caller owns the transaction and commits.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import limits
from app.services.conversation.authority import DeliveryTarget, resolve_link
from app.services.conversation.confirmations import cancel_open
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.conversation.split import split
from app.services.conversation.states import move
from app.services.conversation.store import READABLE_ALPHABET
from app.services.supervisor_caller import SupervisorCaller

ReplyKind = Literal["progress", "final"]

_KEY = re.compile(limits.IDEMPOTENCY_KEY_PATTERN)
_REFERENCE = re.compile(rf"[{READABLE_ALPHABET}]{{6}}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but the tab and the line break
_SEEN = ("delivered", "answered", "may_not_have_arrived")  # The Supervisor can know these messages.


class ReplyRefused(ValueError):
    """A refusal with a fixed code, never with the text."""


@dataclass(frozen=True)
class Reply:
    kind: ReplyKind
    idempotency_key: str
    body: str = field(repr=False)
    reference: str | None = None

    def digest(self) -> str:
        """The same for a repeat with the same arguments. A new argument of the tool must be added here."""
        return sha256(json.dumps([self.kind, self.body, self.reference]).encode()).hexdigest()


@dataclass(frozen=True)
class ReplyState:
    reply_reference: str
    state: str  # queued, sent, failed
    parts_sent: int
    parts_total: int
    failure: str | None


def _clean(text: str) -> str:
    return _CONTROL.sub("", text.replace("\r\n", "\n"))


def _check_form(reply: Reply) -> str | None:
    """Why this reply cannot be sent, by its arguments alone. It can take seconds, so it runs in a thread."""
    if reply.reference is None:
        return "conversation_reference_required"
    body = _clean(reply.body)
    if not body.strip():
        return "conversation_body_empty"
    if len(body) > limits.REPLY_MAX_CHARS:
        return "conversation_body_too_long"
    # Long marks of a code fence are repeated in each part, so a short text can need thousands of parts.
    return "conversation_body_too_long" if len(split(body)) > limits.REPLY_MAX_PARTS else None


async def _state(db: AsyncSession, message: ConversationMessage) -> ReplyState:
    part = ConversationPart
    total, sent = (await db.execute(select(
        func.count(), func.coalesce(func.sum(case((part.state == "sent", 1), else_=0)), 0),
    ).where(part.message_id == message.id))).one()
    return ReplyState(message.reference, message.state, sent, total, message.state_reason)


async def _answered_message(db: AsyncSession, caller: SupervisorCaller, reference: str) -> ConversationMessage:
    """The owner's message. Every other reference gets one answer, so a guess learns nothing."""
    row = ConversationMessage
    message = await db.scalar(select(row).where(
        row.reference == reference, row.actor_id == caller.actor_id, row.direction == "in", row.state.in_(_SEEN),
    )) if _REFERENCE.fullmatch(reference) else None
    if message is None:
        raise ReplyRefused("conversation_reference_missing")
    return message


async def send_reply(db: AsyncSession, caller: SupervisorCaller, reply: Reply, *, now: datetime) -> ReplyState:
    """Store the reply for the sender, or answer the state of the one that this key stored before."""
    if not _KEY.fullmatch(reply.idempotency_key):
        raise ReplyRefused("conversation_key_invalid")
    refusal = await asyncio.to_thread(_check_form, reply)
    await lock_transaction(db)
    # Read under the lock, so of two equal calls the second one finds the reply of the first.
    row = ConversationMessage
    earlier = await db.scalar(select(row).where(
        row.actor_id == caller.actor_id, row.idempotency_key == reply.idempotency_key))
    if earlier is not None:
        if earlier.request_sha256 != reply.digest():
            raise ReplyRefused("conversation_key_reused")
        return await _state(db, earlier)
    if refusal is not None:
        raise ReplyRefused(refusal)

    message = await _answered_message(db, caller, reply.reference)
    # The caller waited for the lock. Its session, its team and the link can have ended since it was checked.
    target = await resolve_link(db, message.link_id, now=now)
    if not isinstance(target, DeliveryTarget):
        raise ReplyRefused("conversation_link_removed")
    if target.situation != "running" or target.session.id != caller.session_id:
        raise ReplyRefused("supervisor_pane_not_bound")

    await cancel_open(db, message.link_id, reason="later_reply", now=now)
    sent = await enqueue(
        db, await db.get_one(ConversationLink, message.link_id), kind=reply.kind, body=_clean(reply.body),
        in_reply_to=message, now=now, idempotency_key=reply.idempotency_key, request_sha256=reply.digest())
    if reply.kind == "final" and message.state != "answered":
        await move(db, row, message.id, from_=message.state, to="answered", now=now)
    return await _state(db, sent)
