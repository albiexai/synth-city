"""Wake the delivery worker and the sender after a commit. While they are not registered, nothing happens."""
from collections.abc import Callable

_wake: dict[str, Callable[[int], None]] = {}


def register(*, worker: Callable[[int], None], sender: Callable[[int], None]) -> None:
    _wake.update(worker=worker, sender=sender)


def unregister() -> None:
    _wake.clear()


def wake_worker(actor_id: int) -> None:
    if wake := _wake.get("worker"):
        wake(actor_id)


def wake_sender(link_id: int) -> None:
    if wake := _wake.get("sender"):
        wake(link_id)
