"""Run the persistent recovery worker after the controller's database migration.

No listener and no launch or signal command. Terminating this process leaves run units alone.
"""
import asyncio
import os
import signal



async def main():
    if os.geteuid() != 0:
        raise SystemExit('system broker account required for private console access')
    if not os.environ.get('DATABASE_URL'):
        raise SystemExit('explicit controller DATABASE_URL required')
    from app.database import AsyncSessionLocal, engine
    from .broker import Broker
    from .units import UnitMonitor

    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, done.set)
    broker = Broker(AsyncSessionLocal, UnitMonitor())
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
