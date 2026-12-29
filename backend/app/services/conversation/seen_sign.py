"""Show the owner that the Supervisor has a message: a sign on it until the first answer (v4.7, #3513).

It is only a sign. The worker and the sender give it a number after their commit and never wait for it. It works out
from the stored rows what to show and writes nothing. No transaction is open during a call to a channel.
"""
import asyncio
import logging
from collections.abc import Mapping
from datetime import timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.models.database import ConversationLink, ConversationMessage
from app.services.conversation.channels import ChannelAdapter, NotShown, ShowsSeen
from app.services.conversation.limits import SEEN_SIGN_LONGEST_WAIT, SEEN_SIGN_RETRY_DELAYS
from app.services.conversation.tasks import stop_if_cancelled, to_the_end

logger = logging.getLogger(__name__)
_pause = asyncio.sleep
_CALL_LIMIT = timedelta(seconds=60)  # A channel has a shorter limit of its own. This one ends a call that hangs.


class SeenSigns:
    """One task for each message whose sign changes, so the end of a sign never overtakes its start."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], adapters: Mapping[str, ChannelAdapter]) -> None:
        self._sessions = sessions
        self._adapters = {name: adapter for name, adapter in adapters.items() if isinstance(adapter, ShowsSeen)}
        self._to_look: asyncio.Queue[int] = asyncio.Queue()
        self._woken: dict[int, asyncio.Event] = {}  # one for each message that has a task
        self._off: set[tuple[str, str]] = set()  # the accounts whose app may not show it, until the next start

    def wake(self, message_id: int) -> None:
        """A message of the owner was delivered, or a part of a message to the owner was sent."""
        if self._adapters:
            self._to_look.put_nowait(message_id)

    async def run(self) -> None:
        """The signs stop with this call."""
        async with asyncio.TaskGroup() as signs:
            while True:
                number = await self._to_look.get()
                try:
                    message_id = await to_the_end(self._message_of(number))
                except Exception as error:
                    logger.warning("Chat message %s: its sign was not looked up (%s)", number, type(error).__name__)
                    stop_if_cancelled()
                    continue
                if message_id in self._woken:
                    self._woken[message_id].set()
                elif message_id is not None:
                    self._woken[message_id] = asyncio.Event()
                    signs.create_task(self._serve(message_id))

    async def _message_of(self, number: int) -> int | None:
        """The owner's message: this one, or the one to which this is the first answer that was sent."""
        message = ConversationMessage
        async with self._sessions() as db:
            asked = await db.scalar(select(message.in_reply_to_id).where(
                message.id == number, message.direction == "out"))
            if asked is None:
                return await db.scalar(select(message.id).where(message.id == number, message.direction == "in"))
            first = await db.scalar(select(func.min(message.id)).where(
                message.in_reply_to_id == asked, message.speaker == "supervisor", message.state == "sent"))
        return asked if first == number else None

    async def _look(self, message_id: int) -> tuple[ConversationLink, str, bool] | None:
        """The chat, the channel's id of the message, and whether it is answered. None when it can have no sign."""
        message, link, reply = ConversationMessage, ConversationLink, aliased(ConversationMessage)
        answered = exists().where(
            reply.in_reply_to_id == message.id, reply.speaker == "supervisor", reply.state == "sent").correlate(message)
        async with self._sessions() as db:
            row = (await db.execute(
                select(link, message.external_message_id, answered).join(link, link.id == message.link_id).where(
                    # Only a message that was delivered for certain has the session.
                    message.id == message_id, message.delivered_session_id.is_not(None),
                    message.external_message_id.is_not(None), link.removed_at.is_(None),
                    link.channel.in_(self._adapters)))).one_or_none()
            return None if row is None else tuple(row)

    async def _serve(self, message_id: int) -> None:
        """Its errors stay here. Nothing may come between the last look and the end of the entry."""
        try:
            await self._show(message_id, self._woken[message_id])
        except Exception as error:
            logger.warning("Chat message %s: its sign was given up (%s)", message_id, type(error).__name__)
            stop_if_cancelled()
        finally:
            del self._woken[message_id]

    async def _show(self, message_id: int, woken: asyncio.Event) -> None:
        """Bring the sign to what the stored rows say, with a few tries for each of the two changes."""
        ended = wanted = None  # "answered" or not: the change that is over, and the one that is tried
        tries = 0
        while True:
            woken.clear()
            found = await to_the_end(self._look(message_id))
            if found is None:
                return
            link, external_id, answered = found
            account = link.channel, link.account_key
            if account in self._off:
                return
            if answered == ended:
                if woken.is_set():
                    continue
                return
            tries, wanted = (tries + 1 if answered == wanted else 1), answered
            problem = await self._ask(link, external_id, on=not answered)
            if problem is None:
                ended = answered
                continue
            if problem.code == "missing_scope":
                if account not in self._off:
                    self._off.add(account)
                    logger.warning("Chat shows no sign on delivered messages until the next start (missing_scope)")
                return
            logger.warning("Chat message %s: its sign was not changed (%s)", message_id, problem.code)
            wait = timedelta(seconds=problem.after_seconds or 0)
            if not problem.again or tries > len(SEEN_SIGN_RETRY_DELAYS) or wait > SEEN_SIGN_LONGEST_WAIT:
                ended = answered
                continue
            await _pause(max(wait, SEEN_SIGN_RETRY_DELAYS[tries - 1]).total_seconds())

    async def _ask(self, link: ConversationLink, external_id: str, *, on: bool) -> NotShown | None:
        try:
            async with asyncio.timeout(_CALL_LIMIT.total_seconds()):
                return await self._adapters[link.channel].show_seen(link, external_id, on=on)
        except Exception as error:
            # Only the type. The error of a channel can quote an address or a token.
            stop_if_cancelled()
            return NotShown(type(error).__name__, again=True)
