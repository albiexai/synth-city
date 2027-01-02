"""Bring the owner's waiting messages into the Supervisor's terminal, one at a time (v4.7, #2750, #3045, #2751, #3401).

These are the delivery rules of the v4.7 conversation plan. ``conversation_lifespan`` starts and stops the worker.
"""
import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TypeVar
from uuid import uuid4

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationMessage, SupervisorSession, SupervisorWriterReservation,
)
from app.services import factory_audit_service as audit
from app.services import maintainer_messages
from app.services.conversation import channels, claims, images, retention, signals
from app.services.conversation.authority import resolve_link
from app.services.conversation.channels import ChannelAdapter
from app.services.conversation.confirmations import evaluate
from app.services.conversation.header import Attached, confirmed, not_confirmed, render
from app.services.conversation.limits import (
    ABANDONED_SWEEP_INTERVAL, CONNECTED_BEFORE, DELIVERY_CLEAN_UP, WORKER_TICK,
)
from app.services.conversation.loader import ImageLoader
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.prompt_watch import PromptWatch
from app.services.conversation.request_line import RequestLines
from app.services.conversation.seen_sign import SeenSigns
from app.services.conversation.sender import ConversationSender
from app.services.conversation.states import end_delivery, move
from app.services.conversation.store import next_waiting
from app.services.conversation.tasks import stop_if_cancelled, to_the_end
from app.services.supervisor_sessions import writer
from app.services.supervisor_sessions.charter import CHAT_REVISION
from app.services.supervisor_sessions.chat_delivery import DeliveryProgress, DeliveryResult, stopped
from app.services.supervisor_sessions.chat_screen import CHAT_HARNESSES
from app.services.supervisor_sessions.pane_hub import PaneHub, get_pane_hub

_Result = TypeVar("_Result")
logger = logging.getLogger(__name__)
_pause = asyncio.sleep
# At a shutdown a delivery cleans up its terminal first. Then it stores its end.
_STOP_LIMIT = 2 * DELIVERY_CLEAN_UP

_NOT_TOLD = {"link_removed", "user_removed"}  # The chat is gone.
# These reasons of a delivery have their own notice. ``not_now`` has none: the next look finds out what changed.
_WAITS = {"unsent_text", "typing", "narrow_terminal", "no_bracketed_paste", "not_now"}
_LOADING = "images_loading"  # The owner is not told: the loader ends this wait, or the expiry does.
_NOT_CONNECTED = "not_connected"  # A wait without a notice, too. It ends with the next connection, or the expiry.


@dataclass(frozen=True)
class _Next:
    """What must happen to a message now. ``delivering`` has the session, every other state has a reason."""
    message: ConversationMessage
    state: str  # waiting, failed, expired, delivering
    reason: str | None = None
    session: SupervisorSession | None = None


def _pane(session: SupervisorSession) -> tuple:
    return session.id, session.pane_id, session.pane_pid, session.pane_proc_start, session.boot_id


async def _images(db: AsyncSession, message_id: int) -> Sequence[Row]:
    """The images of a message in order, with all that tells one file from another."""
    image = ConversationImage
    return (await db.execute(select(
        image.id, image.state, image.file_name, image.mime_type, image.size_bytes, image.sha256,
    ).where(image.message_id == message_id).order_by(image.position))).all()


async def _judge(db: AsyncSession, message: ConversationMessage, now: datetime) -> _Next:
    if message.expires_at <= now:
        return _Next(message, "expired", "expired")
    target = await resolve_link(db, message.link_id, now=now)
    if isinstance(target, str):
        return _Next(message, "failed", target)
    if target.situation == "outside":
        return _Next(message, "failed", "outside")
    if message.state == "waiting":  # A gap does not stop a delivery that has begun.
        since = channels.connected_since(message.channel)
        if since is None:
            return _Next(message, "waiting", _NOT_CONNECTED)
        # The owner can have changed it in a gap. The factory's time of receipt also holds when the clocks differ.
        if message.created_at < since or message.sent_at < since + CONNECTED_BEFORE:
            return _Next(message, "failed", _NOT_CONNECTED)
    if target.situation != "running":
        return _Next(message, "waiting", "ended" if target.situation == "ended" else "other_wait")
    if target.session.provider not in CHAT_HARNESSES:
        return _Next(message, "failed", "harness_unsupported")
    if target.session.chat_revision != CHAT_REVISION:  # Its conversation started without the chat rules of the charter.
        return _Next(message, "failed", "start_fresh")
    if any(image.state != "ready" for image in await _images(db, message.id)):
        return _Next(message, "waiting", _LOADING)
    return _Next(message, "delivering", session=target.session)


async def _first(db: AsyncSession, actor_id: int, now: datetime) -> _Next | None:
    """The message that is next: any that expired, then the first in line."""
    table = ConversationMessage
    message = await db.scalar(select(table).where(
        table.actor_id == actor_id, table.direction == "in", table.state == "waiting", table.expires_at <= now,
    ).order_by(table.id).limit(1)) or await next_waiting(db, actor_id)
    return message and await _judge(db, message, now)


async def _actors_with_waiting(db: AsyncSession) -> list[int]:
    table = ConversationMessage
    return list(await db.scalars(select(table.actor_id).where(
        table.direction == "in", table.state == "waiting").distinct()))


async def _tell(
    db: AsyncSession, message: ConversationMessage, reason: str, now: datetime, detail: str | None = None,
) -> None:
    if await resolve_link(db, message.link_id, now=now) not in _NOT_TOLD:
        await notify(db, message, reason, now=now, detail=detail)


async def _tell_nothing(*_) -> None:
    """The change is stored without its notice."""


class ConversationWorker:
    """One task for each Supervisor with waiting messages. ``sessions`` keep objects on commit."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *,
        hub: Callable[[SupervisorSession], PaneHub] = get_pane_hub,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC).replace(tzinfo=None),
    ) -> None:
        self._sessions, self._hub, self._clock = sessions, hub, clock
        # Message id to the reference of its writer reservation, from before ``reserve`` until its end is stored.
        self.running: dict[int, str] = {}
        self._woken: dict[int, asyncio.Event] = {}  # one for each actor that has a task
        self._tasks: set[asyncio.Task] = set()
        self._deleted_at: datetime | None = None  # the last run of the clean-up

    def wake(self, actor_id: int) -> None:
        if actor_id in self._woken:
            self._woken[actor_id].set()
            return
        self._woken[actor_id] = asyncio.Event()
        task = asyncio.create_task(self._serve(actor_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, actor_id: int) -> None:
        """Until nothing waits. Nothing may come between the last look and the end of the entry."""
        woken = self._woken[actor_id]
        try:
            while True:
                woken.clear()
                try:
                    await self.tick(actor_id)
                    left = await to_the_end(self._read(next_waiting, actor_id))
                    if left is None and not woken.is_set():
                        return
                except Exception as error:
                    logger.error("Chat messages of Supervisor %s wait (%s)", actor_id, type(error).__name__)
                    stop_if_cancelled()
                with suppress(TimeoutError):
                    async with asyncio.timeout(WORKER_TICK.total_seconds()):
                        await woken.wait()
        finally:
            del self._woken[actor_id]

    async def tick(self, actor_id: int) -> None:
        """Bring the actor's messages on, until one must wait or none is left."""
        ended = True
        while ended:
            stop_if_cancelled()
            found = await to_the_end(self._read(_first, actor_id, self._clock()))
            if found is None or found.state == "waiting" and found.reason in (
                    _LOADING, _NOT_CONNECTED, *found.message.notified_reasons):
                return
            lost = False
            if found.state == "delivering":
                try:
                    checked = await self._check_images(found.message.id)
                except images.ImageStorageFailed:
                    return  # The log has the reason. It says nothing about the files, so the next look tries again.
                except images.ImageUnavailable:
                    lost = True
                else:
                    ended = await self._deliver(found.message, found.session, checked)
                    continue
            ended = await to_the_end(self._with_notice(
                found.message.id, partial(self._settle, found.message, lost=lost)))

    async def _read(self, look: Callable[..., Awaitable[_Result]], *args) -> _Result:
        async with self._sessions() as db:
            return await look(db, *args)

    async def _check_images(self, message_id: int) -> tuple[Sequence[Row], list[Attached]]:
        """Read every file once more, with no session and no lock. The rows, and what the Supervisor gets.

        ``ImageUnavailable`` when one is missing or is not the file that was stored.
        """
        found = await to_the_end(self._read(_images, message_id))
        if not found:
            return found, []
        # The address of the database whose rows are read, and not a setting.
        folder = await asyncio.to_thread(images.image_folder, self._sessions.kw["bind"].url)
        if folder is None:
            raise images.ImageUnavailable
        for image in found:
            (await images.open_image(folder, image)).close()
        return found, [Attached(str(folder.path / image.file_name), image.size_bytes,
                                image.mime_type.startswith("image/")) for image in found]

    async def _with_notice(self, message_id: int, change: Callable[..., Awaitable[bool]]) -> bool:
        """Store a change and its notice together. When that fails, store the change alone: it matters more."""
        try:
            return await change(tell=_tell)
        except Exception as error:
            logger.warning("Chat message %s: not stored with its notice (%s)", message_id, type(error).__name__)
        return await change(tell=_tell_nothing)

    async def _settle(
        self, message: ConversationMessage, *, lost: bool, tell: Callable[..., Awaitable[None]],
    ) -> bool:
        """End the message without the terminal, or say why it waits. False when it waits.

        ``lost``: one of its files is missing or damaged. Any other reason that it has by now comes first.
        """
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            found = await _first(db, message.actor_id, now)
            if found is not None and lost and found.message.id == message.id and found.state == "delivering":
                found = _Next(found.message, "failed", "file_not_loaded")
            if (found is None or found.message.id != message.id or found.state == "delivering"
                    or found.state == "waiting" and found.reason in (_LOADING, _NOT_CONNECTED)):
                return True  # It changed since the first look.
            if found.state != "waiting":
                await move(db, ConversationMessage, found.message.id, from_="waiting", to=found.state,
                           reason=found.reason, now=now)
            await tell(db, found.message, found.reason, now)
            return found.state != "waiting"

    async def _deliver(
        self, message: ConversationMessage, session: SupervisorSession,
        checked: tuple[Sequence[Row], list[Attached]],
    ) -> bool:
        """False when the message still waits, or when its end could not be stored."""
        progress, result = DeliveryProgress(), DeliveryResult("wait", "not_now")
        named: list[int] = []  # the confirmation request that the text calls confirmed
        self.running[message.id] = holder_ref = f"chat-{uuid4().hex}"
        try:
            try:
                hub = self._hub(session)
            except OSError:  # also PaneGone
                result = stopped(progress, "no_hub")
            else:
                result = await hub.deliver_chat(
                    provider=session.provider, holder_ref=holder_ref, progress=progress,
                    # A statement that is stopped in the middle keeps SQLite's write lock, and the end needs it.
                    reserve=lambda: to_the_end(self._reserve(message, session, named, *checked)),
                    recheck=lambda: to_the_end(self._recheck(message, session, named)))
        except Exception as error:
            # Only the type. The error of a database can quote the text.
            logger.error("Chat message %s: its delivery failed (%s)", message.id, type(error).__name__)
            result = stopped(progress, "error")
        finally:
            ended = await to_the_end(self._end(message, session, progress, result))
        return ended

    async def _reserve(
        self, message: ConversationMessage, session: SupervisorSession, named: list[int],
        rows: Sequence[Row], files: list[Attached],
    ) -> str | None:
        """Take the message into delivery and make its text, in one transaction. None when anything has changed.

        A "yes" that counts reserves its request here too, so the text always fits what is stored.
        """
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            found = await _first(db, message.actor_id, now)
            if (found is None or found.message.id != message.id or found.state != "delivering"
                    or _pane(found.session) != _pane(session)
                    or await _images(db, message.id) != rows):  # not the files that were checked
                return None
            answer, note = await evaluate(db, found.message, now=now), None
            if isinstance(answer, str):
                note = not_confirmed(answer)
            elif answer is not None:
                if not await move(db, ConversationConfirmation, answer.id, from_="open", to="reserved", now=now):
                    return None
                answer.answer_message_id = message.id
                request = await db.get_one(ConversationMessage, answer.message_id)
                named.append(answer.id)
                note = confirmed(request.reference, answer)
            await move(db, ConversationMessage, message.id, from_="waiting", to="delivering", now=now)
            return render(found.message, note=note, files=files, now=now)

    async def _recheck(
        self, message: ConversationMessage, session: SupervisorSession, named: list[int],
    ) -> str | None:
        """``not_now`` when the message may not go on. It only reads. The hub checks the writer reservation."""
        async with self._sessions() as db:
            row = await db.get_one(ConversationMessage, message.id)
            if row.state != "delivering" or row.cancel_requested_at is not None:
                return "not_now"
            for number in named:
                request = await db.get_one(ConversationConfirmation, number)
                if request.state != "reserved" or request.answer_message_id != message.id:
                    return "not_now"
            found = await _judge(db, row, self._clock())
        return None if found.state == "delivering" and _pane(found.session) == _pane(session) else "not_now"

    async def _end(
        self, message: ConversationMessage, session: SupervisorSession, progress: DeliveryProgress,
        result: DeliveryResult,
    ) -> bool:
        """Store how the delivery ended, by what was possibly pasted. After a cancellation the result is not known."""
        waits = "prompt" if result.reason.startswith("prompt_") else (
            result.reason if result.reason in _WAITS else "other_wait")

        async def end(*, tell: Callable[..., Awaitable[None]]) -> bool:
            async with self._sessions.begin() as db:
                await lock_transaction(db)
                now = self._clock()
                if progress.reserved:  # Also after a failed ``reserve``. The row can still wait then, and stays so.
                    await end_delivery(db, message.id, delivered=result.outcome == "delivered",
                                       paste_started=progress.paste_started, now=now)
                row = await db.get_one(ConversationMessage, message.id)
                if row.state == "delivered":
                    row.delivered_session_id = session.id
                elif row.state != "waiting":
                    left = result.reason == "text_left_in_line"
                    await tell(db, row, result.reason if left else row.state_reason or row.state, now)
                elif waits != "not_now":
                    await tell(db, row, waits, now, result.detail)
                return row.state != "waiting"

        try:
            if not progress.reserved and waits in {"not_now", *message.notified_reasons}:
                return False  # Nothing to store, and nothing new to tell.
            stored = await self._with_notice(message.id, end)
            if stored and result.outcome == "delivered":
                signals.wake_signs(message.id)
            return stored
        except Exception as error:
            logger.error("Chat message %s: its end was not stored (%s)", message.id, type(error).__name__)
            return False
        finally:
            del self.running[message.id]

    async def run(self) -> None:
        """Look every 15 seconds, also when no message waits: for abandoned deliveries, and for a wake that was lost.

        The first round, and then one round each hour, also deletes what is older than 30 days, and unneeded images.
        """
        while True:
            await self._delete_old()
            try:
                for actor_id in await to_the_end(self._read(_actors_with_waiting)):
                    if actor_id not in self._woken:
                        self.wake(actor_id)
            except Exception as error:
                logger.error("The chat worker could not look for messages (%s)", type(error).__name__)
                stop_if_cancelled()
            await _pause(ABANDONED_SWEEP_INTERVAL.total_seconds())
            try:
                await to_the_end(self.sweep())
            except Exception as error:
                logger.error("The chat worker could not sweep (%s)", type(error).__name__)

    async def _delete_old(self) -> None:
        now = self._clock()
        if self._deleted_at is not None and now - self._deleted_at < retention.INTERVAL:
            return
        first, self._deleted_at = self._deleted_at is None, now  # also after a failure: the next try is one hour later
        for what, delete in (("chat messages", partial(retention.delete_old, self._sessions, now=now)),
                             ("maintainer messages", partial(maintainer_messages.delete_old, self._sessions, now=now)),
                             ("chat images", partial(self._delete_images, now, first))):
            try:
                await delete()
            except Exception as error:
                logger.error("Old %s were not deleted (%s)", what, type(error).__name__)
                stop_if_cancelled()

    async def _delete_images(self, now: datetime, first: bool) -> None:
        # The address of the database whose rows decide, and not a setting.
        folder = await asyncio.to_thread(images.image_folder, self._sessions.kw["bind"].url)
        if folder is not None:
            await images.delete_unneeded(folder, self._sessions, now=now)
        elif first:
            logger.warning("Chat takes text only: the address of the database does not name a fixed place for images")

    async def recover(self) -> None:
        """After a start, every delivery is abandoned. Nobody knows how far it came, so it is not sent again.

        Then every confirmation request that was not claimed ends, also when the deliveries could not be ended.
        """
        try:
            await self._end_abandoned(datetime.max)
        finally:
            await claims.end_old_requests(self._sessions, clock=self._clock)

    async def sweep(self) -> None:
        await self._end_abandoned(self._clock() - ABANDONED_SWEEP_INTERVAL)
        if claims.old_requests_left():
            await claims.end_old_requests(self._sessions, clock=self._clock)
        await claims.expire_unclaimed(self._sessions, clock=self._clock)

    async def _end_abandoned(self, before: datetime) -> None:
        """End what is older and not in ``running``. One that fails does not stop the others."""
        message, held = ConversationMessage, SupervisorWriterReservation
        async with self._sessions() as db:
            message_ids = (await db.scalars(select(message.id).where(
                message.state == "delivering", message.state_changed_at < before).order_by(message.id))).all()
            reservations = (await db.execute(select(held.id, held.supervisor_session_id, held.holder_ref).where(
                held.holder_kind == "chat", held.released_at.is_(None), held.acquired_at < before))).all()
        for message_id in message_ids:
            try:
                await self._with_notice(message_id, partial(self._abandon, message_id))
            except Exception as error:
                logger.error("Chat message %s: its end was not stored (%s)", message_id, type(error).__name__)
        for number, session_id, holder_ref in reservations:
            try:
                await self._release(session_id, holder_ref)
            except Exception as error:
                logger.error("Chat reservation %s was not released (%s)", number, type(error).__name__)

    async def _abandon(self, message_id: int, *, tell: Callable[..., Awaitable[None]]) -> bool:
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            row = await db.get_one(ConversationMessage, message_id)
            # Under the lock: the message can have ended since the look, and even be in a new delivery.
            if row.state != "delivering" or message_id in self.running:
                return False
            now = self._clock()
            await end_delivery(db, message_id, delivered=False, paste_started=True, now=now)
            await tell(db, row, "may_not_have_arrived", now)
            return True

    async def _release(self, session_id: int, holder_ref: str) -> None:
        async with self._sessions() as db:
            await lock_transaction(db)
            if holder_ref not in self.running.values():
                await writer.release_ref(db, session_id, holder_ref=holder_ref, reason="timeout", now=self._clock(),
                                         actor=audit.derive_actor(actor_kind="system"))

    async def stop(self, run: asyncio.Task) -> None:
        """Stop ``run`` and the deliveries, which clean up and store their ends. ``recover`` ends what is left."""
        await _cancel({run, *self._tasks})
        for message_id in self.running:
            logger.warning("Chat message %s: its end is left to the next start", message_id)


async def _cancel(tasks: Collection[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks, timeout=_STOP_LIMIT.total_seconds())


@asynccontextmanager
async def conversation_lifespan(
    session_factory: async_sessionmaker[AsyncSession], adapters: Mapping[str, ChannelAdapter],
) -> AsyncIterator[None]:
    """Recover, then start the sweep and the work in both directions. The caller starts the channels after that."""
    worker, sender = ConversationWorker(session_factory), ConversationSender(session_factory, adapters)
    loader, signs = ImageLoader(session_factory, adapters), SeenSigns(session_factory, adapters)
    for recover in (worker.recover, sender.recover):
        try:
            await recover()
        except Exception as error:  # Chat must not stop the controller. The sweep and the sender look again.
            logger.error("Chat was not recovered after the start (%s)", type(error).__name__)
    signals.register(worker=worker.wake, sender=sender.wake, loader=loader.wake, signs=signs.wake)
    working, sending = asyncio.create_task(worker.run()), asyncio.create_task(sender.run())
    loading, showing = asyncio.create_task(loader.run()), asyncio.create_task(signs.run())
    watching = asyncio.create_task(PromptWatch(session_factory).run())
    updating = asyncio.create_task(RequestLines(session_factory, adapters).run())
    try:
        yield
    finally:
        signals.unregister()
        await worker.stop(working)
        await _cancel({sending, loading, showing, watching, updating})
