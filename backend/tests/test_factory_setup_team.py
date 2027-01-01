"""Durable setup steps with an actual approving session and an isolated database."""
# ruff: noqa: F811  (db is a shared pytest fixture)

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.main import app
from app.models.database import AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, TeamGithubScope, TeamDirector
from app.models.schemas import AgentTeamPresetCreate, AgentTeamSlotCreate, AgentTeamSlotUpdate
from app.services import agent_team_supervisor_service as binding, factory_audit_service as audit, factory_supervisor
from app.services.agent_team_service import agent_team_service
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.factory_setup import team as service
from app.services.factory_setup.contracts import (
    CheckoutPlan, DirectoryIdentity, ExistingCheckout, FirstSupervisor, LabelPlan, PreflightFacts,
    SetupRequest, SupervisorWorktree,
)
from app.services.factory_setup.plan import build_plan, plan_hash
from app.services.principal import Principal
from app.services.user_sessions import USER_SESSION_HEADER, resolve_session_identity, revoke_session
from tests.agent_teams.test_github_verification_service import db as db
from tests.auth_clients import admin

STEPS = ("team", "leader", "scope")
LABELS = ["Albiex-Synth-City-Ready", "ALBIEX-SYNTH-CITY-DESIGN"]


@pytest_asyncio.fixture
async def scenario(db, monkeypatch):
    async with admin(app, db) as caller:
        resolved = await resolve_session_identity(db, caller.headers[USER_SESSION_HEADER], datetime.now(timezone.utc), touch=False)
        principal = Principal(resolved.user.id, "admin", "session", "api", session_id=resolved.session_id,
                              sign_in_method=resolved.method)
        await db.commit()
    checkout = Path.home() / "setup-repository"
    checkout.mkdir(exist_ok=True)
    facts = PreflightFacts(
        owner_user_id=principal.user_id, repo_owner="Example", repo_name="Project", repository_id=1234,
        checkout=CheckoutPlan(path=str(checkout), clone=False, existing=ExistingCheckout(
            fetch_origin="https://github.com/Example/Project.git", push_origin="git@github.com:Example/Project.git",
            folder=DirectoryIdentity(device=1, inode=2), git_folder=DirectoryIdentity(device=1, inode=3))),
        base_branch="main", base_commit="a" * 40,
        dispatch_label=LabelPlan(name=LABELS[0], create=False), design_label=LabelPlan(name=LABELS[1], create=False),
        supervisor=FirstSupervisor(actor_id=None, expected_binding_version=0, expected_team_context_key=None,
                                   permission_mode="ask", model=None, effort=None, session_id=None,
                                   worktree=SupervisorWorktree(path=str(checkout.parent / "supervisors" / "{actor_id}"),
                                                              branch="supervisor/{actor_id}", existing=False)),
        reused_records=(), computer_changes=(),
    )
    plan = build_plan(SetupRequest(repo_owner="Example", repo_name="Project", harness="codex-cli"), facts)
    client = AsyncMock()
    client.list_repo_labels.return_value = LABELS
    return plan, principal, client


async def accept_and_prepare(db, plan, principal):
    setup_id = str(uuid4())
    for step in ("accepted", "prepare"):
        await service.record_setup_event(db, plan, setup_id, step, principal)
        await db.commit()
    return setup_id


async def provenance(db, plan):
    return await service.lookup_provenance(db, owner_user_id=plan.owner_user_id, repository_id=plan.repository_id,
                                           team_name=plan.team_name, checkout_path=plan.checkout.path)


async def apply(db, scenario, setup_id, step):
    plan, principal, client = scenario
    return await service.apply_team_step(db, plan, setup_id, principal, step, client=client)


async def unrelated_team(db, plan, principal):
    return await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name=plan.team_name, slots=[AgentTeamSlotCreate(display_name=slot.display_name, role=slot.role,
                                                        provider=plan.harness, repo_path=plan.checkout.path)
                                     for slot in plan.roster]), principal=principal)


@pytest.mark.parametrize("stop_after", STEPS)
@pytest.mark.asyncio
async def test_resume_from_provenance_after_each_durable_step(db, scenario, stop_after):
    plan, principal, client = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    for step in STEPS[:STEPS.index(stop_after) + 1]:
        await apply(db, scenario, setup_id, step)
    previous = await provenance(db, plan)
    old_team = next(record for record in previous if record.step == "team")
    resumed = plan.model_copy(update={"reused_records": previous})
    next_id = await accept_and_prepare(db, resumed, principal)
    for step in STEPS:
        await apply(db, (resumed, principal, client), next_id, step)
    rows = await provenance(db, resumed)
    assert [record.step for record in rows if record.setup_id == next_id] == ["accepted", "prepare", *STEPS]
    assert all(record.plan_hash == plan_hash(resumed) for record in rows if record.setup_id == next_id)
    preset = (await db.scalars(select(AgentTeamPreset))).one()
    scope = (await db.scalars(select(TeamGithubScope))).one()
    assert preset.id == old_team.team_id
    assert await audit.current_context_key(db, "team", preset.id) == old_team.team_context_key
    slots = (await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all()
    assert [(slot.display_name, slot.role) for slot in slots] == [(slot.display_name, slot.role) for slot in plan.roster]
    assert preset.leader_slot_id == slots[0].id
    assert (await db.scalars(select(TeamDirector.user_id))).all() == [principal.user_id]
    assert not preset.autonomy_enabled and not scope.enabled
    assert scope.base_ref == "origin/main"
    for field, value in plan.scope.model_dump().items():
        assert getattr(scope, field) == value


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["interrupted", "compensated", "different"])
async def test_retry_supervisor_boundary_preserves_proven_team(db, scenario, state):
    plan, principal, client = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    for step in STEPS:
        scope = await apply(db, scenario, setup_id, step)
    actor = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=principal.user_id)
    await binding.apply_binding(db, scope.team_id, actor_id=actor.id, grace_seconds=None, set_grace=False, recording_actor=None)
    if state == "compensated":
        await service.record_setup_event(db, plan, setup_id, "supervisor", principal, team_id=scope.team_id,
            leader_slot_id=scope.leader_slot_id, scope_id=scope.scope_id, actor_id=actor.id)
        await binding.apply_binding(db, scope.team_id, actor_id=None, grace_seconds=None, set_grace=False, recording_actor=None)
    await db.commit()
    resumed = plan.model_copy(update={"reused_records": await provenance(db, plan), "supervisor": plan.supervisor.model_copy(
        update={"actor_id": actor.id if state == "interrupted" else None})})
    next_id = await accept_and_prepare(db, resumed, principal)
    if state == "different":
        with pytest.raises(service.SetupTeamError, match="setup_other_supervisor"):
            await apply(db, (resumed, principal, client), next_id, "team")
    else:
        for step in STEPS:
            assert (await apply(db, (resumed, principal, client), next_id, step)).team_id == scope.team_id


@pytest.mark.asyncio
async def test_same_name_and_roster_without_provenance_refuses(db, scenario):
    plan, principal, _ = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    existing = await unrelated_team(db, plan, principal)
    with pytest.raises(service.SetupTeamError):
        await apply(db, scenario, setup_id, "team")
    assert (await db.scalars(select(AgentTeamPreset.id))).all() == [existing.id]
    assert [record.step for record in await provenance(db, plan)] == ["accepted", "prepare"]


@pytest.mark.asyncio
async def test_deleted_and_recreated_team_is_not_the_approved_lifetime(db, scenario):
    plan, principal, client = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    old = await apply(db, scenario, setup_id, "team")
    resumed = plan.model_copy(update={"reused_records": await provenance(db, plan)})
    next_id = await accept_and_prepare(db, resumed, principal)
    await agent_team_service.delete_preset(db, old.team_id)
    replacement = await unrelated_team(db, plan, principal)
    assert await audit.current_context_key(db, "team", replacement.id) != old.team_context_key
    with pytest.raises(service.SetupTeamError):
        await apply(db, (resumed, principal, client), next_id, "team")
    assert (await db.get(AgentTeamPreset, replacement.id)).leader_slot_id is None


@pytest.mark.asyncio
async def test_inherited_coverage_after_prepare_rolls_back_before_folder_trust(db, scenario, monkeypatch):
    plan, principal, _ = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    actor = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=principal.user_id)
    await factory_supervisor.bind_factory_supervisor(db, actor_id=actor.id, expected_binding_version=0, principal=principal)
    trust = AsyncMock()
    monkeypatch.setattr(agent_team_service, "_provision_slot_workspace_trust", trust)
    with pytest.raises(service.SetupTeamError, match="setup_factory_supervisor_present"):
        await apply(db, scenario, setup_id, "team")
    trust.assert_not_awaited()
    assert await db.scalar(select(func.count(AgentTeamPreset.id))) == 0
    assert await db.scalar(select(func.count(AgentTeamSlot.id))) == 0
    assert await db.scalar(select(func.count(TeamDirector.preset_id))) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_step", STEPS)
async def test_setup_event_failure_rolls_back_the_record_it_describes(db, scenario, monkeypatch, failed_step):
    plan, principal, _ = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    for step in STEPS[:STEPS.index(failed_step)]:
        await apply(db, scenario, setup_id, step)
    real_record = audit.record_event

    async def fail_event(*args, **kwargs):
        if kwargs.get("setup_record") is not None:
            raise OSError("synthetic audit insert failure")
        return await real_record(*args, **kwargs)

    monkeypatch.setattr(audit, "record_event", fail_event)
    with pytest.raises(service.SetupTeamError):
        await apply(db, scenario, setup_id, failed_step)
    assert [record.step for record in await provenance(db, plan)] == ["accepted", "prepare", *STEPS[:STEPS.index(failed_step)]]
    assert await db.scalar(select(func.count(AgentTeamPreset.id))) == int(failed_step != "team")
    assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0
    if failed_step == "leader":
        assert (await db.scalars(select(AgentTeamPreset))).one().leader_slot_id is None


@pytest.mark.asyncio
async def test_changed_label_spelling_blocks_scope_and_ended_admin_session_blocks_next_step(db, scenario):
    plan, principal, client = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    await apply(db, scenario, setup_id, "team")
    await apply(db, scenario, setup_id, "leader")
    client.list_repo_labels.return_value = [label.lower() for label in LABELS]
    with pytest.raises(service.SetupTeamError, match="setup_labels_changed"):
        await apply(db, scenario, setup_id, "scope")
    assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0
    await revoke_session(db, principal.session_id, owner_id=principal.user_id)
    await db.commit()
    client.list_repo_labels.return_value = LABELS
    with pytest.raises(service.SetupTeamError, match="setup_admin_session_required"):
        await apply(db, scenario, setup_id, "scope")
    assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["leader", "scope"])
@pytest.mark.parametrize("change", [{"role": "Worker"}, {"charter": "Changed charter"}])
async def test_cached_roster_change_blocks_next_step(db, scenario, step, change):
    plan, principal, _ = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    for previous_step in STEPS[:STEPS.index(step)]:
        record = await apply(db, scenario, setup_id, previous_step)
    slot = (await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.display_name == "Leader"))).one()
    slot_id = slot.id
    await db.commit()
    async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
        await agent_team_service.update_slot(other, slot_id, AgentTeamSlotUpdate(**change))
    assert slot.role == "Leader" and not slot.charter
    with pytest.raises(service.SetupTeamError, match="setup_team_conflict"):
        await apply(db, scenario, setup_id, step)
    assert [r.step for r in await provenance(db, plan)] == ["accepted", "prepare", *STEPS[:STEPS.index(step)]]
    assert await db.scalar(select(AgentTeamPreset.leader_slot_id)) == record.leader_slot_id
    assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0


@pytest.mark.asyncio
async def test_setup_projection_keeps_full_hash_without_raw_target_or_general_redaction_bypass(db, scenario):
    plan, principal, _ = scenario
    plan = plan.model_copy(update={"team_name": "fixture token=synthetic-secret-value"})
    setup_id = await accept_and_prepare(db, plan, principal)
    events = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "factory_setup"))).all()
    assert len(events) == 2
    for event in events:
        snapshot = json.dumps(event.context_snapshot)
        assert plan_hash(plan) in snapshot and setup_id in snapshot
        assert plan.team_name not in snapshot and plan.checkout.path not in snapshot
    assert [record.plan_hash for record in await provenance(db, plan)] == [plan_hash(plan)] * 2
    assert audit.project_snapshot({"setup_plan_hash": "a" * 64, "setup_target_hash": "b" * 64}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", ["team", "scope"])
async def test_resume_refuses_a_switch_enabled_after_approval(db, scenario, monkeypatch, enabled):
    from app.api.v1 import agent_teams as routes
    from app.models.schemas import TeamGithubScopeUpdate
    from app.services import dispatch_workspace_provisioning

    plan, principal, client = scenario
    setup_id = await accept_and_prepare(db, plan, principal)
    for step in STEPS:
        record = await apply(db, scenario, setup_id, step)
    resumed = plan.model_copy(update={"reused_records": await provenance(db, plan)})
    next_id = await accept_and_prepare(db, resumed, principal)
    if enabled == "team":
        await agent_team_service.update_preset(db, record.team_id, autonomy_enabled=True)
    else:
        monkeypatch.setattr(routes, "_sync_github_jobs", AsyncMock())
        monkeypatch.setattr(dispatch_workspace_provisioning, "ensure_dispatch_capacity", AsyncMock())
        await routes.update_github_scope(record.scope_id, TeamGithubScopeUpdate(enabled=True),
                                         _operator=None, db=db, write_context=None)
    with pytest.raises(service.SetupTeamError):
        await apply(db, (resumed, principal, client), next_id, "team")
    assert [record.step for record in await provenance(db, resumed) if record.setup_id == next_id] == ["accepted", "prepare"]
