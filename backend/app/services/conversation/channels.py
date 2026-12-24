"""The chat channels that run in this controller. A channel that did not register is off."""
from collections.abc import Callable
from datetime import datetime

_connected_since: dict[str, Callable[[], datetime | None]] = {}


def register(channel: str, connected_since: Callable[[], datetime | None]) -> None:
    _connected_since[channel] = connected_since


def is_set_up(channel: str) -> bool:
    return channel in _connected_since


def connected_since(channel: str) -> datetime | None:
    """The start of the present connection without a gap, or None."""
    read = _connected_since.get(channel)
    return read() if read else None
