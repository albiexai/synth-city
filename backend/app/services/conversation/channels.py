"""The chat channels that run in this controller. A channel that did not register is off."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.models.database import ConversationLink
from app.services.conversation.store import OutboundPart


@dataclass(frozen=True)
class Sent:
    external_message_id: str
    sent_at: datetime  # the channel's time


@dataclass(frozen=True)
class Retry:
    """Clearly not accepted. The channel can name the time to wait."""

    after_seconds: float | None


@dataclass(frozen=True)
class Unclear:
    """The channel may have accepted it."""


@dataclass(frozen=True)
class Refused:
    code: str


class ChannelAdapter(Protocol):
    channel: str

    async def send(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | Unclear | Refused: ...

    async def find_sent(self, link: ConversationLink, part: OutboundPart) -> Sent | None: ...


_connected_since: dict[str, Callable[[], datetime | None]] = {}


def register(channel: str, connected_since: Callable[[], datetime | None]) -> None:
    _connected_since[channel] = connected_since


def is_set_up(channel: str) -> bool:
    return channel in _connected_since


def connected_since(channel: str) -> datetime | None:
    """The start of the present connection without a gap, or None."""
    read = _connected_since.get(channel)
    return read() if read else None
