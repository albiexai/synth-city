"""Leader timeout clocks and initial approval history use disposable data."""
import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from app.api.v1 import agent_mail
from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubApprovalRequest, GithubAttemptScopeRevision,
    GithubOwnerObservationPause, GithubWorkItem, GithubWorkspace, MailAgentSession, MailMessage, TeamGithubScope,
    MailExternalActor,
)
from app.models.schemas import MailApprovalRequestCreate, MailDecisionRequest
from app.services.agent_mail_service import agent_mail_service
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_dispatch_service import GithubDispatchService, github_dispatch_service
from app.utils import peer_process
from tests.agent_mail.test_api import _dispatch_approval_fixture
from tests.agent_teams.test_github_verification_service import _database


START = datetime(2026, 10, 12, 12, 0, 0, 123456)


class Clock(datetime):
    value = START

    @classmethod
    def utcnow(cls):
        return cls.value


@pytest_asyncio.fixture
async def timed_attempt(db, monkeypatch, tmp_path):
    return await _make_timed_attempt(db, monkeypatch, tmp_path)


async def _make_timed_attempt(db, monkeypatch, tmp_path):
    monkeypatch.setattr(Clock, "value", START)
    monkeypatch.setattr(importlib.import_module("app.services.github_dispatch_service"), "datetime", Clock)
    monkeypatch.setattr(importlib.import_module("app.services.github_approval_service"), "datetime", Clock)
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(settings, "github_leader_ack_timeout_seconds", 300)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 120)
    monkeypatch.setattr(settings, "github_owner_idle_timeout_seconds", 1800)
    monkeypatch.setattr(settings, "github_owner_registration_grace_seconds", 120)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_args: True)
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", AsyncMock())
    monkeypatch.setattr(importlib.import_module("app.services.native_owner_contact"), "renew_native_owner_contact", AsyncMock())
    item, members, _tokens = await _dispatch_approval_fixture(db)
    scope = await db.get(TeamGithubScope, item.scope_id)
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    preset.autonomy_enabled = True
    scope.enabled = True
    slots = list((await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == scope.preset_id).order_by(AgentTeamSlot.position))).all())
    item.created_at = item.updated_at = item.dispatched_at = START
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path), leased_item_id=item.id,
                                lease_token="timeout-fixture", leased_at=START, lease_last_owner_contact_at=START)
    db.add(workspace)
    await db.commit()
    return SimpleNamespace(item=item, scope=scope, slots=slots, leader=members[0], owner=members[1], workspace=workspace)


async def request_plan(db, attempt, minutes=6):
    Clock.value = START + timedelta(minutes=minutes)
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == attempt.owner.id))
    response = await agent_mail.request_work_item_approval(
        MailApprovalRequestCreate(work_item_id=attempt.item.id, dispatch_nonce=attempt.item.dispatch_nonce, summary="Bounded timeout fixture"),
        session, db)
    approval = await db.get(GithubApprovalRequest, response.id)
    approval.created_at = Clock.value
    await db.commit()
    return approval


async def monitor(db, attempt, minutes, service=github_dispatch_service):
    Clock.value = START + timedelta(minutes=minutes)
    await service.monitor_dispatched(db, attempt.scope, attempt.slots,
        wake_state_by_slot={slot.id: "wakeable" for slot in attempt.slots})
    await db.refresh(attempt.item)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((('eligible', None),), id="immediate_handoff"),
    pytest.param((('busy', None),), id="queued_handoff"),
    pytest.param((('audit_failure', None),), id="audit_rollback"),
    pytest.param((('low', 'handoff_target_below_difficulty'),), id="target_difficulty"),
    pytest.param((('owner', 'not_designated_leader'),), id="leader_authority"),
    pytest.param((('approved', 'reroute_requires_rejection'),), id="reject_before_reroute"),
    pytest.param((
        ('changed_nonce', 'stale_approval_context'),
        ('wrong_status', 'stale_approval_context'),
        ('pr', 'stale_approval_context'),
        ('acked', 'stale_approval_context'),
        ('retry', 'stale_approval_context'),
        ('revision', 'stale_approval_context'),
    ), id="stale_context"),
    pytest.param((('hold_before', 'hold'), ('hold_after', 'hold')), id="hold_fence"),
    # A fact that only the write fence guards changes after the fence is read and before the write.
    pytest.param((('fence_paused', 'stale_approval_context'),), id="write_fence_owner_paused"),
    pytest.param((('fence_waiting', 'stale_approval_context'),), id="write_fence_owner_waiting"),
    pytest.param((('fence_launch', 'stale_approval_context'),), id="write_fence_launch_changed"),
    pytest.param((('fence_session', 'stale_approval_context'),), id="write_fence_session_closed"),
    pytest.param((
        ('same_slot', 'invalid_handoff_target'),
        ('other_team', 'invalid_handoff_target'),
        ('disabled', 'invalid_handoff_target'),
        ('leader', 'invalid_handoff_target'),
        ('coordinator', 'invalid_handoff_target'),
    ), id="ineligible_handoff_target"),
    pytest.param((('no_lease', 'lease_not_current'),), id="missing_lease"),
    pytest.param((('last_round', 'approval_rounds_exhausted'),), id="approval_rounds_exhausted"),
    pytest.param((
        ('paused', 'dispatch_paused'),
        ('disabled_scope', 'dispatch_paused'),
    ), id="dispatch_paused"),
])
async def test_plan_decision_reroutes_with_atomic_authority(tmp_path_factory, rows):
    for scenario, detail in rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_plan_decision_reroutes_with_atomic_authority(db, timed_attempt, monkeypatch, scenario, detail)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {scenario=}, {detail=}")
            raise


async def _check_plan_decision_reroutes_with_atomic_authority(db, timed_attempt, monkeypatch, scenario, detail):
    from fastapi import HTTPException
    from app.services import factory_audit_service, github_coordination_service
    from app.services.github_workspace_service import github_workspace_service

    attempt = timed_attempt
    item_id, owner_id = attempt.item.id, attempt.owner.team_slot_id
    attempt.item.issue_difficulty = "medium"
    attempt.workspace.kind = "primary"
    target = AgentTeamSlot(
        preset_id=attempt.scope.preset_id, position=2, display_name="Target", provider="codex-cli",
        repo_id="approval", repo_path="/tmp/approval", repo_name="approval", launch_mode="plain",
        enabled=scenario != "disabled", capability_tier="low" if scenario == "low" else "medium",
        role=" Coordinator " if scenario == "coordinator" else None,
    )
    if scenario == "other_team":
        preset = AgentTeamPreset(name="Other team", description="", created_by="test")
        db.add(preset)
        await db.flush()
        target.preset_id = preset.id
    db.add(target)
    await db.flush()
    target_id = {"same_slot": owner_id, "leader": attempt.leader.team_slot_id}.get(scenario, target.id)
    if scenario == "busy":
        blocker = GithubWorkItem(scope_id=attempt.scope.id, issue_number=92, issue_title="Busy",
            issue_url="u", github_updated_at=START, dispatch_status="dispatched", owner_slot_id=target_id)
        db.add(blocker)
    await db.commit()
    approval = await request_plan(db, attempt)
    request_id, root_id = approval.id, approval.request_message_id
    overrides = {
        "wrong_status": ("dispatch_status", "verifying"), "pr": ("pr_number", 85),
        "acked": ("ack_received_at", START), "retry": ("retry_requested_at", START),
        "revision": ("active_scope_revision", 1),
    }
    if scenario in overrides:
        field, value = overrides[scenario]
        setattr(attempt.item, field, value)
    if scenario == "no_lease":
        attempt.workspace.leased_item_id = None
    elif scenario == "last_round":
        attempt.scope.max_approval_rounds = 1
    elif scenario == "paused":
        preset = await db.get(AgentTeamPreset, attempt.scope.preset_id)
        preset.dispatch_paused = True
    elif scenario == "disabled_scope":
        attempt.scope.enabled = False
    await db.commit()
    lease_binding = attempt.workspace.leased_item_id, attempt.workspace.lease_token, attempt.workspace.leased_owner_pid
    caller = attempt.owner if scenario == "owner" else attempt.leader
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == caller.id))
    decision = MailDecisionRequest(work_item_id=item_id, dispatch_nonce=attempt.item.dispatch_nonce,
        approval_request_id=request_id, decision="approved" if scenario == "approved" else "rejected",
        reason="Choose a different builder",
        reassign_to_slot_id=target_id)

    if scenario in {"hold_before", "hold_after"}:
        hold = "hold" if scenario == "hold_before" else None
        stage = github_dispatch_service.stage_plan_reroute

        async def stage_then_change_hold(*args, **kwargs):
            nonlocal hold
            notice = await stage(*args, **kwargs)
            hold = "hold" if scenario == "hold_after" else None
            return notice

        monkeypatch.setattr(github_coordination_service, "hold_code", lambda: hold)
        monkeypatch.setattr(github_dispatch_service, "stage_plan_reroute", stage_then_change_hold)
    if scenario.startswith("fence_"):
        read_fence = github_approval_service._fenced_initial_decision_conditions

        async def change_after_fence_read(*args):
            conditions = await read_fence(*args)
            if scenario in {"fence_paused", "fence_waiting"}:
                db.add(GithubOwnerObservationPause(work_item_id=item_id, wait_key="fixture-wait",
                    authority_sha256="fixture-authority", deadline=datetime.utcnow(),
                    status=scenario.removeprefix("fence_")))
            elif scenario == "fence_launch":
                await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                    .values(launch_id=987).execution_options(synchronize_session=False))
            else:
                session.closed_at = datetime.utcnow()
            await db.commit()
            return conditions

        monkeypatch.setattr(github_approval_service, "_fenced_initial_decision_conditions", change_after_fence_read)
    if scenario == "changed_nonce":
        dispatch_module = importlib.import_module("app.services.github_dispatch_service")
        lock = dispatch_module._lock_dispatch_team

        async def lock_then_replace_nonce(db_, preset_id):
            await lock(db_, preset_id)
            await db_.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                .values(dispatch_nonce="replacement").execution_options(synchronize_session=False))

        monkeypatch.setattr(dispatch_module, "_lock_dispatch_team", lock_then_replace_nonce)
    if scenario == "audit_failure":
        record = factory_audit_service.record_event

        async def fail_handoff(*args, **kwargs):
            if kwargs["event_kind"] == "handoff_reassignment":
                raise RuntimeError("synthetic audit failure")
            return await record(*args, **kwargs)

        monkeypatch.setattr(factory_audit_service, "record_event", fail_handoff)
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            await agent_mail.decide_work_item(decision, session, db)
    elif detail:
        with pytest.raises(HTTPException) as refused:
            await agent_mail.decide_work_item(decision, session, db)
        assert refused.value.detail == detail
    else:
        apply_decision = AsyncMock(wraps=github_dispatch_service.apply_approval_decision)
        monkeypatch.setattr(github_dispatch_service, "apply_approval_decision", apply_decision)
        answer = await agent_mail.decide_work_item(decision, session, db)
        assert answer.decision == "rejected" and answer.payload["reassign_to_slot_id"] == target_id
        apply_decision.assert_not_awaited()

    await db.refresh(attempt.item)
    await db.refresh(attempt.workspace)
    await db.refresh(approval)
    root = await db.get(MailMessage, root_id, populate_existing=True)
    reroute = await db.scalar(select(FactoryAuditEvent).where(
        FactoryAuditEvent.request_id == request_id, FactoryAuditEvent.event_kind == "handoff_reassignment"))
    assert (attempt.workspace.leased_item_id, attempt.workspace.lease_token,
            attempt.workspace.leased_owner_pid) == lease_binding
    assert attempt.item.owner_slot_id == owner_id
    if scenario not in {"eligible", "busy"}:
        assert approval.status == root.request_status == "pending"
        assert approval.decision_message_id is None and reroute is None
        assert attempt.item.handoff_state is None and attempt.item.approval_round_count == 1
        assert await db.scalar(select(FactoryAuditEvent.id).where(
            FactoryAuditEvent.request_id == request_id, FactoryAuditEvent.event_kind == "approval_decision",
            FactoryAuditEvent.action_outcome == "applied")) is None
        return

    assert approval.decision_message_id == answer.id
    assert attempt.item.approval_round_count == 2 and attempt.item.ack_received_at is None
    assert reroute.actor_member_id == attempt.leader.id
    assert attempt.item.handoff_target_slot_id == target_id
    escalated = AsyncMock()
    monkeypatch.setattr(github_dispatch_service, "escalate", escalated)
    await github_dispatch_service.monitor_dispatched(db, attempt.scope, attempt.slots,
        wake_state_by_slot={attempt.leader.team_slot_id: "wakeable", owner_id: "offline"})
    escalated.assert_not_awaited()
    with pytest.raises(HTTPException) as refused:
        await request_plan(db, attempt)
    assert refused.value.detail == "approval_handoff_pending"
    await db.refresh(attempt.item)
    await db.refresh(target)
    if scenario == "busy":
        assert attempt.item.handoff_state == "queued"
        blocker.dispatch_status = "completed"
        await db.commit()
        await db.refresh(attempt.scope)
        await github_dispatch_service._advance_queued_handoffs(db, attempt.scope, require_autonomy=True)
    assert attempt.item.handoff_state == "pending"
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock())
    await github_dispatch_service.accept_handoff(db, attempt.item, target_id,
        accepting_pane_pid=202, accepting_pane_proc_start="2002")
    target_member = await agent_mail_service.get_or_create_slot_member(db, target)
    new_plan, created = await github_approval_service.create_initial_request(
        db, attempt.item, authenticated_owner_member_id=target_member.id, summary="New owner's plan")
    assert created and new_plan.approval_round == 2
    assert attempt.item.owner_slot_id == target_id and attempt.workspace.leased_owner_pid == 202


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_existing_handoff_refuses_ineligible_roles_on_offer_and_acceptance(tmp_path_factory):
    role_rows = ('leader', 'coordinator')
    for role in role_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_existing_handoff_refuses_ineligible_roles_on_offer_and_acceptance(db, timed_attempt, monkeypatch, role)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {role=}")
            raise


async def _check_existing_handoff_refuses_ineligible_roles_on_offer_and_acceptance(db, timed_attempt, monkeypatch, role):
    from app.services.github_dispatch_service import ResumeAttemptError
    from app.services.github_workspace_service import github_workspace_service

    attempt = timed_attempt
    item, scope = attempt.item, attempt.scope
    owner_id, target_id = item.owner_slot_id, attempt.leader.team_slot_id
    if role == "coordinator":
        target = AgentTeamSlot(preset_id=scope.preset_id, position=2, display_name="Coordinator",
            provider="codex-cli", repo_id="approval", repo_path="/tmp/approval", repo_name="approval",
            launch_mode="plain", enabled=True, role="Coordinator")
        db.add(target)
        await db.flush()
        target_id = target.id
    await db.commit()
    with pytest.raises(ResumeAttemptError) as refused:
        await github_dispatch_service.initiate_handoff(db, item, scope,
            initiating_slot_id=owner_id, target_slot_id=target_id)
    assert refused.value.block_code == "invalid_handoff_target"
    assert item.handoff_state is None and item.owner_slot_id == owner_id

    # A pending offer can predate a role change.
    item.handoff_state, item.handoff_target_slot_id = "pending", target_id
    attempt.workspace.kind = "primary"
    await db.commit()
    revoke = AsyncMock()
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    with pytest.raises(ValueError, match="handoff state changed before acceptance"):
        await github_dispatch_service.accept_handoff(db, item, target_id,
            accepting_pane_pid=202, accepting_pane_proc_start="2002")
    revoke.assert_not_awaited()
    await db.refresh(item)
    assert item.handoff_state == "pending" and item.owner_slot_id == owner_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_busy_leader_soft_wait_survives_restart_and_approves_at_minute_twelve(db, timed_attempt, monkeypatch):
    from app.services.agent_team_supervisor_service import supervisor_inbox
    attempt = timed_attempt
    actor = MailExternalActor(actor_key="ack-supervisor", display_name="Supervisor", kind="supervisor", token_hash="synthetic")
    db.add(actor)
    await db.flush()
    preset = await db.get(AgentTeamPreset, attempt.scope.preset_id)
    preset.supervisor_actor_id = actor.id
    await db.commit()
    approval = await request_plan(db, attempt, minutes=0)
    before = (attempt.item.dispatch_nonce, attempt.item.approval_round_count,
              attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    active = AsyncMock(return_value=True)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", active, raising=False)
    await monitor(db, attempt, minutes=5)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "dispatched"
    notices = await supervisor_inbox(db, actor)
    assert len(notices) == 1
    assert notices[0].payload["notice"] == "leader_ack_wait"
    assert notices[0].payload["approval_request_id"] == approval.id
    assert notices[0].sender_member_id is None
    assert approval.leader_activity_extended_at == START + timedelta(minutes=5)
    # Persisted authority-neutral wait evidence, not process-local state.
    db.expire(approval)
    await db.refresh(approval)
    active.return_value = False
    # A new service instance has no process-local reminder/extension state.
    restarted = GithubDispatchService()
    monkeypatch.setattr(restarted, "_leader_is_active", active)
    await monitor(db, attempt, minutes=12, service=restarted)
    assert len(await supervisor_inbox(db, actor)) == 1
    reminders = (await db.scalars(select(MailMessage).where(
        MailMessage.subject == f"Ack needed: issue #{attempt.item.issue_number}"))).all()
    assert len(reminders) == 1
    await db.refresh(approval)
    await db.refresh(attempt.workspace)
    assert approval.status == "pending"
    assert before == (attempt.item.dispatch_nonce, attempt.item.approval_round_count,
                      attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    decided, changed = await github_approval_service.decide(db, attempt.item,
        authenticated_leader_member_id=attempt.leader.id, decision="approved",
        reason="Busy Leader now reviewed the plan", request_id=approval.id)
    assert changed and decided.status == "approved"
    assert attempt.item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_busy_leader_wait_has_a_finite_maximum(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=True), raising=False)
    await monitor(db, attempt, minutes=5)
    await monitor(db, attempt, minutes=12)
    assert attempt.item.dispatch_status == "dispatched"
    await monitor(db, attempt, minutes=31)
    await db.refresh(approval)
    assert attempt.item.escalation_reason == "leader_ack_timeout"
    assert approval.status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inactive_leader_soft_notice_preserves_lease_until_grace_expires(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=False), raising=False)
    before = (attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    await monitor(db, attempt, minutes=5)
    await db.refresh(approval)
    assert approval.leader_ack_reminded_at == START + timedelta(minutes=5)
    assert approval.leader_activity_extended_at is None
    assert approval.status == "pending"
    await db.refresh(attempt.workspace)
    assert before == (attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    await monitor(db, attempt, minutes=31)
    await db.refresh(approval)
    assert attempt.item.escalation_reason == "leader_ack_timeout"
    assert approval.status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_team_ack_override_controls_initial_and_maximum_waits(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    preset = await db.get(AgentTeamPreset, attempt.scope.preset_id)
    preset.leader_ack_timeout_seconds = 600
    preset.leader_ack_max_wait_seconds = 2400
    await db.commit()
    approval = await request_plan(db, attempt, minutes=0)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=True), raising=False)
    await monitor(db, attempt, minutes=6)
    assert attempt.item.last_nudge_at is None
    await monitor(db, attempt, minutes=10)
    assert attempt.item.last_nudge_at == START + timedelta(minutes=10)
    await monitor(db, attempt, minutes=35)
    assert attempt.item.dispatch_status == "dispatched"
    await monitor(db, attempt, minutes=41)
    await db.refresh(approval)
    assert attempt.item.escalation_reason == "leader_ack_timeout" and approval.status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_soft_wait_refuses_changes_during_activity_read(tmp_path_factory):
    drift_rows = (
        'nonce',
        'round',
        'lease',
        'supervisor',
        'autonomy',
        'scope',
        'approval',
        'hold',
        'leader_disabled',
        'leader_session',
    )
    for drift in drift_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_soft_wait_refuses_changes_during_activity_read(db, timed_attempt, monkeypatch, drift)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {drift=}")
            raise


async def _check_soft_wait_refuses_changes_during_activity_read(db, timed_attempt, monkeypatch, drift):
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    preset = await db.get(AgentTeamPreset, attempt.scope.preset_id)
    holding = False
    monkeypatch.setattr("app.services.github_coordination_service.hold_code", lambda: "hold" if holding else None)

    async def changed(*_args, **_kwargs):
        nonlocal holding
        if drift == "nonce":
            attempt.item.dispatch_nonce = "different-attempt"
        elif drift == "round":
            attempt.item.approval_round_count += 1
        elif drift == "lease":
            attempt.workspace.lease_token = "replaced-fixture"
        elif drift == "supervisor":
            actor = MailExternalActor(actor_key="rebound", display_name="New Supervisor", kind="supervisor", token_hash="synthetic")
            db.add(actor)
            await db.flush()
            preset.supervisor_actor_id = actor.id
        elif drift == "autonomy":
            preset.autonomy_enabled = not preset.autonomy_enabled
        elif drift == "scope":
            attempt.scope.enabled = not attempt.scope.enabled
        elif drift == "leader_disabled":
            attempt.slots[0].enabled = False
        elif drift == "leader_session":
            attempt.slots[0].launch_options = {"session_id": "changed-session"}
        elif drift == "approval":
            await github_approval_service.decide(db, attempt.item,
                authenticated_leader_member_id=attempt.leader.id, decision="approved",
                reason="Decision during observation", request_id=approval.id)
        elif drift == "hold":
            holding = True
        await db.commit()
        return True

    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", changed)
    await monitor(db, attempt, minutes=5)
    await db.refresh(approval)
    assert approval.leader_ack_reminded_at is None
    assert approval.leader_activity_extended_at is None
    assert attempt.item.dispatch_status == "dispatched"
    assert not (await db.scalars(select(MailMessage).where(
        MailMessage.subject.in_(["Leader approval waiting", f"Ack needed: issue #{attempt.item.issue_number}"])))).all()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_soft_wait_notice_and_claim_roll_back_together(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=True))
    original = db.commit
    monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("synthetic commit failure")))
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        await monitor(db, attempt, minutes=5)
    await db.rollback()
    monkeypatch.setattr(db, "commit", original)
    await db.refresh(approval)
    await db.refresh(attempt.item)
    assert approval.leader_ack_reminded_at is None and approval.leader_activity_extended_at is None
    assert attempt.item.last_nudge_at is None
    assert not (await db.scalars(select(MailMessage).where(
        MailMessage.subject == f"Ack needed: issue #{attempt.item.issue_number}"))).all()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ack_monitor_has_no_effect_when_paused_before_snapshot(tmp_path_factory):
    pause_rows = ('team', 'scope')
    minutes_rows = (5, 31)
    for pause in pause_rows:
        for minutes in minutes_rows:
            try:
                tmp_path = tmp_path_factory.mktemp("case")
                with pytest.MonkeyPatch.context() as monkeypatch:
                    async with _database() as db:
                        timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                        await _check_ack_monitor_has_no_effect_when_paused_before_snapshot(db, timed_attempt, monkeypatch, pause, minutes)
            except (Exception, pytest.fail.Exception) as error:
                error.add_note(f"Case parameters {pause=}, {minutes=}")
                raise


async def _check_ack_monitor_has_no_effect_when_paused_before_snapshot(db, timed_attempt, monkeypatch, pause, minutes):
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    preset = await db.get(AgentTeamPreset, attempt.scope.preset_id)
    assert preset.autonomy_enabled and attempt.scope.enabled
    if pause == "team":
        preset.autonomy_enabled = False
    else:
        attempt.scope.enabled = False
    await db.commit()
    active = AsyncMock(return_value=True)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", active)
    before = (attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    await monitor(db, attempt, minutes=minutes)
    await db.refresh(approval)
    await db.refresh(attempt.workspace)
    assert approval.status == "pending"
    assert approval.leader_ack_reminded_at is None
    assert approval.leader_activity_extended_at is None
    assert attempt.item.dispatch_status == "dispatched" and attempt.item.escalation_reason is None
    assert attempt.item.last_nudge_at is None
    assert before == (attempt.workspace.lease_token, attempt.workspace.leased_item_id)
    assert not (await db.scalars(select(MailMessage).where(
        MailMessage.subject.in_(["Leader approval waiting", f"Ack needed: issue #{attempt.item.issue_number}"])))).all()
    active.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ack_monitor_write_fence_refuses_pause_after_refresh(tmp_path_factory):
    pause_rows = ('team', 'scope')
    for pause in pause_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_ack_monitor_write_fence_refuses_pause_after_refresh(db, timed_attempt, monkeypatch, pause)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {pause=}")
            raise


async def _check_ack_monitor_write_fence_refuses_pause_after_refresh(db, timed_attempt, monkeypatch, pause):
    from sqlalchemy.sql.dml import Update
    attempt = timed_attempt
    approval = await request_plan(db, attempt, minutes=0)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=True))
    original = db.execute
    paused = False

    async def pause_before_write(statement, *args, **kwargs):
        nonlocal paused
        if not paused and isinstance(statement, Update) and statement.table.name == "github_work_items":
            paused = True
            model, key, values = ((AgentTeamPreset, attempt.scope.preset_id, {"autonomy_enabled": False})
                                  if pause == "team" else (TeamGithubScope, attempt.scope.id, {"enabled": False}))
            await original(update(model).where(model.id == key).values(**values).execution_options(synchronize_session=False))
        return await original(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", pause_before_write)
    await monitor(db, attempt, minutes=5)
    await db.refresh(approval)
    assert paused
    assert approval.leader_ack_reminded_at is None and approval.leader_activity_extended_at is None
    assert approval.status == "pending" and attempt.item.last_nudge_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_plan_after_six_minutes_leaves_four_minutes_for_leader(db, timed_attempt):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=5)
    await db.commit()
    await monitor(db, attempt, minutes=10)
    assert attempt.item.dispatch_status == "dispatched"
    assert attempt.item.escalation_reason is None
    decided, changed = await github_approval_service.decide(db, attempt.item,
        authenticated_leader_member_id=attempt.leader.id, decision="approved", reason="Within the plan clock", request_id=approval.id)
    assert changed and decided.status == "approved"
    assert decided.decided_at == START + timedelta(minutes=10)
    assert attempt.item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_no_plan_after_ten_minutes_does_not_time_out_leader(db, timed_attempt):
    attempt = timed_attempt
    attempt.item.last_nudge_at = START + timedelta(minutes=7)
    await db.commit()
    await monitor(db, attempt, minutes=10)
    assert attempt.item.dispatch_status == "dispatched"
    assert attempt.item.escalation_reason is None
    assert await github_approval_service.current_pending(db, attempt.item.id) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_real_leader_timeout_supersedes_initial_request_and_allows_retry(db, timed_attempt):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "escalated"
    assert attempt.item.escalation_reason == "leader_ack_timeout"
    assert approval.status == "superseded"
    assert approval.superseded_at == START + timedelta(minutes=14)
    root = await db.get(MailMessage, approval.request_message_id)
    assert root.request_status == "superseded"
    assert await github_approval_service.current_pending(db, attempt.item.id) is None
    assert github_dispatch_service.retry_eligibility(attempt.item, pending_approval=False).allowed
    assert await github_dispatch_service.can_auto_retry_from_issue_update(db, attempt.item)
    await db.refresh(attempt.workspace)
    assert attempt.workspace.lease_token == "timeout-fixture"
    assert attempt.workspace.leased_item_id == attempt.item.id
    assert attempt.item.approval_round_count == 1
    assert attempt.item.retry_count == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_nudge_before_plan_does_not_consume_new_request_grace(db, timed_attempt):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=5)
    await db.commit()
    await monitor(db, attempt, minutes=12)
    assert attempt.item.dispatch_status == "dispatched"
    assert attempt.item.last_nudge_at == START + timedelta(minutes=12)
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "dispatched"
    assert approval.status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_timeout_keeps_unbound_requests_pending(tmp_path_factory):
    binding_rows = ('nonce', 'round', 'owner', 'leader', 'continuation', 'other_item')
    for binding in binding_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_timeout_keeps_unbound_requests_pending(db, timed_attempt, binding)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {binding=}")
            raise


async def _check_timeout_keeps_unbound_requests_pending(db, timed_attempt, binding):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    if binding == "nonce":
        approval.dispatch_nonce = "older-attempt"
    elif binding == "round":
        approval.approval_round = 0
    elif binding == "owner":
        approval.owner_member_id = attempt.leader.id
    elif binding == "leader":
        approval.leader_member_id = attempt.owner.id
    elif binding == "continuation":
        revision = GithubAttemptScopeRevision(
            work_item_id=attempt.item.id, dispatch_nonce=attempt.item.dispatch_nonce,
            revision=1, owner_slot_id=attempt.item.owner_slot_id,
            owner_member_id=attempt.owner.id, phase="diagnostic",
            execution_target="collect evidence", summary="bounded scope",
            allowed_paths=["backend/tests"], allowed_actions=["inspect"],
            allowed_commands=["pytest -q"], prohibited_actions=["merge"],
            tool_fallbacks={}, baseline_head_sha="a" * 40, baseline_tree_sha="b" * 40,
            originating_escalation_reason="owner_idle_timeout",
            expected_workspace_id=attempt.workspace.id, expected_lease_token_hash="fixture-hash",
            max_failed_heads=1, approval_request_id=approval.id,
        )
        db.add(revision)
        await db.flush()
        approval.request_kind = "continuation"
        approval.scope_revision_id = revision.id
    else:
        other = GithubWorkItem(scope_id=attempt.scope.id, issue_number=92,
            issue_title="Other item", issue_url="u", github_updated_at=START)
        db.add(other)
        await db.flush()
        approval.work_item_id = other.id
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    await monitor(db, attempt, minutes=14)
    assert attempt.item.dispatch_status == "dispatched"
    assert not await github_approval_service.supersede_initial_for_timeout(db, attempt.item, approval)
    await db.rollback()
    await db.refresh(approval)
    assert approval.status == "pending"
    assert approval.superseded_at is None
    root = await db.get(MailMessage, approval.request_message_id)
    assert root.request_status == "pending"
    if binding == "nonce":
        await db.refresh(attempt.item)
        await db.refresh(attempt.leader)
        with pytest.raises(GithubApprovalError, match="stale_nonce"):
            await github_approval_service.decide(db, attempt.item,
                authenticated_leader_member_id=attempt.leader.id,
                decision="approved", reason="Stale request", request_id=approval.id)
        await db.refresh(approval)
        assert approval.status == "pending"
    if binding == "continuation":
        await db.refresh(revision)
        assert revision.status == "proposed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_timeout_refuses_database_changes_after_request_read(tmp_path_factory):
    drift_rows = ('nonce', 'round', 'owner', 'ack', 'nudge', 'pr', 'scope', 'request_time')
    for drift in drift_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    timed_attempt = await _make_timed_attempt(db, monkeypatch, tmp_path)
                    await _check_timeout_refuses_database_changes_after_request_read(db, timed_attempt, monkeypatch, drift)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {drift=}")
            raise


async def _check_timeout_refuses_database_changes_after_request_read(db, timed_attempt, monkeypatch, drift):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    original = github_approval_service.supersede_initial_for_timeout

    async def change_before_guard(db_, item, request):
        if drift == "request_time":
            statement = update(GithubApprovalRequest).where(GithubApprovalRequest.id == request.id).values(created_at=START + timedelta(minutes=13))
        else:
            changes = {
                "nonce": {"dispatch_nonce": "new-attempt"},
                "round": {"approval_round_count": 2},
                "owner": {"owner_slot_id": attempt.leader.team_slot_id},
                "ack": {"ack_received_at": Clock.value},
                "nudge": {"last_nudge_at": Clock.value},
                "pr": {"pr_number": 200},
                "scope": {"active_scope_revision": 1},
            }
            statement = update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(**changes[drift])
        await db_.execute(statement.execution_options(synchronize_session=False))
        await db_.commit()
        return await original(db_, item, request)

    monkeypatch.setattr(github_approval_service, "supersede_initial_for_timeout", change_before_guard)
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "dispatched"
    assert attempt.item.escalation_reason is None
    assert approval.status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leader_decision_before_timeout_write_remains_approved(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    original = github_approval_service.supersede_initial_for_timeout

    async def decide_before_guard(db_, item, request):
        await github_approval_service.decide(db_, item,
            authenticated_leader_member_id=attempt.leader.id,
            decision="approved", reason="Decision won the race", request_id=request.id)
        return await original(db_, item, request)

    monkeypatch.setattr(github_approval_service, "supersede_initial_for_timeout", decide_before_guard)
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "dispatched"
    assert approval.status == "approved"
    assert approval.superseded_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_failed_timeout_commit_keeps_item_and_request_unchanged(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    broadcast = AsyncMock()
    monkeypatch.setattr(github_dispatch_service, "_send_escalation_broadcast", broadcast)
    monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("Commit failed")))
    with pytest.raises(RuntimeError, match="Commit failed"):
        await monitor(db, attempt, minutes=14)
    await db.rollback()
    await db.refresh(attempt.item)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "dispatched"
    assert attempt.item.escalation_reason is None
    assert approval.status == "pending"
    assert approval.superseded_at is None
    root = await db.get(MailMessage, approval.request_message_id)
    assert root.request_status == "pending"
    broadcast.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_notice_failure_keeps_timeout_and_supersession_committed(db, timed_attempt, monkeypatch):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    monkeypatch.setattr(github_dispatch_service, "_send_escalation_broadcast",
        AsyncMock(side_effect=RuntimeError("Mail failed")))
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "escalated"
    assert attempt.item.escalation_reason == "leader_ack_timeout"
    assert approval.status == "superseded"
    root = await db.get(MailMessage, approval.request_message_id)
    assert root.request_status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_timeout_accepts_legacy_whole_second_dispatch_timestamp(db, timed_attempt):
    attempt = timed_attempt
    approval = await request_plan(db, attempt)
    await db.execute(text("UPDATE github_work_items SET dispatched_at = :stamp WHERE id = :item_id"),
        {"stamp": "2026-10-12 12:00:00", "item_id": attempt.item.id})
    attempt.item.last_nudge_at = START + timedelta(minutes=11, seconds=1)
    await db.commit()
    await db.refresh(attempt.item)
    await monitor(db, attempt, minutes=14)
    await db.refresh(approval)
    assert attempt.item.dispatch_status == "escalated"
    assert approval.status == "superseded"
