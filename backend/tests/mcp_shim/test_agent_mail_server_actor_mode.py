"""Exercise managed Supervisor transport with an in-memory HTTP endpoint."""

import httpx
import pytest

from mcp_shim import agent_mail_server as shim


@pytest.fixture
def actor_transport(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return httpx.Response(200, json={"message": {"id": 26}}, request=httpx.Request(method, url))

    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", "17", raising=False)
    monkeypatch.setattr(shim, "_state", {**shim._state, "offline_until": 0.0, "capability_token": "fixture-member"})
    monkeypatch.setenv("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN", "fixture-actor")
    monkeypatch.setattr(shim.httpx, "request", request)
    return calls


def test_actor_mail_does_not_register_a_slot(actor_transport):
    assert not shim._ensure_registered()["ok"]
    assert actor_transport == []


def test_actor_send_uses_pane_identity_and_no_token(actor_transport):
    assert shim.synth_city_send_message(3, "Status", "Checkpoint") == {"ok": True, "message_id": 26}
    [(method, url, options)] = actor_transport
    assert method == "POST"
    assert url.endswith("/external/agent-mail/messages")
    assert options["headers"] == {"X-Synth-City-Supervisor-Session": "17"}
    assert options["json"] == {
        "recipient_member_id": 3, "subject": "Checkpoint", "body_markdown": "Status",
    }


@pytest.mark.parametrize("prefix", ["agent-mail", "agent-teams", "external/agent-mail"])
def test_actor_transport_limits_credentials_to_pane_header(actor_transport, prefix):
    shim._synth_city_request("GET", prefix, "/example", headers={"authorization": "fixture-ignored"})
    assert actor_transport[0][2]["headers"] == {"X-Synth-City-Supervisor-Session": "17"}


def test_actor_bridge_carries_no_pane_or_token_header(actor_transport):
    shim._bridge_request("GET", "/example")
    assert actor_transport[0][2]["headers"] == {}


def test_actor_checkin_uses_the_same_credential_free_transport(actor_transport):
    assert shim.synth_city_supervisor_checkin(3, "2026-12-15T21:00:00Z")["ok"]
    assert actor_transport[0][1].endswith("/external/agent-mail/supervisor-checkin")
    assert actor_transport[0][2]["headers"] == {"X-Synth-City-Supervisor-Session": "17"}


def test_supervisor_api_refuses_a_non_api_path_before_transport(monkeypatch):
    from mcp_shim import supervisor_api

    calls = []

    def refuse_transport(*args, **kwargs):
        calls.append((args, kwargs))
        return httpx.Response(200)

    monkeypatch.setenv("SYNTH_CITY_SUPERVISOR_SESSION_ID", "17")
    monkeypatch.setattr(supervisor_api.httpx, "request", refuse_transport)
    with pytest.raises(SystemExit) as exc:
        supervisor_api.main(["GET", "/outside-api"])
    assert exc.value.code == 2
    assert calls == []


def test_supervisor_api_sends_only_pane_identity(monkeypatch):
    from mcp_shim import supervisor_api

    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs["headers"]))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setenv("SYNTH_CITY_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("SYNTH_CITY_SUPERVISOR_SESSION_ID", "17")
    monkeypatch.setenv("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN", "fixture-actor")
    monkeypatch.setattr(supervisor_api.httpx, "request", request)
    assert supervisor_api.main(["GET", "/api/v1/factory/work-items"]) == 0
    assert calls == [("GET", "http://127.0.0.1:8000/api/v1/factory/work-items",
                      {"X-Synth-City-Supervisor-Session": "17"})]


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Registration must refuse actor mode.")
def test_registration_invariant_detects_removed_actor_gate(actor_transport, monkeypatch):
    monkeypatch.setattr(shim, "_actor_mode", lambda: False)
    monkeypatch.setattr(shim, "_request", lambda *args, **kwargs: {"ok": True, "data": {"member": {"id": 1}}})
    test_actor_mail_does_not_register_a_slot(actor_transport)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Pane requests must discard other credentials.")
def test_credential_invariant_detects_removed_filter(actor_transport, monkeypatch):
    monkeypatch.setattr(shim, "_CREDENTIAL_HEADERS", set())
    test_actor_transport_limits_credentials_to_pane_header(actor_transport, "agent-teams")


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The bridge must receive no pane header.")
def test_bridge_invariant_detects_removed_prefix_gate(actor_transport, monkeypatch):
    monkeypatch.setattr(shim, "_SUPERVISOR_PREFIXES", shim._SUPERVISOR_PREFIXES | {"agent-bridge"})
    test_actor_bridge_carries_no_pane_or_token_header(actor_transport)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, reason="The API path must be confined before transport.")
def test_api_path_invariant_detects_removed_validator(monkeypatch):
    from mcp_shim import supervisor_api

    monkeypatch.setattr(supervisor_api, "_api_path", lambda path: path)
    test_supervisor_api_refuses_a_non_api_path_before_transport(monkeypatch)
