"""The chat channels that run in this controller. A channel that did not register is off."""
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Literal, Protocol, runtime_checkable

from app.models.database import ConversationLink
from app.services.conversation.file_types import FileKind
from app.services.conversation.store import OutboundPart, RequestView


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


@dataclass(frozen=True)
class Prepared:
    """The channel has the bytes of an image, and nobody can see it yet."""

    external_file_id: str


@dataclass(frozen=True)
class NotShown:
    """The sign was not changed. The code is fixed: ``missing_scope`` when the app may not do it at all."""

    code: str
    again: bool = False  # Another try can help.
    after_seconds: float | None = None  # the time to wait that the channel named


class ChannelAdapter(Protocol):
    channel: str

    async def prepare(self, link: ConversationLink, part: OutboundPart, file: BinaryIO) -> Prepared | Retry | Refused:
        """Upload the image of this part without showing it. ``send`` then shares it. Each call is a new upload."""

    async def send(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | Unclear | Refused: ...

    async def find_sent(self, link: ConversationLink, part: OutboundPart) -> Sent | Retry | None:
        """``Retry``: the channel cannot look yet. The part is not sent again in the meantime."""

    def is_proved(self, link: ConversationLink) -> bool:
        """Whether the channel has proved the account of this link, and still has it. It asks nobody."""

    async def load(
        self, link: ConversationLink, file_id: str, write: Callable[[AsyncIterable[bytes], FileKind], Awaitable[None]],
    ) -> Retry | Refused | None:
        """Give the bytes of a file of the owner to ``write``, once, with the kind that the channel says it has.

        None: all of them. ``Retry``: also without a proof. The errors of ``write`` pass through.
        """


@runtime_checkable
class ShowsSeen(Protocol):
    """What an adapter can also have. Without it, the channel shows no sign, and everything else works."""

    async def show_seen(self, link: ConversationLink, external_message_id: str, *, on: bool) -> NotShown | None:
        """Put the sign on this message of the owner, or take it away. None: it is as asked, also from before."""


@runtime_checkable
class ShowsRequest(Protocol):
    """What an adapter can also have. Without it, a request keeps the words that it was sent with."""

    async def show_request(
        self, link: ConversationLink, external_message_id: str, request: RequestView,
    ) -> NotShown | None:
        """Change the last message of a request to what ``request`` says. None: it says that now."""


@dataclass(frozen=True)
class ChannelStatus:
    """What the health check reads. The code is fixed: never a token, an address or chat text."""

    state: Literal["off", "connecting", "connected", "refused"]
    since: datetime
    last_error_code: str | None = None


_status: dict[str, ChannelStatus] = {}
_connected_since: dict[str, Callable[[], datetime | None]] = {}


def register(channel: str, connected_since: Callable[[], datetime | None]) -> None:
    _connected_since[channel] = connected_since


def unregister(channel: str) -> None:
    _connected_since.pop(channel, None)


def is_set_up(channel: str) -> bool:
    return channel in _connected_since


def connected_since(channel: str) -> datetime | None:
    """The start of the present connection without a gap, or None."""
    read = _connected_since.get(channel)
    return read() if read else None


def set_status(channel: str, status: ChannelStatus) -> None:
    _status[channel] = status


def status(channel: str) -> ChannelStatus | None:
    """The last report of the channel's connection. None: it never ran in this process."""
    return _status.get(channel)
