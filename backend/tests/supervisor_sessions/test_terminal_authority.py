"""#2373 (S5a-1): who may type into a Supervisor's pane and who may watch it. Synthetic users and panes; no tmux."""

from contextlib import asynccontextmanager
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.api.v1 import read_authority
from app.database import get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset, FactoryUser, SupervisorSession, TeamDirector, TeamGithubScope, UserSession,
)
from app.services import access_revocation as revocation
from app.services.bridge_terminal_tokens import ActorTicketPrincipal, MailTicketPrincipal, TerminalGrant, TicketPrincipal
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.principal import Principal
from app.services.supervisor_sessions.terminal_authority import supervisor_terminal_role
from app.services.team_directors_service import remove_director
from app.services.user_sessions import create_session
from tests.signin_required import required_signin as required_signin
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("required_signin")]

OWNER, ADMIN, BOTH, ONE, MEMBER = 1, 2, 3, 4, 5
PANE, PID, START = "%7", 4242, "1234"


@pytest.fixture(autouse=True)
def no_real_pane_discovery(monkeypatch):
    # The Supervisor branch reads only the session row; reaching the bridge rules would query a real tmux server.
    def refuse(target):
        raise AssertionError("a Supervisor pane must not use bridge pane discovery")

    monkeypatch.setattr(revocation.terminal_access, "discovered_pane", refuse)


_SCHEMA: list = []


async def _schema_copy(tmp_path_factory, tmp_path):
    """One schema build per run; every test gets its own copy of the empty database."""
    if not _SCHEMA:
        template = tmp_path_factory.mktemp("schema") / "terminal.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{template}")
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        await engine.dispose()
        _SCHEMA.append(template)
    target = tmp_path / "terminal.db"
    shutil.copyfile(_SCHEMA[0], target)
    return target


@pytest_asyncio.fixture
async def env(tmp_path_factory, tmp_path, monkeypatch, signin_config):  # noqa: F811 (the imported pytest fixture)
    engine = create_async_engine(f"sqlite+aiosqlite:///{await _schema_copy(tmp_path_factory, tmp_path)}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        db.add_all([
            FactoryUser(id=OWNER, display_name="Owner", role="member"),
            FactoryUser(id=ADMIN, display_name="Admin", role="admin"),
            FactoryUser(id=BOTH, display_name="Director of both", role="member"),
            FactoryUser(id=ONE, display_name="Director of one", role="member"),
            FactoryUser(id=MEMBER, display_name="Member", role="member"),
            AgentTeamPreset(id=1, name="Served team"),
            AgentTeamPreset(id=2, name="Second served team"),
            TeamGithubScope(id=1, preset_id=1, repo_owner="example", repo_name="test", repo_path=str(tmp_path)),
        ])
        await db.flush()
        actor = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=OWNER)
        for team in (1, 2):
            (await db.get(AgentTeamPreset, team)).supervisor_actor_id = actor.id
            db.add_all([TeamDirector(preset_id=team, user_id=OWNER), TeamDirector(preset_id=team, user_id=BOTH)])
        db.add(TeamDirector(preset_id=1, user_id=ONE))
        db.add(SupervisorSession(
            id=1, actor_id=actor.id, owner_user_id=OWNER, preset_id=1, scope_id=1, provider="codex-cli",
            state="running", tmux_session="synth-supervisor-1", pane_id=PANE, pane_pid=PID, pane_proc_start=START,
        ))
        tokens = {user: await create_session(db, user, "browser", None) for user in (OWNER, ADMIN, BOTH, ONE, MEMBER)}
        session_ids = dict((await db.execute(select(UserSession.user_id, UserSession.id))).all())
        await db.commit()
    yield SimpleNamespace(sessions=sessions, actor_id=actor.id, tokens=tokens, session_ids=session_ids,
                          signin=signin_config)
    await engine.dispose()


def user(env, user_id):
    return TicketPrincipal(user_id, env.session_ids[user_id], False)


async def role_of(env, principal):
    async with env.sessions() as db:
        return await supervisor_terminal_role(db, principal, await db.get(SupervisorSession, 1))


async def allowed(env, principal, *, interactive, target=PANE, pane_pid=PID, pane_proc_start=START):
    async with env.sessions() as db:
        return await revocation.still_allowed(
            db, principal, target=target, pane_pid=pane_pid, pane_proc_start=pane_proc_start,
            interactive=interactive, require_recorded_start=True, supervisor_session_id=1,
        )


@pytest.mark.parametrize(("who", "expected"), [
    ("owner", "type"),
    ("admin", "watch"),
    ("director_of_every_served_team", "watch"),
    ("director_of_one_of_two_served_teams", None),
    ("member", None),
    ("emergency_key", "type"),
    ("mail_principal", None),
    ("actor_principal", None),
])
async def test_terminal_role(env, who, expected):
    principal = {
        "owner": user(env, OWNER), "admin": user(env, ADMIN), "director_of_every_served_team": user(env, BOTH),
        "director_of_one_of_two_served_teams": user(env, ONE), "member": user(env, MEMBER),
        "emergency_key": TicketPrincipal(ADMIN, None, True),
        "mail_principal": MailTicketPrincipal(1, 1, PANE, PID, START),
        "actor_principal": ActorTicketPrincipal(env.actor_id, 1),
    }[who]
    assert await role_of(env, principal) == expected


@pytest.mark.parametrize("ended", ["removed_owner", "revoked_session"])
async def test_owner_without_live_sign_in_has_no_role(env, ended):
    async with env.sessions() as db:
        if ended == "removed_owner":
            (await db.get(FactoryUser, OWNER)).removed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            (await db.get(UserSession, env.session_ids[OWNER])).revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
    assert await role_of(env, user(env, OWNER)) is None


async def test_supervisor_serving_no_team_is_owner_and_admins_only(env):
    async with env.sessions() as db:
        for team in (1, 2):
            (await db.get(AgentTeamPreset, team)).supervisor_actor_id = None
        await db.commit()
    assert [await role_of(env, user(env, who)) for who in (OWNER, ADMIN, BOTH)] == ["type", "watch", None]


@pytest.mark.parametrize(("who", "interactive", "expected"), [
    (OWNER, True, True),
    (BOTH, False, True),
    (BOTH, True, False),
    (ADMIN, True, False),
    (ONE, False, False),
])
async def test_still_allowed_follows_the_role_and_mode(env, who, interactive, expected):
    assert await allowed(env, user(env, who), interactive=interactive) is expected


@pytest.mark.parametrize("drift", ["stopped", "lost", "pane_id", "pane_pid", "pane_start", "no_recorded_start"])
async def test_still_allowed_needs_a_running_session_on_the_bound_pane(env, drift):
    kwargs = {"pane_id": {"target": "%8"}, "pane_pid": {"pane_pid": PID + 1}, "pane_start": {"pane_proc_start": "999"},
              "no_recorded_start": {"pane_proc_start": None}}.get(drift, {})
    assert await allowed(env, user(env, OWNER), interactive=True) is True
    if drift in ("stopped", "lost"):
        async with env.sessions() as db:
            (await db.get(SupervisorSession, 1)).state = drift
            await db.commit()
    assert await allowed(env, user(env, OWNER), interactive=True, **kwargs) is False
    assert await allowed(env, TicketPrincipal(ADMIN, None, True), interactive=True, **kwargs) is False


async def test_a_running_session_without_a_recorded_start_admits_nobody(env):
    # Launch records the start before `running`; a row without one must still refuse a grant and a connection.
    async with env.sessions() as db:
        (await db.get(SupervisorSession, 1)).pane_proc_start = None
        await db.commit()
    grant = TerminalGrant(0.0, PANE, "interactive", user(env, OWNER), supervisor_session_id=1)
    assert await revocation.terminal_grant_allowed(grant, PID) is False
    assert await allowed(env, user(env, OWNER), interactive=True, pane_proc_start=None) is False


@pytest.mark.parametrize(("principal", "expected"), [
    ("none", False), ("emergency_key", True), ("owner", True), ("director_of_one", False),
])
async def test_a_supervisor_grant_needs_a_principal_with_a_role(env, principal, expected):
    who = {"none": None, "emergency_key": TicketPrincipal(ADMIN, None, True), "owner": user(env, OWNER),
           "director_of_one": user(env, ONE)}[principal]
    grant = TerminalGrant(0.0, PANE, "interactive" if principal != "director_of_one" else "readonly", who,
                          supervisor_session_id=1)
    assert await revocation.terminal_grant_allowed(grant, PID) is expected


async def test_reads_list_watchable_sessions_with_the_callers_role(env, monkeypatch):
    async def fixture_db():
        async with env.sessions() as db:
            yield db

    monkeypatch.setattr(read_authority, "_read_db", asynccontextmanager(lambda request: fixture_db()))
    monkeypatch.setitem(app.dependency_overrides, get_db, fixture_db)
    url = "/api/v1/supervisor-sessions"
    seen = {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for who in (OWNER, ADMIN, BOTH, ONE, MEMBER):
            headers = {"X-Synth-City-User-Session": env.tokens[who]}
            listed = (await client.get(url, headers=headers)).json()
            detail = await client.get(f"{url}/1", headers=headers)
            seen[who] = ([row["my_role"] for row in listed],
                         detail.json()["my_role"] if detail.status_code == 200 else detail.status_code)
    assert seen == {
        OWNER: (["type"], "type"), ADMIN: (["watch"], "watch"), BOTH: (["watch"], "watch"),
        ONE: ([], 404), MEMBER: ([], 404),
    }


async def test_watch_closes_when_director_stops_directing_one_served_team(env):
    close = AsyncMock()
    conn = revocation.LiveConnection("watch", user(env, BOTH), PANE, PID, START, False, close, supervisor_session_id=1)
    revocation.register(conn)
    try:
        await revocation.drain()
        assert await revocation.recheck(BOTH) == 0 and close.await_count == 0
        async with env.sessions() as db:
            await remove_director(db, Principal(OWNER, "member", "session", "api"), 2, BOTH)
            await db.commit()
        await revocation.drain()
        close.assert_awaited_once_with("access_ended")
        assert revocation.AUTHORITY_ENDED == 4401
    finally:
        revocation.unregister(conn.connection_id)
