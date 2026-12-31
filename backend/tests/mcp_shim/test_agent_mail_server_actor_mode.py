"""Exercise managed Supervisor transport with an in-memory HTTP endpoint."""

import argparse
from inspect import getsource, getsourcefile

import httpx
import pytest

from mcp_shim import agent_mail_server as shim


@pytest.fixture
def actor_transport(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/maintainer-messages/26/read"):
            return httpx.Response(204, request=httpx.Request(method, url))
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


@pytest.mark.parametrize("prefix", ["agent-mail", "agent-teams", "conversation", "external/agent-mail"])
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


@pytest.mark.parametrize("managed", [True, False], ids=["pane", "bearer"])
def test_supervisor_maintainer_tools_keep_credentials_separate(actor_transport, monkeypatch, managed):
    if not managed:
        monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", None)
    sent = shim.synth_city_send_maintainer_message(11, "Check disks", "fixture-key", urgent=True)
    read = shim.synth_city_read_maintainer_messages(11)
    marked = shim.synth_city_mark_maintainer_message_read(11, 26)
    assert all(result["ok"] for result in (sent, read, marked))
    assert [(method, url.rsplit("/agent-mail", 1)[1]) for method, url, _ in actor_transport] == [
        ("POST", "/maintainer-messages"), ("GET", "/maintainer-messages"),
        ("POST", "/maintainer-messages/26/read"),
    ]
    expected = {"X-Synth-City-Supervisor-Session": "17"} if managed else {"Authorization": "Bearer fixture-actor"}
    assert all(options["headers"] == expected for _, _, options in actor_transport)
    assert actor_transport[0][2]["json"]["urgent"] is True
    assert all(options["params"] == {"team_id": 11} for _, _, options in actor_transport[1:])


def test_report_only_supervisor_does_not_send_maintainer_messages(actor_transport, monkeypatch):
    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", None)
    monkeypatch.setattr(shim, "_MANAGED_RUN", "report-only-fixture")
    result = shim.synth_city_send_maintainer_message(11, "Check disks", "fixture-key")
    assert result == {"ok": False, "error": {"code": "supervisor_reporting_only"}}
    assert actor_transport == []


def test_reply_to_owner_sends_every_argument_by_pane_identity(actor_transport):
    fields = {"body": "Done.", "kind": "confirmation_request", "idempotency_key": "synthetic-key",
              "reference": "ABCDEF", "action": "publish", "target": "v1"}
    assert shim.synth_city_reply_to_owner(**fields)["ok"]
    [(method, url, options)] = actor_transport
    assert (method, options["json"]) == ("POST", fields) and url.endswith("/api/v1/conversation/replies")
    assert options["headers"] == {"X-Synth-City-Supervisor-Session": "17"}


@pytest.mark.parametrize("kind, status, answer, waits", [
    ("confirmation_request", 200, {"state": "queued"}, True), ("confirmation_request", 200, {"state": "sent"}, True),
    # It did not arrive, and the factory has cancelled it. The owner would never write.
    ("confirmation_request", 200, {"state": "failed"}, False),
    ("confirmation_request", 409, {"detail": "conversation_confirmation_off"}, False),
    *((kind, 200, {"state": "queued"}, False) for kind in ("progress", "final", "unprompted"))])
def test_only_a_stored_request_says_to_send_nothing_else(actor_transport, monkeypatch, kind, status, answer, waits):
    monkeypatch.setattr(shim.httpx, "request", lambda method, url, **_: httpx.Response(
        status, json=answer, request=httpx.Request(method, url)))
    first, repeated = (shim.synth_city_reply_to_owner("Done.", kind, "synthetic-key") for _ in range(2))
    assert first == repeated and first["ok"] == (status == 200)
    assert ("cancels this request" in first.get("suggestion", "")) == waits


def test_the_reply_tool_says_what_cancels_a_request():
    text = " ".join(shim.synth_city_reply_to_owner.__doc__.split())
    assert "send nothing else until the owner writes: any other message, also a final, cancels the request." in text


def test_reply_with_an_unknown_outcome_can_be_repeated(actor_transport, monkeypatch):
    def lost(*_args, **_kwargs):
        raise httpx.ReadTimeout("fixture")

    monkeypatch.setattr(shim.httpx, "request", lost)
    result = shim.synth_city_reply_to_owner("Done.", "unprompted", "synthetic-key")
    assert result["outcome"] == "unknown" and "same idempotency_key" in result["suggestion"]


def test_claim_confirmation_sends_only_the_reference(actor_transport):
    for reference, path in (("ABCDEF", "ABCDEF"), ("../replies?x=1", "..%2Freplies%3Fx%3D1")):
        assert shim.synth_city_claim_confirmation(reference)["ok"]
        method, url, options = actor_transport.pop()
        assert method == "POST" and url.endswith(f"/api/v1/conversation/confirmations/{path}/claim")
        assert options["headers"] == {"X-Synth-City-Supervisor-Session": "17"} and "json" not in options


def test_claim_with_an_unknown_outcome_says_do_not_act(actor_transport, monkeypatch):
    def lost(*_args, **_kwargs):
        raise httpx.ReadTimeout("fixture")

    monkeypatch.setattr(shim.httpx, "request", lost)
    result = shim.synth_city_claim_confirmation("ABCDEF")
    assert (result["ok"], result["outcome"]) == (False, "unknown") and result["suggestion"].startswith("Do not act.")


def test_tool_is_refused_outside_a_supervisor_pane(actor_transport, monkeypatch):
    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", None)
    for answer in (shim.synth_city_reply_to_owner("Done.", "unprompted", "synthetic-key"),
                   shim.synth_city_claim_confirmation("ABCDEF")):
        assert answer == {"ok": False, "error": {"code": "supervisor_session_required"}}
    assert actor_transport == []


def test_actor_mail_direct_transport_ignores_environment(actor_transport):
    shim._synth_city_request("GET", "agent-teams", "/example")
    assert actor_transport[0][2].get("trust_env") is False


@pytest.mark.asyncio
async def test_actor_mail_bounded_transport_ignores_environment(actor_transport, monkeypatch):
    client_options = []

    class FakeAsyncClient:
        def __init__(self, **options):
            client_options.append(options)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def request(self, method, url, **kwargs):
            return httpx.Response(200, json={}, request=httpx.Request(method, url))

    monkeypatch.setattr(shim.httpx, "AsyncClient", FakeAsyncClient)
    response = await shim._bounded_http_request("GET", "http://controller.invalid/api/v1/example", 1, 1, {})
    assert response.status_code == 200
    assert client_options[0].get("trust_env") is False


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
        calls.append((method, url, kwargs["headers"], kwargs.get("trust_env"), kwargs.get("follow_redirects")))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setenv("SYNTH_CITY_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("SYNTH_CITY_SUPERVISOR_SESSION_ID", "17")
    monkeypatch.setenv("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN", "fixture-actor")
    monkeypatch.setattr(supervisor_api.httpx, "request", request)
    assert supervisor_api.main(["GET", "/api/v1/factory/work-items"]) == 0
    assert calls == [("GET", "http://127.0.0.1:8000/api/v1/factory/work-items",
                      {"X-Synth-City-Supervisor-Session": "17"}, False, False)]


def test_supervisor_api_checks_path_segments_purely():
    from mcp_shim import supervisor_api

    assert supervisor_api._api_path("/api/v1/example") == "/api/v1/example"
    with pytest.raises(argparse.ArgumentTypeError, match="path must stay inside"):
        supervisor_api._api_path("/api/v1/./example")


def _replace_transport_guard(monkeypatch, module, name, condition, replacement):
    original = getattr(module, name)
    source = getsource(original)
    if source.count(condition) != 1:
        raise RuntimeError(f"could not isolate the protected condition in {name}")
    variant = dict(vars(module))
    exec(compile(source.replace(condition, replacement, 1), getsourcefile(original), "exec"), variant)
    monkeypatch.setattr(module, name, variant[name])


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Direct actor Mail must ignore environment settings.")
def test_direct_mail_invariant_detects_removed_environment_isolation(actor_transport, monkeypatch):
    _replace_transport_guard(monkeypatch, shim, "_synth_city_request", 'kwargs["trust_env"] = False', "pass")
    test_actor_mail_direct_transport_ignores_environment(actor_transport)


@pytest.mark.asyncio
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Bounded actor Mail must ignore environment settings.")
async def test_bounded_mail_invariant_detects_removed_environment_isolation(actor_transport, monkeypatch):
    _replace_transport_guard(monkeypatch, shim, "_bounded_http_request", '{"trust_env": False}', "{}")
    await test_actor_mail_bounded_transport_ignores_environment(actor_transport, monkeypatch)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The Supervisor API must ignore environment settings.")
def test_api_invariant_detects_removed_environment_isolation(monkeypatch):
    from mcp_shim import supervisor_api

    _replace_transport_guard(monkeypatch, supervisor_api, "main", "trust_env=False, ", "")
    test_supervisor_api_sends_only_pane_identity(monkeypatch)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=pytest.fail.Exception, reason="The API path validator must reject dot segments.")
def test_api_invariant_detects_removed_segment_check(monkeypatch):
    from mcp_shim import supervisor_api

    _replace_transport_guard(monkeypatch, supervisor_api, "_api_path",
                             'or any(segment in {".", ".."} for segment in path.split("/"))', "")
    test_supervisor_api_checks_path_segments_purely()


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
