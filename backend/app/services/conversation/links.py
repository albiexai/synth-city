"""Tie a private chat to its user's own Supervisor with a one-time code (v4.7, #2740).

The policy lock covers every decision. The caller owns the transaction, and ``now`` is the time of receipt.
"""
import re
import secrets
from collections import deque
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationLink, ConversationLinkCode, ConversationMessage, MailExternalActor
from app.services.conversation import limits
from app.services.conversation.authority import cancel_for
from app.services.conversation.store import READABLE_ALPHABET, add_message
from app.services.factory_audit_service import record_event
from app.services.supervisor_ownership import teams_acting
from app.services.team_directors_service import serialize_policy_write

# ASCII only: without it, two letters of other alphabets count as K and S.
_CODE = re.compile(rf"{limits.LINK_CODE_PREFIX}[{READABLE_ALPHABET}]{{{limits.LINK_CODE_CHARS}}}",
                   re.ASCII | re.IGNORECASE)

# Time and names of each sender that tried a code. It is in memory, so a restart starts at zero.
_attempts: deque[tuple[datetime, frozenset[tuple[str, str, str]]]] = deque()


class LinkError(ValueError):
    """A refusal with a fixed code."""


def is_code_text(text: str) -> bool:
    """Whether the whole text has the form of a code."""
    return _CODE.fullmatch(text) is not None


def _digest(code: str) -> str:
    return sha256(code.upper().encode()).hexdigest()


def _count_attempt(sender: frozenset[tuple[str, str, str]], now: datetime) -> bool:
    """Count one attempt. False when the sender or the factory has none left."""
    while _attempts and _attempts[0][0] <= now - limits.LINK_ATTEMPT_WINDOW:
        _attempts.popleft()
    of_sender = sum(not sender.isdisjoint(names) for _, names in _attempts)
    if of_sender >= limits.LINK_ATTEMPTS_PER_SENDER or len(_attempts) >= limits.LINK_ATTEMPTS_PER_FACTORY:
        return False
    _attempts.append((now, sender))
    return True


def _user(user_id: int) -> dict:
    return {"actor_kind": "user", "actor_user_id": user_id}


async def _record(db: AsyncSession, event: str, channel: str, actor_id: int, by: dict, now: datetime,
                  reason: str | None = None) -> None:
    """Audit without the chat, the sender or the code."""
    await record_event(
        db, event_kind=f"conversation_link.{event}", source="conversation", occurred_at=now, actor=by,
        action_outcome="applied", sanitized_reason=reason,
        after_values={"channel": channel, "supervisor_actor_id": actor_id})


async def users_supervisors(db: AsyncSession, user_id: int) -> list[int]:
    """The user's own Supervisors that serve a team. A failed first launch leaves actors that serve nobody."""
    owned = await db.scalars(select(MailExternalActor.id).where(
        MailExternalActor.owner_user_id == user_id, MailExternalActor.revoked_at.is_(None),
    ).order_by(MailExternalActor.id))
    return [actor_id for actor_id in owned.all() if await teams_acting(db, actor_id)]


async def _live_links(db: AsyncSession, actor_id: int) -> list[int]:
    return list(await db.scalars(select(ConversationLink.id).where(
        ConversationLink.actor_id == actor_id, ConversationLink.removed_at.is_(None))))


async def create_code(
    db: AsyncSession, *, user_id: int, channel: str, actor_id: int, now: datetime,
) -> tuple[str, datetime]:
    """Return a new code and its expiry. Only its digest is stored, and the user's older code is cancelled."""
    await serialize_policy_write(db)
    if actor_id not in await users_supervisors(db, user_id):
        raise LinkError("conversation_no_supervisor")
    made = await db.scalar(select(func.count(ConversationLinkCode.id)).where(
        ConversationLinkCode.user_id == user_id, ConversationLinkCode.created_at > now - timedelta(hours=1)))
    if made >= limits.LINK_CODES_PER_USER_PER_HOUR:
        raise LinkError("conversation_code_limit")
    await db.execute(update(ConversationLinkCode).where(
        ConversationLinkCode.user_id == user_id, ConversationLinkCode.channel == channel,
        ConversationLinkCode.used_at.is_(None), ConversationLinkCode.cancelled_at.is_(None),
    ).values(cancelled_at=now))
    code = limits.LINK_CODE_PREFIX + "".join(
        secrets.choice(READABLE_ALPHABET) for _ in range(limits.LINK_CODE_CHARS))
    expires_at = now + limits.LINK_CODE_EXPIRY
    db.add(ConversationLinkCode(
        code_sha256=_digest(code), channel=channel, actor_id=actor_id, user_id=user_id, created_at=now,
        expires_at=expires_at))
    await db.flush()
    await _record(db, "code_created", channel, actor_id, _user(user_id), now)
    return code, expires_at


async def redeem_code(
    db: AsyncSession, *, channel: str, account_key: str, chat_key: str, sender_key: str, sender_alt_key: str | None,
    external_message_id: str, sent_at: datetime, text: str, content_kind: str, entry_method: str, forwarded: bool,
    edited: bool, now: datetime,
) -> ConversationLink | None:
    """Link the chat that sent a valid code. None for every failure.

    Commit after None too: the code can be cancelled or used up.
    """
    if not is_code_text(text):
        return None
    await serialize_policy_write(db)
    chat = {"channel": channel, "account_key": account_key, "chat_key": chat_key}
    # An edit has the id of its original. It never links, but its code can be cancelled below.
    if not edited and await db.scalar(
            select(ConversationMessage.id).filter_by(**chat, external_message_id=external_message_id)):
        return None  # the channel repeats an event

    old = (await db.execute(select(
        ConversationLink.id, ConversationLink.actor_id, ConversationLink.owner_user_id,
    ).filter_by(**chat).where(ConversationLink.removed_at.is_(None)))).one_or_none()
    code = ConversationLinkCode
    valid = [code.code_sha256 == _digest(text), code.channel == channel, code.used_at.is_(None),
             code.cancelled_at.is_(None), code.expires_at > now]
    if old is not None and old.actor_id in await users_supervisors(db, old.owner_user_id):
        # The code was shown in the wrong place. Its end gives nobody anything, so no limit applies.
        await db.execute(update(code).where(*valid).values(cancelled_at=now))
        return None

    if content_kind != "text" or entry_method != "typed" or forwarded or edited:
        return None
    names = frozenset((channel, account_key, key) for key in (sender_key, sender_alt_key) if key)
    if not _count_attempt(names, now):
        return None
    if old is not None:
        valid.append(code.user_id == old.owner_user_id)  # only its owner replaces a dead link
    found = (await db.execute(
        update(code).where(*valid).values(used_at=now).returning(code.user_id, code.actor_id))).one_or_none()
    if found is None or found.actor_id not in await users_supervisors(db, found.user_id):
        return None

    if old is not None:
        await remove_link(db, old.id, reason="replaced", now=now, recording_actor=_user(found.user_id))
    link = ConversationLink(
        **chat, sender_key=sender_key, sender_alt_key=sender_alt_key, actor_id=found.actor_id,
        owner_user_id=found.user_id, conversation_id=uuid4(), created_at=now, linked_at=now,
        receives_unprompted=not await _live_links(db, found.actor_id))
    db.add(link)
    await db.flush()
    # With this row, a repeated event is found and never read as an instruction.
    await add_message(
        db, link, direction="in", speaker="owner", kind="link_code", state="failed", state_reason="link_code", now=now,
        entry_method=entry_method, external_message_id=external_message_id, sent_at=sent_at, received_at=now)
    await _record(db, "linked", channel, found.actor_id, _user(found.user_id), now)
    return link


async def choose_unprompted(db: AsyncSession, link_id: int, *, user_id: int) -> ConversationLink:
    """Give this link of the user the messages that its Supervisor starts. One link of a Supervisor has them."""
    await serialize_policy_write(db)
    link = await db.scalar(select(ConversationLink).where(
        ConversationLink.id == link_id, ConversationLink.owner_user_id == user_id,
        ConversationLink.removed_at.is_(None)).execution_options(populate_existing=True))
    if link is None:
        raise LinkError("conversation_link_missing")
    # First the old one: the database allows only one at a time.
    await db.execute(update(ConversationLink).where(
        ConversationLink.actor_id == link.actor_id, ConversationLink.id != link_id,
        ConversationLink.receives_unprompted).values(receives_unprompted=False))
    link.receives_unprompted = True
    await db.flush()
    return link


async def remove_link(db: AsyncSession, link_id: int, *, reason: str, now: datetime, recording_actor: dict) -> None:
    """End a link once. The Supervisor's only link that is left gets the unprompted messages."""
    await serialize_policy_write(db)
    removed = (await db.execute(update(ConversationLink).where(
        ConversationLink.id == link_id, ConversationLink.removed_at.is_(None),
    ).values(removed_at=now, removed_reason=reason).returning(
        ConversationLink.channel, ConversationLink.actor_id))).one_or_none()
    if removed is None:
        return
    left = await _live_links(db, removed.actor_id)
    if len(left) == 1:
        await db.execute(update(ConversationLink).where(ConversationLink.id == left[0]).values(
            receives_unprompted=True))
    await cancel_for(db, link_id=link_id, reason=reason if reason == "user_removed" else "link_removed", now=now)
    await _record(db, "removed", removed.channel, removed.actor_id, recording_actor, now, reason)


async def remove_user_access(db: AsyncSession, user_id: int, *, now: datetime, recording_actor: dict) -> None:
    """End all links and all unused codes of a removed user. Adding the user again uses the same user row."""
    await serialize_policy_write(db)
    for link_id in (await db.scalars(select(ConversationLink.id).where(
            ConversationLink.owner_user_id == user_id, ConversationLink.removed_at.is_(None)))).all():
        await remove_link(db, link_id, reason="user_removed", now=now, recording_actor=recording_actor)
    # Also for a channel where the user never had a link.
    await db.execute(update(ConversationLinkCode).where(
        ConversationLinkCode.user_id == user_id, ConversationLinkCode.used_at.is_(None),
        ConversationLinkCode.cancelled_at.is_(None)).values(cancelled_at=now))
