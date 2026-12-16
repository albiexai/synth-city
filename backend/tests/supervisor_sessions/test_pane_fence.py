"""The legacy fence rejects every managed target before a terminal or attachment operation."""

from types import SimpleNamespace
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from app.api.v1 import read_authority
from app.api.v1.agent_bridge import router as agent
from app.api.v1.cc_bridge import router as cc
from app.api.v1.deps import route_mail_session
from app.database import get_db
from app.services.agent_bridge import terminal_access
from app.services.bridge_terminal_tokens import TERMINAL_PROTOCOL_PREFIX, TerminalTokenStore, TicketPrincipal
from app.services.cc_bridge import spawn as cc_spawn
from app.services.principal import Principal


FENCED = {"detail": {"code": "supervisor_pane_fenced", "message": "Use the Supervisor terminal"}}


@pytest.fixture
def bridge(monkeypatch):
    app = FastAPI()
    app.include_router(agent.router, prefix="/agent")
    app.include_router(cc.router, prefix="/cc")
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[route_mail_session] = lambda: None

    def identity(request):
        if request.headers.get("x-test-key"):
            return "emergency_key"
        return Principal(1, "admin", "session", "test", session_id=1)

    async def authenticate(request, *args, **kwargs):
        return identity(request)

    async def unused(*args, **kwargs):
        raise AssertionError("The fenced route reached a side effect")

    def unused_discovery(*args, **kwargs):
        raise AssertionError("The fenced route reached pane discovery")

    monkeypatch.setattr(read_authority, "read_identity", identity)
    monkeypatch.setattr(read_authority, "_authenticate_read", authenticate)
    monkeypatch.setattr(terminal_access, "signin_enabled", lambda: True)
    monkeypatch.setattr(terminal_access, "discovered_pane", unused_discovery)
    monkeypatch.setattr(terminal_access.discovery, "discovered_pane_id", unused_discovery)
    for module in (cc, agent):
        monkeypatch.setattr(module, "signin_enabled", lambda: True)
        monkeypatch.setattr(module, "_terminal_tokens", TerminalTokenStore())
        monkeypatch.setattr(module, "authorize_admin", authenticate)
        monkeypatch.setattr(module, "capture_pane_preview", unused)
        monkeypatch.setattr(module, "discovered_pane", unused_discovery)
        monkeypatch.setattr(module.PtyRelay, "run", unused)
    monkeypatch.setattr(agent, "authorize_attachment_ticket", authenticate)
    monkeypatch.setattr(agent, "kill_session", unused)
    monkeypatch.setattr(cc_spawn, "kill_session", unused)
    for method in ("list_attachments", "create_attachment", "paste_attachment", "delete_attachment"):
        monkeypatch.setattr(agent.agent_bridge_attachment_service, method, unused)

    def resolve(argv, **kwargs):
        assert argv[:4] == ["tmux", "display-message", "-p", "-t"]
        assert argv[5:] == ["#{session_name}"]
        if argv[4] == "missing":
            return SimpleNamespace(returncode=1, stdout="")
        return SimpleNamespace(returncode=0, stdout="synth-supervisor-1-2\n")

    monkeypatch.setattr(terminal_access.subprocess, "run", resolve)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("target", ["synth-supervisor-1-2", "synth-supervisor-1", "synth-supervisor-*",
                                    "$3", "@4", "%5", "missing"])
@pytest.mark.parametrize("key", [False, True])
def test_legacy_routes_refuse_supervisor_and_missing_targets(bridge, target, key):
    headers = {"x-test-key": "synthetic"} if key else {}
    for namespace, module in (("agent", agent), ("cc", cc)):
        base = f"/{namespace}/sessions/{quote(target, safe='')}"
        for purpose in ("readonly", "interactive"):
            response = bridge.get(f"/{namespace}/token", params={"target": target, "purpose": purpose},
                                  headers=headers)
            assert response.status_code == 403
            assert response.json() == FENCED
        for method, url in (("GET", base + "/preview"), ("DELETE", base)):
            response = bridge.request(method, url, headers=headers)
            assert response.status_code == 403
            assert response.json() == FENCED
        principal = TicketPrincipal(1, None if key else 1, key)
        ticket = module._terminal_tokens.issue(target, "interactive", principal=principal)
        with pytest.raises(WebSocketDisconnect) as error, bridge.websocket_connect(
            base + "/terminal?mode=interactive", headers=dict(headers),
            subprotocols=[f"{TERMINAL_PROTOCOL_PREFIX}{ticket}"],
        ):
            pytest.fail("A Supervisor terminal was accepted")
        assert (error.value.code, error.value.reason) == (4403, "supervisor_pane_fenced")

    response = bridge.get("/agent/token", params={"target": target, "purpose": "attachment"}, headers=headers)
    assert response.status_code == 403
    assert response.json() == FENCED
    attachments = f"/agent/sessions/{quote(target, safe='')}/attachments"
    for method, suffix, kwargs in (
        ("GET", "", {}),
        ("POST", "", {"files": {"file": ("sample.txt", b"fixture")}}),
        ("POST", "/1/paste", {"json": {}}),
        ("DELETE", "/1", {}),
    ):
        ticket = agent._terminal_tokens.issue(target, "attachment")
        response = bridge.request(method, attachments + suffix, **kwargs,
                                  headers={**headers, "X-Synth-City-Terminal-Token": ticket})
        assert response.status_code == 403
        assert response.json() == FENCED


def test_signin_off_issues_the_existing_ticket_without_a_resolver_call(bridge, monkeypatch):
    monkeypatch.setattr(terminal_access, "signin_enabled", lambda: False)
    monkeypatch.setattr(agent, "signin_enabled", lambda: False)
    monkeypatch.setattr(cc, "signin_enabled", lambda: False)

    def unexpected(*args):
        pytest.fail("Sign-in-off called the target resolver")

    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", unexpected)
    for bridge_name in ("agent", "cc"):
        response = bridge.get(f"/{bridge_name}/token", params={"target": "missing", "purpose": "interactive"})
        assert response.status_code == 200
        assert response.json()["token"]


def test_removing_the_fence_fails_the_delete_contract(bridge, monkeypatch):
    monkeypatch.setattr(agent, "kill_session", lambda **kwargs: {"killed": True})
    url = "/agent/sessions/synth-supervisor-1-2"

    def assert_fenced():
        assert bridge.delete(url).status_code == 403

    assert_fenced()
    monkeypatch.setattr(terminal_access, "signin_enabled", lambda: False)
    with pytest.raises(AssertionError):
        assert_fenced()


@pytest.mark.asyncio
async def test_supervisor_panes_are_ineligible_for_reuse_or_adoption(monkeypatch):
    from app.services.agent_team_service import PlanConflictError, agent_team_service

    matching = {"session_name": "synth-supervisor-1-2", "pid": "4242"}

    async def no_candidate(_db, _slot, eligible, *args):
        assert eligible == []
        return None

    monkeypatch.setattr(agent_team_service, "_matching_attached_session", no_candidate)
    slot = SimpleNamespace(provider="codex-cli")
    assert await agent_team_service._matching_session(
        None, slot, [matching], set(), requires_disambiguation=False, attached_sessions=[], pane_bindings=[],
    ) is None
    for action in ("adopt", "reuse"):
        item = SimpleNamespace(action=action, matching_session=matching)
        with pytest.raises(PlanConflictError, match="Supervisor panes"):
            await agent_team_service._execute_plan_item(None, 1, None, slot, item)
