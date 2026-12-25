"""Decide about the owner's waiting messages, one at a time (v4.7, #2750).

These are the delivery rules of the v4.7 conversation plan. Here a message that can be delivered still waits: the way
into the terminal comes with #3045. Nothing starts the worker before #2751.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationMessage
from app.services.conversation.authority import resolve_link
from app.services.conversation.limits import WORKER_TICK
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.states import move
from app.services.conversation.store import next_waiting
from app.services.supervisor_sessions.chat_screen import CHAT_HARNESSES

logger = logging.getLogger(__name__)

# Only a session that was started with these chat rules gets chat. The charter (CV-D1) will own this number.
CHAT_REVISION = 1
_NOT_TOLD = {"link_removed", "user_removed"}  # The chat is gone.


@dataclass(frozen=True)
class _Next:
    """What must happen to a message now. Every state except ``delivering`` has a reason."""
    message: ConversationMessage
    state: str  # waiting, failed, expired, delivering
    reason: str | None = None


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
    return _Next(message, "delivering")


async def _first(db: AsyncSession, actor_id: int, now: datetime) -> _Next | None:
    """The message that is next: any that expired, then the first in line."""
    table = ConversationMessage
    message = await db.scalar(select(table).where(
        table.actor_id == actor_id, table.direction == "in", table.state == "waiting", table.expires_at <= now,
    ).order_by(table.id).limit(1)) or await next_waiting(db, actor_id)
    return message and await _judge(db, message, now)


async def _tell(db: AsyncSession, message: ConversationMessage, reason: str, now: datetime) -> None:
    if reason not in _NOT_TOLD:
        await notify(db, message, reason, now=now)


async def _tell_nothing(*_) -> None:
    """The change is stored without its notice."""


class ConversationWorker:
    """One task for each Supervisor with waiting messages. ``sessions`` keep objects on commit."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC).replace(tzinfo=None),
    ) -> None:
        self._sessions, self._clock = sessions, clock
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
            if found is None or found.state == "delivering":  # #3045 delivers it
                return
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
