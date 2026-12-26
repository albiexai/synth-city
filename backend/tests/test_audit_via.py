"""Operator write attribution and the Director-action boundary.

The signed-in person or the emergency key is the authority for the write. ``via`` is attribution: ``mail_tool`` is a fact
the server derives from a validated Mail session; ``ui`` and ``api`` are labels from the browser's Origin header and are not
proof of who called. An unknown, closed or stale session token refuses an otherwise authorized write (#1292); the event
names no session.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from itertools import product
import json
import os
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import factory_maintenance
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactoryUser, GithubApprovalRequest,
    GithubWorkItem, GithubWorkspace, MailAgentSession, TeamGithubScope,
)
from app.models.schemas import MailAgentRegisterRequest
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import agent_mail_service
from app.utils import peer_process
from tests.auth_clients import EMERGENCY_KEY, admin, anonymous, director, emergency_key, gated_app, member

OPERATOR_KEY = "audit-via-test-operator-key"
SESSION_TOKEN = "audit-via-test-session-token"
UI_ORIGIN = "http://localhost:5173"
PATH = "/api/v1/agent-teams/presets"
MAIL_REFUSAL = "director_action_not_via_mail"
# A made-up pane: the pid is above Linux's limit, so no test depends on a process of this host.
PANE_PID = 2**30


@pytest.fixture(autouse=True)
def live_pane(monkeypatch):
    real = peer_process.pane_is_alive
    monkeypatch.setattr(peer_process, "pane_is_alive",
                        lambda pid, start: True if pid == PANE_PID else real(pid, start))


@pytest_asyncio.fixture
async def db():
    async with _audit_db() as session:
        yield session


@asynccontextmanager
async def _audit_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def client(db, preset, monkeypatch):
    async with _audit_client(db, monkeypatch, preset.id) as audit_client:
        yield audit_client


@asynccontextmanager
async def _audit_client(db, monkeypatch, preset_id):
    """A Director of the team, the least caller of a team write. The key is set for the tests that send one."""
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)

    async def _override():
        yield db

    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as gated, \
            patch.dict(gated.dependency_overrides, {get_db: _override}):
        async with director(gated, db, preset_id) as caller:
            yield caller


@asynccontextmanager
async def _audit_case(monkeypatch):
    with monkeypatch.context() as scoped:
        async with _audit_db() as db:
            preset = await _make_preset(db)
            async with _audit_client(db, scoped, preset.id) as client:
                yield db, preset, client


@pytest_asyncio.fixture
async def preset(db):
    return await _make_preset(db)


async def _make_preset(db):
    row = AgentTeamPreset(name="Audit via")
    db.add(row)
    await db.commit()
    return row


async def _session(db, tmp_path, **changes) -> MailAgentSession:
    request = MailAgentRegisterRequest(source="mcp", provider="pi-cli", cwd=str(tmp_path),
                                       session_key="mcp:audit-via", pid=os.getpid())
    _member, session = await agent_mail_service.register_session(db, request)
    session.capability_token_hash = agent_mail_service.hash_capability_token(SESSION_TOKEN)
    for name, value in changes.items():
        setattr(session, name, value)
    await db.commit()
    return session


async def _agent_session(db, tmp_path, preset, **changes) -> MailAgentSession:
    """A Mail session that is current with sign-in required: in a slot of the team, with a bound, live pane."""
    slot = AgentTeamSlot(preset_id=preset.id, position=0, display_name="Agent", provider="pi-cli", repo_id="r",
                         repo_name="r", repo_path=str(tmp_path), launch_options={})
    db.add(slot)
    await db.flush()
    db.add(AgentPaneBinding(preset_id=preset.id, slot_id=slot.id, pane_pid=PANE_PID, pane_proc_start="audit-via-pane"))
    return await _session(db, tmp_path, **{"team_preset_id": preset.id, "team_slot_id": slot.id,
                                           "bound_pane_pid": PANE_PID, "bound_pane_proc_start": "audit-via-pane", **changes})


def _mail_headers(operator_key=None):
    """An agent's Mail token, with an emergency key only when the case sends one."""
    key = {} if operator_key is None else {"X-Synth-City-Operator-Token": operator_key}
    return {"X-Synth-City-Session-Token": SESSION_TOKEN, **key}


async def _events(db, preset, kind="policy_change"):
    rows = await db.execute(select(FactoryAuditEvent).where(
        FactoryAuditEvent.team_preset_id == preset.id, FactoryAuditEvent.event_kind == kind)
        .order_by(FactoryAuditEvent.id))
    return list(rows.scalars().all())


async def _campaign(client, preset, milestone="v4.2", **headers):
    return await client.patch(f"{PATH}/{preset.id}", json={"backlog_milestone": milestone}, headers=headers)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_route_audit_event_has_the_request_access_path(tmp_path_factory, monkeypatch):
    cases = [
        ("PUT", "agent-teams/presets/{preset}/supervisor", {"actor_id": None}, "policy_change"),
        ("PUT", "agent-teams/presets/{preset}/dispatch-pause", {"paused": True, "reason": "test"}, "policy_change"),
        ("PUT", "agent-teams/presets/{preset}/leader", {
            "leader_slot_id": 99, "expected_updated_at": "2026-01-01T00:00:00Z", "reason": "test",
        }, "leader_assignment"),
        ("PATCH", "agent-teams/github-scopes/{scope}", {"base_ref": "origin/new-base"}, "policy_change"),
        ("PATCH", "agent-teams/github-scopes/{scope}/continuation-policy", {
            "continuation_enabled": True, "max_continuation_revisions": 2, "max_continuation_failed_heads": 3,
            "max_failed_heads_per_revision": 1, "max_scope_paths": 8, "max_scope_commands": 4,
        }, "policy_change"),
        ("POST", "agent-teams/github-scopes/{scope}/workspaces/{workspace}/force-release", {
            "force": True, "expected_leased_at": "2026-01-01T00:00:00Z", "reason": "test",
        }, "workspace_release"),
        ("POST", "agent-teams/github-work-items/{item}/abandon", {"reason": "test"}, "operator_escalation"),
        ("POST", "agent-teams/presets/{preset}/work-items/{item}/resume-attempt",
         {"resume": True}, "prepared_attempt_resume"),
        ("POST", "agent-teams/github-work-items/{item}/approval-requests/{request}/cancel",
         {"cancel": True, "dispatch_nonce": "test-nonce", "reason": "test"}, "recovery_cancellation"),
        ("POST", "agent-teams/github-work-items/{item}/continuation-requests/{request}/cancel",
         {}, "request_cancellation"),
        ("POST", "agent-teams/github-work-items/{item}/scope-revisions/1/checkpoint-release",
         {"release": True, "dispatch_nonce": "test-nonce", "approval_request_id": 1, "stage": "ack"},
         "recovery_checkpoint_release"),
        ("POST", "agent-teams/github-work-items/{item}/scope-revisions/1/cancel",
         {"cancel": True, "dispatch_nonce": "test-nonce", "reason": "test"}, "recovery_cancellation"),
        ("POST", "factory/review-acceptances", {
            "declaration_id": "via-test-review", "work_item_id": 999,
            "attempt": "item:999:launch:None:revision:None", "artifact": "example/audit/pull/1",
            "version": "a" * 40, "reviewer": "Independent reviewer", "reviewer_kind": "human",
            "independent": True, "decision": "accepted", "occurred_at": "2026-01-01T00:00:00Z",
            "source_kind": "operator_attested", "source_ref": "test",
        }, "review_acceptance_declared"),
    ]
    for method, path, body, event_kind in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        async with _audit_case(monkeypatch) as (db, preset, client):
            scope = TeamGithubScope(preset_id=preset.id, repo_owner="example", repo_name="audit", repo_path="/tmp/audit")
            db.add(scope)
            await db.flush()
            item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Audit", issue_url="https://example.invalid/1",
                                  github_updated_at=datetime(2026, 1, 1), dispatch_status="pending")
            workspace = GithubWorkspace(scope_id=scope.id, path="/tmp/audit-ws", kind="primary")
            db.add_all((item, workspace))
            await db.commit()
            request_id = None
            if "{request}" in path:
                member = (await _session(db, tmp_path)).member_id
                request = GithubApprovalRequest(
                    work_item_id=item.id, dispatch_nonce="test-nonce", approval_round=1, request_fingerprint="test",
                    owner_member_id=member, leader_member_id=member,
                    request_kind="initial_plan" if "/approval-requests/" in path else "continuation",
                )
                db.add(request)
                await db.commit()
                request_id = request.id
            url = path.format(preset=preset.id, scope=scope.id, item=item.id, workspace=workspace.id, request=request_id)
            # A review acceptance is an admin's route. The others are team actions.
            async with admin(app, db) if url.startswith("factory/") else nullcontext(client) as sender:
                response = await sender.request(method, f"/api/v1/{url}", json=body, headers={"Origin": UI_ORIGIN})
            assert response.status_code in (200, 201, 409), response.text
            events = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == event_kind))).all()
            assert events
            if url.endswith("/dispatch-pause"):
                assert response.status_code == 200
                assert [event.action_outcome for event in events] == ["applied"]
            assert {(event.actor_kind, event.via, event.actor_session_id) for event in events} == {("operator", "ui", None)}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_refuses_the_validated_mail_path(client, db, preset, tmp_path):
    session = await _agent_session(db, tmp_path, preset)
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="example", repo_name="audit", repo_path=str(tmp_path))
    db.add(scope)
    await db.commit()
    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/1/force-release",
        json={"force": True, "expected_leased_at": "2026-01-01T00:00:00Z", "reason": "test"},
        headers={"Origin": UI_ORIGIN, "X-Synth-City-Session-Token": SESSION_TOKEN},
    )
    assert (response.status_code, response.json()["detail"]["code"]) == (403, MAIL_REFUSAL)
    (event,) = (await db.scalars(select(FactoryAuditEvent))).all()
    assert (event.action_outcome, event.actor_kind, event.via, event.actor_session_id) == (
        "rejected", "operator", "mail_tool", session.id,
    )
    assert event.sanitized_reason == MAIL_REFUSAL


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["scope-delete", "maintenance", "settings"])
async def test_table_guards_refuse_current_mail_before_reaching_the_handler(client, db, preset, tmp_path, monkeypatch, route):
    session = await _agent_session(db, tmp_path, preset)
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="example", repo_name="audit", repo_path=str(tmp_path))
    db.add(scope)
    await db.commit()
    scope_id = scope.id
    maintenance = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(factory_maintenance, "context", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(factory_maintenance, "resume_observation_pause", maintenance)
    method, path, payload = {
        "scope-delete": ("DELETE", f"/agent-teams/github-scopes/{scope_id}", None),
        "maintenance": ("POST", f"/agent-teams/presets/{preset.id}/work-items/1/resume-observation", {"pause_id": 1}),
        "settings": ("POST", "/config/validate-settings", {"settings": {}}),
    }[route]
    async with nullcontext(client) if route == "scope-delete" else admin(app, db) as sender:
        response = await sender.request(method, f"/api/v1{path}", json=payload,
                                        headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert (response.status_code, response.json()["detail"]["code"]) == (403, MAIL_REFUSAL)
    (event,) = (await db.scalars(select(FactoryAuditEvent))).all()
    assert (event.actor_kind, event.actor_session_id, event.via, event.action_outcome) == (
        "operator", session.id, "mail_tool", "rejected",
    )
    assert await db.get(TeamGithubScope, scope_id) is not None
    maintenance.assert_not_awaited()

@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,service,body",
    [
        ("end-stopped", "end_stopped_item", {
            "operation_id": "test", "expected_dispatch_generation": None, "expected_scope_revision": 0,
            "outcome": "deferred", "target_milestone": "v4.5", "reason": "test",
        }),
        ("terminal-revisions/1/reconcile", "reconcile_terminal_revision", {
            "operation_id": "test", "expected_context_sha256": "a" * 64, "reason": "test",
        }),
        ("resume-observation", "resume_observation_pause", {"pause_id": 1, "reason": "test"}),
    ],
)
async def test_maintenance_operator_routes_forward_the_audit_actor(
    client, db, preset, monkeypatch, endpoint, service, body,
):
    monkeypatch.setattr(factory_maintenance, "context", AsyncMock(return_value=(None, None)))
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="example", repo_name="audit", repo_path="/tmp/audit")
    db.add(scope)
    await db.flush()
    # A Director's authority comes from the team of the item, so the item must exist.
    db.add(GithubWorkItem(id=1, scope_id=scope.id, issue_number=1, issue_title="Audit",
                          issue_url="https://example.invalid/1", github_updated_at=datetime(2026, 1, 1),
                          dispatch_status="pending"))
    await db.commit()
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(factory_maintenance, service, handler)
    # Ending a stopped item is a team action; the other two are an admin's.
    async with nullcontext(client) if endpoint == "end-stopped" else admin(app, db) as sender:
        response = await sender.post(f"{PATH}/{preset.id}/work-items/1/{endpoint}", json=body)
    assert response.status_code == 200, response.text
    handler.assert_awaited_once()
    caller_id = await db.scalar(select(FactoryUser.id).order_by(FactoryUser.id.desc()).limit(1))
    assert handler.await_args.kwargs["actor"] == {
        **audit.derive_actor(actor_kind="operator", via="api"),
        "actor_user_id": caller_id, "actor_credential": "session", "actor_reference": f"user:{caller_id}",
    }


# --- derive_actor ---------------------------------------------------------------------------------------------------------


@pytest.mark.invariant
def test_the_operator_actor_keeps_its_shape_when_no_access_path_is_given():
    assert audit.derive_actor(actor_kind="operator") == {
        "actor_kind": "operator", "actor_member_id": None, "actor_session_id": None,
        "actor_reference": "shared-operator-credential"}


@pytest.mark.invariant
def test_the_access_path_is_recorded_and_only_known_paths_are_accepted():
    for via in ("ui", "mail_tool", "api"):
        assert audit.derive_actor(actor_kind="operator", via=via)["via"] == via
    with pytest.raises(ValueError):
        audit.derive_actor(actor_kind="operator", via="curl")


@pytest.mark.invariant
def test_an_operator_never_asserts_a_member_and_asserts_a_session_only_through_a_mail_tool():
    with pytest.raises(ValueError, match="operator_role_cannot_assert_identity"):
        audit.derive_actor(actor_kind="operator", member_id=3)
    with pytest.raises(ValueError, match="operator_role_cannot_assert_identity"):
        audit.derive_actor(actor_kind="operator", session_id=9, via="ui")
    actor = audit.derive_actor(actor_kind="operator", session_id=9, via="mail_tool")
    assert actor["actor_session_id"] == 9 and actor["actor_member_id"] is None


@pytest.mark.invariant
def test_an_external_actor_records_its_kind_and_actor_id_and_nothing_else():
    actor = audit.derive_actor(actor_kind="external_actor", external_actor_id=6)
    assert actor == {"actor_kind": "external_actor", "actor_member_id": None, "actor_session_id": None,
                     "actor_reference": "external_actor:6"}
    with pytest.raises(ValueError):
        audit.derive_actor(actor_kind="external_actor")
    with pytest.raises(ValueError):
        audit.derive_actor(actor_kind="external_actor", external_actor_id=6, member_id=1)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_external_actor_event_is_stored_with_the_actor_id(db, preset):
    await audit.record_event(
        db, event_kind="policy_change", source="test", occurred_at=datetime.utcnow(),
        actor=audit.derive_actor(actor_kind="external_actor", external_actor_id=6), team_preset_id=preset.id)
    await db.commit()
    (event,) = await _events(db, preset)
    assert (event.actor_kind, event.actor_reference, event.via) == ("external_actor", "external_actor:6", None)


# --- the route records how a change was made ------------------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("headers,expected", [
    ({"Origin": UI_ORIGIN}, "ui"),
    ({}, "api"),
    ({"Origin": "https://not-configured.example"}, "api"),
])
async def test_a_campaign_change_records_the_label_from_the_origin(client, db, preset, headers, expected):
    response = await _campaign(client, preset, **headers)
    assert response.status_code == 200
    (event,) = await _events(db, preset)
    assert (event.via, event.actor_kind, event.actor_session_id) == (expected, "operator", None)
    assert event.after_values["backlog_milestone"] == "v4.2" and event.before_values["backlog_milestone"] is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("operator_key", [None, "wrong-key", OPERATOR_KEY])
async def test_campaign_update_through_mail_is_refused_and_audited(client, db, preset, tmp_path, operator_key):
    session = await _agent_session(db, tmp_path, preset)
    await _campaign(client, preset, "v4.2", Origin=UI_ORIGIN)
    async with anonymous(app) as nobody:  # the key sent here is the only other credential
        response = await _campaign(nobody, preset, "v4.3", **_mail_headers(operator_key))
    if operator_key == "wrong-key":  # the sign-in gate refuses a bad key before any Mail rule
        assert (response.status_code, response.json()["detail"]) == (401, "operator_token_invalid")
        await db.refresh(preset)
        assert preset.backlog_milestone == "v4.2"
        assert [(e.via, e.actor_session_id) for e in await _events(db, preset)] == [("ui", None)]
        return
    assert response.status_code == 403 and response.json()["detail"]["code"] == MAIL_REFUSAL
    assert "UI" in response.json()["detail"]["message"]
    await db.refresh(preset)
    assert preset.backlog_milestone == "v4.2"
    ui, tool = await _events(db, preset)
    assert (ui.via, ui.actor_session_id) == ("ui", None)
    assert (tool.via, tool.actor_session_id) == ("mail_tool", session.id)
    expected_actor = ("operator", None) if operator_key == OPERATOR_KEY else ("member", session.member_id)
    assert (tool.actor_kind, tool.actor_member_id) == expected_actor
    assert tool.action_outcome == "rejected" and tool.sanitized_reason == MAIL_REFUSAL


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_valid_session_wins_over_the_origin_and_caller_claims_are_never_read(client, db, preset, tmp_path):
    session = await _agent_session(db, tmp_path, preset)
    response = await client.patch(
        f"{PATH}/{preset.id}", json={"backlog_milestone": "v4.2", "actor_session_id": 999, "via": "ui"},
        headers={"X-Synth-City-Session-Token": SESSION_TOKEN, "Origin": UI_ORIGIN, "X-Synth-City-Session-Id": "999"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == MAIL_REFUSAL
    (event,) = await _events(db, preset)
    assert (event.via, event.actor_session_id) == ("mail_tool", session.id)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("case", ["invalid", "closed", "stale"])
async def test_a_bad_session_token_refuses_the_write_and_is_recorded_as_unattributed(
        client, db, preset, tmp_path, monkeypatch, case, strict):
    """The attribution rule does not depend on whether Mail enforces capability tokens (review 5930749403, P2)."""
    monkeypatch.setattr(settings, "mail_capability_tokens_required", strict)
    changes = {"closed": {"closed_at": datetime.utcnow()}, "stale": {"mailbox_status": "offline"}}.get(case, {})
    await _agent_session(db, tmp_path, preset, **changes)
    token = "not-the-token" if case == "invalid" else SESSION_TOKEN
    response = await _campaign(client, preset, Origin=UI_ORIGIN, **{"X-Synth-City-Session-Token": token})
    assert (response.status_code, response.json()["detail"]) == (401, f"session_token_{case}")
    await db.refresh(preset)
    assert preset.backlog_milestone is None
    (event,) = await _events(db, preset)
    assert (event.via, event.actor_kind, event.actor_session_id, event.actor_member_id) == ("ui", "operator", None, None)
    assert (event.action_outcome, event.sanitized_reason) == ("rejected", f"session_token_{case}")
    assert event.actor_credential == "session" and "session_invalid" not in event.context_snapshot


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("pane_alive,expected", [(True, "mail_tool"), (False, "api")])
async def test_a_role_bearing_session_is_attributed_only_while_its_pane_is_alive(
        client, db, preset, tmp_path, monkeypatch, strict, pane_alive, expected):
    """A slot-bound session needs its bound pane alive, under either Mail setting. The pane reader is faked."""
    from app.api.v1 import deps
    monkeypatch.setattr(settings, "mail_capability_tokens_required", strict)
    monkeypatch.setattr(deps.peer_process, "pane_is_alive", lambda pid, start: pane_alive)
    session = await _agent_session(db, tmp_path, preset, bound_pane_pid=424242, bound_pane_proc_start="fake-start")
    response = await _campaign(client, preset, **{"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert response.status_code == (403 if expected == "mail_tool" else 401)
    await db.refresh(preset)
    assert preset.backlog_milestone is None
    (event,) = await _events(db, preset)
    assert event.via == expected
    assert event.actor_session_id == (session.id if expected == "mail_tool" else None)
    assert event.sanitized_reason == (MAIL_REFUSAL if expected == "mail_tool" else "session_token_stale")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_role_bearing_session_without_a_recorded_pane_is_refused(client, db, preset, tmp_path, monkeypatch):
    from app.api.v1 import deps
    monkeypatch.setattr(deps.peer_process, "pane_is_alive", lambda pid, start: True)  # only the missing record refuses
    await _agent_session(db, tmp_path, preset, bound_pane_pid=None, bound_pane_proc_start=None)
    response = await _campaign(client, preset, **{"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert (response.status_code, response.json()["detail"]) == (401, "session_token_stale")
    await db.refresh(preset)
    assert preset.backlog_milestone is None
    (event,) = await _events(db, preset)
    assert (event.via, event.actor_session_id, event.sanitized_reason) == ("api", None, "session_token_stale")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
async def test_a_valid_session_is_attributed_under_either_setting(client, db, preset, tmp_path, monkeypatch, strict):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", strict)
    session = await _agent_session(db, tmp_path, preset)
    response = await _campaign(client, preset, **{"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert response.status_code == 403
    (event,) = await _events(db, preset)
    assert (event.via, event.actor_session_id) == ("mail_tool", session.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_event_from_before_the_refusal_still_shows_its_invalid_marker(client, db, preset):
    """v4.2 to v4.6 recorded the write as applied, with a flag in its snapshot. Nothing sets the flag now."""
    await _campaign(client, preset)
    (event,) = await _events(db, preset)
    assert "session_invalid" not in event.context_snapshot
    event.context_snapshot = {**event.context_snapshot, "session_invalid": True}
    await db.commit()
    async with admin(app, db) as reader:  # the audit trail is an admin's read
        listed = await reader.get("/api/v1/factory/audit-events", params={"event_kind": "policy_change"})
    (shown,) = listed.json()["items"]
    assert shown["context_snapshot"]["session_invalid"] is True


async def _refusals(db, preset):
    rows = await db.execute(select(FactoryAuditEvent).where(
        FactoryAuditEvent.team_preset_id == preset.id, FactoryAuditEvent.action_outcome == "rejected")
        .order_by(FactoryAuditEvent.id))
    return list(rows.scalars().all())


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("token,status,reason", [("bad-token", 401, "session_token_invalid"),
                                                 (SESSION_TOKEN, 403, MAIL_REFUSAL)])
async def test_a_mail_token_is_refused_before_business_rules(client, db, preset, tmp_path, token, status, reason):
    """Without the token, this request is refused with ``leader_assignment_required``."""
    session = await _agent_session(db, tmp_path, preset)
    response = await client.patch(f"{PATH}/{preset.id}", json={"autonomy_enabled": True},
                                  headers={"X-Synth-City-Session-Token": token, "Origin": UI_ORIGIN})
    assert response.status_code == status and reason in response.text
    await db.refresh(preset)
    assert preset.autonomy_enabled is not True
    (event,) = await _refusals(db, preset)
    assert (event.via, event.actor_session_id) == (("mail_tool", session.id) if status == 403 else ("ui", None))
    assert event.sanitized_reason == reason
    assert token not in json.dumps([str(v) for v in (event.context_snapshot, event.before_values, event.after_values)])


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_route_function_still_works_when_called_directly_without_a_context(db, preset):
    """The hosted suite calls update_preset(id, request, None, db) by position; that call keeps working."""
    from app.api.v1.agent_teams import update_preset
    from app.models.schemas import AgentTeamPresetUpdate
    renamed = await update_preset(preset.id, AgentTeamPresetUpdate(name="Direct"), None, db)
    assert renamed.name == "Direct"
    await update_preset(preset.id, AgentTeamPresetUpdate(backlog_milestone="v4.2"), None, db)
    (event,) = await _events(db, preset)
    assert (event.actor_kind, event.via, event.actor_session_id) == ("operator", None, None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_invalid_session_does_not_remove_the_operator_requirement(client, db, preset):
    async with anonymous(app) as nobody:
        response = await nobody.patch(f"{PATH}/{preset.id}", json={"backlog_milestone": "v4.2"}, headers={
            "X-Synth-City-Operator-Token": "wrong", "X-Synth-City-Session-Token": SESSION_TOKEN})
    assert response.status_code == 401 and response.json()["detail"] == "operator_token_invalid"
    assert await _events(db, preset) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_campaign_change_records_one_event_only_when_a_field_changes(client, db, preset):
    await _campaign(client, preset, "v4.2")
    await _campaign(client, preset, "v4.2")
    assert len(await _events(db, preset)) == 1
    await client.patch(f"{PATH}/{preset.id}", json={"planned_decisions": [{"text": "Ship slice 1", "state": "now"}]})
    events = await _events(db, preset)
    assert len(events) == 2 and events[1].after_values["planned_decisions_count"] == 1
    assert "Ship slice 1" not in json.dumps(events[1].after_values)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_turning_off_autonomy_and_updating_parent_link_requires_a_direct_path(client, db, preset, tmp_path):
    await _agent_session(db, tmp_path, preset)
    link = "https://github.com/fixture/repo/issues/42"
    payload = {"autonomy_enabled": False, "parent_issue_url": link}
    refused = await client.patch(f"{PATH}/{preset.id}", json=payload,
                                 headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, MAIL_REFUSAL)
    await db.refresh(preset)
    assert preset.parent_issue_url is None

    response = await client.patch(f"{PATH}/{preset.id}", json=payload)
    assert response.status_code == 200
    assert response.json()["parent_issue_url"] == link
    refusal, applied = await _events(db, preset)
    assert (refusal.action_outcome, refusal.via) == ("rejected", "mail_tool")
    assert applied.after_values == {"autonomy_enabled": False} and applied.via == "api"

@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"backlog_milestone": None}, {"planned_decisions": None},
                                      {"autonomy_enabled": True, "name": "Must not be saved"}])
async def test_mixed_preset_patch_refuses_director_fields_before_any_change(client, db, preset, tmp_path, payload):
    await _agent_session(db, tmp_path, preset)
    response = await client.patch(f"{PATH}/{preset.id}", json=payload,
                                  headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert response.status_code == 403 and response.json()["detail"]["code"] == MAIL_REFUSAL
    await db.refresh(preset)
    assert preset.name == "Audit via" and not preset.autonomy_enabled


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_preset_patch_requires_operator_when_attribution_is_unavailable(client, db, preset, monkeypatch):
    from app.api.v1.deps import operator_write_context

    async def unavailable_context():
        return None

    monkeypatch.setitem(app.dependency_overrides, operator_write_context, unavailable_context)
    async with anonymous(app) as nobody:
        response = await _campaign(nobody, preset)
    assert response.status_code == 401
    assert response.json()["detail"] == "signin_required"
    await db.refresh(preset)
    assert preset.backlog_milestone is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_oversized_preset_id_still_gets_an_audited_mail_refusal(client, db, preset, tmp_path):
    session = await _agent_session(db, tmp_path, preset)
    async with anonymous(app) as nobody:
        response = await nobody.patch(f"{PATH}/{2**63}", json={"backlog_milestone": "v4.4"}, headers=_mail_headers())
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == MAIL_REFUSAL
    event = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.sanitized_reason == MAIL_REFUSAL,
    ))).one()
    assert event.team_preset_id is None
    assert (event.via, event.actor_kind, event.actor_session_id) == ("mail_tool", "member", session.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_director_routes_reject_a_current_mail_session(tmp_path_factory, monkeypatch):
    cases = [
        ("POST", "/presets", {"name": "Director fixture"}),
        ("POST", "/presets/from-agent-mail", {"name": "Mail import fixture", "member_ids": [999]}),
        ("POST", "/presets/from-agent-bridge", {"name": "Bridge import fixture"}),
        ("POST", "/presets/999/duplicate", {"name": "Copy fixture"}),
        ("DELETE", "/presets/999", None),
        ("PUT", "/presets/999/leader", {"leader_slot_id": 1, "reason": "Fixture",
                                        "expected_updated_at": "2026-01-01T00:00:00Z"}),
        ("POST", "/presets/999/slots", {"display_name": "Fixture", "provider": "codex-cli", "repo_path": "/fixture"}),
        ("PATCH", "/slots/999", {"launch_options": {"model": "fixture-model"}}),
        ("DELETE", "/slots/999", None),
        ("POST", "/presets/999/slots/reorder", {"slot_ids": [1]}),
        ("POST", "/presets/999/github-scopes", {"repo_owner": "fixture", "repo_name": "repo", "repo_path": "/fixture"}),
        ("PATCH", "/github-scopes/999", {"max_auto_merges_per_day": 2, "merge_policy": "auto"}),
        ("PATCH", "/github-scopes/999/continuation-policy", {"continuation_enabled": True,
            "max_continuation_revisions": 1, "max_continuation_failed_heads": 1, "max_failed_heads_per_revision": 1,
            "max_scope_paths": 1, "max_scope_commands": 1}),
        ("PATCH", "/github-scopes/999/delivery-policy", {"expected_revision": 1, "policy": {}, "reason": "Fixture"}),
        ("PATCH", "/github-work-items/999/delivery-policy", {"expected_dispatch_nonce": "fixture",
            "expected_scope_revision": 0, "target_policy_revision": 1, "reason": "Fixture"}),
        ("PUT", "/presets/999/supervisor", {"actor_id": None}),
    ]
    for (method, path, body), operator_key in product(cases, (None, OPERATOR_KEY)):
        tmp_path = tmp_path_factory.mktemp("case")
        async with _audit_case(monkeypatch) as (db, preset, client):
            session = await _agent_session(db, tmp_path, preset)
            path = "/api/v1/agent-teams" + path
            async with anonymous(app) as nobody:  # with the key, or with no other credential
                refused = await nobody.request(method, path, json=body, headers=_mail_headers(operator_key))
            assert refused.status_code == 403 and refused.json()["detail"]["code"] == MAIL_REFUSAL
            audit_event = (await db.scalars(select(FactoryAuditEvent).where(
                FactoryAuditEvent.sanitized_reason == MAIL_REFUSAL))).one()
            assert (audit_event.via, audit_event.actor_session_id, audit_event.action_outcome) == ("mail_tool", session.id, "rejected")
            assert audit_event.actor_kind == ("operator" if operator_key else "member")
            # The synthetic target can be absent. A request without Mail reaches the route's normal result.
            # Any signed-in user may create or copy a team. The other targets do not exist, so they have no Director.
            open_to_members = path.endswith(("/presets", "/from-agent-mail", "/from-agent-bridge", "/duplicate"))
            async with (member if open_to_members else admin)(app, db) as sender:
                direct = await sender.request(method, path, json=body)
            assert direct.status_code in {200, 204, 400, 404}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [({}, 400), ({"confirm": "wrong"}, 400),
                                           ({"confirm": 42}, 400), ({"confirm": "fixture-setting"}, 200)])
async def test_typed_director_confirmation_uses_the_top_level_action_name(db, monkeypatch, body, expected):
    from app.api.v1.deps import require_director_action

    # Below the gate: the dependency alone, on an app of its own.
    fixture = FastAPI()

    async def fixture_db():
        yield db

    fixture.dependency_overrides[get_db] = fixture_db

    @fixture.post("/confirmation", dependencies=[Depends(require_director_action(confirm="fixture-setting"))])
    async def confirmation(payload: dict):
        return {"confirmed": payload["confirm"]}

    async with admin(fixture, db) as caller:
        response = await caller.post("/confirmation", json=body)
    assert response.status_code == expected
    assert response.json() == ({"confirmed": "fixture-setting"} if expected == 200 else
                               {"detail": {"code": "director_confirmation_required", "confirm": "fixture-setting"}})


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_no_key_token_or_hash_appears_in_any_audit_row(client, db, preset, tmp_path):
    await _agent_session(db, tmp_path, preset)
    async with emergency_key(app) as keyed:  # the key must not reach a row either
        await _campaign(keyed, preset, "v4.2", **{"X-Synth-City-Session-Token": SESSION_TOKEN})
        await _campaign(keyed, preset, "v4.3", **{"X-Synth-City-Session-Token": "bad-" + SESSION_TOKEN})
    rows = (await db.execute(text("SELECT * FROM factory_audit_events"))).all()
    dump = json.dumps([[str(value) for value in row] for row in rows])
    for secret in (EMERGENCY_KEY, SESSION_TOKEN, "bad-" + SESSION_TOKEN, agent_mail_service.hash_capability_token(SESSION_TOKEN)):
        assert secret not in dump


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_response_does_not_gain_the_new_field(client, db, preset):
    body = (await _campaign(client, preset)).json()
    assert "via" not in body
    from app.models import schemas
    assert not any("via" in getattr(model, "model_fields", {}) for model in vars(schemas).values()
                   if isinstance(model, type) and model.__name__.startswith("FactoryAudit"))


# --- storage ----------------------------------------------------------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_old_database_without_the_column_is_migrated(tmp_path):
    from app.database import _run_sqlite_compat_migrations, _sqlite_columns
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE factory_audit_events DROP COLUMN via"))
    async with engine.begin() as conn:
        await _run_sqlite_compat_migrations(conn)
    async with engine.begin() as conn:
        columns = await _sqlite_columns(conn, "factory_audit_events")
    await engine.dispose()
    assert "via" in columns
