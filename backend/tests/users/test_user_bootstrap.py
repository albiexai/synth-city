"""The bootstrap identity and its one-time legacy team backfill."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import delete, event, func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings
from app.database import Base, _run_sqlite_compat_migrations
from app.models.database import AgentTeamPreset, FactoryUser, TeamDirector
from app.services.user_bootstrap import bootstrap_user_id, ensure_bootstrap_admin

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@asynccontextmanager
async def _database(tmp_path, *, legacy_teams=()):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'users.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys = ON")

    try:
        async with engine.begin() as conn:
            if legacy_teams:
                await conn.execute(text("""CREATE TABLE agent_team_presets (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_by TEXT,
                    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
                )"""))
                await conn.execute(text("""INSERT INTO agent_team_presets
                    (id, name, created_by, created_at, updated_at)
                    VALUES (:id, :name, 'fixture-client', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""),
                    [{"id": index, "name": name} for index, name in enumerate(legacy_teams, 1)])
            await conn.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()


async def _migrate(engine):
    async with engine.connect() as conn:
        await _run_sqlite_compat_migrations(conn)


async def _directors(engine):
    async with engine.connect() as conn:
        return (await conn.execute(select(TeamDirector.preset_id, TeamDirector.user_id)
                                   .order_by(TeamDirector.preset_id))).all()


async def test_fresh_install_creates_one_bootstrap_admin(tmp_path):
    async with _database(tmp_path) as engine:
        await _migrate(engine)
        async with AsyncSession(engine) as db:
            user = (await db.scalars(select(FactoryUser))).one()
            assert (user.display_name, user.role, user.is_bootstrap, user.github_login, user.removed_at) == (
                "Director", "admin", True, None, None,
            )
        assert await _directors(engine) == []


async def test_upgrade_makes_bootstrap_a_director_of_every_team(tmp_path):
    async with _database(tmp_path, legacy_teams=("one", "two", "three")) as engine:
        await _migrate(engine)
        async with engine.connect() as conn:
            user_id = (await conn.scalars(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))).one()
            original = (await conn.execute(select(AgentTeamPreset.id, AgentTeamPreset.created_by,
                                                  AgentTeamPreset.created_by_user_id)
                                           .order_by(AgentTeamPreset.id))).all()
        assert await _directors(engine) == [(1, user_id), (2, user_id), (3, user_id)]
        assert original == [(1, "fixture-client", None), (2, "fixture-client", None), (3, "fixture-client", None)]


async def test_restart_does_not_readd_a_removed_director(tmp_path):
    async with _database(tmp_path, legacy_teams=("one",)) as engine:
        await _migrate(engine)
        assert len(await _directors(engine)) == 1
        async with engine.begin() as conn:
            await conn.execute(delete(TeamDirector).where(TeamDirector.preset_id == 1))
        await _migrate(engine)
        assert await _directors(engine) == []


async def test_second_bootstrap_row_is_rejected(tmp_path):
    async with _database(tmp_path) as engine:
        await _migrate(engine)
        async with engine.begin() as conn:
            await conn.execute(insert(FactoryUser), [
                {"display_name": "Member 1", "role": "member", "is_bootstrap": False},
                {"display_name": "Member 2", "role": "member", "is_bootstrap": False},
            ])
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(insert(FactoryUser).values(display_name="Second Director", role="admin",
                                                               is_bootstrap=True))
        async with engine.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(FactoryUser)) == 3


async def test_deleting_a_team_removes_its_director_rows(tmp_path):
    async with _database(tmp_path, legacy_teams=("one", "two")) as engine:
        await _migrate(engine)
        before = await _directors(engine)
        async with engine.begin() as conn:
            await conn.execute(delete(AgentTeamPreset).where(AgentTeamPreset.id == 1))
        assert await _directors(engine) == before[1:]


async def test_bootstrap_created_lazily_once(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "fake-bootstrap-operator-key")
    async with _database(tmp_path) as engine:
        async with AsyncSession(engine) as db, db.begin():
            db.add(AgentTeamPreset(name="Metadata-only fixture"))
        async with engine.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(FactoryUser)) == 0

        async def resolve():
            async with AsyncSession(engine) as db, db.begin():
                return await bootstrap_user_id(db)

        first, second = await asyncio.gather(resolve(), resolve())
        assert first == second
        async with engine.connect() as conn:
            assert (await conn.scalars(select(FactoryUser.id))).all() == [first]
        assert await _directors(engine) == [(1, first)]


async def test_lazy_bootstrap_requires_configured_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "")
    async with _database(tmp_path) as engine:
        async with AsyncSession(engine) as db:
            with pytest.raises(RuntimeError, match="configured operator key"):
                await bootstrap_user_id(db)
            assert await db.scalar(select(FactoryUser.id)) is None


async def test_failed_backfill_rolls_back_the_bootstrap_insert(tmp_path):
    async with _database(tmp_path, legacy_teams=("one", "two")) as engine:
        async with engine.connect() as conn:
            def fail_backfill(_conn, _cursor, statement, _params, _context, _many):
                if statement.startswith("INSERT INTO team_directors"):
                    raise RuntimeError("fixture backfill failure")

            event.listen(conn.sync_connection, "before_cursor_execute", fail_backfill)
            try:
                with pytest.raises(RuntimeError, match="fixture backfill failure"):
                    async with conn.begin():
                        await ensure_bootstrap_admin(conn)
            finally:
                event.remove(conn.sync_connection, "before_cursor_execute", fail_backfill)
            assert await conn.scalar(select(FactoryUser.id)) is None
        assert await _directors(engine) == []
        await _migrate(engine)
        assert len(await _directors(engine)) == 2
