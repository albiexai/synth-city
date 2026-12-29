"""Send the stored messages to the owner: in order, and never twice on a guess (v4.7, #2748).

These are the delivery rules of the v4.7 conversation plan. No transaction is open during a call to a channel.

An image takes two calls. ``prepare`` uploads it while its part is still ``waiting``, so after a stop it can be done
again. ``send`` shares it, and like a text it is never done again unless the channel clearly refused it for now.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import BinaryIO, TypeVar

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationLink, ConversationMessage, ConversationPart,
)
from app.services.conversation import images, signals
from app.services.conversation.channels import ChannelAdapter, Prepared, Refused, Retry, Sent, Unclear
from app.services.conversation.limits import SEND_ATTEMPTS_PER_PART, SEND_RETRY_DELAYS, UNSENT_PART_MAX_AGE
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.states import move
from app.services.conversation.store import OutboundPart, outbound_part
from app.services.conversation.tasks import stop_if_cancelled, to_the_end

logger = logging.getLogger(__name__)
T = TypeVar("T")
UNFINISHED = ("waiting", "sending")
_CALL_LIMIT = timedelta(seconds=60)  # A channel has shorter limits of its own. This one ends a call that hangs.
_AT_ONCE = timedelta(0)
# What the owner reads when an image of a reply failed with this code. For every other one: reply_file_not_sent.
_IMAGE_NOTICES = {"missing_scope": "reply_file_permission_missing", "send_unclear": "reply_file_unclear"}


class _NoticeFailed(Exception):
    """The transaction cannot be used any more. ``_with_notice`` does its work again without the notice."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def record_sent(db: AsyncSession, part_id: int, sent: Sent, *, now: datetime) -> bool:
    """The part has arrived. With the last part, so has the message, and a confirmation request opens.

    False, and no change, when the part has its result already. The caller commits.
    """
    part, confirmation = ConversationPart, ConversationConfirmation
    await lock_transaction(db)
    if not await move(db, part, part_id, from_="sending", to="sent", now=now):
        return False
    await db.execute(update(part).where(part.id == part_id).values(
        external_message_id=sent.external_message_id, sent_at=sent.sent_at))
    message_id = await db.scalar(select(part.message_id).where(part.id == part_id))
    if await db.scalar(select(part.id).where(part.message_id == message_id, part.state != "sent").limit(1)):
        return True
    await move(db, ConversationMessage, message_id, from_="queued", to="sent", now=now)
    request = await db.scalar(select(confirmation.id).where(confirmation.message_id == message_id))
    if request and await move(db, confirmation, request, from_="sending", to="open", now=now):
        latest = select(func.max(part.sent_at)).where(part.message_id == message_id).scalar_subquery()
        await db.execute(update(confirmation).where(confirmation.id == request).values(fully_sent_at=latest))
    return True


async def _tell_about_image(db: AsyncSession, message_id: int, code: str, now: datetime) -> None:
    """The notice for a failed reply, when all its text has arrived and the link still exists."""
    part, image, message, link = ConversationPart, ConversationImage, ConversationMessage, ConversationLink
    text_is_missing = exists().where(
        part.message_id == message_id, part.state != "sent", ~exists().where(image.part_id == part.id))
    reply = await db.scalar(select(message).join(link, link.id == message.link_id).where(
        message.id == message_id, link.removed_at.is_(None), ~text_is_missing))
    if reply:
        await notify(db, reply, _IMAGE_NOTICES.get(code, "reply_file_not_sent"), now=now)


async def record_failed(db: AsyncSession, part_id: int, code: str, *, now: datetime, tell: bool = True) -> bool:
    """The part will not arrive, so its message fails, and its confirmation request is cancelled.

    The code is fixed, never chat text. False, and no change, when the part has its result already. The caller commits.
    With ``tell``, the owner gets a notice when only images are missing.
    """
    part, confirmation = ConversationPart, ConversationConfirmation
    await lock_transaction(db)
    message_id = await db.scalar(select(part.message_id).where(part.id == part_id, part.state.in_(UNFINISHED)))
    if message_id is None:
        return False
    for row in (await db.execute(select(part.id, part.state).where(
            part.message_id == message_id, part.state.in_(UNFINISHED)))).all():
        await move(db, part, row.id, from_=row.state, to="failed", reason=code, now=now)
    await move(db, ConversationMessage, message_id, from_="queued", to="failed", reason=code, now=now)
    if request := await db.scalar(select(confirmation.id).where(confirmation.message_id == message_id)):
        await move(db, confirmation, request, from_="sending", to="cancelled", reason=code, now=now)
    if tell:
        try:
            await _tell_about_image(db, message_id, code, now)
        except Exception as error:
            raise _NoticeFailed(type(error).__name__) from None
    return True


async def _with_notice(work: Callable[..., Awaitable[T]], *args, **options) -> T:
    """Store a failure and its notice together. When the notice fails, store the failure alone: it matters more."""
    try:
        return await work(*args, **options)
    except _NoticeFailed as error:
        logger.warning("A failed chat message is stored without its notice (%s)", error)
        stop_if_cancelled()
    return await work(*args, **options, tell=False)


async def _pause(woken: asyncio.Event, time: timedelta) -> None:
    try:
        async with asyncio.timeout(time.total_seconds()):
            await woken.wait()
    except TimeoutError:
        pass


async def _ask(call: Callable[[ConversationLink, OutboundPart], Awaitable[T]], link: ConversationLink,
               part: OutboundPart) -> T | None:
    """The answer of the channel. None when the call failed: the channel may have done its work before that."""
    try:
        async with asyncio.timeout(_CALL_LIMIT.total_seconds()):
            return await call(link, part)
    except Exception as error:
        # Only the type. The error of a channel can quote the text or a token.
        logger.warning("Chat message %s: the channel gave no answer (%s)", part.message_id, type(error).__name__)
        return None


class ConversationSender:
    """Sends for the channels that have an adapter. Another channel fetches its parts itself.

    Give it all adapters before ``recover``, and call ``recover`` before ``run``. ``sessions`` keep objects on commit.
    """

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], adapters: Mapping[str, ChannelAdapter], *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._sessions, self._adapters, self._clock = sessions, adapters, clock
        self._to_serve: asyncio.Queue[int] = asyncio.Queue()
        self._woken: dict[int, asyncio.Event] = {}  # one for each link that has a task

    def wake(self, link_id: int) -> None:
        self._to_serve.put_nowait(link_id)

    async def recover(self) -> None:
        """Look up the parts that a stopped controller was sending. Then end the parts that are too old."""
        for link_id in await self._links_with_parts("sending"):
            try:
                await self._send_next(link_id)
            except Exception as error:  # ``run`` looks again
                logger.warning("Chat link %s was not recovered (%s)", link_id, type(error).__name__)
        while await _with_notice(self._end_next_old):
            pass

    async def _end_next_old(self, *, tell: bool = True) -> bool:
        """End the first message that is too old. Each one has its own transaction, so a notice that fails is alone."""
        part, message = ConversationPart, ConversationMessage
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            # For every channel. A part that a connector has taken can still arrive, so its message stays.
            taken = select(part.message_id).where(part.state == "sending")
            part_id = await db.scalar(select(part.id).join(message).where(
                part.state == "waiting", message.created_at <= self._clock() - UNSENT_PART_MAX_AGE,
                message.id.not_in(taken)).order_by(message.id, part.part_no).limit(1))
            return part_id is not None and await record_failed(db, part_id, "stale", now=self._clock(), tell=tell)

    async def run(self) -> None:
        """One task for each link that has parts to send. They stop with this call."""
        self._woken.clear()
        async with asyncio.TaskGroup() as links:
            for link_id in await self._until_it_works(lambda: to_the_end(self._links_with_parts(*UNFINISHED))):
                self.wake(link_id)
            while True:
                link_id = await self._to_serve.get()
                if link_id in self._woken:
                    self._woken[link_id].set()
                else:
                    self._woken[link_id] = asyncio.Event()
                    links.create_task(self._serve(link_id))

    async def _links_with_parts(self, *states: str) -> list[int]:
        part, message, link = ConversationPart, ConversationMessage, ConversationLink
        of_link = select(link.id).join(message, message.link_id == link.id).join(part, part.message_id == message.id)
        async with self._sessions() as db:
            return list((await db.scalars(of_link.where(
                part.state.in_(states), link.channel.in_(self._adapters)).distinct())).all())

    async def _until_it_works(self, work: Callable[[], Awaitable[T]]) -> T:
        while True:
            try:
                return await work()
            except Exception as error:
                logger.warning("The chat sender tries again (%s)", type(error).__name__)
                stop_if_cancelled()
            await _pause(asyncio.Event(), SEND_RETRY_DELAYS[0])

    async def _serve(self, link_id: int) -> None:
        """Send until nothing is left. Nothing may come between the last look and the end of the entry."""
        woken = self._woken[link_id]
        try:
            while True:
                woken.clear()
                wait = await self._until_it_works(lambda: self._send_next(link_id))
                if wait:
                    await _pause(woken, wait)
                elif wait is None and not woken.is_set():
                    return
        finally:
            del self._woken[link_id]

    async def _send_next(self, link_id: int) -> timedelta | None:
        """Bring the link's first unfinished part one step on. The time until the next step, or None without a part."""
        taken = await to_the_end(_with_notice(self._take, link_id))
        if not isinstance(taken, tuple):
            return taken
        chat, to_send, was_sending, attempt, deadline = taken
        adapter = self._adapters[chat.channel]
        if to_send.image and not was_sending:
            uploaded = await self._prepare(adapter, chat, to_send)
            if not isinstance(uploaded, Prepared):
                await to_the_end(_with_notice(self._store, uploaded, to_send, attempt, deadline, preparing=True))
                return _AT_ONCE
            taken = await to_the_end(_with_notice(
                self._take, link_id, (to_send.part_id, attempt, uploaded.external_file_id)))
            if not isinstance(taken, tuple):
                return taken
            chat, to_send, *_ = taken
        answer = Unclear() if was_sending else await _ask(adapter.send, chat, to_send)
        if not isinstance(answer, (Sent, Retry, Refused)):
            found = await _ask(adapter.find_sent, chat, to_send)
            if isinstance(found, Retry) and self._clock() < deadline:
                return SEND_RETRY_DELAYS[0]  # It stays ``sending``, so the next step only looks again.
            answer = found if isinstance(found, Sent) else Refused("send_unclear")
        await to_the_end(_with_notice(self._store, answer, to_send, attempt, deadline))
        return _AT_ONCE

    async def _prepare(
        self, adapter: ChannelAdapter, chat: ConversationLink, to_send: OutboundPart,
    ) -> Prepared | Retry | Refused:
        """Upload the image. Nobody sees it yet, so every failure without a clear answer can be tried again."""
        file = await self._open(to_send.image)
        if isinstance(file, (Retry, Refused)):
            return file
        with file:
            answer = await _ask(partial(adapter.prepare, file=file), chat, to_send)
        return answer if isinstance(answer, (Prepared, Retry, Refused)) else Retry(None)

    async def _open(self, image: ConversationImage) -> BinaryIO | Retry | Refused:
        try:
            # The address of the database whose rows are sent, and not a setting.
            folder = await asyncio.to_thread(images.image_folder, self._sessions.kw["bind"].url)
            return Refused("file_unavailable") if folder is None else await images.open_image(folder, image)
        except images.ImageUnavailable:
            return Refused("file_unavailable")
        except images.ImageStorageFailed:
            return Retry(None)

    async def _take(
        self, link_id: int, uploaded: tuple[int, int, str] | None = None, *, tell: bool = True,
    ) -> tuple[ConversationLink, OutboundPart, bool, int, datetime] | timedelta | None:
        """The part to send now, after its state is ``sending``. Else what ``_send_next`` answers.

        An image is first taken to be uploaded, and stays ``waiting``. ``uploaded`` is the result: the part, the
        attempt and the id of the file. It counts only when both are still the same.
        """
        part, message, link = ConversationPart, ConversationMessage, ConversationLink
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            row = (await db.execute(
                select(part, message.created_at, link).join(message, message.id == part.message_id)
                .join(link, link.id == message.link_id)
                .where(link.id == link_id, link.channel.in_(self._adapters), part.state.in_(UNFINISHED))
                .order_by(message.id, part.part_no).limit(1))).one_or_none()
            if row is None:
                return None
            chat, first, attempt = row.ConversationLink, row.ConversationPart, row.ConversationPart.attempts
            to_send, deadline = await outbound_part(db, first), row.created_at + UNSENT_PART_MAX_AGE
            was_sending = first.state == "sending"
            if uploaded and (was_sending or uploaded[:2] != (first.id, attempt)):
                return _AT_ONCE
            if not was_sending:
                if chat.removed_at is not None or now >= deadline:
                    code = "stale" if chat.removed_at is None else "link_removed"
                    await record_failed(db, first.id, code, now=now, tell=tell)
                    return _AT_ONCE
                if not uploaded:
                    if first.next_attempt_at is not None and first.next_attempt_at > now:
                        return first.next_attempt_at - now
                    if attempt >= SEND_ATTEMPTS_PER_PART:  # The controller stopped during the last upload.
                        await record_failed(db, first.id, "attempts_used_up", now=now, tell=tell)
                        return _AT_ONCE
                    attempt += 1
                    await db.execute(update(part).where(part.id == first.id).values(attempts=attempt))
                if uploaded or not to_send.image:
                    await move(db, part, first.id, from_="waiting", to="sending", now=now)
                if uploaded:
                    to_send.image.external_file_id = uploaded[2]
        return chat, to_send, was_sending, attempt, deadline

    async def _store(
        self, answer: Sent | Retry | Refused, to_send: OutboundPart, attempt: int, deadline: datetime, *,
        preparing: bool = False, tell: bool = True,
    ) -> None:
        part = ConversationPart
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()
            if preparing and not await db.scalar(select(part.id).where(
                    part.id == to_send.part_id, part.state == "waiting", part.attempts == attempt)):
                return
            if isinstance(answer, Sent):
                await record_sent(db, to_send.part_id, answer, now=now)
            elif isinstance(answer, Refused):
                await record_failed(db, to_send.part_id, answer.code, now=now, tell=tell)
            elif attempt >= SEND_ATTEMPTS_PER_PART:
                await record_failed(db, to_send.part_id, "attempts_used_up", now=now, tell=tell)
            elif preparing or await move(db, part, to_send.part_id, from_="sending", to="waiting", now=now):
                # The longer time counts. In this order, a time that is no number does not.
                wait = max(SEND_RETRY_DELAYS[attempt - 1].total_seconds(), answer.after_seconds or 0)
                wait = min((deadline - now).total_seconds(), wait)
                await db.execute(update(part).where(part.id == to_send.part_id).values(
                    next_attempt_at=now + timedelta(seconds=wait)))
        if isinstance(answer, Sent):
            signals.wake_signs(to_send.message_id)
