"""Exercise session authority with synthetic credentials and an isolated database."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1.router import router
from app.config import Settings, settings
from app.database import Base, _run_sqlite_compat_migrations, get_db
from app.models.database import FactoryAuditEvent, FactoryUser, MailAgentSession, MailTeamMember, UserSession
from app.services import user_sessions
from app.services.agent_mail_service import agent_mail_service
from app.services.github_client import GithubUserProfile, github_client
from tests.users.test_users_api import OPERATOR, refusal, seed_directed_team, seed_user
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
AUTH = "/api/v1/auth"
USER_SESSION = "X-Synth-City-User-Session"
FIXTURE_SECRET = "synthetic-fixture-oauth-secret"


@pytest.fixture
def signin_config(monkeypatch):
    config = SimpleNamespace(
        github_oauth_client_id="synthetic-oauth-client",
        github_oauth_client_secret=FIXTURE_SECRET,
        synth_city_public_url="https://factory.invalid",
        github_device_flow_enabled=False,
        signin_required=False,
        mail_capability_tokens_required=True,
        operator_token=OPERATOR["X-Synth-City-Operator-Token"],
        user_session_idle_minutes=720,
        user_session_max_hours=168,
    )
    monkeypatch.setattr(user_sessions, "settings", config)
    monkeypatch.setattr(settings, "operator_token", config.operator_token)
    return config


@pytest_asyncio.fixture
async def client(user_store, signin_config):
    async def fixture_db():
        async with user_store() as db:  # Like the app's own: the route guard may commit the session's last use.
            yield db
            await db.commit()

    app = FastAPI()
    app.dependency_overrides[get_db] = fixture_db
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def issue_session(user_store, login, role="member", client="browser", user_agent=None):
    async with user_store.begin() as db:
        user = await seed_user(db, login, role)
        token = await user_sessions.create_session(db, user.id, client, user_agent)
        session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == user.id))
    return user.id, session_id, {USER_SESSION: token}


@pytest.fixture
def previewed_user(monkeypatch):
    async def profile(*, login):
        assert login == "other"
        return GithubUserProfile(91, login, "Other", None, None)

    monkeypatch.setattr(github_client, "get_user_profile", profile)
    return {"github_login": "other", "github_user_id": 91, "display_name": "Other", "role": "member"}


async def test_session_token_stored_hashed_only(user_store, tmp_path):
    user_id, session_id, headers = await issue_session(user_store, "member", user_agent="a" * 210)
    plaintext = headers[USER_SESSION]
    assert len(plaintext) >= 43
    assert plaintext.encode() not in (tmp_path / "users.db").read_bytes()
    async with user_store() as db:
        row = await db.get(UserSession, session_id)
        assert row.user_id == user_id
        assert row.token_sha256 == sha256(plaintext.encode()).hexdigest()
        assert row.user_agent == "a" * 200
        assert row.expires_at - row.created_at == timedelta(hours=168)


@pytest.mark.parametrize("factory_name", [None, "Fixture Factory"])
async def test_session_resolves_to_user_principal(client, user_store, monkeypatch, factory_name):
    if factory_name is None:
        monkeypatch.delenv("SYNTH_CITY_INSTANCE_NAME", raising=False)
    else:
        monkeypatch.setenv("SYNTH_CITY_INSTANCE_NAME", factory_name)
    user_id, _, headers = await issue_session(user_store, "member")
    async with user_store.begin() as db:
        await db.execute(update(FactoryUser).where(FactoryUser.id == user_id).values(
            github_avatar_url="https://avatars.invalid/member",
        ))
    result = await client.get(f"{AUTH}/me", headers=headers)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    instance_id = result.json()["instance_id"]
    assert UUID(instance_id).version == 4
    assert result.json() == {
        "user_id": user_id,
        "github_login": "member",
        "display_name": "member",
        "role": "member",
        "credential": "session",
        "directed_preset_ids": [],
        "github_avatar_url": "https://avatars.invalid/member",
        "instance_id": instance_id,
        "factory_name": factory_name,
        "controller_version": settings.app_version,
    }
    # #2402: the setting as-is, which bump-version.sh keeps equal to VERSION.
    assert result.json()["controller_version"] == (Path(__file__).parents[3] / "VERSION").read_text().strip()
    public = await client.get(f"{AUTH}/status")
    assert public.json() == {"signin_enabled": True, "device_flow_enabled": False, "instance_id": instance_id}
    assert refusal(await client.get(f"{AUTH}/me")) == (401, "signin_required")


@pytest.mark.parametrize("role", ["member", "admin"])
async def test_me_lists_directed_presets(client, user_store, role):
    user_id, _, headers = await issue_session(user_store, "director", role=role)
    async with user_store.begin() as db:
        other = await seed_user(db, "other director")
        first = await seed_directed_team(db, "first team", user_id)
        await seed_directed_team(db, "other team", other.id)
        second = await seed_directed_team(db, "second team", user_id)

    response = await client.get(f"{AUTH}/me", headers=headers)
    assert response.status_code == 200
    assert response.json()["directed_preset_ids"] == [first, second]


async def test_me_uses_all_only_for_emergency_key(client, user_store):
    user_id, _, headers = await issue_session(user_store, "admin", role="admin")
    async with user_store.begin() as db:
        team = await seed_directed_team(db, "admin's team", user_id)

    session = await client.get(f"{AUTH}/me", headers=headers)
    emergency = await client.get(f"{AUTH}/me", headers=OPERATOR)
    assert session.status_code == emergency.status_code == 200
    assert session.json()["directed_preset_ids"] == [team]
    assert emergency.json()["role"] == "admin"
    assert emergency.json()["credential"] == "emergency_key"
    assert emergency.json()["directed_preset_ids"] == "all"


@pytest.mark.parametrize("condition", ["expired", "idle", "revoked", "removed"])
async def test_expired_idle_revoked_sessions_refused(client, user_store, condition):
    user_id, session_id, headers = await issue_session(user_store, "member")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        row = await db.get(UserSession, session_id)
        if condition == "expired":
            row.expires_at = now - timedelta(seconds=1)
        elif condition == "idle":
            row.last_used_at = now - timedelta(minutes=721)
        elif condition == "revoked":
            row.revoked_at = now
        else:
            user = await db.get(FactoryUser, user_id)
            user.removed_at = now
    async with user_store() as db:
        assert await user_sessions.resolve_session(db, headers[USER_SESSION], now) is None
    assert refusal(await client.get(f"{AUTH}/me", headers=headers)) == (401, "user_session_invalid")


async def test_session_touch_is_throttled(user_store):
    user_id, session_id, headers = await issue_session(user_store, "member", client="device")
    async with user_store.begin() as db:
        row = await db.get(UserSession, session_id)
        start = row.last_used_at
        assert row.expires_at - row.created_at == timedelta(hours=24)
        for minutes, expected in [(4, start), (5, start + timedelta(minutes=5)), (9, start + timedelta(minutes=5))]:
            resolved = await user_sessions.resolve_session(db, headers[USER_SESSION], start + timedelta(minutes=minutes))
            assert resolved.id == user_id
            await db.refresh(row)
            assert row.last_used_at == expected


@pytest_asyncio.fixture
async def short_idle_session(user_store, signin_config, monkeypatch):
    signin_config.user_session_idle_minutes = 15
    start = datetime(2026, 1, 1)
    monkeypatch.setattr(user_sessions, "_utc_now", lambda: start)
    _, session_id, headers = await issue_session(user_store, "member")
    return start, session_id, headers[USER_SESSION]


@pytest.mark.parametrize("second_request,valid", [
    (timedelta(minutes=14, seconds=59), True),
    (timedelta(minutes=15, seconds=1), False),
], ids=["before", "after"])
async def test_idle_boundary_uses_recorded_activity(user_store, short_idle_session, second_request, valid):
    start, session_id, token = short_idle_session
    async with user_store.begin() as db:
        assert await user_sessions.resolve_session(db, token, start + timedelta(minutes=4, seconds=59)) is not None
        row = await db.get(UserSession, session_id)
        assert row.last_used_at == start

    async with user_store.begin() as db:
        result = await user_sessions.resolve_session(db, token, start + second_request)
        assert (result is not None) == valid


async def test_regular_use_stays_active_at_minimum_idle_limit(user_store, short_idle_session):
    start, _, token = short_idle_session
    for minutes in range(4, 61, 4):
        async with user_store.begin() as db:
            assert await user_sessions.resolve_session(db, token, start + timedelta(minutes=minutes)) is not None


async def test_inactivity_expires_session_at_minimum_idle_limit(user_store, short_idle_session):
    start, _, token = short_idle_session
    async with user_store.begin() as db:
        assert await user_sessions.resolve_session(db, token, start + timedelta(minutes=16)) is None


async def test_settings_reject_idle_limit_below_fifteen_minutes():
    with pytest.raises(ValidationError, match="greater than or equal to 15") as error:
        Settings(_env_file=None, user_session_idle_minutes=14)
    assert error.value.errors()[0]["loc"] == ("user_session_idle_minutes",)
    assert Settings(_env_file=None, user_session_idle_minutes=15).user_session_idle_minutes == 15


@pytest.mark.parametrize("token", ["synthetic-missing-session", ""])
async def test_invalid_session_header_is_401_not_anonymous(client, user_store, token):
    await issue_session(user_store, "other")
    result = await client.get(f"{AUTH}/me", headers={USER_SESSION: token})
    assert refusal(result) == (401, "user_session_invalid")
    assert refusal(await client.get(f"{AUTH}/me")) == (401, "signin_required")


@pytest.mark.parametrize("setting,off", [
    ("github_oauth_client_id", ""),
    ("github_oauth_client_secret", ""),
    ("operator_token", ""),
    ("synth_city_public_url", ""),
    ("mail_capability_tokens_required", False),
])
async def test_session_header_ignored_when_signin_off(client, signin_config, monkeypatch, setting, off):
    monkeypatch.setattr(signin_config, setting, off)
    monkeypatch.setattr(signin_config, "github_device_flow_enabled", True)
    stray = {USER_SESSION: "synthetic-invalid-header"}
    for method, route in (("GET", "/me"), ("GET", "/sessions"), ("POST", "/sign-out"), ("DELETE", "/sessions/1")):
        assert refusal(await client.request(method, f"{AUTH}{route}", headers=stray)) == (404, "signin_not_configured")
    result = await client.get(f"{AUTH}/status")
    assert result.status_code == 200
    instance_id = result.json()["instance_id"]
    assert UUID(instance_id).version == 4
    assert result.json() == {"signin_enabled": False, "device_flow_enabled": False, "instance_id": instance_id}
    assert refusal(await client.post("/api/v1/users", headers=stray, json={
        "github_login": "other", "display_name": "Other", "role": "member",
    })) == (401, "operator_token_required")


async def test_public_status_and_default_settings(client, signin_config, monkeypatch):
    monkeypatch.setenv("SYNTH_CITY_INSTANCE_NAME", "Synthetic configured name")
    status = (await client.get(f"{AUTH}/status")).json()
    instance_id = status["instance_id"]
    assert UUID(instance_id).version == 4
    assert status == {"signin_enabled": True, "device_flow_enabled": False, "instance_id": instance_id}
    monkeypatch.setattr(signin_config, "github_device_flow_enabled", True)
    assert (await client.get(f"{AUTH}/status")).json() == {
        "signin_enabled": True, "device_flow_enabled": True, "instance_id": instance_id,
    }
    monkeypatch.setattr(user_sessions, "settings", settings)
    assert (await client.get(f"{AUTH}/status")).json() == {
        "signin_enabled": False, "device_flow_enabled": False, "instance_id": instance_id,
    }


async def test_auth_instance_id_persists_across_process_starts(tmp_path):
    script = """
import asyncio
import json
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from app.api.v1.auth_sessions import router
from app.database import engine, init_db

async def main():
    await init_db()
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/auth/status")
        response.raise_for_status()
        print(json.dumps(response.json()))
    await engine.dispose()

asyncio.run(main())
"""

    def boot(database_name):
        run = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / database_name}",
                "TEST_INSTANCE": "true",
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True, text=True, timeout=30, check=True,
        )
        return json.loads(run.stdout)

    first = boot("factory.db")
    instance_id = first["instance_id"]
    assert UUID(instance_id).version == 4
    assert boot("factory.db") == first
    separate_id = boot("separate.db")["instance_id"]
    assert UUID(separate_id).version == 4
    assert separate_id != instance_id


async def test_cannot_issue_session_for_removed_user(user_store):
    async with user_store.begin() as db:
        user = await seed_user(db, "removed")
        user.removed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        with pytest.raises(ValueError, match="inactive user"):
            await user_sessions.create_session(db, user.id, "browser", None)
        assert await db.scalar(select(UserSession.id)) is None


async def test_removed_user_session_refused_everywhere(client, user_store, previewed_user, monkeypatch):
    from app import database
    from app.main import app
    from app.services.agent_bridge import discovery, terminal_access
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda target: "fixture")

    # #2191: with sign-in on, an interactive ticket needs an authenticated caller and a discovered session (pane id and
    # pid from one record); this one is synthetic, no tmux runs. The ticket route authenticates on the app session.
    monkeypatch.setattr(discovery, "discover_agent_sessions",
                        lambda *_: [{"tmux_target": "fixture-pane", "pane_id": "%9", "pid": "4242"}])
    user_id, session_id, headers = await issue_session(user_store, "admin", role="admin")
    write = "/api/v1/users"
    ticket = "/api/v1/agent-bridge/token"
    ticket_query = {"target": "fixture-pane", "purpose": "interactive"}
    readonly_query = {"target": "fixture-pane", "purpose": "readonly"}
    read = "/api/v1/users"
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mounted:
        assert (await mounted.get(read, headers=headers)).status_code == 200
        assert (await mounted.get(ticket, headers=headers, params=readonly_query)).status_code == 200
    assert (await client.get(f"{AUTH}/me", headers=headers)).status_code == 200
    assert (await client.post(write, headers=headers, json=previewed_user)).status_code == 201
    assert (await client.get(ticket, headers=headers, params=ticket_query)).status_code == 200
    assert (await client.delete(f"{write}/{user_id}", headers=OPERATOR)).status_code == 204
    async with user_store() as db:
        assert (await db.get(UserSession, session_id)).revoked_at is not None
    for response in (
        await client.get(f"{AUTH}/me", headers=headers),
        await client.post(write, headers=headers, json=previewed_user),
        await client.get(ticket, headers=headers, params=ticket_query),
    ):
        assert refusal(response) == (401, "user_session_invalid")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mounted:
        assert refusal(await mounted.get(read, headers=headers)) == (401, "user_session_invalid")
        response = await mounted.get(ticket, headers=headers, params=readonly_query)
        assert refusal(response) == (401, "user_session_invalid")


@pytest.mark.parametrize("mixed_authority", [False, True], ids=["user-only", "mixed"])
@pytest.mark.parametrize("with_operator_key", [False, True], ids=["session", "session-and-key"])
async def test_session_with_mail_session_refused_on_user_route(client, user_store, mixed_authority, with_operator_key):
    user_id, _, headers = await issue_session(user_store, "admin", role="admin")
    mail_token = "synthetic-user-sessions-mail-capability"
    async with user_store.begin() as db:
        member = MailTeamMember(identity_key="test-member", display_name="Test member", repo_id="fixture",
                                repo_path="/fixture", repo_name="fixture")
        db.add(member)
        await db.flush()
        mail = MailAgentSession(member_id=member.id, source="mcp", session_key="fixture-session",
                                mailbox_status="connected",
                                capability_token_hash=agent_mail_service.hash_capability_token(mail_token))
        db.add(mail)
    headers["X-Synth-City-Session-Token"] = mail_token
    if with_operator_key:
        headers.update(OPERATOR)
    if mixed_authority:
        result = await client.post("/api/v1/agent-teams/github-work-items/1/retry", headers=headers, json={})
    else:
        result = await client.post("/api/v1/users", headers=headers, json={
            "github_login": "other", "display_name": "Other", "role": "member",
        })
    assert refusal(result) == (403, "director_action_not_via_mail")
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.action_outcome == "rejected"))
        assert event.actor_kind == "operator"
        assert event.actor_user_id == user_id
        assert event.actor_session_id == mail.id
        assert event.actor_credential == "session"
        assert event.via == "mail_tool"


async def test_key_and_session_together_audited_as_emergency_key(client, user_store, previewed_user):
    user_id, _, headers = await issue_session(user_store, "member")
    assert refusal(await client.post("/api/v1/users", headers=headers, json=previewed_user)) == (403, "admin_required")
    result = await client.post("/api/v1/users", headers=headers | OPERATOR, json=previewed_user)
    assert result.status_code == 201
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        bootstrap = await db.scalar(select(FactoryUser).where(FactoryUser.is_bootstrap.is_(True)))
        assert event.actor_user_id == bootstrap.id != user_id
        assert (event.actor_kind, event.actor_credential, event.via) == ("operator", "emergency_key", "api")


@pytest.mark.parametrize("key", ["synthetic-wrong-director-key", ""])
async def test_wrong_key_does_not_fall_through_to_session(client, user_store, key):
    _, _, headers = await issue_session(user_store, "admin", role="admin")
    result = await client.get(f"{AUTH}/me", headers=headers | {"X-Synth-City-Operator-Token": key})
    assert refusal(result) == (401, "operator_token_invalid")


@pytest.mark.parametrize("key", ["synthetic-wrong-director-key", ""])
async def test_key_is_checked_before_mail_on_a_mixed_authority_route(client, user_store, key):
    _, _, headers = await issue_session(user_store, "admin", role="admin")
    url = "/api/v1/agent-teams/github-work-items/1/retry"
    mail_headers = {"X-Synth-City-Session-Token": "synthetic-unknown-mail-capability"}
    wrong_key = {"X-Synth-City-Operator-Token": key}
    result = await client.post(url, headers=headers | mail_headers | wrong_key, json={})
    assert refusal(result) == (401, "operator_token_invalid")
    result = await client.post(url, headers=headers | mail_headers | OPERATOR, json={})
    assert refusal(result) == (401, "session_token_invalid")
    result = await client.post(url, headers=mail_headers | wrong_key, json={})
    assert refusal(result) == (401, "session_token_invalid")


async def test_mail_session_with_wrong_key_unchanged_signin_off(client, user_store, signin_config, monkeypatch):
    monkeypatch.setattr(signin_config, "github_oauth_client_id", "")
    assert (await client.get(f"{AUTH}/status")).json()["signin_enabled"] is False

    mail_token = "synthetic-signin-off-mail-capability"
    async with user_store.begin() as db:
        member = MailTeamMember(identity_key="test-member", display_name="Test member", repo_id="fixture",
                                repo_path="/fixture", repo_name="fixture")
        db.add(member)
        await db.flush()
        db.add(MailAgentSession(
            member_id=member.id, source="mcp", session_key="fixture-session", mailbox_status="connected",
            capability_token_hash=agent_mail_service.hash_capability_token(mail_token),
        ))

    url = "/api/v1/agent-teams/github-work-items/-1/retry"
    mail_headers = {"X-Synth-City-Session-Token": mail_token}
    wrong_key = {"X-Synth-City-Operator-Token": "synthetic-wrong-director-key"}
    control = await client.post(url, headers=mail_headers, json={})
    result = await client.post(url, headers=mail_headers | wrong_key, json={})
    assert refusal(control) == refusal(result) == (404, "GitHub work item not found")


async def test_member_cannot_revoke_others_sessions(client, user_store):
    _, first, first_headers = await issue_session(user_store, "member")
    _, other, other_headers = await issue_session(user_store, "other")
    listing = await client.get(f"{AUTH}/sessions", headers=first_headers)
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [first]
    assert refusal(await client.delete(f"{AUTH}/sessions/{other}", headers=first_headers)) == (
        403, "user_session_revoke_forbidden",
    )
    assert (await client.get(f"{AUTH}/me", headers=other_headers)).status_code == 200
    assert (await client.delete(f"{AUTH}/sessions/{other}", headers=OPERATOR)).status_code == 204
    assert refusal(await client.get(f"{AUTH}/me", headers=other_headers)) == (401, "user_session_invalid")
    assert (await client.post(f"{AUTH}/sign-out", headers=first_headers)).status_code == 204
    assert refusal(await client.get(f"{AUTH}/me", headers=first_headers)) == (401, "user_session_invalid")


async def test_owner_can_delete_their_session(client, user_store):
    _, session_id, headers = await issue_session(user_store, "member")
    assert (await client.delete(f"{AUTH}/sessions/{session_id}", headers=headers)).status_code == 204
    assert refusal(await client.get(f"{AUTH}/me", headers=headers)) == (401, "user_session_invalid")
    assert refusal(await client.delete(f"{AUTH}/sessions/{session_id + 1}", headers=OPERATOR)) == (
        404, "user_session_not_found",
    )


async def test_no_token_in_caplog(client, user_store, caplog, tmp_path):
    user_id, _, headers = await issue_session(user_store, "admin", role="admin")
    response = await client.get(f"{AUTH}/sessions", headers=headers)
    assert response.status_code == 200
    change = await client.patch(f"/api/v1/users/{user_id}", headers=headers, json={"display_name": "Updated"})
    assert change.status_code == 200
    async with user_store() as db:
        audit = await db.scalar(select(FactoryAuditEvent))
        assert (audit.actor_kind, audit.actor_user_id, audit.actor_credential, audit.via) == (
            "operator", user_id, "session", "api",
        )
    visible = response.content + change.content + caplog.text.encode()
    for value in (headers[USER_SESSION], sha256(headers[USER_SESSION].encode()).hexdigest(), FIXTURE_SECRET):
        assert value.encode() not in visible
    persisted = (tmp_path / "users.db").read_bytes()
    assert headers[USER_SESSION].encode() not in persisted
    assert FIXTURE_SECRET.encode() not in persisted


async def test_session_schema_upgrades_existing_sqlite_users(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy-sessions.db'}")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("""CREATE TABLE factory_users (
                id INTEGER PRIMARY KEY, github_login VARCHAR UNIQUE, display_name VARCHAR NOT NULL,
                role VARCHAR NOT NULL, is_bootstrap BOOLEAN NOT NULL, created_at DATETIME NOT NULL, removed_at DATETIME
            )"""))
            await conn.execute(text("""INSERT INTO factory_users
                VALUES (7, 'legacy', 'Legacy member', 'member', 0, '2026-12-01 08:00:00', NULL)"""))
            await conn.run_sync(Base.metadata.create_all)
            await _run_sqlite_compat_migrations(conn)
            await _run_sqlite_compat_migrations(conn)
        async with AsyncSession(engine) as db, db.begin():
            legacy = await db.get(FactoryUser, 7)
            assert (legacy.github_login, legacy.github_user_id, legacy.github_avatar_url) == ("legacy", None, None)
            legacy.github_user_id = 2**34
            token = await user_sessions.create_session(db, legacy.id, "browser", None)
            assert (await user_sessions.resolve_session(db, token, datetime.now(timezone.utc))).id == legacy.id
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(FactoryUser(display_name="Duplicate", role="member", github_user_id=legacy.github_user_id))
                    await db.flush()
    finally:
        await engine.dispose()
