"""Setup admission and interruption through the real API and isolated SQLite."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from app.models.database import (
    AgentTeamPreset,
    FactoryAuditEvent,
    FactoryUser,
    MailExternalActor,
    SupervisorSession,
    TeamDirector,
    TeamGithubScope,
    UserSession,
)
from app.services.agent_team_service import agent_team_service
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.factory_setup import runner, team
from app.services.factory_setup.contracts import (
    CheckoutPlan,
    DirectoryIdentity,
    ExistingCheckout,
    FirstSupervisor,
    LabelPlan,
    PreflightFacts,
    SupervisorWorktree,
)
from app.services.factory_setup.preflight import Check, PreflightResult
from app.services.principal import current_principal
from app.services.user_sessions import revoke_session
from sqlalchemy import func, select

from tests.auth_clients import (
    admin,
    emergency_key,
    gated_app,
    local_person,
    member,
    supervisor,
)
from tests.users.test_user_sessions import signin_config  # noqa: F401
from tests.users.test_users_api import user_store  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signin_config")]
URL = "/api/v1/factory/setups"
REQUEST = {"repo_owner": "Example", "repo_name": "Project", "harness": "codex-cli"}


@pytest_asyncio.fixture
async def environment(user_store, monkeypatch):  # noqa: F811 - imported pytest fixture
    checkout = Path.home() / "runner-project"
    checkout.mkdir(exist_ok=True)
    identity = ExistingCheckout(fetch_origin="https://github.com/Example/Project.git",
                                push_origin="https://github.com/Example/Project.git",
                                folder=DirectoryIdentity(device=1, inode=2),
                                git_folder=DirectoryIdentity(device=1, inode=3))
    setup = runner.SetupRunner()
    controls = SimpleNamespace(commit="a" * 40, entered=asyncio.Event(), release=asyncio.Event())

    async def inspect(db, request, *, owner_user_id, provenance_lookup, supervisor_resolver):
        records = await provenance_lookup(owner_user_id=owner_user_id, repository_id=1234,
                                          team_name=request.team_name or "Project", checkout_path=str(checkout))
        facts = PreflightFacts(
            owner_user_id=owner_user_id, repo_owner="Example", repo_name="Project", repository_id=1234,
            checkout=CheckoutPlan(path=str(checkout), clone=False, existing=identity),
            base_branch="main", base_commit=controls.commit,
            dispatch_label=LabelPlan(name="albiex-synth-city-ready", create=False),
            design_label=LabelPlan(name="albiex-synth-city-design", create=False),
            supervisor=FirstSupervisor(actor_id=None, expected_binding_version=0, expected_team_context_key=None,
                                       permission_mode="ask", model=None, effort=None, session_id=None,
                                       worktree=SupervisorWorktree(path=str(checkout.parent / "supervisors" / "{actor_id}"),
                                                                  branch="supervisor/{actor_id}", existing=False)),
            reused_records=records, computer_changes=(),
        )
        return PreflightResult({"layout": Check("ready", "setup_quick_start")}, facts=facts)

    async def prepare(plan):
        async with user_store() as db:
            events = await setup_events(db)
            assert [event.context_snapshot["setup_step"] for event in events] == ["accepted"]
            assert events[0].actor_user_id == plan.owner_user_id
        controls.entered.set()
        await controls.release.wait()
        return identity

    async def supervisor_effect(db, plan, principal, scope_step):
        assert current_principal.get() == principal
        assert scope_step.step == "scope"
        actor = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=principal.user_id)
        preset = await db.get(AgentTeamPreset, scope_step.team_id)
        preset.supervisor_actor_id = actor.id
        preset.supervisor_binding_source = "team"
        await db.flush()
        await team.record_setup_event(db, plan, scope_step.setup_id, "supervisor", principal,
                                      team_id=scope_step.team_id, leader_slot_id=scope_step.leader_slot_id,
                                      scope_id=scope_step.scope_id, actor_id=actor.id)
        await db.commit()
        return SimpleNamespace(actor_id=actor.id)

    monkeypatch.setattr(runner, "setup_runner", setup)
    monkeypatch.setattr(runner, "inspect_setup", inspect)
    monkeypatch.setattr(runner, "setup_layout_check", lambda: Check("ready", "setup_quick_start"))
    monkeypatch.setattr(runner, "prepare_setup", prepare)
    monkeypatch.setattr(runner, "check_checkout", AsyncMock(return_value=({"checkout": Check("ready", "ok")}, identity)))
    monkeypatch.setattr(runner, "start_first_supervisor", supervisor_effect)
    monkeypatch.setattr(team.github_client, "list_repo_labels",
                        AsyncMock(return_value=["albiex-synth-city-ready", "albiex-synth-city-design"]))
    monkeypatch.setattr(agent_team_service, "_provision_slot_workspace_trust", AsyncMock())
    with gated_app(user_store) as app:
        try:
            yield SimpleNamespace(app=app, setup=setup, controls=controls, sessions=user_store)
        finally:
            if setup.task is not None and not setup.task.done():
                setup.task.cancel()
                await asyncio.gather(setup.task, return_exceptions=True)


async def setup_events(db):
    return (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "factory_setup")
                             .order_by(FactoryAuditEvent.id))).all()


async def approved(caller):
    response = await caller.post(f"{URL}/preview", json=REQUEST)
    assert response.status_code == 200, response.text
    return {"request": REQUEST, "plan_hash": response.json()["plan_hash"]}


async def test_setup_routes_require_admin_session(environment):
    async with environment.sessions() as db:
        user = FactoryUser(display_name="Fixture Supervisor owner", role="admin")
        db.add(user)
        await db.flush()
        actor = MailExternalActor(actor_key="fixture", display_name="Supervisor",
                                 token_hash="fixture-not-a-credential", owner_user_id=user.id)
        preset = AgentTeamPreset(name="Unrelated", description="", created_by="fixture")
        db.add_all([actor, preset])
        await db.flush()
        preset.supervisor_actor_id = actor.id
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="Other", repo_name="Repo", repo_path="/tmp/fixture")
        db.add_all([scope, TeamDirector(preset_id=preset.id, user_id=user.id)])
        await db.flush()
        session = SupervisorSession(actor_id=actor.id, owner_user_id=user.id, preset_id=preset.id,
                                    scope_id=scope.id, provider="codex-cli", state="running",
                                    pane_pid=210, pane_proc_start="220", boot_id="fixture-boot")
        db.add(session)
        await db.commit()
        for context in (emergency_key(environment.app), member(environment.app, db),
                        supervisor(environment.app, db, session_id=session.id)):
            async with context as caller:
                preview = await caller.post(f"{URL}/preview", json=REQUEST)
                start = await caller.post(URL, json={"request": REQUEST, "plan_hash": "a" * 64})
                state = await caller.get(f"{URL}/{uuid4()}")
                assert [preview.status_code, start.status_code, state.status_code] == [403, 403, 403]
        assert await setup_events(db) == []
        assert not environment.controls.entered.is_set()


async def test_changed_fact_refuses_before_writing(environment):
    async with environment.sessions() as db, admin(environment.app, db) as caller:
        request = await approved(caller)
        environment.controls.commit = "b" * 40
        result = await caller.post(URL, json=request)
        assert result.status_code == 409
        assert result.json()["detail"] == "setup_plan_changed"
        assert await setup_events(db) == []
        assert await db.scalar(select(func.count(AgentTeamPreset.id))) == 0
        assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0
        assert not environment.controls.entered.is_set()


async def test_dedicated_setup_refuses_before_preflight(environment, monkeypatch):
    monkeypatch.setattr(runner, "setup_layout_check", lambda: Check("blocked", "setup_dedicated_unsupported"))
    inspect = AsyncMock(side_effect=AssertionError("Dedicated setup reached preflight"))
    monkeypatch.setattr(runner, "inspect_setup", inspect)
    async with environment.sessions() as db, admin(environment.app, db) as caller:
        preview = await caller.post(f"{URL}/preview", json=REQUEST)
        start = await caller.post(URL, json={"request": REQUEST, "plan_hash": "a" * 64})
        assert [response.status_code for response in (preview, start)] == [409, 409]
        assert [response.json()["detail"] for response in (preview, start)] == ["setup_dedicated_unsupported"] * 2
        inspect.assert_not_awaited()
        assert await setup_events(db) == []


async def test_two_starts_accept_only_one_run(environment):
    async with environment.sessions() as db, admin(environment.app, db) as caller:
        request = await approved(caller)
        answers = await asyncio.wait_for(asyncio.gather(caller.post(URL, json=request),
                                                        caller.post(URL, json=request)), timeout=10)
        assert sorted(answer.status_code for answer in answers) == [202, 409]
        await asyncio.wait_for(environment.controls.entered.wait(), timeout=5)
        assert len(await setup_events(db)) == 1
        refused = next(answer for answer in answers if answer.status_code == 409)
        assert refused.json()["detail"] == "setup_busy"


@pytest.mark.parametrize("delete_team", [False, True])
async def test_restart_after_team_reports_interrupted_without_resuming(environment, monkeypatch, delete_team):
    real_step = runner.apply_team_step
    after_team = asyncio.Event()

    async def step(db, plan, setup_id, principal, name):
        if name == "leader":
            after_team.set()
            await asyncio.Event().wait()
        return await real_step(db, plan, setup_id, principal, name)

    monkeypatch.setattr(runner, "apply_team_step", step)
    async with environment.sessions() as db, admin(environment.app, db) as caller:
        start = await caller.post(URL, json=await approved(caller))
        setup_id = start.json()["setup_id"]
        environment.controls.release.set()
        await asyncio.wait_for(after_team.wait(), timeout=10)
        environment.setup.task.cancel()
        await asyncio.gather(environment.setup.task, return_exceptions=True)
        monkeypatch.setattr(runner, "setup_runner", runner.SetupRunner())
        result = await caller.get(f"{URL}/{setup_id}")
        assert result.status_code == 200
        assert result.json()["status"] == "interrupted"
        assert result.json()["completed_steps"] == ["accepted", "prepare", "team"]
        assert await db.scalar(select(func.count(AgentTeamPreset.id))) == 1
        assert await db.scalar(select(func.count(TeamGithubScope.id))) == 0
        if delete_team:
            team_id = await db.scalar(select(AgentTeamPreset.id))
            recheck = runner._check_target

            async def recheck_after_deletion(preview_db, plan):
                await agent_team_service.delete_preset(preview_db, team_id)
                await recheck(preview_db, plan)

            monkeypatch.setattr(runner, "_check_target", recheck_after_deletion)
        response = await caller.post(f"{URL}/preview", json=REQUEST)
        assert response.status_code == 200
        preview = response.json()
        if delete_team:
            assert preview["status"] == "blocked"
            assert preview["checks"]["provenance"] == {
                "status": "blocked", "code": "setup_provenance_conflict", "remedy": "Select a new team name."}
            assert preview["plan"] is None and preview["plan_hash"] is None
            assert await db.scalar(select(func.count(AgentTeamPreset.id))) == 0
        else:
            assert [record["step"] for record in preview["plan"]["reused_records"]] == ["accepted", "prepare", "team"]


async def test_state_only_readable_by_starting_owner(environment):
    async with environment.sessions() as db, admin(environment.app, db) as owner, admin(environment.app, db) as other:
        start = await owner.post(URL, json=await approved(owner))
        setup_id = start.json()["setup_id"]
        assert (await owner.get(f"{URL}/{setup_id}")).json()["status"] == "running"
        assert (await other.get(f"{URL}/{setup_id}")).status_code == 404


async def test_revoked_approving_session_stops_before_team(environment):
    async with environment.sessions() as db, admin(environment.app, db) as caller:
        start = await caller.post(URL, json=await approved(caller))
        await asyncio.wait_for(environment.controls.entered.wait(), timeout=5)
        accepted = (await setup_events(db))[0]
        session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == accepted.actor_user_id))
        await revoke_session(db, session_id, owner_id=accepted.actor_user_id)
        await db.commit()
        environment.controls.release.set()
        await asyncio.wait_for(environment.setup.task, timeout=10)
        assert [event.context_snapshot["setup_step"] for event in await setup_events(db)] == ["accepted"]
        assert await db.scalar(select(func.count(AgentTeamPreset.id))) == 0
        state = await environment.setup.state(db, start.json()["setup_id"], accepted.actor_user_id)
        assert state["status"] == "failed" and state["error_code"] == "setup_admin_session_required"
        assert (await caller.get(f"{URL}/{start.json()['setup_id']}")).status_code == 401


@pytest.mark.parametrize("method", ["github", "local"])
async def test_successful_run_records_steps_and_preserves_acting_user(environment, method):
    async with environment.sessions() as db:
        context = admin(environment.app, db) if method == "github" else local_person(environment.app, db, "admin")
        async with context as caller:
            start = await caller.post(URL, json=await approved(caller))
            environment.controls.release.set()
            await asyncio.wait_for(environment.setup.task, timeout=10)
            setup_id = start.json()["setup_id"]
            result = (await caller.get(f"{URL}/{setup_id}")).json()
        assert result["status"] == "completed"
        assert result["completed_steps"] == ["accepted", "prepare", "team", "leader", "scope", "supervisor"]
        assert all(result[field] is not None for field in ("team_id", "leader_slot_id", "scope_id", "actor_id"))
        preset = await db.get(AgentTeamPreset, result["team_id"])
        scope = await db.get(TeamGithubScope, result["scope_id"])
        assert not preset.autonomy_enabled and not scope.enabled
        # The durable completion remains readable after an independent runner instance starts.
        async with environment.sessions() as reader:
            state = await runner.SetupRunner().state(reader, setup_id, preset.created_by_user_id)
        assert state["status"] == "completed"
