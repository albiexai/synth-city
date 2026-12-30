"""Shared ORM metadata and SQLite policy, independent of controller startup/migrations."""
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
