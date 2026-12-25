"""Bring the owner's waiting messages into the Supervisor's terminal, one at a time (v4.7, #2750, #3045).

These are the delivery rules of the v4.7 conversation plan. Nothing starts the worker before #2751.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TypeVar
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationMessage, SupervisorSession
from app.services.conversation.authority import resolve_link
from app.services.conversation.header import render
from app.services.conversation.limits import WORKER_TICK
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.states import end_delivery, move
from app.services.conversation.store import next_waiting
from app.services.supervisor_sessions.chat_delivery import DeliveryProgress, DeliveryResult, stopped
from app.services.supervisor_sessions.chat_screen import CHAT_HARNESSES
from app.services.supervisor_sessions.pane_hub import PaneHub, get_pane_hub

_Result = TypeVar("_Result")
logger = logging.getLogger(__name__)

# Only a session that was started with these chat rules gets chat. The charter (CV-D1) will own this number.
CHAT_REVISION = 1
_NOT_TOLD = {"link_removed", "user_removed"}  # The chat is gone.
# These reasons of a delivery have their own notice. ``not_now`` has none: the next look finds out what changed.
_WAITS = {"unsent_text", "typing", "narrow_terminal", "no_bracketed_paste", "not_now"}


@dataclass(frozen=True)
class _Next:
    """What must happen to a message now. ``delivering`` has the session, every other state has a reason."""
    message: ConversationMessage
    state: str  # waiting, failed, expired, delivering
    reason: str | None = None
    session: SupervisorSession | None = None


def _pane(session: SupervisorSession) -> tuple:
    return session.id, session.pane_id, session.pane_pid, session.pane_proc_start, session.boot_id


async def _judge(db: AsyncSession, message: ConversationMessage, now: datetime) -> _Next:
    if message.expires_at <= now:
        return _Next(message, "expired", "expired")
    target = await resolve_link(db, message.link_id, now=now)
    if isinstance(target, str):
        return _Next(message, "failed", target)
    if target.situation == "outside":
        return _Next(message, "failed", "outside")
    if target.situation != "running":
        return _Next(message, "waiting", "ended" if target.situation == "ended" else "other_wait")
    if target.session.provider not in CHAT_HARNESSES:
        return _Next(message, "failed", "harness_unsupported")
    if target.session.chat_revision != CHAT_REVISION:
        return _Next(message, "failed", "start_fresh")
    return _Next(message, "delivering", session=target.session)


async def _first(db: AsyncSession, actor_id: int, now: datetime) -> _Next | None:
    """The message that is next: any that expired, then the first in line."""
    table = ConversationMessage
    message = await db.scalar(select(table).where(
        table.actor_id == actor_id, table.direction == "in", table.state == "waiting", table.expires_at <= now,
    ).order_by(table.id).limit(1)) or await next_waiting(db, actor_id)
    return message and await _judge(db, message, now)


async def _tell(
    db: AsyncSession, message: ConversationMessage, reason: str, now: datetime, detail: str | None = None,
) -> None:
    if await resolve_link(db, message.link_id, now=now) not in _NOT_TOLD:
        await notify(db, message, reason, now=now, detail=detail)


async def _tell_nothing(*_) -> None:
    """The change is stored without its notice."""


async def _to_the_end(work: Awaitable[_Result]) -> _Result:
    """Wait for the work also when this task is cancelled meanwhile, and then pass the cancellation on."""
    task, cancelled = asyncio.ensure_future(work), None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as again:
            cancelled = again
    if cancelled:
        if not task.cancelled():
            task.exception()  # looked at, or asyncio logs it, and it can quote the text
        raise cancelled
    return task.result()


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
                    async with self._sessions() as db:
                        left = await next_waiting(db, actor_id)
                    if left is None and not woken.is_set():
                        return
                except Exception as error:
                    logger.error("Chat messages of Supervisor %s wait (%s)", actor_id, type(error).__name__)
                with suppress(TimeoutError):
                    async with asyncio.timeout(WORKER_TICK.total_seconds()):
                        await woken.wait()
        finally:
            del self._woken[actor_id]

    async def tick(self, actor_id: int) -> None:
        """Bring the actor's messages on, until one must wait or none is left."""
        ended = True
        while ended:
            async with self._sessions() as db:
                found = await _first(db, actor_id, self._clock())
            if found is None or found.state == "waiting" and found.reason in found.message.notified_reasons:
                return
            if found.state == "delivering":
                ended = await self._deliver(found.message, found.session)
            else:
                ended = await self._with_notice(found.message.id, partial(self._settle, found.message))

    async def _with_notice(self, message_id: int, change: Callable[..., Awaitable[bool]]) -> bool:
        """Store a change and its notice together. When that fails, store the change alone: it matters more."""
        try:
            return await change(tell=_tell)
        except Exception as error:
            logger.warning("Chat message %s: not stored with its notice (%s)", message_id, type(error).__name__)
        return await change(tell=_tell_nothing)

    async def _settle(self, message: ConversationMessage, *, tell: Callable[..., Awaitable[None]]) -> bool:
        """End the message without the terminal, or say why it waits. False when it waits."""
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            found = await _first(db, message.actor_id, now)
            if found is None or found.message.id != message.id or found.state == "delivering":
                return True  # It changed since the first look.
            if found.state != "waiting":
                await move(db, ConversationMessage, found.message.id, from_="waiting", to=found.state,
                           reason=found.reason, now=now)
            await tell(db, found.message, found.reason, now)
            return found.state != "waiting"

    async def _deliver(self, message: ConversationMessage, session: SupervisorSession) -> bool:
        """False when the message still waits, or when its end could not be stored."""
        progress, result = DeliveryProgress(), DeliveryResult("wait", "not_now")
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
                    reserve=lambda: _to_the_end(self._reserve(message, session)),
                    recheck=partial(self._recheck, message, session))
        except Exception as error:
            # Only the type. The error of a database can quote the text.
            logger.error("Chat message %s: its delivery failed (%s)", message.id, type(error).__name__)
            result = stopped(progress, "error")
        finally:
            ended = await _to_the_end(self._end(message, session, progress, result))
        return ended

    async def _reserve(self, message: ConversationMessage, session: SupervisorSession) -> str | None:
        """Take the message into delivery and make its text, in one transaction. None when anything has changed."""
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            found = await _first(db, message.actor_id, now)
            if (found is None or found.message.id != message.id or found.state != "delivering"
                    or _pane(found.session) != _pane(session)):
                return None
            await move(db, ConversationMessage, message.id, from_="waiting", to="delivering", now=now)
            return render(found.message, note=None, now=now)

    async def _recheck(self, message: ConversationMessage, session: SupervisorSession) -> str | None:
        """``not_now`` when the message may not go on. It only reads. The hub checks the writer reservation."""
        async with self._sessions() as db:
            row = await db.get_one(ConversationMessage, message.id)
            if row.state != "delivering" or row.cancel_requested_at is not None:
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
            return await self._with_notice(message.id, end)
        except Exception as error:
            logger.error("Chat message %s: its end was not stored (%s)", message.id, type(error).__name__)
            return False
        finally:
            del self.running[message.id]
