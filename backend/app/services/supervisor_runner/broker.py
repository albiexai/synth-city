"""Controller-host broker. Never registers Mail sessions and never adopts an arbitrary process.

The deployed entry point only reconciles; launch/stop are deliberately not exposed by HTTP, CLI or MCP.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.database import ManagedSupervisorRun as Run, SupervisorRunEvent as Event
from . import store
from .monitor import ReconcileMonitor
from .units import Identity, OwnershipUnknown, SystemUnits, UnitMonitor


def recorded(run: Run) -> Identity | None:
    if run.boot_id is None or run.pid is None or run.start_ticks is None:
        return None
    return Identity(run.boot_id, run.pid, run.start_ticks, run.unit)


class Broker:
    def __init__(self, sessions: async_sessionmaker, units: UnitMonitor | ReconcileMonitor):
        self.sessions, self.units = sessions, units

    async def launch(self, *, request_key: UUID, actor_id: int, bindings: dict[int, tuple[str, int]],
                     checkout: Path, harness: str, model: str | None = None, effort: str | None = None) -> str:
        """Private handoff for a trusted future launcher. The reconciliation service cannot launch."""
        if not isinstance(self.units, SystemUnits):
            raise PermissionError('managed_launch_disabled')
        spec = dict(checkout=str(checkout), harness=harness, model=model, effort=effort,
                    bindings={str(t): {'key': k, 'version': v} for t, (k, v) in bindings.items()})
        # A lost response is replayable even if the checkout no longer exists.
        async with self.sessions() as db:
            old = await db.scalar(select(Run).where(Run.request_key == str(request_key)))
            if old:
                if old.actor_id != actor_id or old.specification != spec:
                    raise store.Conflict('request_key_conflict')
                return old.run_id
        self.units.prepare(checkout, harness, model, effort)
        async with self.sessions() as db:
            reservation = await store.reserve(db, request_key, actor_id, spec)
            run_id = reservation.run.run_id
        if reservation.report_token is not None:
            # Never repeat StartTransientUnit, not even after a timeout or broker restart.
            # A committed reservation without a provable outcome remains occupied.
            try:
                await asyncio.to_thread(self.units.start, run_id, spec, reservation.report_token)
            finally:
                await self.reconcile(run_id)
        return run_id

    async def reconcile(self, run_id: str) -> None:
        async with self.sessions() as db:
            run = await db.get(Run, run_id)
            if run is None or run.ended_at is not None:
                return
            identity = recorded(run)
            try:
                if run.state == 'draining':
                    # Only a durable, witnessed child exit authorizes this transition. Missing PID alone never does.
                    if await asyncio.to_thread(self.units.gone, run_id):
                        await store.transition(db, run, 'exited', ended_at=datetime.utcnow())
                    else:
                        await asyncio.to_thread(self.units.retire, run_id, identity)
                    return
                snap = await asyncio.to_thread(self.units.snapshot, run_id, identity)
                if snap.identity.boot_id != run.boot_id or snap.identity.unit != run.unit:
                    raise OwnershipUnknown('reserved host or unit changed')
                fields = dict(pid=snap.identity.pid, start_ticks=snap.identity.start_ticks,
                              started_at=run.started_at or datetime.utcnow())
                if snap.exit_code is not None:
                    if await store.transition(db, run, 'draining', exit_code=snap.exit_code, **fields):
                        await asyncio.to_thread(self.units.retire, run_id, snap.identity)
                elif run.state != 'running':
                    await store.transition(db, run, 'running', **fields)
            except OwnershipUnknown:
                # Preserve the last identity (and any positive exit receipt) for subsequent reconciliation.
                if run.state not in ('ownership_unknown', 'draining'):
                    await store.transition(db, run, 'ownership_unknown')

    async def console(self, run_id: str):
        if not isinstance(self.units, UnitMonitor):
            raise PermissionError('reconciliation worker cannot attach')
        async with self.sessions() as db:
            run = await db.get(Run, run_id)
            if not run or run.state != 'running' or not (identity := recorded(run)):
                raise OwnershipUnknown('no verified running harness')
        return await asyncio.to_thread(self.units.snapshot, run_id, identity, tail=True)

    async def stop(self, run_id: str) -> None:
        if not isinstance(self.units, UnitMonitor):
            raise PermissionError('reconciliation worker cannot stop')
        async with self.sessions() as db:
            run = await db.get(Run, run_id)
            if not run or run.state != 'running' or not (identity := recorded(run)):
                raise OwnershipUnknown('no verified running harness')
            db.add(Event(run_id=run_id, event='stop_requested'))
            await db.commit()
            try:
                await asyncio.to_thread(self.units.stop, run_id, identity)
            except OwnershipUnknown:
                await store.transition(db, run, 'ownership_unknown')
                raise
        await self.reconcile(run_id)

    async def reconcile_all(self):
        async with self.sessions() as db:
            ids = (await db.scalars(select(Run.run_id).where(Run.ended_at.is_(None)))).all()
        for run_id in ids:
            await self.reconcile(run_id)
