"""Run the persistent recovery worker after the controller's database migration.

No listener and no launch or signal command. Terminating this process leaves run units alone.
"""
import asyncio
import os
from pathlib import Path
import signal


def checked_database_url():
    """Validate before opening SQLite. Never create a database or adopt another UID's file set."""
    uid = os.geteuid()
    if uid == 0:
        raise SystemExit('refusing database access as root; run as the controller account')
    from sqlalchemy.engine import make_url, URL
    from sqlalchemy.exc import ArgumentError
    try:
        url = make_url(os.environ.get('DATABASE_URL', ''))
    except ArgumentError:
        raise SystemExit('explicit absolute SQLite DATABASE_URL required') from None
    if url.drivername != 'sqlite+aiosqlite' or not url.database or url.host or url.query:
        raise SystemExit('explicit absolute SQLite DATABASE_URL required')
    path = Path(url.database)
    if not path.is_absolute():
        raise SystemExit('absolute database path required')
    if not path.parent.is_dir() or path.parent.stat().st_uid != uid:
        raise SystemExit('database directory must be owned by the controller account')
    if not path.is_file() or path != path.resolve() or path.stat().st_uid != uid:
        raise SystemExit('expected an existing controller-owned database at its canonical path')
    # mode=rw refuses a disappeared database even between validation and the first poll.
    return URL.create('sqlite+aiosqlite', database=path.as_uri(), query={'uri': 'true', 'mode': 'rw'})


async def main():
    url = checked_database_url()
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.models.base import configure_sqlite_connection
    from .broker import Broker
    from .monitor import ReconcileMonitor

    # Do not import app.database: migration/bootstrap belongs exclusively to controller startup.
    engine = create_async_engine(url, hide_parameters=True)
    event.listen(engine.sync_engine, 'connect', lambda conn, _: configure_sqlite_connection(conn))

    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, done.set)
    broker = Broker(async_sessionmaker(engine, expire_on_commit=False), ReconcileMonitor())
    try:
        while not done.is_set():
            await broker.reconcile_all()
            try:
                await asyncio.wait_for(done.wait(), timeout=5)
            except TimeoutError:
                pass
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
