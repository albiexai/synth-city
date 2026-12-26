"""Local fixtures for agent team tests."""
from contextlib import AsyncExitStack, contextmanager
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.main import app as real_app
from app.models.database import AgentPaneBinding, AgentTeamSlot, FactoryUser, TeamDirector
from tests.auth_clients import agent, anonymous, gated_app, member


@contextmanager
def app_on(db):
    """The real app with its gates, on the database of ``db``. The routes use the session ``db`` itself."""
    async def the_test_session():
        yield db

    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        with patch.dict(app.dependency_overrides, {get_db: the_test_session}):
            yield app


async def direct(db, *team_ids):
    """Whoever is signed in by now becomes a Director of these teams."""
    for user_id in (await db.scalars(select(FactoryUser.id))).all():
        for team_id in team_ids:
            await db.merge(TeamDirector(preset_id=team_id, user_id=user_id))
    await db.commit()


def bind_pane(db, session):
    """With sign-in required, a Mail session needs its pane to be bound to its slot."""
    db.add(AgentPaneBinding(pane_pid=session.bound_pane_pid, pane_proc_start=session.bound_pane_proc_start,
                            slot_id=session.team_slot_id, preset_id=session.team_preset_id))


@pytest_asyncio.fixture
async def nobody(db):
    """No person. A request brings an agent's Mail token, or nothing."""
    with app_on(db) as app:
        async with anonymous(app) as caller:
            yield caller


@pytest_asyncio.fixture
async def reader(db):
    """A signed-in member who directs no team."""
    with app_on(db) as app:
        async with member(app, db) as caller:
            yield caller


@pytest_asyncio.fixture
async def agent_token(db):
    """The header of an agent of a team, for a request that a person or nobody else sends."""
    async with AsyncExitStack() as agents:
        async def of(team_id):
            slot = AgentTeamSlot(preset_id=team_id, display_name="Agent", provider="codex-cli", repo_id="r",
                                 repo_path="/tmp/r", repo_name="r")
            db.add(slot)
            await db.flush()
            caller = await agents.enter_async_context(agent(real_app, db, slot_id=slot.id))
            return {"X-Synth-City-Session-Token": caller.headers["X-Synth-City-Session-Token"]}

        yield of


@pytest.fixture(autouse=True)
def allow_tmp_agent_team_repos(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("HOME", str(tmp_path_factory.getbasetemp()))


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()
