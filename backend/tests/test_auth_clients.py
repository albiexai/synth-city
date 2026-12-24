"""#2651 (SI-C0): each caller is who it says, the real app is gated on one database, and the lists are sound."""
from collections import Counter
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.api.v1 import projects
from app.config import settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, Base, Project
from app.models.schemas import MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from app.services.instance_identity import install_factory_instance
from tests import auth_clients as callers
from tests.conftest import SIGNIN_OFF_DIR, listed_paths

pytestmark = pytest.mark.invariant

API = settings.api_v1_prefix
TEAMS = f"{API}/agent-teams/presets"
PROJECTS = f"{API}/projects"
INBOX = f"{API}/agent-mail/agent/inbox"
TEAM_ID, SLOT_ID = 7, 70
# An open read, a member read, an admin read, a team write and an agent route.
ROUTES = (
    ("GET", "/health", None),
    ("GET", f"{API}/users", None),
    ("GET", f"{API}/users/history", None),
    ("PATCH", f"{TEAMS}/{TEAM_ID}", {"description": "changed"}),
    ("GET", INBOX, None),
)


@pytest_asyncio.fixture
async def session_maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'callers.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await install_factory_instance(connection)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(AgentTeamPreset(id=TEAM_ID, name="Fixture team", created_by="fixture", autonomy_enabled=False))
        db.add(AgentTeamSlot(id=SLOT_ID, preset_id=TEAM_ID, display_name="Fixture slot", provider="codex-cli",
                             repo_id="fixture", repo_path="/fixture", repo_name="fixture"))
        await db.commit()
    try:
        yield maker
    finally:
        await engine.dispose()


CALLERS = {
    "anonymous": lambda app, db: callers.anonymous(app),
    "member": callers.member,
    "director": lambda app, db: callers.director(app, db, TEAM_ID),
    "admin": callers.admin,
    "emergency_key": lambda app, db: callers.emergency_key(app),
    "agent": lambda app, db: callers.agent(app, db, slot_id=SLOT_ID),
}
NOBODY = (401, "signin_required")
NO_MAIL = (401, "session_token_required")
ADMIN_ONLY = (403, "admin_required")
NOT_DIRECTOR = (403, "not_team_director")
NOT_BY_MAIL = (403, "director_action_not_via_mail")
OK = (200, None)
ANSWERS = {
    "anonymous": (OK, NOBODY, NOBODY, NOBODY, NOBODY),
    "member": (OK, OK, ADMIN_ONLY, NOT_DIRECTOR, NO_MAIL),
    "director": (OK, OK, ADMIN_ONLY, OK, NO_MAIL),
    "admin": (OK, OK, OK, NOT_DIRECTOR, NO_MAIL),
    "emergency_key": (OK, OK, OK, OK, NO_MAIL),
    "agent": (OK, NOBODY, NOBODY, NOT_BY_MAIL, OK),
}


def _project():
    """A folder inside the test HOME, which the projects route accepts."""
    return {"name": "Anonymous project", "path": str(Path.home())}


def _answer(response):
    detail = response.json().get("detail") if response.status_code >= 400 else None
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CALLERS)
async def test_each_caller_gets_its_own_answers(name, session_maker):
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, CALLERS[name](app, db) as caller:
            answers = [_answer(await caller.request(method, path, json=body)) for method, path, body in ROUTES]
    assert tuple(answers) == ANSWERS[name]


async def _send_to_slot(db):
    """Mail addressed to the slot: its durable member, as the service finds it."""
    mate = await agent_mail_service.get_or_create_slot_member(db, await db.get_one(AgentTeamSlot, SLOT_ID))
    request = MailMessageCreate(recipient_member_id=mate.id, body_markdown="For the slot")
    await agent_mail_service.send_message(db, request, auto_nudge=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ("before the agent", "after the agent"))
async def test_an_agent_reads_the_mail_sent_to_its_slot(sent, session_maker):
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db:
            if sent == "before the agent":
                await _send_to_slot(db)
            async with callers.agent(app, db, slot_id=SLOT_ID) as caller:
                if sent == "after the agent":
                    await _send_to_slot(db)
                inbox = (await caller.get(INBOX)).json()
    assert [message["body_markdown"] for message in inbox["messages"]] == ["For the slot"]


@pytest.mark.asyncio
async def test_the_gated_app_refuses_nobody_and_uses_only_the_given_database(session_maker, monkeypatch):
    async def another_database():
        raise AssertionError("the app read another database")
        yield

    # Another test's override is already on the app: the gated app replaces it, and gives it back.
    monkeypatch.setitem(callers.main.app.dependency_overrides, database.get_db, another_database)
    default_maker = database.AsyncSessionLocal
    with callers.gated_app(session_maker) as app:
        async with callers.anonymous(app) as nobody:
            assert _answer(await nobody.get(PROJECTS)) == NOBODY
            assert _answer(await nobody.post(PROJECTS, json=_project())) == NOBODY
        # The person exists only in the given database.
        async with session_maker() as db, callers.member(app, db) as person:
            response = await person.get(TEAMS)
            assert response.status_code == 200
            assert [team["id"] for team in response.json()["presets"]] == [TEAM_ID]
    assert app.dependency_overrides[database.get_db] is another_database
    assert database.AsyncSessionLocal is default_maker


@pytest.mark.asyncio
async def test_a_plain_app_with_one_router_lets_nobody_through(session_maker):
    """Why gated_app exists: the gates sit on the real app and its API router, not on a router itself."""
    async def get_db():
        async with session_maker() as db:
            yield db
            await db.commit()

    app = FastAPI()
    app.include_router(projects.router, prefix=API)
    app.dependency_overrides[database.get_db] = get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as nobody:
        assert (await nobody.get(PROJECTS)).status_code == 200
        assert (await nobody.post(PROJECTS, json=_project())).status_code == 200
    async with session_maker() as db:
        assert (await db.scalars(select(Project.name))).all() == ["Anonymous project"]


def test_every_listed_test_file_exists_and_is_in_one_list():
    backend = SIGNIN_OFF_DIR.parent.parent
    listed = Counter(path for one in sorted(SIGNIN_OFF_DIR.glob("*.txt")) for path in listed_paths(one))
    assert [path for path in listed if not (backend / path).is_file()] == []
    assert [path for path, count in listed.items() if count > 1] == []
