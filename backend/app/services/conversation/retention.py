"""Keep conversations for 30 days (CV-R10, #2756).

Each row goes by its own ``created_at``. An old message stays while a newer part or confirmation still needs it.
A newer reply does not hold it: the database clears the reply's reference. SQLite does not overwrite deleted text
at once.
"""
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import (
    ConversationConfirmation, ConversationLink, ConversationLinkCode, ConversationMessage, ConversationPart,
)
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.tasks import to_the_end

KEEP = timedelta(days=30)
CODES_KEEP = timedelta(days=1)
INTERVAL = timedelta(hours=1)
BATCH = 500


def _expired(now: datetime) -> tuple:
    """Each table with what goes from it. A row that refers to another one comes before it."""
    old, spent = now - KEEP, now - CODES_KEEP
    confirmation, part, message = ConversationConfirmation, ConversationPart, ConversationMessage
    code, link = ConversationLinkCode, ConversationLink
    needed = or_(
        exists().where(part.message_id == message.id).correlate(message),
        exists().where(or_(confirmation.message_id == message.id,
                           confirmation.answer_message_id == message.id)).correlate(message),
    )
    return (
        (confirmation, confirmation.created_at < old),
        (part, part.created_at < old),
        (message, and_(message.created_at < old, ~needed)),
        (code, or_(code.used_at < spent, code.expires_at < spent)),
        (link, and_(link.removed_at.is_not(None), ~exists().where(message.link_id == link.id).correlate(link))),
    )


async def _batch(sessions: async_sessionmaker[AsyncSession], table, condition) -> int:
    async with sessions() as db:
        await lock_transaction(db)
        numbers = select(table.id).where(condition).order_by(table.id).limit(BATCH).correlate(None)
        result = await db.execute(
            delete(table).where(table.id.in_(numbers)).execution_options(synchronize_session=False))
        await db.commit()
        return result.rowcount


async def delete_old(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> None:
    """Delete what is older than it may be, in batches, each in its own transaction."""
    for table, condition in _expired(now):
        while await to_the_end(_batch(sessions, table, condition)) == BATCH:
            pass
