"""Durable, SQLite-serialized reservations. No process operation occurs in a DB transaction."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re
import secrets
from uuid import UUID, uuid4

from sqlalchemy import JSON, and_, delete, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (AgentTeamPreset as Team, FactoryContextKey as Key,
    MailExternalActor as Actor, ManagedSupervisorRun as Run, SupervisorReportGrant as Grant,
    SupervisorRunEvent as Event)


class Conflict(Exception):
    status_code = 409

    def __init__(self, code: str, run_id: str | None = None):
        super().__init__(code)
        self.code, self.run_id = code, run_id


@dataclass(frozen=True)
class Reservation:
    run: Run
    # Minted only for the winner, scoped to this actor, run, and reporting endpoint.
    report_token: str | None = field(default=None, repr=False)


def digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def unit_name(run_id: str) -> str:
    return f'synth-supervisor-{UUID(run_id).hex}.service'


def team_match(actor_id, team_id, key, version):
    return select(Team.id).join(Key, and_(Key.key_kind == 'team', Key.numeric_id == Team.id,
        Key.retired_at.is_(None))).where(Team.id == team_id, Team.supervisor_actor_id == actor_id,
        Team.supervisor_binding_version == version, Key.context_key == key).exists()


def binding_fence(actor_id, bindings):
    count = select(func.count()).select_from(Team).where(Team.supervisor_actor_id == actor_id).scalar_subquery()
    return and_(count == len(bindings), *(team_match(actor_id, int(t), b['key'], b['version'])
                                         for t, b in bindings.items()))


async def reserve(db: AsyncSession, request_key: UUID, actor_id: int, spec: dict) -> Reservation:
    """The INSERT is the first DB operation: no read-to-write transaction upgrade or check/spawn gap."""
    bindings = spec['bindings']
    if not bindings or any(not isinstance(t, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', t)
                           or int(t) > 2**63 - 1 for t in bindings):
        raise Conflict('binding_changed')
    run_id, key = str(uuid4()), str(UUID(str(request_key)))
    now = datetime.utcnow()
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    stmt = insert(Run).from_select(['run_id', 'request_key', 'actor_id', 'specification', 'unit', 'boot_id', 'state', 'created_at'],
        select(literal(run_id), literal(key), Actor.id, literal(spec, type_=JSON), literal(unit_name(run_id)),
               literal(boot), literal('reserved'), literal(now)).select_from(Actor).where(Actor.id == actor_id,
               Actor.revoked_at.is_(None), binding_fence(actor_id, bindings))).on_conflict_do_nothing().returning(Run.run_id)
    if await db.scalar(stmt) is not None:
        token = secrets.token_urlsafe(32)
        generation = await db.scalar(select(Actor.token_hash).where(Actor.id == actor_id))
        db.add_all([Grant(run_id=run_id, digest=digest(token), actor_generation=generation),
                    Event(run_id=run_id, event='reserved')])
        await db.commit()
        return Reservation(await db.get(Run, run_id), token)
    existing = await db.scalar(select(Run).where(Run.request_key == key))
    if existing is not None:
        if existing.specification != spec or existing.actor_id != actor_id:
            raise Conflict('request_key_conflict')
        return Reservation(existing)
    valid = await db.scalar(select(Actor.id).where(Actor.id == actor_id, Actor.revoked_at.is_(None),
                                                  binding_fence(actor_id, bindings)))
    if valid is None:
        raise Conflict('binding_changed')
    active = await db.scalar(select(Run.run_id).where(Run.actor_id == actor_id, Run.ended_at.is_(None)))
    raise Conflict('run_active', active)


async def transition(db: AsyncSession, run: Run, state: str, **values) -> bool:
    """CAS on both durable lifecycle and identity; stale reconciliation cannot release a newer reservation."""
    guards = (Run.run_id == run.run_id, Run.state == run.state, Run.ended_at.is_(None),
              Run.unit == run.unit, Run.boot_id == run.boot_id, Run.pid == run.pid, Run.start_ticks == run.start_ticks)
    result = await db.execute(update(Run).where(*guards).values(state=state, **values)
                              .execution_options(synchronize_session=False))
    if result.rowcount == 1:
        db.add(Event(run_id=run.run_id, event=state))
        if state == 'exited':
            await db.execute(delete(Grant).where(Grant.run_id == run.run_id))
    await db.commit()
    return result.rowcount == 1


def report_authority(run_id: str, token_digest: str, team_id: int):
    """Use in the final check-in UPDATE, not just a preliminary authentication read."""
    key = Run.specification['bindings'][str(team_id)]['key'].as_string()
    version = Run.specification['bindings'][str(team_id)]['version'].as_integer()
    return (select(Run.actor_id).select_from(Run).join(Grant, Grant.run_id == Run.run_id)
            .join(Actor, Actor.id == Run.actor_id).where(Run.run_id == run_id, Run.state == 'running',
            Run.ended_at.is_(None), Grant.digest == token_digest, Actor.revoked_at.is_(None),
            Actor.token_hash == Grant.actor_generation, team_match(Run.actor_id, team_id, key, version)))
