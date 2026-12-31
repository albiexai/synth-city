"""Response times and event loop delay: one row for each minute, and nothing of a request in it (#3458)."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import main
from app.config import settings
from app.models.database import HostReading
from app.services import host_response_times as module
from app.services.host_response_times import ResponseTimes, TimeRequests
from tests.auth_clients import anonymous
from tests.test_host_monitoring_storage import monitoring_db  # noqa: F401 - the fixture
from tests.test_test_instance import startup_calls  # noqa: F401 - the fixture

pytestmark = pytest.mark.asyncio

START = {"type": "http.response.start", "status": 200, "headers": []}
BODY = {"type": "http.response.body", "body": b""}


@pytest.fixture
def clock(monkeypatch):
    """The clock of the request times. Only a test moves it."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    return clock


def takes(clock, before, after=0.0, fails=None):
    """An application that needs ``before`` seconds to start its answer, and ``after`` seconds for the rest."""
    async def app(scope, receive, send):
        clock.now += before
        if fails:
            raise fails
        await send(START)
        clock.now += after
        await send(BODY)
    return app


async def request(times, app, kind="http"):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    await TimeRequests(app, times)({"type": kind}, receive, send)
    return sent


async def rows(session):
    async with session() as db:
        return list(await db.scalars(select(HostReading).order_by(HostReading.id)))


async def test_a_slow_request_shows_in_the_values(clock):
    times = ResponseTimes(None)
    assert await request(times, takes(clock, 2.0, after=5.0)) == [START, BODY]
    assert await request(times, takes(clock, 0.001)) == [START, BODY]
    # The time ends when the answer starts: a long download is not a slow answer.
    assert times.take() == {"requests": 2, "p95_ms": 2000.0, "max_ms": 2000.0, "loop_delay_max_ms": 0.0}


@pytest.mark.parametrize("failure", [RuntimeError("broken"), asyncio.CancelledError()], ids=["error", "dropped"])
async def test_a_request_without_an_answer_is_counted(clock, failure):
    times = ResponseTimes(None)
    with pytest.raises(type(failure)):
        await request(times, takes(clock, 3.0, fails=failure))
    assert times.take()["max_ms"] == 3000.0


async def test_p95_is_the_nearest_rank_and_each_minute_starts_empty():
    times = ResponseTimes(None)
    for milliseconds in range(100, 0, -1):
        times.add(milliseconds / 1000)
    assert times.take() == {"requests": 100, "p95_ms": 95.0, "max_ms": 100.0, "loop_delay_max_ms": 0.0}
    assert times.take() == {"requests": 0, "p95_ms": None, "max_ms": None, "loop_delay_max_ms": 0.0}


@pytest.mark.invariant
async def test_a_busy_minute_keeps_limited_times(monkeypatch):
    monkeypatch.setattr(module, "SAMPLES", 100)
    times = ResponseTimes(None)
    times.add(50.0)
    for _ in range(200):
        times.add(0.001)
    assert len(times._times) == 100
    # Count and maximum are exact. p95 is of the last 100 requests.
    assert times.take() == {"requests": 201, "p95_ms": 1.0, "max_ms": 50000.0, "loop_delay_max_ms": 0.0}


async def test_a_blocked_event_loop_shows_in_the_values(monitoring_db):  # noqa: F811
    times = ResponseTimes(monitoring_db[1])
    async with times.running():
        await asyncio.sleep(0.05)  # the watch is in its sleep
        time.sleep(0.5)
        await asyncio.sleep(0.3)
        assert times.take()["loop_delay_max_ms"] >= 300  # a lower limit only: a slow runner makes it larger


@pytest.mark.invariant
async def test_other_connections_pass_untimed(clock):
    times = ResponseTimes(None)
    assert await request(times, takes(clock, 9.0), kind="websocket") == [START, BODY]
    assert times.take()["requests"] == 0


@pytest.mark.invariant
async def test_no_address_is_stored(monitoring_db, monkeypatch):  # noqa: F811
    session = monitoring_db[1]
    monkeypatch.setattr(module.response_times, "_sessions", session)
    module.response_times.take()

    async with anonymous(main.app) as caller:
        await caller.get("/health", params={"name": "marker-name"}, headers={"User-Agent": "marker-agent"})
        await caller.get("/api/v1/marker-path/4321?token=marker-token")
    await module.response_times.store()

    row, = await rows(session)
    assert (row.source_key, row.kind, row.factory_id) == ("controller", "response", monitoring_db[2])
    assert set(row.values) == {"requests", "p95_ms", "max_ms", "loop_delay_max_ms"}
    assert row.values["requests"] == 2  # the application times its requests
    assert "marker" not in json.dumps([row.source_key, row.kind, row.values])


@pytest.mark.invariant
async def test_old_readings_are_removed(monitoring_db):  # noqa: F811
    _, session, factory_id = monitoring_db
    now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    async with session.begin() as db:
        db.add_all(HostReading(factory_id=factory, source_key=key, kind="disk", values=None,
                               observed_at=(now - timedelta(hours=hours)).replace(tzinfo=None))
                   for factory, key, hours in ((factory_id, "old", 49), (factory_id, "recent", 47), (uuid4(), "other", 49)))

    await ResponseTimes(session).store(now=now)

    assert [row.source_key for row in await rows(session)] == ["recent", "other", "controller"]


@pytest.mark.invariant
async def test_a_failed_write_loses_one_minute_only(monitoring_db, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(module, "INTERVAL_SECONDS", 0.01)
    session, opened = monitoring_db[1], []

    def sessions():
        opened.append(True)
        if len(opened) == 1:
            raise RuntimeError("the database does not answer")
        return session()

    async with ResponseTimes(sessions).running():
        for _ in range(500):  # at most 10 seconds
            if await rows(session):
                break
            await asyncio.sleep(0.02)
    assert await rows(session)
    assert "response_times_not_stored" in caplog.text


@pytest.mark.invariant
@pytest.mark.parametrize("cancelled", [False, True], ids=["stop", "cancelled-stop"])
async def test_stop_waits_for_the_write(monkeypatch, cancelled):
    monkeypatch.setattr(module, "INTERVAL_SECONDS", 0.01)
    times = ResponseTimes(None)
    started, release, written = asyncio.Event(), asyncio.Event(), []

    async def store():
        started.set()
        await release.wait()
        written.append(True)

    monkeypatch.setattr(times, "store", store)

    async def run():
        async with times.running():
            await started.wait()

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 10)
    await asyncio.sleep(0.05)
    assert not task.done()  # the stop waits
    if cancelled:
        task.cancel()
        await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait([task], timeout=10)
    await asyncio.sleep(0.05)
    assert task.done() and task.cancelled() is cancelled
    assert written == [True]  # the write was not cancelled


@pytest.mark.invariant
@pytest.mark.parametrize("test_instance", [False, True], ids=["normal", "test-instance"])
async def test_only_a_normal_instance_records(monkeypatch, startup_calls, test_instance):  # noqa: F811
    entered = []

    @asynccontextmanager
    async def running():
        entered.append(True)
        yield

    monkeypatch.setattr(main.response_times, "running", running)
    monkeypatch.setattr(settings, "test_instance", test_instance)
    async with main.lifespan(main.app):
        pass
    assert entered == ([] if test_instance else [True])
