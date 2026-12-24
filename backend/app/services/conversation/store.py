"""Write and read the messages of a conversation. Chat text must not reach a log, an error or a repr."""
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.team_directors_service import serialize_policy_write

# 32 characters. The ones that look alike (0 and O, 1 and I) are left out.
_REFERENCE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


@dataclass(frozen=True)
class OutboundPart:
    """What a channel gets to send."""

    part_id: int
    message_id: int
    part_no: int
    parts_total: int
    text: str = field(repr=False)
    created_at: datetime  # of the message


async def _free_reference(db: AsyncSession) -> str:
    while True:
        reference = "".join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))
        if await db.scalar(select(ConversationMessage.id).where(ConversationMessage.reference == reference)) is None:
            return reference


async def add_message(
    db: AsyncSession, link: ConversationLink, *,
    direction: str, speaker: str, kind: str, state: str, now: datetime, **columns,
) -> ConversationMessage:
    """Add the next message of the link's conversation, in the caller's transaction.

    The policy lock is held from here to the commit. So ``seq`` is unique, and ``id`` is the order of receipt.
    """
    await serialize_policy_write(db)
    last = await db.scalar(select(func.max(ConversationMessage.seq)).where(
        ConversationMessage.conversation_id == link.conversation_id))
    message = ConversationMessage(
        link_id=link.id, actor_id=link.actor_id, conversation_id=link.conversation_id, seq=(last or 0) + 1,
        channel=link.channel, account_key=link.account_key, chat_key=link.chat_key,
        reference=await _free_reference(db), direction=direction, speaker=speaker, kind=kind,
        state=state, state_changed_at=now, created_at=now, **columns,
    )
    db.add(message)
    await db.flush()
    return message


async def next_waiting(db: AsyncSession, actor_id: int) -> ConversationMessage | None:
    """The owner's message that this Supervisor gets next, over all its conversations."""
    return await db.scalar(select(ConversationMessage).where(
        ConversationMessage.actor_id == actor_id, ConversationMessage.direction == "in",
        ConversationMessage.state == "waiting",
    ).order_by(ConversationMessage.id).limit(1))


def _open_fence(text: str) -> tuple[str, str] | None:
    """The opening line and the marks of the code fence that is still open at the end of ``text``."""
    opened = None
    for line in text.split("\n"):
        if not (match := _FENCE.fullmatch(line)):
            continue
        marks, rest = match.groups()
        if opened is None:
            if marks[0] == "~" or "`" not in rest:  # otherwise it is code inside a line
                opened = (line, marks)
        elif marks.startswith(opened[1]) and not rest.strip():
            opened = None
    return opened


def _part_text(body: str, part: ConversationPart, parts_total: int) -> str:
    text = body[part.start:part.end]
    if parts_total == 1:
        return text
    if before := _open_fence(body[:part.start]):
        text = f"{before[0]}\n{text}"
    if after := _open_fence(body[:part.end]):
        text += after[1] if text.endswith("\n") else f"\n{after[1]}"
    return f"({part.part_no}/{parts_total})\n{text}"


async def outbound_part(db: AsyncSession, part: ConversationPart) -> OutboundPart:
    """The part with its text. The text comes only from stored values, so it is the same after a restart."""
    message = await db.get_one(ConversationMessage, part.message_id)
    total = await db.scalar(select(func.count()).where(ConversationPart.message_id == message.id))
    return OutboundPart(part.id, message.id, part.part_no, total, _part_text(message.body or "", part, total),
                        message.created_at)
