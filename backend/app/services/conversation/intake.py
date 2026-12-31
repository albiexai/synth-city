"""Take the owner's messages from a channel into the queue of their Supervisor (v4.7, #2749).

Each call is one transaction under the policy lock. The channel confirms receipt only after the call has returned.
"""
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import ConversationConfirmation, ConversationImage, ConversationLink, ConversationMessage
from app.services.conversation import limits, signals
from app.services.conversation.authority import resolve_link
from app.services.conversation.images import images_available, images_in_a_day
from app.services.conversation.links import is_code_text, redeem_code, users_supervisors
from app.services.conversation.notices import missed_notice, notify
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.conversation.states import move
from app.services.conversation.store import add_message, guarded_write

IntakeResult = Literal["stored", "repeated", "linked", "ignored"]
Change = Literal["edited", "deleted"]
IMAGES_ON = True  # The worker waits for the images of a message.


@dataclass(frozen=True)
class InboundEvent:
    """A message as the channel names it. For an edit or a deletion: the id and time of the original."""

    channel: str
    account_key: str
    chat_key: str
    sender_key: str
    sender_alt_key: str | None
    external_message_id: str
    sent_at: datetime  # the channel's time, UTC without a zone
    content_kind: str
    entry_method: str
    text: str | None = field(repr=False)  # of an edit: the new text, when the channel gives it
    forwarded: bool = False
    edited: bool = False
    thread_id: str | None = None  # the first message of the thread that it was written in; None outside a thread
    # The channel's ids of the images and files. Empty when one of the files is something else: then nothing is taken.
    images: tuple[str, ...] = field(default=(), repr=False)
    sent_again: bool = False  # The channel says that this is a repeat. The owner can have changed it since.


@asynccontextmanager
async def _transaction(db: AsyncSession) -> AsyncIterator[None]:
    """Commit, or keep nothing: a caller that catches the error cannot commit a half."""
    await lock_transaction(db)
    try:
        yield
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


def _with_clock_rule(event: InboundEvent, now: datetime) -> InboundEvent:
    return replace(event, sent_at=now) if event.sent_at > now + limits.CLOCK_AHEAD_ACCEPTED else event


def _too_old(event: InboundEvent, now: datetime) -> bool:
    return event.sent_at + limits.MESSAGE_EXPIRY <= now


def _chat(event: InboundEvent) -> dict[str, str]:
    return {"channel": event.channel, "account_key": event.account_key, "chat_key": event.chat_key}


async def _known(db: AsyncSession, event: InboundEvent) -> ConversationMessage | None:
    return await db.scalar(select(ConversationMessage).filter_by(
        **_chat(event), external_message_id=event.external_message_id).execution_options(populate_existing=True))


async def _redeem(db: AsyncSession, event: InboundEvent, now: datetime) -> ConversationLink | None:
    """The place of a code does not matter: a thread is no reason against it."""
    values = asdict(event)
    del values["thread_id"], values["images"], values["sent_again"]
    return await redeem_code(db, **values, now=now)


def _original_never_came(message: ConversationMessage) -> bool:
    """``changed`` can have stored this row. A message that was accepted keeps its text.

    ``before_link`` is also the reason of an original. That one had no code in it, so its repeat cancels none.
    """
    return message.state == "failed" and message.state_reason in ("edited", "deleted", "before_link") and (
        message.body is None)


async def _link_of_sender(db: AsyncSession, event: InboundEvent) -> ConversationLink | None:
    """The live link of this chat, if this person made it. A channel can name the same person by either id."""
    link = await db.scalar(select(ConversationLink).filter_by(**_chat(event)).where(
        ConversationLink.removed_at.is_(None)))
    if link is None:
        return None
    names = {link.sender_key, link.sender_alt_key} & {event.sender_key, event.sender_alt_key}
    return link if any(names) else None


async def _sent_before_link(db: AsyncSession, link: ConversationLink, sent_at: datetime) -> bool:
    """Whether the owner sent this before the code that made the link, so for whoever had the chat then.

    Both are the channel's own times. The controller's clock can be wrong. A later code in the chat has a row too,
    but only the first one was received when the link was made. That row goes after 30 days: a message from before it
    has expired long ago.
    """
    row = ConversationMessage
    linked = await db.scalar(select(row.sent_at).where(
        row.link_id == link.id, row.kind == "link_code", row.received_at == link.linked_at).order_by(row.id).limit(1))
    return linked is not None and sent_at < linked


async def _works(db: AsyncSession, link: ConversationLink | None) -> bool:
    return link is not None and link.actor_id in await users_supervisors(db, link.owner_user_id)


async def _cancel_passed_requests(db: AsyncSession, link: ConversationLink, sent_at: datetime, now: datetime) -> None:
    """A message that arrives late, but was sent between a request and its "yes", takes the "yes" back.

    Times count in whole seconds. The same second is in between.
    """
    request, answer, confirmation = aliased(ConversationMessage), aliased(ConversationMessage), ConversationConfirmation
    answered = (await db.execute(
        select(confirmation.id, confirmation.state, confirmation.fully_sent_at, answer.sent_at)
        .join(request, request.id == confirmation.message_id)
        .join(answer, answer.id == confirmation.answer_message_id)
        .where(request.link_id == link.id, confirmation.state.in_(("reserved", "confirmed"))))).all()
    for number, state, asked_at, yes_at in answered:
        if asked_at.replace(microsecond=0) <= sent_at.replace(microsecond=0) <= yes_at.replace(microsecond=0):
            await move(db, confirmation, number, from_=state, to="cancelled", reason="late_message", now=now)


async def _store(
    db: AsyncSession, link: ConversationLink, event: InboundEvent, *, state: str, reason: str | None = None,
    kind: str = "text", now: datetime,
) -> ConversationMessage:
    """Only a message that waits keeps its text and its images. The others count as a message in between."""
    message = await add_message(
        db, link, direction="in", speaker="owner", kind=kind, state=state, state_reason=reason, now=now,
        body=(event.text or "") if state == "waiting" else None, content_kind=event.content_kind,
        entry_method=event.entry_method, external_message_id=event.external_message_id, sent_at=event.sent_at,
        received_at=now, expires_at=event.sent_at + limits.MESSAGE_EXPIRY, forwarded=event.forwarded,
        edited=event.edited, thread_id=event.thread_id)
    if state == "waiting" and event.images:
        images = [{"message_id": message.id, "position": position, "state": "waiting", "external_file_id": file_id,
                   "created_at": now} for position, file_id in enumerate(event.images, start=1)]
        await guarded_write(db, lambda connection: connection.execute(insert(ConversationImage), images))
    if reason == "before_link":
        return message  # it is older than every request of this link
    await _cancel_passed_requests(db, link, event.sent_at, now)
    return message


async def _refusal(db: AsyncSession, link: ConversationLink, event: InboundEvent, now: datetime) -> str | None:
    if event.forwarded:
        return "forwarded"
    with_images = IMAGES_ON and event.content_kind == "file" and bool(event.images)
    if not with_images and (event.content_kind != "text" or not (event.text or "").strip()):
        return "not_text"
    if with_images and not images_available(db.get_bind().engine.url):
        return "files_unavailable"
    if with_images and len(event.images) > limits.IMAGES_PER_MESSAGE:
        return "too_many_files"
    if len(event.text or "") > limits.MESSAGE_MAX_CHARS:
        return "too_long"
    table = ConversationMessage
    count = select(func.count()).select_from(table).where(table.direction == "in")
    # Only an accepted message has a body, so refused ones do not keep the chat blocked.
    accepted = count.where(table.link_id == link.id, table.body.is_not(None))
    for window, most in ((timedelta(minutes=1), limits.MESSAGES_PER_LINK_PER_MINUTE),
                         (timedelta(hours=1), limits.MESSAGES_PER_LINK_PER_HOUR)):
        if await db.scalar(accepted.where(table.created_at > now - window)) >= most:
            return "rate"
    waiting = count.where(table.actor_id == link.actor_id, table.state == "waiting", table.expires_at > now)
    if await db.scalar(waiting) >= limits.WAITING_MESSAGES_PER_SUPERVISOR:
        return "queue_full"
    if with_images and (await images_in_a_day(db, link.actor_id, now) + len(event.images)
                        > limits.IMAGES_PER_SUPERVISOR_PER_DAY):
        return "too_many_files_today"
    return None


async def _receive(db: AsyncSession, given: InboundEvent, now: datetime) -> tuple[IntakeResult, int | None]:
    event = _with_clock_rule(given, now)
    known = await _known(db, event)
    if known is not None:
        if _original_never_came(known) and is_code_text(event.text or ""):
            # As for an edit: the code never links and counts no attempt, but it can be cancelled.
            await _redeem(db, replace(event, edited=True), now)
        return "repeated", None
    link = await _link_of_sender(db, event)
    if is_code_text(event.text or ""):
        if linked := await _redeem(db, given, now):  # its row keeps the channel's time, for _sent_before_link
            if linked.channel == "slack":
                await enqueue(db, linked, kind="notice", body="Synth City: This chat is linked to your Supervisor.",
                              now=now)
            return "linked", None
        if not await _works(db, link):
            return "ignored", None
        message = await _store(db, link, event, kind="link_code", state="failed", reason="link_code", now=now)
        await notify(db, message, "code_not_sent", now=now)
    elif link is None:
        return "ignored", None
    elif await _sent_before_link(db, link, given.sent_at):
        message = await _store(db, link, event, state="failed", reason="before_link", now=now)
        await notify(db, message, "before_link", now=now)
    elif reason := await _refusal(db, link, event, now):
        message = await _store(db, link, event, state="failed", reason=reason, now=now)
        await notify(db, message, reason, now=now)
    elif _too_old(event, now):
        await notify(db, await _store(db, link, event, state="expired", now=now), "expired", now=now)
    elif event.sent_again:
        message = await _store(db, link, event, state="failed", reason="not_connected", now=now)
        await notify(db, message, "not_connected", now=now)
    else:
        await _store(db, link, event, state="waiting", now=now)
    return "stored", link.actor_id


async def receive(db: AsyncSession, event: InboundEvent, *, now: datetime) -> IntakeResult:
    """Store one message and commit. When it raises, nothing is stored and the channel must send it again."""
    async with _transaction(db):
        result, actor_id = await _receive(db, event, now)
    if actor_id is not None:
        signals.wake_worker(actor_id)
        if event.images:
            signals.wake_loader()
    return result


# A message that never came, and that no notice has counted yet. Internal: the second one is of a chat read in part.
_UNTOLD, _UNTOLD_PART = "missed_untold", "missed_untold_part"


async def _proved_link(
    db: AsyncSession, link_id: int, proved: Callable[[ConversationLink], bool], now: datetime,
) -> ConversationLink | None:
    if isinstance(await resolve_link(db, link_id, now=now), str):
        return None
    link = await db.get_one(ConversationLink, link_id, populate_existing=True)
    return link if proved(link) else None


async def unstored(db: AsyncSession, link_id: int, found: Sequence[tuple[str, datetime]]) -> list:
    """The messages without a row, read without the lock. ``store_missed`` looks again."""
    link = await db.get_one(ConversationLink, link_id)
    table = ConversationMessage
    known = set(await db.scalars(select(table.external_message_id).where(
        table.channel == link.channel, table.account_key == link.account_key, table.chat_key == link.chat_key,
        table.external_message_id.in_([message_id for message_id, _ in found]))))
    return [entry for entry in found if entry[0] not in known]


async def store_missed(
    db: AsyncSession, link_id: int, group: Sequence[tuple[str, datetime]], *, partial: bool,
    proved: Callable[[ConversationLink], bool], now: datetime,
) -> bool:
    """Store these messages that never came, so that none is delivered. Then commit. False: the link is not valid."""
    async with _transaction(db):
        if (link := await _proved_link(db, link_id, proved, now)) is None:
            return False
        for message_id, sent_at in group:
            event = InboundEvent(
                channel=link.channel, account_key=link.account_key, chat_key=link.chat_key,
                sender_key=link.sender_key, sender_alt_key=link.sender_alt_key, external_message_id=message_id,
                sent_at=sent_at, content_kind="other", entry_method="unknown", text=None)
            if await _known(db, event) is None and not await _sent_before_link(db, link, sent_at):
                # As any message, it can take a "yes" back.
                await _store(db, link, event, state="failed", reason=_UNTOLD_PART if partial else _UNTOLD, now=now)
    return True


async def tell_missed(
    db: AsyncSession, link_id: int, *, partial: bool, oldest: datetime,
    proved: Callable[[ConversationLink], bool], now: datetime,
) -> int:
    """Tell the owner once how many stored messages no notice has counted, and mark them as told. Then commit.

    Some can be from a search that stopped. "At least": a chat was read in part, or a row is from before this
    search's time, so there can be more.
    """
    async with _transaction(db):
        if (link := await _proved_link(db, link_id, proved, now)) is None:
            return 0
        table = ConversationMessage
        untold = (
            table.link_id == link.id, table.channel == link.channel, table.account_key == link.account_key,
            table.chat_key == link.chat_key, table.direction == "in", table.state == "failed",
            table.state_reason.in_((_UNTOLD, _UNTOLD_PART)))
        count, first, last, in_part = (await db.execute(select(
            func.count(), func.min(table.sent_at), func.max(table.sent_at),
            func.count().filter(table.state_reason == _UNTOLD_PART)).where(*untold))).one()
        if count:
            body = missed_notice(count, first, last, at_least=partial or bool(in_part) or first < oldest)
            await enqueue(db, link, kind="notice", body=body, now=now)
            await db.execute(update(table).where(*untold).values(state_reason="not_connected"))
    return count


async def _change(db: AsyncSession, given: InboundEvent, change: Change, now: datetime) -> int | None:
    event = _with_clock_rule(given, now)
    message, link = await _known(db, event), await _link_of_sender(db, event)
    actor_id = None
    if message is None:
        if link is not None:  # the original can still arrive: then it is a repeat, and nobody carries it out
            before_link = change == "edited" and await _sent_before_link(db, link, given.sent_at)
            reason = "before_link" if before_link else change
            message, actor_id = await _store(db, link, event, state="failed", reason=reason, now=now), link.actor_id
            if not _too_old(event, now):
                await notify(db, message, reason, now=now)
    elif message.state == "waiting":
        actor_id = message.actor_id
        await move(db, ConversationMessage, message.id, from_="waiting", to="failed", reason=change, now=now)
        await notify(db, message, change, now=now)
    elif message.state == "delivering" and message.cancel_requested_at is None:
        actor_id = message.actor_id
        await db.execute(update(ConversationMessage).where(ConversationMessage.id == message.id).values(
            cancel_requested_at=now, cancel_reason=change))
    if event.edited and is_code_text(event.text or ""):
        await _redeem(db, event, now)  # an edited code never links, but it can be cancelled
        if await _works(db, link):
            # The message can belong to an older link of this chat. Nothing is sent on that one.
            await notify(db, message, "code_not_sent", link=link, now=now)
    return actor_id


async def changed(db: AsyncSession, event: InboundEvent, *, change: Change, now: datetime) -> None:
    """The owner edited or deleted a message. It is cancelled when its delivery has not ended. Then commit."""
    event = replace(event, edited=change == "edited")
    async with _transaction(db):
        actor_id = await _change(db, event, change, now)
    if actor_id is not None:
        signals.wake_worker(actor_id)
