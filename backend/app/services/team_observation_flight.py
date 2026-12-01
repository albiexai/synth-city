"""Share compatible team observations and keep capacity until the work ends."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

_T = TypeVar("_T")


@dataclass(frozen=True)
class RunningObservation(Generic[_T]):
    key: object
    task: asyncio.Task[_T]


class TeamObservationFlights(Generic[_T]):
    """One observation per team, with an optional limit across teams."""

    def __init__(self, *, capacity: int | None = None):
        self._running: dict[Hashable, RunningObservation[_T]] = {}
        self._capacity = capacity

    def get(self, team: Hashable) -> RunningObservation[_T] | None:
        return self._running.get(team)

    def try_start(
        self, team: Hashable, key: object, read: Callable[[], Coroutine[Any, Any, _T]],
    ) -> asyncio.Task[_T] | None:
        active = self.get(team)
        if active is not None:
            return active.task if active.key == key else None
        if self._capacity is not None and len(self._running) >= self._capacity:
            return None
        task = asyncio.create_task(read())
        self._running[team] = RunningObservation(key, task)

        def finished(done: asyncio.Task[_T]) -> None:
            del self._running[team]
            # Callers may all have timed out by the time the underlying read finishes.
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return task

    async def wait_for_capacity(self, team: Hashable) -> None:
        active = self.get(team)
        tasks = [active.task] if active is not None else [entry.task for entry in self._running.values()]
        if tasks:
            # Waiting for capacity must neither cancel a worker nor consume its result.
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
