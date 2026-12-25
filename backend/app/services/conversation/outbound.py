"""Store a message to the owner with its parts. The sender takes them from the store."""
from datetime import datetime
from weakref import WeakKeyDictionary

from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import signals
from app.services.conversation.split import split
from app.services.conversation.store import add_message, guarded_write, note_lock
from app.services.team_directors_service import serialize_policy_write

_LINKS_TO_WAKE = "conversation_links_to_wake"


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
    in_reply_to: ConversationMessage | None = None, now: datetime, **columns,
) -> ConversationMessage:
    """Store the message and all its parts, or nothing, in the caller's transaction and under the policy lock.

    ``MessageExists`` and ``MessageNotStored`` leave the transaction as it was.
    """
    connection = await lock_transaction(db)
    async with connection.begin_nested():
        message = await add_message(
            db, link, direction="out", speaker="factory" if kind == "notice" else "supervisor", kind=kind,
            state="queued", body=body, in_reply_to_id=in_reply_to.id if in_reply_to else None, now=now, **columns)
        parts = [{"message_id": message.id, "part_no": number, "start": start, "end": end, "state": "waiting",
                  "created_at": now} for number, (start, end) in enumerate(split(message.body or ""), 1)]
        await guarded_write(db, lambda connection: connection.execute(insert(ConversationPart), parts))
    _wake_after_commit(db, link.id)
    return message
