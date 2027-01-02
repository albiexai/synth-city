"""Shared ORM metadata and SQLite policy, independent of controller startup/migrations."""
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for all database models."""


# WAL permits overlapping readers and a writer, not concurrent writers.
SQLITE_BUSY_TIMEOUT_MS = 15000


def configure_sqlite_connection(dbapi_conn, busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS) -> None:
    cur = dbapi_conn.cursor()
    try:
        cur.execute('PRAGMA journal_mode=WAL')
        cur.execute('PRAGMA synchronous=NORMAL')
        cur.execute('PRAGMA foreign_keys=ON')
        cur.execute(f'PRAGMA busy_timeout={int(busy_timeout_ms)}')
    finally:
        cur.close()


def _roll_back_and_stop(connection) -> None:
    driver = connection.driver_connection
    # A closed connection with a statement whose rows are not all read lives on in SQLite, with its transaction and the
    # write lock, until the cursor is gone (#3796). A rollback ends both. It runs in the thread of the connection, after
    # the statement in progress. If it fails, the thread goes on and closes the connection.
    driver._tx.put_nowait((None, lambda: driver._conn.rollback()))
    driver.stop()


def stop_broken_connections_at_once(engine: Engine) -> None:
    """Do not wait when the pool closes a broken connection of aiosqlite (#3185).

    A cancelled statement breaks its connection. SQLAlchemy then waits until the statement ends, and a second
    cancellation interrupts that. The garbage collector closes the connection later, inside any other database call,
    and that call can wait for ever for a thread that has ended.
    This only tells the thread. It finishes the statement, rolls back and closes the connection.
    """
    engine.dialect.do_terminate = _roll_back_and_stop
