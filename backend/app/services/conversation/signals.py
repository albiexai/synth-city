"""Wake the parts of the chat after a commit. Before they are registered, nothing happens."""
from collections.abc import Callable

_wake: dict[str, Callable[..., None]] = {}


def register(
    *, worker: Callable[[int], None], sender: Callable[[int], None], loader: Callable[[], None] = lambda: None,
    signs: Callable[[int], None] = lambda message_id: None,
) -> None:
    _wake.update(worker=worker, sender=sender, loader=loader, signs=signs)


def unregister() -> None:
    _wake.clear()


def wake_worker(actor_id: int) -> None:
    if wake := _wake.get("worker"):
        wake(actor_id)


def wake_sender(link_id: int) -> None:
    if wake := _wake.get("sender"):
        wake(link_id)


def wake_loader() -> None:
    if wake := _wake.get("loader"):
        wake()


def wake_signs(message_id: int) -> None:
    if wake := _wake.get("signs"):
        wake(message_id)
