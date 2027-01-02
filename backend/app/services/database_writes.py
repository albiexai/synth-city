"""Writes that stay blocked are visible in the health view, and the controller frees its own lock (#3796).

SQLite has one writer. A connection that keeps the lock stops every write of the controller, until somebody frees it.
Only for a database in a SQLite file.
"""
import asyncio
import gc
import logging
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine

from app.database import engine as application_engine

logger = logging.getLogger(__name__)

HEALTH_REASON = "database_writes_blocked"
ROUND_SECONDS = 10.0
PROBE_SECONDS = 2.0  # how long one probe waits for the lock
BLOCKED_SECONDS = 60.0  # without one write; and the age from which an own write transaction may be closed
COLLECT_SECONDS = 60.0  # a garbage collection can stop the controller for seconds
_WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE")
_BUSY_CODES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def try_to_write(path: str) -> sqlite3.Error | None:
    """Take the write lock for a moment. It changes nothing and creates no file.

    So it finds a lock, or a database that cannot be opened or only read. It does not find a full disk: that stops a
    write only when the file has to grow, and the levels of the host report it.
    """
    try:
        with closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=rw", uri=True, timeout=PROBE_SECONDS,
                                     isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
    except sqlite3.Error as error:
        return error
    return None


def _in_transaction(connection: Connection) -> bool:
    if connection.closed or connection.invalidated:
        return False
    try:
        return connection.connection.driver_connection.in_transaction
    except ValueError:  # the driver has closed it
        return False


class DatabaseWrites:
    def __init__(self, engine: Engine, *, probe: Callable[[str], sqlite3.Error | None] = try_to_write,
                 clock: Callable[[], float] = monotonic) -> None:
        self._engine, self._probe, self._clock = engine, probe, clock
        self._reset()

    def _reset(self) -> None:
        # When the first write of its open transaction succeeded. From then on the connection has the write lock.
        self._wrote_at: WeakKeyDictionary[Connection, float] = WeakKeyDictionary()
        self._failing_since: float | None = None
        self._collected_at: float | None = None
        self._busy = False
        self.blocked = False  # for the health view

    def _after_statement(self, connection, _cursor, statement, _parameters, _context, _many) -> None:
        start = statement.lstrip()[:16].upper()
        if start.startswith(_WRITES):
            self._wrote_at.setdefault(connection, self._clock())
        elif start.startswith("ROLLBACK") and not start.startswith("ROLLBACK TO"):
            self._rolled_back(connection)
        # No event tells of a COMMIT statement, or of the release of a savepoint that began the transaction.
        if connection in self._wrote_at and not _in_transaction(connection):
            self._committed(connection)

    def _committed(self, connection) -> None:
        if self._wrote_at.pop(connection, None) is not None and not self.blocked:
            self._failing_since = None  # an own write got through between two rounds

    def _rolled_back(self, connection) -> None:
        self._wrote_at.pop(connection, None)

    async def _write_works(self) -> bool:
        error = await asyncio.to_thread(self._probe, self._engine.url.database)
        now = self._clock()
        if error is None:
            if self.blocked:
                logger.warning("database_writes_work_again blocked_seconds=%d", now - self._failing_since)
            self._failing_since, self._collected_at, self.blocked = None, None, False
            return True
        if self._failing_since is None:
            self._failing_since = now
        if not self.blocked and now - self._failing_since >= BLOCKED_SECONDS:
            self.blocked = True
            logger.error("database_writes_blocked sqlite_name=%s", getattr(error, "sqlite_errorname", None))
        # Any other error, such as a read-only database, is not a lock: then there is nothing to free.
        self._busy = (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in _BUSY_CODES
        return False

    def _next_to_close(self) -> tuple[Connection, float] | None:
        """The oldest own transaction that proved a write at least ``BLOCKED_SECONDS`` ago and is still open."""
        now = self._clock()
        found = [(wrote_at, connection) for connection, wrote_at in list(self._wrote_at.items())
                 if now - wrote_at >= BLOCKED_SECONDS and _in_transaction(connection)]
        if not found:
            return None
        wrote_at, connection = min(found, key=lambda pair: pair[0])
        return connection, now - wrote_at

    async def round(self) -> None:
        if await self._write_works() or not self.blocked or not self._busy:
            return
        if self._collected_at is None or self._clock() - self._collected_at >= COLLECT_SECONDS:
            self._collected_at = self._clock()
            gc.collect()  # a connection that nobody can reach any more ends with its cursor
            if await self._write_works():
                return
        while oldest := self._next_to_close():
            connection, age = oldest
            self._wrote_at.pop(connection, None)
            # Not only a rollback: its owner would go on and commit the rest of its work. Now each use of it fails.
            connection.invalidate()
            logger.error("database_writes_transaction_closed age_seconds=%d", age)
            if await self._write_works():
                return

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(ROUND_SECONDS)
            try:
                await self.round()
            except Exception:
                logger.exception("database_writes_round_failed")

    @asynccontextmanager
    async def running(self):
        database = self._engine.url.database
        if self._engine.dialect.name != "sqlite" or not database or database.startswith((":memory:", "file:")):
            yield
            return
        self._reset()
        listeners = (("after_cursor_execute", self._after_statement), ("commit", self._committed),
                     ("rollback", self._rolled_back))
        for name, listener in listeners:
            event.listen(self._engine, name, listener)
        task = asyncio.create_task(self._run(), name="database-writes")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            for name, listener in listeners:
                event.remove(self._engine, name, listener)
            self._reset()


database_writes = DatabaseWrites(application_engine.sync_engine)
