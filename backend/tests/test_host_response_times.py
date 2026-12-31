"""Response times and event loop delay: one row for each minute, and nothing of a request in it (#3458)."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from app import main
from app.config import settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, HostReading
from app.services import host_response_times as module
from app.services.host_response_times import ResponseTimes, TimeRequests
from tests.auth_clients import agent, anonymous, gated_app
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


@pytest.mark.invariant
async def test_mail_counts_acknowledge_once_after_commit_and_accept_a_new_shim_stream(monitoring_db, monkeypatch):
    _, sessions, factory_id = monitoring_db
    monkeypatch.setattr(module.response_times, "_sessions", sessions)
    stream, restarted = uuid4().hex, uuid4().hex
    inbox = "/api/v1/agent-mail/agent/inbox"
    ack = "X-Synth-City-Mail-Counts-Ack"

    def report(key, sequence, calls, timeouts):
        return {"X-Synth-City-Mail-Counts": f"1,{key},{sequence},{calls},{timeouts}"}

    async with sessions() as db:
        team = AgentTeamPreset(name="Timeout fixture")
        db.add(team)
        await db.flush()
        slot = AgentTeamSlot(preset_id=team.id, position=0, display_name="Owner", provider="codex-cli",
                             repo_id="fixture", repo_path="/fixture", repo_name="fixture")
        db.add(slot)
        await db.commit()
        with gated_app(sessions) as app:
            async with agent(app, db, slot_id=slot.id) as caller, anonymous(app) as stranger:
                plain = await caller.get(inbox)
                assert plain.status_code == 200 and ack not in plain.headers
                public = await stranger.get("/health", headers=report(stream, 1, 7, 2))
                assert public.status_code == 200 and ack not in public.headers
                refused = await stranger.get(inbox, headers=report(stream, 1, 7, 2))
                assert refused.status_code == 401 and ack not in refused.headers
                corrupt = await caller.get(inbox, headers=report(stream, 1, 1, 2))
                assert corrupt.status_code == 200 and ack not in corrupt.headers
                assert await rows(sessions) == []

                first = report(stream, 1, 7, 2)
                replies = await asyncio.gather(caller.get(inbox, headers=first), caller.get(inbox, headers=first))
                assert all(reply.status_code == 200 and reply.headers.get(ack) == f"{stream}:1" for reply in replies)
                [reading] = await rows(sessions)
                assert reading.factory_id == factory_id
                assert (reading.source_key, reading.kind, reading.values) == (
                    "agent-mail", "mail_call_counts", {"calls": 7, "timeouts": 2}
                )
                assert all(reply.json() == plain.json() for reply in replies)

                fresh = await caller.get(inbox, headers=report(restarted, 1, 4, 1))
                assert fresh.headers.get(ack) == f"{restarted}:1"
                replay = await caller.get(inbox, headers=first)
                assert replay.headers.get(ack) == f"{stream}:1"
                assert [row.values for row in await rows(sessions)] == [
                    {"calls": 7, "timeouts": 2}, {"calls": 4, "timeouts": 1}
                ]


@pytest.mark.invariant
async def test_failed_mail_reading_does_not_consume_the_report(monitoring_db):
    _, sessions, _ = monitoring_db
    times = ResponseTimes(sessions)
    stream = uuid4().hex

    async def succeed(scope, receive, send):
        scope["state"] = {"mail_count_client": True}
        await send(dict(START))
        await send(BODY)

    def fail_reading(_connection, _cursor, statement, *_args):
        if statement.startswith("INSERT INTO host_monitoring_readings "):
            raise SQLAlchemyError("fixture storage failure")

    async def send():
        messages = []

        async def collect(message):
            messages.append(message)

        scope = {"type": "http", "headers": [(b"x-synth-city-mail-counts", f"1,{stream},1,2,1".encode())]}
        await TimeRequests(succeed, times)(scope, None, collect)
        return messages[0]

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", fail_reading)
    try:
        assert await send() == START
        assert await rows(sessions) == []
    finally:
        event.remove(engine, "before_cursor_execute", fail_reading)
    assert (b"x-synth-city-mail-counts-ack", f"{stream}:1".encode()) in (await send())["headers"]
    assert (await rows(sessions))[0].values == {"calls": 2, "timeouts": 1}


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
    await module.response_times.store(module.response_times.take(), datetime.now(timezone.utc))

    row, = await rows(session)
    assert (row.source_key, row.kind, row.factory_id) == ("controller", "response", monitoring_db[2])
    assert set(row.values) == {"requests", "p95_ms", "max_ms", "loop_delay_max_ms"}
    assert row.values["requests"] == 2  # the application times its requests
    assert "marker" not in json.dumps([row.source_key, row.kind, row.values])


def number_the_minutes(times, monkeypatch):
    """Keep the values of each minute that ends, and give the next minute one request of its number in seconds."""
    taken, real = [], times.take

    def take():
        values = real()
        taken.append(values)
        times.add(len(taken) + 1)
        return values

    monkeypatch.setattr(times, "take", take)
    start = times._start_minute  # running() starts an empty minute

    def start_with_the_first():
        monkeypatch.setattr(times, "_start_minute", start)
        start()
        times.add(1)

    monkeypatch.setattr(times, "_start_minute", start_with_the_first)
    return taken


async def until(condition):
    async with asyncio.timeout(10):
        while not await condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("waiting", [100, 2], ids=["all-wait", "too-many-wait"])
async def test_a_slow_write_does_not_move_the_minutes(monitoring_db, monkeypatch, caplog, waiting):  # noqa: F811
    monkeypatch.setattr(module, "INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(module, "WAITING_MINUTES", waiting)
    session, release, writes, most = monitoring_db[1], asyncio.Event(), [], []

    @asynccontextmanager
    async def slow_sessions():
        writes.append(True)
        most.append(len(writes))
        await release.wait()
        async with session() as db:
            yield db
        writes.pop()

    times = ResponseTimes(slow_sessions)
    taken = number_the_minutes(times, monkeypatch)

    async def five_minutes_ended():
        return len(taken) >= 5

    async def three_rows():
        return len(await rows(session)) >= 3

    async with times.running():
        await until(five_minutes_ended)  # the first write is still held
        ended, released = len(taken), datetime.now(timezone.utc).replace(tzinfo=None)
        release.set()
        await until(three_rows)

    first, second, third = (await rows(session))[:3]
    assert max(most) == 1  # one write at a time
    assert first.values == taken[0] and first.values["max_ms"] == 1000.0
    if waiting == 2:  # the oldest minutes that wait are dropped
        assert second.values["max_ms"] >= (ended - 1) * 1000
        assert "response_times_minute_dropped" in caplog.text
    else:  # each minute has its own values and the time of its end
        assert [second.values, third.values] == taken[1:3]
        assert first.observed_at < second.observed_at < third.observed_at <= released


async def test_a_blocked_loop_gives_one_row_for_the_minutes_it_missed(monkeypatch):
    monkeypatch.setattr(module, "INTERVAL_SECONDS", 0.1)
    times = ResponseTimes(None)
    taken = number_the_minutes(times, monkeypatch)

    async def store(values, observed_at):
        pass

    monkeypatch.setattr(times, "store", store)
    async with times.running():
        await asyncio.sleep(0.01)
        time.sleep(1.0)
        await asyncio.sleep(0.02)
        assert 1 <= len(taken) <= 2  # not one for each of the ten that passed


@pytest.mark.invariant
async def test_old_readings_are_removed(monitoring_db):  # noqa: F811
    _, session, factory_id = monitoring_db
    now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    async with session.begin() as db:
        db.add_all(HostReading(factory_id=factory, source_key=key, kind="disk", values=None,
                               observed_at=(now - timedelta(hours=hours)).replace(tzinfo=None))
                   for factory, key, hours in ((factory_id, "old", 49), (factory_id, "recent", 47), (uuid4(), "other", 49)))

    times = ResponseTimes(session)
    await times.store(times.take(), now)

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

    async def store(values, observed_at):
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
