"""Tell the owner that the Supervisor has their message and waits at a prompt in its terminal (#3566).

It only reads the terminal, and only while a delivered message has no answer. The text is fixed: nothing of the
question goes to the chat. The stored notices say what was told before, so a restart does not repeat it.
"""
import asyncio
import logging
import time as time_module
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.models.database import ConversationLink, ConversationMessage, SupervisorSession
from app.services.conversation import limits
from app.services.conversation.authority import DeliveryTarget, resolve_link
from app.services.conversation.notices import PERMISSION_NOTICE
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.conversation.tasks import stop_if_cancelled, to_the_end
from app.services.supervisor_sessions.chat_delivery import PromptLook
from app.services.supervisor_sessions.pane_hub import PaneHub, get_pane_hub

logger = logging.getLogger(__name__)
_pause = asyncio.sleep


class _Waiting(NamedTuple):
    session: SupervisorSession
    message_id: int  # the newest message that this session has and did not answer
    told_at: datetime | None  # the last notice for this message, or for a later one


@dataclass
class _Question:
    """What the looks at one terminal have shown. ``since`` and ``seen`` are times of the monotonic clock."""
    message_id: int
    told: bool  # The question that is open has its notice.
    since: float | None = None  # the first of the looks in a row that showed a prompt
    seen: float = 0.0


async def _waiting(db: AsyncSession, now: datetime) -> list[_Waiting]:
    message, session, link = ConversationMessage, SupervisorSession, ConversationLink
    reply, notice, later = aliased(message), aliased(message), aliased(message)
    newest = (await db.execute(
        select(session, func.max(message.id)).join(message, message.delivered_session_id == session.id)
        .join(link, link.id == message.link_id).where(
            session.state == "running", session.ended_at.is_(None), link.removed_at.is_(None),
            message.direction == "in", message.state == "delivered",
            message.state_changed_at > now - limits.PROMPT_MESSAGE_AGE,
            ~exists().where(reply.in_reply_to_id == message.id, reply.speaker == "supervisor").correlate(message),
        ).group_by(session.id))).all()
    # By the ids and not by the times, so a clock that was changed does not matter.
    return [_Waiting(found, message_id, await db.scalar(
        select(func.max(notice.created_at)).join(later, later.id == notice.in_reply_to_id).where(
            notice.kind == "notice", notice.body == PERMISSION_NOTICE,
            later.delivered_session_id == found.id, later.id >= message_id))) for found, message_id in newest]


class PromptWatch:
    """One loop for all Supervisors. ``time`` is a monotonic clock, ``clock`` is the time of the stored rows."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *,
        hub: Callable[[SupervisorSession], PaneHub] = get_pane_hub,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC).replace(tzinfo=None),
        time: Callable[[], float] = time_module.monotonic,
    ) -> None:
        self._sessions, self._hub, self._clock, self._time = sessions, hub, clock, time
        self._questions: dict[int, _Question] = {}  # by session

    async def run(self) -> None:
        while True:
            pause = limits.PROMPT_LOOK_INTERVAL if self._questions else limits.ABANDONED_SWEEP_INTERVAL
            await _pause(pause.total_seconds())
            try:
                await self.look()
            except Exception as error:
                logger.warning("Chat could not look for prompts (%s)", type(error).__name__)
                stop_if_cancelled()

    async def look(self) -> None:
        found = await to_the_end(self._read())
        questions = {}
        for row in found:
            known = self._questions.get(row.session.id)
            if known is None or row.message_id > known.message_id:
                # A message is delivered only without a prompt, so after a new one the next question is a new one.
                known = _Question(row.message_id, told=row.told_at is not None)
            questions[row.session.id] = known
        self._questions = questions
        await asyncio.gather(*(self._look_at(row, questions[row.session.id]) for row in found))

    async def _read(self) -> list[_Waiting]:
        async with self._sessions() as db:
            return await _waiting(db, self._clock())

    async def _look_at(self, row: _Waiting, question: _Question) -> None:
        """Its errors stay here, so they do not stop the looks at the other terminals."""
        try:
            try:
                look = await self._hub(row.session).look_for_prompt(row.session.provider)
            except OSError:  # also PaneGone: there is no terminal to look at
                look = PromptLook(None)
            now, before = self._time(), question.seen
            question.seen = now
            if not look.open:
                question.since = None
                question.told = question.told and look.open is None
                return
            if question.since is None or now - before > limits.PROMPT_LOOKS_APART.total_seconds():
                question.since = now
            if (question.told or look.in_use or now - question.since < limits.PROMPT_SHOWN.total_seconds()
                    or self._told_lately(row)):
                return
            question.told = await to_the_end(self._tell(row, now))
        except Exception as error:
            question.since = None
            # Only the type. The error of a database can quote a text.
            logger.warning("Chat could not tell about a prompt of Supervisor session %s (%s)",
                           row.session.id, type(error).__name__)
            stop_if_cancelled()

    def _told_lately(self, row: _Waiting) -> bool:
        return row.told_at is not None and self._clock() - row.told_at < limits.PROMPT_NOTICE_PAUSE

    async def _tell(self, row: _Waiting, looked_at: float) -> bool:
        """Store the notice when everything still holds under the lock. False: the next look decides."""
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            if self._time() - looked_at > limits.PROMPT_LOOK_INTERVAL.total_seconds():
                return False
            still = [found for found in await _waiting(db, now)
                     if (found.session.id, found.message_id) == (row.session.id, row.message_id)]
            if not still or self._told_lately(still[0]):
                return False
            message = await db.get_one(ConversationMessage, row.message_id)
            target = await resolve_link(db, message.link_id, now=now)
            if (not isinstance(target, DeliveryTarget) or target.situation != "running"
                    or target.session.id != row.session.id):
                return False
            await enqueue(db, await db.get_one(ConversationLink, message.link_id), kind="notice",
                          body=PERMISSION_NOTICE, in_reply_to=message, now=now)
            return True
