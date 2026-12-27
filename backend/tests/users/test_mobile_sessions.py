"""Exercise the mobile credential at the HTTP boundary with synthetic sessions and panes."""

import json
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib import import_module
from unittest.mock import Mock
from urllib.parse import unquote

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from starlette.responses import Response

from app import database
from app.api.v1.route_authority import ROUTE_AUTHORITY
from app.config import Settings, settings
from app.database import Base, _run_sqlite_compat_migrations
from app.main import app
from app.models.base import configure_sqlite_connection
from app.models.database import FactoryUser, UserSession
from app.services import user_sessions
from app.services.agent_bridge import discovery, terminal_access
from tests.auth_clients import gated_app
from tests.signin_required import required_signin as required_signin
from tests.users.test_user_sessions import AUTH, USER_SESSION, issue_session
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, refusal
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]


@pytest.fixture
def mobile_config(signin_config, monkeypatch):
    monkeypatch.setattr(signin_config, "mobile_session_max_hours", 30 * 24, raising=False)
    monkeypatch.setattr(signin_config, "mobile_session_idle_minutes", 7 * 24 * 60, raising=False)
    return signin_config


API = "/api/v1"
SESSIONS = f"{API}/supervisor-sessions"
CONTROL_WRITES = [("POST", SESSIONS), ("POST", f"{SESSIONS}/7/stop"), ("POST", f"{SESSIONS}/7/restart")]
CONTROL_REQUESTS = [*CONTROL_WRITES, ("GET", f"{SESSIONS}/7/terminal-ticket?purpose=type")]


@pytest_asyncio.fixture
async def inert(user_store, mobile_config, monkeypatch):
    """The real middleware, in front of a router that only notes what reaches it."""
    reached = []

    async def note(scope, receive, send):
        reached.append((scope["method"], scope["path"]))
        await Response(status_code=204)(scope, receive, send)

    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    monkeypatch.setattr(app, "router", note)
    monkeypatch.setattr(app, "middleware_stack", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, reached


async def raw_request(path, headers, method="POST"):
    """Send the path as it is. An HTTP client would tidy it first. Return the status and the detail."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": unquote(path), "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"test"), *((name.lower().encode(), value.encode()) for name, value in headers.items())],
        "client": ("127.0.0.1", 50000), "server": ("test", 80),
    }, receive, send)
    body = b"".join(message.get("body", b"") for message in sent)
    return sent[0]["status"], json.loads(body)["detail"] if body else None


async def test_mobile_write_exemptions_are_exact():
    from app.api.v1.mobile_session_authority import MOBILE_WRITE_EXEMPTIONS, SUPERVISOR_CONTROL_WRITES

    assert MOBILE_WRITE_EXEMPTIONS == {("POST", "/auth/sign-out")}
    assert [(method, path.pattern) for method, path in SUPERVISOR_CONTROL_WRITES] == [
        ("POST", "/supervisor-sessions"), ("POST", "/supervisor-sessions/[0-9]+/(?:stop|restart)"),
    ]


async def check_write_table(inert, headers, control_answer):
    """Every write of the app: sign-out passes, the control writes get their own answer, the others are refused."""
    client, reached = inert
    signout = ("POST", f"{AUTH}/sign-out")
    writes = {(method, re.sub(r"\{[^}]+\}", "7", path)) for method, path in ROUTE_AUTHORITY
              if method not in {"GET", "HEAD", "WEBSOCKET"}}
    assert {signout, *CONTROL_WRITES} < writes
    for method, path in sorted(writes):
        response = await client.request(method, path, headers=headers)
        if (method, path) == signout:
            assert response.status_code == 204
        elif (method, path) in CONTROL_WRITES:
            assert (response.status_code, response.json()["detail"] if response.content else None) == control_answer
        else:
            assert refusal(response) == (403, "read_only_session"), (method, path)

    for method, path in (("OPTIONS", signout[1]), ("TRACE", "/fixture"), ("POST", signout[1] + "/"),
                         ("PUT", SESSIONS), ("DELETE", f"{SESSIONS}/7/stop")):
        assert refusal(await client.request(method, path, headers=headers)) == (403, "read_only_session")
    # A supplied operator credential does not change the mobile request's boundary.
    assert refusal(await client.post("/api/v1/users", headers={**headers, **OPERATOR}, content=b"{")) == (
        403, "read_only_session",
    )
    for method in ("GET", "HEAD"):
        assert (await client.request(method, "/fixture", headers=headers)).status_code == 204
    return [entry for entry in reached if entry not in (signout, ("GET", "/fixture"), ("HEAD", "/fixture"))]


async def test_old_phone_session_stays_read_only(user_store, inert):
    _, _, headers = await issue_session(user_store, "old-phone", role="admin", client="mobile")
    assert await check_write_table(inert, headers, (403, "supervisor_control_required")) == []


async def test_other_writes_stay_refused_with_control(user_store, inert):
    _, _, headers = await issue_session(user_store, "phone", role="admin", client="mobile", supervisor_control=True)
    assert sorted(await check_write_table(inert, headers, (204, None))) == sorted(CONTROL_WRITES)


async def test_bridge_ticket_stays_refused_with_control(user_store, inert):
    client, reached = inert
    _, _, headers = await issue_session(user_store, "phone", role="admin", client="mobile", supervisor_control=True)
    for path, purpose in ((f"{API}/agent-bridge/token", "interactive"), (f"{API}/agent-bridge/token", "attachment"),
                          (f"{API}/cc-bridge/token", "interactive"), (f"{SESSIONS}/7/terminal-ticket", "attachment")):
        response = await client.get(path, headers=headers, params={"target": "fixture:0.0", "purpose": purpose})
        assert refusal(response) == (403, "read_only_session"), (path, purpose)
    assert reached == []


@pytest.mark.parametrize("path", [
    "/supervisor-sessions/", "/supervisor-sessions/7/stop/", "//supervisor-sessions", "/supervisor-sessions/./7/stop",
    "/supervisor-sessions/8/../7/stop", "/supervisor-sessions/7a/stop", "/supervisor-sessions/+7/stop",
    "/supervisor-sessions/%D9%A7/stop", "/supervisor-sessions/7/stop%0A", "/supervisor-sessions/7/stop/more",
    "/supervisor-sessions/8%2F..%2F7/stop",
])
async def test_path_tricks_are_refused(user_store, inert, path):
    _, _, headers = await issue_session(user_store, "phone", client="mobile", supervisor_control=True)
    assert await raw_request(API + path, headers) == (403, "read_only_session")
    assert inert[1] == []


async def test_encoded_path_gets_the_decision_of_the_route_it_reaches(user_store, mobile_config):
    _, _, old = await issue_session(user_store, "old-phone", client="mobile")
    _, _, phone = await issue_session(user_store, "phone", client="mobile", supervisor_control=True)
    with gated_app(user_store):
        for path in ("/supervisor-sessions/7/%73top", "/supervisor-sessions%2F7%2Fstop"):
            assert await raw_request(API + path, old) == (403, "supervisor_control_required")
            # The answer of the stop route itself: there is no session 7.
            assert await raw_request(API + path, phone) == (404, "supervisor_session_missing")


@pytest.mark.parametrize("control", [False, True], ids=["old", "consenting"])
@pytest.mark.parametrize("header", [
    "Authorization", "X-Synth-City-Session-Token", "X-Synth-City-Proposed-Session-Token",
    "X-Synth-City-Supervisor-Session",
])
async def test_control_with_a_mail_token_or_supervisor_header_is_refused(user_store, inert, header, control):
    client, reached = inert
    _, _, headers = await issue_session(user_store, "phone", client="mobile", supervisor_control=control)
    for method, path in CONTROL_REQUESTS:
        response = await client.request(method, path, headers={**headers, header: "synthetic"})
        assert refusal(response) == (403, "mixed_credentials"), (method, path)
    assert reached == []


async def test_control_with_a_second_session_header_is_refused(user_store, inert):
    client, reached = inert
    _, _, phone = await issue_session(user_store, "phone", client="mobile", supervisor_control=True)
    _, _, browser = await issue_session(user_store, "browser")
    for method, path in CONTROL_REQUESTS:
        response = await client.request(method, path, headers=[*phone.items(), *browser.items()])
        assert refusal(response) == (403, "mixed_credentials"), (method, path)
    assert reached == []
    # The rule is for phones. A browser session may still come with the operator key.
    assert (await client.post(SESSIONS, headers={**browser, **OPERATOR})).status_code == 204


async def test_mobile_guard_uses_the_mounted_database_dependency(user_store, mobile_config, monkeypatch):
    _, _, mobile = await issue_session(user_store, "mobile-member", client="mobile")
    _, _, browser = await issue_session(user_store, "browser-member")

    async def inert_dispatch(scope, receive, send):
        await Response(status_code=204)(scope, receive, send)

    monkeypatch.setattr(app, "router", inert_dispatch)
    monkeypatch.setattr(app, "middleware_stack", None)
    default_db = Mock(side_effect=AssertionError("The mounted database override must be used"))
    monkeypatch.setattr(database, "AsyncSessionLocal", default_db)

    async with user_store() as db:
        async def override_db():
            yield db

        monkeypatch.setitem(app.dependency_overrides, database.get_db, override_db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert refusal(await client.post("/api/v1/users", headers=mobile)) == (403, "read_only_session")
            assert (await client.post("/api/v1/users", headers=browser)).status_code == 204
        assert not db.in_transaction()
    default_db.assert_not_called()


@pytest.mark.parametrize("mixed_credentials", [False, True], ids=["mobile", "mobile-and-operator"])
async def test_mobile_logout_revokes_the_current_session(user_store, mobile_config, monkeypatch, mixed_credentials):
    _, session_id, headers = await issue_session(user_store, "mobile-member", client="mobile")
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    signout_headers = {**headers, **OPERATOR} if mixed_credentials else headers
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get(f"{AUTH}/sessions", headers=headers)
        assert listed.status_code == 200
        assert [(row["id"], row["client"]) for row in listed.json()] == [(session_id, "mobile")]
        assert (await client.post(f"{AUTH}/sign-out", headers=signout_headers)).status_code == 204
        assert refusal(await client.get(f"{AUTH}/me", headers=headers)) == (401, "user_session_invalid")
    async with user_store() as db:
        assert (await db.get(UserSession, session_id)).revoked_at is not None


async def test_removing_user_revokes_mobile_session(user_store, mobile_config, monkeypatch):
    user_id, session_id, headers = await issue_session(user_store, "departing-mobile-member", client="mobile")
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"{AUTH}/me", headers=headers)).status_code == 200
        assert (await client.delete(f"/api/v1/users/{user_id}", headers=OPERATOR)).status_code == 204
        assert refusal(await client.get(f"{AUTH}/me", headers=headers)) == (401, "user_session_invalid")
    async with user_store() as db:
        assert (await db.get(UserSession, session_id)).revoked_at is not None


@pytest.mark.parametrize("bridge", ["agent_bridge", "cc_bridge"])
async def test_mobile_terminal_ticket_is_readonly(user_store, mobile_config, monkeypatch, bridge):
    user_id, session_id, headers = await issue_session(user_store, "mobile-admin", role="admin", client="mobile")
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    monkeypatch.setattr(discovery, "discover_agent_sessions", lambda *_: [
        {"tmux_target": "fixture:0.0", "pane_id": "%7", "pid": "1234"},
    ])
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session",
                        lambda target: "fixture" if target == "fixture:0.0" else None)
    router = import_module(f"app.api.v1.{bridge}.router")
    issue = Mock(return_value="synthetic-ticket")
    monkeypatch.setattr(router._terminal_tokens, "issue", issue)
    path = f"/api/v1/{bridge.replace('_', '-')}/token"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        params = {"target": "fixture:0.0"}
        accepted = await client.get(path, headers=headers, params={**params, "purpose": "readonly"})
        assert accepted.status_code == 200 and accepted.json() == {"token": "synthetic-ticket"}
        for purpose in ("interactive", "attachment"):
            response = await client.get(path, headers=headers, params={**params, "purpose": purpose})
            assert refusal(response) == (403, "read_only_session")
    from app.services.bridge_terminal_tokens import TicketPrincipal

    issue.assert_called_once_with("fixture:0.0", "readonly", principal=TicketPrincipal(user_id, session_id, False))


@pytest.mark.parametrize(("absolute_hours", "idle_minutes"), [(720, 10080), (26, 30)])
async def test_mobile_absolute_and_idle_limits(user_store, mobile_config, monkeypatch, absolute_hours, idle_minutes):
    config = Settings(_env_file=None)
    assert (config.mobile_session_max_hours, config.mobile_session_idle_minutes) == (720, 10080)
    mobile_config.mobile_session_max_hours, mobile_config.mobile_session_idle_minutes = absolute_hours, idle_minutes
    start = datetime(2026, 12, 13, 12)
    monkeypatch.setattr(user_sessions, "_utc_now", lambda: start)
    _, session_id, headers = await issue_session(user_store, "mobile-expiry", client="mobile")
    token = headers[USER_SESSION]
    expires = start + timedelta(hours=absolute_hours)
    idle_cutoff = start + timedelta(minutes=idle_minutes)
    async with user_store.begin() as db:
        row = await db.get(UserSession, session_id)
        assert row.expires_at == expires
        assert await user_sessions.resolve_session(db, token, idle_cutoff + timedelta(seconds=1)) is None
        assert await user_sessions.resolve_session(db, token, idle_cutoff - timedelta(seconds=1)) is not None
        await db.execute(update(UserSession).where(UserSession.id == session_id).values(
            last_used_at=expires - timedelta(minutes=1),
        ))
        assert await user_sessions.resolve_session(db, token, expires - timedelta(seconds=1)) is not None
        assert await user_sessions.resolve_session(db, token, expires) is None


async def test_sqlite_session_client_upgrade_preserves_existing_sessions(tmp_path, mobile_config):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old-clients.db'}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE user_sessions"))
            await conn.execute(text("""CREATE TABLE user_sessions (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES factory_users(id) ON DELETE CASCADE,
                token_sha256 VARCHAR(64) NOT NULL UNIQUE, client VARCHAR NOT NULL,
                created_at DATETIME NOT NULL, last_used_at DATETIME NOT NULL, expires_at DATETIME NOT NULL,
                revoked_at DATETIME, user_agent VARCHAR(200),
                CONSTRAINT ck_user_sessions_client CHECK (client IN ('browser', 'device'))
            )"""))
            await conn.execute(text("CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id)"))
        async with AsyncSession(engine) as db, db.begin():
            user = FactoryUser(display_name="Existing member", role="member")
            db.add(user)
            await db.flush()
            user_id = user.id
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            legacy = {kind: f"synthetic-legacy-{kind}" for kind in ("browser", "device")}
            for kind, token in legacy.items():  # this table predates the columns that create_session writes
                await db.execute(text(
                    "INSERT INTO user_sessions (user_id, token_sha256, client, created_at, last_used_at, expires_at) "
                    "VALUES (:user_id, :digest, :kind, :now, :now, :ends)"
                ), {"user_id": user_id, "digest": sha256(token.encode()).hexdigest(), "kind": kind, "now": now,
                    "ends": now + timedelta(hours=24)})
        async with engine.connect() as conn:
            await _run_sqlite_compat_migrations(conn)
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("PRAGMA foreign_key_check"))).all() == []
            assert "ix_user_sessions_user_id" in {
                row[1] for row in await conn.execute(text("PRAGMA index_list(user_sessions)"))
            }
        async with AsyncSession(engine) as db, db.begin():
            now = datetime.now(timezone.utc)
            for kind, token in legacy.items():
                row = await db.scalar(select(UserSession).where(UserSession.token_sha256 == sha256(token.encode()).hexdigest()))
                assert row.client == kind
                assert (await user_sessions.resolve_session(db, token, now)).id == user_id
            token = await user_sessions.create_session(db, user_id, "mobile", None)
            assert (await user_sessions.resolve_session(db, token, now)).id == user_id
    finally:
        await engine.dispose()
