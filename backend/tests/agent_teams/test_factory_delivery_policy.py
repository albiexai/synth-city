import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, configure_sqlite_connection
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubAttemptScopeRevision,
    GithubDeliveryPolicyEvent, GithubOwnerObservationPause, GithubWorkItem, GithubWorkspace, MailAgentSession,
    MailPaneLifecycle, MailTeamMember, TeamGithubScope,
)
from app.models.schemas import FactoryDeliveryPolicy
from app.services.factory_delivery_policy import (
    adopt_attempt_policy, effective_policy, required_check_blockers, update_scope_policy,
)
from app.services.github_approval_service import github_approval_service
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_verification_service import github_verification_service
from app.services import native_owner_contact as native
from tests.agent_teams.test_github_verification_service import _database


def observed_work(state, reason, observed_at, identity, settlement_id, *, binding_identity=None):
    return SimpleNamespace(state=state, reason=reason, observed_at=observed_at,
                           identity=identity, settlement_id=settlement_id, binding_identity=binding_identity)


async def scope_and_item(db, name="one", **kwargs):
    preset = AgentTeamPreset(name=name, description="", created_by="test")
    db.add(preset)
    await db.flush()
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="fixture", repo_name=name,
                            repo_path="/tmp/repo")
    db.add(scope)
    await db.flush()
    item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Fixture",
                          issue_url="https://example.test/1", github_updated_at=datetime.utcnow(),
                          **kwargs)
    db.add(item)
    await db.commit()
    return scope, item


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_direct_scope_insert_uses_database_policy_defaults(db):
    scope, _ = await scope_and_item(db)
    await db.execute(text(
        "INSERT INTO team_github_scopes (preset_id, repo_owner, repo_name, repo_path, "
        "dispatch_label, design_label, merge_policy, github_auth_mode, base_ref, "
        "max_approval_rounds, max_concurrent_dispatched, max_verification_retries, "
        "max_auto_merges_per_day, max_build_parallelism, builds_out_of_tree, "
        "continuation_enabled, max_continuation_revisions, max_continuation_failed_heads, "
        "max_failed_heads_per_revision, max_scope_paths, max_scope_commands, enabled, "
        "created_at, updated_at) VALUES (:preset, 'fixture', 'direct', '/tmp/direct', "
        "'ready', 'design', 'human', 'ambient', 'origin/main', 3, 1, 1, 0, 1, 0, "
        "0, 6, 8, 2, 32, 16, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    ), {"preset": scope.preset_id})
    row = (await db.execute(select(TeamGithubScope).where(
        TeamGithubScope.repo_name == "direct"))).scalar_one()
    assert row.delivery_policy == {} and row.delivery_policy_revision == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_defaults_do_not_change_other_teams_or_active_attempts(db):
    first, item = await scope_and_item(db, dispatch_nonce="active")
    second, other = await scope_and_item(db, name="two", dispatch_nonce="other")
    policy = FactoryDeliveryPolicy(required_checks=[{"name": "Project tests"}])
    assert await update_scope_policy(db, first, expected_revision=1, policy=policy, reason="Fixture")
    assert first.delivery_policy_revision == 2
    assert second.delivery_policy_revision == 1
    assert not effective_policy(item, first).required_checks
    assert not effective_policy(other, second).required_checks
    events = (await db.execute(select(GithubDeliveryPolicyEvent))).scalars().all()
    assert len(events) == 1 and events[0].scope_id == first.id and events[0].work_item_id is None
    assert not await update_scope_policy(db, first, expected_revision=1, policy=policy, reason="Stale")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_records_policy_and_later_defaults_do_not_change_it(db):
    scope, item = await scope_and_item(db)
    policy = FactoryDeliveryPolicy(required_checks=[{"name": "First project tests"}])
    await update_scope_policy(db, scope, expected_revision=1, policy=policy, reason="Initial")
    await github_dispatch_service.prepare_attempt(db, item, owner_slot_id=10,
                                                   routing_method="fixture", base_ref="origin/master")
    assert item.delivery_policy_revision == 2
    await update_scope_policy(db, scope, expected_revision=2,
                               policy=FactoryDeliveryPolicy(), reason="New defaults")
    assert effective_policy(item, scope).required_checks[0].name == "First project tests"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attempt_adoption_is_explicit_and_preserves_authority(db):
    scope, item = await scope_and_item(db, dispatch_nonce="active", active_scope_revision=2,
                                       dispatch_status="dispatched", retry_count=3)
    policy = FactoryDeliveryPolicy(required_checks=[{"name": "Project tests"}])
    await update_scope_policy(db, scope, expected_revision=1, policy=policy, reason="New default")
    fields = dict(expected_dispatch_nonce="active", expected_scope_revision=2,
                  expected_policy_revision=None, target_policy_revision=2, reason="Adopt")
    assert not await adopt_attempt_policy(db, item, scope, **(fields | {"expected_dispatch_nonce": "stale"}))
    assert await adopt_attempt_policy(db, item, scope, **fields)
    assert (item.dispatch_nonce, item.active_scope_revision, item.retry_count, item.dispatch_status) == (
        "active", 2, 3, "dispatched")
    assert item.delivery_policy_revision == 2
    assert effective_policy(item, scope).required_checks[0].name == "Project tests"
    events = (await db.execute(select(GithubDeliveryPolicyEvent).where(
        GithubDeliveryPolicyEvent.work_item_id == item.id))).scalars().all()
    assert len(events) == 1
    item.dispatch_status = "verifying"
    await db.commit()
    assert not await adopt_attempt_policy(db, item, scope, **(fields | {"expected_policy_revision": 2}))


@pytest.mark.parametrize("cases", [
    pytest.param((
        {'required_checks': [{'name': ' '}]},
        {'required_checks': [{'name': 'Tests'}, {'name': 'Tests'}]},
    ), id="required_job_names"),
    pytest.param(({'owner_idle_seconds': 1},), id="timing"),
    pytest.param((
        {'owner_contact': 'always'},
        {'broad_checks': 'hosted'},
        {'unknown_option': True},
    ), id="unknown_choice"),
])
def test_policy_rejects_invalid_or_ambiguous_choices(cases):
    for policy in cases:
        with pytest.raises(ValidationError):
            FactoryDeliveryPolicy.model_validate(policy)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('missing', 'pending', 'failure'), id="not_successful"),
    pytest.param(('wrong_head', 'wrong_app'), id="unbound_run"),
])
async def test_required_job_blocks_exact_head_merge(cases):
    for state in cases:
        await _check_required_job_blocks_exact_head_merge(state)


async def _check_required_job_blocks_exact_head_merge(state):
    policy = FactoryDeliveryPolicy(required_checks=[{"name": "Full project tests"}, {"name": "Static checks"}])
    row = {"name": "Full project tests", "head_sha": "candidate", "app": {"slug": "github-actions"},
           "status": "completed", "conclusion": "success"}
    checks = [dict(row, name="Static checks")]
    if state != "missing":
        if state == "pending":
            row.update(status="in_progress", conclusion=None)
        elif state == "wrong_head":
            row["head_sha"] = "old"
        elif state == "wrong_app":
            row["app"] = {"slug": "other-app"}
        else:
            row["conclusion"] = state
        checks.append(row)
    assert required_check_blockers(policy, checks, "candidate")

    async def observed(*_args):
        return checks
    scope = SimpleNamespace(repo_owner="fixture", repo_name="repo", delivery_policy=policy.model_dump())
    client = SimpleNamespace(list_check_runs_for_ref=observed)
    assert not await github_verification_service._head_is_green(scope, client, "candidate")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_required_jobs_accept_success_on_the_candidate_only():
    policy = FactoryDeliveryPolicy(required_checks=[{"name": "Full project tests"}])
    checks = [{"name": "Full project tests", "head_sha": "candidate", "app": {"slug": "github-actions"},
               "status": "completed", "conclusion": "success"}]
    assert required_check_blockers(policy, checks, "candidate") == []
    assert required_check_blockers(policy, checks, "other")


async def native_fixture(db, monkeypatch, tmp_path):
    now = datetime.utcnow()
    scope, item = await scope_and_item(db, dispatch_nonce="active", active_scope_revision=2,
                                       dispatch_status="dispatched", retry_count=3,
                                       pr_number=5,
                                       continuation_activated_at=now - timedelta(minutes=2))
    slot = AgentTeamSlot(preset_id=scope.preset_id, position=0, display_name="Owner",
                         provider="claude-code", repo_id="fixture", repo_path=str(tmp_path),
                         repo_name="fixture", launch_options={"session_id": "fixture-native"})
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key="fixture-owner", repo_id="fixture", repo_path=str(tmp_path),
                            repo_name="fixture", display_name="Owner", participant_kind="team_slot",
                            team_slot_id=slot.id, team_preset_id=scope.preset_id)
    db.add(member)
    await db.flush()
    session = MailAgentSession(member_id=member.id, provider=slot.provider, source="mcp", session_key="fixture-session",
                               pid=10010,
                               cwd=str(tmp_path), team_slot_id=slot.id, team_preset_id=scope.preset_id,
                               bound_pane_pid=10000, bound_pane_proc_start="1000", capability_token_hash="fixture-hash")
    binding = AgentPaneBinding(preset_id=scope.preset_id, slot_id=slot.id, pane_pid=10000, pane_proc_start="1000")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path), leased_item_id=item.id,
                                lease_token="fixture-lease", leased_at=now - timedelta(minutes=2),
                                leased_owner_pid=10000, leased_owner_proc_start="1000",
                                lease_last_owner_contact_at=now - timedelta(minutes=2))
    db.add_all([session, binding, workspace])
    await db.flush()
    revision = GithubAttemptScopeRevision(work_item_id=item.id, dispatch_nonce="active", revision=2,
        owner_slot_id=slot.id, owner_member_id=member.id, phase="implementation", execution_target="workspace",
        summary="Fixture", allowed_paths=["source.py"], allowed_actions=[], allowed_commands=[],
        prohibited_actions=[], tool_fallbacks={}, baseline_head_sha="old", baseline_tree_sha="tree",
        originating_escalation_reason="retry_count_exhausted", expected_workspace_id=workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash("fixture-lease"),
        max_failed_heads=2, status="active", acknowledged_at=now - timedelta(minutes=2),
        expires_at=now - timedelta(days=1))
    db.add(revision)
    item.owner_slot_id = slot.id
    item.delivery_policy = FactoryDeliveryPolicy(owner_contact="native").model_dump()
    item.delivery_policy_revision = 2
    await db.commit()
    expected_binding = hashlib.sha256(json.dumps(
        [slot.provider, 10000, "1000", str(tmp_path.resolve()), None, None], separators=(",", ":")
    ).encode()).hexdigest()
    observed = observed_work("working", "native_progress", datetime.now(timezone.utc) - timedelta(seconds=1),
                               "fixture-private-identity", None,
                               binding_identity=expected_binding)
    async def observe(*_args, **_kwargs):
        return {slot.id: observed}
    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    monkeypatch.setattr(native.activity, "_process", lambda _pid: ("S", "1000"))
    monkeypatch.setattr(native.activity, "_process_started_at", lambda _start: datetime.now(timezone.utc) - timedelta(minutes=2))
    return scope, item, workspace, revision, slot, member, session, observed


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_fresh_work_updates_contact_only_and_does_not_expire_acked_revision(db, monkeypatch, tmp_path):
    scope, item, workspace, revision, *_rest = await native_fixture(db, monkeypatch, tmp_path)
    def authority():
        return {row.__tablename__: {column.name: getattr(row, column.name) for column in row.__table__.columns
                                   if column.name != "lease_last_owner_contact_at"}
                for row in (item, workspace, revision)}
    before = authority()
    assert await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    assert authority() == before
    contact = workspace.lease_last_owner_contact_at
    await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    assert workspace.lease_last_owner_contact_at == contact


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("provider", ["claude-code", "omp-cli"])
@pytest.mark.asyncio
async def test_native_contact_renews_from_slot_path_with_dispatch_lease(db, monkeypatch, tmp_path, initial, provider):
    from app.services import omp_activity_service, owner_observation_pause
    from app.services.providers.omp_cli import new_omp_session_id

    scope, item, workspace, revision, slot, _member, session, observed = await native_fixture(db, monkeypatch, tmp_path)
    slot.provider = session.provider = provider
    if provider == "omp-cli":
        slot.launch_options = {"session_id": new_omp_session_id()}
    session.cwd = str(tmp_path / "slot")
    workspace.path = str(tmp_path / "dispatch-1")
    observed.binding_identity = native.activity.private_binding_identity(
        session.provider, workspace.leased_owner_pid, workspace.leased_owner_proc_start, session.cwd)
    if initial:
        item.active_scope_revision = 0
        item.dispatched_at = item.continuation_activated_at
        item.ack_received_at = item.dispatched_at
    waits = [GithubOwnerObservationPause(work_item_id=item.id, wait_key=status, authority_sha256="fixture",
                                        status=status, deadline=datetime.utcnow() + timedelta(minutes=1))
             for status in ("waiting", "paused")]
    db.add_all(waits)
    await db.commit()
    protected = {row.__tablename__: {column.name: getattr(row, column.name) for column in row.__table__.columns
                                     if column.name != "lease_last_owner_contact_at"}
                 for row in (item, workspace, revision)}
    before = workspace.lease_last_owner_contact_at
    revision_for_contact = None if initial else revision
    if provider == "omp-cli":
        expected_proof_args = (workspace.leased_owner_pid, workspace.leased_owner_proc_start,
                               slot.id, slot.launch_options["session_id"], session.cwd)

        def bind(value):
            def proof(*args):
                assert args == expected_proof_args
                return value
            monkeypatch.setattr(omp_activity_service, "bound_omp_process", proof)

        for unproved in (None, SimpleNamespace(pid=session.pid + 1, start="1000"),
                         SimpleNamespace(pid=session.pid, start="reused")):
            bind(unproved)
            assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision_for_contact)
            assert workspace.lease_last_owner_contact_at == before
            with pytest.raises(ValueError, match="owner_native_identity_changed"):
                owner_observation_pause._process_identity(slot, session, workspace)

        bind(SimpleNamespace(pid=session.pid, start="1000"))
        assert owner_observation_pause._process_identity(slot, session, workspace) == "1000"

    assert await native.renew_native_owner_contact(db, scope, item, workspace, revision_for_contact)
    assert workspace.lease_last_owner_contact_at > before
    for wait in waits:
        await db.refresh(wait)
    assert [wait.status for wait in waits] == ["ended", "paused"]
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "observation_wait_ended"))
    assert event.action_outcome == "contact_renewed"
    assert protected == {row.__tablename__: {column.name: getattr(row, column.name) for column in row.__table__.columns
                                            if column.name != "lease_last_owner_contact_at"}
                         for row in (item, workspace, revision)}


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.asyncio
async def test_split_path_native_progress_keeps_owner_monitor_active(db, monkeypatch, tmp_path, initial):
    scope, item, workspace, revision, slot, _member, session, observed = await native_fixture(db, monkeypatch, tmp_path)
    old = datetime.utcnow() - timedelta(minutes=16)
    item.continuation_activated_at = old
    workspace.lease_last_owner_contact_at = old
    session.cwd = str(tmp_path / "slot")
    workspace.path = str(tmp_path / "dispatch-1")
    observed.binding_identity = native.activity.private_binding_identity(
        session.provider, workspace.leased_owner_pid, workspace.leased_owner_proc_start, session.cwd)
    if initial:
        item.active_scope_revision = 0
        item.pr_number = None
        item.dispatched_at = old
        item.updated_at = old
        item.ack_received_at = old
    await db.commit()
    protected = (item.dispatch_nonce, item.active_scope_revision, item.retry_count,
                 revision.status, revision.acknowledged_at, revision.allowed_commands,
                 revision.failed_head_count, workspace.lease_token)
    notices = []
    async def notice(*_args, **_kwargs):
        notices.append(True)
    async def brief(*_args):
        return True
    monkeypatch.setattr(github_dispatch_service, "notify_owner", notice)
    monkeypatch.setattr(github_dispatch_service, "_nudge_owner_for_progress", notice)
    monkeypatch.setattr(github_dispatch_service, "_brief_delivered", brief)
    if initial:
        await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id: "ready"})
    else:
        await github_dispatch_service.monitor_continuation(db, scope, [slot])
    assert workspace.lease_last_owner_contact_at > old
    assert item.dispatch_status == "dispatched" and item.escalation_reason is None
    assert notices == []
    assert protected == (item.dispatch_nonce, item.active_scope_revision, item.retry_count,
                         revision.status, revision.acknowledged_at, revision.allowed_commands,
                         revision.failed_head_count, workspace.lease_token)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_native_contact_refusals_do_not_depend_on_workspace_path(tmp_path_factory):
    cases = (
        ('pane_pid', False),
        ('pane_pid', True),
        ('pane_start', False),
        ('pane_start', True),
        ('empty_cwd', False),
        ('empty_cwd', True),
        ('expired_observation', False),
        ('expired_observation', True),
    )
    for refusal, split_paths in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_native_contact_refusals_do_not_depend_on_workspace_path(
                    db, monkeypatch, tmp_path, split_paths, refusal,
                )


async def _check_native_contact_refusals_do_not_depend_on_workspace_path(
    db, monkeypatch, tmp_path, split_paths, refusal,
):
    scope, item, workspace, revision, _slot, _member, session, observed = await native_fixture(db, monkeypatch, tmp_path)
    if split_paths:
        session.cwd = str(tmp_path / "slot")
        workspace.path = str(tmp_path / "dispatch-1")
    if refusal == "pane_pid":
        session.bound_pane_pid += 1
    elif refusal == "pane_start":
        session.bound_pane_proc_start = "different-start"
    elif refusal == "empty_cwd":
        session.cwd = ""
        if not split_paths:
            workspace.path = ""
    else:
        observed.observed_at = datetime.now(timezone.utc) - timedelta(minutes=4)
    observed.binding_identity = native.activity.private_binding_identity(
        session.provider, workspace.leased_owner_pid, workspace.leased_owner_proc_start, session.cwd)
    await db.commit()
    before = workspace.lease_last_owner_contact_at
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    assert workspace.lease_last_owner_contact_at == before


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('unknown', 'idle', 'stopped'), id="not_working"),
    pytest.param(('stale', 'future'), id="outside_contact_window"),
    pytest.param(('missing_identity',), id="missing_identity"),
])
async def test_unproven_native_work_does_not_renew(tmp_path_factory, cases):
    for state in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_unproven_native_work_does_not_renew(db, monkeypatch, tmp_path, state)


async def _check_unproven_native_work_does_not_renew(db, monkeypatch, tmp_path, state):
    scope, item, workspace, revision, slot, _member, _session, observed = await native_fixture(db, monkeypatch, tmp_path)
    when = observed.observed_at
    if state == "stale":
        when = datetime.now(timezone.utc) - timedelta(minutes=4)
    elif state == "future":
        when = datetime.now(timezone.utc) + timedelta(minutes=1)
    value = observed_work(state if state in {"unknown", "idle", "stopped"} else "working", "fixture", when,
                            None if state == "missing_identity" else observed.identity, None,
                            binding_identity=observed.binding_identity)
    async def observe(*_args, **_kwargs):
        return {slot.id: value}
    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    before = workspace.lease_last_owner_contact_at
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    assert workspace.lease_last_owner_contact_at == before


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('workspace', 'process', 'session', 'owner', 'retired'), id="binding"),
    pytest.param(('revision', 'phase'), id="revision"),
    pytest.param(('expired',), id="expired"),
    pytest.param(('policy',), id="policy"),
])
async def test_wrong_or_expired_owner_context_does_not_renew(tmp_path_factory, cases):
    for mismatch in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_wrong_or_expired_owner_context_does_not_renew(db, monkeypatch, tmp_path, mismatch)


async def _check_wrong_or_expired_owner_context_does_not_renew(db, monkeypatch, tmp_path, mismatch):
    scope, item, workspace, revision, slot, member, session, _observed = await native_fixture(db, monkeypatch, tmp_path)
    if mismatch == "workspace":
        workspace.lease_token = "another-lease"
    elif mismatch == "process":
        monkeypatch.setattr(native.activity, "_process", lambda _pid: ("S", "reused"))
    elif mismatch == "session":
        session.cwd = str(tmp_path / "other")
    elif mismatch == "owner":
        revision.owner_member_id = member.id + 1
    elif mismatch == "revision":
        revision.status = "expired"
    elif mismatch == "phase":
        revision.phase = "diagnostic"
    elif mismatch == "expired":
        workspace.lease_last_owner_contact_at = datetime.utcnow() - timedelta(hours=1)
        item.continuation_activated_at = workspace.lease_last_owner_contact_at
    elif mismatch == "retired":
        db.add(MailPaneLifecycle(pane_pid=10000, pane_proc_start="1000", retired_at=datetime.utcnow()))
    elif mismatch == "policy":
        item.delivery_policy = FactoryDeliveryPolicy().model_dump()
    await db.commit()
    before = workspace.lease_last_owner_contact_at
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    assert workspace.lease_last_owner_contact_at == before


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('release', 'owner', 'revision'), id="ownership"),
    pytest.param(('generation', 'conversation', 'auxiliary_rebind', 'registered_at'), id="native_generation"),
])
async def test_contact_update_rechecks_identity_after_native_observation(tmp_path_factory, cases):
    for race in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_contact_update_rechecks_identity_after_native_observation(db, monkeypatch, tmp_path, race)


async def _check_contact_update_rechecks_identity_after_native_observation(db, monkeypatch, tmp_path, race):
    scope, item, workspace, revision, slot, _member, session, observed = await native_fixture(db, monkeypatch, tmp_path)
    async def observe(*_args, **_kwargs):
        if race == "release":
            await db.execute(update(GithubWorkspace).where(GithubWorkspace.id == workspace.id).values(
                leased_item_id=None).execution_options(synchronize_session=False))
        elif race == "generation":
            await db.execute(update(MailAgentSession).where(MailAgentSession.id == session.id).values(
                closed_at=datetime.utcnow()).execution_options(synchronize_session=False))
        elif race == "owner":
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(
                owner_slot_id=None).execution_options(synchronize_session=False))
        elif race == "revision":
            await db.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id).values(
                status="superseded").execution_options(synchronize_session=False))
        elif race == "conversation":
            await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == slot.id).values(
                launch_options={"session_id": "different-native"}).execution_options(synchronize_session=False))
        elif race == "auxiliary_rebind":
            await db.execute(update(MailAgentSession).where(MailAgentSession.id == session.id).values(
                pid=10020).execution_options(synchronize_session=False))
        else:
            await db.execute(update(MailAgentSession).where(MailAgentSession.id == session.id).values(
                created_at=datetime.utcnow()).execution_options(synchronize_session=False))
        await db.commit()
        return {slot.id: observed}
    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    before = workspace.lease_last_owner_contact_at
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at == before


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dead_newest_auxiliary_cannot_use_older_live_work(db, monkeypatch, tmp_path):
    scope, item, workspace, revision, slot, member, session, observed = await native_fixture(db, monkeypatch, tmp_path)
    dead = MailAgentSession(member_id=member.id, provider=slot.provider, source="mcp", session_key="new-dead-session",
        pid=10020, cwd=session.cwd, team_slot_id=slot.id, team_preset_id=scope.preset_id,
        bound_pane_pid=10000, bound_pane_proc_start="1000", capability_token_hash="fixture-new-hash")
    db.add(dead)
    await db.commit()
    def process(pid):
        if pid == 10020:
            raise FileNotFoundError("Fixture dead auxiliary")
        return "S", "1000"
    monkeypatch.setattr(native.activity, "_process", process)
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_private_evidence_must_match_selected_native_lifetime(db, monkeypatch, tmp_path):
    scope, item, workspace, revision, slot, _member, _session, observed = await native_fixture(db, monkeypatch, tmp_path)
    wrong = observed_work("working", "native_progress", observed.observed_at, observed.identity, None,
                             binding_identity="different-native-lifetime")
    async def observe(*_args, **_kwargs):
        return {slot.id: wrong}
    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)


@pytest.mark.asyncio
async def test_native_read_has_a_response_deadline(db, monkeypatch, tmp_path):
    scope, item, workspace, revision, *_rest = await native_fixture(db, monkeypatch, tmp_path)
    async def observe(*_args, **_kwargs):
        await asyncio.Event().wait()  # Never ends.
    monkeypatch.setattr(native, "_NATIVE_RESPONSE_SECONDS", .02, raising=False)
    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    before = workspace.lease_last_owner_contact_at
    try:
        # The long limit ends a hang only.
        result = await asyncio.wait_for(native.renew_native_owner_contact(db, scope, item, workspace, revision), 10)
    except TimeoutError:
        result = "native_read_has_no_response_deadline"
    assert result is False
    assert workspace.lease_last_owner_contact_at == before


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_poll_survives_cancelled_native_sqlite_read(monkeypatch, tmp_path, caplog):
    entered, release = Event(), Event()
    guard_seconds = 10.125  # it ends a hang only; the value marks the observation's own deadline
    deadlines, real_timeout = [], asyncio.timeout

    def recorded_timeout(delay):
        deadline = real_timeout(delay)
        if delay == guard_seconds:
            deadlines.append(deadline)
        return deadline

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'contact.db'}")

    def delayed_read():
        entered.set()
        release.wait(guard_seconds)
        return 1

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection, _record):
        configure_sqlite_connection(connection)
        connection.create_function("delayed_native_read", 0, delayed_read)

    async def cancel_the_running_query():
        assert await asyncio.to_thread(entered.wait, guard_seconds)
        # The deadline passes only now: a slow connection setup cannot use it up before the query runs.
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0.35)
        release.set()

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with sessions() as db:
            scope, item, workspace, revision, slot, *_ = await native_fixture(db, monkeypatch, tmp_path)
            before = workspace.lease_last_owner_contact_at
            item_id = item.id
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                             .values(status_note="staged before native observation"))

            async def observe(reader, *_args, **_kwargs):
                await reader.execute(text("SELECT delayed_native_read()"))
                return {}

            monkeypatch.setattr(native, "_NATIVE_RESPONSE_SECONDS", guard_seconds)
            monkeypatch.setattr(asyncio, "timeout", recorded_timeout)
            monkeypatch.setattr(native.activity, "observe_private_team", observe)
            complete_query = asyncio.create_task(cancel_the_running_query())
            try:
                # The real continuation monitor refreshes the item and lease on
                # its poll session immediately after the timed-out observation.
                await github_dispatch_service.monitor_continuation(db, scope, [slot])
                await db.refresh(workspace)
                await db.refresh(revision)
                assert workspace.lease_last_owner_contact_at == before
                assert revision.status == "active"
                await db.commit()
            finally:
                await complete_query
        async with sessions() as verification_db:
            saved = await verification_db.get(GithubWorkItem, item_id)
            assert saved.status_note == "staged before native observation"
    finally:
        release.set()
        await engine.dispose()

    failures = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("native_team_observation_failed")]
    assert len(failures) == 1
    assert "error_type=TimeoutError" in failures[0]
    assert "delayed_native_read" not in failures[0]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_poll_observation_propagates_external_cancellation(db, monkeypatch, caplog):
    started = asyncio.Event()

    async def observe(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    task = asyncio.create_task(native.activity.observe_poll_team(db, 1, timeout=2, source="owner_contact"))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert await db.scalar(text("SELECT 1")) == 1
    assert not any("native_team_observation_failed" in record.getMessage() for record in caplog.records)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_poll_observation_saves_identity_without_waiting_on_its_writer(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'writer.db'}")
    discovered_id = "00000000-0000-4000-8000-000000000146"

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection, _record):
        configure_sqlite_connection(connection, busy_timeout_ms=1500)

    def observe(*_args, provenance):
        provenance["discovered_session_id"] = discovered_id
        return observed_work("idle", "no_native_event", None, None, None)

    monkeypatch.setattr(native.activity, "_observe", observe)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with sessions() as db:
            scope, item = await scope_and_item(db)
            slot = AgentTeamSlot(preset_id=scope.preset_id, position=0, display_name="Owner",
                                 provider="codex-cli", launch_mode="plain", repo_id="fixture",
                                 repo_name="fixture", repo_path=str(tmp_path))
            db.add(slot)
            await db.commit()
            item_id, slot_id = item.id, slot.id
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                             .values(status_note="pending poll write"))

            # The long limit ends a hang only. A write on a second session fails after the busy timeout.
            observed = await native.activity.observe_poll_team(db, scope.preset_id, timeout=10,
                                                               source="owner_contact")
            assert observed[slot_id].reason == "no_native_event"
            await db.refresh(slot)
            assert slot.launch_options == {"session_id": discovered_id, "use_last": False}
            async with sessions() as reader:  # The writer is still held: nothing is committed yet.
                assert (await reader.get(GithubWorkItem, item_id)).status_note != "pending poll write"
                assert (await reader.get(AgentTeamSlot, slot_id)).launch_mode == "plain"
            await db.commit()
        async with sessions() as reader:
            saved_item = await reader.get(GithubWorkItem, item_id)
            saved_slot = await reader.get(AgentTeamSlot, slot_id)
            assert saved_item.status_note == "pending poll write"
            assert saved_slot.launch_mode == "resume"
            assert saved_slot.launch_options["session_id"] == discovered_id
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_poll_observation_logs_error_type_without_error_text(db, monkeypatch, caplog):
    async def observe(*_args, **_kwargs):
        raise SQLAlchemyError("synthetic driver text includes /private/factory.db")

    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    assert await native.activity.observe_poll_team(db, 1, timeout=2, source="owner_contact") is None
    assert await db.scalar(text("SELECT 1")) == 1
    messages = [record.getMessage() for record in caplog.records if "native_team_observation_failed" in record.message]
    assert messages == ["native_team_observation_failed source=owner_contact error_type=SQLAlchemyError"]
    assert "/private/factory.db" not in caplog.text


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_unavailable_poll_observation_starts_the_existing_gap_wait(db, monkeypatch, tmp_path):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause

    scope, item, _workspace, revision, *_ = await observation_fixture(db, monkeypatch, tmp_path)

    async def observe(*_args, **_kwargs):
        raise TimeoutError()

    monkeypatch.setattr(native.activity, "observe_private_team", observe)
    assert await pause.handle_observation_gap(db, scope, item)
    wait = await db.scalar(select(GithubOwnerObservationPause).where(
        GithubOwnerObservationPause.work_item_id == item.id))
    assert wait.status == "waiting"
    assert item.dispatch_status == "dispatched" and revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_monitor_discards_changed_context_after_native_await(tmp_path_factory):
    cases = ('policy', 'terminal', 'revision')
    for race in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_continuation_monitor_discards_changed_context_after_native_await(
                    db, monkeypatch, tmp_path, race,
                )


async def _check_continuation_monitor_discards_changed_context_after_native_await(db, monkeypatch, tmp_path, race):
    scope, item, workspace, revision, slot, _member, _session, _observed = await native_fixture(db, monkeypatch, tmp_path)
    old = datetime.utcnow() - timedelta(minutes=16)
    item.continuation_activated_at = old
    workspace.lease_last_owner_contact_at = old
    await db.commit()
    async def renew(*_args, **_kwargs):
        if race == "policy":
            value = FactoryDeliveryPolicy(owner_contact="native", owner_idle_seconds=3600).model_dump()
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(
                delivery_policy=value, delivery_policy_revision=3).execution_options(synchronize_session=False))
        elif race == "terminal":
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(
                dispatch_status="completed").execution_options(synchronize_session=False))
        else:
            await db.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id).values(
                status="superseded").execution_options(synchronize_session=False))
        await db.commit()
        return False
    notices = []
    async def notice(*_args, **_kwargs):
        notices.append(True)
    monkeypatch.setattr(native, "renew_native_owner_contact", renew)
    monkeypatch.setattr(github_dispatch_service, "notify_owner", notice)
    await github_dispatch_service.monitor_continuation(db, scope, [slot])
    await db.refresh(item)
    assert notices == [] and item.continuation_nudged_at is None
    assert item.dispatch_status != "escalated" and item.retry_count == 3


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_monitor_discards_changed_context_after_native_await(tmp_path_factory):
    cases = ('policy', 'terminal')
    for race in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_initial_monitor_discards_changed_context_after_native_await(
                    db, monkeypatch, tmp_path, race,
                )


async def _check_initial_monitor_discards_changed_context_after_native_await(db, monkeypatch, tmp_path, race):
    scope, item, workspace, _revision, slot, *_rest = await native_fixture(db, monkeypatch, tmp_path)
    item.active_scope_revision = 0
    item.pr_number = None
    item.dispatched_at = datetime.utcnow() - timedelta(minutes=16)
    item.updated_at = item.dispatched_at
    item.ack_received_at = item.dispatched_at
    workspace.lease_last_owner_contact_at = item.dispatched_at
    await db.commit()
    async def brief(*_args):
        return True
    async def renew(*_args, **_kwargs):
        values = ({"delivery_policy": FactoryDeliveryPolicy(owner_contact="native", owner_idle_seconds=3600).model_dump(),
                   "delivery_policy_revision": 3} if race == "policy" else {"dispatch_status": "completed"})
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(**values)
                         .execution_options(synchronize_session=False))
        await db.commit()
        return False
    notices = []
    async def notice(*_args, **_kwargs):
        notices.append(True)
    monkeypatch.setattr(native, "renew_native_owner_contact", renew)
    monkeypatch.setattr(github_dispatch_service, "_brief_delivered", brief)
    monkeypatch.setattr(github_dispatch_service, "_nudge_owner_for_progress", notice)
    await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id: "ready"})
    await db.refresh(item)
    assert notices == [] and item.last_nudge_at is None and item.dispatch_status != "escalated"


async def observation_fixture(db, monkeypatch, tmp_path, initial=False):
    from app.models.database import GithubApprovalRequest
    from app.services import owner_observation_pause as pause
    rows = await native_fixture(db, monkeypatch, tmp_path)
    scope, item, workspace, revision, slot, member, session, observed = rows
    now = datetime.utcnow()
    scope.continuation_enabled = True
    item.delivery_policy = FactoryDeliveryPolicy(owner_contact="native", owner_idle_seconds=60,
        owner_nudge_grace_seconds=30, owner_observation_wait_seconds=30,
        owner_observation_resume_seconds=60).model_dump()
    approval = GithubApprovalRequest(work_item_id=item.id, request_kind="initial_plan" if initial else "continuation",
        dispatch_nonce=item.dispatch_nonce, approval_round=1, owner_member_id=member.id,
        leader_member_id=member.id, request_fingerprint="fixture", status="approved", decided_at=now)
    db.add(approval)
    await db.flush()
    if initial:
        item.active_scope_revision = 0
        item.pr_number = None
        item.dispatched_at = now - timedelta(minutes=5)
        item.ack_received_at = now - timedelta(minutes=4)
        item.updated_at = item.dispatched_at
        item.last_nudge_at = now - timedelta(minutes=2)
    else:
        revision.approved_at = now - timedelta(minutes=4)
        revision.delivered_at = now - timedelta(minutes=3)
        revision.approval_request_id = approval.id
        approval.scope_revision_id = revision.id
        item.continuation_activated_at = now - timedelta(minutes=5)
        item.continuation_nudged_at = now - timedelta(minutes=2)
    workspace.lease_last_owner_contact_at = now - timedelta(minutes=5)
    observed.state = "unknown"
    observed.reason = "observation_unavailable"
    observed.identity = None
    observed.binding_identity = None
    monkeypatch.setattr(pause, "_process_identity", lambda *_args: "fixture-start")
    async def notice(*_args, **_kwargs):
        return None
    monkeypatch.setattr(github_dispatch_service, "notify_team", notice)
    monkeypatch.setattr(github_dispatch_service, "_brief_delivered", lambda *_args: asyncio.sleep(0, result=True))
    await db.commit()
    return rows


@pytest.mark.parametrize(
    ("case", "handled"),
    [
        ("other_policy", False),
        ("unbound_owner", False),
        ("known_observation", False),
        ("ended_wait", False),
        ("different_wait_authority", False),
        ("missing_nudge", True),
        ("changed_item", True),
        ("changed_authority", True),
        ("unexpected_error", None),
    ],
)
@pytest.mark.asyncio
async def test_observation_gap_releases_writer_before_return(monkeypatch, tmp_path, case, handled):
    from app.services import owner_observation_pause as pause

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'observation.db'}")
    event.listen(engine.sync_engine, "connect", lambda conn, _: configure_sqlite_connection(conn, busy_timeout_ms=50))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            scope, item, _workspace, _revision, slot, *_rest, observed = await observation_fixture(
                db, monkeypatch, tmp_path,
            )
            item_id = item.id
            if case == "other_policy":
                item.delivery_policy = FactoryDeliveryPolicy(owner_contact="native").model_dump()
            elif case == "unbound_owner":
                def unbound(*_args):
                    raise ValueError("fixture owner unavailable")

                monkeypatch.setattr(pause, "_process_identity", unbound)
            elif case == "known_observation":
                observed.state = "idle"
            elif case in {"ended_wait", "different_wait_authority"}:
                authority, *_ = await pause.bound_authority(db, scope, item)
                db.add(GithubOwnerObservationPause(
                    work_item_id=item_id, wait_key=pause.observation_wait_key(item),
                    authority_sha256=authority if case == "ended_wait" else "stale",
                    status="ended" if case == "ended_wait" else "waiting",
                    deadline=datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=30),
                ))
            elif case == "missing_nudge":
                item.continuation_nudged_at = None
            elif case == "changed_item":
                async def observe(*_args, **_kwargs):
                    async with sessions.begin() as writer:
                        await writer.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(
                            dispatch_status="completed"))
                    return {slot.id: observed}

                monkeypatch.setattr(pause.activity, "observe_poll_team", observe)
            else:
                bound_authority = pause.bound_authority
                calls = 0

                async def bound(*args):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return await bound_authority(*args)
                    if case == "unexpected_error":
                        raise RuntimeError("fixture surprise under the write lock")
                    _, workspace, session = await bound_authority(*args)
                    return "changed", workspace, session

                monkeypatch.setattr(pause, "bound_authority", bound)
            await db.commit()

            if handled is None:
                with pytest.raises(RuntimeError, match="fixture surprise"):
                    await pause.handle_observation_gap(db, scope, item)
            else:
                assert await pause.handle_observation_gap(db, scope, item) is handled
                assert item.id == item_id

            # Keep the first session open and never clean it up for the code under test.
            # SQLite refuses this write after a short busy timeout if the previous lock survived.
            async with sessions.begin() as writer:
                result = await writer.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(
                    status_note="second writer finished"))
                assert result.rowcount == 1
        async with sessions() as reader:
            item = await reader.get(GithubWorkItem, item_id)
            assert item.status_note == "second writer finished"
            assert item.dispatch_status == ("completed" if case == "changed_item" else "dispatched")
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.asyncio
async def test_both_monitors_preserve_approval_through_bounded_observation_wait_and_pause(db, monkeypatch, tmp_path, initial):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope, item, workspace, revision, slot, *_ = await observation_fixture(db, monkeypatch, tmp_path, initial)
    async def poll():
        if initial:
            await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id:"ready"})
        else:
            await github_dispatch_service.monitor_continuation(db, scope, [slot])
    contact = workspace.lease_last_owner_contact_at
    protected = (item.dispatch_nonce, item.active_scope_revision, item.retry_count, revision.status,
                 revision.acknowledged_at, revision.allowed_commands, revision.failed_head_count, workspace.lease_token)
    await poll()
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    assert record.status == "waiting" and item.dispatch_status == "dispatched"
    assert workspace.lease_last_owner_contact_at == contact
    record.deadline = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    await poll()
    await db.refresh(item)
    await db.refresh(revision)
    assert record.status == "paused" and item.escalation_reason == pause.REASON
    assert (item.dispatch_nonce, item.active_scope_revision, item.retry_count, revision.status,
            revision.acknowledged_at, revision.allowed_commands, revision.failed_head_count, workspace.lease_token) == protected
    assert record.notice_status == "sent"


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.asyncio
async def test_monitors_end_expired_waits_that_never_become_paused(db, monkeypatch, tmp_path, initial):
    from app.services import owner_observation_pause as pause

    scope, item, workspace, _revision, slot, *_ = await observation_fixture(db, monkeypatch, tmp_path, initial)
    assert await pause.handle_observation_gap(db, scope, item)
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    now = datetime.utcnow()
    record.deadline = now - timedelta(seconds=1)
    if initial:
        item.last_nudge_at = now
    else:
        item.continuation_nudged_at = now
    workspace.lease_last_owner_contact_at = now
    await db.commit()

    if initial:
        await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id: "ready"})
    else:
        await github_dispatch_service.monitor_continuation(db, scope, [slot])
    await db.commit()
    await db.refresh(record)
    assert record.status == "ended" and record.paused_at is None
    assert item.dispatch_status == "dispatched"
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "observation_wait_ended"))
    assert event.action_outcome == "expired"


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.asyncio
async def test_current_expired_wait_survives_a_failed_read_and_then_pauses(db, monkeypatch, tmp_path, initial):
    from app.services import owner_observation_pause as pause

    scope, item, _workspace, _revision, slot, *_ = await observation_fixture(db, monkeypatch, tmp_path, initial)

    async def poll():
        if initial:
            await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id: "ready"})
        else:
            await github_dispatch_service.monitor_continuation(db, scope, [slot])

    await poll()
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()

    observe = native.activity.observe_poll_team
    async def fail_gap_observation(*args, **kwargs):
        if kwargs.get("source") == "owner_observation_gap":
            raise OSError("fixture: observation read failed")
        return await observe(*args, **kwargs)

    with monkeypatch.context() as failed:
        failed.setattr(native.activity, "observe_poll_team", fail_gap_observation)
        await poll()
        await db.refresh(record)
        assert record.status == "waiting" and item.dispatch_status == "dispatched"

    await poll()
    await db.refresh(record)
    assert record.status == "paused" and item.escalation_reason == pause.REASON


@pytest.mark.invariant
@pytest.mark.parametrize("initial", [False, True], ids=["continuation", "initial"])
@pytest.mark.asyncio
async def test_idle_escalation_retires_current_expired_observation_wait(db, monkeypatch, tmp_path, initial):
    from app.services import owner_observation_pause as pause

    scope, item, _, _, slot, _, _, observed = await observation_fixture(db, monkeypatch, tmp_path, initial)
    assert await pause.handle_observation_gap(db, scope, item)
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    assert record.status == "waiting"
    record.deadline = datetime.utcnow() - timedelta(seconds=1)
    observed.state = "idle"
    observed.reason = "native_turn_completed"
    await db.commit()

    if initial:
        await github_dispatch_service.monitor_dispatched(db, scope, [slot], wake_state_by_slot={slot.id: "ready"})
    else:
        await github_dispatch_service.monitor_continuation(db, scope, [slot])
    await db.commit()
    await db.refresh(record)

    assert item.dispatch_status == "escalated" and item.escalation_reason == "owner_idle_timeout"
    assert record.wait_key == pause.observation_wait_key(item)
    assert record.status == "ended" and record.paused_at is None
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "observation_wait_ended"))
    assert event.action_outcome == "expired"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_expired_observation_wait_cleanup_respects_scope_and_revision(db):
    from app.services import owner_observation_pause as pause

    scope, scoped_initial = await scope_and_item(db, "initial", dispatch_status="verifying")
    _, outside_scope = await scope_and_item(db, "outside", dispatch_status="verifying")
    scoped_continuation = GithubWorkItem(
        scope_id=scope.id, issue_number=2, issue_title="Continuation", issue_url="https://example.test/2",
        github_updated_at=datetime.utcnow(), dispatch_status="verifying", active_scope_revision=1,
    )
    db.add(scoped_continuation)
    await db.flush()
    now = datetime.utcnow()
    records = [GithubOwnerObservationPause(work_item_id=item.id, wait_key=f"fixture-{item.id}",
                                          authority_sha256="fixture", deadline=now - timedelta(seconds=1))
               for item in (scoped_initial, outside_scope, scoped_continuation)]
    db.add_all(records)
    await db.commit()

    await pause.expire_waiting_observations(db, scope.id, GithubWorkItem.active_scope_revision == 0, now=now)
    await db.commit()
    for record in records:
        await db.refresh(record)
    assert [record.status for record in records] == ["ended", "waiting", "waiting"]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('stale_session', 'new_generation', 'dead', 'mismatch'), id="owner_lifetime"),
    pytest.param(('idle',), id="idle"),
    pytest.param(('unapproved',), id="missing_approval"),
    pytest.param(('policy_disabled',), id="disabled_policy"),
])
async def test_observation_wait_refuses_unproved_or_changed_owner(tmp_path_factory, cases):
    for change in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_observation_wait_refuses_unproved_or_changed_owner(db, monkeypatch, tmp_path, change)


async def _check_observation_wait_refuses_unproved_or_changed_owner(db, monkeypatch, tmp_path, change):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope, item, workspace, revision, _slot, _member, session, observed = await observation_fixture(db, monkeypatch, tmp_path)
    if change == "stale_session":
        session.last_seen_at = datetime.utcnow() - timedelta(hours=1)
    elif change == "new_generation":
        session.bound_pane_proc_start = "replacement"
    elif change == "dead":
        def dead(*_args):
            raise ProcessLookupError()
        monkeypatch.setattr(pause, "_process_identity", dead)
    elif change == "idle":
        observed.state = "idle"
    elif change == "mismatch":
        observed.reason = "session_mismatch"
    elif change == "unapproved":
        revision.approved_at = None
    else:
        item.delivery_policy = FactoryDeliveryPolicy(owner_contact="native").model_dump()
    await db.commit()
    assert not await pause.handle_observation_gap(db, scope, item)
    assert (await db.scalars(select(GithubOwnerObservationPause))).all() == []
    assert item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recorded_resume_preserves_scope_contact_budgets_and_exact_replay(db, monkeypatch, tmp_path):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope, item, workspace, revision, *_ = await observation_fixture(db, monkeypatch, tmp_path)
    assert await pause.handle_observation_gap(db, scope, item)
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    assert await pause.handle_observation_gap(db, scope, item)
    protected = (revision.status, revision.acknowledged_at, revision.approval_request_id,
                 revision.allowed_paths, revision.allowed_commands, revision.max_failed_heads,
                 revision.failed_head_count, item.retry_count, workspace.lease_last_owner_contact_at)
    assert (await pause.resume_observation_pause(db,item,scope,record.id,"Inspect complete"))["status"] == "resumed"
    assert item.dispatch_status == "dispatched" and item.escalation_reason is None
    assert (revision.status, revision.acknowledged_at, revision.approval_request_id,
            revision.allowed_paths, revision.allowed_commands, revision.max_failed_heads,
            revision.failed_head_count, item.retry_count, workspace.lease_last_owner_contact_at) == protected
    assert (await pause.resume_observation_pause(db,item,scope,record.id,"Inspect complete"))["status"] == "already_resumed"
    with pytest.raises(ValueError, match="replay_conflict"):
        await pause.resume_observation_pause(db,item,scope,record.id,"Changed reason")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_resume_uses_only_grace_with_no_new_owner_progress(db,monkeypatch,tmp_path):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    import app.services.github_dispatch_service as dispatch_module
    scope,item,workspace,_revision,slot,*_=await observation_fixture(db,monkeypatch,tmp_path,initial=True)
    original=datetime.utcnow()-timedelta(hours=4)
    item.dispatched_at=original;item.updated_at=original
    workspace.lease_last_owner_contact_at=original
    item.delivery_policy=dict(item.delivery_policy,owner_idle_seconds=3600)
    await db.commit()
    assert await pause.handle_observation_gap(db,scope,item)
    record=(await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline=datetime.utcnow()-timedelta(seconds=1);await db.commit()
    assert await pause.handle_observation_gap(db,scope,item)
    assert (await pause.resume_observation_pause(db,item,scope,record.id,'Inspect complete'))['status']=='resumed'
    resumed=record.resumed_at
    class Later(datetime):
        @classmethod
        def utcnow(cls): return resumed+timedelta(seconds=31)
        @classmethod
        def now(cls,tz=None):
            value=resumed+timedelta(seconds=31)
            return value.replace(tzinfo=timezone.utc).astimezone(tz) if tz else value
    monkeypatch.setattr(dispatch_module,'datetime',Later)
    monkeypatch.setattr(pause,'datetime',Later)
    await github_dispatch_service.monitor_dispatched(db,scope,[slot],wake_state_by_slot={slot.id:'ready'})
    records=list((await db.scalars(select(GithubOwnerObservationPause).order_by(GithubOwnerObservationPause.id))).all())
    assert len(records)==2 and records[-1].status=='waiting'
    assert item.dispatched_at==original and workspace.lease_last_owner_contact_at==original
    assert item.retry_count==3 and item.active_scope_revision==0


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('unapproved', 'missing_ack'), id="approval"),
    pytest.param(('handoff', 'revision'), id="changed_context"),
    pytest.param(('competing_generation', 'competing_stopped', 'competing_denied'), id="competing_owner"),
    pytest.param(('slot_cwd', 'unchanged'), id="bound_owner"),
])
async def test_maintenance_reuses_actual_database_approval_and_ack_guards(tmp_path_factory, cases):
    for change in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            await _check_maintenance_reuses_actual_database_approval_and_ack_guards(monkeypatch, tmp_path, change)


async def _check_maintenance_reuses_actual_database_approval_and_ack_guards(monkeypatch, tmp_path, change):
    from pathlib import Path
    from sqlalchemy.ext.asyncio import create_async_engine,AsyncSession
    from app.database import Base
    from app.models.database import GithubApprovalRequest
    from app.services.maintenance_operations import Maintenance,InstallationProfile
    database=tmp_path/'owner.sqlite'
    engine=create_async_engine('sqlite+aiosqlite:///'+str(database))
    try:
        async with engine.begin() as connection: await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine,expire_on_commit=False) as db:
            scope,item,workspace,revision,slot,member,session,*_=await observation_fixture(db,monkeypatch,tmp_path,initial=change=='missing_ack')
            if change=='unapproved':
                request=(await db.scalars(select(GithubApprovalRequest))).one();request.status='pending'
            elif change=='missing_ack': item.ack_received_at=None
            elif change=='handoff': item.handoff_state='pending'
            elif change=='revision': revision.status='superseded'
            elif change=='slot_cwd': session.cwd=str(tmp_path/'slot')
            elif change in {'competing_generation','competing_stopped','competing_denied'}:
                if change != 'competing_generation':
                    from app.services import agent_activity_service as activity
                    original=activity._process
                    def observed(pid):
                        if pid==session.pid+1:
                            if change=='competing_denied': raise PermissionError('synthetic process observation denied')
                            return 'T','competing-start'
                        return original(pid)
                    monkeypatch.setattr(activity,'_process',observed)
                    monkeypatch.setattr('app.services.owner_observation_pause.process_is_confirmed_dead',lambda _pid:False)
                db.add(MailAgentSession(member_id=member.id,provider=slot.provider,source='mcp',session_key='competing',
                    pid=session.pid+1,cwd=session.cwd,team_slot_id=slot.id,team_preset_id=scope.preset_id,
                    bound_pane_pid=session.bound_pane_pid,bound_pane_proc_start=session.bound_pane_proc_start,
                    capability_token_hash='other-fixture-hash'))
            await db.commit()
            profile=InstallationProfile(controller=str(tmp_path/'controller'),database=str(database),
                operator_env=str(tmp_path/'operator.env'),api_url='http://127.0.0.1:8000/api/v1',service='fixture.service',
                supervisor_unit='fixture.timer',supervisor_state=str(tmp_path/'supervisor.json'),state_dir=str(tmp_path/'state'),
                hold_files=[str(tmp_path/'HOLD')],arming_file=str(tmp_path/'armed'),github_user='fixture',workspace_user='fixture',
                protected_files=['private.env'])
            service=Maintenance(profile)
            call=lambda: service.approved_owner({'id':item.id},{'id':workspace.id})
            if change in {'unchanged','slot_cwd'}:
                result=await asyncio.to_thread(call)
                assert result['workspace_id']==workspace.id and result['generation']==session.id
            else:
                with pytest.raises(ValueError): await asyncio.to_thread(call)
            assert not Path(profile.controller).exists()
    finally: await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_cwd_owner_gets_template_and_upgrade_accepts_checkpoint(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from app.database import Base
    from app.models.database import MailMessage
    from app.services.maintenance_operations import Maintenance
    from tests.agent_teams.test_maintenance_operations import configured_upgrade, read_json
    service, request = configured_upgrade(tmp_path)
    engine = create_async_engine('sqlite+aiosqlite:///'+service.profile.database)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            scope, item, workspace, _revision, slot, member, session, *_ = await observation_fixture(db, monkeypatch, tmp_path)
            pid = os.getpid()
            start = Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
            session.cwd = str(tmp_path/'slot')
            session.pid = session.bound_pane_pid = workspace.leased_owner_pid = pid
            session.bound_pane_proc_start = workspace.leased_owner_proc_start = start
            workspace.path = str(tmp_path/'dispatch')
            binding = (await db.scalars(select(AgentPaneBinding))).one()
            binding.pane_pid, binding.pane_proc_start = pid, start
            await db.commit()
            old_rows = service.rows
            def rows(query, values=()):
                if any(name in query for name in ('github_work_items','github_workspaces','mail_','agent_pane_bindings','agent_team_slots')):
                    return Maintenance.rows(service, query, values)
                return old_rows(query, values)
            monkeypatch.setattr(service, 'rows', rows)
            monkeypatch.setattr(service, 'approved_owner', lambda *args: Maintenance.approved_owner(service, *args))
            monkeypatch.setattr(service, 'bindings', lambda slot_id=None: Maintenance.bindings(service, slot_id))
            monkeypatch.setattr(service, 'generations', lambda slot_id=None: Maintenance.generations(service, slot_id))
            monkeypatch.setattr(service, 'authority', lambda **kwargs: Maintenance.authority(service, **kwargs))
            template = await asyncio.to_thread(service.checkpoint_templates, request)
            assert template['status'] == 'template_requires_owner_confirmation'
            assert len(template['payloads']) == 1
            payload = template['payloads'][0]
            assert payload['work_item_id'] == item.id and payload['hold_until_release']
            message = MailMessage(sender_member_id=member.id, body_markdown=json.dumps(payload))
            db.add(message)
            await db.commit()
            request = request.model_copy(update={'checkpoint_messages':{str(item.id):message.id}})
            await asyncio.to_thread(service.upgrade, request)
            record = read_json(Path(service.profile.state_dir)/'maintenance/upgrade-1.json')
            assert record['status'] == 'deployed_paused' and record['authority_preserved']
            assert record['checkpoints'] == [{'message':message.id,'member':member.id,'generation':session.id}]
            await db.refresh(workspace)
            assert workspace.leased_item_id == item.id and workspace.lease_token == 'fixture-lease'
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('commands', 'budget'), id="changed_approval"),
    pytest.param(('nonce', 'generation', 'lease'), id="changed_attempt"),
    pytest.param(('expired',), id="expired"),
    pytest.param(('unrelated_reason',), id="unrelated_reason"),
])
async def test_recorded_resume_refuses_changed_or_expired_authority(tmp_path_factory, cases):
    for change in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_recorded_resume_refuses_changed_or_expired_authority(db, monkeypatch, tmp_path, change)


async def _check_recorded_resume_refuses_changed_or_expired_authority(db, monkeypatch, tmp_path, change):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope, item, workspace, revision, _slot, _member, session, _observed = await observation_fixture(db, monkeypatch, tmp_path)
    await pause.handle_observation_gap(db, scope, item)
    record = (await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    await pause.handle_observation_gap(db, scope, item)
    if change == "commands": revision.allowed_commands = ["different"]
    elif change == "budget": revision.max_failed_heads = 10
    elif change == "nonce": item.dispatch_nonce = "changed"
    elif change == "generation": session.capability_token_hash = "changed"
    elif change == "lease": workspace.lease_token = "changed"
    elif change == "expired": record.resume_deadline = datetime.utcnow() - timedelta(seconds=1)
    else: item.escalation_reason = "abandoned_by_operator"
    await db.commit()
    with pytest.raises(ValueError):
        await pause.resume_observation_pause(db,item,scope,record.id,"Inspect complete")
    await db.rollback()
    await db.refresh(item)
    assert item.dispatch_status == "escalated"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_observation_pause_does_not_overwrite_context_changed_during_read(db, monkeypatch, tmp_path):
    from app.services import owner_observation_pause as pause
    scope,item,_workspace,revision,slot,*_ = await observation_fixture(db,monkeypatch,tmp_path)
    async def changed(*_args, **_kwargs):
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(dispatch_status="completed"))
        await db.commit()
        return {slot.id:observed_work("unknown","observation_unavailable",None,None,None)}
    monkeypatch.setattr(pause.activity,"observe_private_team",changed)
    await github_dispatch_service.monitor_continuation(db,scope,[slot])
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "completed" and revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_pause_routes_require_operator_and_exclude_private_context(db,monkeypatch,tmp_path):
    from fastapi import FastAPI
    import httpx
    from app.api.v1.router import router
    from app.database import get_db
    from app.config import settings
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope,item,*_ = await observation_fixture(db,monkeypatch,tmp_path)
    await pause.handle_observation_gap(db,scope,item)
    record=(await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline=datetime.utcnow()-timedelta(seconds=1);await db.commit()
    await pause.handle_observation_gap(db,scope,item)
    app = FastAPI()
    app.include_router(router, prefix=settings.api_v1_prefix)
    async def fixture_db(): yield db
    app.dependency_overrides[get_db]=fixture_db
    monkeypatch.setattr(settings,'operator_token','fixture-operator')
    preset_id,item_id=scope.preset_id,item.id
    root = '/api/v1/agent-teams/presets'
    url = f'{root}/{preset_id}/work-items/{item_id}'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        assert (await client.get(url+'/observation-pauses')).status_code==401
        headers={'X-Synth-City-Operator-Token':'fixture-operator'}
        observed=await client.get(url+'/observation-pauses',headers=headers)
        assert observed.status_code==200 and observed.json()['pauses'][0]['status']=='paused'
        assert all(value not in observed.text for value in ('fixture-lease','fixture-hash','authority_sha256','wait_key'))
        body={'pause_id':record.id,'reason':'Inspect complete'}
        assert (await client.post(url+'/resume-observation',json=body)).status_code==401
        result=await client.post(url+'/resume-observation',json=body,headers=headers)
        assert result.status_code==200 and result.json()['status']=='resumed'
        assert (await client.post(url+'/resume-observation',json=body,headers=headers)).json()['status']=='already_resumed'
        assert (await client.post(url+'/resume-observation',json=body|{'reason':'changed'},headers=headers)).status_code==409
        assert (await client.get(f'{root}/{preset_id+1}/work-items/{item_id}/observation-pauses',headers=headers)).status_code==404


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_integration_failure_route_retains_approval_budget_and_rejects_conflicting_replay(db,monkeypatch,tmp_path):
    from fastapi import FastAPI
    import httpx
    from app.api.v1.router import router
    from app.database import get_db
    from app.config import settings
    scope,item,_workspace,revision,*_ = await observation_fixture(db,monkeypatch,tmp_path)
    protected=(revision.status,revision.approval_request_id,revision.acknowledged_at,revision.max_failed_heads,revision.failed_head_count,item.retry_count)
    app = FastAPI()
    app.include_router(router, prefix=settings.api_v1_prefix)
    async def fixture_db(): yield db
    app.dependency_overrides[get_db]=fixture_db
    monkeypatch.setattr(settings,'operator_token','fixture-operator')
    url = f'/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/integration-outcome'
    body={'operation_id':'fixture-update','expected_dispatch_nonce':item.dispatch_nonce,
          'expected_scope_revision':item.active_scope_revision,'expected_owner_slot':item.owner_slot_id,'outcome':'needs_coordination'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        assert (await client.post(url,json=body)).status_code==401
        headers={'X-Synth-City-Operator-Token':'fixture-operator'}
        assert (await client.post(url,json=body|{'expected_dispatch_nonce':'stale'},headers=headers)).status_code==409
        result=await client.post(url,json=body,headers=headers)
        assert result.status_code==200 and result.json()['status']=='recorded'
        assert (await client.post(url,json=body,headers=headers)).json()['status']=='already_recorded'
        assert (await client.post(url,json=body|{'outcome':'completed'},headers=headers)).status_code==409
    await db.refresh(item);await db.refresh(revision)
    assert item.escalation_reason=='integration_update_conflict'
    assert (revision.status,revision.approval_request_id,revision.acknowledged_at,revision.max_failed_heads,revision.failed_head_count,item.retry_count)==protected


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_failed_pause_notice_does_not_undo_the_committed_pause(db,monkeypatch,tmp_path):
    from app.models.database import GithubOwnerObservationPause
    from app.services import owner_observation_pause as pause
    scope,item,*_ = await observation_fixture(db,monkeypatch,tmp_path)
    await pause.handle_observation_gap(db,scope,item)
    record=(await db.scalars(select(GithubOwnerObservationPause))).one()
    record.deadline=datetime.utcnow()-timedelta(seconds=1);await db.commit()
    async def fail(*_args,**_kwargs): raise OSError('synthetic unavailable notice')
    monkeypatch.setattr(github_dispatch_service,'notify_team',fail)
    assert await pause.handle_observation_gap(db,scope,item)
    assert item.dispatch_status=='escalated' and record.status=='paused' and record.notice_status=='uncertain'
