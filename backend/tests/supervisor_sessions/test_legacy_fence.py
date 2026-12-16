"""Ordinary emergency access through the legacy routes still reaches fixture services."""

import pytest

from app.api.v1.agent_bridge import router as agent
from app.api.v1.cc_bridge import router as cc
from app.services.agent_bridge import terminal_access
from app.services.bridge_terminal_tokens import TERMINAL_PROTOCOL_PREFIX, TicketPrincipal
from tests.supervisor_sessions.test_pane_fence import bridge


@pytest.mark.invariant
def test_legacy_emergency_access_reaches_only_ordinary_pane_services(bridge, monkeypatch):
    headers = {"x-test-key": "synthetic"}
    target = "fixture:0.0"
    principal = TicketPrincipal(1, None, True)

    async def ticket_principal(db, identity):
        assert identity == "emergency_key"
        return principal

    async def relay(self, socket, *, subprotocol):
        await socket.accept(subprotocol=subprotocol)
        await socket.send_bytes(b"fixture relay")
        await socket.close()

    async def paste(db, *, target, attachment_id, **kwargs):
        assert attachment_id == 1
        return {"pasted": True, "submitted": False, "target": target}

    pane = terminal_access.DiscoveredPane("%4", 1234)
    monkeypatch.setattr(terminal_access, "discovered_pane", lambda _: pane)
    monkeypatch.setattr(terminal_access, "user_ticket_principal", ticket_principal)
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session",
                        lambda name: "fixture" if name == target else "synth-supervisor-1-2")
    monkeypatch.setattr(terminal_access.discovery, "discovered_pane_id", lambda _: pane.pane_id)
    monkeypatch.setattr(agent, "user_ticket_principal", ticket_principal)
    monkeypatch.setattr(agent.agent_bridge_attachment_service, "paste_attachment", paste)

    for namespace, module in (("agent", agent), ("cc", cc)):
        monkeypatch.setattr(module, "discovered_pane", lambda _: pane)
        monkeypatch.setattr(module, "capture_pane_preview", lambda _: "fixture preview")
        monkeypatch.setattr(module.PtyRelay, "run", relay)
        minted = bridge.get(f"/{namespace}/token", params={"target": target, "purpose": "interactive"}, headers=headers)
        assert minted.status_code == 200
        protocol = f"{TERMINAL_PROTOCOL_PREFIX}{minted.json()['token']}"
        with bridge.websocket_connect(f"/{namespace}/sessions/{target}/terminal?mode=interactive",
                                      headers=dict(headers), subprotocols=[protocol]) as socket:
            assert socket.receive_bytes() == b"fixture relay"
        assert bridge.get(f"/{namespace}/sessions/{target}/preview", headers=headers).json()["content"] == "fixture preview"

    minted = bridge.get("/agent/token", params={"target": target, "purpose": "attachment"}, headers=headers)
    assert minted.status_code == 200
    result = bridge.post(f"/agent/sessions/{target}/attachments/1/paste", json={},
                         headers={**headers, "X-Synth-City-Terminal-Token": minted.json()["token"]})
    assert result.status_code == 200 and result.json()["pasted"] is True
