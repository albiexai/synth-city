"""Terminal grants never turn read-only access into pane input."""

import inspect
from dataclasses import replace
from datetime import timedelta
from urllib.parse import quote
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.database import get_db
from app.main import app
from app.api.v1.agent_bridge import router as agent_bridge
from app.api.v1.cc_bridge import router as cc_bridge
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, FactoryUser, MailAgentSession, MailTeamMember, TeamDirector, UserSession,
)
from app.services import access_revocation, user_sessions
from app.services.agent_bridge import discovery, spawn, terminal_access
from app.services.user_sessions import signin_enabled
from app.services.agent_mail_service import agent_mail_service
from app.services.cc_bridge.pty_relay import PtyRelay
from app.services.bridge_terminal_tokens import TicketPrincipal
from app.utils import peer_process
from tests.users.test_team_directors_api import seed_directed_team
from tests.users.test_users_api import OPERATOR, acting_as, refusal, seed_user
from tests.users.test_users_api import user_client as user_client, user_store as user_store
from tests.users.test_user_sessions import USER_SESSION, issue_session, signin_config as signin_config


@pytest.fixture(autouse=True)
def terminal_grants(monkeypatch, user_store):
    monkeypatch.setattr(settings, "operator_token", "test-operator-secret")
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda target: "deck")

    async def isolated_db():
        async with user_store.begin() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    agent_bridge._terminal_tokens._tokens.clear()
    cc_bridge._terminal_tokens._tokens.clear()
    yield
    agent_bridge._terminal_tokens._tokens.clear()
    cc_bridge._terminal_tokens._tokens.clear()


async def _issue(namespace: str, *, target: str = "deck:0.0", purpose: str = "readonly", headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(
            f"/api/v1/{namespace}/token",
            params={"target": target, "purpose": purpose},
            headers=headers,
        )


def _connect(namespace: str, target: str, token: str, mode: str):
    return TestClient(app).websocket_connect(
        f"/api/v1/{namespace}/sessions/{target}/terminal?mode={mode}",
        headers={"host": "testserver"},
        subprotocols=[f"deck-terminal.{token}"],
    )


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_interactive_token_requires_operator_and_binds_websocket(namespace, monkeypatch):
    for headers in (None, {"X-Synth-City-Session-Token": "agent-token"}, {"X-Synth-City-Operator-Token": "wrong"}):
        refused = await _issue(namespace, purpose="interactive", headers=headers)
        assert refused.status_code == 401
        assert "token" not in refused.json()

    wrong_mode = await _issue(
        namespace,
        purpose="interactive",
        headers={"X-Synth-City-Operator-Token": "test-operator-secret"},
    )
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", wrong_mode.json()["token"], "readonly"):
            pass
    assert refused.value.code == 4401

    observed = []

    async def fake_run(self, websocket, *, subprotocol=None):
        observed.append((self.target, self.read_only))
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    monkeypatch.setattr(PtyRelay, "run", fake_run)
    granted = await _issue(
        namespace,
        purpose="interactive",
        headers={"X-Synth-City-Operator-Token": "test-operator-secret"},
    )
    assert granted.status_code == 200
    assert granted.headers["cache-control"] == "no-store"
    with _connect(namespace, "deck:0.0", granted.json()["token"], "interactive") as websocket:
        assert websocket.accepted_subprotocol == f"deck-terminal.{granted.json()['token']}"
    assert observed == [("deck:0.0", False)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_team_director_needs_admin_for_interactive_ticket(namespace, user_client, user_store, monkeypatch):
    mail_token = "synthetic-terminal-mail-token"
    async with user_store.begin() as db:
        director = await seed_user(db, "terminal-director")
        admin = await seed_user(db, "terminal-admin", "admin")
        watcher = await seed_user(db, "terminal-member")
        team = await seed_directed_team(db, director)
        db.add(AgentPaneBinding(preset_id=team.id, pane_pid=110, pane_proc_start="10", tmux_target="deck:0.0"))
        member = MailTeamMember(identity_key="terminal-mail-fixture", display_name="Terminal Mail fixture",
                                repo_id="fixture", repo_path="/fixture", repo_name="fixture")
        db.add(member)
        await db.flush()
        db.add(MailAgentSession(member_id=member.id, source="mcp", session_key="terminal-mail-fixture",
                                capability_token_hash=agent_mail_service.hash_capability_token(mail_token)))

    path = f"/api/v1/{namespace}/token"
    params = {"target": "deck:0.0", "purpose": "interactive"}
    refused = await user_client.get(path, params=params, headers=acting_as(director.id))
    assert refusal(refused) == (403, "admin_required")
    assert "token" not in refused.json()
    assert (await user_client.get(path, params=params, headers=acting_as(admin.id))).status_code == 200
    mail_headers = {**OPERATOR, "X-Synth-City-Session-Token": mail_token}
    assert refusal(await user_client.get(path, params=params, headers=mail_headers)) == (
        403, "director_action_not_via_mail",
    )
    relays = []

    async def fake_run(self, websocket, *, subprotocol=None):
        relays.append((self.target, self.read_only))
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    monkeypatch.setattr(PtyRelay, "run", fake_run)
    for viewer in (director, watcher):
        watch = await user_client.get(path, params={"target": "deck:0.0"}, headers=acting_as(viewer.id))
        assert watch.status_code == 200
        token = watch.json()["token"]
        with _connect(namespace, "deck:0.0", token, "readonly") as websocket:
            assert websocket.accepted_subprotocol == f"deck-terminal.{token}"
    assert relays == [("deck:0.0", True), ("deck:0.0", True)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_team_director_needs_admin_to_kill_session(namespace, user_client, user_store, monkeypatch):
    async with user_store.begin() as db:
        director = await seed_user(db, "kill-director")
        admin = await seed_user(db, "kill-admin", "admin")
        team = await seed_directed_team(db, director)
        db.add(AgentPaneBinding(preset_id=team.id, pane_pid=110, pane_proc_start="10", tmux_target="deck:0.0"))

    monkeypatch.setattr(peer_process, "_run_tmux", lambda *_: "$4\tdeck\t0.0\t%10\t110\t0\n")
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda pid: (1, "10") if pid == 110 else None)
    monkeypatch.setattr(spawn, "_spawned_sessions", {})
    killed = []

    def fake_kill(argv, **kwargs):
        assert argv[:3] == ["tmux", "kill-session", "-t"]
        killed.append(argv[3])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(spawn.subprocess, "run", fake_kill)
    path = f"/api/v1/{namespace}/sessions/deck"
    assert refusal(await user_client.delete(path, headers=acting_as(director.id))) == (403, "admin_required")
    assert killed == []
    accepted = await user_client.delete(path, headers=acting_as(admin.id))
    assert accepted.status_code == 200
    assert accepted.json() == {"killed": True}
    assert killed == ["deck"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_team_director_needs_admin_to_paste_attachment(user_client, user_store, monkeypatch):
    target = "deck:0.0"
    async with user_store.begin() as db:
        director = await seed_user(db, "paste-director")
        admin = await seed_user(db, "paste-admin", "admin")
        team = await seed_directed_team(db, director)
        db.add(AgentPaneBinding(preset_id=team.id, pane_pid=110, pane_proc_start="10", tmux_target=target))

    monkeypatch.setattr(peer_process, "_run_tmux", lambda *_: "$4\tdeck\t0.0\t%10\t110\t0\n")
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda pid: (1, "10") if pid == 110 else None)
    paste = AsyncMock(return_value={"pasted": True, "submitted": True, "target": target})
    monkeypatch.setattr(agent_bridge.agent_bridge_attachment_service, "paste_attachment", paste)

    async def paste_as(user, purpose="attachment"):
        headers = acting_as(user.id)
        grant = await user_client.get("/api/v1/agent-bridge/token", headers=headers,
                                      params={"target": target, "purpose": purpose})
        assert grant.status_code == 200
        headers["X-Synth-City-Terminal-Token"] = grant.json()["token"]
        return await user_client.post(f"/api/v1/agent-bridge/sessions/{target}/attachments/1/paste",
                                      headers=headers, json={"submit": True})

    assert refusal(await paste_as(director)) == (403, "admin_required")
    assert (await paste_as(admin, "readonly")).status_code == 401
    paste.assert_not_awaited()

    accepted = await paste_as(admin)
    assert accepted.status_code == 200
    assert accepted.json() == {"pasted": True, "submitted": True, "target": target}
    paste.assert_awaited_once()
    assert paste.await_args.kwargs["target"] == target
    assert paste.await_args.kwargs["attachment_id"] == 1
    assert paste.await_args.kwargs["request"].submit is True


@pytest.mark.invariant
@pytest.mark.parametrize("kill_returncode", [0, 1], ids=["success", "failure"])
def test_session_kill_cleans_worktree_only_after_success(monkeypatch, kill_returncode):
    metadata = {"provider": "claude-code", "mode": "worktree", "directory": "/fixture/repo",
                "worktree_name": "fixture-worktree"}
    monkeypatch.setattr(spawn, "_spawned_sessions", {"deck": metadata})
    commands = []

    def fake_run(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(returncode=kill_returncode, stderr="fixture failure")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    result = spawn.kill_session("deck", cleanup_worktree=True)
    kill_command = ["tmux", "kill-session", "-t", "deck"]
    if kill_returncode == 0:
        assert result == {"killed": True}
        assert commands == [kill_command, ["git", "-C", "/fixture/repo", "worktree", "remove", "fixture-worktree", "--force"]]
        assert "deck" not in spawn.get_spawned_sessions()
    else:
        assert result == {"killed": False, "error": "fixture failure"}
        assert commands == [kill_command]
        assert spawn.get_spawned_sessions()["deck"] == metadata


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_interactive_token_refuses_unconfigured_operator_and_missing_target(namespace, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "")
    refused = await _issue(namespace, purpose="interactive", headers={"X-Synth-City-Operator-Token": ""})
    assert refused.status_code == 503
    assert "token" not in refused.json()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        missing_target = await client.get(f"/api/v1/{namespace}/token", params={"purpose": "readonly"})
    assert missing_target.status_code == 422


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_readonly_grant_cannot_change_mode_target_or_replay(namespace, monkeypatch):
    observed = []

    async def fake_run(self, websocket, *, subprotocol=None):
        observed.append((self.target, self.read_only))
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    monkeypatch.setattr(PtyRelay, "run", fake_run)
    token = (await _issue(namespace)).json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, "interactive"):
            pass
    assert refused.value.code == 4401

    token = (await _issue(namespace)).json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "other:0.0", token, "readonly"):
            pass
    assert refused.value.code == 4401

    token = (await _issue(namespace)).json()["token"]
    with _connect(namespace, "deck:0.0", token, "readonly") as websocket:
        assert websocket.accepted_subprotocol == f"deck-terminal.{token}"
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, "readonly"):
            pass
    assert refused.value.code == 4401
    assert observed == [("deck:0.0", True)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", [
    ("agent-bridge", agent_bridge._terminal_tokens),
    ("cc-bridge", cc_bridge._terminal_tokens),
])
async def test_expired_and_unknown_mode_grants_fail_closed(namespace, store):
    token = (await _issue(namespace)).json()["token"]
    store._tokens[token] = replace(store._tokens[token], issued_at=store._tokens[token].issued_at - 31)
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, "readonly"):
            pass
    assert refused.value.code == 4401

    token = (await _issue(namespace)).json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, "other"):
            pass
    assert refused.value.code == 4401


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attachment_grant_cannot_be_used_for_terminal():
    token = (await _issue("agent-bridge", purpose="attachment")).json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect("agent-bridge", "deck:0.0", token, "readonly"):
            pass
    assert refused.value.code == 4401


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_query_token_and_missing_subprotocol_never_authorize_terminal(namespace):
    token = (await _issue(namespace)).json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect(
            f"/api/v1/{namespace}/sessions/deck:0.0/terminal?mode=readonly&token={token}",
            headers={"host": "testserver"},
        ):
            pass
    assert refused.value.code == 4401


@pytest.mark.invariant
def test_readonly_relay_rejects_mode_control_upgrade():
    readonly = PtyRelay("deck:0.0", read_only=True)
    readonly.set_read_only(False)
    assert readonly.read_only is True

    interactive = PtyRelay("deck:0.0", read_only=False)
    interactive.set_read_only(True)
    assert interactive.read_only is True
    interactive.set_read_only(False)
    assert interactive.read_only is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_relay_echoes_validated_websocket_subprotocol_before_starting_pty(monkeypatch):
    class StopBeforePty(Exception):
        pass

    class FakeWebSocket:
        def __init__(self):
            self.selected_subprotocol = None

        async def accept(self, *, subprotocol=None):
            self.selected_subprotocol = subprotocol

    def stop_before_pty():
        raise StopBeforePty

    monkeypatch.setattr("app.services.cc_bridge.pty_relay.pty.openpty", stop_before_pty)
    websocket = FakeWebSocket()
    relay = PtyRelay("deck:0.0", read_only=True)

    with pytest.raises(StopBeforePty):
        await relay.run(websocket, subprotocol="deck-terminal.validated-token")

    assert websocket.selected_subprotocol == "deck-terminal.validated-token"


@pytest.fixture
def preview_captures(monkeypatch):
    """Record preview captures and return synthetic content."""
    captured = []

    def capture(target):
        captured.append(target)
        return f"screen of {target}"

    monkeypatch.setattr(agent_bridge, "capture_pane_preview", capture)
    monkeypatch.setattr(cc_bridge, "capture_pane_preview", capture)
    return captured


@pytest.fixture
def fake_panes(monkeypatch, preview_captures):
    """Discover one synthetic pane for the sign-in-off preview tests."""
    monkeypatch.setattr(discovery, "discover_agent_sessions", lambda *_: [{"tmux_target": "deck:0.0", "pane_id": "%3"}])
    return preview_captures


async def _preview(namespace: str, target: str, *, headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(f"/api/v1/{namespace}/sessions/{quote(target, safe='')}/preview", headers=headers)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_preview_refuses_undiscovered_target(namespace, fake_panes):
    # A pane that exists on the tmux server (a shell, another user's session) but is not a discovered agent pane.
    response = await _preview(namespace, "private:1.0")
    assert (response.status_code, response.json()["detail"]) == (404, "session_not_found")
    assert fake_panes == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_preview_allows_discovered_session(namespace, fake_panes, monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    assert not signin_enabled()
    response = await _preview(namespace, "deck:0.0")
    assert response.status_code == 200
    assert response.json() == {"target": "deck:0.0", "content": "screen of %3"}
    assert fake_panes == ["%3"]  # the discovered pane's stable id, never the index coordinates


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("record", [{"tmux_target": "deck:0.0"}, {"tmux_target": "deck:0.0", "pane_id": ""}])
async def test_preview_refuses_discovered_target_without_pane_id(namespace, record, fake_panes, monkeypatch):
    monkeypatch.setattr(discovery, "discover_agent_sessions", lambda *_: [record])
    response = await _preview(namespace, "deck:0.0")
    assert (response.status_code, response.json()["detail"]) == (404, "session_not_found")
    assert fake_panes == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("target", ["deck", "deck:0", "deck:0.0.1", "deck:0.0:1", "deck:0.0 ", "%3"])
async def test_preview_target_suffix_refused(namespace, target, fake_panes):
    # Only the exact discovered target: tmux would resolve each of these forms to some pane.
    response = await _preview(namespace, target)
    assert (response.status_code, response.json()["detail"]) == (404, "session_not_found")
    assert fake_panes == []


# #2191: with sign-in on, terminal tickets and every attach are limited to discovered agent sessions.
@pytest.fixture
def discovered(monkeypatch):
    sessions = [{"tmux_target": "deck:0.0", "pane_id": "%3", "pid": "4242"}]
    monkeypatch.setattr(discovery, "discover_agent_sessions", lambda *_: list(sessions))
    return sessions


def _record_relays(monkeypatch):
    relays = []

    async def fake_run(self, websocket, *, subprotocol=None):
        relays.append((self.target, self.read_only, self.attach_target))
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    monkeypatch.setattr(PtyRelay, "run", fake_run)
    return relays


BRIDGE_STORES = [("agent-bridge", agent_bridge._terminal_tokens), ("cc-bridge", cc_bridge._terminal_tokens)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
async def test_readonly_ticket_refuses_undiscovered_target(namespace, store, signin_config, discovered):
    assert signin_enabled()
    response = await _issue(namespace, target="private:1.0", headers=OPERATOR)
    assert refusal(response) == (404, "session_not_found")
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
async def test_interactive_ticket_refuses_undiscovered_target(namespace, store, signin_config, discovered):
    response = await _issue(namespace, target="private:1.0", purpose="interactive", headers=OPERATOR)
    assert refusal(response) == (404, "session_not_found")
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_readonly_ticket_for_discovered_session_works(namespace, signin_config, discovered, monkeypatch):
    relays = _record_relays(monkeypatch)
    token = (await _issue(namespace, headers=OPERATOR)).json()["token"]
    with _connect(namespace, "deck:0.0", token, "readonly") as websocket:
        assert websocket.accepted_subprotocol == f"deck-terminal.{token}"
    # Registered under the requested target, attached by the discovered pane id.
    assert relays == [("deck:0.0", True, "%3")]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("mode", ["readonly", "interactive"])
async def test_relay_refuses_target_no_longer_discovered(namespace, mode, signin_config, discovered, monkeypatch):
    relays = _record_relays(monkeypatch)
    token = (await _issue(namespace, purpose=mode, headers=OPERATOR)).json()["token"]
    discovered.clear()  # the session ended between the ticket and the attach
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, mode):
            pass
    assert refused.value.code == 4404
    assert relays == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
async def test_signin_off_ticket_baseline_unchanged(namespace, monkeypatch):
    def forbidden(*_):
        raise AssertionError("discovery must not run with sign-in off")

    assert not signin_enabled()
    monkeypatch.setattr(discovery, "discover_agent_sessions", forbidden)
    relays = _record_relays(monkeypatch)
    target = "__baseline_no_pane__"
    for mode, headers in (("readonly", None), ("interactive", {"X-Synth-City-Operator-Token": "test-operator-secret"})):
        issued = await _issue(namespace, target=target, purpose=mode, headers=headers)
        assert issued.status_code == 200
        with _connect(namespace, target, issued.json()["token"], mode):
            pass
    assert relays == [(target, True, None), (target, False, None)]


# #2191 Supervisor correction: with sign-in on, a member or team Director may watch only a discovered session bound to
# a current team slot; admins and the emergency key may watch any discovered session. No tmux, /proc or host PID is used.
PANE_START = "777"


class WatchWorld:
    """One discovered pane (deck:0.0, %3, pid 4242), its tmux inventory and /proc start, and its slot binding."""

    def __init__(self, store, monkeypatch, discovered):
        self.store, self.discovered, self.monkeypatch = store, discovered, monkeypatch
        self.inventory = [peer_process.TmuxPane("$1", "deck", "deck:0.0", "%3", 4242, False)]
        self.start = PANE_START
        monkeypatch.setattr(peer_process, "list_tmux_panes", lambda: tuple(self.inventory))
        monkeypatch.setattr(peer_process, "live_tmux_pane_start", lambda pane: self.start)

    async def bind(self):
        async with self.store.begin() as db:
            team = AgentTeamPreset(name="Watched team")
            db.add(team)
            await db.flush()
            slot = AgentTeamSlot(preset_id=team.id, display_name="B1", provider="claude-code", repo_id="fixture",
                                 repo_path="/fixture", repo_name="fixture")
            db.add(slot)
            await db.flush()
            db.add(AgentPaneBinding(pane_pid=4242, pane_proc_start=PANE_START, slot_id=slot.id, preset_id=team.id,
                                    tmux_target="deck:0.0"))
            self.team_id, self.slot_id = team.id, slot.id

    async def director_session(self):
        user_id, _, headers = await issue_session(self.store, "watched-team-director")
        async with self.store.begin() as db:
            db.add(TeamDirector(preset_id=self.team_id, user_id=user_id))
        return user_id, headers

    async def rebind_to_another_team(self):
        async with self.store.begin() as db:
            other_director = await seed_user(db, "other-team-director")
            team = await seed_directed_team(db, other_director, name="Other team")
            slot = AgentTeamSlot(preset_id=team.id, display_name="B2", provider="claude-code", repo_id="fixture",
                                 repo_path="/fixture", repo_name="fixture")
            db.add(slot)
            await db.flush()
            binding = await db.scalar(select(AgentPaneBinding).where(AgentPaneBinding.slot_id == self.slot_id))
            binding.slot_id, binding.preset_id = slot.id, team.id

    async def break_binding(self, case):
        """Make the session unbound in one way; each case must refuse a member."""
        if case == "pane_dead":
            self.inventory = [peer_process.TmuxPane("$1", "deck", "deck:0.0", "%3", 4242, True)]
        elif case == "no_live_start":
            self.start = None
        elif case == "start_mismatch":
            self.start = "888"
        elif case == "duplicate_pane_id":
            self.inventory = self.inventory * 2
        elif case == "inventory_pid_mismatch":
            self.inventory = [peer_process.TmuxPane("$1", "deck", "deck:0.0", "%3", 4243, False)]
        elif case == "ambiguous_binding":
            # The database allows one binding per pane process (uix_pane_binding), so an ambiguous result is faked at
            # the query boundary: the real rows plus another slot.
            from app.services.agent_bridge import terminal_access

            real = terminal_access._bound_slots

            async def ambiguous(db, pid, start):
                return [*await real(db, pid, start), self.slot_id + 1000]

            self.monkeypatch.setattr(terminal_access, "_bound_slots", ambiguous)
        else:
            async with self.store.begin() as db:
                binding = await db.scalar(select(AgentPaneBinding).where(AgentPaneBinding.pane_pid == 4242))
                if case == "no_binding":
                    await db.delete(binding)
                elif case == "slot_null":
                    binding.slot_id = None
                elif case == "slot_deleted":
                    await db.delete(await db.get(AgentTeamSlot, self.slot_id))
                elif case == "preset_mismatch":
                    other = AgentTeamPreset(name="Other team")
                    db.add(other)
                    await db.flush()
                    binding.preset_id = other.id
                else:
                    raise AssertionError(case)


UNBOUND_CASES = ["no_binding", "slot_null", "slot_deleted", "preset_mismatch", "pane_dead", "no_live_start",
                 "start_mismatch", "ambiguous_binding", "duplicate_pane_id", "inventory_pid_mismatch"]


@pytest_asyncio.fixture
async def watch(signin_config, user_store, discovered, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)  # the ticket route authenticates on the app session
    world = WatchWorld(user_store, monkeypatch, discovered)
    await world.bind()
    return world


async def _member(user_store, role="member"):
    _, _, headers = await issue_session(user_store, f"watch-{role}", role=role)
    return headers


async def _director(user_store):
    user_id, _, headers = await issue_session(user_store, "watch-director")
    async with user_store.begin() as db:
        await seed_directed_team(db, await db.get(FactoryUser, user_id), name="Director team")
    return headers


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("binding", ["unbound", "another_team"])
async def test_preview_refuses_members_without_access_to_bound_team(namespace, binding, watch, user_store, monkeypatch):
    def fail_before_capture(_pane_id):
        pytest.fail("A refused preview reached the capture boundary.")

    monkeypatch.setattr(agent_bridge, "capture_pane_preview", fail_before_capture)
    monkeypatch.setattr(cc_bridge, "capture_pane_preview", fail_before_capture)
    user_id, _, headers = await issue_session(user_store, "preview-member")
    async with user_store.begin() as db:
        if binding == "unbound":
            db.add(TeamDirector(preset_id=watch.team_id, user_id=user_id))
        else:
            await seed_directed_team(db, await db.get(FactoryUser, user_id))
            other_director = await seed_user(db, "watched-team-director")
            db.add(TeamDirector(preset_id=watch.team_id, user_id=other_director.id))
    if binding == "unbound":
        await watch.break_binding("no_binding")

    response = await _preview(namespace, "deck:0.0", headers=headers)

    assert refusal(response) == (403, "admin_required")
    assert "content" not in response.json()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("caller", ["own_team", "admin", "emergency_key"])
async def test_preview_allows_authorized_callers(namespace, caller, watch, user_store, preview_captures):
    if caller == "own_team":
        _, headers = await watch.director_session()
    else:
        await watch.break_binding("no_binding")
        headers = OPERATOR if caller == "emergency_key" else await _member(user_store, role="admin")

    response = await _preview(namespace, "deck:0.0", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"target": "deck:0.0", "content": "screen of %3"}
    assert preview_captures == ["%3"]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
@pytest.mark.parametrize("case", UNBOUND_CASES)
async def test_member_watch_refused_for_unbound_session(namespace, store, case, watch, user_store):
    headers = await _member(user_store)
    await watch.break_binding(case)
    response = await _issue(namespace, headers=headers)
    assert refusal(response) == (403, "admin_required")
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
@pytest.mark.parametrize("binding", ["unbound", "another_team"])
async def test_readonly_ticket_refuses_members_without_access(namespace, store, binding, watch, user_store, monkeypatch):
    def fail_before_issue(*args, **kwargs):
        pytest.fail("A refused request reached the ticket-issuance boundary.")

    _, headers = await watch.director_session()
    if binding == "unbound":
        await watch.break_binding("no_binding")
    else:
        headers = await _director(user_store)
    monkeypatch.setattr(store, "issue", fail_before_issue)
    response = await _issue(namespace, headers=headers)

    assert refusal(response) == (403, "admin_required")
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
async def test_member_watch_allowed_for_own_team_bound_session(namespace, store, watch, monkeypatch, user_store):
    relays = _record_relays(monkeypatch)
    user_id, headers = await watch.director_session()
    token = (await _issue(namespace, headers=headers)).json()["token"]
    async with user_store() as db:
        session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == user_id))
    assert store._tokens[token].principal == TicketPrincipal(user_id, session_id, False)
    with _connect(namespace, "deck:0.0", token, "readonly"):
        pass
    assert relays == [("deck:0.0", True, "%3")]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
@pytest.mark.parametrize("caller", ["admin_session", "operator_key"])
@pytest.mark.parametrize("mode", ["readonly", "interactive"])
async def test_admin_watch_any_discovered_session(namespace, store, caller, mode, watch, user_store, monkeypatch):
    await watch.break_binding("no_binding")  # a discovered session with no team slot, such as one started by hand
    relays = _record_relays(monkeypatch)
    if caller == "admin_session":
        user_id, session_id, headers = await issue_session(user_store, "watch-admin", role="admin")
        principal = TicketPrincipal(user_id, session_id, False)
    else:
        headers = OPERATOR
    issued = await _issue(namespace, purpose=mode, headers=headers)
    assert issued.status_code == 200
    if caller == "operator_key":
        async with user_store() as db:
            user_id = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))
        assert user_id is not None
        principal = TicketPrincipal(user_id, None, True)
    assert store._tokens[issued.json()["token"]].principal == principal
    with _connect(namespace, "deck:0.0", issued.json()["token"], mode):
        pass
    assert relays == [("deck:0.0", mode == "readonly", "%3")]


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("change,remove_guard", [
    ("session_ended", False), ("session_expired", False), ("demoted", False),
    pytest.param("session_ended", True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="Terminal use requires current ticket authority."))),
    pytest.param("session_expired", True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="Terminal use must enforce absolute expiry."))),
])
async def test_terminal_ticket_rechecks_admin_authority(namespace, change, remove_guard, watch, user_store, monkeypatch):
    relays = _record_relays(monkeypatch)
    user_id, session_id, headers = await issue_session(user_store, "terminal-caller", role="admin")
    issued = await _issue(namespace, purpose="interactive", headers=headers)
    assert issued.status_code == 200
    now = user_sessions._utc_now()
    async with user_store.begin() as db:
        if change == "session_ended":
            await user_sessions.revoke_session(db, session_id, owner_id=user_id)
        elif change == "session_expired":
            (await db.get(UserSession, session_id)).expires_at = now - timedelta(seconds=1)
        else:
            (await db.get(FactoryUser, user_id)).role = "member"
    await access_revocation.drain()
    if remove_guard and change == "session_expired":
        monkeypatch.setattr(access_revocation, "_utc_now", lambda: now - timedelta(seconds=2))
    elif remove_guard:
        async def allow_fixture(*_args):
            return True
        monkeypatch.setattr(access_revocation, "terminal_grant_allowed", allow_fixture)
    code = None
    try:
        with _connect(namespace, "deck:0.0", issued.json()["token"], "interactive"):
            pass
    except WebSocketDisconnect as refused:
        code = refused.code
    assert code == 4401
    assert relays == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change,removed_check", [
    ("pid", None), ("start", None),
    pytest.param("pid", "pid", marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="The replacement PID must differ from the watched PID."))),
    pytest.param("start", "forward-start", marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="The member recheck must carry the watched process start."))),
    pytest.param("start", "compare-start", marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="The slot lookup must enforce the watched process start."))),
])
async def test_live_member_check_keeps_original_pane_identity(watch, user_store, monkeypatch, change, removed_check):
    from app.services.agent_bridge import terminal_access

    user_id, _ = await watch.director_session()
    async with user_store() as db:
        session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == user_id))
    closed = AsyncMock()
    connection = access_revocation.LiveConnection(
        "live-member-pane-fixture", TicketPrincipal(user_id, session_id, False), "deck:0.0", 4242, PANE_START,
        False, closed,
    )
    access_revocation.register(connection)
    try:
        await access_revocation.drain()
        assert await access_revocation.connection_allowed(connection)
        pid, start = (4243, PANE_START) if change == "pid" else (4242, "999")
        watch.discovered[:] = [{"tmux_target": "deck:0.0", "pane_id": "%4", "pid": str(pid)}]
        watch.inventory[:] = [peer_process.TmuxPane("$1", "deck", "deck:0.0", "%4", pid, False)]
        watch.start = start
        async with user_store.begin() as db:
            db.add(AgentPaneBinding(pane_pid=pid, pane_proc_start=start, slot_id=watch.slot_id,
                                    preset_id=watch.team_id, tmux_target="deck:0.0"))

        if removed_check == "pid":
            still_allowed = access_revocation.still_allowed

            async def accept_observed_pid(db, principal, **kwargs):
                return await still_allowed(db, principal, **(kwargs | {"pane_pid": pid}))

            monkeypatch.setattr(access_revocation, "still_allowed", accept_observed_pid)
        elif removed_check == "forward-start":
            directs_pane = terminal_access._directs_bound_pane

            async def omit_expected_start(db, pane, user_id, _expected_start):
                return await directs_pane(db, pane, user_id)

            monkeypatch.setattr(terminal_access, "_directs_bound_pane", omit_expected_start)
        elif removed_check == "compare-start":
            pane_slot_binding = terminal_access.pane_slot_binding

            async def accept_observed_start(db, pane, _expected_start):
                return await pane_slot_binding(db, pane)

            monkeypatch.setattr(terminal_access, "pane_slot_binding", accept_observed_start)

        assert await access_revocation.recheck(user_id) == 1
        closed.assert_awaited_once_with("access_ended")
    finally:
        access_revocation.unregister(connection.connection_id)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
@pytest.mark.parametrize("headers,code", [
    (None, "signin_required"),
    ({"X-Synth-City-Session-Token": "synthetic-mail-only"}, "signin_required"),
    ({"X-Synth-City-Operator-Token": "wrong-operator-key"}, None),
    ({USER_SESSION: "not-a-session"}, None),
], ids=["anonymous", "mail_only", "invalid_operator_key", "invalid_user_session"])
async def test_signin_on_readonly_ticket_requires_authenticated_caller(namespace, store, headers, code, watch):
    response = await _issue(namespace, headers=headers)
    assert response.status_code == 401
    if code is not None:
        assert refusal(response) == (401, code)
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace,store", BRIDGE_STORES)
@pytest.mark.parametrize("caller", ["member", "operator_key"])
@pytest.mark.parametrize("pid", [None, "abc", "-1", "", "0", " 4242", "4242 ", "\u0664\u0662\u0664\u0662", "9" * 5000],
                         ids=["missing", "letters", "negative", "empty", "zero", "leading_space", "trailing_space",
                              "non_ascii_digits", "too_long"])
async def test_discovery_record_without_a_valid_pid_is_not_discovered(
    namespace, store, caller, pid, watch, user_store,
):
    record = {"tmux_target": "deck:0.0", "pane_id": "%3"}
    if pid is not None:
        record["pid"] = pid
    watch.discovered[:] = [record]
    headers = await _member(user_store) if caller == "member" else OPERATOR
    response = await _issue(namespace, headers=headers)
    assert refusal(response) == (404, "session_not_found")
    assert store._tokens == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("case", UNBOUND_CASES + ["left_discovery"])
async def test_member_attach_rechecks_slot_binding(namespace, case, watch, monkeypatch):
    relays = _record_relays(monkeypatch)
    _, headers = await watch.director_session()
    token = (await _issue(namespace, headers=headers)).json()["token"]
    if case == "left_discovery":
        watch.discovered.clear()
    else:
        await watch.break_binding(case)
    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", token, "readonly"):
            pass
    assert refused.value.code == (4404 if case == "left_discovery" else 4401)
    assert relays == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("change", ["assignment_removed", "rebound_to_another_team", "binding_removed"])
async def test_member_attach_refuses_stale_team_authority(namespace, change, watch, user_store, monkeypatch):
    async def fail_before_relay(*args, **kwargs):
        pytest.fail("A refused attach reached the relay boundary.")

    monkeypatch.setattr(PtyRelay, "run", fail_before_relay)
    user_id, headers = await watch.director_session()
    issued = await _issue(namespace, headers=headers)
    assert issued.status_code == 200
    if change == "assignment_removed":
        async with user_store.begin() as db:
            assignment = await db.get(TeamDirector, (watch.team_id, user_id))
            await db.delete(assignment)
    elif change == "rebound_to_another_team":
        await watch.rebind_to_another_team()
    else:
        await watch.break_binding("no_binding")

    with pytest.raises(WebSocketDisconnect) as refused:
        with _connect(namespace, "deck:0.0", issued.json()["token"], "readonly"):
            pass

    assert refused.value.code == 4401


class RecordingSessions:
    """Wraps the app session factory and keeps every session it opens."""

    def __init__(self, maker):
        self.maker, self.opened = maker, []

    def __call__(self, *args, **kwargs):
        session = self.maker(*args, **kwargs)
        self.opened.append(session)
        return session


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("caller", ["member", "admin_session", "operator_key"])
async def test_attach_holds_no_database_session_during_relay(namespace, caller, watch, user_store, monkeypatch):
    # V2 finding 978: the attach check must not keep a session, transaction or connection for the terminal's life.
    from app import database

    if caller == "member":
        _, headers = await watch.director_session()
    else:
        headers = OPERATOR if caller == "operator_key" else await _member(user_store, role="admin")
    token = (await _issue(namespace, headers=headers)).json()["token"]  # the ticket request has completed
    recorder = RecordingSessions(user_store)
    monkeypatch.setattr(database, "AsyncSessionLocal", recorder)
    pool = user_store.kw["bind"].sync_engine.pool
    seen = []

    async def fake_run(self, websocket, *, subprotocol=None):
        seen.append((len(recorder.opened), [session.in_transaction() for session in recorder.opened], pool.checkedout()))
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    monkeypatch.setattr(PtyRelay, "run", fake_run)
    with _connect(namespace, "deck:0.0", token, "readonly"):
        pass
    route = agent_bridge.session_terminal if namespace == "agent-bridge" else cc_bridge.session_terminal
    assert "db" not in inspect.signature(route).parameters
    # A session-backed attach rechecks the credential before opening the relay.
    opened = 0 if caller == "operator_key" else 1
    assert seen == [(opened, [False] * opened, 0)]
