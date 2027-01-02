"""Slack as a channel of the sender, and its connection (v4.7, #3373).

A link belongs to one workspace and one app. A message is sent or looked up only after Slack has proved, in this
process, that both tokens belong to them. `hello` names the app of only one token. The proof for the other one is an
event for our bot, or that our bot can read the chat of the link: Slack lets a bot read only the chats it is in.
"""
import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import PurePath
from typing import BinaryIO

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationLink
from app.services.conversation import channels
from app.services.conversation.channels import NotShown, Prepared, Refused, Retry, Sent, Unclear
from app.services.conversation.file_types import FileKind
from app.services.conversation.limits import CLOCK_AHEAD_ACCEPTED
from app.services.conversation.missed import MissedSearch
from app.services.conversation.slack import events
from app.services.conversation.slack.client import (
    _NOT_ACCEPTED, _UNCLEAR, TOKEN_REFUSED, SlackClient, SlackError, SlackIdentity,
)
from app.services.conversation.slack.socket import SlackSocket, _utc_now
from app.services.conversation.store import OutboundPart, RequestView

_STOP_LIMIT = 10  # seconds
# An image waits also when Slack refuses the bot token: a restart with the right one can still load it.
_LOAD_LATER = _NOT_ACCEPTED | _UNCLEAR | TOKEN_REFUSED | {"token_expired", "not_authed"}


def _part_key(part: OutboundPart) -> str:
    """The same after a restart. With the time, it is another one in a database that was set back."""
    return f"{part.message_id}:{part.part_no}:{part.created_at:%Y%m%dT%H%M%S%f}"


@dataclass
class _Proof:
    """What we know about one account of the socket."""

    account: tuple[SlackIdentity, str] | None
    done: bool = False
    unreadable: set[str] = field(default_factory=set)  # chats that Slack refused to the bot
    not_before: datetime = datetime.min  # the limit that Slack set for the next read


class SlackChannel:
    """The adapter and the socket for one pair of tokens. A new pair needs a new object."""

    channel = "slack"

    def __init__(self, client: SlackClient, *, clock: Callable[[], datetime] = _utc_now, **socket_options) -> None:
        self._client, self._clock = client, clock
        self.socket = SlackSocket(client, now=clock, **socket_options)
        self._last_proof = _Proof(None)

    def _proof(self) -> _Proof:
        if self._last_proof.account is not self.socket.account:
            self._last_proof = _Proof(self.socket.account)
        return self._last_proof

    async def _obstacle(self, link: ConversationLink) -> Retry | Refused | None:
        """Why nothing may be sent to this link's chat or looked up there: not yet, or not at all."""
        status, proof = self.socket.status, self._proof()
        if status.state == "refused":
            return Refused(status.last_error_code)
        if proof.account is None:
            return Retry(None)
        if self.socket.account_key != link.account_key:
            return Refused("link_of_another_app")
        if proof.done:
            return None
        if link.chat_key in proof.unreadable:
            return Retry(None)  # Only an event can prove it now.
        if (left := (proof.not_before - self._clock()).total_seconds()) > 0:
            return Retry(left)
        answer = await self._client.can_read(link.chat_key)
        if answer is True:
            proof.done = True
            return await self._obstacle(link)  # The account can have changed during the read.
        if answer is False:
            proof.unreadable.add(link.chat_key)
            return Retry(None)
        proof.not_before = max(proof.not_before, self._clock() + timedelta(seconds=answer.after_seconds or 0))
        return answer

    async def prepare(self, link: ConversationLink, part: OutboundPart, file: BinaryIO) -> Prepared | Retry | Refused:
        """The owner can see the name of the file, so it says only the position and the type."""
        image = part.image
        kind = "image" if image.mime_type.startswith("image/") else "file"
        name = f"{kind}-{image.position}{PurePath(image.file_name).suffix}"
        return await self._obstacle(link) or await self._client.upload_file(file, name=name, size=image.size_bytes)

    async def send(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | Unclear | Refused:
        if obstacle := await self._obstacle(link):
            return obstacle
        if part.image:
            return await self._client.share_file(link.chat_key, part.image.external_file_id)
        if part.request:
            return await self._client.post_request(link.chat_key, part.request, part_key=_part_key(part))
        return await self._client.post_message(link.chat_key, part.text, part_key=_part_key(part), notice=part.notice)

    async def find_sent(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | None:
        if obstacle := await self._obstacle(link):
            return obstacle if isinstance(obstacle, Retry) else None
        if part.image:
            return await self._client.find_file(link.chat_key, part.image.external_file_id)
        # Our clock can be ahead of Slack's.
        return await self._client.find_part(
            link.chat_key, _part_key(part), since=part.created_at - CLOCK_AHEAD_ACCEPTED)

    def is_proved(self, link: ConversationLink) -> bool:
        """What ``_obstacle`` found, without a question to Slack."""
        return (self.socket.status.state != "refused" and self.socket.account_key == link.account_key
                and self._proof().done)

    async def show_seen(self, link: ConversationLink, external_message_id: str, *, on: bool) -> NotShown | None:
        """The eyes. It never asks Slack for the proof: a limit or a refusal there would hold back the next answer."""
        if not self.is_proved(link):
            return NotShown("account_not_proved", again=self.socket.account_key in (None, link.account_key))
        return await self._client.react(link.chat_key, external_message_id, on=on)

    async def show_request(
        self, link: ConversationLink, external_message_id: str, request: RequestView,
    ) -> NotShown | None:
        """Like the eyes, it never asks Slack for the proof."""
        if not self.is_proved(link):
            return NotShown("account_not_proved", again=self.socket.account_key in (None, link.account_key))
        return await self._client.update_request(link.chat_key, external_message_id, request)

    async def history(self, link: ConversationLink, **window) -> tuple[list, str] | Retry | Refused:
        """One page of the chat's messages without their content, or why it cannot be read now."""
        if obstacle := await self._obstacle(link):
            return obstacle
        try:
            return await self._client.history(link.chat_key, **window)
        except SlackError as error:
            return Retry(error.after_seconds) if error.code in _NOT_ACCEPTED | _UNCLEAR else Refused(error.code)

    async def load(
        self, link: ConversationLink, file_id: str, write: Callable[[AsyncIterable[bytes], FileKind], Awaitable[None]],
    ) -> Retry | Refused | None:
        """A file of the owner. An account that is not proved decides nothing, so the file waits."""
        if obstacle := await self._obstacle(link):
            return obstacle if isinstance(obstacle, Retry) else Retry(None)
        try:
            file = await self._client.file_info(file_id, owner=link.sender_key)
            async with self._client.download(file) as pieces:
                await write(pieces, file.kind)
        except SlackError as error:
            return Retry(error.after_seconds) if error.code in _LOAD_LATER else Refused(error.code)
        return None

    async def _run(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        async def handle(payload: dict, sent_again: bool) -> None:
            # The socket passes on only events of the account that it has proved.
            self._proof().done = True
            await events.store(sessions, payload, clock=self._clock, sent_again=sent_again)

        channels.register(self.channel, lambda: self.socket.connected_since)
        try:
            await self.socket.run(handle)
        finally:
            channels.unregister(self.channel)

    @asynccontextmanager
    async def running(self, sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
        """Receive events. Start it after ``recover``, and stop it before the worker and the sender."""
        tasks = {asyncio.create_task(self._run(sessions)),
                 asyncio.create_task(MissedSearch(sessions, self, clock=self._clock).run())}
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=_STOP_LIMIT)
