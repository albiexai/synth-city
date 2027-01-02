"""Bring the line of a confirmation request in the chat to its stored state (#3538).

It is only a line. It works out from the stored rows what to show and writes nothing, so a failed change changes no
state. A pass over the last day's requests sees the change of every writer. What a message shows is in the memory of the
process. After a restart, a line that is not the first one is written once more. No transaction is open during a call.
"""
import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import limits
from app.services.conversation.channels import ChannelAdapter, NotShown, ShowsRequest
from app.services.conversation.store import RequestView, request_view
from app.services.conversation.tasks import stop_if_cancelled, to_the_end

logger = logging.getLogger(__name__)
_pause = asyncio.sleep
_CALL_LIMIT = timedelta(seconds=60)  # A channel has a shorter limit of its own. This one ends a call that hangs.


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RequestLines:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], adapters: Mapping[str, ChannelAdapter], *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._sessions, self._clock = sessions, clock
        self._adapters = {name: adapter for name, adapter in adapters.items() if isinstance(adapter, ShowsRequest)}
        self._shown: dict[int, str] = {}  # by part: the status that the message says, or that was given up
        self._tries: dict[tuple[int, str], int] = {}
        self._not_before = datetime.min  # the channel asked to wait

    async def run(self) -> None:
        while self._adapters:
            try:
                await self.refresh()
            except Exception as error:  # The next pass looks again.
                logger.warning("The lines of chat requests were not looked up (%s)", type(error).__name__)
                stop_if_cancelled()
            await _pause(limits.REQUEST_LINE_EVERY.total_seconds())

    async def refresh(self) -> None:
        """One pass: one call for each message that says something else than the stored rows."""
        for part_id, link, external_id, view in await to_the_end(self._look()):
            # A message is sent with the line of that moment. Without a change since, it is "open".
            if self._shown.get(part_id, "open") == view.status or self._clock() < self._not_before:
                continue
            problem = await self._ask(link, external_id, view)
            if problem is None:
                self._shown[part_id] = view.status
                continue
            if problem.code == "account_not_proved" and problem.again:
                continue  # Nothing was asked of the chat yet.
            logger.warning("Chat part %s: its line was not changed (%s)", part_id, problem.code)
            if problem.after_seconds:
                self._not_before = self._clock() + timedelta(seconds=problem.after_seconds)
            tries = self._tries.get((part_id, view.status), 0) + 1
            self._tries[part_id, view.status] = tries
            if not problem.again or tries >= limits.REQUEST_LINE_TRIES:
                self._shown[part_id] = view.status

    async def _look(self) -> list[tuple[int, ConversationLink, str, RequestView]]:
        """The sent part of each request of the last day, on a link that is still there."""
        part, message, link, request = (
            ConversationPart, ConversationMessage, ConversationLink, ConversationConfirmation)
        async with self._sessions() as db:
            rows = (await db.execute(
                select(part.id, link, part.external_message_id, message)
                .join(message, message.id == part.message_id).join(link, link.id == message.link_id)
                .join(request, request.message_id == message.id)
                .where(part.start == part.end, part.state == "sent", part.external_message_id.is_not(None),
                       request.created_at >= self._clock() - limits.REQUEST_LINE_MAX_AGE,
                       link.removed_at.is_(None), link.channel.in_(self._adapters))
                .order_by(part.id))).all()
            return [(part_id, chat, external_id, await request_view(db, asked))
                    for part_id, chat, external_id, asked in rows]

    async def _ask(self, link: ConversationLink, external_id: str, view: RequestView) -> NotShown | None:
        try:
            async with asyncio.timeout(_CALL_LIMIT.total_seconds()):
                return await self._adapters[link.channel].show_request(link, external_id, view)
        except Exception as error:
            # Only the type. The error of a channel can quote an address or a token.
            stop_if_cancelled()
            return NotShown(type(error).__name__, again=True)
