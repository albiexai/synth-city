"""Exercise authority changes with an isolated database and inert relay callbacks."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select

from app import database
from app.api.v1.agent_bridge import router as agent_bridge
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryUser, MailAgentSession, MailExternalActor, MailTeamMember, TeamDirector, UserSession,
)
from app.services import access_revocation, team_directors_service, user_sessions
from app.services.agent_team_supervisor_service import apply_binding
from app.services.bridge_terminal_tokens import ActorTicketPrincipal, MailTicketPrincipal, TerminalTokenStore, TicketPrincipal
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.principal import Principal
from tests.users.test_user_sessions import AUTH, USER_SESSION, client, signin_config, user_store  # noqa: F401
from tests.users.test_users_api import seed_directed_team, seed_user

pytestmark = pytest.mark.asyncio


@pytest.fixture
def register_connection(monkeypatch, user_store):
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    connections = []

    def register(principal, *, interactive=False):
        conn = access_revocation.LiveConnection(str(len(connections)), principal, "fixture:0.0", 12, "34",
                                                interactive, AsyncMock())
        connections.append(conn)
        access_revocation.register(conn)
        return conn.close

    yield register
    for conn in connections:
        access_revocation.unregister(conn.connection_id)


async def new_session(db, user_id):
    token = await user_sessions.create_session(db, user_id, "browser", None)
    session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == user_id).order_by(UserSession.id.desc()))
    return TicketPrincipal(user_id, session_id, False), {USER_SESSION: token}


@pytest.mark.parametrize("endpoint,remove_trigger", [
    ("sign-out", False), ("delete", False),
    pytest.param("sign-out", True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="Sign-out must schedule its post-commit recheck."))),
])
async def test_ending_one_session_closes_only_its_connection(
    client, user_store, register_connection, monkeypatch, endpoint, remove_trigger,
):
    async with user_store.begin() as db:
        user = await seed_user(db, "session-revocation-admin", "admin")
        first, headers = await new_session(db, user.id)
        second, _ = await new_session(db, user.id)
    closed = register_connection(first)
    other = register_connection(second)
    await access_revocation.drain()
    if remove_trigger:
        monkeypatch.setattr(access_revocation, "recheck_after_commit", lambda *_args, **_kwargs: None)

    if endpoint == "sign-out":
        response = await client.post(f"{AUTH}/sign-out", headers=headers)
    else:
        response = await client.delete(f"{AUTH}/sessions/{first.session_id}", headers=headers)
    assert response.status_code == 204
    await access_revocation.drain()
    closed.assert_awaited_once_with("access_ended")
    other.assert_not_awaited()


async def test_director_removal_closes_member_watch(user_store, signin_config, register_connection, monkeypatch):
    (team_id, member), peer = await prepare_watchers(user_store, monkeypatch)
    close = register_connection(member)
    await access_revocation.drain()
    async with user_store.begin() as db:
        await team_directors_service.remove_director(db, peer, team_id, member.user_id)
    await access_revocation.drain()
    close.assert_awaited_once_with("access_ended")


async def prepare_watchers(user_store, monkeypatch, *, role="member", other_director=True):
    async with user_store.begin() as db:
        operator = await seed_user(db, "revocation-operator", "admin")
        viewer = await seed_user(db, "revocation-viewer", role)
        team_id = await seed_directed_team(db, "Revocation team", viewer.id)
        if other_director:
            db.add(TeamDirector(preset_id=team_id, user_id=operator.id))
        db.add(AgentTeamSlot(id=4, preset_id=team_id, display_name="Fixture", provider="codex-cli",
                             repo_id="fixture", repo_path="/fixture", repo_name="fixture"))
        member, _ = await new_session(db, viewer.id)
    terminal_access = access_revocation.terminal_access
    monkeypatch.setattr(terminal_access, "discovered_pane", lambda target: terminal_access.DiscoveredPane("%7", 12))
    monkeypatch.setattr(terminal_access, "pane_slot_binding", AsyncMock(return_value=4))
    return (team_id, member), Principal(operator.id, "admin", "emergency_key", "api")


async def test_demotion_ends_typing_but_keeps_director_watch(user_store, signin_config, register_connection, monkeypatch):
    (_, member), operator = await prepare_watchers(user_store, monkeypatch, role="admin")
    interactive = register_connection(member, interactive=True)
    watch = register_connection(member)
    await access_revocation.drain()
    async with user_store.begin() as db:
        await team_directors_service.update_user(db, operator, member.user_id, role="member", display_name=None)
    await access_revocation.drain()
    interactive.assert_awaited_once_with("access_ended")
    watch.assert_not_awaited()


async def test_removing_user_ends_live_access(user_store, signin_config, register_connection, monkeypatch):
    (_, member), operator = await prepare_watchers(user_store, monkeypatch)
    close = register_connection(member)
    await access_revocation.drain()
    async with user_store.begin() as db:
        await team_directors_service.remove_user(db, operator, member.user_id)
    await access_revocation.drain()
    close.assert_awaited_once_with("access_ended")


async def test_last_director_refusal_closes_nothing(user_store, signin_config, register_connection, monkeypatch):
    (team_id, member), operator = await prepare_watchers(user_store, monkeypatch, other_director=False)
    close = register_connection(member)
    await access_revocation.drain()
    with pytest.raises(team_directors_service.UserPolicyError, match="last_team_director"):
        async with user_store.begin() as db:
            await team_directors_service.remove_director(db, operator, team_id, member.user_id)
    await access_revocation.drain()
    close.assert_not_awaited()


@pytest.mark.parametrize("change", ["rebind", "revoke"])
async def test_actor_binding_change_ends_live_access(user_store, register_connection, monkeypatch, change):
    async with user_store.begin() as db:
        actor = MailExternalActor(actor_key="revocation-actor", display_name="Fixture actor", token_hash="synthetic")
        db.add(actor)
        await db.flush()
        team = AgentTeamPreset(name="Actor fixture", supervisor_actor_id=actor.id)
        db.add(team)
        await db.flush()
    monkeypatch.setattr(access_revocation, "team_for", AsyncMock(return_value=team.id))
    close = register_connection(ActorTicketPrincipal(actor.id, team.id))
    async with user_store.begin() as db:
        if change == "rebind":
            await apply_binding(db, team.id, actor_id=None, grace_seconds=None, set_grace=False, recording_actor=None)
        else:
            # The credential service commits the audit and revoked credential together.
            await external_agent_mail_service.change_actor_credential(
                db, actor.id, "revoke", director={"actor_reference": "fixture", "actor_kind": "operator"},
            )
    await access_revocation.drain()
    close.assert_awaited_once_with("access_ended")


async def test_sweep_closes_idle_but_keeps_connection_with_activity(user_store, signin_config, register_connection):
    async with user_store.begin() as db:
        user = await seed_user(db, "idle-revocation-admin", "admin")
        idle, _ = await new_session(db, user.id)
        active, _ = await new_session(db, user.id)
    idle_close = register_connection(idle)
    active_close = register_connection(active)
    await access_revocation.drain()
    now = user_sessions._utc_now()
    async with user_store.begin() as db:
        for principal in (idle, active):
            row = await db.get(UserSession, principal.session_id)
            row.last_used_at = now - timedelta(minutes=signin_config.user_session_idle_minutes) + timedelta(seconds=5)
    await access_revocation.touch_connection(active)
    async with user_store.begin() as db:
        (await db.get(UserSession, idle.session_id)).last_used_at -= timedelta(seconds=10)
    assert await access_revocation.recheck() == 1
    idle_close.assert_awaited_once_with("access_ended")
    active_close.assert_not_awaited()


async def test_connection_closes_at_session_expiry(user_store, signin_config, monkeypatch):
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    async with user_store.begin() as db:
        user = await seed_user(db, "expiring-admin", "admin")
        principal, _ = await new_session(db, user.id)
        row = await db.get(UserSession, principal.session_id)
        row.expires_at = user_sessions._utc_now() + timedelta(milliseconds=500)
    closed = asyncio.get_running_loop().create_future()

    async def close(reason):
        closed.set_result(reason)

    conn = access_revocation.LiveConnection("expiry-fixture", principal, "fixture:0.0", None, None, False, close)
    access_revocation.register(conn)
    try:
        await access_revocation.drain()
        assert not closed.done()
        assert await asyncio.wait_for(closed, 2) == "access_ended"
        assert row.expires_at <= user_sessions._utc_now()
    finally:
        access_revocation.unregister(conn.connection_id)


async def attachment_principal(db, kind, monkeypatch):
    if kind in ("user", "user-demoted"):
        user = await seed_user(db, "attachment-user", "admin")
        principal, _ = await new_session(db, user.id)
        return principal, user if kind == "user-demoted" else await db.get(UserSession, principal.session_id)
    if kind == "mail":
        member = MailTeamMember(identity_key="attachment-mail", display_name="Fixture member",
                                repo_id="fixture", repo_path="/fixture", repo_name="fixture")
        db.add(member)
        await db.flush()
        session = MailAgentSession(member_id=member.id, source="mcp", session_key="attachment-mail", tmux_target="fixture:0.0",
                                   pane_id="%7", pid=12, bound_pane_pid=12, bound_pane_proc_start="34")
        db.add(session)
        await db.flush()
        terminal_access = access_revocation.terminal_access
        monkeypatch.setattr(terminal_access, "discovered_pane", lambda target: terminal_access.DiscoveredPane("%7", 12))
        monkeypatch.setattr(terminal_access, "pane_start", AsyncMock(return_value="34"))
        return MailTicketPrincipal(member.id, session.id, "%7", 12, "34"), session
    actor = MailExternalActor(actor_key="attachment-actor", display_name="Fixture actor", token_hash="synthetic")
    db.add(actor)
    await db.flush()
    team = AgentTeamPreset(name="Attachment actor team", supervisor_actor_id=actor.id)
    db.add(team)
    await db.flush()
    monkeypatch.setattr(access_revocation, "team_for", AsyncMock(return_value=team.id))
    return ActorTicketPrincipal(actor.id, team.id), team if kind == "actor-rebound" else actor


@pytest.mark.parametrize("kind,remove_guard", [
    ("user", False), ("user-demoted", False), ("mail", False), ("mail-rebound", False), ("actor", False), ("actor-rebound", False),
    *[pytest.param(kind, True, marks=(pytest.mark.removal_probe,
       pytest.mark.xfail(strict=True, raises=AssertionError, reason="Attachment use requires current ticket authority.")))
      for kind in ("user", "mail", "actor")],
])
async def test_attachment_ticket_checks_current_authority(user_store, signin_config, monkeypatch, kind, remove_guard):
    target = "fixture:0.0"
    store = TerminalTokenStore()
    monkeypatch.setattr(agent_bridge, "_terminal_tokens", store)
    request = Request({"type": "http", "headers": []})
    async with user_store.begin() as db:
        principal, policy = await attachment_principal(db, "mail" if kind == "mail-rebound" else kind, monkeypatch)
        await agent_bridge._require_attachment_access(request, store.issue(target, "attachment", principal=principal), target, db)
        token = store.issue(target, "attachment", principal=principal)
        if kind == "mail":
            policy.closed_at = user_sessions._utc_now()
        elif kind == "mail-rebound":
            policy.bound_pane_proc_start = "99"
        elif kind == "actor-rebound":
            policy.supervisor_actor_id = None
        elif isinstance(policy, FactoryUser):
            policy.role = "member"
        else:
            policy.revoked_at = user_sessions._utc_now()
    if remove_guard:
        monkeypatch.setattr(access_revocation, "still_allowed", AsyncMock(return_value=True))
    async with user_store() as db:
        status = 200
        try:
            await agent_bridge._require_attachment_access(request, token, target, db)
        except HTTPException as error:
            status = error.status_code
    assert status == 401
