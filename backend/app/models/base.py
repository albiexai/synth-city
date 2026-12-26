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


def stop_broken_connections_at_once(engine: Engine) -> None:
    """Do not wait when the pool closes a broken connection of aiosqlite (#3185).

    A cancelled statement breaks its connection. SQLAlchemy then waits until the statement ends, and a second
    cancellation interrupts that. The garbage collector closes the connection later, inside any other database call,
    and that call can wait for ever for a thread that has ended.

    ``stop()`` only tells the thread. It finishes the statement and closes the connection, which rolls back.
    """
    engine.dialect.do_terminate = lambda connection: connection.driver_connection.stop()
