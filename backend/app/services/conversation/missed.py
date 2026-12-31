"""After a gap in the Slack connection, tell the owner which messages did not arrive (v4.8, #3558).

Nothing is delivered late. Of Slack's history only the ids and times come here: the text never leaves the client.
"""
import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationLink
from app.services.conversation import intake, limits
from app.services.conversation.authority import resolve_link
from app.services.conversation.channels import Refused, Retry
from app.services.conversation.tasks import to_the_end

logger = logging.getLogger(__name__)
_pause = asyncio.sleep


class _Skip(Exception):
    """This chat is not searched now."""


class _Stop(Exception):
    """Slack asks for a long wait, so no other chat is searched now."""


class MissedSearch:
    """One search at a time, over one chat at a time. After a restart, the first connection is a gap."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], channel, *, clock: Callable[[], datetime]) -> None:
        self._sessions, self._channel, self._clock = sessions, channel, clock
        # The starts of connections: the last one that was seen, the one to search next, and the newest one after it.
        self._seen = self._next = self._later = None
        self._not_before = datetime.min  # Slack limits each method of the app, so all chats share this

    async def run(self) -> None:
        while True:
            try:
                await self.step()
            except Exception as error:
                logger.error("Missed Slack messages were not looked for (%s)", type(error).__name__)
            await _pause(limits.MISSED_LOOK_INTERVAL.total_seconds())

    async def step(self) -> None:
        """Note a new connection, and search when one is old enough. A newer one never moves a search that waits."""
        since = self._channel.socket.connected_since
        if since is not None and since != self._seen:
            self._seen = since
            if self._next is None:
                self._next = since
            else:
                self._later = since
        if self._next is None or self._clock() < self._next + limits.MISSED_SEARCH_AFTER:
            return
        await self._search(self._next)
        self._next, self._later = self._later, None

    async def _search(self, recovery: datetime) -> None:
        # Fixed by the time of the connection. A later message arrives by itself.
        oldest, latest = recovery - limits.MISSED_LOOK_BACK, recovery + limits.CLOCK_AHEAD_ACCEPTED
        table = ConversationLink
        async with self._sessions() as db:
            link_ids = (await db.scalars(select(table.id).where(
                table.channel == "slack", table.removed_at.is_(None)).order_by(table.id))).all()
        missed = skipped = 0
        for done, link_id in enumerate(link_ids):
            try:
                found, partial, stopped = await self._read_chat(link_id, oldest, latest)
                missed += await self._record(link_id, found, partial, oldest)
                if stopped:
                    raise stopped
            except _Skip:
                skipped += 1
            except _Stop:
                skipped += len(link_ids) - done
                break
            except Exception as error:  # one chat must not end the search of the others
                logger.warning("A Slack chat was not searched (%s)", type(error).__name__)
                skipped += 1
        if missed or skipped:
            logger.info("Slack: %d messages did not arrive. %d chats were not searched in full.", missed, skipped)

    async def _record(self, link_id: int, found: list[tuple[str, datetime]], partial: bool, oldest: datetime) -> int:
        """Store in small groups, then tell in one notice. After a stop, the next search tells what is stored."""

        async def transaction(work, *values, **more):
            async with self._sessions() as db:
                return await work(db, link_id, *values, proved=self._channel.is_proved, now=self._clock(), **more)

        if found:
            async with self._sessions() as db:
                found = await intake.unstored(db, link_id, found)
        for start in range(0, len(found), limits.MISSED_GROUP):
            group = found[start:start + limits.MISSED_GROUP]  # oldest first
            if not await to_the_end(transaction(intake.store_missed, group, partial=partial)):
                return 0
            await _pause(limits.MISSED_GROUP_PAUSE.total_seconds())
        return await to_the_end(transaction(intake.tell_missed, partial=partial, oldest=oldest))

    async def _read_chat(self, link_id: int, oldest: datetime, latest: datetime) -> tuple[list, bool, Exception | None]:
        """The id and time of each message of the owner in the window, whether some stay unread, and why it ended."""
        found: dict[str, datetime] = {}
        threads: list[str] = []
        tries = [0]
        cursor = ""

        async def page(**more) -> str:
            link, listed, following = await self._read(link_id, tries, oldest=oldest, latest=latest, **more)
            senders = {link.sender_key, link.sender_alt_key} - {None}
            found.update({message.ts: message.sent_at for message in listed
                          if message.sender in senders and oldest <= message.sent_at <= latest})
            if "thread" not in more:
                threads.extend(message.ts for message in listed if message.has_replies)
            return following

        unread, stopped = False, None
        try:
            for _ in range(limits.MISSED_HISTORY_PAGES):
                if not (cursor := await page(cursor=cursor)):
                    break
            unread = bool(cursor) or len(threads) > limits.MISSED_THREADS
            for thread in threads[:limits.MISSED_THREADS]:  # one page of each
                unread = bool(await page(thread=thread)) or unread
        except (_Skip, _Stop) as error:  # what was found until now is still told
            unread, stopped = True, error
        return sorted(found.items(), key=lambda entry: entry[1]), unread, stopped

    async def _read(self, link_id: int, tries: list[int], **window) -> tuple:
        """One page. Before each try, the link must still be its owner's and the account proved."""
        while True:
            if (wait := (self._not_before - self._clock()).total_seconds()) > 0:
                await _pause(wait)
            async with self._sessions() as db:
                if isinstance(await resolve_link(db, link_id, now=self._clock()), str):
                    raise _Skip
                link = await db.get_one(ConversationLink, link_id)
            self._not_before = self._clock() + limits.MISSED_READ_PAUSE
            answer = await self._channel.history(link, **window)
            if isinstance(answer, Refused):
                raise _Skip
            if not isinstance(answer, Retry):
                return link, *answer
            seconds = answer.after_seconds or 0
            if seconds > limits.MISSED_LONGEST_WAIT.total_seconds():
                self._not_before = self._clock() + timedelta(seconds=seconds)
                raise _Stop
            tries[0] += 1
            if tries[0] >= limits.MISSED_TRIES:
                raise _Skip
            delay = limits.SEND_RETRY_DELAYS[tries[0] - 1].total_seconds()
            self._not_before = self._clock() + timedelta(seconds=max(seconds, delay))
