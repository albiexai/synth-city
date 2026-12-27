"""Slack as a channel of the sender, and its connection (v4.7, #3373).

A link belongs to one workspace and one app. Its chat is read and written only after Slack has proved, in this process,
that both tokens belong to them. `hello` alone names the app of only one token.
"""
import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationLink
from app.services.conversation import channels
from app.services.conversation.channels import Refused, Retry, Sent, Unclear
from app.services.conversation.limits import CLOCK_AHEAD_ACCEPTED
from app.services.conversation.slack import events
from app.services.conversation.slack.client import SlackClient
from app.services.conversation.slack.socket import SlackSocket, _utc_now
from app.services.conversation.store import OutboundPart

_STOP_LIMIT = 10  # seconds


def _part_key(part: OutboundPart) -> str:
    """The same after a restart. With the time, it is another one in a database that was set back."""
    return f"{part.message_id}:{part.part_no}:{part.created_at:%Y%m%dT%H%M%S%f}"


class SlackChannel:
    """The adapter and the socket for one pair of tokens. A new pair needs a new object."""

    channel = "slack"

    def __init__(self, client: SlackClient, *, clock: Callable[[], datetime] = _utc_now, **socket_options) -> None:
        self._client, self._clock = client, clock
        self.socket = SlackSocket(client, now=clock, **socket_options)
        self._proved_account: str | None = None

    def _obstacle(self, link: ConversationLink) -> Retry | Refused | None:
        """Why this link's chat may not be read or written: not yet, or not at all."""
        status, account = self.socket.status, self.socket.account_key
        if status.state == "refused":
            return Refused(status.last_error_code)
        if account is not None and account != link.account_key:
            return Refused("link_of_another_app")
        return Retry(None) if account is None or account != self._proved_account else None

    async def send(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | Unclear | Refused:
        return self._obstacle(link) or await self._client.post_message(
            link.chat_key, part.text, part_key=_part_key(part))

    async def find_sent(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | None:
        if obstacle := self._obstacle(link):
            return obstacle if isinstance(obstacle, Retry) else None
        # Our clock can be ahead of Slack's.
        return await self._client.find_part(
            link.chat_key, _part_key(part), since=part.created_at - CLOCK_AHEAD_ACCEPTED)

    async def _run(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        async def handle(payload: dict) -> None:
            # The socket passes on only events of the account that it has proved.
            self._proved_account = self.socket.account_key
            await events.store(sessions, payload, clock=self._clock)

        channels.register(self.channel, lambda: self.socket.connected_since)
        try:
            await self.socket.run(handle)
        finally:
            channels.unregister(self.channel)

    @asynccontextmanager
    async def running(self, sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
        """Receive events. Start it after ``recover``, and stop it before the worker and the sender."""
        task = asyncio.create_task(self._run(sessions))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.wait({task}, timeout=_STOP_LIMIT)
