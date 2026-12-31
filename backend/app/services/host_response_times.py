"""Time of the requests and delay of the event loop, one row for each minute (#3458). Recorded only.

Of a request only its duration is kept: no path, method, query, header or client.
"""
import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from app.database import AsyncSessionLocal
from app.models.database import HostMailCountWatermark, HostReading, MailAgentSession
from app.services.host_sign_of_life import progress as loop_progress
from app.services.host_monitoring_storage import prune_host_readings
from app.services.instance_identity import read_factory_instance_id
from mcp_shim.mail_call_counts import ACK_HEADER, REPORT_HEADER, MailCallReport, parse_report

logger = logging.getLogger(__name__)

SOURCE_KEY = "controller"
KIND = "response"
INTERVAL_SECONDS = 60.0
TICK_SECONDS = 0.1
SAMPLES = 10_000  # request times kept for the p95 of one minute; the count and the maximum are exact
WAITING_MINUTES = 5  # ended minutes that can wait for a slow write; then the oldest is dropped
MAIL_COUNT_WRITE_SECONDS = 0.25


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

    async def store(self, values: dict, observed_at: datetime) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            await prune_host_readings(db, factory_id, now=observed_at)
            db.add(HostReading(factory_id=factory_id, source_key=SOURCE_KEY, kind=KIND,
                               observed_at=observed_at.replace(tzinfo=None), values=values))
            await db.commit()

    async def store_mail_report(self, report: MailCallReport) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # Release the read snapshot before trying the write.
            insert = postgres_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
            watermark = HostMailCountWatermark
            claim = insert(watermark).values(factory_id=factory_id, stream=report.stream, sequence=report.sequence)
            claimed = await db.scalar(claim.on_conflict_do_update(
                index_elements=[watermark.factory_id, watermark.stream],
                set_={"sequence": report.sequence},
                where=watermark.sequence < report.sequence,
            ).returning(watermark.sequence))
            if claimed is not None:
                db.add(HostReading(factory_id=factory_id, source_key="agent-mail", kind="mail_call_counts",
                                   observed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                                   values={"calls": report.calls, "timeouts": report.timeouts}))
            await db.commit()

    async def _watch_loop(self) -> None:
        """How late the loop wakes this task is how long other work held it."""
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + TICK_SECONDS
            await asyncio.sleep(TICK_SECONDS)
            self._delay = max(self._delay, loop.time() - due)
            loop_progress.completed("response-delay")

    async def _end_each_minute(self, ended: asyncio.Event, ready: asyncio.Event, waiting: deque) -> None:
        """Each minute ends at its own time, however long a write takes."""
        loop = asyncio.get_running_loop()
        due = loop.time() + INTERVAL_SECONDS
        while True:
            try:
                await asyncio.wait_for(ended.wait(), due - loop.time())
                return  # the part of a minute is not stored
            except TimeoutError:
                pass
            if len(waiting) == waiting.maxlen:
                logger.warning("response_times_minute_dropped")
            waiting.append((self.take(), datetime.now(timezone.utc)))
            ready.set()
            loop_progress.completed("response-minute")
            while due <= loop.time():  # a blocked loop gives one row, not one for each minute it missed
                due += INTERVAL_SECONDS

    async def _write(self, ended: asyncio.Event, ready: asyncio.Event, waiting: deque) -> None:
        """One write at a time. A stop ends the write in progress and starts no other."""
        while not ended.is_set():
            await ready.wait()
            ready.clear()
            while waiting and not ended.is_set():
                try:
                    await self.store(*waiting.popleft())
                except Exception:
                    logger.exception("response_times_not_stored")
                loop_progress.completed("response-writer")

    @asynccontextmanager
    async def running(self):
        ended, ready, waiting = asyncio.Event(), asyncio.Event(), deque(maxlen=WAITING_MINUTES)
        self._start_minute()
        watch = asyncio.create_task(self._watch_loop())
        tasks = [watch, asyncio.create_task(self._end_each_minute(ended, ready, waiting)),
                 asyncio.create_task(self._write(ended, ready, waiting))]
        try:
            yield
        finally:
            ended.set()
            ready.set()
            watch.cancel()
            await asyncio.wait(tasks)  # wait() cancels no task, so a write in progress ends


class TimeRequests:
    """Time HTTP requests and accept optional counts from authenticated harness Mail servers."""

    def __init__(self, app, times: ResponseTimes) -> None:
        self.app, self.times = app, times

    async def _acknowledge_mail_report(self, scope, message) -> None:
        reports = [value for name, value in scope.get("headers", ()) if name == REPORT_HEADER.lower().encode()]
        if len(reports) != 1 or not 200 <= message["status"] < 300:
            return
        state = scope.get("state", {})
        authenticated = any(
            isinstance(identity, MailAgentSession) and identity.source == "mcp"
            for identity in (state.get("read_authority_identity"), state.get("route_authority_identity"))
        )
        if not (authenticated or state.get("mail_count_client") is True):
            return
        if not (report := parse_report(reports[0])):
            return
        try:
            async with asyncio.timeout(MAIL_COUNT_WRITE_SECONDS):
                await self.times.store_mail_report(report)
        except (SQLAlchemyError, TimeoutError) as error:
            logger.warning("mail_call_counts_not_stored error_type=%s", type(error).__name__)
            return
        message["headers"] = [*message.get("headers", []), (ACK_HEADER.lower().encode(), report.key.encode())]

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, answered = time.perf_counter(), None

        async def timed(message) -> None:
            nonlocal answered
            if answered is None and message["type"] == "http.response.start":
                await self._acknowledge_mail_report(scope, message)
                answered = time.perf_counter()
            await send(message)

        try:
            await self.app(scope, receive, timed)
        finally:  # also a request that fails, or that the client drops
            self.times.add((time.perf_counter() if answered is None else answered) - started)


response_times = ResponseTimes(AsyncSessionLocal)
