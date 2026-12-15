"""#2408: the uncovered-Supervisor finding lifecycle and its index repair on a real PostgreSQL server.

Opt-in: set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database (postgresql+asyncpg://...).
Hosted CI has no PostgreSQL server, so it skips these tests; the PR records the local run.
"""
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, _repair_open_findings_index
from app.models.database import AgentTeamPreset, OperationsFinding
from app.services.operations_health_service import record_uncovered_notice, resolve_uncovered_notices

URL = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not URL, reason="Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database"),
]
INDEX = text("SELECT indexdef FROM pg_indexes "
             "WHERE schemaname = current_schema() AND indexname = 'uix_operations_findings_open'")


@pytest_asyncio.fixture
async def engine():
    pytest.importorskip("asyncpg")
    schema = f"t2408_{uuid4().hex}"
    admin = create_async_engine(URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    async with scoped.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield scoped
    finally:
        await scoped.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def _uncovered_team(engine) -> int:
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        team = AgentTeamPreset(name="Uncovered")
        db.add(team)
        await db.commit()
        return team.id


async def _miss(engine, preset_id: int) -> None:
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        assert await record_uncovered_notice(db, preset_id, "auto_merge")
        await db.commit()


async def _episodes(engine) -> list[tuple[str, int]]:
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        rows = await db.scalars(select(OperationsFinding).order_by(OperationsFinding.id))
        return [(row.status, row.occurrences) for row in rows]


async def test_missed_notice_recurs_after_resolution_on_postgresql(engine):
    preset_id = await _uncovered_team(engine)
    await _miss(engine, preset_id)
    await _miss(engine, preset_id)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        await resolve_uncovered_notices(db, preset_id)
        await db.commit()
    await _miss(engine, preset_id)
    assert await _episodes(engine) == [("resolved", 2), ("open", 1)]


async def test_startup_repairs_an_unconditional_index_once(engine):
    preset_id = await _uncovered_team(engine)
    async with engine.begin() as conn:
        await conn.execute(text("DROP INDEX uix_operations_findings_open"))
        await conn.execute(text("CREATE UNIQUE INDEX uix_operations_findings_open ON operations_findings (kind, subject)"))
        assert " WHERE " not in await conn.scalar(INDEX)
    await _miss(engine, preset_id)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        await resolve_uncovered_notices(db, preset_id)
        await db.commit()

    async with engine.begin() as conn:
        await _repair_open_findings_index(conn)
    async with engine.begin() as conn:
        repaired = await conn.scalar(INDEX)
        assert repaired.endswith("WHERE ((status)::text = 'open'::text)")
        assert await conn.scalar(select(func.count()).select_from(OperationsFinding)) == 1

    statements = []
    async with engine.begin() as conn:
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(conn.sync_connection, "before_cursor_execute", listener)
        await _repair_open_findings_index(conn)
        event.remove(conn.sync_connection, "before_cursor_execute", listener)
        assert await conn.scalar(INDEX) == repaired
    assert not [sql for sql in statements if "DROP" in sql or "CREATE" in sql]

    await _miss(engine, preset_id)
    assert await _episodes(engine) == [("resolved", 1), ("open", 1)]
