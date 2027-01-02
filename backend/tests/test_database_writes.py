"""#3796: a cancelled database call keeps no write lock, and the controller frees itself when writes are blocked."""
import asyncio
import gc
import sqlite3
import time
from functools import partial
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401  (registers the tables)
from app.models.base import Base, configure_sqlite_connection, stop_broken_connections_at_once
from app.services import database_writes as writes_module
from app.services.database_writes import DatabaseWrites, try_to_write
from app.services.host_response_times import ResponseTimes
from app.services.instance_identity import install_factory_instance
from mcp_shim.mail_call_counts import MailCallReport

pytestmark = pytest.mark.asyncio


def can_write(path) -> bool:
    """A second connection writes at once, without a wait for the lock."""
    other = sqlite3.connect(path, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        return True
    except sqlite3.OperationalError as error:
        assert error.sqlite_errorname.startswith("SQLITE_BUSY"), error
        return False
    finally:
        other.close()


async def until(condition, seconds=5.0) -> bool:
    limit = time.monotonic() + seconds
    while not (done := condition()) and time.monotonic() < limit:
        await asyncio.sleep(0.01)
    return done


def file_engine(path, **options):
    """As the engine of the application."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", **options)
    stop_broken_connections_at_once(engine.sync_engine)
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    return engine


@pytest_asyncio.fixture
async def store(tmp_path):
    engine = file_engine(path := tmp_path / "writes.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(text("CREATE TABLE written (n INTEGER)"))
        await install_factory_instance(connection)
    yield path, engine, async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def cancel_at(monkeypatch):
    """Cancel the task at its database calls with these numbers, when the call has ended and nobody read its result.

    That is a slow event loop: the thread of the connection is done, and then the time limit ends.
    """
    def install(*numbers):
        calls = []

        async def execute(connection, function, *args, **kwargs):
            future = asyncio.get_running_loop().create_future()
            connection._tx.put_nowait((future, partial(function, *args, **kwargs)))
            calls.append(str(args[0]) if args else function.__name__)
            if len(calls) in numbers:
                time.sleep(0.01)
                asyncio.current_task().cancel()
            return await future

        monkeypatch.setattr(aiosqlite.Connection, "_execute", execute)
        return calls
    return install


@pytest.fixture
def no_collection():
    """A forgotten cursor stays until a garbage collection, and in a large process that can take many minutes."""
    gc.collect()
    gc.disable()
    yield
    gc.enable()


async def mail_counts(maker, number):
    await ResponseTimes(maker).store_mail_report(MailCallReport(f"{number:032x}", 1, 1, 0))


async def insert_then_read(maker, number):
    async with maker() as db:
        await db.execute(text("INSERT INTO written VALUES (:n)"), {"n": number})
        await db.execute(text("SELECT n FROM written"))
        await db.commit()


@pytest.mark.parametrize("write", [mail_counts, insert_then_read])
@pytest.mark.parametrize("again", [False, True], ids=["once", "and in the rollback"])
async def test_a_cancelled_write_frees_the_database(store, cancel_at, no_collection, write, again):
    """Cancelled at each of its database calls, and again at the next one, which is the rollback."""
    path, _, maker = store
    kept, locked, seen = [], [], set()
    for number in range(1, 60):
        calls = cancel_at(number, *([number + 1] if again else []))
        task = asyncio.create_task(write(maker, number))
        await asyncio.wait({task})
        cancel_at()
        cancelled = task.cancelled()
        kept.append(task)  # a log or another task can hold the error, its traceback and with them the cursor
        if len(calls) < number:
            break
        seen.add(calls[number - 1].split()[0])
        if not await until(partial(can_write, path), 1.0):
            locked.append(calls[number - 1])
            gc.collect()
    assert not locked
    assert {"INSERT", "fetchall", "commit"} <= seen and not cancelled  # the last round ended without a cancellation


async def test_a_cancelled_wait_for_the_lock_writes_nothing_and_ends(store):
    """The statement still waits for another writer. When that ends, the write is taken back and the lock is free."""
    path, _, maker = store
    other = sqlite3.connect(path)
    other.execute("BEGIN IMMEDIATE")
    task = asyncio.create_task(insert_then_read(maker, 1))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    assert task.cancelled()  # nobody waits for the thread
    other.rollback()
    other.close()
    assert await until(partial(can_write, path))
    async with maker() as db:
        assert (await db.scalars(text("SELECT n FROM written"))).all() == []


async def test_a_rollback_that_fails_still_closes_the_connection(store, cancel_at):
    path, _, _ = store
    refused, threads = [], []

    class Refuses(sqlite3.Connection):
        def rollback(self):
            if threads:
                refused.append(self.in_transaction)
                raise sqlite3.OperationalError("disk I/O error")
            super().rollback()

    engine = file_engine(path, connect_args={"factory": Refuses})
    await insert_then_read(async_sessionmaker(engine), 1)
    event.listen(engine.sync_engine, "checkout", lambda connection, *_: threads.append(connection.driver_connection._thread))
    calls = cancel_at(2)
    task = asyncio.create_task(insert_then_read(async_sessionmaker(engine), 2))
    await asyncio.wait({task})
    cancel_at()
    assert task.cancelled() and calls[1].startswith("INSERT") and threads
    assert await until(lambda: not threads[0].is_alive()) and refused == [True]
    assert can_write(path)
    await engine.dispose()


# ---- the controller frees itself ----

@pytest_asyncio.fixture
async def watch(store, monkeypatch):
    """The rounds run only when the test asks for one, on its own clock."""
    path, engine, maker = store
    monkeypatch.setattr(writes_module, "PROBE_SECONDS", 0)
    now = SimpleNamespace(seconds=1000.0)
    writes = DatabaseWrites(engine.sync_engine, clock=lambda: now.seconds)

    async def rounds(seconds):
        """A round every ten seconds, and the last one at the end of this time."""
        for _ in range(int(seconds // 10)):
            now.seconds += 10
            await writes.round()

    async with writes.running():
        yield SimpleNamespace(writes=writes, path=path, engine=engine, maker=maker, rounds=rounds, now=now)


async def written(maker) -> list[int]:
    async with maker() as db:
        return list(await db.scalars(text("SELECT n FROM written ORDER BY n")))


async def test_blocked_writes_show_after_a_minute_and_one_success_ends_it(watch, monkeypatch):
    from app.services import operations_health_service as health_module

    async def findings():
        return {"health": "ok", "reasons": [], "open_findings": 0}

    service = health_module.OperationsHealthService()
    monkeypatch.setattr(service, "_bounded_findings_health", findings)
    monkeypatch.setattr(writes_module, "database_writes", watch.writes)
    shown = lambda health: "database_writes_blocked" in health["reasons"] and health["health"] == "degraded"  # noqa: E731
    other = sqlite3.connect(watch.path)  # not of the controller: it is only reported
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO written VALUES (7)")
    await watch.rounds(60)  # the first failure and 50 seconds after it
    assert not watch.writes.blocked and not shown(await service.health())
    other.commit()
    await watch.rounds(10)
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO written VALUES (8)")
    await watch.rounds(60)
    assert not watch.writes.blocked  # the success began a new minute
    await watch.rounds(600)
    assert watch.writes.blocked and shown(await service.health())
    other.commit()  # its transaction was never touched
    other.close()
    await watch.rounds(10)
    assert not watch.writes.blocked and not shown(await service.health())
    assert await written(watch.maker) == [7, 8]


@pytest.mark.parametrize("use", ["idle", "busy"])
async def test_an_old_own_write_is_closed_and_cannot_commit(watch, use):
    """Idle, or in the middle of a statement. Its owner gets an error at the next use, so no part of its work stays."""
    async with watch.maker() as db:
        await db.execute(text("INSERT INTO written VALUES (1)"))
        await watch.rounds(60)
        assert not watch.writes.blocked and (await db.execute(text("SELECT n FROM written"))).all() == [(1,)]
        statement = asyncio.create_task(db.execute(text(
            "INSERT INTO written WITH RECURSIVE c(n) AS (SELECT 2 UNION ALL SELECT n + 1 FROM c WHERE n < 2000000) "
            "SELECT n FROM c"))) if use == "busy" else None
        await asyncio.sleep(0.05)
        await watch.rounds(10)
        if statement:
            await asyncio.wait({statement})
            assert statement.exception() is not None
        with pytest.raises(PendingRollbackError):
            await db.execute(text("INSERT INTO written VALUES (3)"))
        with pytest.raises(PendingRollbackError):
            await db.commit()
        await db.rollback()
        await db.execute(text("INSERT INTO written VALUES (4)"))  # the session works again, from the start
        await db.commit()
    await watch.rounds(10)
    assert not watch.writes.blocked and await written(watch.maker) == [4]


async def test_only_a_proven_old_write_is_closed(watch):
    """Open beside the writer: a read, a write that failed, and a write that is younger than a minute."""
    async with watch.maker() as reader, watch.maker() as refused, watch.maker() as writer:
        await reader.execute(text("BEGIN"))
        assert (await reader.execute(text("SELECT n FROM written"))).all() == []
        await watch.rounds(10)
        other = sqlite3.connect(watch.path)
        other.execute("BEGIN IMMEDIATE")
        await refused.execute(text("PRAGMA busy_timeout=0"))
        with pytest.raises(Exception, match="locked"):
            await refused.execute(text("INSERT INTO written VALUES (1)"))
        await watch.rounds(50)
        other.rollback()
        other.close()
        await writer.execute(text("INSERT INTO written VALUES (2)"))  # the lock goes from one to the other
        await watch.rounds(50)
        assert watch.writes.blocked
        await writer.commit()  # 50 seconds old, so it was left alone
        assert (await reader.execute(text("SELECT n FROM written"))).all() == []  # still its first view
        await refused.rollback()
    assert await written(watch.maker) == [2]


async def test_each_transaction_has_its_own_age(watch):
    """A session that commits often is never old, also when it ends a transaction with a statement."""
    async with watch.maker() as db:
        for number in range(1, 9):
            await db.execute(text("INSERT INTO written VALUES (:n)"), {"n": number})
            await watch.rounds(20)
            await (db.commit() if number % 2 else db.execute(text("COMMIT")))
        assert not watch.writes.blocked
    assert await written(watch.maker) == list(range(1, 9))


async def test_a_released_savepoint_ends_the_age_only_when_it_saved_the_work(watch):
    """SQLite saves the work at the release when the savepoint began the transaction, and no commit event tells that."""
    async with watch.maker() as db:
        async with db.begin_nested():
            await db.execute(text("INSERT INTO written VALUES (1)"))
        assert can_write(watch.path) and await written(watch.maker) == [1]
        other = sqlite3.connect(watch.path)
        other.execute("BEGIN IMMEDIATE")
        await watch.rounds(80)
        other.rollback()
        other.close()
        await db.execute(text("INSERT INTO written VALUES (2)"))  # a new transaction of the same session
        await watch.rounds(10)
        assert watch.writes.blocked
        await db.commit()
        await watch.rounds(10)

        await db.execute(text("INSERT INTO written VALUES (3)"))  # this one began before its savepoint
        async with db.begin_nested():
            await db.execute(text("INSERT INTO written VALUES (4)"))
        await watch.rounds(70)
        with pytest.raises(PendingRollbackError):
            await db.commit()
    assert await written(watch.maker) == [1, 2]


async def test_a_forgotten_connection_is_collected(watch, no_collection):
    def forget():
        connection = sqlite3.connect(watch.path)
        cursor = connection.execute("INSERT INTO written VALUES (1) RETURNING n")
        connection.close()
        circle = [cursor]
        circle.append(circle)

    forget()
    assert not can_write(watch.path)
    await watch.rounds(70)
    assert can_write(watch.path) and not watch.writes.blocked


async def test_an_error_that_is_no_lock_is_reported_and_closes_nothing(watch, monkeypatch):
    error = sqlite3.OperationalError("attempt to write a readonly database")
    error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_READONLY, "SQLITE_READONLY"
    monkeypatch.setattr(watch.writes, "_probe", lambda path: error)
    async with watch.maker() as db:
        await db.execute(text("INSERT INTO written VALUES (1)"))
        await watch.rounds(200)
        assert watch.writes.blocked
        await db.commit()
    assert await written(watch.maker) == [1]


async def test_the_probe_changes_nothing_and_creates_no_file(store, tmp_path):
    path, _, maker = store
    assert try_to_write(str(path)) is None and await written(maker) == []
    assert isinstance(try_to_write(str(tmp_path / "missing.db")), sqlite3.OperationalError)
    assert not (tmp_path / "missing.db").exists()


async def test_the_rounds_run_until_the_stop_and_survive_an_error(store, monkeypatch, caplog):
    _, engine, _ = store
    monkeypatch.setattr(writes_module, "ROUND_SECONDS", 0.01)
    probes = []

    def probe(path):
        probes.append(path)
        if len(probes) == 1:
            raise RuntimeError("unexpected")

    writes = DatabaseWrites(engine.sync_engine, probe=probe)
    async with writes.running():
        assert await until(lambda: len(probes) > 2)
    count = len(probes)
    await asyncio.sleep(0.05)
    assert len(probes) == count and "database_writes_round_failed" in caplog.text
    assert not engine.sync_engine.dispatch.after_cursor_execute and not engine.sync_engine.dispatch.commit


@pytest.mark.parametrize("url", ["sqlite+aiosqlite://", "sqlite+aiosqlite:///:memory:",
                                 "sqlite+aiosqlite:///file:shared?mode=memory&cache=shared&uri=true"])
async def test_a_database_in_memory_is_not_watched(url, monkeypatch):
    monkeypatch.setattr(writes_module, "ROUND_SECONDS", 0)
    engine, probes = create_async_engine(url), []
    async with DatabaseWrites(engine.sync_engine, probe=probes.append).running():
        await asyncio.sleep(0.05)
    assert not probes
    await engine.dispose()
