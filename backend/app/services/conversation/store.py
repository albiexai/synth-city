"""Write and read the messages of a conversation. Chat text must not reach a log, an error or a repr."""
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, TypeVar
from weakref import WeakKeyDictionary

from sqlalchemy import and_, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationLink, ConversationMessage, ConversationPart,
)
from app.services.conversation import limits
from app.services.conversation.split import part_text
from app.services.team_directors_service import serialize_policy_write

# 32 characters. The ones that look alike (0 and O, 1 and I) are left out.
READABLE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_NOT_STORABLE = re.compile(r"[\x00\ud800-\udfff]")  # NUL, and half of a surrogate pair
T = TypeVar("T")
# By transaction of the session: the outer transaction of the connection that took the policy lock.
_locked = WeakKeyDictionary()


class MessageNotStored(Exception):
    """A refused write. It never has the error of the database, because that one can quote the text."""


class MessageExists(MessageNotStored):
    """This external id or reply key is stored already."""


# What the line of a request says. Only "open" takes a "yes".
RequestStatus = Literal["open", "received", "confirmed", "claimed", "closed"]
_STATUS: dict[str, RequestStatus] = {
    "sending": "open", "open": "open", "reserved": "received", "confirmed": "confirmed", "claimed": "claimed",
    "cancelled": "closed"}


@dataclass(frozen=True)
class RequestView:
    """The last part of a confirmation request, from stored values."""

    reference: str
    action: str = field(repr=False)
    target: str = field(repr=False)
    status: RequestStatus
    at: datetime | None = None  # when the "yes" was sent


@dataclass(frozen=True)
class OutboundPart:
    """What a channel gets to send."""

    part_id: int
    message_id: int
    part_no: int
    parts_total: int  # of the text
    text: str = field(repr=False)
    created_at: datetime  # of the message
    image: ConversationImage | None = field(default=None, repr=False)  # then there is no text
    notice: bool = False  # a factory-authored notice, never a Supervisor reply
    request: RequestView | None = None  # the channel can show this in place of the text


def storable_text(text: str) -> str:
    """The text with a mark for each character that the database cannot store. Its length stays the same.

    A value that is not text raises ``TypeError``, so it does not reach the database.
    """
    return _NOT_STORABLE.sub("\ufffd", text)


def note_lock(db: AsyncSession, connection: AsyncConnection) -> None:
    """The lock is taken outside a savepoint, so the end of a later savepoint cannot commit this transaction."""
    _locked[db.sync_session.get_transaction()] = connection.sync_connection.get_transaction()


async def guarded_write(db: AsyncSession, write: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """Write chat text, or raise ``MessageNotStored`` and leave the caller's transaction as it was.

    The savepoint is one of the connection. One of the session first flushes what the caller has not written yet,
    and after a failed flush each later use of the session quotes the first error again.
    """
    try:
        connection = await db.connection()
        async with connection.begin_nested():
            return await write(connection)
    except Exception as error:
        refused = type(error).__name__
    # Outside the except block, so that the new error does not hold the old one.
    raise MessageNotStored(f"The message was not stored ({refused})")


async def _free_reference(db: AsyncSession) -> str:
    while True:
        reference = "".join(secrets.choice(READABLE_ALPHABET) for _ in range(6))
        if await db.scalar(select(ConversationMessage.id).where(ConversationMessage.reference == reference)) is None:
            return reference


async def add_message(
    db: AsyncSession, link: ConversationLink, *,
    direction: str, speaker: str, kind: str, state: str, now: datetime, body: str | None = None, **columns,
) -> ConversationMessage:
    """Add the next message of the link's conversation, in the caller's transaction.

    The policy lock is held from here to the commit. So ``seq`` is unique, and ``id`` is the order of receipt.
    ``MessageExists`` and ``MessageNotStored`` leave the transaction usable: the caller commits or rolls back.
    Inside a savepoint it is an error, unless ``lock_transaction`` came first. On SQLite the end of a savepoint that
    began the transaction is a commit, and nothing shows which one did.
    """
    connection = await db.connection()
    if connection.in_nested_transaction() and (
            _locked.get(db.sync_session.get_transaction()) is not connection.sync_connection.get_transaction()):
        raise RuntimeError("conversation_savepoint_refused")
    # PostgreSQL writes a refused row into its own log, so a known mistake must not get there.
    if None in (direction, speaker, kind, state):
        raise MessageNotStored("The message is not complete")
    table = ConversationMessage
    chat = {"channel": link.channel, "account_key": link.account_key, "chat_key": link.chat_key}
    same = []
    if (external_id := columns.get("external_message_id")) is not None:
        same.append(and_(*(getattr(table, key) == value for key, value in chat.items()),
                         table.external_message_id == external_id))
    if (key := columns.get("idempotency_key")) is not None:
        same.append(and_(table.actor_id == link.actor_id, table.idempotency_key == key))

    async def write(connection: AsyncConnection) -> int | None:
        if same and await connection.scalar(select(table.id).where(or_(*same)).limit(1)) is not None:
            return None
        return await connection.scalar(insert(table).values(
            link_id=link.id, actor_id=link.actor_id, conversation_id=link.conversation_id, seq=(last or 0) + 1, **chat,
            reference=reference, direction=direction, speaker=speaker, kind=kind, state=state, state_changed_at=now,
            created_at=now, body=None if body is None else storable_text(body), **columns).returning(table.id))

    with db.no_autoflush:
        await serialize_policy_write(db)
        last = await db.scalar(select(func.max(table.seq)).where(table.conversation_id == link.conversation_id))
        reference = await _free_reference(db)
        stored = await guarded_write(db, write)
        if stored is None:
            raise MessageExists("This external id or reply key is stored already")
        return await db.get_one(table, stored)


async def next_waiting(db: AsyncSession, actor_id: int) -> ConversationMessage | None:
    """The owner's message that this Supervisor gets next, over all its conversations."""
    return await db.scalar(select(ConversationMessage).where(
        ConversationMessage.actor_id == actor_id, ConversationMessage.direction == "in",
        ConversationMessage.state == "waiting",
    ).order_by(ConversationMessage.id).limit(1))


async def request_view(db: AsyncSession, message: ConversationMessage) -> RequestView:
    row = ConversationConfirmation
    state, action, target, answer_id, confirmed_at = (await db.execute(select(
        row.state, row.action, row.target, row.answer_message_id, row.confirmed_at,
    ).where(row.message_id == message.id))).one()
    status, at = _STATUS[state], confirmed_at
    if status == "received":
        at = await db.scalar(select(ConversationMessage.sent_at).where(ConversationMessage.id == answer_id))
    return RequestView(message.reference, action, target, status, None if status in ("open", "closed") else at)


async def outbound_part(db: AsyncSession, part: ConversationPart) -> OutboundPart:
    """The part with its text. The text comes only from stored values, so it is the same after a restart."""
    message, image = await db.get_one(ConversationMessage, part.message_id), ConversationImage
    images = (await db.scalars(select(image).where(image.message_id == message.id))).all()
    # Of the text. An image and the part of a request have an empty span.
    total = await db.scalar(select(func.count()).where(
        ConversationPart.message_id == message.id, ConversationPart.end > ConversationPart.start))
    if own := next((each for each in images if each.part_id == part.id), None):
        return OutboundPart(part.id, message.id, part.part_no, total, "", message.created_at, own)
    if message.kind == "confirmation_request" and part.start == part.end:
        view = await request_view(db, message)
        minutes = limits.CONFIRMATION_MAX_AGE // timedelta(minutes=1)
        words = f'Reply "yes" within {minutes} minutes to confirm: {view.action} — {view.target}'
        return OutboundPart(part.id, message.id, part.part_no, total, words, message.created_at, request=view)
    text = message.body or ""
    if total > 1:
        text = part_text(text, part.start, part.end, f"({part.part_no}/{total})")
    return OutboundPart(part.id, message.id, part.part_no, total, text, message.created_at,
                        notice=message.kind == "notice" and message.speaker == "factory")
