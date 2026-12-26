import asyncio
import importlib.util
import threading
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.auth_clients import anonymous, gated_app


@pytest.fixture(params=["pi-cli", "omp-cli"])
def shim(monkeypatch, request):
    import mcp_shim.agent_mail_server as module

    monkeypatch.setattr(module, "PROVIDER", request.param)
    monkeypatch.setattr(module, "_state", {
        "member_id": None, "capability_token": None, "session_key": "mcp:fixture",
        "offline_until": 0.0, "last_error": None, "closing": False, "closed": False,
    })
    monkeypatch.setattr(module, "_register_lock", threading.Lock())
    monkeypatch.setattr(module, "_heartbeat_stop", threading.Event())
    monkeypatch.setattr(module, "_heartbeat_thread", None)
    return module


@pytest.mark.invariant
def test_pi_bind_pending_handshake_uses_one_key_and_one_heartbeat(shim, monkeypatch):
    sent = []
    started = []
    responses = iter([
        {"ok": False, "error": {"code": "bind_pending", "status_code": 409}},
        {"ok": True, "data": {"member": {"id": 1}, "capability_token": "synthetic-token"}},
    ])
    def request(method, path, **kwargs):
        assert kwargs["json"]["provider"] == shim.PROVIDER
        sent.append(kwargs["json"]["session_key"])
        return next(responses)
    monkeypatch.setattr(shim, "_request", request)
    monkeypatch.setattr(shim._heartbeat_stop, "wait", lambda _: False)
    monkeypatch.setattr(shim, "_start_heartbeat_thread", lambda: started.append(True))
    assert shim._ensure_registered()["ok"]
    assert sent == ["mcp:fixture", "mcp:fixture"] and len(started) == 1
    assert shim._state["capability_token"] == "synthetic-token"


@pytest.mark.invariant
def test_pi_bind_pending_deadline_and_other_refusals_do_not_restart(shim, monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(shim.time, "monotonic", lambda: clock[0])
    def wait(duration):
        clock[0] += duration
        return False
    monkeypatch.setattr(shim._heartbeat_stop, "wait", wait)
    def request(*_args, **_kwargs):
        calls.append(True)
        return {"ok": False, "error": {"code": "bind_pending"}}
    monkeypatch.setattr(shim, "_request", request)
    assert not shim._ensure_registered()["ok"]
    assert clock[0] == 15.0 and len(calls) < 20
    assert shim._heartbeat_thread is None
    calls.clear()
    monkeypatch.setattr(shim, "_request", lambda *_args, **_kwargs: calls.append(True) or {"ok": False, "error": {"code": "slot_claim_mismatch"}})
    assert not shim._ensure_registered()["ok"] and len(calls) == 1


@pytest.mark.invariant
def test_private_close_ack_is_terminal_and_never_returns_capability(shim, monkeypatch):
    shim._state["capability_token"] = "synthetic-token"
    calls = []
    monkeypatch.setattr(shim, "_request", lambda method, path, **kwargs: calls.append((method, path)) or {"ok": True, "data": {"closed": True}})
    assert shim.__synth_city_mail_close_generation() == {"ok": True, "closed": True}
    assert shim.__synth_city_mail_close_generation() == {"ok": True, "closed": True}
    assert calls == [("POST", "/agent/close")]
    assert shim._heartbeat_stop.is_set()
    assert not shim._ensure_registered()["ok"]


@pytest.mark.invariant
def test_private_close_without_ack_does_not_claim_terminal_success(shim, monkeypatch):
    shim._state["capability_token"] = "synthetic-token"
    monkeypatch.setattr(shim, "_request", lambda *_args, **_kwargs: {"ok": True, "data": {}})
    assert not shim.__synth_city_mail_close_generation()["ok"]
    assert not shim._state["closed"] and shim._state["closing"]


@pytest.mark.invariant
def test_post_transport_failure_preserves_outcome_uncertainty(shim, monkeypatch):
    def timeout(*_args, **_kwargs):
        raise httpx.ReadTimeout("synthetic timeout")
    monkeypatch.setattr(shim.httpx, "request", timeout)
    result = shim._request("POST", "/messages", json={"body_markdown": "fixture"})
    assert result["outcome"] == "unknown"
    assert "Do not repeat" in result["suggestion"]


@pytest.mark.parametrize("provider", ["pi-cli", "omp-cli", "codex-cli", "claude-code", "unknown"])
@pytest.mark.invariant
def test_actual_mcp_tool_list_keeps_close_private_to_extensions(monkeypatch, provider):
    monkeypatch.setenv("SYNTH_CITY_PROVIDER", provider)
    location = Path(__file__).resolve().parents[2] / "mcp_shim/agent_mail_server.py"
    spec = importlib.util.spec_from_file_location(f"fixture_shim_{provider}", location)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = {tool.name for tool in asyncio.run(module.mcp.list_tools())}
    assert ("__synth_city_mail_close_generation" in names) == (provider in {"pi-cli", "omp-cli"})
    assert "synth_city_decide_continuation" in names
    assert len({name for name in names if name.startswith("synth_city_")}) == 56
    assert "synth_city_submit_campaign_summary" in names
    assert {"synth_city_list_campaign_design_reviews", "synth_city_record_campaign_design_verdict"} <= names
    assert "synth_city_supervisor_checkin" in names
    assert "synth_city_set_issue_difficulty" in names
    assert {"synth_city_get_backlog_coordination", "synth_city_report_backlog_assessment",
            "synth_city_report_owner_followup",
            "synth_city_get_operator_action_contexts", "synth_city_prepare_operator_action_contexts",
            "synth_city_prepare_work_remaining_summary"} <= set(names)


@pytest.mark.invariant
def test_delayed_bind_pending_never_starts_a_send_after_deadline(shim, monkeypatch):
    clock = [0.0]
    budgets = []
    monkeypatch.setattr(shim.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(shim._heartbeat_stop, "wait", lambda duration: clock.__setitem__(0, clock[0] + duration) or False)
    def request(*_args, **kwargs):
        budgets.append(kwargs["total_timeout"])
        clock[0] += 14.9
        return {"ok": False, "error": {"code": "bind_pending"}}
    monkeypatch.setattr(shim, "_request", request)
    assert shim._ensure_registered()["error"]["code"] == "mail_startup_expired"
    assert budgets == [15.0] and clock[0] == 15.0


@pytest.mark.invariant
def test_registration_success_within_budget_does_not_retry(shim, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(shim.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(shim, "_start_heartbeat_thread", lambda: None)
    def request(*_args, **kwargs):
        assert kwargs["total_timeout"] == 15.0
        clock[0] += 14.99
        return {"ok": True, "data": {"member": {"id": 1}, "capability_token": "fixture"}}
    monkeypatch.setattr(shim, "_request", request)
    assert shim._ensure_registered()["ok"]


@pytest.mark.invariant
def test_http_total_budget_cancels_sequential_phases_and_preserves_uncertainty(shim, monkeypatch):
    cancelled = threading.Event()
    async def request(_self, *_args, **_kwargs):
        try:
            # Each phase is far below the budget. All of them together last 30 seconds.
            for _phase in range(3000):
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200, json={"member": {"id": 1}}, request=httpx.Request("POST", "http://fixture"))
    monkeypatch.setattr(shim.httpx.AsyncClient, "request", request)
    result = shim._request("POST", "/agent/register", total_timeout=0.12, json={})
    assert result["outcome"] == "unknown"
    assert cancelled.wait(10)  # Ends a hang only.


@pytest.mark.invariant
def test_whoami_requests_share_the_registration_deadline(shim, monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(shim.time, "monotonic", lambda: clock[0])
    def request(method, _prefix, path, **kwargs):
        calls.append((path, shim._request_budget.deadline))
        if method == "POST":
            clock[0] = 14.5
            return {"ok": True, "data": {"member": {"id": 1}}}
        return {"ok": True, "data": {"members": [], "unread_count": 0, "pending_count": 0}}
    monkeypatch.setattr(shim, "_synth_city_request", request)
    monkeypatch.setattr(shim, "_start_heartbeat_thread", lambda: None)
    assert shim.synth_city_whoami()["ok"]
    assert len(calls) == 3 and all(deadline == 15.0 for _, deadline in calls)
    assert not hasattr(shim._request_budget, "deadline")


@pytest.fixture
def gated(db):
    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        yield app


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_omp_registration_route_requires_the_verified_mcp_pane(db, gated, tmp_path, monkeypatch):
    from app.api.v1 import agent_mail as routes
    from app.config import settings
    from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot
    from app.services import omp_activity_service
    from app.utils.peer_process import PeerPane

    pane = PeerPane(32000, "123", "omp-fixture:0.0", 32002)
    team = AgentTeamPreset(name="OMP team")
    db.add(team)
    await db.flush()
    slot = AgentTeamSlot(preset_id=team.id, position=0, display_name="OMP", provider="omp-cli",
                         repo_id="repo-omp", repo_path=str(tmp_path), repo_name="omp")
    db.add(slot)
    await db.flush()
    db.add(AgentPaneBinding(pane_pid=pane.pane_pid, pane_proc_start=pane.pane_proc_start,
                            slot_id=slot.id, preset_id=team.id))
    await db.commit()
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(routes, "resolve_request_pane", lambda _: pane)
    monkeypatch.setattr(omp_activity_service, "omp_registration_matches", lambda *_: True)
    body = {"provider": "omp-cli", "source": "mcp", "session_key": "mcp:omp-fixture",
            "cwd": str(tmp_path), "pid": 32001, "team_preset_id": team.id, "team_slot_id": slot.id}
    async with anonymous(gated) as client:
        url = "/api/v1/agent-mail/agent/register"

        async def refused(detail="omp_mail_binding_unverified", **overrides):
            result = await client.post(url, json={**body, **overrides})
            assert result.status_code == 409
            assert result.json()["detail"] == detail

        await refused(source="hook")
        with monkeypatch.context() as missing_tokens:
            missing_tokens.setattr(settings, "mail_capability_tokens_required", False)
            await refused()
        with monkeypatch.context() as missing_pane:
            missing_pane.setattr(routes, "resolve_request_pane", lambda _: None)
            await refused("bind_unverifiable")  # Sign-in refuses a claim with no pane before the OMP check.
        with monkeypatch.context() as wrong_process:
            wrong_process.setattr(omp_activity_service, "omp_registration_matches", lambda *_: False)
            await refused()

        def matches(peer, pid, cwd, slot_id):
            return (peer, pid, cwd, slot_id) == (pane, body["pid"], body["cwd"], slot.id)

        monkeypatch.setattr(omp_activity_service, "omp_registration_matches", matches)
        response = await client.post(url, json=body)
        assert response.status_code == 200
        assert response.json()["capability_token"]
        assert response.json()["session"]["provider"] == "omp-cli"
        stored = await routes.agent_mail_service.peek_session_by_key(db, body["session_key"])
        assert (stored.pid, stored.bound_pane_pid, stored.bound_pane_proc_start) == (
            body["pid"], pane.pane_pid, pane.pane_proc_start,
        )
