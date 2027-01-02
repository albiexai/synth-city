"""What a Supervisor sends to its owner (v4.7, #2752).

These are the delivery rules of the v4.7 conversation plan. The caller owns the transaction and commits.
"""
import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import limits
from app.services.conversation.authority import DeliveryTarget, resolve_link
from app.services.conversation.confirmations import RequestRefused, cancel_open, create_request, request_text
from app.services.conversation.file_types import CONTENT_TYPES
from app.services.conversation.images import StoredImage, images_in_a_day
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.conversation.split import split
from app.services.conversation.states import move
from app.services.conversation.store import READABLE_ALPHABET
from app.services.supervisor_caller import SupervisorCaller

CONFIRMATION_REQUESTS_ON = True
IMAGES_ON = True  # The reply tool can send images.
ReplyKind = Literal["progress", "final", "confirmation_request", "unprompted"]

_KEY = re.compile(limits.IDEMPOTENCY_KEY_PATTERN)
_REFERENCE = re.compile(rf"[{READABLE_ALPHABET}]{{6}}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but the tab and the line break
_SEEN = ("delivered", "answered", "may_not_have_arrived")  # The Supervisor can know these messages.


class ReplyRefused(ValueError):
    """A refusal with a fixed code, never with the text."""

    def __init__(self, code: str, retry_after_seconds: int | None = None):
        super().__init__(code)
        self.code, self.retry_after_seconds = code, retry_after_seconds


@dataclass(frozen=True)
class Reply:
    kind: ReplyKind
    idempotency_key: str
    body: str = field(repr=False)
    reference: str | None = None
    action: str | None = field(default=None, repr=False)
    target: str | None = field(default=None, repr=False)
    images: tuple[StoredImage, ...] = field(default=(), repr=False)

    def digest(self) -> str:
        """The same for a repeat with the same arguments. A new argument of the tool must be added here."""
        arguments = [self.kind, self.body, self.reference, self.action, self.target]
        # A reply without files, or with only images, keeps the digest that it had before there were other files.
        if any(CONTENT_TYPES[image.mime_type][0] != "image" for image in self.images):
            arguments.append([[image.mime_type, image.sha256] for image in self.images])
        elif self.images:
            arguments.append([image.sha256 for image in self.images])
        return sha256(json.dumps(arguments).encode()).hexdigest()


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
    asks = reply.kind == "confirmation_request"
    if asks and not CONFIRMATION_REQUESTS_ON:
        return "conversation_confirmation_off"
    if not asks and (reply.action is not None or reply.target is not None):
        return "conversation_request_invalid"
    if reply.kind in ("progress", "final") and reply.reference is None:
        return "conversation_reference_required"
    if reply.kind == "unprompted" and reply.reference is not None:
        return "conversation_reference_not_allowed"
    if asks and reply.images:
        return "conversation_files_not_allowed"
    body = _clean(reply.body)
    if not body.strip():
        return "conversation_body_empty"
    if len(body) > limits.REPLY_MAX_CHARS:
        return "conversation_body_too_long"
    try:
        text = request_text(body, reply.action or "", reply.target or "") if asks else body
    except RequestRefused as refusal:
        return str(refusal)
    # Long marks of a code fence are repeated in each part, so a short text can need thousands of parts.
    parts = len(split(text)) + len(reply.images) + asks  # a request has one part for its action and target
    return "conversation_body_too_long" if parts > limits.REPLY_MAX_PARTS else None


async def _state(db: AsyncSession, message: ConversationMessage) -> ReplyState:
    part = ConversationPart
    total, sent = (await db.execute(select(
        func.count(), func.coalesce(func.sum(case((part.state == "sent", 1), else_=0)), 0),
    ).where(part.message_id == message.id))).one()
    return ReplyState(message.reference, message.state, sent, total, message.state_reason)


async def _earlier(db: AsyncSession, caller: SupervisorCaller, key: str) -> ConversationMessage | None:
    """The reply that this Supervisor stored with this key."""
    row = ConversationMessage
    return await db.scalar(select(row).where(row.actor_id == caller.actor_id, row.idempotency_key == key))


async def reply_state(db: AsyncSession, caller: SupervisorCaller, key: str) -> ReplyState:
    """The state of an earlier reply, for a Supervisor that cannot read its images any more."""
    if not _KEY.fullmatch(key):
        raise ReplyRefused("conversation_key_invalid")
    if (earlier := await _earlier(db, caller, key)) is None:
        raise ReplyRefused("conversation_file_unreadable")
    return await _state(db, earlier)


async def _answered_message(db: AsyncSession, caller: SupervisorCaller, reference: str) -> ConversationMessage:
    """The owner's message. Every other reference gets one answer, so a guess learns nothing."""
    row = ConversationMessage
    message = await db.scalar(select(row).where(
        row.reference == reference, row.actor_id == caller.actor_id, row.direction == "in", row.state.in_(_SEEN),
    )) if _REFERENCE.fullmatch(reference) else None
    if message is None:
        raise ReplyRefused("conversation_reference_missing")
    return message


async def _chosen_chat(db: AsyncSession, actor_id: int) -> int:
    link = ConversationLink
    link_id = await db.scalar(select(link.id).where(
        link.actor_id == actor_id, link.receives_unprompted, link.removed_at.is_(None)))
    if link_id is None:
        raise ReplyRefused("conversation_no_unprompted_chat")
    return link_id


async def _check_limit(db: AsyncSession, actor_id: int, now: datetime) -> None:
    """Count what the Supervisor started itself, in every state."""
    row = ConversationMessage
    times = (await db.scalars(select(row.created_at).where(
        row.actor_id == actor_id, row.created_at > now - timedelta(days=1),
        or_(row.kind == "unprompted", and_(row.kind == "confirmation_request", row.in_reply_to_id.is_(None))),
    ).order_by(row.created_at.desc()).limit(limits.UNPROMPTED_PER_DAY))).all()
    waits = [times[most - 1] + window - now for most, window in (
        (limits.UNPROMPTED_PER_HOUR, timedelta(hours=1)), (limits.UNPROMPTED_PER_DAY, timedelta(days=1)),
    ) if len(times) >= most]
    if waits and max(waits) > timedelta():
        raise ReplyRefused("conversation_unprompted_limit", math.ceil(max(waits).total_seconds()))


async def send_reply(db: AsyncSession, caller: SupervisorCaller, reply: Reply, *, now: datetime) -> ReplyState:
    """Store the reply for the sender, or answer the state of the one that this key stored before."""
    if not _KEY.fullmatch(reply.idempotency_key):
        raise ReplyRefused("conversation_key_invalid")
    refusal = await asyncio.to_thread(_check_form, reply)
    await lock_transaction(db)
    # Read under the lock, so of two equal calls the second one finds the reply of the first.
    earlier = await _earlier(db, caller, reply.idempotency_key)
    if earlier is not None:
        if earlier.request_sha256 != reply.digest():
            raise ReplyRefused("conversation_key_reused")
        return await _state(db, earlier)
    if refusal is not None:
        raise ReplyRefused(refusal)

    message = None if reply.reference is None else await _answered_message(db, caller, reply.reference)
    link_id = message.link_id if message else await _chosen_chat(db, caller.actor_id)
    # The caller waited for the lock. Its session, its team and the link can have ended since it was checked.
    target = await resolve_link(db, link_id, now=now)
    if not isinstance(target, DeliveryTarget):
        raise ReplyRefused("conversation_link_removed")
    if target.situation != "running" or target.session.id != caller.session_id:
        raise ReplyRefused("supervisor_pane_not_bound")
    if message is None:
        await _check_limit(db, caller.actor_id, now)
    if reply.images and (await images_in_a_day(db, caller.actor_id, now) + len(reply.images)
                         > limits.IMAGES_PER_SUPERVISOR_PER_DAY):
        raise ReplyRefused("conversation_files_limit")

    link = await db.get_one(ConversationLink, link_id)
    stored = {"body": _clean(reply.body), "in_reply_to": message, "now": now,
              "idempotency_key": reply.idempotency_key, "request_sha256": reply.digest()}
    if reply.kind == "confirmation_request":
        sent = await create_request(db, link, action=reply.action, target=reply.target, **stored)
    else:
        await cancel_open(db, link_id, reason="later_reply", now=now)
        sent = await enqueue(db, link, kind=reply.kind, images=reply.images, **stored)
    if reply.kind == "final" and message.state != "answered":
        await move(db, ConversationMessage, message.id, from_=message.state, to="answered", now=now)
    return await _state(db, sent)
