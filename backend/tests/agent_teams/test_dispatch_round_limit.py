"""#3185: a dispatch round always ends, and a round that does not end is visible."""
from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, engine
from app.models.base import stop_broken_connections_at_once
from app.models.database import AgentTeamPreset, MailMessage, OperationsFinding, TeamGithubScope
from app.services import github_dispatch_scheduler as scheduler_module
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.operations_health_service import DISPATCH_ROUND_OVERDUE, POLL_ROLLED_BACK, operations_health_service

pytestmark = pytest.mark.asyncio
LIMITED = GithubRateLimited(datetime(2030, 1, 1), httpx.Request("GET", "https://api.github.com/"))


def _no_short_limit(monkeypatch):
    """For the healthy round that follows: a slow machine must not reach the short limit of the hung one."""
    monkeypatch.setattr(scheduler_module, "ROUND_LIMIT_SECONDS", 30)


async def _ends(work, seconds=8):
    """The result of the work. A hang fails the test and does not stop the test run."""
    task = asyncio.ensure_future(work)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if not done:
        task.cancel()
        pytest.fail("it never ended")
    return task.result()


@pytest_asyncio.fixture(params=[True])
async def store(tmp_path, monkeypatch, request):
    """A database file as in production. ``block()`` in a statement waits until ``release`` is set."""
    # One case waits for the lock after the round limit. The driver's five seconds leave a slow machine too little time.
    own = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'round.db'}", connect_args={"timeout": 2})
    release, running = threading.Event(), threading.Event()

    @event.listens_for(own.sync_engine, "connect")
    def add_block(connection, _):
        connection.run_async(lambda driver: driver.create_function(
            "block", 0, lambda: running.set() or release.wait(20)))

    if request.param:
        stop_broken_connections_at_once(own.sync_engine)
    async with own.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE written (n INTEGER)"))
    maker = async_sessionmaker(own, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(scheduler_module, "AsyncSessionLocal", maker)
    monkeypatch.setattr(operations_health_service, "_session", maker)
    yield SimpleNamespace(engine=own, maker=maker, release=release, running=running)
    release.set()
    asyncio.ensure_future(own.dispose())
    for _ in range(50):  # after a failure, a task can hang again while it is cancelled, and that would hold the run
        if not (left := asyncio.all_tasks() - {asyncio.current_task()}):
            break
        await asyncio.wait(left, timeout=0.2)
        for task in left:
            task.cancel()


async def _cancel_twice(store):
    """What two limits do that end in the same slow statement: the second one stops the clean-up of the first."""
    async def write():
        async with store.maker() as db:
            await db.execute(text("INSERT INTO written SELECT block()"))

    task = asyncio.create_task(write())
    while not store.running.is_set():
        await asyncio.sleep(0.01)
    for _ in range(2):
        task.cancel()
        await asyncio.wait({task}, timeout=0.2)
    assert task.done() and (task.cancelled() or task.exception())


async def _next_session(store):
    """The garbage collector can run inside any database call."""
    async with store.maker() as db:
        await db.run_sync(lambda _: gc.collect())
        return await db.scalar(text("SELECT 2"))


@pytest.fixture
def collected_later():
    """The broken connection is collected in the next session. A log record that pytest keeps would hold it."""
    gc.collect()
    gc.disable()
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)
    gc.enable()


@pytest.mark.invariant
async def test_a_statement_cancelled_twice_does_not_stop_the_next_session(store, collected_later):
    await _cancel_twice(store)
    assert await _ends(_next_session(store)) == 2  # the slow statement still runs
    assert store.engine.pool.checkedout() == 0
    store.release.set()
    async with store.maker() as db:  # the cancelled write is gone, and so is its lock
        await _ends(db.execute(text("INSERT INTO written VALUES (7)")))
        assert (await db.scalars(text("SELECT n FROM written"))).all() == [7]
    assert engine.sync_engine.dialect.do_terminate.__module__ == "app.models.base"  # the application has it too


async def _findings(store, kind):
    async with store.maker() as db:
        return (await db.scalars(select(OperationsFinding).filter_by(kind=kind, status="open"))).all()


def _scheduler(monkeypatch, rounds):
    """A scheduler whose rounds do ``rounds`` one after the other."""
    service = GithubDispatchScheduler(interval_seconds=0.001)  # so that only the limit in seconds counts
    work = iter(rounds)

    monkeypatch.setattr(service, "run_repo_once", lambda db, owner, repo: next(work)(db))
    monkeypatch.setattr(service, "sync_jobs", AsyncMock())
    return service


@pytest.mark.invariant
@pytest.mark.parametrize("dropped, returns", [(0, False), (2, False), (1, True)],
                         ids=["ends when cancelled", "drops two cancellations", "drops one and goes on"])
async def test_a_round_that_hangs_ends_at_the_limit_and_the_next_one_runs(store, monkeypatch, dropped, returns):
    monkeypatch.setattr(scheduler_module, "ROUND_LIMIT_SECONDS", 0.5)
    monkeypatch.setattr(scheduler_module, "CANCEL_AGAIN_SECONDS", 0.1)

    async def hangs(db):
        scheduler_module._poll_stage.set("verification")
        await db.execute(text("INSERT INTO written VALUES (1)"))
        for _ in range(dropped):
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
            scheduler_module._poll_stage.set("a later stage")
        if not returns:
            await asyncio.Event().wait()

    success = AsyncMock(wraps=operations_health_service.record_poll_success)
    monkeypatch.setattr(operations_health_service, "record_poll_success", success)
    service = _scheduler(monkeypatch, [hangs, lambda db: asyncio.sleep(0.1)])  # the second one is slow and healthy
    await _ends(service.run_repo_job("o", "r"))
    assert success.await_count == service.sync_jobs.await_count == 0
    [finding] = await _findings(store, POLL_ROLLED_BACK)
    assert "in verification (TimeoutError)" in finding.detail
    _no_short_limit(monkeypatch)
    await _ends(service.run_repo_job("o", "r"))
    async with store.maker() as db:
        assert (await db.scalars(text("SELECT n FROM written"))).all() == []  # the hung round is rolled back
    assert await _findings(store, POLL_ROLLED_BACK) == []


@pytest.mark.invariant
@pytest.mark.parametrize("store, own", [(True, True), (False, True), (False, False)], indirect=["store"],
                         ids=["its own", "its own, driver's clean-up", "another one, driver's clean-up"])
async def test_the_limit_ends_a_round_that_waits_for_a_broken_connection(store, own, monkeypatch, collected_later):
    monkeypatch.setattr(scheduler_module, "ROUND_LIMIT_SECONDS", 1.5)
    monkeypatch.setattr(scheduler_module, "CANCEL_AGAIN_SECONDS", 0.2)

    async def waits(db):
        if own:  # the clean-up after the limit is for the connection that broke
            await db.execute(text("SELECT block()"))
        await _cancel_twice(store)
        await _next_session(store)

    service = _scheduler(monkeypatch, [waits, healthy := AsyncMock()])
    await _ends(service.run_repo_job("o", "r"))
    assert store.running.is_set() and not store.release.is_set()  # it did not wait for the statement
    store.release.set()
    _no_short_limit(monkeypatch)
    await _ends(service.run_repo_job("o", "r"))
    assert healthy.await_count == 1


@pytest.mark.invariant
async def test_the_limit_follows_a_long_interval():
    assert [GithubDispatchScheduler(interval_seconds=n)._round_limit() for n in (60, 120, 600)] == [1800, 1800, 9000]


@pytest.mark.invariant
async def test_a_failure_record_that_hangs_does_not_hold_the_round(store, monkeypatch):
    monkeypatch.setattr(scheduler_module, "RECORD_LIMIT_SECONDS", 0.2)
    monkeypatch.setattr(operations_health_service, "record_poll_failure", lambda *_: asyncio.Event().wait())
    service = _scheduler(monkeypatch, [AsyncMock(side_effect=RuntimeError("broken")), healthy := AsyncMock()])
    with pytest.raises(TimeoutError):
        await _ends(service.run_repo_job("o", "r"))
    await _ends(service.run_repo_job("o", "r"))
    assert healthy.await_count == 1


@pytest_asyncio.fixture
async def polled(store, monkeypatch):
    """A started scheduler that polls ``o/r`` for a team with a Supervisor, and its clock. No job runs in a test."""
    async with store.maker() as db:
        team = AgentTeamPreset(name="T", autonomy_enabled=True, supervisor_actor_id=6)
        db.add(team)
        await db.flush()
        db.add(TeamGithubScope(preset_id=team.id, repo_owner="o", repo_name="r", repo_path="/tmp/r", enabled=True))
        await db.commit()
    clock = SimpleNamespace(now=1000.0)
    service = GithubDispatchScheduler(interval_seconds=3600)
    monkeypatch.setattr(service, "_clock", lambda: clock.now)
    await service.start()
    yield service, clock
    await service.shutdown()


@pytest.mark.invariant
@pytest.mark.parametrize("error", [None, RuntimeError("broken"), LIMITED],
                         ids=["a good round", "a failed round", "a rate limit"])
async def test_a_round_that_does_not_end_is_a_finding_until_one_ends(store, polled, monkeypatch, error):
    service, clock = polled
    check = service.scheduler.get_job("github-dispatch-watch").func  # a job of its own: a hung round cannot report itself
    monkeypatch.setattr(service, "run_repo_once", AsyncMock(side_effect=error))
    clock.now += 3 * 3600
    await check()
    assert await _findings(store, DISPATCH_ROUND_OVERDUE) == []
    clock.now += 1
    await check()
    await check()
    [finding] = await _findings(store, DISPATCH_ROUND_OVERDUE)
    assert "has ended since the polling started at" in finding.detail and finding.subject == "repo:o/r"
    async with store.maker() as db:
        assert (await db.scalars(select(MailMessage))).one().payload["supervisor_actor_id"] == 6

    await service.run_repo_job("o", "r")
    ended = service._rounds["github-dispatch:o/r"].at
    await check()
    assert await _findings(store, DISPATCH_ROUND_OVERDUE) == []
    clock.now += 3 * 3600 + 1
    await check()
    [finding] = await _findings(store, DISPATCH_ROUND_OVERDUE)
    assert f"The last one ended at {ended:%Y-%m-%d %H:%M:%S} UTC" in finding.detail


async def test_an_overdue_finding_stays_after_a_restart_and_goes_when_the_polling_stops(store, polled):
    service, clock = polled
    clock.now += 3 * 3600 + 1
    await service.check_rounds()
    restarted = GithubDispatchScheduler(interval_seconds=3600)
    async with store.maker() as db:
        await restarted.sync_jobs(db)
    await restarted.check_rounds()
    assert len(await _findings(store, DISPATCH_ROUND_OVERDUE)) == 1  # nothing has ended yet

    async with store.maker() as db:
        (await db.scalars(select(TeamGithubScope))).one().enabled = False
        await db.commit()
        await restarted.sync_jobs(db)
    await restarted.check_rounds()
    assert await _findings(store, DISPATCH_ROUND_OVERDUE) == []
