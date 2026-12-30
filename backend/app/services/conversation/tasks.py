"""Stop the tasks of the chat without losing what they do with the database."""
import asyncio
from collections.abc import Awaitable
from typing import TypeVar

_Result = TypeVar("_Result")


async def to_the_end(work: Awaitable[_Result]) -> _Result:
    """Wait for the work also when this task is cancelled meanwhile, and then pass the cancellation on.

    For the work with the database. A statement that is stopped in the middle can keep SQLite's write lock, and its
    connection can go back to the pool without a thread that answers. A second stop can interrupt that return: then the
    connection's place in the pool stays taken.
    """
    task, cancelled = asyncio.ensure_future(work), None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as again:
            cancelled = again
    if cancelled:
        if not task.cancelled():
            task.exception()  # looked at, or asyncio logs it, and it can quote the text
        raise cancelled
    return task.result()


def stop_if_cancelled() -> None:
    """A cancelled statement can end as a database error. Whoever caught that error must still stop."""
    if asyncio.current_task().cancelling():
        raise asyncio.CancelledError
