"""Time of the requests and delay of the event loop, one row for each minute (#3458). Recorded only.

Of a request only its duration is kept: no path, method, query, header or client.
"""
import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from app.database import AsyncSessionLocal
from app.models.database import HostReading
from app.services.host_monitoring_storage import prune_host_readings
from app.services.instance_identity import read_factory_instance_id

logger = logging.getLogger(__name__)

SOURCE_KEY = "controller"
KIND = "response"
INTERVAL_SECONDS = 60.0
TICK_SECONDS = 0.1
SAMPLES = 10_000  # request times kept for the p95 of one minute; the count and the maximum are exact


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds * 1000, 1)


class ResponseTimes:
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._start_minute()

    def _start_minute(self) -> None:
        self._times: deque[float] = deque(maxlen=SAMPLES)
        self._requests = 0
        self._longest: float | None = None
        self._delay = 0.0

    def add(self, seconds: float) -> None:
        self._requests += 1
        self._longest = max(seconds, self._longest or 0.0)
        self._times.append(seconds)

    def take(self) -> dict:
        """The values of the minute that ends now. The next minute starts empty."""
        ordered = sorted(self._times)
        p95 = ordered[(len(ordered) * 95 + 99) // 100 - 1] if ordered else None  # nearest rank
        values = {"requests": self._requests, "p95_ms": _ms(p95), "max_ms": _ms(self._longest),
                  "loop_delay_max_ms": _ms(self._delay)}
        self._start_minute()
        return values

    async def store(self, *, now: datetime | None = None) -> None:
        values, now = self.take(), now or datetime.now(timezone.utc)
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            await prune_host_readings(db, factory_id, now=now)
            db.add(HostReading(factory_id=factory_id, source_key=SOURCE_KEY, kind=KIND,
                               observed_at=now.replace(tzinfo=None), values=values))
            await db.commit()

    async def _watch_loop(self) -> None:
        """How late the loop wakes this task is how long other work held it."""
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + TICK_SECONDS
            await asyncio.sleep(TICK_SECONDS)
            self._delay = max(self._delay, loop.time() - due)

    async def _store_each_minute(self, ended: asyncio.Event) -> None:
        while True:
            try:
                await asyncio.wait_for(ended.wait(), INTERVAL_SECONDS)
                return  # the part of a minute is not stored
            except TimeoutError:
                pass
            try:
                await self.store()
            except Exception:
                logger.exception("response_times_not_stored")

    @asynccontextmanager
    async def running(self):
        ended = asyncio.Event()
        self._start_minute()
        watch = asyncio.create_task(self._watch_loop())
        writer = asyncio.create_task(self._store_each_minute(ended))
        try:
            yield
        finally:
            ended.set()
            watch.cancel()
            await asyncio.wait([watch, writer])  # wait() cancels neither task, so a write in progress ends


class TimeRequests:
    """Time each HTTP request from its arrival to the start of its answer. Nothing else of it is read."""

    def __init__(self, app, times: ResponseTimes) -> None:
        self.app, self.times = app, times

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, answered = time.perf_counter(), None

        async def timed(message) -> None:
            nonlocal answered
            if answered is None and message["type"] == "http.response.start":
                answered = time.perf_counter()
            await send(message)

        try:
            await self.app(scope, receive, timed)
        finally:  # also a request that fails, or that the client drops
            self.times.add((time.perf_counter() if answered is None else answered) - started)


response_times = ResponseTimes(AsyncSessionLocal)
