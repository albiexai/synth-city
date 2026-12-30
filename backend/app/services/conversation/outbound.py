"""Store a message to the owner with its parts. The sender takes them from the store."""
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from sqlalchemy import event, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session

from app.models.database import ConversationImage, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import limits, signals
from app.services.conversation.split import split
from app.services.conversation.store import add_message, guarded_write, note_lock
from app.services.team_directors_service import serialize_policy_write

if TYPE_CHECKING:
    from app.services.conversation.images import StoredImage

_LINKS_TO_WAKE = "conversation_links_to_wake"


class TooManyParts(ValueError):
    """The text and the images together have more parts than one message may have."""


def _wake(session: Session) -> None:
    # At the end of a savepoint it is the one that ends, and it has no links.
    transaction = session.get_nested_transaction() or session.get_transaction()
    for link_id in session.info[_LINKS_TO_WAKE].pop(transaction, ()):
        signals.wake_sender(link_id)


def _wake_after_commit(db: AsyncSession, link_id: int) -> None:
    session = db.sync_session
    if _LINKS_TO_WAKE not in session.info:
        # By transaction, so a rollback drops only its own links.
        session.info[_LINKS_TO_WAKE] = WeakKeyDictionary()
        event.listen(session, "after_commit", _wake)
    session.info[_LINKS_TO_WAKE].setdefault(session.get_transaction(), set()).add(link_id)


async def lock_transaction(db: AsyncSession) -> AsyncConnection:
    """Take the policy lock in the caller's transaction. Inside a savepoint of the caller it is an error.

    SQLite commits when the savepoint that began the transaction ends, and nothing shows which one did.
    """
    connection = await db.connection()
    if connection.in_nested_transaction():
        raise RuntimeError("conversation_savepoint_refused")
    with db.no_autoflush:
        await serialize_policy_write(db)
    note_lock(db, connection)
    return connection


async def enqueue(
    db: AsyncSession, link: ConversationLink, *, kind: str, body: str,
    in_reply_to: ConversationMessage | None = None, images: "Sequence[StoredImage]" = (), now: datetime, **columns,
) -> ConversationMessage:
    """Store the message and all its parts, or nothing, in the caller's transaction and under the policy lock.

    The images are complete files. Each one is a part of its own, after the text. ``MessageExists``,
    ``MessageNotStored`` and ``TooManyParts`` leave the transaction as it was.
    """
    connection = await lock_transaction(db)
    async with connection.begin_nested():
        message = await add_message(
            db, link, direction="out", speaker="factory" if kind == "notice" else "supervisor", kind=kind,
            state="queued", body=body, in_reply_to_id=in_reply_to.id if in_reply_to else None, now=now, **columns)
        spans = [*split(message.body or ""), *((0, 0) for _ in images)]
        if len(spans) > limits.REPLY_MAX_PARTS:
            raise TooManyParts("conversation_too_many_parts")

        async def write(connection: AsyncConnection) -> None:
            part = ConversationPart
            await connection.execute(insert(part), [
                {"message_id": message.id, "part_no": number, "start": start, "end": end, "state": "waiting",
                 "created_at": now} for number, (start, end) in enumerate(spans, 1)])
            if images:
                part_ids = (await connection.scalars(select(part.id).where(
                    part.message_id == message.id).order_by(part.part_no))).all()[-len(images):]
                await connection.execute(insert(ConversationImage), [
                    {"message_id": message.id, "part_id": part_id, "position": position, "state": "ready",
                     "created_at": now, **asdict(image)}
                    for position, (part_id, image) in enumerate(zip(part_ids, images, strict=True), 1)])

        await guarded_write(db, write)
    _wake_after_commit(db, link.id)
    return message
