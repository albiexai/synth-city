"""Local fixtures for agent mail tests."""
from contextlib import asynccontextmanager
from itertools import count
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot
from app.utils import peer_process
from tests.auth_clients import anonymous, gated_app

# A made-up pane: the pid is above Linux's limit, and only a pane with this start text is alive by decree.
_SEAT_PID, _SEAT_START = 2**30, "mail-seat-"
_seats = count(1)


async def seat(db, session):
    """With sign-in required, a Mail session needs a team slot and the binding of its pane (#2641). Give it both."""
    name = "Mail fixtures"
    team = await db.scalar(select(AgentTeamPreset).where(AgentTeamPreset.name == name))
    if team is None:
        team = AgentTeamPreset(name=name)
        db.add(team)
        await db.flush()
    number = next(_seats)
    slot = AgentTeamSlot(preset_id=team.id, position=number, display_name=f"Seat {number}",
                         provider=session.provider, repo_id="seat", repo_path=session.cwd or "/tmp/seat",
                         repo_name="seat")
    db.add(slot)
    await db.flush()
    session.team_preset_id, session.team_slot_id = team.id, slot.id
    session.bound_pane_pid, session.bound_pane_proc_start = _SEAT_PID + number, f"{_SEAT_START}{number}"
    db.add(AgentPaneBinding(pane_pid=session.bound_pane_pid, pane_proc_start=session.bound_pane_proc_start,
                            slot_id=slot.id, preset_id=team.id))
    await db.commit()


@pytest.fixture(autouse=True)
def seated_panes_are_alive(monkeypatch):
    for name in ("pane_is_alive", "pane_is_alive_strict"):
        real = getattr(peer_process, name)
        monkeypatch.setattr(peer_process, name, lambda pid, start, real=real: (
            True if str(start).startswith(_SEAT_START) else real(pid, start)))


@asynccontextmanager
async def app_client(db):
    """The real app with its gates, on the database of ``db``. It sends no credential: a request says who it is.

    The routes use the session ``db``, as the older fixtures did. The gates open sessions of their own.
    """
    async def the_test_session():
        yield db

    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        with patch.dict(app.dependency_overrides, {get_db: the_test_session}):
            async with anonymous(app) as caller:
                yield caller


@asynccontextmanager
async def session_on_file(folder):
    """A database file, so that each session has its own connection, as in production (#3244, #3252).

    For tests with an ordinary wake. It starts a task that opens a session of its own two seconds later. On one shared
    in-memory connection, the end of that session rolls back what a slow test is just writing.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{folder / 'mail.db'}")
    # The file is thrown away, so nothing waits for the disk.
    event.listen(engine.sync_engine, "connect", lambda connection, _: connection.execute("PRAGMA synchronous=OFF"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()
