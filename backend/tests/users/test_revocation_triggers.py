"""Exercise authority changes with an isolated database and inert relay callbacks."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select

from app import database
from app.api.v1.agent_bridge import router as agent_bridge
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, FactoryUser, MailAgentSession, MailExternalActor, MailTeamMember,
    TeamDirector, UserSession,
)
from app.services import access_revocation, team_directors_service, user_sessions
from app.services.agent_team_supervisor_service import apply_binding
from app.services.bridge_terminal_tokens import ActorTicketPrincipal, MailTicketPrincipal, TerminalTokenStore, TicketPrincipal
from app.services.cc_bridge import pty_relay
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.principal import Principal
from app.utils import peer_process
from tests.signin_required import required_signin as required_signin
from tests.users.test_user_sessions import AUTH, USER_SESSION, client, signin_config, user_store  # noqa: F401
from tests.users.test_users_api import seed_directed_team, seed_user

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("required_signin")]


@pytest.fixture
def register_connection(user_store):
    connections = []

    def register(principal, *, interactive=False):
        conn = access_revocation.LiveConnection(str(len(connections)), principal, "fixture:0.0", 12, "34",
                                                interactive, AsyncMock())
        connections.append(conn)
        access_revocation.register(conn)
        return conn.close

    with patch.object(database, "AsyncSessionLocal", user_store):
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


@pytest.mark.parametrize("role,remove_guard", [
    ("member", False), ("admin", False),
    *[pytest.param(role, True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="A Director watch must have a recorded process start.")))
      for role in ("member", "admin")],
])
async def test_live_director_watch_requires_startup_process_evidence(user_store, signin_config, monkeypatch, role, remove_guard):
    (_, principal), operator = await prepare_watchers(user_store, monkeypatch, role=role)
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    monkeypatch.setattr(pty_relay, "pane_start", AsyncMock(return_value=None))
    websocket = SimpleNamespace(close=AsyncMock())
    relay = pty_relay.PtyRelay("fixture:0.0", attach_target="%7", principal=principal, pane_pid=12)
    started, finish = asyncio.Event(), asyncio.Event()

    async def inert_attach(*_args, **_kwargs):
        started.set()
        if role == "admin":
            await finish.wait()

    monkeypatch.setattr(relay, "_run", inert_attach)
    if remove_guard:
        still_allowed = access_revocation.still_allowed

        async def ignore_missing_start(db, identity, **evidence):
            evidence.pop("require_recorded_start", None)
            return await still_allowed(db, identity, **evidence)

        monkeypatch.setattr(access_revocation, "still_allowed", ignore_missing_start)

    if role == "member":
        await relay.run(websocket)
        await access_revocation.drain()
        websocket.close.assert_awaited_once_with(code=4401, reason="access_ended")
        assert not started.is_set()
        return

    task = asyncio.create_task(relay.run(websocket))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await access_revocation.drain()
        assert not relay._authority_ended.is_set()
        async with user_store.begin() as db:
            await team_directors_service.update_user(db, operator, principal.user_id, role="member", display_name=None)
        await access_revocation.drain()
        assert relay._authority_ended.is_set()
    finally:
        finish.set()
        await task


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
    if kind in ("user", "user-demoted", "user-expired"):
        user = await seed_user(db, "attachment-user", "admin")
        principal, _ = await new_session(db, user.id)
        return principal, user if kind == "user-demoted" else await db.get(UserSession, principal.session_id)
    if kind.startswith("mail"):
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
    if kind == "actor-team-moved":
        binding = AgentPaneBinding(pane_pid=12, pane_proc_start="34", preset_id=team.id, tmux_target="fixture:0.0")
        db.add(binding)
        await db.flush()
        pane = peer_process.TmuxPane("$1", "fixture", "fixture:0.0", "%7", 12, False)
        monkeypatch.setattr(peer_process, "list_tmux_panes", lambda: (pane,))
        monkeypatch.setattr(peer_process, "live_tmux_pane_start", lambda _pane: "34")
        return ActorTicketPrincipal(actor.id, team.id), binding
    monkeypatch.setattr(access_revocation, "team_for", AsyncMock(return_value=team.id))
    return ActorTicketPrincipal(actor.id, team.id), team if kind == "actor-rebound" else actor


@pytest.mark.parametrize("kind,remove_guard", [
    ("user", False), ("user-demoted", False), ("user-expired", False),
    ("mail", False), ("mail-rebound", False), ("mail-offline", False),
    ("mail-live-id", False), ("mail-live-pid", False), ("mail-live-start", False),
    ("actor", False), ("actor-rebound", False), ("actor-team-moved", False),
    *[pytest.param(kind, True, marks=(pytest.mark.removal_probe,
       pytest.mark.xfail(strict=True, raises=AssertionError, reason="Attachment use requires current ticket authority.")))
      for kind in ("user", "mail", "actor", "user-expired", "mail-offline", "mail-live-id", "mail-live-pid",
                   "mail-live-start", "actor-team-moved")],
])
async def test_attachment_ticket_checks_current_authority(user_store, signin_config, monkeypatch, kind, remove_guard):
    target = "fixture:0.0"
    monkeypatch.setattr(access_revocation.terminal_access, "_resolve_legacy_session",
                        lambda requested: "fixture" if requested == target else None)
    store = TerminalTokenStore()
    monkeypatch.setattr(agent_bridge, "_terminal_tokens", store)
    request = Request({"type": "http", "headers": []})
    now = user_sessions._utc_now()
    async with user_store.begin() as db:
        principal, policy = await attachment_principal(db, kind, monkeypatch)
        await agent_bridge._require_attachment_access(request, store.issue(target, "attachment", principal=principal), target, db)
        token = store.issue(target, "attachment", principal=principal)
        if kind == "mail":
            policy.closed_at = user_sessions._utc_now()
        elif kind == "mail-offline":
            policy.mailbox_status = "offline"
            assert policy.closed_at is None
        elif kind == "mail-rebound":
            policy.bound_pane_proc_start = "99"
        elif kind.startswith("mail-live"):
            terminal_access = access_revocation.terminal_access
            pane_id = "%8" if kind == "mail-live-id" else "%7"
            pid = 13 if kind == "mail-live-pid" else 12
            start = "99" if kind == "mail-live-start" else "34"
            if remove_guard:
                # Supply the previously verified observation at the live proof boundary.
                pane_id, pid, start = "%7", 12, "34"
            monkeypatch.setattr(terminal_access, "discovered_pane",
                                lambda _target: terminal_access.DiscoveredPane(pane_id, pid))
            monkeypatch.setattr(terminal_access, "pane_start", AsyncMock(return_value=start))
        elif kind == "actor-rebound":
            policy.supervisor_actor_id = None
        elif kind == "actor-team-moved":
            new_team = AgentTeamPreset(name="New fixture team")
            db.add(new_team)
            await db.flush()
            policy.preset_id = new_team.id
        elif kind == "user-expired":
            policy.expires_at = now - timedelta(seconds=1)
        elif isinstance(policy, FactoryUser):
            policy.role = "member"
        else:
            policy.revoked_at = user_sessions._utc_now()
    if remove_guard:
        if kind == "user-expired":
            monkeypatch.setattr(access_revocation, "_utc_now", lambda: now - timedelta(seconds=2))
        elif kind == "actor-team-moved":
            monkeypatch.setattr(access_revocation, "team_for", AsyncMock(return_value=principal.team_id))
        elif kind in ("user", "mail", "actor"):
            monkeypatch.setattr(access_revocation, "still_allowed", AsyncMock(return_value=True))
    async with user_store() as db:
        if remove_guard and kind == "mail-offline":
            read_session = db.get

            async def ignore_offline(*args, **kwargs):
                row = await read_session(*args, **kwargs)
                return SimpleNamespace(**(vars(row) | {"mailbox_status": "connected"}))

            monkeypatch.setattr(db, "get", ignore_offline)
        status = 200
        try:
            await agent_bridge._require_attachment_access(request, token, target, db)
        except HTTPException as error:
            status = error.status_code
    assert status == 401
