"""A write is saved before its answer: access writes (#2969) and then every write route (#2971).

get_db commits after FastAPI has sent the answer. The API router therefore commits a write's session first: another
connection sees the change when the answer starts, and a commit that fails is not answered as a success.
"""
# ruff: noqa: F811  (`session_maker` and `web` are shared pytest fixtures)

from contextlib import contextmanager
from itertools import count
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from starlette.requests import HTTPConnection

from app import database, main
from app.api.v1 import auth_github_device
from app.config import settings
from app.database import commit_before_answer, get_db
from app.models.database import FactoryUser, MailExternalActor, TeamDirector, UserSession
from app.models.schemas import MailExternalActorCreate
from app.services import github_device_signin, local_signin
from app.services.external_agent_mail_service import external_agent_mail_service as external_mail
from app.services.factory_audit_service import derive_actor
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests import auth_clients as callers
from tests.test_auth_clients import TEAM_ID, session_maker as session_maker
from tests.users.test_github_signin import (
    CLAIM, COMPLETE, DEVICE_POLL, DEVICE_START, OPERATOR, USERS, VERIFIER, advance_device_poll, seed_pinned, seed_user,
    start, user_store as user_store, web as web,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
API = settings.api_v1_prefix
ACTORS = f"{API}/external/agent-mail/actors"
DIRECTORS = f"{API}/agent-teams/presets/{TEAM_ID}/directors"
ACCESS_TABLES = ("factory_users", "team_directors", "user_sessions", "mail_external_actors")
CLAIMED = {"github_login": "fixture-member", "github_user_id": 51}
_logins = count()


async def saved(store):
    """The rows that give or end access, as another connection reads them."""
    groups = (
        (FactoryUser.id, FactoryUser.role, FactoryUser.removed_at, FactoryUser.github_user_id),
        (TeamDirector.preset_id, TeamDirector.user_id),
        (UserSession.id, UserSession.user_id, UserSession.revoked_at),
        (MailExternalActor.id, MailExternalActor.token_hash, MailExternalActor.revoked_at,
         MailExternalActor.owner_user_id),
    )
    async with store() as db:
        return [sorted(tuple(row) for row in await db.execute(select(*columns))) for columns in groups]


@contextmanager
def failing_commits(store):
    """Refuse the commit of a transaction that changed access.

    The policy lock (an UPDATE that sets the id to itself) and a session's last-use note change no access. A refusal
    of their commit would stop a route before its own write, and the test would prove nothing.
    """
    engine = store.kw["bind"].sync_engine
    unchanged = ("UPDATE factory_users SET id=factory_users.id", "UPDATE user_sessions SET last_used_at")

    def note(connection, cursor, statement, *_):
        if (statement.split(None, 1)[0] in ("INSERT", "UPDATE", "DELETE")
                and any(table in statement for table in ACCESS_TABLES)
                and not statement.startswith(unchanged)):
            connection.info["changed_access"] = True

    def refuse(connection):
        if connection.info.pop("changed_access", False):
            raise OSError("the commit failed")

    def forget(connection):
        connection.info.pop("changed_access", None)

    listeners = (("before_cursor_execute", note), ("commit", refuse), ("rollback", forget))
    for name, listener in listeners:
        event.listen(engine, name, listener)
    try:
        yield
    finally:
        for name, listener in listeners:
            event.remove(engine, name, listener)


class Factory:
    def __init__(self, store, client, answers, sessions, provider, monkeypatch):
        self.store, self.client, self.answers, self.sessions = store, client, answers, sessions
        self.provider, self.monkeypatch = provider, monkeypatch

    async def person(self, role="member", *, directs=False, sessions=1):
        """A signed-in user: the number, the headers of the first session and the numbers of all sessions."""
        async with self.store.begin() as db:
            user = await seed_user(db, f"fixture-{next(_logins)}", role)
            if directs:
                db.add(TeamDirector(preset_id=TEAM_ID, user_id=user.id))
            tokens = [await create_session(db, user.id, "browser", None) for _ in range(sessions)]
            numbers = list(await db.scalars(
                select(UserSession.id).where(UserSession.user_id == user.id).order_by(UserSession.id)))
        return user.id, {USER_SESSION_HEADER: tokens[0]}, numbers

    async def tool(self, *, revoked=False):
        """An outside tool with its own token."""
        async with self.store() as db:
            actor = (await external_mail.create_actor(
                db, MailExternalActorCreate(actor_key="fixture-tool", display_name="Tool"))).actor
        if revoked:
            async with self.store() as db:
                await external_mail.change_actor_credential(db, actor.id, "revoke", derive_actor(actor_kind="operator"))
        return actor.id


@pytest_asyncio.fixture
async def factory(session_maker, web, monkeypatch):
    with callers.gated_app(session_maker) as app:
        # The app's own get_db, on the test database: only it records the session that must be committed.
        del app.dependency_overrides[database.get_db]
        answers, sessions = [], []

        async def observed(scope, receive, send):
            async def at_answer(message):
                if message["type"] == "http.response.start":
                    answers.append(await saved(session_maker))
                await send(message)

            await app(scope, receive, at_answer)
            sessions.append(len(scope.get(database.REQUEST_SESSIONS, ())))

        transport = ASGITransport(app=observed, client=("127.0.0.1", 50000), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
            yield Factory(session_maker, client, answers, sessions, web[1], monkeypatch)


async def add_user(factory):
    _, admin, _ = await factory.person("admin")
    return admin, "POST", USERS, CLAIMED | {"role": "member"}


async def claim_bootstrap(factory):
    async with factory.store.begin() as db:
        await bootstrap_user_id(db)
    return OPERATOR, "POST", CLAIM, CLAIMED


async def unclaim_bootstrap(factory):
    headers, method, path, body = await claim_bootstrap(factory)
    assert (await factory.client.request(method, path, headers=headers, json=body)).status_code == 200
    return OPERATOR, "DELETE", CLAIM, None


async def change_user(factory):
    _, admin, _ = await factory.person("admin")
    user_id, _, _ = await factory.person()
    return admin, "PATCH", f"{USERS}/{user_id}", {"role": "admin"}


async def remove_user(factory):
    _, admin, _ = await factory.person("admin")
    user_id, _, _ = await factory.person()
    return admin, "DELETE", f"{USERS}/{user_id}", None


async def add_director(factory):
    _, director, _ = await factory.person(directs=True)
    user_id, _, _ = await factory.person()
    return director, "POST", DIRECTORS, {"user_id": user_id}


async def remove_director(factory):
    _, director, _ = await factory.person(directs=True)
    user_id, _, _ = await factory.person(directs=True)
    return director, "DELETE", f"{DIRECTORS}/{user_id}", None


async def sign_out(factory):
    _, person, _ = await factory.person()
    return person, "POST", f"{API}/auth/sign-out", None


async def revoke_session(factory):
    _, person, numbers = await factory.person(sessions=2)
    return person, "DELETE", f"{API}/auth/sessions/{numbers[1]}", None


async def sign_out_everywhere(factory):
    _, person, _ = await factory.person(sessions=2)
    return person, "POST", f"{API}/auth/sign-out-everywhere", None


async def local_sign_in(factory):
    async with factory.store() as db:
        code = await local_signin.issue_local_code(db)
    return {}, "POST", f"{API}/auth/local/complete", {"code": code, "client": "browser"}


async def web_sign_in(factory):
    await seed_pinned(factory.store)
    state = (await start(factory.client))["state"]
    return {}, "POST", COMPLETE, {"code": "synthetic-provider-code", "state": state, "code_verifier": VERIFIER}


async def device_sign_in(factory):
    factory.monkeypatch.setattr(settings, "github_device_flow_enabled", True)
    factory.monkeypatch.setattr(github_device_signin, "_start_limiter", github_device_signin.SigninStartLimiter())
    factory.monkeypatch.setattr(auth_github_device, "_poll_limiter", github_device_signin.SigninStartLimiter(30, 600))
    await seed_pinned(factory.store)
    handle = (await factory.client.post(DEVICE_START)).json()["handle"]
    await advance_device_poll(factory.store)
    return {}, "POST", DEVICE_POLL, {"handle": handle}


async def revoke_actor(factory):
    _, admin, _ = await factory.person("admin")
    return admin, "POST", f"{ACTORS}/{await factory.tool()}/revoke", None


async def rotate_actor(factory):
    _, admin, _ = await factory.person("admin")
    return admin, "POST", f"{ACTORS}/{await factory.tool()}/rotate", None


async def restore_actor(factory):
    _, admin, _ = await factory.person("admin")
    return admin, "POST", f"{ACTORS}/{await factory.tool(revoked=True)}/restore", None


# Its route leaves the write to get_db.
async def assign_actor_owner(factory):
    _, admin, _ = await factory.person("admin")
    user_id, _, _ = await factory.person()
    return admin, "PUT", f"{ACTORS}/{await factory.tool()}/owner", {"user_id": user_id}


WRITES = [
    add_user, claim_bootstrap, unclaim_bootstrap, change_user, remove_user, add_director, remove_director,
    sign_out, revoke_session, sign_out_everywhere, local_sign_in, web_sign_in, device_sign_in,
    revoke_actor, rotate_actor, restore_actor, assign_actor_owner,
]


@pytest.mark.parametrize("write", WRITES, ids=lambda write: write.__name__)
async def test_an_access_write_is_saved_when_its_answer_starts(factory, write):
    headers, method, path, body = await write(factory)
    before = await saved(factory.store)
    factory.answers.clear()
    factory.sessions.clear()

    response = await factory.client.request(method, path, headers=headers, json=body)

    assert response.status_code < 300
    after = await saved(factory.store)
    assert after != before
    assert factory.answers == [after]
    assert factory.sessions == [1]  # the guards and the route share it


@pytest.mark.parametrize("write", WRITES, ids=lambda write: write.__name__)
async def test_an_access_write_that_cannot_be_saved_is_not_a_success(factory, write):
    headers, method, path, body = await write(factory)
    before = await saved(factory.store)

    with failing_commits(factory.store):
        response = await factory.client.request(method, path, headers=headers, json=body)

    assert response.status_code >= 500
    assert await saved(factory.store) == before


def _dependencies(dependant):
    for child in dependant.dependencies:
        yield child
        yield from _dependencies(child)


async def test_every_write_route_commits_before_its_answer():
    """A new write route is covered, or this test names it."""
    without_get_db = set()
    for context in iter_route_contexts(main.app.routes):
        if not isinstance(getattr(context, "original_route", context), APIRoute):
            continue
        if context.methods <= {"GET", "HEAD", "OPTIONS"}:
            continue
        found = list(_dependencies(context.dependant))
        commit = [dependency for dependency in found if dependency.call is commit_before_answer]
        sessions = [dependency for dependency in found if dependency.call is get_db]
        assert [(d.scope, d.dependencies) for d in commit] == [("function", [])], context.path_format
        # One session for the whole request: the guards and the route share it.
        assert all(d.use_cache and d.scope is None for d in sessions), context.path_format
        if not sessions:
            without_get_db.add(context.path_format)
    assert without_get_db == {f"{API}/auth/github/web/start"}


@pytest.mark.parametrize("kind,method,pending,raises,commits", [
    ("http", "POST", True, False, 1),
    ("http", "DELETE", True, False, 1),
    ("http", "POST", False, False, 0),  # already committed: its commit listeners must not run again
    ("http", "POST", True, True, 0),  # the handler refused or failed
    ("http", "GET", True, False, 0),
    ("websocket", None, True, False, 0),
], ids=["post", "delete", "nothing-pending", "handler-raised", "read", "websocket"])
async def test_what_is_committed_before_the_answer(kind, method, pending, raises, commits):
    session = Mock(in_transaction=Mock(return_value=pending), commit=AsyncMock())
    scope = {"type": kind, "method": method, "headers": [], database.REQUEST_SESSIONS: [session]}
    dependency = commit_before_answer(HTTPConnection(scope))
    await anext(dependency)

    with pytest.raises(LookupError if raises else StopAsyncIteration):
        await (dependency.athrow(LookupError()) if raises else anext(dependency))

    assert session.commit.await_count == commits
