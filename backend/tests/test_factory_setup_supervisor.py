"""S5 approval guards with isolated database state and real Git checkouts."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from app.config import settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope, UserSession
from app.services import agent_team_supervisor_service as binding, factory_audit_service as audit
from app.services.factory_setup import preflight, supervisor as setup, team as setup_team
from app.services.factory_setup.contracts import (
    BindSupervisor, CheckoutPlan, FirstSupervisor, LabelPlan, PreflightFacts, SetupAuditRecord, SetupRequest, SupervisorWorktree,
)
from app.services.factory_setup.plan import build_plan, plan_hash
from app.services.github_workspace_service import GithubWorkspaceService
from app.services.principal import Principal
from app.services.supervisor_sessions import service
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import create_session
from tests.supervisor_sessions.test_checkout import git, scope as scope  # noqa: F401
from tests.supervisor_sessions.test_launch import env as env, NO_PANES  # noqa: F401
from tests.users.test_user_sessions import signin_config as signin_config  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@pytest_asyncio.fixture
async def factory(env, scope, tmp_path, monkeypatch):  # noqa: F811 (shared pytest fixtures)
    monkeypatch.setattr(preflight, "factory_home", lambda: tmp_path)
    monkeypatch.setattr(setup, "codex_folder_trusted", lambda path: False)
    monkeypatch.setattr(setup, "setup_layout_check", lambda: preflight.Check("ready", "setup_quick_start"))
    monkeypatch.setattr(settings, "supervisor_permission_modes", "unattended,ask,full_access")
    commit = git(scope.repo_path, "rev-parse", "release")
    git(scope.repo_path, "update-ref", "refs/remotes/origin/release", commit)
    request = SetupRequest(repo_owner=scope.repo_owner, repo_name=scope.repo_name, harness="codex-cli")
    _, identity = await preflight.check_checkout(Path(scope.repo_path), scope.repo_owner, scope.repo_name, "release", commit)
    facts = PreflightFacts(
        owner_user_id=2, repo_owner=scope.repo_owner, repo_name=scope.repo_name, repository_id=1234,
        checkout=CheckoutPlan(path=scope.repo_path, clone=False, existing=identity), base_branch="release", base_commit=commit,
        dispatch_label=LabelPlan(name="albiex-synth-city-ready", create=False),
        design_label=LabelPlan(name="albiex-synth-city-design", create=False),
        supervisor=FirstSupervisor(actor_id=None, expected_binding_version=0, expected_team_context_key=None,
                                   permission_mode="ask", model=None, effort=None, session_id=None,
                                   worktree=SupervisorWorktree(path=str(Path(scope.repo_path).parent / "supervisors" / "{actor_id}"),
                                                               branch="supervisor/{actor_id}", existing=False)),
        reused_records=(), computer_changes=(),
    )
    plan = build_plan(request, facts)
    async with env.sessions() as db:
        await create_session(db, 2, "device", "fixture")
        sid = await db.scalar(select(UserSession.id).where(UserSession.user_id == 2))
        principal = Principal(2, "admin", "session", "api", session_id=sid, sign_in_method="github")
        team = await db.get(AgentTeamPreset, 1)
        team.name, team.created_by_user_id = plan.team_name, 2
        for index, slot in enumerate(plan.roster, start=1):
            db.add(AgentTeamSlot(id=index, preset_id=1, display_name=slot.display_name, role=slot.role,
                                 position=index, provider=plan.harness, repo_id="fixture", repo_path=scope.repo_path, repo_name=scope.repo_name))
        team.leader_slot_id = 1
        for scope_id in (1, 2):
            saved = await db.get(TeamGithubScope, scope_id)
            saved.repo_path, saved.base_ref = scope.repo_path, "origin/release"
            saved.repo_owner, saved.repo_name = scope.repo_owner, scope.repo_name
            for key, value in plan.scope.model_dump().items():
                setattr(saved, key, value)
        db.add_all([TeamDirector(preset_id=1, user_id=2), TeamDirector(preset_id=2, user_id=2)])
        await db.flush()
        team_key = await audit.context_key_for(db, "team", 1)
        scope_key = await audit.context_key_for(db, "scope", 1)
        source_key = await audit.context_key_for(db, "team", 2)
        setup_id = str(uuid4())
        for step in ("accepted", "prepare", "team", "leader", "scope"):
            await setup_team.record_setup_event(db, plan, setup_id, step, principal,
                team_id=1 if step in ("team", "leader", "scope") else None,
                leader_slot_id=1 if step in ("leader", "scope") else None,
                scope_id=1 if step == "scope" else None)
        await db.commit()
    # Exercise the actual Git implementation, while the existing launch fixture fakes tmux and Mail.
    env.checkout.side_effect = GithubWorkspaceService().prepare_supervisor_checkout
    return SimpleNamespace(env=env, plan=plan, principal=principal, team_key=team_key, scope_key=scope_key,
                           source_key=source_key, request=request, setup_id=setup_id)


def scope_step(factory, plan):
    return SetupAuditRecord(setup_id=factory.setup_id, step="scope", plan_hash=plan_hash(plan), owner_user_id=2,
                            repository_id=plan.repository_id, team_name=plan.team_name, checkout_path=plan.checkout.path,
                            team_id=1, team_context_key=factory.team_key, leader_slot_id=1, scope_id=1,
                            scope_context_key=factory.scope_key)


def live_probe(record):
    return SimpleNamespace(panes=lambda: {record.tmux_session: [(record.pane_id, record.pane_pid)]},
                           boot_id=lambda: record.boot_id, process_matches=lambda *_: True)


async def start(factory, plan=None, probe=NO_PANES):
    plan = plan or factory.plan
    async with factory.env.sessions() as db:
        return await setup.start_first_supervisor(db, plan, factory.principal, scope_step(factory, plan),
                                                   spawner=factory.env.spawner, probe=probe)


async def bind(factory, plan, probe):
    async with factory.env.sessions() as db:
        return await setup.bind_proposing_supervisor(db, plan, factory.principal, scope_step(factory, plan), probe=probe)


async def matching_plan(factory, record):
    async with factory.env.sessions() as db:
        team = await db.get(AgentTeamPreset, 1)
        worktree = await setup.observe_worktree(factory.plan.checkout.path, factory.plan.repo_owner,
                                               factory.plan.repo_name, record.actor_id)
        return factory.plan.model_copy(update={"supervisor": FirstSupervisor(
            actor_id=record.actor_id, expected_binding_version=team.supervisor_binding_version,
            expected_team_context_key=factory.team_key, permission_mode=record.permission_mode,
            model=record.model, effort=record.effort, session_id=record.id, worktree=worktree,
        )})


async def history(db, plan):
    return await setup_team.lookup_provenance(db, owner_user_id=plan.owner_user_id, repository_id=plan.repository_id,
        team_name=plan.team_name, checkout_path=plan.checkout.path)


async def fresh_scope(factory, plan):
    async with factory.env.sessions() as db:
        plan = plan.model_copy(update={"reused_records": await history(db, plan)})
        factory.setup_id = str(uuid4())
        for step in ("accepted", "prepare"):
            await setup_team.record_setup_event(db, plan, factory.setup_id, step, factory.principal)
            await db.commit()
        client = AsyncMock()
        client.list_repo_labels.return_value = [plan.scope.dispatch_label, plan.scope.design_label]
        for step in ("team", "leader", "scope"):
            await setup_team.apply_team_step(db, plan, factory.setup_id, factory.principal, step, client=client)
    return plan


async def assert_success_event(factory, plan, actor_id):
    async with factory.env.sessions() as db:
        rows = [r for r in await history(db, plan) if r.setup_id == factory.setup_id]
        assert [r.step for r in rows] == ["accepted", "prepare", "team", "leader", "scope", "supervisor"]
        assert rows[-1] == scope_step(factory, plan).model_copy(update={"step": "supervisor", "actor_id": actor_id})


@pytest.mark.parametrize("trusted", [False, True])
async def test_live_matching_session_is_success(factory, monkeypatch, trusted):
    record = await start(factory)
    await assert_success_event(factory, factory.plan, record.actor_id)
    monkeypatch.setattr(setup, "codex_folder_trusted", lambda path: trusted)
    async with factory.env.sessions() as db:
        result = await setup.resolve_first_supervisor(db, request=factory.request, owner_user_id=2,
            checkout=factory.plan.checkout, base_branch=factory.plan.base_branch, base_commit=factory.plan.base_commit,
            reused_records=await history(db, factory.plan), probe=live_probe(record))
    assert result.check.status == "ready" and result.supervisor.permission_mode == "ask"
    plan = await fresh_scope(factory, factory.plan.model_copy(update={"supervisor": result.supervisor}))
    assert (await start(factory, plan, live_probe(record))).id == record.id
    await assert_success_event(factory, plan, record.actor_id)
    assert len(factory.env.spawner.calls) == 1


async def test_audit_failure_compensates_start_and_allows_fresh_approval(factory, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(setup, "record_setup_event", AsyncMock(side_effect=RuntimeError("fixture failure")))
        with pytest.raises(service.SupervisorSessionError):
            await start(factory)
    async with factory.env.sessions() as db:
        record = await db.scalar(select(SupervisorSession))
        assert record.state == "failed" and (await db.get(AgentTeamPreset, 1)).supervisor_actor_id is None
        assert [r.step for r in await history(db, factory.plan)][-1] == "scope"
        result = await setup.resolve_first_supervisor(db, request=factory.request, owner_user_id=2,
            checkout=factory.plan.checkout, base_branch=factory.plan.base_branch, base_commit=factory.plan.base_commit,
            reused_records=await history(db, factory.plan))
    assert result.check.status == "ready" and factory.env.spawner.kills
    plan = await fresh_scope(factory, factory.plan.model_copy(update={"supervisor": result.supervisor}))
    record = await start(factory, plan)
    await assert_success_event(factory, plan, record.actor_id)


async def test_factory_default_mode_is_selected_and_higher_mode_refused(factory):
    plan = factory.plan.model_copy(update={"harness": "claude-code"})
    async with factory.env.sessions() as db:
        slots = (await db.scalars(select(AgentTeamSlot))).all()
        for slot in slots:
            slot.provider = "claude-code"
        await db.commit()
        result = await setup.resolve_first_supervisor(db, request=factory.request.model_copy(update={"harness": "claude-code"}),
            owner_user_id=2, checkout=plan.checkout, base_branch=plan.base_branch, base_commit=plan.base_commit,
            reused_records=await history(db, plan))
    assert result.check.status == "ready" and result.supervisor.permission_mode == "unattended"
    plan = plan.model_copy(update={"supervisor": result.supervisor.model_copy(update={"permission_mode": "full_access"})})
    with pytest.raises(service.SupervisorSessionError, match="setup_supervisor_mode_changed"):
        await start(factory, plan)
    assert not factory.env.spawner.calls


@pytest.mark.parametrize("state,code", [("starting", "setup_supervisor_starting"), ("stopping", "setup_supervisor_stopping"),
                                       ("lost", "setup_supervisor_lost"), ("uncertain", "setup_supervisor_uncertain")])
async def test_unproved_supervisor_states_stop(factory, state, code):
    if state == "starting":
        async with factory.env.sessions() as db:
            record, *_ = await service._reserve(db, factory.principal,
                service.SupervisorLaunch(preset_id=1, scope_id=1, provider="codex-cli", permission_mode="ask"),
                audit.derive_actor(actor_kind="operator"), replacement_actor_id=None, resume_id=None,
                resume_revision=None, proven=set())
    else:
        record = await start(factory)
        if state in {"stopping", "lost"}:
            async with factory.env.sessions() as db:
                current = await db.get(SupervisorSession, record.id)
                if state == "stopping":
                    await service.stop(db, factory.principal, record.id, probe=live_probe(record), spawner=factory.env.spawner)
                else:
                    await service.mark_lost(db, current, datetime.utcnow(), "pane_missing", audit.derive_actor(actor_kind="operator"))
                    await db.commit()
    plan = await matching_plan(factory, record)
    before = len(factory.env.spawner.calls)
    with pytest.raises(service.SupervisorSessionError) as error:
        await start(factory, plan, NO_PANES)
    assert error.value.code == code
    assert len(factory.env.spawner.calls) == before


@pytest.mark.parametrize("change", ["another actor", "inherited", "different binding", "target key", "target version", "target owner", "roster", "scope enabled",
                                     "admin session", "untrusted mode", "above default", "ask disallowed"])
async def test_changed_first_supervisor_expectations_refuse(factory, monkeypatch, change):
    plan = factory.plan
    async with factory.env.sessions() as db:
        await serialize_policy_write(db)
        if change in {"another actor", "inherited", "different binding"}:
            actor = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=2)
            await binding.apply_binding(db, 2 if change == "another actor" else 1, actor_id=actor.id,
                                        grace_seconds=None, set_grace=False, recording_actor=None,
                                        source="factory" if change == "inherited" else "team")
        elif change == "target key":
            factory.team_key = "a-different-key"
        elif change == "target version":
            await binding.apply_binding(db, 1, actor_id=None, grace_seconds=None, set_grace=False, recording_actor=None)
        elif change == "target owner":
            (await db.get(AgentTeamPreset, 1)).created_by_user_id = 3
        elif change == "roster":
            (await db.get(AgentTeamSlot, 1)).display_name = "Another Leader"
        elif change == "scope enabled":
            (await db.get(TeamGithubScope, 1)).enabled = True
        elif change == "admin session":
            (await db.get(UserSession, factory.principal.session_id)).revoked_at = datetime.utcnow()
        elif change in {"untrusted mode", "above default"}:
            mode = "unattended" if change == "untrusted mode" else "full_access"
            plan = plan.model_copy(update={"supervisor": plan.supervisor.model_copy(update={"permission_mode": mode})})
        elif change == "ask disallowed":
            monkeypatch.setattr(settings, "supervisor_permission_modes", "unattended")
        await db.commit()
        count = await db.scalar(select(func.count()).select_from(SupervisorSession))
    with pytest.raises(service.SupervisorSessionError):
        await start(factory, plan)
    assert not factory.env.spawner.calls
    async with factory.env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SupervisorSession)) == count


async def test_read_only_first_resolver_selects_new_actor_and_deferred_worktree(factory):
    async with factory.env.sessions() as db:
        result = await setup.resolve_first_supervisor(db, request=factory.request.model_copy(update={"team_name": "Fresh"}),
            owner_user_id=2, checkout=factory.plan.checkout, base_branch=factory.plan.base_branch,
            base_commit=factory.plan.base_commit, reused_records=())
        assert result.check.status == "ready" and result.supervisor.actor_id is None
        assert result.supervisor.worktree == factory.plan.supervisor.worktree
        assert not await db.scalar(select(func.count()).select_from(MailExternalActor))


@pytest.mark.parametrize("change", [None, "audit failure", "binding version", "source key", "owner", "session", "directorship", "target binding"])
async def test_bind_proposing_supervisor_checks_live_source_and_keeps_source(factory, monkeypatch, change):
    async with factory.env.sessions() as db:
        record = await service.launch(db, factory.principal,
            service.SupervisorLaunch(preset_id=2, scope_id=2, provider="codex-cli", permission_mode="ask"),
            spawner=factory.env.spawner, probe=NO_PANES)
        result = await setup.resolve_proposing_supervisor(db, actor_id=record.actor_id, session_id=record.id,
            source_team_id=2, owner_user_id=2, request=factory.request, checkout=factory.plan.checkout,
            base_branch=factory.plan.base_branch, base_commit=factory.plan.base_commit, reused_records=(), probe=live_probe(record))
        assert result.check.status == "ready" and isinstance(result.supervisor, BindSupervisor)
        plan = factory.plan.model_copy(update={"supervisor": result.supervisor})
        await serialize_policy_write(db)
        if change == "binding version":
            await binding.apply_binding(db, 2, actor_id=record.actor_id, grace_seconds=None, set_grace=False, recording_actor=None)
        elif change == "source key":
            plan = plan.model_copy(update={"supervisor": plan.supervisor.model_copy(update={"expected_team_context_key": "changed"})})
        elif change == "owner":
            (await db.get(MailExternalActor, record.actor_id)).owner_user_id = 3
        elif change == "session":
            await service.mark_lost(db, record, datetime.utcnow(), "pane_missing", audit.derive_actor(actor_kind="operator"))
        elif change == "directorship":
            await db.execute(delete(TeamDirector).where(TeamDirector.preset_id == 2, TeamDirector.user_id == 2))
        elif change == "target binding":
            other = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=2)
            await binding.apply_binding(db, 1, actor_id=other.id, grace_seconds=None, set_grace=False, recording_actor=None)
        await db.commit()
        before = (await db.get(AgentTeamPreset, 1, populate_existing=True)).supervisor_actor_id
    if change in (None, "audit failure"):
        plan = await fresh_scope(factory, plan)
        if change == "audit failure":
            with monkeypatch.context() as patch:
                patch.setattr(setup, "record_setup_event", AsyncMock(side_effect=RuntimeError("fixture failure")))
                with pytest.raises(service.SupervisorSessionError):
                    await bind(factory, plan, live_probe(record))
            async with factory.env.sessions() as db:
                assert (await db.get(AgentTeamPreset, 1)).supervisor_actor_id is None
                assert [r.step for r in await history(db, plan)][-1] == "scope"
            plan = await fresh_scope(factory, plan)
        assert (await bind(factory, plan, live_probe(record))).id == record.id
        await assert_success_event(factory, plan, record.actor_id)
        plan = await fresh_scope(factory, plan)
        assert (await bind(factory, plan, live_probe(record))).id == record.id
        await assert_success_event(factory, plan, record.actor_id)
    else:
        with pytest.raises(service.SupervisorSessionError):
            await bind(factory, plan, live_probe(record))
    async with factory.env.sessions() as db:
        target = await db.get(AgentTeamPreset, 1)
        source = await db.get(AgentTeamPreset, 2)
        saved = await db.get(SupervisorSession, record.id)
        assert target.supervisor_actor_id == (record.actor_id if change in (None, "audit failure") else before)
        assert source.supervisor_actor_id == record.actor_id
        assert saved.preset_id == 2 and saved.scope_id == 2 and saved.checkout_path == record.checkout_path
    assert len(factory.env.spawner.calls) == 1
