"""Reservation and release invariants across independent controller DB sessions."""
import asyncio
from datetime import datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.database import Base
from app.models.database import (
    AgentTeamPreset as Team,
    FactoryContextKey as Key,
    MailExternalActor as Actor,
    ManagedSupervisorRun as Run,
    SupervisorReportGrant as Grant,
    SupervisorRunEvent as Event,
)
from app.services.supervisor_runner import store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


def specification(*teams):
    return {
        'bindings': {str(i): {'key': f'team-{i}', 'version': 3} for i in teams},
        'checkout': '/work/project', 'harness': 'claude', 'model': None, 'effort': None,
    }


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "reservation.db"}',
                                 poolclass=NullPool, connect_args={'timeout': 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql('PRAGMA journal_mode=WAL')
            await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in
                                (Actor, Team, Key, Run, Grant, Event)])
        async with factory.begin() as db:
            for i in (1, 2):
                db.add(Actor(id=i, actor_key=f'actor-{i}', display_name=f'Actor {i}',
                             token_hash=store.digest(f'disposable-actor-{i}')))
            for team_id, actor_id in [(11, 1), (12, 1), (21, 2)]:
                db.add(Team(id=team_id, name=f'Team {team_id}', supervisor_actor_id=actor_id,
                            supervisor_binding_version=3))
                db.add(Key(key_kind='team', numeric_id=team_id, context_key=f'team-{team_id}'))
        yield factory
    finally:
        await engine.dispose()


async def request(sessions, request_key, spec, actor_id=1):
    async with sessions() as db:
        return await store.reserve(db, request_key, actor_id, spec)


async def race(sessions, requests):
    gate = asyncio.Barrier(len(requests))

    async def contender(request_key, actor_id, spec):
        async with sessions() as db:
            # No shared connection or pool serialization: all contenders hold a
            # distinct connection before any of them can enter reserve().
            await db.connection()
            await gate.wait()
            try:
                return await store.reserve(db, request_key, actor_id, spec)
            except store.Conflict as exc:
                return exc

    return await asyncio.gather(*(contender(*args) for args in requests))


async def test_twenty_identical_requests_converge_and_only_winner_gets_report_token(sessions):
    key, spec = uuid4(), specification(11, 12)
    results = await race(sessions, [(key, 1, spec)] * 20)
    assert all(isinstance(result, store.Reservation) for result in results)
    run_ids = {result.run.run_id for result in results}
    assert len(run_ids) == 1
    run_id = run_ids.pop()
    assert UUID(run_id) != key
    winner, = [result for result in results if result.report_token is not None]
    async with sessions() as db:
        row, = (await db.scalars(select(Run))).all()
        assert (row.run_id, row.actor_id, row.specification) == (run_id, 1, spec)
        assert row.state == 'reserved' and row.ended_at is None
        grant, = (await db.scalars(select(Grant))).all()
        assert (grant.run_id, grant.digest) == (run_id, store.digest(winner.report_token))
        assert (await db.scalars(select(Event.event).where(Event.run_id == run_id))).all() == ['reserved']
    # The winner may have lost its response. A fresh caller cannot obtain a
    # second token/spawn by rearranging the JSON object or its nested mapping.
    replay_spec = dict(reversed(list(spec.items())))
    replay_spec['bindings'] = dict(reversed(list(spec['bindings'].items())))
    replay = await request(sessions, key, replay_spec)
    assert replay.run.run_id == run_id and replay.report_token is None


async def test_distinct_requests_contend_per_actor_not_globally(sessions):
    first, second, unrelated = await race(sessions, [
        (uuid4(), 1, specification(11, 12)), (uuid4(), 1, specification(12, 11)),
        (uuid4(), 2, specification(21)),
    ])
    winner, = [r for r in (first, second) if isinstance(r, store.Reservation)]
    loser, = [r for r in (first, second) if isinstance(r, store.Conflict)]
    assert winner.report_token
    assert (loser.status_code, loser.code, loser.run_id) == (409, 'run_active', winner.run.run_id)
    assert unrelated.report_token and unrelated.run.run_id != winner.run.run_id


@pytest.mark.parametrize('change', [
    {'checkout': '/work/other'}, {'harness': 'codex'}, {'model': 'different'}, {'effort': 'high'},
    {'bindings': specification(11)['bindings']},
])
async def test_request_key_cannot_change_reviewed_payload(sessions, change):
    key, spec = uuid4(), specification(11, 12)
    original = await request(sessions, key, spec)
    with pytest.raises(store.Conflict) as error:
        await request(sessions, key, spec | change)
    assert error.value.code == 'request_key_conflict'
    replay = await request(sessions, key, spec)
    assert replay.run.run_id == original.run.run_id and replay.report_token is None


async def test_request_key_cannot_move_to_another_actor(sessions):
    key = uuid4()
    await request(sessions, key, specification(11, 12))
    with pytest.raises(store.Conflict) as error:
        await request(sessions, key, specification(21), actor_id=2)
    assert error.value.code == 'request_key_conflict'


@pytest.mark.parametrize('review', ['empty', 'omitted', 'foreign', 'same-count-foreign', 'aliased', 'version',
                                    'reused-team-id', 'revoked'])
async def test_stale_review_cannot_reserve_or_mint_reporting_authority(sessions, review):
    spec = specification(11, 12)
    bindings = spec['bindings']
    if review == 'empty':
        bindings.clear()
    elif review == 'omitted':
        del bindings['12']
    elif review in ('foreign', 'same-count-foreign'):
        bindings.update(specification(21)['bindings'])
        if review == 'same-count-foreign':
            del bindings['12']
    elif review == 'aliased':
        del bindings['12']
        bindings['011'] = bindings['11']
    elif review == 'version':
        bindings['12']['version'] -= 1
    elif review == 'reused-team-id':
        # Same id, actor and version after deletion: only the lifetime key distinguishes these teams.
        async with sessions.begin() as db:
            await db.execute(delete(Team).where(Team.id == 12))
            db.add(Team(id=12, name='Replacement', supervisor_actor_id=1, supervisor_binding_version=3))
            db.add(Key(key_kind='team', numeric_id=12, context_key='replacement-lifetime'))
    elif review == 'revoked':
        async with sessions.begin() as db:
            await db.execute(update(Actor).where(Actor.id == 1).values(revoked_at=datetime.utcnow()))
    with pytest.raises(store.Conflict) as error:
        await request(sessions, uuid4(), spec)
    assert (error.value.status_code, error.value.code) == (409, 'binding_changed')
    async with sessions() as db:
        for model in (Run, Grant, Event):
            assert await db.scalar(select(func.count()).select_from(model)) == 0


async def test_reassignment_racing_reservation_fences_the_losing_review(sessions):
    spec = specification(11, 12)
    async with sessions() as owner, sessions() as contender:
        # The writer owns SQLite's write lock; a separate reader may still see
        # the previous binding, but the reservation INSERT must not use it.
        await owner.execute(update(Team).where(Team.id == 12).values(supervisor_actor_id=2,
                                                                    supervisor_binding_version=4))
        writing = asyncio.Event()
        connection = await contender.connection()

        @event.listens_for(connection.sync_connection, 'before_cursor_execute')
        def attempting_write(conn, cursor, statement, params, context, many):
            if context.isinsert:
                writing.set()

        task = asyncio.create_task(store.reserve(contender, uuid4(), 1, spec))
        try:
            await asyncio.wait_for(writing.wait(), timeout=5)
        finally:
            await owner.commit()
            with pytest.raises(store.Conflict) as error:
                await task
        assert error.value.code == 'binding_changed'
    # Both actors can reserve their *new*, exact sets. No stale slot was taken.
    moved = specification(12, 21)
    moved['bindings']['12']['version'] = 4
    a, b = await race(sessions, [(uuid4(), 1, specification(11)), (uuid4(), 2, moved)])
    assert a.report_token and b.report_token and a.run.run_id != b.run.run_id


async def start_run(sessions, key, spec):
    reserved = await request(sessions, key, spec)
    async with sessions() as db:
        assert await store.transition(db, reserved.run, 'running', pid=234, start_ticks=98765,
                                      started_at=datetime.utcnow())
    async with sessions() as db:
        return await db.get(Run, reserved.run.run_id)


@pytest.mark.parametrize(('field', 'other'), [
    ('boot_id', 'previous-boot'), ('pid', 235), ('start_ticks', 98764), ('unit', 'wrong-unit.service'),
])
async def test_no_single_identity_mismatch_can_release_draining_actor(sessions, field, other):
    spec = specification(11, 12)
    running = await start_run(sessions, uuid4(), spec)
    async with sessions() as db:
        assert await store.transition(db, running, 'draining', exit_code=0)
    async with sessions() as db:
        snapshot = await db.get(Run, running.run_id)
    # A detached observation from another broker, not a dirty session-bound row.
    setattr(snapshot, field, other)
    async with sessions() as db:
        assert not await store.transition(db, snapshot, 'exited', ended_at=datetime.utcnow())
    async with sessions() as db:
        live = await db.get(Run, snapshot.run_id)
        assert live.state == 'draining' and live.ended_at is None
        assert await db.get(Grant, live.run_id) is not None
        assert (await db.scalars(select(Event.event).where(Event.run_id == live.run_id)
                                 .order_by(Event.id))).all() == ['reserved', 'running', 'draining']
    with pytest.raises(store.Conflict) as error:
        await request(sessions, uuid4(), spec)
    assert (error.value.code, error.value.run_id) == ('run_active', snapshot.run_id)


async def test_uncertain_ownership_holds_slot_until_matching_confirmed_exit(sessions):
    key, spec = uuid4(), specification(11, 12)
    running = await start_run(sessions, key, spec)
    async with sessions() as db:
        assert await store.transition(db, running, 'ownership_unknown')
    async with sessions() as db:
        assert not await store.transition(db, running, 'draining', exit_code=0)
    with pytest.raises(store.Conflict) as error:
        await request(sessions, uuid4(), spec)
    assert (error.value.code, error.value.run_id) == ('run_active', running.run_id)
    async with sessions() as db:
        unknown = await db.get(Run, running.run_id)
        assert unknown.ended_at is None
        assert (unknown.boot_id, unknown.pid, unknown.start_ticks, unknown.unit) == (
            running.boot_id, running.pid, running.start_ticks, running.unit)
        assert await store.transition(db, unknown, 'draining', exit_code=4)
    async with sessions() as db:
        draining = await db.get(Run, running.run_id)
        assert draining.ended_at is None
        assert await store.transition(db, draining, 'exited', ended_at=datetime.utcnow())
    replacement = await request(sessions, uuid4(), spec)
    assert replacement.report_token and replacement.run.run_id != running.run_id
    replay = await request(sessions, key, spec)
    assert replay.report_token is None
    assert (replay.run.run_id, replay.run.state, replay.run.exit_code) == (running.run_id, 'exited', 4)
    assert replay.run.ended_at is not None
    async with sessions() as db:
        assert await db.get(Grant, running.run_id) is None
        assert await db.get(Grant, replacement.run.run_id) is not None
        assert (await db.scalars(select(Event.event).where(Event.run_id == running.run_id)
                                 .order_by(Event.id))).all() == [
                                     'reserved', 'running', 'ownership_unknown', 'draining', 'exited',
                                 ]
