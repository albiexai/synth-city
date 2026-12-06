"""Terminal grants never turn read-only access into pane input."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.database import get_db
from app.main import app
from app.api.v1.agent_bridge import router as agent_bridge
from app.api.v1.cc_bridge import router as cc_bridge
from app.models.database import AgentPaneBinding, MailAgentSession, MailTeamMember
from app.services.agent_bridge import spawn
from app.services.agent_mail_service import agent_mail_service
from app.services.cc_bridge.pty_relay import PtyRelay
from app.services.team_targets import BoundPaneSession
from app.utils import peer_process
from tests.users.test_team_directors_api import seed_directed_team
from tests.users.test_users_api import OPERATOR, acting_as, refusal, seed_user
from tests.users.test_users_api import user_client as user_client, user_store as user_store


@pytest.fixture(autouse=True)
def terminal_grants(monkeypatch, user_store):
    monkeypatch.setattr(settings, "operator_token", "test-operator-secret")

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
async def test_team_director_needs_admin_for_interactive_ticket(namespace, user_client, user_store):
    mail_token = "synthetic-terminal-mail-token"
    async with user_store.begin() as db:
        director = await seed_user(db, "terminal-director")
        admin = await seed_user(db, "terminal-admin", "admin")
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
    assert (await user_client.get(path, params={"target": "deck:0.0"})).status_code == 200


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same-team", "other-team", "unbound", "stale", "dead", "unreadable", "changed"])
async def test_director_kill_requires_all_panes_in_their_team(case, user_client, user_store, monkeypatch):
    async with user_store.begin() as db:
        director = await seed_user(db, "kill-director")
        admin = await seed_user(db, "kill-admin", "admin")
        team = await seed_directed_team(db, director)
        other = await seed_directed_team(db, admin, "Other team")
        db.add(AgentPaneBinding(preset_id=team.id, pane_pid=110, pane_proc_start="10"))
        if case != "unbound":
            db.add(AgentPaneBinding(preset_id=other.id if case == "other-team" else team.id,
                                    pane_pid=120, pane_proc_start="20"))

    second_pane_dead = 1 if case == "dead" else 0
    panes = f"$4\tdeck\t0.0\t%10\t110\t0\n$4\tdeck\t1.0\t%20\t120\t{second_pane_dead}\n"
    observations = 0

    def fake_inventory(*args):
        nonlocal observations
        assert args[:3] == ("list-panes", "-a", "-F")
        observations += 1
        if case == "unreadable":
            return None
        if case == "changed" and observations >= 2:
            return panes + "$4\tdeck\t2.0\t%30\t130\t0\n"
        return panes

    starts = {110: "10", 120: "21" if case == "stale" else "20", 130: "30"}
    monkeypatch.setattr(peer_process, "_run_tmux", fake_inventory)
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda pid: (1, starts[pid]))
    killed = []

    def fake_kill(argv, **kwargs):
        assert argv[:3] == ["tmux", "kill-session", "-t"]
        killed.append(argv[3])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(peer_process.subprocess, "run", fake_kill)
    path = "/api/v1/agent-bridge/sessions/deck"
    response = await user_client.delete(path, headers=acting_as(director.id))
    if case == "same-team":
        assert response.json() == {"killed": True}
        assert killed == ["$4"]
        outsider = await user_client.delete(path, headers=acting_as(admin.id))
        assert refusal(outsider) == (403, "not_team_director")
        assert killed == ["$4"]
    else:
        assert refusal(response) == (403, "admin_required")
        assert killed == []
        if case != "changed":
            assert (await user_client.delete(path, headers=acting_as(admin.id))).json() == {"killed": True}
            assert killed == ["deck"]


@pytest.mark.invariant
@pytest.mark.parametrize("matching_metadata", [True, False], ids=["matching", "stale"])
def test_authorized_session_kill_cleans_only_the_matching_worktree(monkeypatch, matching_metadata):
    session = BoundPaneSession("$4", "deck", 1, frozenset({("%10", 110, "10")}))
    pane_id, pane_pid = ("%10", 110) if matching_metadata else ("%20", 120)
    metadata = {"pane_id": pane_id, "pane_pid": pane_pid, "provider": "claude-code", "mode": "worktree",
                "directory": "/fixture/repo", "worktree_name": "fixture-worktree"}
    monkeypatch.setattr(spawn, "_spawned_sessions", {"deck": metadata})
    commands = []

    def fake_run(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    assert spawn.kill_session("deck", cleanup_worktree=True, authorized_session=session) == {"killed": True}
    expected = [["tmux", "kill-session", "-t", "$4"]]
    if matching_metadata:
        expected.append(["git", "-C", "/fixture/repo", "worktree", "remove", "fixture-worktree", "--force"])
    assert commands == expected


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
