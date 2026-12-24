"""External Agent Mail orchestration API behavior."""
import asyncio
import hashlib
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base, configure_sqlite_connection, get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactoryUser, GithubWorkItem, MailAgentSession,
    MailExternalActor, MailMessage, MailReceipt, MailTeamMember, TeamDirector, TeamGithubScope, UserSession,
)
from app.models.schemas import MailExternalActorCreate, MailMessageCreate
from app.services import team_directors_service as user_policy
from app.services.agent_mail_service import ActorSendScopeError, agent_mail_service
from app.services.agent_team_supervisor_service import bind_supervisor
from app.services.external_agent_mail_service import (
    ExternalAgentMailAuthError, ExternalAgentMailCredentialError, external_agent_mail_service,
)
from app.services.github_client import GithubUserProfile
from app.services.principal import Principal
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import USER_SESSION_HEADER, create_session, revoke_session, revoke_user_sessions
from app.utils import peer_process
from app.utils.repo_utils import derive_repo_identity


@pytest_asyncio.fixture
async def client(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "test-director-key")
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def clean_external_rate_limits(monkeypatch):
    external_agent_mail_service._send_windows.clear()
    monkeypatch.setattr("app.services.agent_mail_service.discover_agent_sessions", lambda: [])


async def _member(db, repo_id, name):
    member = MailTeamMember(
        identity_key=f"repo:{repo_id}",
        repo_id=repo_id,
        repo_path=f"/tmp/{name}",
        repo_name=name,
        display_name=name,
    )
    db.add(member)
    await db.commit()
    await db.refresh(member)
    return member


async def _actor_token(client, key="openclaw", name="OpenClaw", *, kind="external_tool", headers=None):
    resp = await client.post(
        "/api/v1/external/agent-mail/actors",
        headers=DIRECTOR_HEADERS if headers is None else headers,
        json={
            "actor_key": key,
            "display_name": name,
            "kind": kind,
            "description": "local orchestrator",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    return body["token"], body["actor"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


ACTORS_PATH = "/api/v1/external/agent-mail/actors"
MEMBERS_PATH = "/api/v1/external/agent-mail/members"
DIRECTOR_HEADERS = {"X-Synth-City-Operator-Token": "test-director-key"}


async def _bind_roster_actor(client, preset_id, actor_id):
    response = await client.put(
        f"/api/v1/agent-teams/presets/{preset_id}/supervisor",
        headers=DIRECTOR_HEADERS,
        json={"actor_id": actor_id},
    )
    assert response.status_code == 200


@pytest_asyncio.fixture(params=[False, True], ids=["sign-in-off", "sign-in-on"])
async def tool_mail_world(request, client, db, monkeypatch):
    signin = request.param
    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client" if signin else "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "http://test")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    first, second = AgentTeamPreset(name="Bound send team"), AgentTeamPreset(name="Other send team")
    db.add_all([first, second])
    await db.flush()
    members, items = [], []
    for preset in (first, second):
        slot = AgentTeamSlot(
            preset_id=preset.id, position=0, display_name=preset.name, provider="codex-cli",
            repo_id="shared-send-repo", repo_path="/tmp/shared-send", repo_name="shared-send",
        )
        scope = TeamGithubScope(
            preset_id=preset.id, repo_owner="test", repo_name="empty-audience", repo_path="/tmp/empty-audience",
        )
        db.add_all([slot, scope])
        await db.flush()
        members.append(await agent_mail_service.get_or_create_slot_member(db, slot))
        item = GithubWorkItem(
            scope_id=scope.id, issue_number=1, issue_title="Empty broadcast fixture",
            issue_url="https://github.com/test/empty-audience/issues/1", github_updated_at=datetime.utcnow(),
        )
        db.add(item)
        await db.flush()
        items.append(item)
    await db.commit()
    token, actor = await _actor_token(client)
    await _bind_roster_actor(client, first.id, actor["id"])
    return SimpleNamespace(
        team_ids=(first.id, second.id), member_ids=[member.id for member in members],
        empty_item_ids=[item.id for item in items], headers=_auth(token), actor_id=actor["id"],
        signin=signin,
    )


async def _mail_write_counts(db):
    return (
        await db.scalar(select(func.count()).select_from(MailMessage)),
        await db.scalar(select(func.count()).select_from(MailReceipt)),
    )


def _assert_scoped_send_refused(response):
    assert response.status_code == 403
    assert response.json() == {"detail": "supervisor_actor_not_bound"}


def _assert_thread_not_found(response):
    assert response.status_code == 404
    assert response.json() == {"detail": "thread_not_found"}


def _assert_browser_send_refused(response):
    assert response.status_code == 403
    assert response.json() == {"detail": "external_actor_send_forbidden"}


async def _browser_user(db, name, role, *, team_id=None):
    user = FactoryUser(display_name=name, role=role)
    db.add(user)
    await db.flush()
    if team_id is not None:
        db.add(TeamDirector(preset_id=team_id, user_id=user.id))
    session_token = await create_session(db, user.id, "browser", None)
    await db.commit()
    return user.id, {USER_SESSION_HEADER: session_token}


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_actor_inventory_requires_director_and_omits_token_material(client):
    active_token, active = await _actor_token(client, "alpha", "Alpha")
    revoked_token, revoked = await _actor_token(client, "beta", "Beta")
    assert (await client.get(f"{ACTORS_PATH}/me", headers=_auth(active_token))).status_code == 200
    assert (await client.post(f"{ACTORS_PATH}/{revoked['id']}/revoke", headers=DIRECTOR_HEADERS)).status_code == 200

    for headers in ({}, _auth(active_token), {"X-Synth-City-Operator-Token": "invalid"}):
        assert (await client.get(ACTORS_PATH, headers=headers)).status_code == 401

    response = await client.get(ACTORS_PATH, headers=DIRECTOR_HEADERS)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert '"token"' not in response.text
    assert '"token_hash"' not in response.text
    for token in (active_token, revoked_token):
        assert token not in response.text
        assert hashlib.sha256(token.encode()).hexdigest() not in response.text
    active_row, revoked_row = response.json()
    assert active_row == {
        "id": active["id"], "actor_key": "alpha", "display_name": "Alpha", "kind": "external_tool",
        "created_at": active["created_at"], "last_used_at": active_row["last_used_at"], "revoked_at": None,
    }
    assert active_row["last_used_at"] is not None
    assert revoked_row["id"] == revoked["id"]
    assert revoked_row["revoked_at"] is not None


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_actor_credential_lifecycle_and_audit(client, db):
    old, actor = await _actor_token(client)
    path = f"{ACTORS_PATH}/{actor['id']}"
    me = f"{ACTORS_PATH}/me"

    rotated = await client.post(f"{path}/rotate", headers=DIRECTOR_HEADERS)
    assert rotated.status_code == 200
    assert rotated.headers["Cache-Control"] == "no-store"
    rotated_token = rotated.json()["token"]
    assert rotated.json()["actor"]["id"] == actor["id"]
    assert (await client.get(me, headers=_auth(old))).status_code == 401
    assert (await client.get(me, headers=_auth(rotated_token))).status_code == 200
    assert (await client.post("/api/v1/external/agent-mail/supervisor-checkin",
                              headers=_auth(rotated_token), json={"preset_id": 1})).status_code == 422

    revoked = await client.post(f"{path}/revoke", headers=DIRECTOR_HEADERS)
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    assert revoked.json()["revoked_by"] == "shared-operator-credential"
    revoker = select(MailExternalActor.revoked_by).where(MailExternalActor.id == actor["id"])
    assert await db.scalar(revoker) == "shared-operator-credential"
    assert "token" not in revoked.json()
    assert (await client.get(me, headers=_auth(rotated_token))).status_code == 401
    assert (await client.get("/api/v1/external/agent-mail/supervisor-inbox",
                             headers=_auth(rotated_token))).status_code == 401
    assert (await client.post("/api/v1/external/agent-mail/supervisor-checkin",
                              headers=_auth(rotated_token), json={"preset_id": 1})).status_code == 401
    assert (await client.post(f"{path}/rotate", headers=DIRECTOR_HEADERS)).status_code == 409
    payload = {"actor_key": actor["actor_key"], "display_name": "Updated name"}
    assert (await client.post(ACTORS_PATH, headers=DIRECTOR_HEADERS, json=payload)).status_code == 409

    restored = await client.post(f"{path}/restore", headers=DIRECTOR_HEADERS)
    assert restored.status_code == 200
    assert restored.json()["actor"]["id"] == actor["id"]
    assert restored.json()["actor"]["revoked_by"] is None
    assert await db.scalar(revoker) is None
    restored_token = restored.json()["token"]
    assert (await client.get(me, headers=_auth(rotated_token))).status_code == 401
    assert (await client.get(me, headers=_auth(restored_token))).status_code == 200
    assert (await client.post(f"{path}/restore", headers=DIRECTOR_HEADERS)).status_code == 409

    upsert = await client.post(ACTORS_PATH, headers=DIRECTOR_HEADERS, json=payload)
    assert upsert.status_code == 200
    assert upsert.json()["actor"]["id"] == actor["id"]
    assert upsert.json()["actor"]["display_name"] == "Updated name"
    assert (await client.get(me, headers=_auth(restored_token))).status_code == 401
    assert (await client.get(me, headers=_auth(upsert.json()["token"]))).status_code == 200

    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.source.in_(
            ("external_agent_mail.rotate_actor", "external_agent_mail.revoke_actor", "external_agent_mail.restore_actor")
        ),
    ).order_by(FactoryAuditEvent.id))).all()
    assert [event.source for event in events] == [
        f"external_agent_mail.{action}_actor" for action in ("rotate", "revoke", "restore", "rotate")
    ]
    for event in events:
        assert event.actor_kind == "operator" and event.via == "api"
        assert event.context_snapshot["external_actor_id"] == actor["id"]
        stored = repr([getattr(event, column.name) for column in FactoryAuditEvent.__table__.columns])
        for token in (old, rotated_token, restored_token, upsert.json()["token"]):
            assert token not in stored
            assert hashlib.sha256(token.encode()).hexdigest() not in stored


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_actor_credential_writes_require_director_and_keep_fresh_bootstrap(client, db, monkeypatch):
    old, actor = await _actor_token(client)
    path = f"{ACTORS_PATH}/{actor['id']}"
    member = await _member(db, "repo-actor-rotation", "actor-rotation")
    session_token = "synthetic-mail-session"
    db.add(MailAgentSession(member_id=member.id, provider="codex-cli", source="mcp",
        session_key="mcp:actor-rotation", cwd=member.repo_path, mailbox_status="connected",
        capability_token_hash=agent_mail_service.hash_capability_token(session_token)))
    await db.commit()
    endpoints = [(f"{path}/{action}", None) for action in ("revoke", "rotate", "restore")]
    endpoints.append((ACTORS_PATH, {"actor_key": actor["actor_key"], "display_name": "Changed"}))
    for endpoint, payload in endpoints:
        assert (await client.post(endpoint, json=payload)).status_code == 401
        mail = await client.post(endpoint, json=payload, headers={
            **DIRECTOR_HEADERS, "X-Synth-City-Session-Token": session_token,
        })
        assert mail.status_code == 403
    monkeypatch.setattr(settings, "operator_token", "")
    for endpoint, payload in endpoints:
        assert (await client.post(endpoint, json=payload)).status_code == 503
    fresh = await client.post(ACTORS_PATH, json={"actor_key": "fresh-bootstrap", "display_name": "Bootstrap"})
    assert fresh.status_code == 200
    assert (await client.get(f"{ACTORS_PATH}/me", headers=_auth(fresh.json()["token"]))).status_code == 200
    assert (await client.get(f"{ACTORS_PATH}/me", headers=_auth(old))).status_code == 200


@pytest_asyncio.fixture
async def concurrent_actor_client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "test-director-key")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'actors.sqlite'}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def override():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = override
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, sessions
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_concurrent_fresh_bootstrap_cannot_rotate_the_winning_actor(concurrent_actor_client, monkeypatch):
    client, _ = concurrent_actor_client
    monkeypatch.setattr(settings, "operator_token", "")
    lookup = external_agent_mail_service.actor_id_for_key
    both_saw_absence = asyncio.Event()
    arrivals = 0

    async def wait_after_absent_lookup(db, key):
        nonlocal arrivals
        actor_id = await lookup(db, key)
        if actor_id is None:
            arrivals += 1
            if arrivals == 2:
                both_saw_absence.set()
            await asyncio.wait_for(both_saw_absence.wait(), timeout=5)
        return actor_id

    monkeypatch.setattr(external_agent_mail_service, "actor_id_for_key", wait_after_absent_lookup)
    responses = await asyncio.gather(*(client.post(ACTORS_PATH, json={
        "actor_key": "raced-bootstrap", "display_name": name,
    }) for name in ("First caller", "Second caller")))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response.json() for response in responses if response.status_code == 200)
    refused = next(response.json() for response in responses if response.status_code == 409)
    assert refused == {"detail": "external_actor_key_exists"}
    me = await client.get(f"{ACTORS_PATH}/me", headers=_auth(winner["token"]))
    assert me.json()["id"] == winner["actor"]["id"]
    assert me.json()["display_name"] == winner["actor"]["display_name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["rotate", "revoke"])
@pytest.mark.invariant
async def test_actor_authentication_fences_a_credential_change_after_the_lookup(
    concurrent_actor_client, monkeypatch, action,
):
    client, sessions = concurrent_actor_client
    old, actor = await _actor_token(client)
    changed = None
    async with sessions() as reader:
        execute = reader.execute

        async def change_credential_after_lookup(*args, **kwargs):
            nonlocal changed
            result = await execute(*args, **kwargs)
            changed = await client.post(f"{ACTORS_PATH}/{actor['id']}/{action}", headers=DIRECTOR_HEADERS)
            assert changed.status_code == 200
            return result

        monkeypatch.setattr(reader, "execute", change_credential_after_lookup)
        with pytest.raises(ExternalAgentMailAuthError, match="Invalid bearer token"):
            await external_agent_mail_service.authenticate_actor(reader, old, local=True)
    assert changed is not None
    me = f"{ACTORS_PATH}/me"
    assert (await client.get(me, headers=_auth(old))).status_code == 401
    if action == "rotate":
        assert (await client.get(me, headers=_auth(changed.json()["token"]))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_actor_rotation_rolls_back_if_audit_write_fails(client, monkeypatch):
    from app.services import factory_audit_service

    old, actor = await _actor_token(client)

    async def refuse_audit(*args, **kwargs):
        raise factory_audit_service.AuditWriteError("synthetic failure")

    monkeypatch.setattr(factory_audit_service, "record_event", refuse_audit)
    result = await client.post(f"{ACTORS_PATH}/{actor['id']}/rotate", headers=DIRECTOR_HEADERS)
    assert result.status_code == 503
    assert result.json() == {"detail": "external_actor_audit_unavailable"}
    assert (await client.get(f"{ACTORS_PATH}/me", headers=_auth(old))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("signin", [False, True], ids=["sign-in-off", "sign-in-on"])
async def test_external_actor_registration_and_auth(client, db, monkeypatch, signin):
    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client" if signin else "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "http://test")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    member = await _member(db, "repo-alpha", "alpha")
    token, actor = await _actor_token(client)

    assert actor["display_name"] == "OpenClaw"

    unauthenticated = await client.get(MEMBERS_PATH)
    assert unauthenticated.status_code == 401

    resp = await client.get(MEMBERS_PATH, headers=_auth(token))
    assert resp.status_code == 200
    assert [entry["id"] for entry in resp.json()["members"]] == ([] if signin else [member.id])

    me = await client.get("/api/v1/external/agent-mail/actors/me", headers=_auth(token))
    assert me.status_code == 200
    assert me.json()["actor_key"] == "openclaw"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_actor_roster_follows_current_team_bindings(client, db, monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    first = AgentTeamPreset(name="First roster team")
    second = AgentTeamPreset(name="Second roster team")
    db.add_all([first, second])
    await db.flush()
    members = []
    for preset in (first, second):
        slot = AgentTeamSlot(
            preset_id=preset.id, position=0, display_name=preset.name, provider="codex-cli",
            repo_id="shared-roster-repo", repo_path="/tmp/shared-roster", repo_name="shared-roster",
        )
        db.add(slot)
        await db.flush()
        members.append(await agent_mail_service.get_or_create_slot_member(db, slot))
    first_member, second_member = members
    standalone = await _member(db, "standalone-roster-repo", "Standalone participant")
    token, actor = await _actor_token(client)

    await _bind_roster_actor(client, first.id, actor["id"])
    # A current binding restricts this roster even if its historical flag is missing.
    actor_row = await db.get(MailExternalActor, actor["id"])
    actor_row.was_bound_as_supervisor = False
    await db.commit()
    response = await client.get(MEMBERS_PATH, headers=_auth(token))
    assert response.status_code == 200
    visible = response.json()["members"]
    assert [member["id"] for member in visible] == [first_member.id]
    assert visible[0]["team_preset_id"] == first.id
    assert visible[0]["agent_status"]["session_state"] == "offline"
    assert visible[0]["agent_status"]["wake_state"] == "cannot_wake"
    assert visible[0]["agent_status"]["wake_reason"] == "wake_target_unbound"

    await _bind_roster_actor(client, second.id, actor["id"])
    response = await client.get(MEMBERS_PATH, headers=_auth(token))
    assert response.status_code == 200
    assert {member["id"] for member in response.json()["members"]} == {first_member.id, second_member.id}

    await _bind_roster_actor(client, first.id, None)
    response = await client.get(MEMBERS_PATH, headers=_auth(token))
    assert response.status_code == 200
    assert [member["id"] for member in response.json()["members"]] == [second_member.id]

    await _bind_roster_actor(client, second.id, None)
    response = await client.get(MEMBERS_PATH, headers=_auth(token))
    assert response.status_code == 200
    assert response.json()["members"] == []

    operator_roster = await client.get("/api/v1/agent-mail/team?sync=false", headers=DIRECTOR_HEADERS)
    assert operator_roster.status_code == 200
    assert {member["id"] for member in operator_roster.json()["members"]} == {
        first_member.id, second_member.id, standalone.id,
    }


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_supervisor_tool_direct_and_thread_sends_follow_bindings(client, db, tool_mail_world, monkeypatch):
    world = tool_mail_world
    first, second = world.member_ids
    external = "/api/v1/external/agent-mail"

    wake_calls = []

    async def record_wake(_db, recipient_ids):
        wake_calls.append(recipient_ids)
        return {}

    monkeypatch.setattr(agent_mail_service, "wake_members_with_results", record_wake)
    for endpoint in ("messages", "context-requests", "handoffs"):
        sent = await client.post(f"{external}/{endpoint}", headers=world.headers, json={
            "recipient_member_id": first, "body_markdown": "Bound team only",
        })
        assert sent.status_code == 200
        assert [row["member_id"] for row in sent.json()["recipients"]] == [first]
        before = await _mail_write_counts(db)
        wake_count = len(wake_calls)
        for outsider in (second, 100000):
            refused = await client.post(f"{external}/{endpoint}", headers=world.headers, json={
                "recipient_member_id": outsider, "body_markdown": "Refused",
            })
            _assert_scoped_send_refused(refused)
        assert await _mail_write_counts(db) == before
        assert len(wake_calls) == wake_count

    root = sent.json()["message"]["id"]
    reply_path = f"{external}/threads/{root}/replies"
    assert (await client.post(reply_path, headers=world.headers, json={"body_markdown": "Still bound"})).status_code == 200

    unresolved_reply_path = f"{external}/threads/100000/replies"
    unresolved_reply = {"body_markdown": "Unresolved reply"}
    before = await _mail_write_counts(db)
    wake_count = len(wake_calls)
    _assert_thread_not_found(await client.post(unresolved_reply_path, headers=world.headers, json=unresolved_reply))
    assert await _mail_write_counts(db) == before
    assert len(wake_calls) == wake_count

    await _bind_roster_actor(client, world.team_ids[0], None)
    before = await _mail_write_counts(db)
    wake_count = len(wake_calls)
    _assert_scoped_send_refused(await client.post(reply_path, headers=world.headers, json={"body_markdown": "Removed"}))
    _assert_thread_not_found(await client.post(unresolved_reply_path, headers=world.headers, json=unresolved_reply))
    _assert_scoped_send_refused(await client.post(f"{external}/messages", headers=world.headers, json={
        "recipient_member_id": first, "body_markdown": "Removed",
    }))
    assert await _mail_write_counts(db) == before
    assert len(wake_calls) == wake_count

    # Operator provisioning does not record a browser user, irrespective of the tab's profile.
    tab, _ = await _actor_token(client, "deck-ui-fixture", "Browser tab", kind="supervisor")
    tab_send = await client.post(f"{external}/messages", headers=_auth(tab), json={
        "recipient_member_id": second, "body_markdown": "Legacy browser",
    })
    legacy = await client.post(unresolved_reply_path, headers=_auth(tab), json=unresolved_reply)
    _assert_thread_not_found(legacy)
    if world.signin:
        _assert_browser_send_refused(tab_send)
    else:
        assert tab_send.status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_browser_actor_sends_follow_the_current_user_scope(client, db, tool_mail_world, monkeypatch):
    world = tool_mail_world
    first, second = world.member_ids
    admin_id, admin = await _browser_user(db, "Browser admin", "admin")
    member_id, member = await _browser_user(db, "Browser member", "member", team_id=world.team_ids[0])
    external = "/api/v1/external/agent-mail"
    wakes = []

    async def record_wake(_db, recipient_ids):
        wakes.append(recipient_ids)
        return {}

    monkeypatch.setattr(agent_mail_service, "wake_members_with_results", record_wake)
    for role, session, user_id, allowed in (("admin", admin, admin_id, {first, second}),
                                             ("member", member, member_id, {first}),
                                             ("unrecorded", None, None, set())):
        headers = session if world.signin else None
        token, actor = await _actor_token(client, f"browser-{role}", role, kind="supervisor", headers=headers)
        owner = await db.scalar(select(MailExternalActor.browser_user_id).where(MailExternalActor.id == actor["id"]))
        assert owner == (user_id if world.signin else None)
        for recipient in (first, second):
            before, wake_count = await _mail_write_counts(db), len(wakes)
            response = await client.post(f"{external}/messages", headers=_auth(token), json={
                "recipient_member_id": recipient, "body_markdown": "Tab message",
            })
            if not world.signin or recipient in allowed:
                assert response.status_code == 200
                assert [row["member_id"] for row in response.json()["recipients"]] == [recipient]
            else:
                _assert_browser_send_refused(response)
                assert await _mail_write_counts(db) == before
                assert len(wakes) == wake_count
        if world.signin and role == "member":
            before, wake_count = await _mail_write_counts(db), len(wakes)
            for kind, target in (("repository", "shared-send-repo"), ("work_item", world.empty_item_ids[1])):
                response = await client.post(f"{external}/broadcasts", headers=_auth(token), json={
                    "audience_type": kind, "audience_id": str(target), "body_markdown": "Tab broadcast",
                })
                _assert_browser_send_refused(response)
            assert await _mail_write_counts(db) == before
            assert len(wakes) == wake_count
            await _bind_roster_actor(client, world.team_ids[1], actor["id"])
            for recipient in (first, second):
                _assert_browser_send_refused(await client.post(f"{external}/messages", headers=_auth(token), json={
                    "recipient_member_id": recipient, "body_markdown": "Both scopes apply",
                }))
            assert await _mail_write_counts(db) == before
            assert len(wakes) == wake_count


async def _seed_browser_actors(db, user_id, count, *, created=None, oldest_offset=0):
    """Populate an isolated database with already registered tab identities."""
    created = created or datetime(2026, 12, 1)
    rows = [
        MailExternalActor(
            actor_key=f"fixture-tab-{user_id}-{oldest_offset + index}",
            display_name="Registered fixture tab", kind="browser",
            token_hash=hashlib.sha256(f"fixture-digest-{user_id}-{oldest_offset + index}".encode()).hexdigest(),
            browser_user_id=user_id, browser_admission=0,
            created_at=created + timedelta(seconds=oldest_offset + index),
        )
        for index in range(count)
    ]
    db.add_all(rows)
    await db.commit()
    return [actor.id for actor in rows]


async def _live_browser_actor_ids(db, user_id):
    return set(await db.scalars(select(MailExternalActor.id).where(
        MailExternalActor.browser_user_id == user_id,
        MailExternalActor.revoked_at.is_(None),
    )))


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
@pytest.mark.parametrize("operation", ["new_tab", "operator_restore"])
async def test_browser_actor_capacity_retires_oldest_within_one_admission(client, db, tool_mail_world, operation):
    user_id, headers = await _browser_user(db, "Capacity fixture", "member")
    other_id, _ = await _browser_user(db, "Separate fixture", "member")
    initial = await _seed_browser_actors(db, user_id, 8)
    other = await _seed_browser_actors(db, other_id, 1)
    if operation == "operator_restore":
        restored_id, = await _seed_browser_actors(db, user_id, 1, oldest_offset=8)
        revoke = await client.post(f"{ACTORS_PATH}/{restored_id}/revoke", headers=DIRECTOR_HEADERS)
        assert revoke.status_code == 200
        restore = await client.post(f"{ACTORS_PATH}/{restored_id}/restore", headers=DIRECTOR_HEADERS)
        assert restore.status_code == 200
        actor_id, token = restore.json()["actor"]["id"], restore.json()["token"]
        assert actor_id == restored_id
    else:
        token, actor = await _actor_token(client, "normal-capacity-tab", headers=headers)
        actor_id = actor["id"]

    assert await _live_browser_actor_ids(db, user_id) == {*initial[1:], actor_id}
    assert await _live_browser_actor_ids(db, other_id) == set(other)
    assert await db.get(MailExternalActor, initial[0], populate_existing=True) is not None
    assert (await client.get(f"{ACTORS_PATH}/me", headers=_auth(token))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
async def test_reopening_capacity_retired_tab_preserves_identity_and_explicit_revocation(client, db, tool_mail_world):
    user_id, headers = await _browser_user(db, "Reopen fixture", "member")
    key = "legitimate-tab-reopen"
    old_token, old_actor = await _actor_token(client, key, headers=headers)
    # The fixture fill is newer than the existing tab.
    start = datetime.utcnow() + timedelta(seconds=1)
    await _seed_browser_actors(db, user_id, 7, created=start)
    _, new_actor = await _actor_token(client, "legitimate-tab-new", headers=headers)
    assert old_actor["id"] not in await _live_browser_actor_ids(db, user_id)
    assert new_actor["id"] in await _live_browser_actor_ids(db, user_id)

    new_token, reopened = await _actor_token(client, key, headers=headers)
    assert reopened["id"] == old_actor["id"]
    live = await _live_browser_actor_ids(db, user_id)
    assert len(live) == 8 and reopened["id"] in live
    me = f"{ACTORS_PATH}/me"
    assert (await client.get(me, headers=_auth(old_token))).status_code == 401
    assert (await client.get(me, headers=_auth(new_token))).status_code == 200

    revoke = await client.post(f"{ACTORS_PATH}/{reopened['id']}/revoke", headers=DIRECTOR_HEADERS)
    assert revoke.status_code == 200
    refused = await client.post(ACTORS_PATH, headers=headers, json={"actor_key": key, "display_name": "Same tab"})
    assert refused.status_code == 409
    assert refused.json() == {"detail": "external_actor_state_conflict"}
    assert (await client.get(me, headers=_auth(new_token))).status_code == 401


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_parallel_browser_registrations_share_the_admission_cap(concurrent_actor_client, monkeypatch):
    client, sessions = concurrent_actor_client
    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "http://test")
    async with sessions() as db:
        user_id, headers = await _browser_user(db, "Parallel fixture", "member")
        initial = await _seed_browser_actors(db, user_id, 7)

    results = await asyncio.gather(
        _actor_token(client, "normal-tab-one", headers=headers),
        _actor_token(client, "normal-tab-two", headers=headers),
    )

    async with sessions() as db:
        assert await _live_browser_actor_ids(db, user_id) == {
            *initial[1:], *(actor["id"] for _, actor in results),
        }


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
@pytest.mark.parametrize("mismatch", ["user", "admission"])
async def test_browser_registration_preserves_existing_actor_ownership(client, db, tool_mail_world, mismatch):
    user_id, headers = await _browser_user(db, "Requested tab owner", "member")
    other_id, _ = await _browser_user(db, "Separate tab owner", "member")
    key = "legitimate-tab-ownership"
    expected_key = hashlib.sha256(f"{user_id}:0:{key}".encode()).hexdigest()
    db.add(MailExternalActor(
        actor_key=f"browser-{expected_key}", display_name="Previously registered fixture",
        token_hash=hashlib.sha256(b"synthetic-existing-tab").hexdigest(),
        browser_user_id=other_id if mismatch == "user" else user_id,
        browser_admission=0 if mismatch == "user" else 1,
    ))
    await db.commit()

    response = await client.post(ACTORS_PATH, headers=headers, json={"actor_key": key, "display_name": "Same tab"})
    assert response.status_code == 409
    assert response.json() == {"detail": "external_actor_state_conflict"}


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_browser_provisioning_serializes_with_policy_changes(concurrent_actor_client, monkeypatch):
    _, sessions = concurrent_actor_client
    async with sessions() as db:
        admin = Principal(await bootstrap_user_id(db), "admin", "emergency_key", "api")
        user_id, _ = await _browser_user(db, "Provisioning transaction fixture", "member")
        session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == user_id))

    async with sessions() as provisioning, sessions() as policy:
        await policy.execute(text("PRAGMA busy_timeout = 0"))
        scalar = provisioning.scalar

        async def change_policy_during_provision(*args, **kwargs):
            result = await scalar(*args, **kwargs)
            if "SELECT factory_users.browser_actor_admission" in str(args[0]):
                # The provisioning transaction owns the writer slot by the time it reads admission.
                with pytest.raises(OperationalError, match="database is locked"):
                    await user_policy.remove_user(policy, admin, user_id)
                await policy.rollback()
            return result

        monkeypatch.setattr(provisioning, "scalar", change_policy_during_provision)
        provisioned = await external_agent_mail_service.provision_browser_actor(
            provisioning, MailExternalActorCreate(actor_key="transaction-fixture", display_name="Fixture"),
            user_id, session_id, {"actor_kind": "operator", "actor_reference": "fixture-user"},
        )
        await user_policy.remove_user(policy, admin, user_id)
        await policy.commit()
        assert await policy.scalar(select(MailExternalActor.revoked_at).where(
            MailExternalActor.id == provisioned.actor.id,
        ))


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_actor_authentication_limits_the_lookup_to_the_digest(client, db):
    token, actor = await _actor_token(client)
    statements = []
    connection = (await db.connection()).sync_connection

    def observe_lookup(_connection, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("SELECT") and "FROM mail_external_actors" in statement:
            statements.append(statement)

    event.listen(connection, "before_cursor_execute", observe_lookup)
    try:
        matched = await external_agent_mail_service.authenticate_actor(db, token, local=True)
    finally:
        event.remove(connection, "before_cursor_execute", observe_lookup)

    assert matched.id == actor["id"] and matched.last_used_at is not None
    assert statements and all("mail_external_actors.token_hash = ?" in statement for statement in statements)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_signin_off_preserves_loopback_only_legacy_actor_registration(client, monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    payload = {"actor_key": "existing-legacy-boundary", "display_name": "Fixture tool"}
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as remote:
        refused = await remote.post(ACTORS_PATH, headers=DIRECTOR_HEADERS, json=payload)
    assert refused.status_code == 403
    assert (await client.post(ACTORS_PATH, headers=DIRECTOR_HEADERS, json=payload)).status_code == 200

@pytest.mark.asyncio
@pytest.mark.invariant
async def test_browser_tab_rotation_preserves_only_the_verified_users_actor(client, db, monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "http://test")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    first_id, first = await _browser_user(db, "First tab user", "admin")
    second_id, second = await _browser_user(db, "Second tab user", "member")
    recipient = await _member(db, "browser-tab-repo", "Thread recipient")
    sent_path = "/api/v1/external/agent-mail/messages"
    key = "reused-tab-key"
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as remote:
        first_token, first_actor = await _actor_token(remote, key, headers=first)
        response = await remote.post(ACTORS_PATH, headers=DIRECTOR_HEADERS, json={
            "actor_key": "legacy-operator", "display_name": "Operator fixture",
        })
        assert response.status_code == 403
    message = await client.post(sent_path, headers=_auth(first_token), json={
        "recipient_member_id": recipient.id, "body_markdown": "Original tab thread",
    })
    assert message.status_code == 200
    thread_id = message.json()["message"]["id"]
    rotated, same_actor = await _actor_token(client, key, headers=first)
    other_token, other_actor = await _actor_token(client, key, headers=second)
    assert same_actor["id"] == first_actor["id"]
    assert other_actor["id"] != first_actor["id"]
    owners = dict((await db.execute(select(MailExternalActor.id, MailExternalActor.browser_user_id))).all())
    assert owners[first_actor["id"]] == first_id and owners[other_actor["id"]] == second_id
    with pytest.raises(ExternalAgentMailCredentialError, match="external_actor_state_conflict"):
        await external_agent_mail_service.change_actor_credential(
            db, first_actor["id"], "rotate", {"actor_kind": "operator", "actor_reference": "fixture-user"},
            browser_user_id=second_id,
        )
    with pytest.raises(ExternalAgentMailCredentialError, match="external_actor_state_conflict"):
        await external_agent_mail_service.change_actor_credential(
            db, first_actor["id"], "rotate", {"actor_kind": "operator", "actor_reference": "fixture-user"},
            browser_user_id=first_id, browser_admission=1,
        )
    thread = f"/api/v1/external/agent-mail/threads/{thread_id}"
    assert (await client.get(thread, headers=_auth(rotated))).status_code == 200
    assert (await client.get(thread, headers=_auth(first_token))).status_code == 401
    _assert_thread_not_found(await client.post(f"{thread}/replies", headers=_auth(other_token), json={
        "body_markdown": "Different user",
    }))
    # Without required sign-in, the stored form and the life of a tab's token are as in v4.6.1.
    assert not settings.signin_required
    renewed = await external_agent_mail_service.change_actor_credential(
        db, first_actor["id"], "rotate", {"actor_kind": "operator", "actor_reference": "fixture-user"},
    )
    stored = dict((await db.execute(select(MailExternalActor.id, MailExternalActor.token_hash))).all())
    for actor_id, token in ((first_actor["id"], renewed.token), (other_actor["id"], other_token)):
        assert stored[actor_id] == hashlib.sha256(token.encode()).hexdigest()
    assert (await agent_mail_service.lock_actor_send_scope(db, first_actor["id"])).team_ids is None  # not refused
    await revoke_user_sessions(db, first_id, reason="fixture")
    await db.commit()
    asked = await client.post("/api/v1/external/agent-mail/context-requests", headers=_auth(renewed.token), json={
        "recipient_member_id": message.json()["recipients"][0]["member_id"], "body_markdown": "Still open?",
    })
    assert asked.status_code == 200
    waited = await client.get(f"/api/v1/external/agent-mail/requests/{asked.json()['message']['id']}/wait"
                              "?timeout_seconds=1", headers=_auth(renewed.token))
    assert waited.status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
async def test_browser_actor_rechecks_role_directorship_and_removed_user(client, db, tool_mail_world):
    world = tool_mail_world
    home_team = world.team_ids[0]
    user_id, session = await _browser_user(db, "Changing tab user", "admin", team_id=home_team)
    token, _ = await _actor_token(client, "changing-user-tab", headers=session)
    path = "/api/v1/external/agent-mail/messages"
    user_path = f"/api/v1/users/{user_id}"

    async def send(recipient_id):
        return await client.post(path, headers=_auth(token), json={
            "recipient_member_id": recipient_id, "body_markdown": "Check live authority",
        })

    first, second = world.member_ids
    assert (await send(second)).status_code == 200
    assert (await client.patch(user_path, headers=DIRECTOR_HEADERS, json={"role": "member"})).status_code == 200
    _assert_browser_send_refused(await send(second))
    assert (await send(first)).status_code == 200
    directors = f"/api/v1/agent-teams/presets/{home_team}/directors"
    assert (await client.delete(f"{directors}/{user_id}", headers=DIRECTOR_HEADERS)).status_code == 204
    _assert_browser_send_refused(await send(first))
    assert (await client.post(directors, headers=DIRECTOR_HEADERS, json={"user_id": user_id})).status_code == 201
    assert (await send(first)).status_code == 200
    assert (await client.patch(user_path, headers=DIRECTOR_HEADERS, json={"role": "admin"})).status_code == 200
    assert (await send(second)).status_code == 200
    assert (await client.delete(user_path, headers=DIRECTOR_HEADERS)).status_code == 204
    await db.commit()
    assert (await send(first)).status_code == 401


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
async def test_removed_browser_actor_stays_retired_after_readmission(client, db, tool_mail_world):
    admin = Principal(await bootstrap_user_id(db), "admin", "emergency_key", "api")
    profile = GithubUserProfile(601, "fixture-admission", "Admission test user", None, None)

    async def admit():
        user = await user_policy.create_user(
            db, admin, github_login=profile.login, display_name="Admission test user", role="admin", profile=profile,
        )
        session = await create_session(db, user.id, "browser", None)
        await db.commit()
        return user.id, {USER_SESSION_HEADER: session}

    recipient_id = tool_mail_world.member_ids[0]
    user_id, session = await admit()
    tab_key = "same-key-across-admission"
    old_token, old_actor = await _actor_token(client, tab_key, headers=session)

    async def send(token):
        return await client.post("/api/v1/external/agent-mail/messages", headers=_auth(token), json={
            "recipient_member_id": recipient_id, "body_markdown": "Admission check",
        })

    first_send = await send(old_token)
    assert first_send.status_code == 200
    old_thread_id = first_send.json()["message"]["id"]
    assert (await client.delete(f"/api/v1/users/{user_id}", headers=DIRECTOR_HEADERS)).status_code == 204
    await db.commit()
    assert await db.scalar(select(MailExternalActor.revoked_at).where(MailExternalActor.id == old_actor["id"]))
    assert (await send(old_token)).status_code == 401
    revived_id, fresh_session = await admit()
    assert revived_id == user_id
    assert (await send(old_token)).status_code == 401
    # A send already authenticated before the admission changed is fenced at the write too.
    with pytest.raises(ActorSendScopeError, match="external_actor_send_forbidden"):
        await agent_mail_service.send_message(db, MailMessageCreate(
            kind="message", recipient_member_id=recipient_id, body_markdown="Earlier authorization snapshot",
        ), sender_actor_id=old_actor["id"], auto_nudge=False)
    await db.rollback()

    stale_token = "synthetic-earlier-admission"
    stale = MailExternalActor(
        actor_key="fixture-pre-upgrade-admission", display_name="Earlier fixture tab",
        token_hash=hashlib.sha256(stale_token.encode()).hexdigest(),
        browser_user_id=user_id, browser_admission=0,
    )
    db.add(stale)
    await db.commit()
    stale_id = stale.id
    assert (await send(stale_token)).status_code == 401
    refuse_restore = await client.post(f"{ACTORS_PATH}/{old_actor['id']}/restore", headers=DIRECTOR_HEADERS)
    assert refuse_restore.status_code == 409
    new_token, new_actor = await _actor_token(client, tab_key, headers=fresh_session)
    assert await db.scalar(select(MailExternalActor.revoked_at).where(MailExternalActor.id == stale_id))
    assert new_actor["id"] != old_actor["id"]
    assert (await send(new_token)).status_code == 200
    assert (await client.get(f"/api/v1/external/agent-mail/threads/{old_thread_id}",
                             headers=_auth(new_token))).status_code == 404


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
async def test_bootstrap_unclaim_retires_the_earlier_tab_actor(client, db, tool_mail_world):
    user_id = await bootstrap_user_id(db)
    principal = Principal(user_id, "admin", "emergency_key", "api")

    async def claim(github_id, login):
        user = await user_policy.claim_bootstrap(db, principal, login,
                                                 GithubUserProfile(github_id, login, None, None, None))
        assert user.id == user_id
        session = await create_session(db, user.id, "browser", None)
        await db.commit()
        return {USER_SESSION_HEADER: session}

    tab_key = "shared-bootstrap-tab"
    first = await claim(602, "fixture-first-claim")
    old_token, old_actor = await _actor_token(client, tab_key, headers=first)
    path = "/api/v1/external/agent-mail/messages"

    async def send(token):
        return await client.post(path, headers=_auth(token), json={
            "recipient_member_id": tool_mail_world.member_ids[0], "body_markdown": "Bootstrap claim check",
        })

    assert (await send(old_token)).status_code == 200
    assert (await client.delete("/api/v1/users/bootstrap/claim", headers=DIRECTOR_HEADERS)).status_code == 204
    await db.commit()
    assert await db.scalar(select(MailExternalActor.revoked_at).where(MailExternalActor.id == old_actor["id"]))
    assert (await send(old_token)).status_code == 401
    second = await claim(603, "fixture-second-claim")
    assert (await send(old_token)).status_code == 401
    new_token, new_actor = await _actor_token(client, tab_key, headers=second)
    assert new_actor["id"] != old_actor["id"]
    assert (await send(new_token)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("tool_mail_world", [True], indirect=True)
@pytest.mark.parametrize("session_change", ["revoked", "expired", "idle"])
async def test_browser_provisioning_refuses_a_session_invalidated_after_route_auth(
    client, db, tool_mail_world, monkeypatch, session_change,
):
    user_id, headers = await _browser_user(db, "Tab session user", "member", team_id=tool_mail_world.team_ids[0])
    await create_session(db, user_id, "browser", None)
    await db.commit()
    initial_count = await db.scalar(select(func.count()).select_from(MailExternalActor))
    provision = external_agent_mail_service.provision_browser_actor

    async def invalidate_before_provision(db, request, user_id, session_id, acting_user):
        if session_change == "revoked":
            assert await revoke_session(db, session_id, owner_id=user_id)
        else:
            session = await db.get(UserSession, session_id)
            assert session.user_id == user_id and session.revoked_at is None
            now = datetime.utcnow()
            if session_change == "expired":
                session.expires_at = now - timedelta(seconds=1)
            else:
                session.last_used_at = now - timedelta(hours=12, minutes=1)
        await db.commit()
        return await provision(db, request, user_id, session_id, acting_user)

    monkeypatch.setattr(external_agent_mail_service, "provision_browser_actor", invalidate_before_provision)
    response = await client.post(ACTORS_PATH, headers=headers, json={
        "actor_key": "invalidated-before-provision", "display_name": "Fixture tab",
    })
    assert response.status_code == 401
    assert response.json() == {"detail": "user_session_invalid"}
    assert await db.scalar(select(func.count()).select_from(MailExternalActor)) == initial_count


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_supervisor_tool_send_holds_binding_until_commit(concurrent_actor_client, monkeypatch):
    client, sessions = concurrent_actor_client
    async with sessions() as db:
        preset = AgentTeamPreset(name="Mail binding serialization")
        db.add(preset)
        await db.flush()
        member = await _member(db, "mail-binding", "Bound recipient")
        member.team_preset_id = preset.id
        preset_id, member_id = preset.id, member.id
        await db.commit()
    token, actor = await _actor_token(client)
    await _bind_roster_actor(client, preset_id, actor["id"])
    resolve_audience = agent_mail_service._message_audience

    async def require_binding_fence(db, request, **kwargs):
        # The send has read its binding snapshot and has yet to write Mail.
        async with sessions() as binding_db:
            await binding_db.execute(text("PRAGMA busy_timeout=0"))
            with pytest.raises(OperationalError) as busy:
                await bind_supervisor(binding_db, preset_id, actor_id=actor["id"],
                                      grace_seconds=None, set_grace=False)
            assert busy.value.orig.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
        return await resolve_audience(db, request, **kwargs)

    monkeypatch.setattr(agent_mail_service, "_message_audience", require_binding_fence)
    sent = await client.post("/api/v1/external/agent-mail/messages", headers=_auth(token), json={
        "recipient_member_id": member_id, "body_markdown": "Scoped message during binding write",
    })
    assert sent.status_code == 200
    assert [row["member_id"] for row in sent.json()["recipients"]] == [member_id]
    await _bind_roster_actor(client, preset_id, actor["id"])


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_supervisor_tool_broadcasts_are_atomic_and_check_empty_targets(client, db, tool_mail_world, monkeypatch):
    world = tool_mail_world
    first, second = world.team_ids
    empty = AgentTeamPreset(name="Unbound empty team")
    db.add(empty)
    await db.commit()
    empty_id = empty.id
    endpoint = "/api/v1/external/agent-mail/broadcasts"
    wake_calls = []

    async def record_wake(_db, recipient_ids):
        wake_calls.append(recipient_ids)
        return {}

    monkeypatch.setattr(agent_mail_service, "wake_members_with_results", record_wake)

    async def send(audience_type, audience_id):
        return await client.post(endpoint, headers=world.headers, json={
            "audience_type": audience_type, "audience_id": str(audience_id),
            "body_markdown": "Scoped broadcast",
        })

    assert (await send("team_preset", first)).status_code == 200
    bound_empty = await send("work_item", world.empty_item_ids[0])
    assert bound_empty.status_code == 200
    assert bound_empty.json()["recipients"] == []
    before = await _mail_write_counts(db)
    wake_count = len(wake_calls)
    for kind, target in (
        ("repository", "shared-send-repo"),
        ("team_preset", second),
        ("team_preset", empty_id),
        ("work_item", world.empty_item_ids[1]),
    ):
        _assert_scoped_send_refused(await send(kind, target))
    assert await _mail_write_counts(db) == before
    assert len(wake_calls) == wake_count

    await _bind_roster_actor(client, second, world.actor_id)
    sent = await send("repository", "shared-send-repo")
    assert sent.status_code == 200
    assert {row["member_id"] for row in sent.json()["recipients"]} == set(world.member_ids)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_supervisor_tool_reply_rechecks_an_empty_thread_target_at_send(client, db, tool_mail_world, monkeypatch):
    from app.services.campaign_ask_service import _send_ask

    world = tool_mail_world
    first, second = world.team_ids
    await _bind_roster_actor(client, second, world.actor_id)
    version = SimpleNamespace(campaign_id=1, id=1, version=1, calculation_version=1, payload={})
    root = await _send_ask(
        db, first, version, "supervisor", f"supervisor:{world.actor_id}", None, world.actor_id, 1, finish=True,
    )
    await db.commit()
    before = await _mail_write_counts(db)
    read_thread = external_agent_mail_service.thread

    async def thread_before_binding_change(session, actor, message_id):
        response = await read_thread(session, actor, message_id)
        await _bind_roster_actor(client, first, None)
        return response

    monkeypatch.setattr(external_agent_mail_service, "thread", thread_before_binding_change)
    response = await client.post(f"/api/v1/external/agent-mail/threads/{root}/replies",
                                 headers=world.headers, json={"body_markdown": "Stale team reply"})
    _assert_scoped_send_refused(response)
    assert await _mail_write_counts(db) == before


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_broadcast_requires_scoped_audience(client, db):
    scoped_member = await _member(db, "broadcast-repo", "broadcast-repo")
    other_member = await _member(db, "other-repo", "other-repo")
    token, _ = await _actor_token(client)
    endpoint = "/api/v1/external/agent-mail/broadcasts"
    base = {"subject": "Scoped notice", "body_markdown": "For one repository."}

    anonymous = await client.post(endpoint, json={
        **base,
        "audience_type": "repository",
        "audience_id": "broadcast-repo",
    })
    implicit_global = await client.post(
        endpoint,
        headers=_auth(token),
        json=base,
    )
    operator_global = await client.post(
        endpoint,
        headers=_auth(token),
        json={**base, "audience_type": "operator_global"},
    )
    sent = await client.post(
        endpoint,
        headers=_auth(token),
        json={
            **base,
            "audience_type": "repository",
            "audience_id": "broadcast-repo",
        },
    )

    assert anonymous.status_code == 401
    assert (implicit_global.status_code, implicit_global.json()["detail"]) == (
        400,
        "broadcast_audience_required",
    )
    assert (operator_global.status_code, operator_global.json()["detail"]) == (
        403,
        "operator_global_forbidden",
    )
    assert sent.status_code == 200
    assert sent.json()["message"]["audience_type"] == "repository"
    assert sent.json()["message"]["audience_id"] == "broadcast-repo"
    assert {recipient["member_id"] for recipient in sent.json()["recipients"]} == {
        scoped_member.id
    }
    assert other_member.id not in {
        recipient["member_id"] for recipient in sent.json()["recipients"]
    }


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_context_request_preserves_sender_attribution(client, db):
    recipient = await _member(db, "repo-beta", "beta")
    token, _ = await _actor_token(client)

    resp = await client.post(
        "/api/v1/external/agent-mail/context-requests",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "subject": "Need repo context",
            "body_markdown": "Please inspect the API owner.",
            "why_needed": "OpenClaw validation",
            "files_or_symbols": ["backend/app/api/v1/agent_mail.py"],
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["actor"]["display_name"] == "OpenClaw"
    assert body["message"]["sender_name"] == "OpenClaw"
    assert body["message"]["sender_type"] == "external_actor"
    assert body["message"]["sender_member_id"] is None
    assert body["message"]["sender_actor_id"] == body["actor"]["id"]
    assert body["recipients"][0]["member_id"] == recipient.id

    messages = await client.get("/api/v1/agent-mail/messages", headers={"X-Synth-City-Operator-Token": "test-director-key"})
    assert messages.status_code == 200
    assert messages.json()[0]["sender_name"] == "OpenClaw"
    assert messages.json()[0]["sender_type"] == "external_actor"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_legacy_message_create_cannot_spoof_external_actor(client, db):
    recipient = await _member(db, "repo-beta", "beta")
    _, actor = await _actor_token(client)

    resp = await client.post(
        "/api/v1/agent-mail/messages",
        json={
            "sender_actor_id": actor["id"],
            "recipient_member_id": recipient.id,
            "body_markdown": "Pretend to be OpenClaw.",
        },
    )

    assert resp.status_code == 401
    assert resp.json()["detail"] == "session_token_required"


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("route", ["thread", "status", "wait", "replies"])
@pytest.mark.parametrize("remove_mask", [
    pytest.param(False, id="uniform-refusal"),
    pytest.param(True, id="without-mask", marks=[
        pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="Both thread refusals must match."),
    ]),
])
async def test_external_actor_cannot_read_other_actor_threads(client, db, monkeypatch, route, remove_mask):
    recipient = await _member(db, "repo-beta", "beta")
    token, _ = await _actor_token(client, key="openclaw", name="OpenClaw")
    other_token, _ = await _actor_token(client, key="runner", name="Runner")
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "subject": "Private request",
            "body_markdown": "Only OpenClaw should read this.",
        },
    )
    message_id = created.json()["message"]["id"]

    if remove_mask:
        # Restore the previous HTTP responses after the real lookup and ownership check.
        read = external_agent_mail_service.thread

        async def unmasked(*args, **kwargs):
            try:
                return await read(*args, **kwargs)
            except PermissionError as exc:
                detail = "supervisor_actor_not_bound" if route == "replies" else str(exc)
                raise HTTPException(status_code=403, detail=detail) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400 if route == "replies" else 404, detail=str(exc)) from exc

        monkeypatch.setattr(external_agent_mail_service, "thread", unmasked)

    async def lookup(target):
        base = "/api/v1/external/agent-mail"
        headers = _auth(other_token)
        if route == "replies":
            return await client.post(f"{base}/threads/{target}/replies", headers=headers,
                                     json={"body_markdown": "Reply"})
        if route == "thread":
            return await client.get(f"{base}/threads/{target}", headers=headers)
        params = {"timeout_seconds": 0} if route == "wait" else {}
        return await client.get(f"{base}/requests/{target}/{route}", headers=headers, params=params)

    thread = await lookup(message_id)
    missing = await lookup(message_id + 1)
    previous = (403, 400) if route == "replies" else (403, 404)
    if remove_mask and (thread.status_code, missing.status_code) != previous:
        pytest.fail("The probe did not restore the previous thread refusals.")
    assert thread.status_code == missing.status_code == 404
    assert thread.content == missing.content
    _assert_thread_not_found(thread)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex-cli"])
async def test_external_delivery_reports_non_tmux_agent_as_delivered_waiting(client, db, provider):
    recipient = await _member(db, "repo-beta", "beta")
    db.add(
        MailAgentSession(
            member_id=recipient.id,
            provider=provider,
            source="mcp",
            session_key="mcp:beta",
            cwd=recipient.repo_path,
            mailbox_status="connected",
        )
    )
    await db.commit()
    token, _ = await _actor_token(client)

    resp = await client.post(
        "/api/v1/external/agent-mail/context-requests",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "subject": "Need repo context",
            "body_markdown": "Please inspect this.",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["delivery_state"] == "delivered_waiting"
    assert body["recipients"][0]["status"] == "delivered_waiting"
    assert body["recipients"][0]["wake_state"] == "delivered_waiting"
    assert body["recipients"][0]["wake_attempted"] is False
    assert body["recipients"][0]["wake_succeeded"] is False
    roster = await client.get("/api/v1/agent-mail/team?sync=false", headers=DIRECTOR_HEADERS)
    member = next(m for m in roster.json()["members"] if m["id"] == recipient.id)
    assert member["agent_status"]["session_state"] == "online"
    assert member["agent_status"]["wake_state"] == "cannot_wake"
    assert member["agent_status"]["wake_reason"] == "wake_target_unbound"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "display_name"),
    [("codex-cli", "Codex")],
)
async def test_external_delivery_reports_tmux_wake_success(
    client,
    db,
    tmp_path,
    monkeypatch,
    provider,
    display_name,
):
    cwd = tmp_path / "repo-beta"
    cwd.mkdir()
    fake = [
        {
            "provider": provider,
            "provider_display_name": display_name,
            "tmux_target": "deck:0.1",
            "session_name": "deck",
            "window_name": "main",
            "pane_id": "%7",
            "cwd": str(cwd),
            "pid": "4242",
            "status": "active",
        }
    ]
    preset = AgentTeamPreset(name="External wake team")
    db.add(preset)
    await db.flush()
    identity = derive_repo_identity(str(cwd))
    slot = AgentTeamSlot(
        preset_id=preset.id, position=0, display_name="Recipient",
        provider=provider, repo_id=identity["repo_id"],
        repo_path=identity["repo_root"], repo_name=identity["repo_name"],
    )
    db.add(slot)
    await db.flush()
    fake[0]["team_preset_id"] = preset.id
    fake[0]["team_slot_id"] = slot.id
    recipient = await agent_mail_service.get_or_create_slot_member(db, slot)
    db.add(MailAgentSession(
        member_id=recipient.id, provider=provider, source="mcp",
        session_key=f"mcp:external:{provider}", cwd=str(cwd),
        team_preset_id=preset.id, team_slot_id=slot.id,
        mailbox_status="connected", last_seen_at=datetime.utcnow(),
        capability_token_hash=agent_mail_service.hash_capability_token("external-bound-token"),
        bound_pane_pid=4242, bound_pane_proc_start="external-start",
        wake_enabled=True,
    ))
    await db.commit()
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda _pid, _start: True)
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(
            stdout="%7|4242" if command[1] == "display-message" else "",
            stderr="", returncode=0,
        )

    monkeypatch.setattr("app.services.agent_mail_service.discover_agent_sessions", lambda: fake)
    monkeypatch.setattr("app.services.agent_mail_service.subprocess.run", fake_run)
    monkeypatch.setattr("app.services.agent_mail_service.time.sleep", lambda delay: None)

    token, actor = await _actor_token(client)
    await _bind_roster_actor(client, preset.id, actor["id"])
    members = await client.get(MEMBERS_PATH, headers=_auth(token))
    recipient_id = members.json()["members"][0]["id"]

    resp = await client.post(
        "/api/v1/external/agent-mail/messages",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient_id,
            "subject": "Wake check",
            "body_markdown": "Please check your inbox.",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["delivery_state"] == "wake_succeeded"
    assert body["recipients"][0]["status"] == "wake_succeeded"
    assert body["recipients"][0]["wake_method"] == "tmux"
    tmux_calls = [call for call in calls if call[0][0] == "tmux"]
    assert len(tmux_calls) == 4
    assert tmux_calls[1][0][3] == "%7"
    assert [call[0][1] for call in tmux_calls] == [
        "display-message", "send-keys", "display-message", "send-keys"
    ]


@pytest.mark.asyncio
async def test_external_request_status_wait_and_ack_lifecycle(client, db):
    recipient = await _member(db, "repo-beta", "beta")
    recipient_token = "recipient-session-token"
    db.add(
        MailAgentSession(
            member_id=recipient.id,
            provider="codex-cli",
            source="mcp",
            session_key="mcp:external-answer",
            cwd=recipient.repo_path,
            mailbox_status="connected",
            capability_token_hash=agent_mail_service.hash_capability_token(
                recipient_token
            ),
        )
    )
    await db.commit()
    token, _ = await _actor_token(client)
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "subject": "Round trip",
            "body_markdown": "Please answer.",
        },
    )
    message_id = created.json()["message"]["id"]

    pending = await client.get(
        f"/api/v1/external/agent-mail/requests/{message_id}/status",
        headers=_auth(token),
    )
    assert pending.status_code == 200
    assert pending.json()["request_status"] == "pending"

    answer = await client.post(
        "/api/v1/agent-mail/messages",
        headers={"X-Synth-City-Session-Token": recipient_token},
        json={
            "kind": "answer",
            "sender_member_id": recipient.id,
            "thread_root_id": message_id,
            "body_markdown": "Here is the answer.",
        },
    )
    assert answer.status_code == 200

    waited = await client.get(
        f"/api/v1/external/agent-mail/requests/{message_id}/wait?timeout_seconds=1",
        headers=_auth(token),
    )
    assert waited.status_code == 200
    assert waited.json()["answered"] is True
    assert waited.json()["request_status"] == "answered"

    acked = await client.post(
        f"/api/v1/external/agent-mail/requests/{message_id}/ack",
        headers=_auth(token),
    )
    assert acked.status_code == 200
    assert acked.json()["acknowledged"] is True
    assert acked.json()["request_status"] == "acknowledged"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_actor_reply_in_own_thread_is_stored_under_the_canonical_root(client, db):
    # Scenario: reply by the root id (was test_external_actor_can_reply_in_own_thread)
    recipient = await _member(db, "repo-beta", "beta")
    token, _ = await _actor_token(client)
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "subject": "Thread",
            "body_markdown": "Initial request.",
        },
    )
    message_id = created.json()["message"]["id"]

    reply = await client.post(
        f"/api/v1/external/agent-mail/threads/{message_id}/replies",
        headers=_auth(token),
        json={
            "body_markdown": "Adding external follow-up detail.",
        },
    )

    assert reply.status_code == 200
    assert reply.json()["message"]["thread_root_id"] == message_id

    thread = await client.get(
        f"/api/v1/external/agent-mail/threads/{message_id}",
        headers=_auth(token),
    )
    assert thread.status_code == 200
    assert len(thread.json()["replies"]) == 1
    assert thread.json()["replies"][0]["sender_name"] == "OpenClaw"

    # Scenario: reply by a nested id (was test_external_actor_reply_with_a_nested_id_is_stored_under_the_canonical_root)
    recipient = await _member(db, "repo-nested-ext", "nested-ext")
    token, _ = await _actor_token(client, key="openclaw-nested", name="OpenClaw Nested")
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests", headers=_auth(token),
        json={"recipient_member_id": recipient.id, "subject": "Thread", "body_markdown": "Initial request."})
    root_id = created.json()["message"]["id"]
    first = await client.post(
        f"/api/v1/external/agent-mail/threads/{root_id}/replies", headers=_auth(token),
        json={"body_markdown": "First follow-up."})
    first_id = first.json()["message"]["id"]
    nested = await client.post(
        f"/api/v1/external/agent-mail/threads/{first_id}/replies", headers=_auth(token),
        json={"body_markdown": "Follow-up by a reply id."})
    assert nested.status_code == 200, nested.text
    assert nested.json()["message"]["thread_root_id"] == root_id
    assert [item["member_id"] for item in nested.json()["recipients"]] == [recipient.id]
    thread = await client.get(f"/api/v1/external/agent-mail/threads/{root_id}", headers=_auth(token))
    assert len(thread.json()["replies"]) == 2


@pytest.mark.asyncio
async def test_external_message_rate_limit_returns_429(client, db, monkeypatch):
    recipient = await _member(db, "repo-beta", "beta")
    token, _ = await _actor_token(client)
    monkeypatch.setattr(
        "app.services.external_agent_mail_service.EXTERNAL_RATE_LIMIT_MAX_MESSAGES",
        1,
    )

    first = await client.post(
        "/api/v1/external/agent-mail/messages",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "body_markdown": "one",
        },
    )
    second = await client.post(
        "/api/v1/external/agent-mail/messages",
        headers=_auth(token),
        json={
            "recipient_member_id": recipient.id,
            "body_markdown": "two",
        },
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "external_agent_mail_rate_limited"
    assert int(second.headers["retry-after"]) >= 1

    # A successful lookup still permits the original validation and rate limit responses.
    base = "/api/v1/external/agent-mail"
    message_id = first.json()["message"]["id"]
    for action in ("status", "wait"):
        response = await client.get(f"{base}/requests/{message_id}/{action}", headers=_auth(token))
        assert response.status_code == 404
        assert response.json() == {"detail": "Message is not a request"}

    replies = f"{base}/threads/{message_id}/replies"
    malformed = await client.post(replies, headers=_auth(token), json={})
    assert malformed.status_code == 422
    invalid = await client.post(replies, headers=_auth(token), json={"body_markdown": "Reply", "audience_id": "1"})
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "audience_fields_only_allowed_for_broadcasts"}
    limited = await client.post(replies, headers=_auth(token), json={"body_markdown": "Reply"})
    assert limited.status_code == 429
    assert limited.json()["detail"]["code"] == "external_agent_mail_rate_limited"
    assert int(limited.headers["retry-after"]) >= 1


# --- #752: external actors and canonical thread roots ----------------------------------------

@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_actor_cannot_reach_a_foreign_thread_through_a_nested_id(client, db):
    from app.models.database import MailMessage

    member = await _member(db, "repo-foreign-ext", "foreign-ext")
    other = await _member(db, "repo-foreign-ext-2", "foreign-ext-2")
    owner_token, _ = await _actor_token(client)
    other_token, other_actor = await _actor_token(client, key="runner", name="Runner")
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests", headers=_auth(owner_token),
        json={"recipient_member_id": member.id, "subject": "Thread", "body_markdown": "Owner request."})
    root_id = created.json()["message"]["id"]
    # An older release could leave another actor's own row inside this thread.
    planted = MailMessage(kind="message", thread_root_id=root_id, sender_actor_id=other_actor["id"],
                          body_markdown="planted", audience_type="member", audience_id=str(member.id))
    db.add(planted)
    await db.commit()
    before = (await client.get(f"/api/v1/external/agent-mail/threads/{root_id}",
                               headers=_auth(owner_token))).json()["replies"]
    for target in (root_id, planted.id):
        refused = await client.post(
            f"/api/v1/external/agent-mail/threads/{target}/replies", headers=_auth(other_token),
            json={"body_markdown": "Not mine."})
        _assert_thread_not_found(refused)
    after = (await client.get(f"/api/v1/external/agent-mail/threads/{root_id}",
                              headers=_auth(owner_token))).json()["replies"]
    assert [item["id"] for item in after] == [item["id"] for item in before]
    assert other.id != member.id


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_external_service_refuses_a_request_with_a_thread_id_and_accepts_a_plain_message(client, db):
    from app.models.database import MailExternalActor
    from app.models.schemas import ExternalAgentMailMessageRequest

    member = await _member(db, "repo-ext-req", "ext-req")
    token, actor_data = await _actor_token(client, key="ext-req", name="ExtReq")
    created = await client.post(
        "/api/v1/external/agent-mail/context-requests", headers=_auth(token),
        json={"recipient_member_id": member.id, "subject": "Thread", "body_markdown": "Owner request."})
    root_id = created.json()["message"]["id"]
    actor = await db.get(MailExternalActor, actor_data["id"])
    request = ExternalAgentMailMessageRequest(recipient_member_id=member.id, body_markdown="Nested request")
    from sqlalchemy import func, select
    from app.models.database import MailMessage
    before = await db.scalar(select(func.count()).select_from(MailMessage))
    with pytest.raises(ValueError, match="a request starts its own thread"):
        await external_agent_mail_service.send_message(
            db, actor, request, kind="context_request", recipient_member_id=member.id, thread_root_id=root_id)
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == before
    ok = await client.post(f"/api/v1/external/agent-mail/threads/{root_id}/replies", headers=_auth(token),
                           json={"body_markdown": "A plain follow-up."})
    assert ok.status_code == 200 and ok.json()["message"]["thread_root_id"] == root_id
