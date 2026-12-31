"""Healthy amendments and submitted-revision exits use disposable authority."""
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import subprocess

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update
from sqlalchemy.sql.dml import Update

from app.api.v1 import agent_mail
from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubApprovalRequest, GithubWorkItem, MailAgentSession, TeamGithubScope,
    GithubHeadReview, GithubWorkspace, MailMessage,
)
from app.models.schemas import MailApprovalRequestCreate, MailDecisionRequest, MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_app_auth_service import GithubAppMintError, github_app_auth_service
from app.services.github_client import GithubClientResponseError, GithubCommitSnapshot, GithubTreeEntry, github_client
from app.services.github_verification_service import _InitialPlanUnverifiable, github_verification_service
from app.services.initial_path_wait import InitialPathReason
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.github_work_item_projection import _work_item_response
from app.utils import peer_process
from app.database import Base, configure_sqlite_connection
from tests.agent_mail.test_api import _dispatch_approval_fixture
from tests.test_host_time_away import asleep, start_without_database
from tests.agent_teams.test_github_verification_service import (
    _Client, _HoldClient, _implementation_revision, _item, _owner, _scope,
)


@asynccontextmanager
async def _amendment_database(tmp_path, mode=None):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    url = (f"sqlite+aiosqlite:///{tmp_path / 'authority.sqlite'}"
        if mode in {'concurrent', 'concurrent_wal'} else 'sqlite+aiosqlite:///:memory:')
    engine = create_async_engine(url)
    if mode == 'concurrent_wal':
        @event.listens_for(engine.sync_engine, "connect")
        def configure(dbapi_conn, _):
            configure_sqlite_connection(dbapi_conn)

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db(request, tmp_path):
    async with _amendment_database(tmp_path, getattr(request, "param", None)) as session:
        yield session


@asynccontextmanager
async def _amendment_case(tmp_path_factory):
    """Give each row the state that function-scoped fixtures provided."""
    tmp_path = tmp_path_factory.mktemp("amendment")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(github_rate_limit_service, "_observations", OrderedDict())
        async with _amendment_database(tmp_path) as db:
            yield db, tmp_path, monkeypatch


# The setting is on in both cases. Work from before it keeps the old name (#3544).
BRANCHES = {"old_name": "deck/slot-2/issue-1-g1", "factory_name": "deck/3f9a1c/slot-2/issue-1-g1"}


async def _make_healthy_attempt(db, monkeypatch, tmp_path, variant=None):
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_args: True)
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: 999_999)
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", AsyncMock())
    item, members, _tokens = await _dispatch_approval_fixture(db)
    scope = await db.get(TeamGithubScope, item.scope_id)
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    preset.autonomy_enabled = scope.enabled = True
    scope.continuation_enabled = True
    scope.github_auth_mode = "ambient"
    if variant in BRANCHES:
        item.dispatch_head_ref, scope.other_ready_labels = BRANCHES[variant], ["their-ready"]
    repo = tmp_path / "leased"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "src").mkdir()
    (repo / "src/base.py").write_text("BASE = True\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline"], check=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", item.dispatch_head_ref], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()
    scope.repo_path = str(repo)
    workspace = GithubWorkspace(scope_id=scope.id, path=str(repo), leased_item_id=item.id,
        leased_at=datetime.utcnow(), lease_token="synthetic-lease")
    db.add(workspace)
    await db.commit()
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == members[1].id))
    plan_metadata = {"allowed_paths": ["src/base.py"]}
    if variant == "with_companion":
        from app.services import companion_paths
        monkeypatch.setattr(companion_paths, "load_map", lambda: {
            "src/base.py": [{"path": "src/added.py", "kind": "test"}],
        })
    elif variant == "without_paths":
        plan_metadata = {}
    elif variant == "intended_paths":
        plan_metadata = {"intended_paths": ["src/base.py"]}
    response = await agent_mail.request_work_item_approval(MailApprovalRequestCreate(
        work_item_id=item.id, dispatch_nonce=item.dispatch_nonce, summary="Initial closed scope",
        plan_metadata=plan_metadata), session, db)
    approval = await db.get(GithubApprovalRequest, response.id)
    await github_approval_service.decide(db, item, authenticated_leader_member_id=members[0].id,
        decision="approved", reason="Fixture initial decision", request_id=approval.id)
    item.ack_received_at = datetime.utcnow()
    item.ack_approver_member_id = members[0].id
    item.ack_enforcement_epoch = item.ack_approval_round = 1
    await db.commit()
    pull = {"number": 5, "state": "open", "merged_at": None, "draft": True,
        "head": {"sha": head, "ref": item.dispatch_head_ref, "repo": {"full_name": "o/approval"}},
        "base": {"ref": "release/v4.1", "repo": {"full_name": "o/approval"}}}
    monkeypatch.setattr(github_client, "get_pull", AsyncMock(return_value=pull))
    monkeypatch.setattr(github_client, "get_commit_snapshot", AsyncMock(
        return_value=GithubCommitSnapshot(sha=head, tree_sha=tree)))
    return SimpleNamespace(item=item, scope=scope, preset=preset, owner=members[1], leader=members[0],
        workspace=workspace, head=head, tree=tree, pull=pull, repo=repo, approval=approval)


@pytest_asyncio.fixture
async def healthy_attempt(db, monkeypatch, tmp_path, request):
    return await _make_healthy_attempt(db, monkeypatch, tmp_path, getattr(request, "param", None))


def amendment(a, paths=None):
    return dict(authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.item.owner_slot_id,
        dispatch_nonce=a.item.dispatch_nonce, phase="implementation", execution_target="workspace",
        summary="Add bounded regression coverage", allowed_paths=paths or ["src/base.py", "src/added.py"],
        allowed_actions=["edit_tests", "push_pr_head", "request_verification"],
        allowed_commands=["pytest -q"], prohibited_actions=["No live factory"], max_failed_heads=1,
        tool_fallbacks={}, lease_token="synthetic-lease")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_healthy_amendment_before_pr_is_a_new_pending_round_and_replays(db, healthy_attempt):
    a = healthy_attempt
    before = (a.item.dispatch_nonce, a.item.owner_slot_id, a.workspace.lease_token)
    first = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    replay = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    revision, approval, created = first
    assert created and not replay[2]
    assert replay[0].id == revision.id and replay[1].id == approval.id
    assert approval.request_kind == "continuation" and approval.status == "pending"
    assert revision.origin_kind == "scope_amendment"
    assert approval.approval_round == a.item.approval_round_count == 2
    assert revision.baseline_head_sha == a.head and revision.baseline_tree_sha == a.tree
    assert revision.allowed_paths == ["src/added.py", "src/base.py"]
    assert revision.status == "proposed" and a.item.active_scope_revision == 0
    assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None
    assert a.item.pr_number is None
    assert before == (a.item.dispatch_nonce, a.item.owner_slot_id, a.workspace.lease_token)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_added_path_cap_is_enforced_on_unique_normalized_paths(tmp_path_factory):
    for limit, count, allowed in ((16, 16, True), (16, 17, False), (1, 1, True), (1, 2, False)):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_added_path_cap_is_enforced_on_unique_normalized_paths(
                db, healthy_attempt, limit, count, allowed,
            )


async def _assert_added_path_cap_is_enforced_on_unique_normalized_paths(db, healthy_attempt, limit, count, allowed):
    a = healthy_attempt
    a.scope.max_amendment_added_paths = limit
    await db.commit()
    paths = ["src/base.py"] + [f"src/add-{n}.py" for n in range(count)]
    paths += paths  # Duplicate spellings consume no extra path budget.
    if allowed:
        revision, _, _ = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, paths))
        assert len(revision.allowed_paths) == limit + 1
    else:
        with pytest.raises(GithubApprovalError, match="amendment_added_path_limit"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a, paths))
        assert a.item.approval_round_count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("host_held", [False, True])
async def test_amendment_approval_needs_separate_delivered_owner_activation_and_preserves_held_edits(
    db, healthy_attempt, monkeypatch, host_held
):
    a = healthy_attempt
    held = "BASE = 'uncommitted approved-path work'\n"
    (a.repo / "src/base.py").write_text(held)
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision="approved", reason="Reviewed amendment",
        request_id=approval.id)
    assert revision.status == "approved" and a.item.active_scope_revision == 0
    assert a.item.ack_received_at is None and (a.repo / "src/base.py").read_text() == held
    await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
    blocked = host_held
    monkeypatch.setattr(github_dispatch_service, "_host_wait_reason", lambda **_: "queued_low_memory" if blocked else None)
    if host_held:
        _, delivered = await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
        assert not delivered and revision.delivery_message_id is None and revision.status == "approved"
        blocked = False
    await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    if host_held:
        blocked = True
        with pytest.raises(ValueError, match="queued_low_memory"):
            await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
                authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
                dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
        await db.refresh(revision)
        assert revision.status == "approved" and revision.acknowledged_at is None
        blocked = False
        from app.services import factory_audit_service as audit
        record = audit.record_event

        async def late_hold(*args, **kwargs):
            nonlocal blocked
            result = await record(*args, **kwargs)
            if kwargs.get("event_kind") == "continuation_owner_ack":
                blocked = True
            return result

        with monkeypatch.context() as patch:
            patch.setattr(audit, "record_event", late_hold)
            with pytest.raises(ValueError, match="queued_low_memory"):
                await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
                    authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
                    dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
        for row in (revision, a.item, a.scope, a.owner, a.workspace):
            await db.refresh(row)
        assert revision.status == "approved" and a.item.active_scope_revision == 0
        blocked = False
    changed = await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
        authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
        dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    await db.refresh(revision)
    await db.refresh(a.item)
    assert changed and revision.status == "active" and a.item.active_scope_revision == revision.revision
    assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None
    assert a.item.ack_received_at and a.item.ack_approval_round == 2
    await db.refresh(a.workspace)
    assert a.workspace.lease_last_owner_contact_at is not None
    assert (a.repo / "src/base.py").read_text() == held and a.workspace.leased_item_id == a.item.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_amendment_cannot_be_approved_after_local_head_moves(db, healthy_attempt):
    a = healthy_attempt
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    (a.repo / "src/base.py").write_text("BASE = 'new commit'\n")
    subprocess.run(["git", "-C", str(a.repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(a.repo), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-qm", "moved"], check=True)
    with pytest.raises(GithubApprovalError, match="amendment_head_changed"):
        await github_approval_service.decide_continuation(db, a.item,
            authenticated_leader_member_id=a.leader.id, decision="approved", reason="Stale review",
            request_id=approval.id)
    await db.refresh(approval)
    assert approval.status == "pending" and a.item.active_scope_revision == 0


async def initial_path_merge_case(db, a, monkeypatch, *, extra_file=False):
    from app.services import github_head_acceptance_service

    # This fixture exercises the ordinary auto-merge path after a green, accepted head.
    monkeypatch.setattr(github_head_acceptance_service, "gate_note", AsyncMock(return_value=None))
    a.scope.merge_policy = "auto"
    a.item.dispatch_status = "ready_for_review"
    a.item.dispatch_base_ref = "origin/release/v4.1"
    a.item.pr_number = 5
    a.item.last_verified_sha = a.head
    base_tip, common_sha, common_tree = "a" * 40, "b" * 40, "c" * 40
    a.pull["base"]["sha"] = base_tip
    a.pull["draft"] = False
    client = _Client(pull=a.pull, check_runs=green_runs(a.head), combined_status={"state": "success", "statuses": []})
    # The PR already inherited integration.py, and the base tip has moved again. Only the
    # merge base has the right contents for this comparison.
    inherited = GithubTreeEntry("src/integration.py", "100644", "blob", "d" * 40)
    owned = GithubTreeEntry("src/base.py", "100644", "blob", "e" * 40)
    common = {inherited.path: inherited}
    head = {**common, owned.path: owned}
    if extra_file:
        extra = GithubTreeEntry("src/added.py", "100644", "blob", "f" * 40)
        head[extra.path] = extra
    snapshots = {a.head: a.tree, common_sha: common_tree}
    trees = {a.tree: head, common_tree: common}
    client.get_merge_base = AsyncMock(return_value=common_sha)
    client.get_commit_snapshot = AsyncMock(side_effect=lambda _, __, sha, **kw: GithubCommitSnapshot(sha, snapshots[sha]))
    client.get_recursive_tree = AsyncMock(side_effect=lambda _, __, sha, **kw: trees[sha])
    await db.commit()
    return client, base_tip


async def register_initial_pull(db, a, client, monkeypatch, route):
    a.item.pr_number = a.item.last_verified_sha = None
    a.item.dispatch_status = "dispatched"
    client.pull["draft"] = True
    if route == "pr_ready":
        a.scope.github_auth_mode = "app"
        a.scope.github_app_installation_id = 55
        client.pull["user"] = {"login": "deck[bot]"}
        monkeypatch.setattr(settings, "github_app_bot_login", "deck[bot]")
        monkeypatch.setattr(github_app_auth_service, "require_configuration", lambda **kw: None)
        monkeypatch.setattr(github_app_auth_service, "mint_repository_token", AsyncMock(return_value="app-token"))
        client.get_ref = AsyncMock(return_value={"ref": f"refs/heads/{a.item.dispatch_head_ref}"})
        client.list_pulls_for_head = AsyncMock(return_value=[])
        client.create_pull = AsyncMock(return_value=client.pull)
        client.get_pull = AsyncMock(return_value=client.pull)
        await db.commit()
        await github_verification_service.report_pr_ready(
            db, a.item, a.scope, a.item.dispatch_head_ref, a.workspace.lease_token, client)
    else:
        await db.commit()
        await github_verification_service.report_pr_opened(db, a.item, a.scope, client.pull["number"], client)


@pytest.mark.asyncio
async def test_pr_registration_shows_initial_paths_next_to_ci(tmp_path_factory):
    for route, branch in (('pr_opened', None), ('pr_ready', None), ('pr_ready', 'factory_name')):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path, branch)
            await _assert_pr_registration_shows_initial_paths_next_to_ci(
                db, healthy_attempt, monkeypatch, route,
            )


async def _assert_pr_registration_shows_initial_paths_next_to_ci(db, healthy_attempt, monkeypatch, route):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, route)
    await db.refresh(a.item)
    assert a.item.dispatch_status == "verifying"
    assert _work_item_response(a.item, a.scope).status_note == "initial_paths_out_of_scope: 'src/added.py'"
    a.item.status_note = "GitHub checks are still running."
    note = _work_item_response(a.item, a.scope).status_note
    assert "GitHub checks are still running." in note and "src/added.py" in note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("healthy_attempt", ["with_companion"], indirect=True)
async def test_registration_groups_changed_files_by_approved_first_plan(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, base = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    read_tree = client.get_recursive_tree.side_effect
    outside = GithubTreeEntry("src/outside.py", "100644", "blob", "c" * 40)

    def tree_with_outside(owner, repo, sha, **kwargs):
        tree = read_tree(owner, repo, sha, **kwargs)
        return {**tree, outside.path: outside} if sha == a.tree else tree

    client.get_recursive_tree.side_effect = tree_with_outside
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    expected = {
        "head_sha": a.head, "base_sha": base, "in_scope": ["src/base.py"],
        "approved_companions": ["src/added.py"], "outside_scope": ["src/outside.py"],
        "note": "initial_paths_out_of_scope: 'src/outside.py'",
    }
    assert a.item.initial_paths_readiness["comparison"] == expected
    # A record written before comparisons were stored must refresh at the same head.
    a.item.initial_paths_readiness = {"head": a.head, "base": base, "note": expected["note"]}
    await db.commit()
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    assert a.item.initial_paths_readiness["comparison"] == expected


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pr_registration_reports_an_inconclusive_comparison_if_the_pr_changes(tmp_path_factory):
    for side in ('head', 'base'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_pr_registration_reports_an_inconclusive_comparison_if_the_pr_changes(
                db, healthy_attempt, monkeypatch, side,
            )


async def _assert_pr_registration_reports_an_inconclusive_comparison_if_the_pr_changes(
    db, healthy_attempt, monkeypatch, side,
):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    changed = {**client.pull, side: {**client.pull[side], "sha": "f" * 40}}
    client.get_pull = AsyncMock(side_effect=[client.pull, changed])
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    assert _work_item_response(a.item, a.scope).status_note == (
        "initial_paths_inconclusive: the PR changed during the comparison."
    )
    assert a.item.initial_paths_readiness.get("comparison") is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pr_registration_cannot_publish_the_note_after_the_item_head_moves(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    original_pull = client.get_pull

    async def advance_head(*args):
        pull = await original_pull(*args)
        if client.pull_calls == 2:
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == a.item.id)
                             .values(verification_head_sha="1" * 40).execution_options(synchronize_session=False))
            await db.commit()
        return pull

    client.get_pull = advance_head
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    await db.refresh(a.item)
    assert a.item.verification_head_sha == "1" * 40
    assert a.item.initial_paths_readiness is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value", "reason"), [
    ("request_status", "superseded", "the linked Mail request status does not match the approval."),
    ("delivery_key", "different-delivery", "the linked Mail delivery key does not match the approval."),
    ("approval_round", 9, "the linked Mail request names a different approval round."),
    ("summary", "Changed after approval", "the linked Mail request fingerprint does not match the approval."),
])
async def test_pr_registration_shows_why_linked_plan_cannot_be_verified(
    db, healthy_attempt, monkeypatch, field, value, reason,
):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    root = await db.get(MailMessage, a.approval.request_message_id)
    if field in root.payload:
        root.payload = {**root.payload, field: value}
    else:
        setattr(root, field, value)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    assert _work_item_response(a.item, a.scope).status_note == f"initial_paths_inconclusive: {reason}"
    client.get_merge_base.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_retries_an_inconclusive_first_plan_at_the_same_head_and_base(
    db, healthy_attempt, monkeypatch, caplog,
):
    a = healthy_attempt
    client, base = await initial_path_merge_case(db, a, monkeypatch)
    a.item.dispatch_status = "verifying"
    client.pull["draft"] = True
    await db.commit()
    read_groups = github_verification_service._initial_plan_path_groups
    failure = _InitialPlanUnverifiable(InitialPathReason.INITIAL_PATHS_MAIL_MISSING)
    read_count = 0

    async def read_groups_after_transient_failure(db, item):
        nonlocal read_count
        read_count += 1
        if read_count == 1:
            raise failure
        return await read_groups(db, item)

    monkeypatch.setattr(github_verification_service, "_initial_plan_path_groups", read_groups_after_transient_failure)
    await github_verification_service.process_scope(db, a.scope, client=client)

    assert client.merge_calls == 0
    assert a.item.initial_paths_readiness == {"head": a.head, "base": base, "note": failure.note, "comparison": None}
    (record,) = [entry for entry in caplog.records if failure.note in entry.getMessage()]
    assert datetime.fromisoformat(record.args[3]).utcoffset().total_seconds() == 0

    client.pull["draft"] = False
    await github_verification_service.process_scope(db, a.scope, client=client)

    readiness = a.item.initial_paths_readiness
    assert readiness["head"] == a.head and readiness["base"] == base
    assert readiness["note"] is None and readiness["comparison"]["in_scope"] == ["src/base.py"]
    assert a.item.dispatch_status == "merged" and client.merge_head_shas == [a.head]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_keeps_a_conclusive_first_plan_violation_blocked_on_later_polls(
    db, healthy_attempt, monkeypatch,
):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    readiness = a.item.initial_paths_readiness
    assert readiness["comparison"]["outside_scope"] == ["src/added.py"]
    client.pull["draft"] = False

    for _ in range(2):
        await github_verification_service.process_scope(db, a.scope, client=client)
        assert a.item.initial_paths_readiness == readiness
        assert a.item.status_note == "initial_paths_out_of_scope: 'src/added.py'"
        assert a.item.dispatch_status == "ready_for_review" and client.merge_calls == 0

    # One readiness comparison at registration, then one fresh comparison per merge attempt.
    assert client.get_merge_base.await_count == 3


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_work_item_note_hides_readiness_for_an_older_verification_head(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    assert "src/added.py" in _work_item_response(a.item, a.scope).status_note
    a.item.verification_head_sha = "1" * 40
    a.item.status_note = "GitHub checks are still running."
    assert _work_item_response(a.item, a.scope).status_note == "GitHub checks are still running."


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_refreshes_the_readiness_note_for_the_new_head(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    new_head, new_tree = "1" * 40, "2" * 40
    snapshot, tree = client.get_commit_snapshot.side_effect, client.get_recursive_tree.side_effect
    client.get_commit_snapshot.side_effect = lambda owner, repo, sha, **kw: (
        GithubCommitSnapshot(new_head, new_tree) if sha == new_head else snapshot(owner, repo, sha, **kw))
    client.get_recursive_tree.side_effect = lambda owner, repo, sha, **kw: (
        {p: e for p, e in tree(owner, repo, a.tree, **kw).items() if p != "src/added.py"}
        if sha == new_tree else tree(owner, repo, sha, **kw))
    client.pull["head"]["sha"] = new_head
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    assert a.item.verification_head_sha == a.item.initial_paths_readiness["head"] == new_head
    assert a.item.initial_paths_readiness["note"] is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_rechecks_a_moved_base_at_the_same_head(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    assert "src/added.py" in _work_item_response(a.item, a.scope).status_note

    # The base now includes this commit, so there are no new PR paths to report.
    client.pull["base"]["sha"] = "1" * 40
    client.get_merge_base.return_value = a.head
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    assert a.item.initial_paths_readiness == {
        "head": a.head, "base": "1" * 40, "note": None,
        "comparison": {"head_sha": a.head, "base_sha": "1" * 40, "note": None,
                       "in_scope": [], "approved_companions": [], "outside_scope": []},
    }
    assert "initial_paths_out_of_scope" not in (_work_item_response(a.item, a.scope).status_note or "")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_merges_in_scope_head_with_base_only_files(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, base_tip = await initial_path_merge_case(db, a, monkeypatch)
    await github_verification_service.process_scope(db, a.scope, client=client)
    client.get_merge_base.assert_awaited_once_with("o", "approval", base_tip, a.head, token=None)
    assert a.item.dispatch_status == "merged" and client.merge_head_shas == [a.head]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_initial_fence_refuses_recorded_attempt_before_fallback(db, healthy_attempt, monkeypatch):
    from app.models.database import GithubMergeAttempt
    from app.services import github_merge_attempt_service as merge_attempts

    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    service = github_verification_service
    begin = AsyncMock(wraps=merge_attempts.begin)
    fallback = AsyncMock()
    fence_read = AsyncMock(return_value=False)
    read_approval = service._approval_gate_reason

    async def approval_reason(*args):
        if begin.await_count:
            monkeypatch.setattr(db, "scalar", fence_read)
            return "approval is no longer current"
        return await read_approval(*args)

    monkeypatch.setattr(merge_attempts, "begin", begin)
    monkeypatch.setattr(service, "_approval_gate_reason", approval_reason)
    monkeypatch.setattr(service, "_fallback_to_human_merge", fallback)

    await service.process_scope(db, a.scope, client=client)

    begin.assert_awaited_once()
    fence_read.assert_awaited_once()
    fallback.assert_not_awaited()
    assert client.merge_calls == 0
    (attempt,) = (await db.scalars(select(GithubMergeAttempt))).all()
    assert (attempt.status, attempt.reason) == ("refused", "authority_changed")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_holds_extra_file_until_approved_amendment(db, healthy_attempt, monkeypatch):
    from app.services.github_ci_watch_service import github_ci_watch_service

    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)
    await register_initial_pull(db, a, client, monkeypatch, "pr_opened")
    first_plan_note = a.item.initial_paths_readiness.copy()
    assert "src/added.py" in _work_item_response(a.item, a.scope).status_note
    a.item.dispatch_status = "ready_for_review"
    a.item.last_verified_sha = a.head
    client.pull["draft"] = False
    await db.commit()
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert client.merge_calls == 0 and a.item.dispatch_status == "ready_for_review"
    assert a.item.status_note == "initial_paths_out_of_scope: 'src/added.py'"

    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="approved", reason="Approve adding src/added.py", request_id=approval.id)
    await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
        authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
        dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    assert "initial_paths_out_of_scope" not in _work_item_response(a.item, a.scope).status_note
    monkeypatch.setattr(client, "get_pull", AsyncMock(return_value=client.pull))
    await github_verification_service.submit_continuation_completion(
        db, a.item, a.scope, authenticated_owner_member_id=a.owner.id,
        authenticated_owner_slot_id=a.owner.team_slot_id, revision_number=revision.revision,
        dispatch_nonce=a.item.dispatch_nonce, current_head_sha=a.head, result_summary="Reviewed the amended paths",
        evidence={}, lease_token=a.workspace.lease_token, client=client)
    assert a.item.initial_paths_readiness is None
    # A stored first-plan result must stay hidden after the amendment submits for verification.
    a.item.initial_paths_readiness = first_plan_note
    assert "initial_paths_out_of_scope" not in (_work_item_response(a.item, a.scope).status_note or "")
    await db.refresh(a.item)
    await bind_submitted_review(db, a, revision)
    await require_jobs(db, a, monkeypatch)
    await settle_accepted(db, a, await record_accepted(db, a))

    monkeypatch.setattr(github_ci_watch_service, "_wake", AsyncMock(return_value=True))
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    await db.refresh(revision)
    assert a.item.active_scope_revision == revision.revision
    assert a.item.dispatch_status == "merged", a.item.status_note
    assert client.merge_head_shas == [a.head] and client.get_merge_base.await_count == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_uses_only_the_boundary_in_the_approved_plan(tmp_path_factory):
    for variant in ('with_companion', 'without_paths'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path, variant=variant)
            await _assert_initial_path_gate_uses_only_the_boundary_in_the_approved_plan(
                db, healthy_attempt, monkeypatch,
            )


async def _assert_initial_path_gate_uses_only_the_boundary_in_the_approved_plan(db, healthy_attempt, monkeypatch):
    from app.services import companion_paths

    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=True)

    def map_unavailable():
        pytest.fail("Merge authority must come from the approved copy of the plan")

    monkeypatch.setattr(companion_paths, "load_map", map_unavailable)
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert a.item.dispatch_status == "merged" and client.merge_head_shas == [a.head]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_holds_when_the_comparison_cannot_be_proved(tmp_path_factory):
    for missing in ('base', 'tree', 'plan', 'changed_base', 'changed_plan'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_initial_path_gate_holds_when_the_comparison_cannot_be_proved(
                db, healthy_attempt, monkeypatch, missing,
            )


async def _assert_initial_path_gate_holds_when_the_comparison_cannot_be_proved(db, healthy_attempt, monkeypatch, missing):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    if missing == "base":
        del client.pull["base"]["sha"]
    elif missing == "tree":
        client.get_recursive_tree.side_effect = GithubClientResponseError("recursive tree truncated")
    elif missing in {"plan", "changed_plan"}:
        root = await db.get(MailMessage, a.approval.request_message_id)
        tampered = {**root.payload, "plan_metadata": {"allowed_paths": ["src/added.py"]}}
        if missing == "plan":
            root.payload = tampered
            await db.commit()
        else:
            read_pull = client.get_pull

            async def change_plan_on_final_read(*args):
                if client.pull_calls == 1:
                    await db.execute(update(MailMessage).where(MailMessage.id == root.id)
                                     .values(payload=tampered).execution_options(synchronize_session=False))
                    await db.commit()
                return await read_pull(*args)

            client.get_pull = change_plan_on_final_read
    else:
        moved = {**client.pull, "base": {**client.pull["base"], "sha": "1" * 40}}
        client.get_pull = AsyncMock(side_effect=[client.pull, moved])
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert a.item.dispatch_status == "ready_for_review" and client.merge_calls == 0
    assert a.item.status_note.startswith("initial_paths_inconclusive:")
    if missing in {"plan", "changed_plan"}:
        assert a.item.status_note == (
            "initial_paths_inconclusive: the linked Mail request fingerprint does not match the approval."
        )
    if missing == "plan":
        assert client.pull_calls == 1


def freeze_verification_clock(monkeypatch):
    from app.services import github_verification_service as verification_module

    class Clock(datetime):
        value = datetime.utcnow()

        @classmethod
        def utcnow(cls):
            return cls.value

    monkeypatch.setattr(verification_module, "datetime", Clock)
    return Clock


async def path_hold_mail(db):
    return (await db.scalars(select(MailMessage).where(
        MailMessage.delivery_key.startswith("initial-path-hold:"),
    ))).all()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_refusal_notifies_the_leader_once_after_a_poll_interval(db, healthy_attempt, monkeypatch):
    clock = freeze_verification_clock(monkeypatch)
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    client.get_recursive_tree.side_effect = GithubClientResponseError("private tree read error")
    poll_interval = timedelta(seconds=settings.github_dispatch_interval_seconds)

    await github_verification_service.process_scope(db, a.scope, client=client)
    assert a.item.status_note == InitialPathReason.INITIAL_PATHS_TREE_UNVERIFIABLE.note
    assert not await path_hold_mail(db)
    clock.value += poll_interval
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert not await path_hold_mail(db)
    clock.value += poll_interval
    # An issue metadata refresh must not reset how long this path reason has blocked the PR.
    a.item.updated_at = clock.value
    await db.commit()
    for _ in range(2):
        await github_verification_service.process_scope(db, a.scope, client=client)
    (notice,) = await path_hold_mail(db)
    assert notice.recipient_member_id == a.leader.id
    assert notice.payload["head_sha"] == a.head
    assert notice.payload["reason_code"] == "initial_paths_tree_unverifiable"
    assert "The controller will recheck on its next poll." in notice.body_markdown
    assert "private tree read error" not in notice.body_markdown
    assert a.item.dispatch_status == "ready_for_review" and client.merge_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["head", "base", "hold", "acceptance", "ci", "attempt"])
async def test_stale_path_refusal_does_not_notify_the_leader(db, healthy_attempt, monkeypatch, changed):
    clock = freeze_verification_clock(monkeypatch)
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    client.get_recursive_tree.side_effect = GithubClientResponseError("tree unavailable")
    a.scope.review_hold_label = "review-hold"
    client.pull["labels"] = []
    client.get_issue = AsyncMock(return_value={"number": a.item.issue_number, "labels": []})
    await db.commit()
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert a.item.status_note == InitialPathReason.INITIAL_PATHS_TREE_UNVERIFIABLE.note

    clock.value += timedelta(seconds=settings.github_dispatch_interval_seconds + 1)
    original_pull = client.get_pull
    first_read = client.pull_calls + 1

    async def read_then_change(*args):
        fresh = await original_pull(*args)
        if client.pull_calls == first_read:
            return fresh
        if changed == "head":
            return {**fresh, "head": {**fresh["head"], "sha": "1" * 40}}
        if changed == "base":
            return {**fresh, "base": {**fresh["base"], "sha": "1" * 40}}
        if changed == "hold":
            return {**fresh, "labels": [{"name": "review-hold"}]}
        if changed == "acceptance":
            from app.services import github_head_acceptance_service

            github_head_acceptance_service.gate_note.return_value = "The review was withdrawn."
            return fresh
        if changed == "ci":
            client.check_runs = green_runs(a.head, conclusion="failure")
            return fresh
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == a.item.id).values(
            status_note="A new attempt replaced this work.", dispatch_nonce="next-attempt",
        ).execution_options(synchronize_session=False))
        await db.commit()
        return fresh

    client.get_pull = read_then_change
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert client.pull_calls == first_read + 1
    assert not await path_hold_mail(db)
    assert client.merge_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_refuses_plan_with_unverifiable_authority(tmp_path_factory):
    for mismatch in ('status', 'round', 'owner', 'leader'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_initial_path_gate_refuses_plan_with_unverifiable_authority(
                db, healthy_attempt, monkeypatch, mismatch,
            )


async def _assert_initial_path_gate_refuses_plan_with_unverifiable_authority(db, healthy_attempt, monkeypatch, mismatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    approval = a.approval
    root = await db.get(MailMessage, approval.request_message_id)
    if mismatch == "status":
        approval.status = "rejected"
    elif mismatch == "round":
        approval.approval_round += 1
        root.payload = {**root.payload, "approval_round": approval.approval_round}
    elif mismatch == "owner":
        approval.owner_member_id = root.sender_member_id = a.leader.id
    else:
        approval.leader_member_id = root.recipient_member_id = a.owner.id
    # The Mail still describes this persisted request. Each invalidity is in its merge authority.
    assert github_approval_service.matches_linked_request_message(
        approval, root, delivery_key=f"github-approval:{approval.id}:request")
    await db.commit()

    await github_verification_service.process_scope(db, a.scope, client=client)

    assert client.merge_calls == 0 and a.item.dispatch_status == "ready_for_review"
    assert a.item.status_note == (
        "initial_paths_inconclusive: the first plan approval does not match the current owner or acknowledgment."
    )
    assert client.pull_calls == 1
    client.get_merge_base.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_refuses_a_different_valid_plan_on_the_final_read(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    root = await db.get(MailMessage, a.approval.request_message_id)
    read_pull = client.get_pull

    async def read_with_changed_plan(*args):
        pull = await read_pull(*args)
        if client.pull_calls == 2:
            metadata = {"allowed_paths": ["src/base.py", "src/added.py"]}
            root.payload = {**root.payload, "plan_metadata": metadata}
            a.approval.request_fingerprint = github_approval_service.initial_request_fingerprint(
                summary=root.payload["summary"], plan_metadata=metadata)
            await db.commit()
        return pull

    client.get_pull = read_with_changed_plan
    await github_verification_service.process_scope(db, a.scope, client=client)

    assert client.merge_calls == 0 and a.item.dispatch_status == "ready_for_review"
    assert a.item.status_note == "initial_paths_inconclusive: the approved file list changed during the comparison."
    client.get_merge_base.assert_awaited_once()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_fences_readiness_when_context_changes_during_pr_read(tmp_path_factory):
    for changed in ('item', 'scope'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_initial_path_gate_fences_readiness_when_context_changes_during_pr_read(
                db, healthy_attempt, monkeypatch, changed,
            )


async def _assert_initial_path_gate_fences_readiness_when_context_changes_during_pr_read(
    db, healthy_attempt, monkeypatch, changed,
):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    a.item.status_note = "Current readiness note"
    await db.commit()
    read_pull = client.get_pull

    async def read_with_changed_context(*args):
        pull = await read_pull(*args)
        if client.pull_calls == 2:
            change = (update(GithubWorkItem).where(GithubWorkItem.id == a.item.id).values(last_verified_sha="1" * 40)
                      if changed == "item"
                      else update(TeamGithubScope).where(TeamGithubScope.id == a.scope.id).values(enabled=False))
            await db.execute(change.execution_options(synchronize_session=False))
            await db.commit()
            pull["draft"] = True
        return pull

    client.get_pull = read_with_changed_context
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)

    # The late draft observation cannot rewrite readiness after the attempt or scope changed.
    assert client.merge_calls == 0 and client.pull_calls == 2
    assert a.item.status_note == "Current readiness note"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_path_gate_observes_hold_after_the_final_pr_read(db, healthy_attempt, monkeypatch):
    from app.services import github_coordination_service

    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    monkeypatch.setattr(github_coordination_service, "hold_code",
                        lambda: "test_hold" if client.pull_calls >= 2 else None)

    await github_verification_service.process_scope(db, a.scope, client=client)

    assert client.merge_calls == 0 and a.item.dispatch_status == "ready_for_review"
    assert client.pull_calls == 2
    client.get_merge_base.assert_awaited_once()


async def prior_amendment(a, db, number, added, *, status="rejected", approved=False):
    """A past amendment row. ``approved`` marks one the Leader approved at some point, whatever it became since."""
    from app.models.database import GithubAttemptScopeRevision
    row = GithubAttemptScopeRevision(work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce,
        revision=number, owner_slot_id=a.owner.team_slot_id, owner_member_id=a.owner.id,
        origin_kind="scope_amendment", amendment_base_paths=["src/base.py"],
        amendment_added_paths=added, phase="implementation", execution_target="workspace",
        summary="Past audited amendment", allowed_paths=["src/base.py", *added], allowed_actions=[],
        allowed_commands=[], prohibited_actions=[], tool_fallbacks={}, baseline_head_sha=a.head,
        baseline_tree_sha=a.tree, originating_escalation_reason="", expected_workspace_id=a.workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash(a.workspace.lease_token),
        max_failed_heads=1, failed_head_count=0, status=status,
        approved_at=datetime.utcnow() if approved else None)
    db.add(row)
    await db.commit()
    return row


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_per_attempt_amendment_count_has_an_exact_limit_and_no_replay_charge(tmp_path_factory):
    for limit, prior, allowed in ((3, 2, True), (3, 3, False), (1, 0, True), (1, 1, False)):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_per_attempt_amendment_count_has_an_exact_limit_and_no_replay_charge(
                db, healthy_attempt, limit, prior, allowed,
            )


async def _assert_per_attempt_amendment_count_has_an_exact_limit_and_no_replay_charge(
    db, healthy_attempt, limit, prior, allowed
):
    a = healthy_attempt
    a.scope.max_scope_amendments = limit
    await db.commit()
    for number in range(1, prior + 1):
        await prior_amendment(a, db, number, [], status="completed", approved=True)
    if allowed:
        revision, approval, _ = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a))
        assert revision.revision == limit
        replay = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
        assert not replay[2] and replay[1].id == approval.id
    else:
        with pytest.raises(GithubApprovalError, match="amendment_count_limit"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_added_path_history_is_cumulative_and_removal_does_not_refund_it(tmp_path_factory):
    for readd in (True, False):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_added_path_history_is_cumulative_and_removal_does_not_refund_it(
                db, healthy_attempt, readd,
            )


async def _assert_added_path_history_is_cumulative_and_removal_does_not_refund_it(db, healthy_attempt, readd):
    a = healthy_attempt
    await prior_amendment(a, db, 1, [f"src/historical-{n}.py" for n in range(16)])
    wanted = ["src/base.py", "src/historical-0.py" if readd else "src/new.py"]
    if readd:
        revision, _, _ = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, wanted))
        assert revision.allowed_paths == wanted
    else:
        with pytest.raises(GithubApprovalError, match="amendment_added_path_limit"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a, wanted))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendments_require_a_closed_file_set_instead_of_unbounded_directory_grants(db, healthy_attempt):
    a = healthy_attempt
    with pytest.raises(GithubApprovalError, match="amendment_closed_file_paths_required"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope,
            **amendment(a, ["src/"]))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inconclusive_execution_never_charges_a_product_failed_head(tmp_path_factory):
    for conclusion in ('cancelled', 'timed_out'):
        for continuation in (False, True):
            async with _amendment_case(tmp_path_factory) as (db, _, _):
                await _assert_inconclusive_execution_never_charges_a_product_failed_head(
                    db, conclusion, continuation,
                )


async def _assert_inconclusive_execution_never_charges_a_product_failed_head(db, conclusion, continuation):
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
        dispatch_nonce="inconclusive", active_scope_revision=int(continuation), retry_count=0)
    revision = None
    if continuation:
        revision, _ = await _implementation_revision(db, scope, item, slot, member, max_failed_heads=1)
    client = _Client(check_runs=[{"name": "backend", "status": "completed", "conclusion": conclusion}])
    for _ in range(2):
        await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(item)
    assert item.retry_count == 0
    assert item.last_verified_sha is None
    assert item.dispatch_status == "verifying"
    assert conclusion in item.status_note
    if revision:
        await db.refresh(revision)
        assert revision.failed_head_count == 0 and revision.status == "submitted"
    assert client.ready_calls == client.merge_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_mixed_real_failure_and_cancelled_execution_charges_only_once(db):
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
        dispatch_nonce="mixed", active_scope_revision=1)
    revision, _ = await _implementation_revision(db, scope, item, slot, member)
    client = _Client(check_runs=[{"name": n, "status": "completed", "conclusion": c}
        for n, c in [("backend", "failure"), ("e2e", "cancelled")]])
    for _ in range(2):
        await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(revision)
    assert revision.failed_head_count == 1 and revision.last_failed_head_sha == "sha"
    assert client.merge_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_escalated_closed_unmerged_supersedes_submitted_revision_without_retry(db):
    scope = await _scope(db)
    (await db.get(AgentTeamPreset, scope.preset_id)).autonomy_enabled = True
    scope.enabled = True
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="escalated", escalation_reason="plan_blocked",
        pr_number=5, owner_slot_id=slot.id, dispatch_nonce="closed", active_scope_revision=1)
    revision, workspace = await _implementation_revision(db, scope, item, slot, member)
    revision.submitted_head_sha = "a" * 40
    revision.expected_lease_token_hash = github_approval_service.lease_token_hash(workspace.lease_token)
    await db.commit()
    client = _Client(pull={"number": 5, "state": "closed", "merged": False, "merged_at": None,
        "head": {"sha": "a" * 40}})
    for _ in range(2):
        await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert revision.status == "superseded"
    assert workspace.leased_item_id == item.id and item.retry_count == 0
    assert client.ready_calls == client.merge_calls == 0


async def submitted(a, db, *, diagnostic=False):
    from app.models.database import GithubAttemptScopeRevision
    item = a.item
    item.pr_number = 5
    item.dispatch_status = "verifying"
    item.active_scope_revision = 1
    item.attempt_phase = "diagnostic" if diagnostic else "implementation"
    approval = GithubApprovalRequest(work_item_id=item.id, request_kind="continuation",
        dispatch_nonce=item.dispatch_nonce, approval_round=1, owner_member_id=a.owner.id,
        leader_member_id=a.leader.id, request_fingerprint="submitted-fixture", status="approved")
    db.add(approval)
    await db.flush()
    revision = GithubAttemptScopeRevision(work_item_id=item.id, dispatch_nonce=item.dispatch_nonce,
        revision=1, owner_slot_id=item.owner_slot_id, owner_member_id=a.owner.id, phase=item.attempt_phase,
        execution_target="workspace", summary="Submitted fixture", allowed_paths=["src/base.py"],
        allowed_actions=["revert_diagnostic_changes"] if diagnostic else ["push_pr_head", "request_verification"],
        allowed_commands=[], prohibited_actions=[], tool_fallbacks={}, baseline_head_sha=a.head,
        baseline_tree_sha=a.tree, originating_escalation_reason="plan_blocked",
        expected_workspace_id=a.workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash(a.workspace.lease_token),
        max_failed_heads=1, failed_head_count=0, status="submitted", submitted_head_sha=a.head,
        submitted_at=datetime.utcnow(), approval_request_id=approval.id)
    db.add(revision)
    await db.flush()
    approval.scope_revision_id = revision.id
    await db.commit()
    return revision


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_can_cancel_submitted_draft_and_preserve_attempt(db, healthy_attempt):
    a = healthy_attempt
    revision = await submitted(a, db)
    _, ended, changed = await github_approval_service.cancel_active_continuation(db, a.item,
        revision_number=1, dispatch_nonce=a.item.dispatch_nonce, reason="Submitted review needs a new scope")
    assert changed and ended.status == "superseded"
    assert a.item.active_scope_revision == 0 and a.item.dispatch_status == "escalated"
    assert a.item.escalation_reason == "plan_blocked"
    assert a.workspace.leased_item_id == a.item.id and revision.failed_head_count == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_restoration_uses_tree_even_when_restore_commit_differs_and_budget_exhausted(
    db, healthy_attempt, monkeypatch
):
    a = healthy_attempt
    revision = await submitted(a, db, diagnostic=True)
    revision.status = "exhausted"
    revision.failed_head_count = 1
    revision.last_failed_head_sha = "f" * 40
    a.item.dispatch_status = "escalated"
    a.item.escalation_reason = "continuation_budget_exhausted"
    a.pull["head"]["sha"] = "f" * 40
    monkeypatch.setattr(github_client, "get_commit_snapshot", AsyncMock(return_value=
        GithubCommitSnapshot(sha="f" * 40, tree_sha=a.tree)))
    await db.commit()
    _, ended, changed = await github_approval_service.cancel_active_continuation(db, a.item,
        revision_number=1, dispatch_nonce=a.item.dispatch_nonce, reason="Exact diagnostic baseline restored")
    assert changed and ended.status == "superseded"
    assert ended.failed_head_count == 1 and a.workspace.leased_item_id == a.item.id


async def _make_submitted_attempt(db, a, number_of_amendments=1):
    for number in range(1, number_of_amendments):
        await prior_amendment(a, db, number, [], status="completed", approved=True)
    await submit_amendment_for_review(db, a)
    return a


@pytest_asyncio.fixture
async def submitted_attempt(db, healthy_attempt, request):
    return await _make_submitted_attempt(db, healthy_attempt, getattr(request, "param", 1))


async def submit_amendment_for_review(db, a):
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await approve_and_activate_revision(db, a, revision, approval)
    revision.status = "submitted"
    revision.submitted_head_sha = a.head
    revision.submitted_at = datetime.utcnow()
    a.item.pr_number = 5
    a.item.dispatch_status = "verifying"
    await bind_submitted_review(db, a, revision)


async def approve_and_activate_revision(db, a, revision, approval):
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision="approved", reason="Reviewed amendment",
        request_id=approval.id)
    await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
        authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
        dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)


async def submit_revision(db, a, revision, **overrides):
    arguments = dict(authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
        revision_number=revision.revision, dispatch_nonce=a.item.dispatch_nonce, current_head_sha=a.head,
        result_summary="Submitted implementation for review", evidence={}, lease_token=a.workspace.lease_token)
    await github_verification_service.submit_continuation_completion(db, a.item, a.scope, **(arguments | overrides))
    await db.refresh(revision)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("healthy_attempt", [None, *BRANCHES], indirect=True)
async def test_first_pr_opened_under_an_amendment_can_be_submitted(db, healthy_attempt, monkeypatch):
    from app.services.github_verification_service import ContinuationCompletionError

    a = healthy_attempt
    branch = a.item.dispatch_head_ref
    a.item.dispatch_base_ref = "origin/release/v4.1"
    await db.commit()
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await approve_and_activate_revision(db, a, revision, approval)
    assert a.item.pr_number is None
    await github_verification_service.report_pr_opened(db, a.item, a.scope, 5, github_client)
    assert (a.item.pr_number, a.item.dispatch_status) == (5, "dispatched")
    await github_verification_service.report_pr_opened(db, a.item, a.scope, 5, github_client)
    for fields, error in (
        ({"revision_number": 0}, "scope_revision_not_found"),
        ({"dispatch_nonce": "stale"}, "stale_nonce"),
        ({"current_head_sha": "f" * 40}, "continuation_head_changed"),
        ({"authenticated_owner_member_id": a.leader.id}, "not_item_owner"),
    ):
        with pytest.raises(ContinuationCompletionError, match=error):
            await submit_revision(db, a, revision, **fields)
    assert revision.status == "active"
    await submit_revision(db, a, revision)
    assert (a.item.pr_number, a.item.dispatch_status, revision.status) == (5, "verifying", "submitted")
    await bind_submitted_review(db, a, revision)
    assert (await record_accepted(db, a)).head_sha == a.head
    await db.refresh(a.item)
    assert a.item.dispatch_head_ref == branch


async def bind_submitted_review(db, a, revision):
    from app.models.database import AgentTeamSlot, MailTeamMember, GithubRequiredCheckWatch
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_ci_watch_service import _digest

    reviewer = getattr(a, "reviewer", None)
    if reviewer is None:
        slot = AgentTeamSlot(preset_id=a.preset.id, position=2, display_name="Reviewer", provider="codex-cli",
            repo_id="approval", repo_path=str(a.repo), repo_name="approval", launch_mode="plain",
            launch_options={}, enabled=True)
        db.add(slot)
        await db.flush()
        reviewer = MailTeamMember(identity_key=f"reviewer:{slot.id}", repo_id="approval", repo_path=str(a.repo),
            repo_name="approval", display_name="Reviewer", participant_kind="team_slot",
            team_preset_id=a.preset.id, team_slot_id=slot.id)
        db.add(reviewer)
        await db.flush()
    watch = GithubRequiredCheckWatch(work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce,
        scope_revision=revision.revision, pr_number=5, head_sha=a.head, owner_slot_id=a.owner.team_slot_id,
        reviewer_member_id=reviewer.id, policy_digest=_digest(effective_policy(a.item, a.scope)),
        observed_at=datetime.utcnow(), changed_at=datetime.utcnow())
    db.add(watch)
    await db.commit()
    a.revision, a.reviewer, a.watch = revision, reviewer, watch


async def _make_submitted_continuation(db, a, monkeypatch, history=(0, 0)):
    approved, rejected = history
    for number in range(1, approved + 1):
        await prior_amendment(a, db, number, [], status="completed", approved=True)
    if rejected:
        a.scope.max_continuation_revisions = 10
        for number in range(approved + 1, approved + rejected + 1):
            await prior_amendment(a, db, number, [])
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    a.item.pr_number = 5
    await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    revision, approval, _ = await github_approval_service.create_continuation_request(
        db, a.item, a.scope, **amendment(a, ["src/base.py"]))
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision="approved", reason="Review recovery",
        request_id=approval.id)
    await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    await github_dispatch_service.activate_continuation_revision(
        db, a.item, a.scope, revision, authenticated_owner_member_id=a.owner.id,
        authenticated_owner_slot_id=a.owner.team_slot_id, dispatch_nonce=a.item.dispatch_nonce,
        lease_token=a.workspace.lease_token)
    await github_verification_service.submit_continuation_completion(
        db, a.item, a.scope, authenticated_owner_member_id=a.owner.id,
        authenticated_owner_slot_id=a.owner.team_slot_id, revision_number=revision.revision,
        dispatch_nonce=a.item.dispatch_nonce, current_head_sha=a.head,
        result_summary="Submitted implementation for review", evidence={}, lease_token=a.workspace.lease_token)
    await db.refresh(revision)
    await bind_submitted_review(db, a, revision)
    return a


@pytest_asyncio.fixture
async def submitted_continuation(db, healthy_attempt, monkeypatch, request):
    history = getattr(request, "param", (0, 0))
    return await _make_submitted_continuation(db, healthy_attempt, monkeypatch, history)


async def record_changes(db, a, **overrides):
    from app.services.github_terminal_revision_service import record_revision_review
    args = dict(revision_number=a.revision.revision, dispatch_nonce=a.item.dispatch_nonce,
        head_sha=a.head, reviewer_member_id=a.reviewer.id, verdict="changes_required",
        summary="Current independent review requires bounded corrections",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-123")
    args.update(overrides)
    return await record_revision_review(db, a.item, **args)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["admission", "approval", "activation"])
@pytest.mark.parametrize("during_write", [False, True], ids=["before_read", "at_write"])
async def test_tightened_continuation_reasons_are_enforced_at_each_grant(
    db, healthy_attempt, monkeypatch, stage, during_write,
):
    a = healthy_attempt
    a.item.pr_number = 5
    await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))

    refusal = "stale_continuation_context" if during_write else "continuation_reason_not_allowed"

    async def tighten():
        reasons = ["retry_count_exhausted"]
        if not during_write:
            a.scope.continuation_allowed_reasons = reasons
            await db.commit()
            return
        execute = db.execute
        scope_id = a.scope.id

        async def execute_with_policy_change(statement, *args, **kwargs):
            if isinstance(statement, Update) and statement.table.name == GithubWorkItem.__tablename__:
                await execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id)
                    .values(continuation_allowed_reasons=reasons).execution_options(synchronize_session=False))
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", execute_with_policy_change)

    async def request():
        return await github_approval_service.create_continuation_request(
            db, a.item, a.scope, **amendment(a, ["src/base.py"]))

    if stage == "admission":
        await tighten()
        with pytest.raises(GithubApprovalError, match=refusal):
            await request()
        return
    revision, approval, _ = await request()
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)

    async def approve():
        return await github_approval_service.decide_continuation(
            db, a.item, authenticated_leader_member_id=a.leader.id, decision="approved", reason="Reviewed",
            request_id=approval.id)

    if stage == "approval":
        await tighten()
        with pytest.raises(GithubApprovalError, match=refusal):
            await approve()
        return
    await approve()
    await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    await tighten()
    with pytest.raises(ValueError, match=refusal):
        await github_dispatch_service.activate_continuation_revision(
            db, a.item, a.scope, revision, authenticated_owner_member_id=a.owner.id,
            authenticated_owner_slot_id=a.owner.team_slot_id, dispatch_nonce=a.item.dispatch_nonce,
            lease_token=a.workspace.lease_token)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_refused_revision_review_link_names_the_form_only_for_the_assigned_reviewer(
    db, submitted_attempt, monkeypatch,
):
    a = submitted_attempt
    refused = "https://github.com/o/approval/pull/5#issuecomment-4242"
    with pytest.raises(GithubApprovalError) as error:
        await record_changes(db, a, evidence_url=refused)
    assert error.value.status_code == 400
    assert error.value.detail["code"] == "revision_review_evidence_invalid"
    assert "https://github.com/o/approval/pull/5#pullrequestreview-<id>" in error.value.detail["message"]
    assert "4242" not in str(error.value.detail)
    # The refusal is the bare one for a stale call and for a member who was not assigned.
    for wrong in ({"dispatch_nonce": "stale-nonce"}, {"head_sha": "f" * 40}, {"reviewer_member_id": a.owner.id}):
        await db.refresh(a.item)
        with pytest.raises(GithubApprovalError) as error:
            await record_changes(db, a, evidence_url=refused, **wrong)
        assert error.value.detail == "revision_review_evidence_invalid", wrong
    # A GitHub App that cannot give a token for the hint does not change the refusal.
    await db.refresh(a.item)
    with monkeypatch.context() as patch:
        patch.setattr(github_approval_service, "github_read_token",
                      AsyncMock(side_effect=GithubAppMintError("o", "approval")))
        with pytest.raises(GithubApprovalError) as error:
            await record_changes(db, a, evidence_url=refused)
    assert (error.value.status_code, error.value.detail) == (400, "revision_review_evidence_invalid")
    await db.refresh(a.item)
    assert (await record_changes(db, a)).reviewer_member_id == a.reviewer.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_explicit_verifier_roles_constrain_named_revision_verdicts(db, submitted_attempt):
    from app.models.database import AgentTeamSlot

    a = submitted_attempt
    a.scope.verifier_roles = ["reviewer"]
    await db.commit()
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await record_changes(db, a)
    (await db.get(AgentTeamSlot, a.reviewer.team_slot_id)).role = "Reviewer"
    await db.commit()
    assert (await record_changes(db, a)).reviewer_member_id == a.reviewer.id
    (await db.get(AgentTeamSlot, a.owner.team_slot_id)).role = "Reviewer"
    a.watch.reviewer_member_id = a.owner.id
    await db.commit()
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await record_changes(db, a, reviewer_member_id=a.owner.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_current_independent_changes_required_needs_leader_settlement_and_fresh_amendment(db, submitted_attempt):
    from app.services.github_terminal_revision_service import end_submitted_revision
    a = submitted_attempt
    original = (a.item.retry_count, a.revision.failed_head_count, a.workspace.lease_token)
    review = await record_changes(db, a)
    assert a.revision.status == "submitted"  # Reviewer fact alone grants no source authority.
    await end_submitted_revision(db, a.item, review_id=review.id,
        leader_member_id=a.leader.id, dispatch_nonce=a.item.dispatch_nonce, reason="Accept negative disposition")
    await db.refresh(a.revision)
    assert a.revision.status == "superseded" and a.item.dispatch_status == "dispatched"
    assert a.item.active_scope_revision == a.revision.revision and a.item.ack_received_at is None
    assert a.item.escalation_reason is None
    assert original == (a.item.retry_count, a.revision.failed_head_count, a.workspace.lease_token)
    await db.refresh(review)
    assert review.settled_by_member_id == a.leader.id and review.settlement_reason == 'Accept negative disposition'
    replay = await end_submitted_revision(db, a.item, review_id=review.id,
        leader_member_id=a.leader.id, dispatch_nonce=a.item.dispatch_nonce, reason='Accept negative disposition')
    assert replay.id == a.revision.id and replay.status == 'superseded'
    with pytest.raises(GithubApprovalError):
        await end_submitted_revision(db, a.item, review_id=review.id, leader_member_id=a.leader.id,
            dispatch_nonce=a.item.dispatch_nonce, reason='A different settlement is not a replay')
    with pytest.raises(GithubApprovalError, match="continuation_not_escalated"):
        await github_approval_service.create_continuation_request(db, a.item, a.scope, **amendment(a))
    next_revision, next_request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a, ["src/base.py", "src/added.py", "src/followup.py"]))
    assert next_revision.status == "proposed" and next_revision.previous_scope_revision == a.revision.revision
    await github_approval_service.ensure_continuation_request_message(db, a.item, next_request, next_revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision='approved', reason='Fresh correction authority',
        request_id=next_request.id)
    await github_approval_service.ensure_continuation_decision_message(db, a.item, next_request, next_revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, next_request, next_revision)
    assert await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, next_revision,
        authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
        dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    with pytest.raises(ValueError):
        await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, a.revision,
            authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
            dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    assert a.item.active_scope_revision == next_revision.revision


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("submitted_attempt", [3], indirect=True)
async def test_third_amendment_settlement_opens_the_normal_continuation_route(db, submitted_attempt, monkeypatch):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_attempt
    assert a.revision.revision == 3 and a.revision.status == "submitted"
    a.item.retry_count = 2
    a.item.effort_limit_minutes = 55
    a.item.effort_elapsed_seconds = 1200
    a.revision.failed_head_count = 1
    await db.commit()
    before = (a.item.dispatch_nonce, a.item.pr_number, a.item.approval_round_count,
              a.item.retry_count, a.item.effort_limit_minutes, a.item.effort_elapsed_seconds,
              a.revision.failed_head_count, a.workspace.lease_token)
    fact = await record_changes(db, a)
    decision = dict(review_id=fact.id, leader_member_id=a.leader.id, dispatch_nonce=a.item.dispatch_nonce,
                    reason="Settle the capped amendment")
    await end_submitted_revision(db, a.item, **decision)
    await db.refresh(a.revision)
    await db.refresh(fact)
    assert a.item.dispatch_status == "escalated"
    assert a.item.escalation_reason == "amendment_budget_exhausted"
    escalation_at = a.item.recovery_escalated_at
    assert escalation_at is not None
    assert a.item.active_scope_revision == 3 and a.item.ack_received_at is None
    assert a.revision.status == "superseded" and fact.status == "consumed"
    assert before == (a.item.dispatch_nonce, a.item.pr_number, a.item.approval_round_count,
                      a.item.retry_count, a.item.effort_limit_minutes, a.item.effort_elapsed_seconds,
                      a.revision.failed_head_count, a.workspace.lease_token)
    settled_at = a.revision.completed_at
    replay = await end_submitted_revision(db, a.item, **decision)
    assert replay.id == a.revision.id and replay.completed_at == settled_at
    await db.refresh(a.item)
    assert a.item.recovery_escalated_at == escalation_at
    with pytest.raises(GithubApprovalError, match="current_leader_and_review_required"):
        await end_submitted_revision(db, a.item, **{**decision, "reason": "A different disposition"})

    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    a.scope.max_continuation_revisions = 3
    await db.commit()
    with pytest.raises(GithubApprovalError, match="continuation_budget_exhausted"):
        await github_approval_service.create_continuation_request(db, a.item, a.scope, **amendment(a))
    a.scope.max_continuation_revisions = 6
    await db.commit()
    revision, request, created = await github_approval_service.create_continuation_request(
        db, a.item, a.scope, **amendment(a))
    assert created and revision.revision == 4 and revision.status == "proposed"
    assert revision.originating_escalation_reason == "amendment_budget_exhausted"
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision="approved", reason="Normal bounded recovery",
        request_id=request.id)
    await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
    await github_approval_service.deliver_approved_continuation(db, a.item, request, revision)
    assert a.item.ack_received_at is None
    assert await github_dispatch_service.activate_continuation_revision(
        db, a.item, a.scope, revision, authenticated_owner_member_id=a.owner.id,
        authenticated_owner_slot_id=a.owner.team_slot_id, dispatch_nonce=a.item.dispatch_nonce,
        lease_token=a.workspace.lease_token)
    assert a.item.active_scope_revision == revision.revision and a.item.dispatch_status == "dispatched"
    assert a.item.effort_limit_minutes == 55 and a.item.effort_elapsed_seconds == 1200


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_settlement_uses_the_amendment_request_cap(tmp_path_factory):
    for request_count, excluded in (
        (8, None),
        (7, None),
        (7, 'other_item'),
        (7, 'prior_attempt'),
        (7, 'continuation'),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_settlement_uses_the_amendment_request_cap(
                db, healthy_attempt, monkeypatch, request_count, excluded,
            )


async def _assert_settlement_uses_the_amendment_request_cap(
    db, healthy_attempt, monkeypatch, request_count, excluded,
):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = healthy_attempt
    a.scope.max_continuation_revisions = 10
    outcomes = ("rejected", "expired", "cancelled", "superseded")
    for number in range(1, request_count):
        await prior_amendment(a, db, number, [], status=outcomes[(number - 1) % len(outcomes)])
    if excluded:
        earlier = await prior_amendment(a, db, request_count, [], status="completed")
        if excluded == "other_item":
            other = await _item(db, a.scope, issue_number=99, dispatch_nonce=a.item.dispatch_nonce,
                                ack_approver_member_id=a.leader.id, owner_slot_id=a.owner.team_slot_id)
            earlier.work_item_id = other.id
        elif excluded == "prior_attempt":
            earlier.dispatch_nonce = "previous-attempt"
        else:
            earlier.origin_kind = "continuation"
            earlier.approved_at = datetime.utcnow()
        await db.commit()

    await submit_amendment_for_review(db, a)
    fact = await record_changes(db, a)
    decision = dict(review_id=fact.id, leader_member_id=a.leader.id, dispatch_nonce=a.item.dispatch_nonce,
                    reason="Settle after the amendment request history")
    await end_submitted_revision(db, a.item, **decision)
    await db.refresh(fact)
    assert a.revision.status == "superseded" and fact.status == "consumed"
    assert a.item.active_scope_revision == a.revision.revision and a.item.ack_received_at is None
    assert a.item.pr_number == 5 and a.workspace.leased_item_id == a.item.id

    if request_count == 8:
        assert a.item.dispatch_status == "escalated"
        assert a.item.escalation_reason == "amendment_budget_exhausted"
        assert (await end_submitted_revision(db, a.item, **decision)).id == a.revision.id

        monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
        revision, _, created = await github_approval_service.create_continuation_request(
            db, a.item, a.scope, **amendment(a))
        assert created and revision.revision == 9 and revision.status == "proposed"
        assert revision.originating_escalation_reason == "amendment_budget_exhausted"
    else:
        assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None
        with pytest.raises(GithubApprovalError, match="continuation_not_escalated"):
            await github_approval_service.create_continuation_request(db, a.item, a.scope, **amendment(a))
        revision, _, created = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, ["src/base.py", "src/added.py", "src/followup.py"]))
        assert created and revision.origin_kind == "scope_amendment" and revision.status == "proposed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_approved_continuation_does_not_count_towards_amendment_cap(db, submitted_continuation):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_continuation
    assert a.revision.origin_kind == "continuation" and a.revision.approved_at is not None
    for reason in ("Settle the approved continuation", "Settle the first amendment"):
        fact = await record_changes(db, a)
        await end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
            dispatch_nonce=a.item.dispatch_nonce, reason=reason)
        await submit_amendment_for_review(db, a)

    assert a.revision.revision == 3 and a.revision.origin_kind == "scope_amendment"
    fact = await record_changes(db, a)
    await end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
        dispatch_nonce=a.item.dispatch_nonce, reason="Settle the second approved amendment")
    assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_capped_item_rejects_replay_of_an_older_consumed_review(db, submitted_attempt):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_attempt
    old_fact = await record_changes(db, a)
    old_decision = dict(review_id=old_fact.id, leader_member_id=a.leader.id,
        dispatch_nonce=a.item.dispatch_nonce, reason="Settle the first amendment")
    await end_submitted_revision(db, a.item, **old_decision)
    await db.refresh(old_fact)
    assert old_fact.status == "consumed"

    for reason in ("Settle the second amendment", "Settle the capped amendment"):
        await submit_amendment_for_review(db, a)
        fact = await record_changes(db, a)
        await end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
            dispatch_nonce=a.item.dispatch_nonce, reason=reason)

    assert a.item.active_scope_revision == 3 and a.item.dispatch_status == "escalated"
    assert a.item.escalation_reason == "amendment_budget_exhausted"
    with pytest.raises(GithubApprovalError, match="current_leader_and_review_required"):
        await end_submitted_revision(db, a.item, **old_decision)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_settlement_counts_only_approved_amendments_of_this_attempt(tmp_path_factory):
    for ignored in ('rejected', 'prior_attempt'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_settlement_counts_only_approved_amendments_of_this_attempt(
                db, submitted_attempt, ignored,
            )


async def _assert_settlement_counts_only_approved_amendments_of_this_attempt(db, submitted_attempt, ignored):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_attempt
    for number in (2, 3):
        if ignored == "rejected":
            await prior_amendment(a, db, number, [])
        else:
            earlier = await prior_amendment(a, db, number, [], status="completed", approved=True)
            earlier.dispatch_nonce = "previous-attempt"
            await db.commit()
    fact = await record_changes(db, a)
    await end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
        dispatch_nonce=a.item.dispatch_nonce, reason="Settle an amendment below its cap")
    assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_settling_a_continuation_uses_the_amendment_caps(tmp_path_factory):
    for history, capped in (
        ((3, 0), True),
        ((2, 0), False),
        ((0, 8), True),
        ((0, 7), False),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_continuation = await _make_submitted_continuation(db, attempt, monkeypatch, history=history)
            await _assert_settling_a_continuation_uses_the_amendment_caps(
                db, submitted_continuation, capped,
            )


async def _assert_settling_a_continuation_uses_the_amendment_caps(db, submitted_continuation, capped):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_continuation
    fact = await record_changes(db, a)
    decision = dict(review_id=fact.id, leader_member_id=a.leader.id,
                    dispatch_nonce=a.item.dispatch_nonce, reason="Settle the submitted continuation")
    await end_submitted_revision(db, a.item, **decision)
    await db.refresh(fact)
    assert a.revision.origin_kind == "continuation"
    assert a.revision.status == "superseded" and fact.status == "consumed"
    assert a.item.active_scope_revision == a.revision.revision and a.item.ack_received_at is None
    assert a.workspace.leased_item_id == a.item.id

    if capped:
        assert a.item.dispatch_status == "escalated"
        assert a.item.escalation_reason == "amendment_budget_exhausted"
        settled_at = a.revision.completed_at
        replay = await end_submitted_revision(db, a.item, **decision)
        assert replay.id == a.revision.id and replay.completed_at == settled_at
        revision, _, created = await github_approval_service.create_continuation_request(
            db, a.item, a.scope, **amendment(a))
        assert created and revision.status == "proposed" and revision.revision == a.revision.revision + 1
        assert revision.originating_escalation_reason == "amendment_budget_exhausted"
    else:
        assert a.item.dispatch_status == "dispatched" and a.item.escalation_reason is None
        with pytest.raises(GithubApprovalError, match="continuation_not_escalated"):
            await github_approval_service.create_continuation_request(db, a.item, a.scope, **amendment(a))
        revision, _, created = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
        assert created and revision.origin_kind == "scope_amendment" and revision.status == "proposed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("submitted_attempt", [3], indirect=True)
async def test_cap_escalation_rolls_back_if_hold_arrives_during_settlement(db, submitted_attempt, monkeypatch):
    from app.services import github_coordination_service as coordination
    from app.services import github_terminal_revision_service as terminal

    a = submitted_attempt
    fact = await record_changes(db, a)
    original_audit = terminal._review_audit

    async def audit_then_hold(*args, **kwargs):
        await original_audit(*args, **kwargs)
        monkeypatch.setattr(coordination, "hold_code", lambda: "factory_hold")

    monkeypatch.setattr(terminal, "_review_audit", audit_then_hold)
    with pytest.raises(GithubApprovalError, match="stale_revision_review"):
        await terminal.end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
            dispatch_nonce=a.item.dispatch_nonce, reason="Settle with a concurrent hold")
    await db.refresh(a.item)
    await db.refresh(a.revision)
    await db.refresh(fact)
    assert a.item.dispatch_status == "verifying" and a.item.escalation_reason is None
    assert a.item.ack_received_at is not None
    assert a.revision.status == "submitted" and fact.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_fact_rejects_unbound_or_positive_authority(tmp_path_factory):
    for invalid in ('owner', 'old_head', 'wrong_verdict', 'unassigned'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            a = submitted_attempt
            kwargs = {"owner": {"reviewer_member_id": a.owner.id}, "old_head": {"head_sha": "a" * 40},
                "wrong_verdict": {"verdict": "approved"}, "unassigned": {"reviewer_member_id": a.leader.id}}[invalid]
            with pytest.raises(GithubApprovalError):
                await record_changes(db, a, **kwargs)
            assert a.revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_settlement_revalidates_exact_current_disposition(tmp_path_factory):
    for change in ('withdraw', 'reviewer', 'head', 'lease', 'leader'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_review_settlement_revalidates_exact_current_disposition(
                db, submitted_attempt, change,
            )


async def _assert_review_settlement_revalidates_exact_current_disposition(db, submitted_attempt, change):
    from app.services.github_terminal_revision_service import end_submitted_revision, withdraw_revision_review
    a = submitted_attempt
    review = await record_changes(db, a)
    if change == "withdraw":
        await withdraw_revision_review(db, a.item, review_id=review.id,
            reviewer_member_id=a.reviewer.id, dispatch_nonce=a.item.dispatch_nonce)
    elif change == "reviewer":
        a.watch.reviewer_member_id = a.leader.id
    elif change == "head":
        a.pull["head"]["sha"] = "a" * 40
    elif change == "lease":
        a.workspace.lease_token = "replacement-lease"
    await db.commit()
    with pytest.raises(GithubApprovalError):
        await end_submitted_revision(db, a.item, review_id=review.id,
            leader_member_id=a.owner.id if change == "leader" else a.leader.id,
            dispatch_nonce=a.item.dispatch_nonce, reason="Cannot use stale disposition")
    await db.refresh(a.revision)
    assert a.revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_round_replay_never_consumes_another_unit(tmp_path_factory):
    for state in ('approved', 'rejected', 'active'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_amendment_round_replay_never_consumes_another_unit(db, healthy_attempt, state)


async def _assert_amendment_round_replay_never_consumes_another_unit(db, healthy_attempt, state):
    a = healthy_attempt
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision="rejected" if state == "rejected" else "approved",
        reason="Decision", request_id=approval.id)
    if state == "active":
        await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
        await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
        await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
            authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
            dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    replay = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    assert replay[0].id == revision.id and not replay[2] and a.item.approval_round_count == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_cancellation_of_amendment_leaves_supported_recovery_reason(db, submitted_attempt):
    a = submitted_attempt
    await github_approval_service.cancel_active_continuation(db, a.item, revision_number=a.revision.revision,
        dispatch_nonce=a.item.dispatch_nonce, reason="Operator stops submitted amendment")
    assert a.item.escalation_reason == "plan_blocked"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_already_charged_diagnostic_head_still_requires_restored_tree(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    revision = await submitted(a, db, diagnostic=True)
    revision.failed_head_count = 1
    revision.last_failed_head_sha = a.head
    a.item.diagnostic_retry_count = 1
    a.item.diagnostic_last_verified_sha = a.head
    await db.commit()
    monkeypatch.setattr(github_client, "get_commit_snapshot", AsyncMock(return_value=
        GithubCommitSnapshot(sha=a.head, tree_sha="b" * 40)))
    with pytest.raises(GithubApprovalError, match="diagnostic_head_unrestored"):
        await github_approval_service.cancel_active_continuation(db, a.item, revision_number=1,
            dispatch_nonce=a.item.dispatch_nonce, reason="Budget is not restoration")
    assert revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_record_rechecks_authority_after_github_await(tmp_path_factory):
    for change in (
        'leader',
        'owner',
        'lease',
        'scope',
        'team',
        'pause',
        'hold',
        'approval',
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_review_record_rechecks_authority_after_github_await(
                db, submitted_attempt, monkeypatch, change,
            )


async def _assert_review_record_rechecks_authority_after_github_await(db, submitted_attempt, monkeypatch, change):
    from app.models.database import GithubOwnerObservationPause
    from app.services import github_coordination_service
    a = submitted_attempt
    state = {"hold": None}
    monkeypatch.setattr(github_coordination_service, "hold_code", lambda: state["hold"])
    async def mutate(*args, **kwargs):
        if change == "leader":
            a.preset.leader_slot_id = a.reviewer.team_slot_id
        elif change == "owner":
            a.item.owner_slot_id = a.reviewer.team_slot_id
        elif change == "lease":
            a.workspace.lease_token = "rotated"
        elif change == "scope":
            a.scope.enabled = False
        elif change == "team":
            a.preset.autonomy_enabled = False
        elif change == "pause":
            db.add(GithubOwnerObservationPause(work_item_id=a.item.id, wait_key="synthetic-wait",
                authority_sha256="synthetic-authority", deadline=datetime.utcnow(), status="paused"))
        elif change == "approval":
            stored = await db.get(GithubApprovalRequest, a.revision.approval_request_id)
            stored.status = "superseded"
        else:
            state["hold"] = "factory_hold"
        await db.commit()
        return a.pull
    monkeypatch.setattr(github_client, "get_pull", mutate)
    with pytest.raises(GithubApprovalError):
        await record_changes(db, a)
    await db.refresh(a.revision)
    assert a.revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_http_routes_derive_identity_and_hide_private_binding(db, submitted_attempt):
    from app.api.v1 import agent_teams
    from app.models.schemas import GithubRevisionReviewCreate, GithubSubmittedRevisionEnd
    from app.models.database import MailAgentSession
    a = submitted_attempt
    reviewer_session = MailAgentSession(member_id=a.reviewer.id, provider="codex-cli", source="mcp",
        session_key="synthetic-reviewer", cwd=str(a.repo), team_preset_id=a.preset.id,
        team_slot_id=a.reviewer.team_slot_id, mailbox_status="connected",
        capability_token_hash="synthetic-reviewer-token", bound_pane_pid=1003, bound_pane_proc_start="start-3")
    db.add(reviewer_session)
    await db.commit()
    response = await agent_teams.record_github_revision_review(a.item.id, GithubRevisionReviewCreate(
        dispatch_nonce=a.item.dispatch_nonce, revision=a.revision.revision, head_sha=a.head,
        summary="Changes required", evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-123",
        cause="missing or wrong test"),
        reviewer_session, db)
    assert response.reviewer_member_id == a.reviewer.id
    assert response.cause_label == "missing or wrong test" and response.cause in response.cause_options
    assert not {"expected_lease_token_hash", "dispatch_nonce", "watch_id"} & response.model_dump().keys()
    leader_session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.leader.id))
    ended = await agent_teams.end_github_submitted_revision(a.item.id, GithubSubmittedRevisionEnd(
        review_id=response.id, dispatch_nonce=a.item.dispatch_nonce, reason="Settle negative review"), leader_session, db)
    assert ended.status == "superseded" and ended.origin_kind == "scope_amendment"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_revision_review_records_custom_cause_and_links_a_prior_head_finding(db, submitted_attempt):
    from app.models.database import GithubHeadReview
    from app.models.schemas import GithubReviewCorrection
    from app.services.github_review_causes import blocking_reviews

    a = submitted_attempt
    previous = GithubHeadReview(
        work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, pr_number=a.item.pr_number,
        head_sha="e" * 40 if a.head != "e" * 40 else "f" * 40,
        reviewer_member_id=a.reviewer.id, verdict="changes_required", summary="Prior finding",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-122",
    )
    a.scope.review_causes = ["Expected output differs", "Missing boundary case"]
    db.add(previous)
    await db.commit()
    negative = await record_changes(db, a, cause="Expected output differs")
    assert negative.cause_options == ["Expected output differs", "Missing boundary case"]
    a.scope.review_causes = ["Changed for later reviews"]
    await db.commit()
    replay = await record_changes(db, a, cause=negative.cause)
    assert replay.id == negative.id and replay.cause_options == ["Expected output differs", "Missing boundary case"]
    findings = {(row.review_kind, row.review_id): row for row in await blocking_reviews(db, a.item)}
    assert findings["revision", negative.id].cause_label == "Expected output differs"
    assert findings["head", previous.id].cause_label == "cause not recorded"

    correction = GithubReviewCorrection(review_kind="head", review_id=previous.id,
                                        regression_test="tests/test_output.py::test_edge")
    accepted = await record_accepted(db, a, corrections=[correction])
    assert accepted.verdict == "accepted" and previous.corrected_head_sha == a.head
    assert previous.regression_test == "tests/test_output.py::test_edge" and previous.cause_options is None
    await db.refresh(negative)
    assert negative.cause == "Expected output differs" and negative.corrected_head_sha is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_entry_point_retains_authority_guards(tmp_path_factory):
    for invalid in (
        'owner',
        'slot',
        'nonce',
        'lease',
        'phase',
        'disabled',
        'team',
        'hold',
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_amendment_entry_point_retains_authority_guards(
                db, healthy_attempt, monkeypatch, invalid,
            )


async def _assert_amendment_entry_point_retains_authority_guards(db, healthy_attempt, monkeypatch, invalid):
    from app.services import github_coordination_service
    a = healthy_attempt
    args = amendment(a)
    if invalid == "owner": args['authenticated_owner_member_id'] = a.leader.id
    elif invalid == "slot": args['authenticated_owner_slot_id'] = a.leader.team_slot_id
    elif invalid == "nonce": args['dispatch_nonce'] = "stale"
    elif invalid == "lease": args['lease_token'] = "stale"
    elif invalid == "phase": args['phase'] = "diagnostic"
    elif invalid == "disabled": a.scope.enabled = False
    elif invalid == "team": a.preset.autonomy_enabled = False
    else: monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "factory_hold")
    await db.commit()
    with pytest.raises(GithubApprovalError):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **args)
    assert a.item.approval_round_count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_amendment_fences_changes_during_remote_read(tmp_path_factory):
    for change in ('lease', 'scope', 'round', 'head', 'cap'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_scope_amendment_fences_changes_during_remote_read(
                db, healthy_attempt, monkeypatch, change,
            )


async def _assert_scope_amendment_fences_changes_during_remote_read(db, healthy_attempt, monkeypatch, change):
    a = healthy_attempt
    a.item.pr_number = 5
    await db.commit()
    async def mutate(*args, **kwargs):
        if change == "lease": a.workspace.lease_token = "replacement"
        elif change == "scope": a.scope.enabled = False
        elif change == "round": a.item.approval_round_count += 1
        elif change == "cap":
            await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == a.scope.id)
                .values(max_scope_amendments=0).execution_options(synchronize_session=False))
        else:
            (a.repo / "src/base.py").write_text("BASE = 'raced'\n")
            subprocess.run(["git", "-C", str(a.repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(a.repo), "-c", "user.name=Fixture", "-c",
                "user.email=fixture@example.invalid", "commit", "-qm", "raced"], check=True)
        await db.commit()
        return a.pull
    monkeypatch.setattr(github_client, "get_pull", mutate)
    item_id = a.item.id
    with pytest.raises(GithubApprovalError, match="amendment_count_limit" if change == "cap" else None):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    assert not await db.scalar(select(GithubApprovalRequest.id).where(
        GithubApprovalRequest.work_item_id == item_id, GithubApprovalRequest.request_kind == 'continuation'))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_submitted_cancellation_rejects_late_authority_or_tree_change(tmp_path_factory):
    for change in ('tree', 'lease', 'owner', 'hold', 'scope'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_submitted_cancellation_rejects_late_authority_or_tree_change(
                db, healthy_attempt, monkeypatch, change,
            )


async def _assert_submitted_cancellation_rejects_late_authority_or_tree_change(db, healthy_attempt, monkeypatch, change):
    from app.services import github_coordination_service
    a = healthy_attempt
    revision = await submitted(a, db, diagnostic=True)
    state = {"hold": None}
    monkeypatch.setattr(github_coordination_service, 'hold_code', lambda: state['hold'])
    calls = 0
    async def mutate(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            if change == 'tree': revision.baseline_tree_sha = 'b' * 40
            elif change == 'lease': a.workspace.lease_token = 'replaced'
            elif change == 'owner': a.item.owner_slot_id = a.leader.team_slot_id
            elif change == 'scope': a.scope.enabled = False
            else: state['hold'] = 'factory_hold'
            await db.commit()
        return a.pull
    monkeypatch.setattr(github_client, 'get_pull', mutate)
    # A tree changed during the read must not become a new restoration authority.
    monkeypatch.setattr(github_client, 'get_commit_snapshot', AsyncMock(return_value=
        GithubCommitSnapshot(sha=a.head, tree_sha='b' * 40 if change == 'tree' else a.tree)))
    with pytest.raises(GithubApprovalError):
        await github_approval_service.cancel_active_continuation(db, a.item,
            revision_number=1, dispatch_nonce=a.item.dispatch_nonce, reason='Late state must refuse')
    await db.refresh(revision)
    assert revision.status == 'submitted'


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_submitted_verification_replaces_stale_cached_head_with_observed_current_head(db):
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
        dispatch_nonce="stale-observation", active_scope_revision=1, verification_head_sha="old-head")
    revision, _ = await _implementation_revision(db, scope, item, slot, member)
    client = _Client(check_runs=[{"name": "backend", "status": "completed", "conclusion": "cancelled"}])
    await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(item)
    assert item.verification_head_sha == revision.submitted_head_sha == "sha"
    assert item.verification_started_at and item.retry_count == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_http_entry_and_decided_replay_preserve_server_origin(db, healthy_attempt):
    from app.api.v1 import agent_teams
    from app.models.schemas import GithubScopeAmendmentCreate
    a = healthy_attempt
    args = amendment(a)
    args.pop('authenticated_owner_member_id')
    args.pop('authenticated_owner_slot_id')
    request = GithubScopeAmendmentCreate(**args)
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.owner.id))
    first = await agent_teams.request_github_scope_amendment(a.item.id, request, session, db)
    assert first.revision.origin_kind == 'scope_amendment'
    await github_approval_service.decide_continuation(db, a.item,
        authenticated_leader_member_id=a.leader.id, decision='rejected', reason='Keep a bounded record',
        request_id=first.approval.id)
    replay = await agent_teams.request_github_scope_amendment(a.item.id, request, session, db)
    assert replay.revision.id == first.revision.id and replay.approval.status == 'rejected'
    assert a.item.approval_round_count == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendments_retain_all_stricter_shared_budgets(tmp_path_factory):
    for limit in ('paths', 'commands', 'revisions', 'failures'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_amendments_retain_all_stricter_shared_budgets(db, healthy_attempt, limit)


async def _assert_amendments_retain_all_stricter_shared_budgets(db, healthy_attempt, limit):
    a = healthy_attempt
    args = amendment(a)
    if limit == 'paths':
        a.scope.max_scope_paths = 1
    elif limit == 'commands':
        a.scope.max_scope_commands = 1
        args['allowed_commands'] = ['pytest -q', 'npm test']
    else:
        past = await prior_amendment(a, db, 1, ['src/past.py'])
        if limit == 'revisions': a.scope.max_continuation_revisions = 1
        else:
            past.failed_head_count = 1
            a.scope.max_continuation_failed_heads = 1
    await db.commit()
    with pytest.raises(GithubApprovalError):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **args)
    assert a.item.approval_round_count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_audit_retains_safe_disposition_identity(db, submitted_attempt):
    from app.models.database import FactoryAuditEvent
    a = submitted_attempt
    fact = await record_changes(db, a)
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == 'revision_review'))
    assert event.after_values['review_id'] == fact.id
    assert event.after_values['reviewer_member_id'] == a.reviewer.id
    assert event.after_values['head_sha'] == a.head
    assert event.after_values['verdict'] == 'changes_required'
    assert 'expected_lease_token_hash' not in event.after_values


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_inconclusive_runs_are_visible_without_failure_charge(tmp_path_factory):
    for conclusion in ('cancelled', 'timed_out'):
        async with _amendment_case(tmp_path_factory) as (db, _, _):
            await _assert_diagnostic_inconclusive_runs_are_visible_without_failure_charge(db, conclusion)


async def _assert_diagnostic_inconclusive_runs_are_visible_without_failure_charge(db, conclusion):
    from tests.agent_teams.test_github_verification_service import _diagnostic_revision
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status='dispatched', pr_number=5, owner_slot_id=slot.id,
        dispatch_nonce='inconclusive-diagnostic', active_scope_revision=1, attempt_phase='diagnostic')
    revision, _ = await _diagnostic_revision(db, scope, item, slot, member)
    client = _Client(check_runs=[{'name': 'diagnostic', 'status': 'completed', 'conclusion': conclusion}])
    for _ in range(2):
        await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(revision)
    assert revision.failed_head_count == item.diagnostic_retry_count == item.retry_count == 0
    assert revision.status == 'active' and conclusion in item.status_note
    assert revision.evidence['diagnostic_observations']['sha']['state'] == 'pending'
    assert client.merge_calls == client.ready_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_escalated_closed_pr_settlement_rechecks_after_second_read(tmp_path_factory):
    for change in ('pause', 'hold', 'reopened', 'head', 'lease'):
        async with _amendment_case(tmp_path_factory) as (db, _, monkeypatch):
            await _assert_escalated_closed_pr_settlement_rechecks_after_second_read(
                db, monkeypatch, change,
            )


async def _assert_escalated_closed_pr_settlement_rechecks_after_second_read(db, monkeypatch, change):
    from app.models.database import GithubOwnerObservationPause
    from app.services import github_coordination_service
    scope = await _scope(db)
    (await db.get(AgentTeamPreset, scope.preset_id)).autonomy_enabled = True
    scope.enabled = True
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status='escalated', escalation_reason='plan_blocked',
        pr_number=5, owner_slot_id=slot.id, dispatch_nonce='closed-race', active_scope_revision=1)
    revision, workspace = await _implementation_revision(db, scope, item, slot, member)
    revision.submitted_head_sha = 'a' * 40
    revision.expected_lease_token_hash = github_approval_service.lease_token_hash(workspace.lease_token)
    await db.commit()
    client = _Client(pull={'number': 5, 'state': 'closed', 'merged': False, 'merged_at': None,
        'head': {'sha': 'a' * 40}})
    state = {'hold': None}
    monkeypatch.setattr(github_coordination_service, 'hold_code', lambda: state['hold'])
    original = client.get_pull
    async def mutate(*args, **kwargs):
        if client.pull_calls == 1:
            if change == 'pause':
                db.add(GithubOwnerObservationPause(work_item_id=item.id, wait_key='closed-wait',
                    authority_sha256='synthetic-authority', deadline=datetime.utcnow(), status='paused'))
            elif change == 'hold': state['hold'] = 'factory_hold'
            elif change == 'reopened': client.pull['state'] = 'open'
            elif change == 'head': client.pull['head']['sha'] = 'b' * 40
            else: workspace.lease_token = 'rotated'
            await db.commit()
        return await original(*args, **kwargs)
    client.get_pull = mutate
    await github_verification_service.process_scope(db, scope, client=client)
    await db.refresh(revision)
    await db.refresh(item)
    assert revision.status == 'submitted'
    assert item.dispatch_status == 'escalated' and item.retry_count == 0
    assert client.merge_calls == client.ready_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize('db', ['concurrent'], indirect=True)
@pytest.mark.parametrize('operation', ['request', 'activate'])
async def test_concurrent_amendment_writers_share_the_last_budget_unit(db, healthy_attempt, monkeypatch, operation):
    import asyncio
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.models.database import GithubAttemptScopeRevision, GithubWorkItem
    from app.services.github_workspace_service import github_workspace_service
    a = healthy_attempt
    await prior_amendment(a, db, 1, ['src/past1.py'])
    await prior_amendment(a, db, 2, ['src/past2.py'])
    revision_id = None
    if operation == 'activate':
        revision, approval, _ = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a))
        revision_id = revision.id
        await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
        await github_approval_service.decide_continuation(db, a.item,
            authenticated_leader_member_id=a.leader.id, decision='approved', reason='Last bounded unit',
            request_id=approval.id)
        await github_approval_service.ensure_continuation_decision_message(db, a.item, approval, revision)
        await github_approval_service.deliver_approved_continuation(db, a.item, approval, revision)
    item_id, scope_id = a.item.id, a.scope.id
    args = amendment(a)
    await db.commit()
    ready, arrived = asyncio.Event(), 0
    original = github_workspace_service.attest_head
    async def barrier(*args, **kwargs):
        nonlocal arrived
        result = await original(*args, **kwargs)
        arrived += 1
        if arrived == 2: ready.set()
        await asyncio.wait_for(ready.wait(), timeout=10)
        return result
    monkeypatch.setattr(github_workspace_service, 'attest_head', barrier)
    maker = async_sessionmaker(db.bind, expire_on_commit=False)
    async def run_one():
        async with maker() as isolated:
            item = await isolated.get(GithubWorkItem, item_id)
            scope = await isolated.get(TeamGithubScope, scope_id)
            try:
                if operation == 'request':
                    return await github_approval_service.create_scope_amendment_request(isolated, item, scope, **args)
                row = await isolated.get(GithubAttemptScopeRevision, revision_id)
                return await github_dispatch_service.activate_continuation_revision(isolated, item, scope, row,
                    authenticated_owner_member_id=args['authenticated_owner_member_id'],
                    authenticated_owner_slot_id=args['authenticated_owner_slot_id'],
                    dispatch_nonce=args['dispatch_nonce'], lease_token=args['lease_token'])
            except ValueError as exc:
                await isolated.rollback()
                return exc
    results = await asyncio.gather(run_one(), run_one())
    assert sum(not isinstance(row, Exception) for row in results) == 1
    rows = list((await db.scalars(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item_id).execution_options(populate_existing=True))).all())
    assert len(rows) == 3 and sum(row.failed_head_count for row in rows) == 0
    await db.refresh(a.item)
    assert a.item.approval_round_count == 2
    if operation == 'activate':
        assert sum(row.status == 'active' for row in rows) == 1
        assert a.item.active_scope_revision == 3 and a.item.ack_received_at


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_http_rechecks_authenticated_session_after_await(tmp_path_factory):
    for change in ('session', 'pane', 'launch'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_amendment_http_rechecks_authenticated_session_after_await(
                db, healthy_attempt, monkeypatch, change,
            )


async def _assert_amendment_http_rechecks_authenticated_session_after_await(db, healthy_attempt, monkeypatch, change):
    from app.api.v1 import agent_teams
    from app.models.database import AgentTeamSlot
    from app.models.schemas import GithubScopeAmendmentCreate
    from fastapi import HTTPException
    a = healthy_attempt
    a.item.pr_number = 5
    await db.commit()
    args = amendment(a)
    args.pop('authenticated_owner_member_id')
    args.pop('authenticated_owner_slot_id')
    request = GithubScopeAmendmentCreate(**args)
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.owner.id))
    async def mutate(*args, **kwargs):
        if change == 'session': session.closed_at = datetime.utcnow()
        elif change == 'pane': monkeypatch.setattr(peer_process, 'pane_is_alive', lambda *_: False)
        else:
            slot = await db.get(AgentTeamSlot, a.owner.team_slot_id)
            slot.launch_options = {'changed': True}
        await db.commit()
        return a.pull
    monkeypatch.setattr(github_client, 'get_pull', mutate)
    item_id = a.item.id
    with pytest.raises(HTTPException):
        await agent_teams.request_github_scope_amendment(item_id, request, session, db)
    assert not await db.scalar(select(GithubApprovalRequest.id).where(
        GithubApprovalRequest.work_item_id == item_id, GithubApprovalRequest.request_kind == 'continuation'))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_does_not_advance_a_stopped_amendment_round(tmp_path_factory):
    for decision in (None, 'approved', 'rejected'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_verification_does_not_advance_a_stopped_amendment_round(
                db, healthy_attempt, decision,
            )


async def _assert_verification_does_not_advance_a_stopped_amendment_round(db, healthy_attempt, decision):
    a = healthy_attempt
    a.item.pr_number = 5
    a.item.dispatch_base_ref = 'release/v4.1'
    a.item.dispatch_status = 'verifying'
    await db.commit()
    revision, request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    if decision:
        await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
        await github_approval_service.decide_continuation(db, a.item,
            authenticated_leader_member_id=a.leader.id, decision=decision, reason='Stopped round',
            request_id=request.id)
        if decision == 'rejected':
            notice, _ = await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
            assert "A new amendment is necessary." in notice.body_markdown
    client = _Client(pull=a.pull, check_runs=[{'name': 'backend', 'status': 'completed', 'conclusion': 'success'}])
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    assert a.item.dispatch_status == 'verifying' and a.item.ack_received_at is None
    assert a.item.active_scope_revision == 0 and a.item.retry_count == 0
    assert client.pull_calls == client.ready_calls == client.merge_calls == 0
    why = {None: "waits for the Leader's decision", 'approved': "waits for the owner's acknowledgement",
           'rejected': 'was rejected'}[decision]
    assert 'amendment revision 1' in a.item.status_note and why in a.item.status_note
    noted_at = a.item.updated_at
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)
    assert a.item.updated_at == noted_at, 'the reason is written once, not on every poll'


async def _prepare_open_pull(db, a, monkeypatch):
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    a.item.pr_number = 5
    a.item.dispatch_base_ref = "release/v4.1"
    a.scope.merge_policy = "auto"
    await db.commit()


async def _first_plan_amendment(db, a):
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.leader.id))
    await agent_mail.decide_work_item(MailDecisionRequest(
        work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, approval_request_id=a.approval.id,
        decision="approved", reason=a.approval.reason,
    ), session, db)
    assert (await github_dispatch_service.record_ack_received(db, a.item, a.scope)).ok
    revision, request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
    return revision, request


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("extra_file", [False, True])
async def test_rejection_restores_the_original_first_plan_merge_scope(db, healthy_attempt, monkeypatch, extra_file):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch, extra_file=extra_file)
    await _accept_head(db, a)
    revision, request = await _first_plan_amendment(db, a)
    assert a.item.ack_received_at is None
    await github_approval_service.decide_continuation(
        db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="rejected", reason="Keep the first plan", request_id=request.id)
    receipt, _ = await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
    await db.refresh(a.item)
    assert "Your first plan is valid again" in receipt.body_markdown
    assert a.item.ack_received_at == revision.previous_initial_ack_at
    assert a.item.ack_approval_round == a.approval.approval_round < a.item.approval_round_count

    await github_verification_service.process_scope(db, a.scope, client=client)
    if extra_file:
        assert a.item.status_note == "initial_paths_out_of_scope: 'src/added.py'"
        assert client.merge_calls == 0
    else:
        assert a.item.dispatch_status == "merged"
        assert client.merge_head_shas == [a.head]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancelled", "expired_pending", "expired_approved"])
async def test_an_unactivated_amendment_can_end_without_losing_the_first_plan(db, healthy_attempt, ending):
    a = healthy_attempt
    revision, request = await _first_plan_amendment(db, a)
    if ending == "cancelled":
        await github_approval_service.cancel(db, request, requester_member_id=a.owner.id)
    else:
        if ending == "expired_approved":
            await github_approval_service.decide_continuation(
                db, a.item, authenticated_leader_member_id=a.leader.id,
                decision="approved", reason="Await owner", request_id=request.id)
        assert await github_approval_service.expire_continuation_if_needed(
            db, request, revision, now=revision.expires_at) == ending
    await db.refresh(a.item)
    assert a.item.ack_received_at is not None
    assert a.item.active_scope_revision == 0
    assert await github_verification_service._approval_gate_reason(db, a.scope, a.item) is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["owner", "leader", "dispatch", "lease"])
async def test_amendment_expiry_cannot_restore_an_ack_for_a_changed_binding(db, healthy_attempt, binding):
    a = healthy_attempt
    revision, request = await _first_plan_amendment(db, a)
    if binding in {"owner", "leader"}:
        slot, _, _ = await new_amendment_owner(db, a)
        if binding == "owner":
            a.item.owner_slot_id = slot.id
        else:
            a.preset.leader_slot_id = slot.id
    elif binding == "dispatch":
        a.item.dispatch_nonce = "later-fixture-dispatch"
    else:
        a.workspace.leased_item_id = a.workspace.lease_token = None
    await db.commit()

    assert await github_approval_service.expire_continuation_if_needed(
        db, request, revision, now=revision.expires_at) == "expired_pending"
    await db.refresh(a.item)
    assert a.item.ack_received_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("release_at", ["before_merge", "last_path_read"])
async def test_the_merge_gate_rechecks_a_restored_acknowledgements_lease(
    db, healthy_attempt, monkeypatch, release_at,
):
    a = healthy_attempt
    client, _ = await initial_path_merge_case(db, a, monkeypatch)
    await _accept_head(db, a)
    _, request = await _first_plan_amendment(db, a)
    await github_approval_service.decide_continuation(
        db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="rejected", reason="Keep original", request_id=request.id)
    assert await github_verification_service._approval_gate_reason(db, a.scope, a.item) is None

    async def release():
        a.workspace.leased_item_id = a.workspace.lease_token = None
        await db.commit()

    reads = 0
    initial_paths = github_verification_service._initial_merge_paths

    async def release_after_final_read(*args):
        nonlocal reads
        paths = await initial_paths(*args)
        reads += 1
        if reads == 2:
            await release()
        return paths

    if release_at == "before_merge":
        await release()
    else:
        monkeypatch.setattr(github_verification_service, "_initial_merge_paths", release_after_final_read)
    await github_verification_service.process_scope(db, a.scope, client=client)
    assert client.merge_calls == 0
    if release_at == "before_merge":
        assert "stale round" in a.item.status_note
    else:
        assert reads == 2 and a.workspace.leased_item_id is None


async def _continue_after_a_rejected_amendment(db, a, monkeypatch, phase="implementation"):
    """#3426: a rejected amendment (revision 1), then an approved and acknowledged continuation (revision 2)."""
    await _prepare_open_pull(db, a, monkeypatch)
    rejected, request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, rejected)
    await github_approval_service.decide_continuation(db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="rejected", reason="Not needed", request_id=request.id)
    return await _continue_attempt(db, a, phase)


async def _continue_attempt(db, a, phase="implementation"):
    if a.item.dispatch_status != "escalated":
        await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    proposal = amendment(a, ["src/base.py"])
    if phase == "diagnostic":
        proposal.update(phase=phase, allowed_actions=["revert_diagnostic_changes"])
    revision, approval, _ = await github_approval_service.create_continuation_request(
        db, a.item, a.scope, **proposal)
    await approve_and_activate_revision(db, a, revision, approval)
    await db.refresh(a.item)
    return revision, approval


async def _accept_continuation(db, a, monkeypatch, revision):
    from app.services.github_ci_watch_service import github_ci_watch_service
    monkeypatch.setattr(github_ci_watch_service, "_wake", AsyncMock(return_value=True))  # it needs a live terminal
    await submit_revision(db, a, revision)
    await bind_submitted_review(db, a, revision)
    await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == a.reviewer.team_slot_id).values(role="verifier"))
    await require_jobs(db, a, monkeypatch)
    await settle_accepted(db, a, await record_accepted(db, a))
    await db.refresh(a.item)
    assert (a.item.dispatch_status, revision.status) == ("verifying", "completed")
    return _HoldClient(pull=a.pull, check_runs=green_runs(a.head))


async def _poll(db, a, client):
    await github_verification_service.process_scope(db, a.scope, client=client)
    await db.refresh(a.item)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("by_hand,recorded,diagnostic", [
    pytest.param(False, True, False, id="automatic"),
    pytest.param(False, True, True, id="automatic_after_a_diagnostic"),
    pytest.param(True, True, False, id="by_hand"),
    pytest.param(False, False, False, id="automatic_activated_before_the_fix"),
    pytest.param(True, False, False, id="by_hand_activated_before_the_fix"),
])
async def test_accepted_work_after_a_rejected_amendment_is_merged(
    db, healthy_attempt, monkeypatch, by_hand, recorded, diagnostic,
):
    a = healthy_attempt
    revision, approval = await _continue_after_a_rejected_amendment(
        db, a, monkeypatch, phase="diagnostic" if diagnostic else "implementation")
    if diagnostic:
        await github_verification_service.submit_diagnostic_completion(
            db, a.item, a.scope, authenticated_owner_member_id=a.owner.id,
            authenticated_owner_slot_id=a.owner.team_slot_id, revision_number=revision.revision,
            dispatch_nonce=a.item.dispatch_nonce, current_head_sha=a.head, result_summary="Found the cause",
            evidence={}, lease_token=a.workspace.lease_token)
        await db.refresh(a.item)
        revision, approval = await _continue_attempt(db, a)
    client = await _accept_continuation(db, a, monkeypatch, revision)
    if not recorded:  # what an older version left behind: the acknowledgement stayed empty and one round behind
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == a.item.id).values(
            ack_received_at=None, ack_approval_round=1))
        await db.commit()
    if by_hand:
        client.pull.update(state="closed", merged=True, merged_at="2026-12-28T10:00:00Z")
    await _poll(db, a, client)
    if recorded or by_hand:
        assert a.item.dispatch_status == "merged", a.item.status_note
        assert client.merge_head_shas == ([] if by_hand else [a.head])
        if recorded:
            assert (a.item.ack_approval_round, a.item.ack_approver_member_id, a.item.ack_evidence_message_id) == (
                approval.approval_round, a.leader.id, approval.decision_message_id)
    else:  # the merge gate does not trust the old record: a person merges
        assert a.item.dispatch_status == "ready_for_review" and "stale round" in a.item.status_note
        assert client.merge_calls == 0


async def _on_a_later_revision(db, a, monkeypatch, number=1, state="completed"):
    """#3649: the item on its acknowledged amendment ``number``; 'completed' also has an accepted, green, ready head."""
    a.scope.max_scope_amendments = a.scope.max_scope_amendment_requests = 9
    a.scope.max_continuation_revisions = a.scope.max_continuation_failed_heads = 19
    a.scope.review_hold_label = "review-hold"
    await _prepare_open_pull(db, a, monkeypatch)
    for step in range(1, number + 1):
        revision, approval, _ = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, ["src/base.py", *(f"src/step-{n}.py" for n in range(1, step + 1))]))
        await approve_and_activate_revision(db, a, revision, approval)
        await db.refresh(a.item)
    assert (a.item.active_scope_revision, revision.status) == (number, "active")
    a.base, a.base_approval = revision, approval
    if state == "completed":
        return await _accepted_client(db, a, monkeypatch)
    return _HoldClient(pull=a.pull, check_runs=green_runs(a.head))


async def _accepted_client(db, a, monkeypatch):
    client = await _accept_continuation(db, a, monkeypatch, a.base)
    client.issue["number"] = a.item.issue_number  # the hold label is read from the item's own issue
    return client


async def _request_another(db, a, name="another"):
    revision, request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a, [*a.base.allowed_paths, f"src/{name}.py"]))
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
    assert a.item.ack_received_at is None
    return revision, request


async def _end_unacknowledged(db, a, revision, request, ending="rejected"):
    if ending == "withdrawn":
        await github_approval_service.cancel(db, request, requester_member_id=a.owner.id)
    if ending in ("rejected", "expired_approved"):
        await github_approval_service.decide_continuation(
            db, a.item, authenticated_leader_member_id=a.leader.id, request_id=request.id,
            decision="rejected" if ending == "rejected" else "approved", reason="Decision")
    if ending.startswith("expired"):
        assert await github_approval_service.expire_continuation_if_needed(
            db, request, revision, now=revision.expires_at) == ending
    await db.refresh(a.item)
    await db.refresh(revision)


ENDINGS = ["rejected", "withdrawn", "expired_pending", "expired_approved"]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("number", [1, 3])
async def test_accepted_work_on_a_later_revision_merges_after_a_closed_amendment(
    db, healthy_attempt, monkeypatch, number, ending,
):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch, number)
    before = (a.item.ack_received_at, a.item.ack_approval_round, a.item.ack_evidence_message_id)
    revision, request = await _request_another(db, a)
    await _poll(db, a, client)
    assert "waits for the Leader's decision" in a.item.status_note and client.merge_calls == 0
    await _end_unacknowledged(db, a, revision, request, ending)
    assert (a.item.ack_received_at, a.item.ack_approval_round, a.item.ack_evidence_message_id) == before
    assert a.item.active_scope_revision == number and a.item.ack_approval_round < a.item.approval_round_count
    assert "are stopped" not in a.item.status_note and "earlier approval is valid again" in a.item.status_note
    if ending == "rejected":
        receipt, _ = await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
        assert f"Your approved scope revision {number} is valid again." in receipt.body_markdown
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_head_shas) == ("merged", [a.head]), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("number,ending", [(1, ending) for ending in ENDINGS] + [(3, "rejected")])
async def test_an_active_later_revision_goes_on_after_a_closed_amendment(
    db, healthy_attempt, monkeypatch, number, ending,
):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch, number, state="active")
    acknowledged = a.item.ack_received_at
    await _end_unacknowledged(db, a, *await _request_another(db, a), ending)
    assert a.item.ack_received_at == acknowledged and a.item.dispatch_status == "dispatched"
    await _poll(db, a, client)
    assert a.item.dispatch_status == "dispatched" and client.merge_calls == 0
    client = await _accepted_client(db, a, monkeypatch)
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_head_shas) == ("merged", [a.head]), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_continuation_that_kept_the_first_acknowledgement_gets_it_back(db, healthy_attempt, monkeypatch):
    """An escalated item keeps its acknowledgement, so its continuation has the plan's approval, not its own."""
    a = healthy_attempt
    await _prepare_open_pull(db, a, monkeypatch)
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.leader.id))
    await agent_mail.decide_work_item(MailDecisionRequest(
        work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, approval_request_id=a.approval.id,
        decision="approved", reason=a.approval.reason), session, db)
    assert (await github_dispatch_service.record_ack_received(db, a.item, a.scope)).ok
    a.base, a.base_approval = await _continue_attempt(db, a)
    assert a.item.ack_evidence_message_id == a.approval.decision_message_id != a.base_approval.decision_message_id
    client = await _accepted_client(db, a, monkeypatch)
    await _end_unacknowledged(db, a, *await _request_another(db, a))
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_head_shas) == ("merged", [a.head]), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_second_closed_amendment_after_a_restored_one_restores_again(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    acknowledged = a.item.ack_received_at
    for name in ("second", "third"):
        await _end_unacknowledged(db, a, *await _request_another(db, a, name))
        assert a.item.ack_received_at == acknowledged
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_head_shas) == ("merged", [a.head]), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("gate,why", [
    ("head", "is not the settled head"), ("acceptance", "not promoted"), ("draft", "is draft"),
    ("hold", "held for independent review"), ("checks", "checks are not all green"),
])
async def test_a_restored_acknowledgement_skips_no_merge_gate(db, healthy_attempt, monkeypatch, gate, why):
    from app.models.database import GithubRevisionReview

    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    revision, request = await _request_another(db, a)
    if gate == "head":
        client.pull["head"] = dict(client.pull["head"], sha="f" * 40)
        client.check_runs = green_runs("f" * 40)
    elif gate == "acceptance":
        await db.execute(update(GithubRevisionReview).where(GithubRevisionReview.work_item_id == a.item.id)
                         .values(status="withdrawn"))
        await db.commit()
    elif gate == "draft":
        client.pull["draft"] = True
    elif gate == "hold":
        client.pull["labels"] = [{"name": "review-hold"}]
    else:
        client.check_runs = green_runs(a.head, conclusion="failure")
    await _end_unacknowledged(db, a, revision, request)
    assert a.item.ack_received_at is not None
    await _poll(db, a, client)
    assert a.item.dispatch_status != "merged" and client.merge_calls == 0
    assert why in a.item.status_note


async def _change_binding(db, a, binding):
    if binding in ("owner", "leader"):
        slot, _, _ = await new_amendment_owner(db, a)
        if binding == "owner":
            a.item.owner_slot_id = slot.id
        else:
            a.preset.leader_slot_id = slot.id
    elif binding == "lease":
        a.workspace.lease_token = "another-lease"
    elif binding == "base_superseded":
        a.base.status = "superseded"
    elif binding == "base_unacknowledged":
        a.base.acknowledged_at = None
    elif binding == "base_approval":
        a.base_approval.status = "superseded"
    elif binding == "base_decision_mail":
        (await db.get(MailMessage, a.base_approval.decision_message_id)).decision = "rejected"
    elif binding == "evidence":
        a.item.ack_evidence_message_id = a.approval.request_message_id
    elif binding == "round":
        a.item.ack_approval_round = 1
    elif binding == "epoch":
        a.item.ack_enforcement_epoch = None
    await db.commit()


BINDINGS = {
    "owner": "owner", "leader": "Leader", "lease": "lease", "base_superseded": None, "base_unacknowledged": "revision 1",
    "base_approval": "revision 1", "base_decision_mail": "revision 1", "evidence": "approval", "round": "approval",
    "epoch": "enforced",
}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("binding", BINDINGS)
async def test_a_changed_binding_keeps_the_later_revision_stopped_and_says_why(db, healthy_attempt, monkeypatch, binding):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    revision, request = await _request_another(db, a)
    await _change_binding(db, a, binding)
    await _end_unacknowledged(db, a, revision, request, "expired_pending")
    assert a.item.ack_received_at is None and revision.initial_ack_restored is False
    await _poll(db, a, client)
    assert a.item.dispatch_status == "verifying" and client.merge_calls == 0
    if BINDINGS[binding]:  # a superseded revision keeps its own reason
        assert "amendment revision 2 was expired. The earlier approval was not restored:" in a.item.status_note
        assert BINDINGS[binding] in a.item.status_note.partition("not restored:")[2].partition(". ")[0]
        noted_at = a.item.updated_at
        await _poll(db, a, client)
        assert a.item.updated_at == noted_at


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["base_approval", "base_decision_mail"])
async def test_an_ended_amendment_stops_active_work_without_a_pull_request(db, healthy_attempt, binding):
    a = healthy_attempt
    a.scope.max_scope_amendments = a.scope.max_scope_amendment_requests = 9
    a.scope.max_continuation_revisions = a.scope.max_continuation_failed_heads = 19
    a.base, a.base_approval = await _first_plan_amendment(db, a)
    await approve_and_activate_revision(db, a, a.base, a.base_approval)
    await db.refresh(a.item)
    assert a.item.pr_number is None and a.base.status == "active"
    revision, request = await _request_another(db, a)
    await _change_binding(db, a, binding)
    await _end_unacknowledged(db, a, revision, request, "withdrawn")
    client = _HoldClient(pull=a.pull)
    client.get_pull = AsyncMock(side_effect=AssertionError("no PR to read"))
    await _poll(db, a, client)
    assert a.item.ack_received_at is None and a.item.dispatch_status == "dispatched"
    assert "Work is stopped: scope amendment revision 2 was superseded." in a.item.status_note
    assert "revision 1 is not an approved and acknowledged revision" in a.item.status_note
    noted_at = a.item.updated_at
    await _poll(db, a, client)
    assert a.item.updated_at == noted_at
    if binding == "base_approval":
        a.base_approval.status = "approved"
    else:
        (await db.get(MailMessage, a.base_approval.decision_message_id)).decision = "approved"
    await db.commit()
    await _poll(db, a, client)
    assert a.item.ack_received_at is not None and "earlier approval is valid again" in a.item.status_note
    client.get_pull.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_amendment_stored_before_the_upgrade_stays_stopped(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    revision, request = await _request_another(db, a)
    revision.previous_initial_ack_at = None
    await db.commit()
    await _end_unacknowledged(db, a, revision, request)
    assert a.item.ack_received_at is None
    receipt, _ = await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
    assert "A new amendment is necessary." in receipt.body_markdown
    await _poll(db, a, client)
    assert "no earlier acknowledgement was saved" in a.item.status_note and client.merge_calls == 0


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("binding", [name for name in BINDINGS if name != "base_superseded"])
async def test_the_merge_gate_reads_the_proof_of_a_later_revision_again(db, healthy_attempt, monkeypatch, binding):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    await _end_unacknowledged(db, a, *await _request_another(db, a))
    assert await github_verification_service._approval_gate_reason(db, a.scope, a.item) is None
    await _change_binding(db, a, binding)
    reason = await github_verification_service._approval_gate_reason(db, a.scope, a.item)
    assert reason is not None and BINDINGS[binding] in reason
    await _poll(db, a, client)
    assert a.item.dispatch_status != "merged" and client.merge_calls == 0
    if binding == "owner":
        assert "Waiting for reviewer acceptance" in a.item.status_note
    else:
        assert reason in a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_missing_restored_merge_fence_keeps_its_refusal_on_the_item(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    await _end_unacknowledged(db, a, *await _request_another(db, a))
    with monkeypatch.context() as patch:
        patch.setattr(github_verification_service, "_restored_merge_fence", AsyncMock(return_value=None))
        await _poll(db, a, client)
        assert a.item.dispatch_status == "ready_for_review" and client.merge_calls == 0
        assert "the exact-head acceptance could not be verified" in a.item.status_note
    await _poll(db, a, client)
    assert a.item.dispatch_status == "merged" and client.merge_calls == 1


async def _accept_head(db, a, reviewed=0, verdict="accepted"):
    """A recorded verdict on the exact head, from a current verifier."""
    if not hasattr(a, "reviewer"):
        await bind_submitted_review(db, a, SimpleNamespace(revision=reviewed))
        (await db.get(AgentTeamSlot, a.reviewer.team_slot_id)).role = "verifier"
    review = GithubHeadReview(work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, pr_number=5,
        head_sha=a.head, scope_revision=reviewed, reviewer_member_id=a.reviewer.id, verdict=verdict, summary="Read",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-9")
    db.add(review)
    await db.commit()
    return review


LATE_CHANGES = {  # what a second session commits after the last ordinary checks: (row, values)
    "lease": ("workspace", {"lease_token": "another-lease"}), "policy": ("scope", {"merge_policy": "human"}),
    "review": ("review", {"status": "withdrawn"}), "reviewer": ("reviewer_slot", {"enabled": False}),
    "approval": ("proved", {"status": "superseded"}), "approval_link": ("proved", {"request_message_id": None}),
    "approval_round": ("proved", {"approval_round": 9}), "decision": ("decision", {"decision": "rejected"}),
    "amendment_round": ("ended", {"approval_round": 9}), "newer_verdict": None, "hold": None,
}
SETTLED_CHANGES = {"review_attempt": ("review", {"dispatch_nonce": "other"}), **{f"watch_{name}": ("watch", {name: value}) for
    name, value in {"dispatch_nonce": "other", "scope_revision": 9, "pr_number": 9, "owner_slot_id": 9, "head_sha": "f"}.items()}}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("db", ["concurrent_wal"], indirect=True)
@pytest.mark.parametrize("base,change", [*((base, name) for base in ("plan", "completed") for name in LATE_CHANGES),
                                         *(("completed", name) for name in SETTLED_CHANGES)])
async def test_the_restored_authority_is_the_last_check_before_the_merge(db, healthy_attempt, monkeypatch, base, change):
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.database import GithubMergeAttempt, GithubRevisionReview
    from app.services import github_coordination_service, github_head_acceptance_service

    a, gate_note = healthy_attempt, github_head_acceptance_service.gate_note
    if base == "plan":
        client, _ = await initial_path_merge_case(db, a, monkeypatch)
        monkeypatch.setattr(github_head_acceptance_service, "gate_note", gate_note)
        a.review, a.proved = await _accept_head(db, a), a.approval
        revision, a.ended = await _first_plan_amendment(db, a)
    else:
        client = await _on_a_later_revision(db, a, monkeypatch)
        a.review, a.proved = await db.scalar(select(GithubRevisionReview)), a.base_approval
        revision, a.ended = await _request_another(db, a)
    await _end_unacknowledged(db, a, revision, a.ended)
    a.decision = await db.get(MailMessage, a.proved.decision_message_id)
    a.reviewer_slot = await db.get(AgentTeamSlot, a.reviewer.team_slot_id)
    last_check = "_initial_merge_paths" if base == "plan" else "_ordinary_final_checks_stop"
    checks, calls = getattr(github_verification_service, last_check), []

    async def change_after_the_final_checks(*args, **kwargs):
        calls.append(await checks(*args, **kwargs))
        if len(calls) == 2 and change == "hold":
            monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold")
        elif len(calls) == 2:
            async with AsyncSession(db.bind) as other:
                if change == "newer_verdict":
                    await _accept_head(other, a, verdict="changes_required")
                else:
                    name, values = {**LATE_CHANGES, **SETTLED_CHANGES}[change]
                    row = getattr(a, name)
                    await other.execute(update(type(row)).where(type(row).id == row.id).values(**values))
                    await other.commit()
        return calls[-1]

    monkeypatch.setattr(github_verification_service, last_check, change_after_the_final_checks)
    await _poll(db, a, client)
    assert len(calls) == 2 and client.merge_calls == 0 and a.item.dispatch_status == "ready_for_review"
    attempt = (await db.execute(select(GithubMergeAttempt))).scalar_one()
    assert (attempt.status, attempt.reason) == ("refused", "hold" if change == "hold" else "authority_changed")
    if change != "hold":
        assert "Restored approval blocks merge:" in a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["verifying", "ready_for_review", "awaiting_human_review"])
@pytest.mark.parametrize("ended", [False, True])
async def test_a_stopped_completed_revision_merged_by_hand_is_settled(db, healthy_attempt, monkeypatch, status, ended):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    revision, request = await _request_another(db, a)
    if ended:
        revision.previous_initial_ack_at = None  # stopped by an older version
        await _end_unacknowledged(db, a, revision, request)
    a.item.dispatch_status = status
    await db.commit()
    completed_at = a.base.completed_at
    client.pull.update(state="closed", merged=True, merged_at="2026-12-31T05:50:00Z")
    await _poll(db, a, client)
    await db.refresh(a.base)
    assert (a.item.dispatch_status, client.merge_calls) == ("merged", 0), a.item.status_note
    assert (a.base.status, a.base.completed_at) == ("completed", completed_at)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["completed", "active"])
async def test_a_stopped_revision_merged_by_hand_at_another_head_is_not_recorded(db, healthy_attempt, monkeypatch, state):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch, state=state)
    await _request_another(db, a)
    client.pull["head"] = dict(client.pull["head"], sha="f" * 40)
    client.pull.update(state="closed", merged=True, merged_at="2026-12-31T05:50:00Z")
    await _poll(db, a, client)
    assert (a.item.dispatch_status, a.item.escalation_reason) == ("escalated", "continuation_invalid_state")
    assert "no merge was recorded" in a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_stopped_active_revision_merged_by_hand_at_an_accepted_head_is_settled(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch, state="active")
    await _request_another(db, a)
    await _accept_head(db, a, reviewed=1)
    client.pull.update(state="closed", merged=True, merged_at="2026-12-31T05:50:00Z")
    await _poll(db, a, client)
    await db.refresh(a.base)
    assert (a.item.dispatch_status, a.base.status) == ("merged", "completed"), a.item.status_note


async def _on_a_base(db, a, monkeypatch, base):
    """The item on its first plan ('plan', without a pull request), or on an active or completed revision 1."""
    if base != "plan":
        return await _on_a_later_revision(db, a, monkeypatch, state=base), await _request_another(db, a)
    revision, request = await _first_plan_amendment(db, a)
    return _HoldClient(pull=a.pull, check_runs=green_runs(a.head)), (revision, request)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("decided", [False, True], ids=["proposed", "approved"])
@pytest.mark.parametrize("base", ["plan", "active", "completed"])
async def test_the_poll_ends_an_expired_amendment_of_a_healthy_item(db, healthy_attempt, monkeypatch, base, decided):
    a = healthy_attempt
    client, (revision, request) = await _on_a_base(db, a, monkeypatch, base)
    if decided:
        await github_approval_service.decide_continuation(db, a.item, authenticated_leader_member_id=a.leader.id,
            decision="approved", reason="Not acknowledged in time", request_id=request.id)
    await _poll(db, a, client)
    await db.refresh(revision)
    assert revision.status == ("approved" if decided else "proposed") and a.item.ack_received_at is None
    revision.expires_at = datetime.utcnow() - timedelta(minutes=5)
    await db.commit()
    await _poll(db, a, client)
    await db.refresh(revision)
    assert (revision.status, revision.initial_ack_restored) == ("expired", True)
    assert a.item.ack_received_at == revision.previous_initial_ack_at
    assert a.item.dispatch_status == ("merged" if base == "completed" else "dispatched"), a.item.status_note
    if base != "completed":  # the owner has a way on: a new request is not refused
        again, _request, created = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, [*revision.allowed_paths, "src/later.py"]))
        assert created and again.status == "proposed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("record", [True, False], ids=["stored gap", "gap not noticed yet"])
@pytest.mark.parametrize("decided", ["before", "after"])
async def test_an_amendment_outlives_a_gap_and_a_poll(db, healthy_attempt, monkeypatch, record, decided):
    a = healthy_attempt
    client, (revision, request) = await _on_a_base(db, a, monkeypatch, "active")

    async def decide():
        await github_approval_service.decide_continuation(db, a.item, authenticated_leader_member_id=a.leader.id,
            decision="approved", reason=f"Approved {decided} the gap", request_id=request.id)
        await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
        await github_approval_service.deliver_approved_continuation(db, a.item, request, revision)

    if decided == "before":
        await decide()
    revision.expires_at = datetime.utcnow() - timedelta(hours=12, minutes=30)
    await db.commit()
    await asleep(db.bind, monkeypatch, record=record)
    await _poll(db, a, client)
    await db.refresh(revision)
    if decided == "after":
        await decide()
    assert revision.status == "approved" and await github_dispatch_service.activate_continuation_revision(
        db, a.item, a.scope, revision, authenticated_owner_member_id=a.owner.id,
        authenticated_owner_slot_id=a.owner.team_slot_id, dispatch_nonce=a.item.dispatch_nonce,
        lease_token=a.workspace.lease_token)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("db", ["concurrent"], indirect=True)
async def test_a_gap_that_is_stored_while_a_request_expires_keeps_it_open(db, healthy_attempt, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.database import GithubAttemptScopeRevision

    a = healthy_attempt
    _client, (revision, request) = await _on_a_base(db, a, monkeypatch, "active")
    revision.expires_at = datetime.utcnow() - timedelta(minutes=1)
    await db.commit()
    later = revision.expires_at + timedelta(hours=13)
    async with AsyncSession(db.bind) as other:
        await other.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id)
                            .values(expires_at=later))
        await other.commit()
    assert revision.expires_at < datetime.utcnow()  # read before the gap was stored
    assert await github_approval_service.expire_continuation_if_needed(db, request, revision) is None
    await db.commit()
    await db.refresh(revision)
    assert (revision.status, revision.expires_at) == ("proposed", later)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_nothing_expires_before_the_controller_knows_its_time_away(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    client, (revision, _request) = await _on_a_base(db, a, monkeypatch, "active")
    revision.expires_at = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    await start_without_database(monkeypatch)
    await _poll(db, a, client)
    await db.refresh(revision)
    assert revision.status == "proposed"


async def _temporary_stop(db, a, monkeypatch, stop):
    """Start one temporary stop and return the step that lifts it."""
    from app.models.database import GithubOwnerObservationPause
    from app.services import github_coordination_service

    if stop == "HOLD":
        held = ["operator_hold"]
        monkeypatch.setattr(github_coordination_service, "hold_code", lambda: held[0])
        return lambda: held.__setitem__(0, None)
    if stop == "paused":
        row = GithubOwnerObservationPause(work_item_id=a.item.id, wait_key="wait", authority_sha256="0" * 64,
                                          status="paused", deadline=datetime.utcnow() + timedelta(hours=1))
        db.add(row)
        lift = lambda: setattr(row, "status", "resumed")  # noqa: E731
    elif stop == "switched off":
        a.preset.autonomy_enabled = False
        lift = lambda: setattr(a.preset, "autonomy_enabled", True)  # noqa: E731
    else:
        a.item.handoff_state = "pending"
        lift = lambda: setattr(a.item, "handoff_state", None)  # noqa: E731
    await db.commit()
    return lift


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["HOLD", "paused", "switched off", "handoff"])
@pytest.mark.parametrize("base", ["plan", "completed"])
@pytest.mark.parametrize("ending", ["withdrawn", "expired_pending"])
async def test_an_amendment_that_ends_during_a_temporary_stop_is_restored_later(
    db, healthy_attempt, monkeypatch, base, stop, ending,
):
    a = healthy_attempt
    client, (revision, request) = await _on_a_base(db, a, monkeypatch, base)
    lift = await _temporary_stop(db, a, monkeypatch, stop)
    await _end_unacknowledged(db, a, revision, request, ending)
    await _poll(db, a, client)
    await db.refresh(revision)
    assert a.item.ack_received_at is None and not revision.initial_ack_restored and client.merge_calls == 0
    if base == "completed":
        assert stop in a.item.status_note and "checked again at each poll" in a.item.status_note
    lift()
    await db.commit()
    await _poll(db, a, client)
    await db.refresh(revision)
    assert revision.initial_ack_restored is True and a.item.ack_received_at == revision.previous_initial_ack_at
    assert a.item.dispatch_status == ("merged" if base == "completed" else "dispatched"), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("db", ["concurrent"], indirect=True)
async def test_an_acknowledgement_that_wins_the_race_is_not_expired(db, healthy_attempt, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.database import GithubAttemptScopeRevision

    a = healthy_attempt
    client, (revision, _request) = await _on_a_base(db, a, monkeypatch, "active")
    revision.status, revision.expires_at = "approved", datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    settle, calls = github_approval_service._settle_ended_amendment, []

    async def acknowledged_first(session, scope, item_id, revision_id, request_id):
        async with AsyncSession(db.bind) as other:
            await other.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision_id)
                                .values(status="active", acknowledged_at=datetime.utcnow()))
            await other.commit()
        calls.append(revision_id)
        await settle(session, scope, item_id, revision_id, request_id)

    monkeypatch.setattr(github_approval_service, "_settle_ended_amendment", acknowledged_first)
    await _poll(db, a, client)
    await db.refresh(revision)
    assert calls == [revision.id] and revision.status == "active" and revision.initial_ack_restored is None
    assert a.item.ack_received_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_failure_with_one_ended_amendment_does_not_stop_the_poll(db, healthy_attempt, monkeypatch, caplog):
    a = healthy_attempt
    client, (revision, _request) = await _on_a_base(db, a, monkeypatch, "completed")
    revision.expires_at = datetime.utcnow() - timedelta(minutes=5)
    await db.commit()
    working = github_approval_service._restore_earlier_ack
    monkeypatch.setattr(github_approval_service, "_restore_earlier_ack", AsyncMock(side_effect=RuntimeError("broken")))
    await _poll(db, a, client)
    await db.refresh(revision)
    assert revision.status == "proposed" and client.merge_calls == 0
    assert "Ending an amendment failed" in caplog.text
    monkeypatch.setattr(github_approval_service, "_restore_earlier_ack", working)
    await _poll(db, a, client)
    assert a.item.dispatch_status == "merged", a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("limit,code", [
    ("max_scope_amendments", "amendment_count_limit"), ("max_scope_amendment_requests", "amendment_request_limit"),
    ("max_amendment_added_paths", "amendment_added_path_limit"),
    ("max_continuation_revisions", "continuation_budget_exhausted"),
])
async def test_a_request_refused_at_once_keeps_the_acknowledgement(db, healthy_attempt, monkeypatch, limit, code):
    a = healthy_attempt
    client = await _on_a_later_revision(db, a, monkeypatch)
    setattr(a.scope, limit, 1)
    await db.commit()
    before = (a.item.ack_received_at, a.item.approval_round_count)
    with pytest.raises(GithubApprovalError, match=code):
        await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, [*a.base.allowed_paths, "src/one-more.py"]))
    await db.commit()  # the worst case: a caller that keeps what the refused request had written
    await db.refresh(a.item)
    assert before[0] is not None and (a.item.ack_received_at, a.item.approval_round_count) == before
    await _poll(db, a, client)
    assert a.item.dispatch_status == "merged", a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_continuation_after_a_rejected_first_plan_waits_for_a_human_merge(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    a.approval.status = "rejected"
    assert await github_dispatch_service.apply_approval_decision(db, a.item, a.scope, decision="rejected",
        approval_round=1, dispatch_nonce=a.item.dispatch_nonce, owner_member_id=a.owner.id)
    await _prepare_open_pull(db, a, monkeypatch)
    revision, _approval = await _continue_attempt(db, a)
    client = await _accept_continuation(db, a, monkeypatch, revision)
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_calls) == ("ready_for_review", 0), a.item.status_note
    assert "approval was not recorded under enforced identity" in a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_new_amendment_after_the_acknowledged_continuation_stops_the_item_again(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    revision, _approval = await _continue_after_a_rejected_amendment(db, a, monkeypatch)
    client = await _accept_continuation(db, a, monkeypatch, revision)
    await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a, ["src/base.py", "src/later.py"]))
    await _poll(db, a, client)
    assert a.item.dispatch_status == "verifying" and client.merge_calls == 0
    assert "amendment revision 3 waits for the Leader's decision" in a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_diagnostic_after_a_rejected_amendment_is_observed_but_approves_no_merge(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    await _continue_after_a_rejected_amendment(db, a, monkeypatch, phase="diagnostic")
    assert a.item.ack_received_at is None and a.item.ack_approval_round == 1
    client = _HoldClient(pull=a.pull, check_runs=[])
    await _poll(db, a, client)
    assert client.pull_calls > 0, "the stopped amendment must not hide the diagnostic's checks"
    assert "stale round" in await github_verification_service._approval_gate_reason(db, a.scope, a.item)


async def _extend_effort(db, a):
    from app.services.github_effort_limit_service import effort_limit_service

    a.item.effort_limit_minutes = 60
    await db.commit()
    return (await effort_limit_service.extend(
        db, work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, leader_member_id=a.leader.id, minutes=15,
        reason="It goes well", evidence="Tests pass", expected_extension_minutes=0))["extension_minutes"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_leader_extends_a_diagnostic_after_a_rejected_amendment(db, healthy_attempt, monkeypatch):
    """#3005: the item records no acknowledgement for it, because it approves no merge."""
    a = healthy_attempt
    await _continue_after_a_rejected_amendment(db, a, monkeypatch, phase="diagnostic")
    assert a.item.ack_received_at is None
    assert await _extend_effort(db, a) == 15


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("submitted_attempt", [3], indirect=True)
async def test_accepted_work_after_a_negative_settlement_is_merged(db, submitted_attempt, monkeypatch):
    """#3005: three amendments, changes required on the third, then a continuation that is extended and accepted."""
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_attempt
    review = await record_changes(db, a)
    await end_submitted_revision(db, a.item, review_id=review.id, leader_member_id=a.leader.id,
                                 dispatch_nonce=a.item.dispatch_nonce, reason="Accept the negative review")
    assert (a.item.dispatch_status, a.item.ack_received_at) == ("escalated", None)
    a.scope.max_continuation_revisions = 6
    await _prepare_open_pull(db, a, monkeypatch)
    revision, _approval = await _continue_attempt(db, a)
    assert revision.revision == 4 and await _extend_effort(db, a) == 15
    client = await _accept_continuation(db, a, monkeypatch, revision)
    await _poll(db, a, client)
    assert (a.item.dispatch_status, client.merge_head_shas) == ("merged", [a.head]), a.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_only_the_current_leaders_approval_of_this_round_is_recorded(db, healthy_attempt, monkeypatch):
    a = healthy_attempt
    revision, approval = await _continue_after_a_rejected_amendment(db, a, monkeypatch)

    async def recorded(row=None, **change):
        """What an acknowledgement would record on the stopped item, with one changed value that is put back."""
        a.item.ack_received_at = None
        before = {key: getattr(row, key) for key in change}
        for key, value in change.items():
            setattr(row, key, value)
        await db.commit()
        _guards, recorded_approval = await github_dispatch_service._continuation_ack(db, a.item, a.scope, revision)
        for key, value in before.items():
            setattr(row, key, value)
        await db.commit()
        return recorded_approval

    assert (await recorded()).id == approval.id and approval.approval_round == 2
    assert await recorded(a.item, approval_round_count=3) is None
    assert await recorded(a.item, ack_enforcement_epoch=None) is None
    assert await recorded(approval, status="rejected") is None
    assert await recorded(approval, leader_member_id=a.owner.id) is None
    assert await recorded(a.preset, leader_slot_id=a.owner.team_slot_id) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_request_rolls_back_if_hold_arrives_during_audit(db, healthy_attempt, monkeypatch):
    from app.services import github_approval_service as module, github_coordination_service
    a = healthy_attempt
    state = {'hold': None}
    monkeypatch.setattr(github_coordination_service, 'hold_code', lambda: state['hold'])
    original = module._record_decision_fact
    async def held(*args, **kwargs):
        await original(*args, **kwargs)
        state['hold'] = 'factory_hold'
    monkeypatch.setattr(module, '_record_decision_fact', held)
    item_id = a.item.id
    with pytest.raises(GithubApprovalError):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await db.refresh(a.item)
    assert a.item.approval_round_count == 1
    assert not await db.scalar(select(GithubApprovalRequest.id).where(
        GithubApprovalRequest.work_item_id == item_id, GithubApprovalRequest.request_kind == 'continuation'))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_expiry_is_rechecked_after_remote_await(tmp_path_factory):
    for phase in ('decision', 'activation'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_amendment_expiry_is_rechecked_after_remote_await(
                db, healthy_attempt, monkeypatch, phase,
            )


async def _assert_amendment_expiry_is_rechecked_after_remote_await(db, healthy_attempt, monkeypatch, phase):
    from datetime import timedelta
    from app.services import github_approval_service as approvals, github_dispatch_service as dispatch
    a = healthy_attempt
    a.item.pr_number = 5
    await db.commit()
    revision, request, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
    if phase == 'activation':
        await github_approval_service.decide_continuation(db, a.item,
            authenticated_leader_member_id=a.leader.id, decision='approved', reason='Bounded lifetime',
            request_id=request.id)
        await github_approval_service.ensure_continuation_decision_message(db, a.item, request, revision)
        await github_approval_service.deliver_approved_continuation(db, a.item, request, revision)
    now = datetime.utcnow()
    revision.expires_at = now + timedelta(seconds=1)
    await db.commit()
    class Clock:
        @staticmethod
        def utcnow(): return now
    monkeypatch.setattr(approvals, 'datetime', Clock)
    monkeypatch.setattr(dispatch, 'datetime', Clock)
    async def expire(*args, **kwargs):
        nonlocal now
        now += timedelta(seconds=2)
        return a.pull
    monkeypatch.setattr(github_client, 'get_pull', expire)
    with pytest.raises(ValueError):
        if phase == 'decision':
            await github_approval_service.decide_continuation(db, a.item,
                authenticated_leader_member_id=a.leader.id, decision='approved', reason='Expired during read',
                request_id=request.id)
        else:
            await github_dispatch_service.activate_continuation_revision(db, a.item, a.scope, revision,
                authenticated_owner_member_id=a.owner.id, authenticated_owner_slot_id=a.owner.team_slot_id,
                dispatch_nonce=a.item.dispatch_nonce, lease_token=a.workspace.lease_token)
    await db.refresh(revision)
    assert revision.status == ('proposed' if phase == 'decision' else 'approved')
    await db.refresh(a.item)
    assert a.item.active_scope_revision == 0


async def acknowledge_initial_root(db, a):
    """Drive the normal lifecycle: the Leader answers the plan request, then the owner acknowledges it."""
    root = await db.get(MailMessage, a.approval.request_message_id)
    answer = await agent_mail_service.send_message(db, MailMessageCreate(
        kind="answer", sender_member_id=a.leader.id, thread_root_id=root.id, body_markdown="Plan approved."))
    await db.refresh(root)
    assert root.request_status == "answered"
    await agent_mail_service.ack_message(db, answer.id, a.owner.id)
    await db.refresh(root)
    assert root.request_status == "acknowledged"
    return root


async def open_pull(db, a, base):
    a.item.pr_number = 5
    a.item.dispatch_base_ref = base
    a.item.dispatch_status = "verifying"
    await db.commit()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acknowledged_initial_plan_is_a_valid_amendment_baseline(db, healthy_attempt):
    a = healthy_attempt
    await acknowledge_initial_root(db, a)
    revision, request, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    assert created and request.status == "pending" and revision.status == "proposed"
    assert revision.allowed_paths == ["src/added.py", "src/base.py"]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("healthy_attempt", ["intended_paths"], indirect=True)
async def test_amendment_accepts_an_acknowledged_plan_stored_with_intended_paths(db, healthy_attempt):
    a = healthy_attempt
    root = await acknowledge_initial_root(db, a)
    assert root.payload["plan_metadata"] == {"intended_paths": ["src/base.py"]}
    await open_pull(db, a, "release/v4.1")

    revision, request, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))

    assert created and request.status == "pending" and revision.status == "proposed"
    assert revision.amendment_base_paths == ["src/base.py"]
    assert revision.amendment_added_paths == ["src/added.py"]
    assert revision.allowed_paths == ["src/added.py", "src/base.py"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acknowledged_root_still_needs_every_existing_baseline_check(tmp_path_factory):
    for change in (
        'superseded',
        'other_sender',
        'other_recipient',
        'other_nonce',
        'other_round',
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_acknowledged_root_still_needs_every_existing_baseline_check(
                db, healthy_attempt, change,
            )


async def _assert_acknowledged_root_still_needs_every_existing_baseline_check(db, healthy_attempt, change):
    a = healthy_attempt
    root = await acknowledge_initial_root(db, a)
    if change == "superseded":
        root.request_status = "superseded"
    elif change == "other_sender":
        root.sender_member_id = a.leader.id
    elif change == "other_recipient":
        root.recipient_member_id = a.owner.id
    elif change == "other_nonce":
        root.payload = {**root.payload, "dispatch_nonce": "0" * 16}
    else:
        root.payload = {**root.payload, "approval_round": 9}
    await db.commit()
    with pytest.raises(GithubApprovalError, match="amendment_baseline_unverifiable"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pending_request_still_accepts_only_a_pending_root(db):
    from app.models.database import GithubApprovalRequest as Request
    request = Request(status="pending", owner_member_id=2, leader_member_id=1, work_item_id=3,
        dispatch_nonce="n", approval_round=1,
        request_fingerprint=github_approval_service.initial_request_fingerprint(summary="", plan_metadata={}))
    def root(status):
        return MailMessage(kind="context_request", thread_root_id=None, request_status=status,
            sender_member_id=2, recipient_member_id=1, delivery_key=None,
            payload={"work_item_id": 3, "dispatch_nonce": "n", "approval_round": 1}, body_markdown="")
    assert github_approval_service.matches_linked_request_message(request, root("pending"), delivery_key="k")
    for status in ("answered", "acknowledged", "superseded"):
        assert not github_approval_service.matches_linked_request_message(request, root(status), delivery_key="k")
    request.status = "approved"
    for status in ("pending", "answered", "acknowledged"):
        assert github_approval_service.matches_linked_request_message(request, root(status), delivery_key="k")
    assert not github_approval_service.matches_linked_request_message(request, root("superseded"), delivery_key="k")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_on_an_open_pr_accepts_the_stored_base_with_or_without_the_remote_prefix(tmp_path_factory):
    for base in ('origin/release/v4.1', 'release/v4.1'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            a = healthy_attempt
            await open_pull(db, a, base)
            _revision, request, created = await github_approval_service.create_scope_amendment_request(
                db, a.item, a.scope, **amendment(a))
            assert created and request.status == "pending"


@pytest.mark.asyncio
async def test_amendment_keeps_an_empty_stored_base_unchecked(db, healthy_attempt):
    a = healthy_attempt
    await open_pull(db, a, None)
    a.pull["base"]["ref"] = "anything"
    _revision, request, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    assert created and request.status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_refuses_a_different_base_branch(tmp_path_factory):
    for base in (
        'origin/other',
        'other',
        'origin/origin/release/v4.1',
        'origin/',
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            a = healthy_attempt
            await open_pull(db, a, base)
            with pytest.raises(GithubApprovalError, match="amendment_head_changed"):
                await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_prefixed_base_does_not_relax_the_other_pull_checks(tmp_path_factory):
    for change in ('head', 'number', 'closed', 'merged'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_prefixed_base_does_not_relax_the_other_pull_checks(db, healthy_attempt, change)


async def _assert_prefixed_base_does_not_relax_the_other_pull_checks(db, healthy_attempt, change):
    a = healthy_attempt
    await open_pull(db, a, "origin/release/v4.1")
    if change == "head":
        a.pull["head"]["sha"] = "b" * 40
    elif change == "number":
        a.pull["number"] = 6
    elif change == "closed":
        a.pull["state"] = "closed"
    else:
        a.pull["merged_at"] = "2026-11-13T00:00:00Z"
    with pytest.raises(GithubApprovalError, match="amendment_head_changed"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_prefixed_base_does_not_relax_the_owner_check(db, healthy_attempt):
    a = healthy_attempt
    await open_pull(db, a, "origin/release/v4.1")
    wrong = amendment(a) | {"authenticated_owner_member_id": a.leader.id}
    with pytest.raises(GithubApprovalError, match="not_item_owner"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **wrong)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_base_ref_matches_is_exact_with_at_most_one_origin_prefix():
    for github_ref, stored, expected in (
        ('release/v4.1', 'origin/release/v4.1', True),
        ('release/v4.1', 'release/v4.1', True),
        ('origin/x', 'origin/x', True),
        ('origin/x', 'origin/origin/x', True),
        ('x', 'origin/origin/x', False),
        ('release/v4.1', 'origin/release/v4.2', False),
        ('release/v4.1', 'origin/', False),
        ('release/v4.1', 'xorigin/release/v4.1', False),
        ('origin/release/v4.1', 'release/v4.1', False),
        ('', 'origin/release/v4.1', False),
        ('anything', None, True),
        ('anything', '', True),
    ):
        assert github_approval_service.base_ref_matches(github_ref, stored) is expected


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_head_check_uses_the_same_base_comparison(tmp_path_factory):
    for base, error in (
        ('origin/release/v4.1', None),
        ('release/v4.1', None),
        ('origin/other', 'revision_review_head_changed'),
        ('origin/origin/release/v4.1', 'revision_review_head_changed'),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_review_head_check_uses_the_same_base_comparison(
                db, submitted_attempt, base, error,
            )


async def _assert_review_head_check_uses_the_same_base_comparison(db, submitted_attempt, base, error):
    a = submitted_attempt
    a.item.dispatch_base_ref = base
    await db.commit()
    if error:
        with pytest.raises(GithubApprovalError, match=error):
            await record_changes(db, a)
    else:
        review = await record_changes(db, a)
        assert review.id and a.revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_healthy_amendment_accepts_a_settled_accepted_handoff(db, healthy_attempt):
    a = healthy_attempt
    a.item.handoff_state = "accepted"
    await db.commit()
    revision, request, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    assert created and request.status == "pending" and revision.status == "proposed"
    assert revision.owner_member_id == a.owner.id and revision.owner_slot_id == a.item.owner_slot_id
    assert a.item.handoff_state == "accepted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_healthy_amendment_still_refuses_an_unsettled_or_unknown_handoff(tmp_path_factory):
    for state in ('pending', 'declined', 'cancelled', ''):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_healthy_amendment_still_refuses_an_unsettled_or_unknown_handoff(
                db, healthy_attempt, state,
            )


async def _assert_healthy_amendment_still_refuses_an_unsettled_or_unknown_handoff(db, healthy_attempt, state):
    a = healthy_attempt
    a.item.handoff_state = state
    if state == "pending":
        a.item.handoff_target_slot_id = a.item.owner_slot_id
    await db.commit()
    with pytest.raises(GithubApprovalError, match="amendment_context_unavailable"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await db.refresh(a.item)
    assert a.item.active_scope_revision == 0 and a.item.dispatch_status == "dispatched"


async def new_amendment_owner(db, a):
    from app.models.database import AgentTeamSlot, MailTeamMember
    new_slot = AgentTeamSlot(preset_id=a.preset.id, position=5, display_name="New owner", provider="codex-cli",
        repo_id="approval", repo_path="/tmp/approval", repo_name="approval", launch_mode="plain",
        launch_options={}, enabled=True)
    db.add(new_slot)
    await db.flush()
    new_owner = MailTeamMember(**agent_mail_service._slot_member_values(new_slot))
    db.add(new_owner)
    await db.flush()
    new_session = MailAgentSession(member_id=new_owner.id, provider="codex-cli", source="mcp",
        session_key="mcp:approval:new-owner", cwd="/tmp/approval", team_preset_id=a.preset.id,
        team_slot_id=new_slot.id, mailbox_status="connected", last_seen_at=datetime.utcnow(),
        capability_token_hash=agent_mail_service.hash_capability_token("token-new-owner"),
        bound_pane_pid=1999, bound_pane_proc_start="start-new-owner")
    db.add(new_session)
    return new_slot, new_owner, new_session


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendment_after_a_handoff_to_a_new_owner_needs_the_new_owners_fresh_approval(
    db, healthy_attempt
):
    a = healthy_attempt
    old_owner_slot_id, old_owner_id, old_round = a.item.owner_slot_id, a.owner.id, a.item.approval_round_count
    new_slot, new_owner, new_session = await new_amendment_owner(db, a)
    # The state accept_handoff leaves behind: new owner, accepted handoff, cleared acknowledgement.
    a.item.owner_slot_id = new_slot.id
    a.item.handoff_state, a.item.handoff_target_slot_id, a.item.routing_method = "accepted", None, "reassigned"
    a.item.ack_received_at = a.item.ack_approver_member_id = a.item.ack_evidence_message_id = None
    a.item.ack_enforcement_epoch = a.item.ack_approval_round = None
    await db.commit()

    def as_new_owner(**overrides):
        return amendment(a) | dict(authenticated_owner_member_id=new_owner.id,
                                   authenticated_owner_slot_id=new_slot.id) | overrides

    # Only the former owner's approved plan exists, so the new owner cannot amend yet.
    with pytest.raises(GithubApprovalError, match="amendment_baseline_unverifiable"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **as_new_owner())
    await db.refresh(a.item)
    assert a.item.owner_slot_id == new_slot.id and a.item.active_scope_revision == 0
    assert a.item.approval_round_count == old_round

    # The new owner gets a fresh approval and acknowledgement from the Leader.
    response = await agent_mail.request_work_item_approval(MailApprovalRequestCreate(
        work_item_id=a.item.id, dispatch_nonce=a.item.dispatch_nonce, summary="New owner closed scope",
        plan_metadata={"allowed_paths": ["src/base.py"]}), new_session, db)
    fresh = await db.get(GithubApprovalRequest, response.id)
    assert fresh.owner_member_id == new_owner.id and fresh.owner_member_id != old_owner_id
    await github_approval_service.decide(db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="approved", reason="Fresh decision for the new owner", request_id=fresh.id)
    await db.refresh(a.item)
    a.item.ack_received_at, a.item.ack_approver_member_id = datetime.utcnow(), a.leader.id
    a.item.ack_enforcement_epoch = a.item.ack_approval_round = fresh.approval_round
    await db.commit()

    revision, request, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **as_new_owner())
    assert created and request.status == "pending" and revision.status == "proposed"
    assert revision.owner_member_id == new_owner.id and revision.owner_slot_id == new_slot.id
    assert request.owner_member_id == new_owner.id and request.approval_round == fresh.approval_round + 1
    assert a.item.approval_round_count == request.approval_round > old_round
    assert request.owner_member_id != old_owner_id and revision.owner_slot_id != old_owner_slot_id


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("handoff_case", ["reviewed", "no-review", "at-cap", "no-accepted-handoff"])
async def test_post_review_handoff_reaches_a_fresh_amendment_for_the_new_owner(
    db, submitted_attempt, monkeypatch, handoff_case,
):
    a = submitted_attempt
    old_owner = a.owner
    old_revision = a.revision
    slot, new_owner, _ = await new_amendment_owner(db, a)
    if handoff_case == "no-accepted-handoff":
        a.item.owner_slot_id = slot.id
        a.item.dispatch_status = "dispatched"
        a.item.ack_received_at = None
        old_revision.status = "superseded"
        await db.commit()
        a.owner = new_owner
        with pytest.raises(GithubApprovalError, match="amendment_prior_revision_unsettled"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
        return

    if handoff_case != "no-review":
        await record_changes(db, a)
    if handoff_case == "at-cap":
        a.scope.max_scope_amendments = 1
    monkeypatch.setattr("app.services.github_workspace_service.github_workspace_service.revoke_push_token",
                        AsyncMock(return_value=True))
    a.workspace.kind = "primary"
    await db.commit()
    await github_dispatch_service.initiate_handoff(db, a.item, a.scope,
        initiating_slot_id=old_owner.team_slot_id, target_slot_id=slot.id)
    await github_dispatch_service.accept_handoff(db, a.item, slot.id,
        accepting_pane_pid=1999, accepting_pane_proc_start="start-new-owner")
    await db.refresh(old_revision)
    assert old_revision.status == "superseded" and old_revision.owner_member_id == old_owner.id
    assert a.item.ack_received_at is None
    former_proposal = amendment(a) | {"authenticated_owner_slot_id": old_owner.team_slot_id}
    a.owner = new_owner
    if handoff_case != "reviewed":
        assert a.item.dispatch_status == "escalated"
        with pytest.raises(GithubApprovalError, match="amendment_context_unavailable"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
        return

    revision, approval, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    assert created and approval.status == "pending" and revision.owner_member_id == new_owner.id
    assert revision.amendment_base_paths == old_revision.allowed_paths
    with pytest.raises(GithubApprovalError, match="not_item_owner"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **former_proposal)
    await approve_and_activate_revision(db, a, revision, approval)
    assert a.item.active_scope_revision == revision.revision and revision.status == "active"
    assert old_revision.status == "superseded" and old_revision.owner_member_id == old_owner.id
    assert a.item.pr_number == 5


REQUIRED_JOBS = ["Full backend regression tests", "e2e"]


def green_runs(head, names=REQUIRED_JOBS, **overrides):
    return [{"name": name, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"},
             "head_sha": head, **overrides} for name in names]


async def require_jobs(db, a, monkeypatch, runs=None):
    """Give the attempt a delivery policy with required jobs and serve current check runs."""
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_ci_watch_service import _digest
    a.item.delivery_policy = {"required_checks": [{"name": name, "app_slug": "github-actions"} for name in REQUIRED_JOBS]}
    await db.commit()
    a.watch.policy_digest = _digest(effective_policy(a.item, a.scope))
    await db.commit()
    served = AsyncMock(return_value=green_runs(a.head) if runs is None else runs)
    monkeypatch.setattr(github_client, "list_check_runs_for_ref", served)
    return served


async def record_accepted(db, a, **overrides):
    from app.services.github_terminal_revision_service import record_revision_review
    args = dict(revision_number=a.revision.revision, dispatch_nonce=a.item.dispatch_nonce, head_sha=a.head,
        reviewer_member_id=a.reviewer.id, verdict="accepted", summary="Independent review accepts the exact head",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-456")
    args.update(overrides)
    return await record_revision_review(db, a.item, **args)


async def settle_accepted(db, a, review, **overrides):
    from app.services.github_terminal_revision_service import settle_accepted_revision
    args = dict(review_id=review.id, leader_member_id=a.leader.id, dispatch_nonce=a.item.dispatch_nonce,
        reason="Accepted at the exact head")
    args.update(overrides)
    return await settle_accepted_revision(db, a.item, **args)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("submitted_attempt", [3], indirect=True)
async def test_settled_base_conflict_at_amendment_cap_reaches_fresh_exact_head_review(db, submitted_attempt, monkeypatch):
    a = submitted_attempt
    served_checks = await require_jobs(db, a, monkeypatch)
    a.item.dispatch_base_ref = "origin/release/v4.1"
    a.scope.max_continuation_revisions = 6
    await db.commit()
    settled = await settle_accepted(db, a, await record_accepted(db, a))
    previous_head = a.head
    a.pull.update(mergeable=False, mergeable_state="dirty")
    a.scope.max_scope_amendments = 4
    await db.commit()
    await github_verification_service.process_scope(db, a.scope, client=github_client)
    await db.refresh(a.item)
    assert (a.item.dispatch_status, a.item.escalation_reason) == ("verifying", None)

    a.scope.max_scope_amendments = 3
    await db.commit()
    with pytest.raises(GithubApprovalError, match="amendment_count_limit"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await github_verification_service.process_scope(db, a.scope, client=github_client)
    await db.refresh(a.item)
    assert (a.item.dispatch_status, a.item.escalation_reason) == ("escalated", "integration_update_conflict")
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    with pytest.raises(GithubApprovalError, match="allowed_paths_invalid"):
        await github_approval_service.create_continuation_request(db, a.item, a.scope,
            **amendment(a, [*settled.allowed_paths, "src/unapproved.py"]))
    a.pull["head"]["sha"] = "f" * 40
    with pytest.raises(GithubApprovalError, match="stale_continuation_context"):
        await github_approval_service.create_continuation_request(db, a.item, a.scope, **amendment(a))
    a.pull["head"]["sha"] = previous_head
    revision, approval, created = await github_approval_service.create_continuation_request(
        db, a.item, a.scope, **amendment(a))
    assert created and revision.origin_kind != "scope_amendment" and revision.revision == 4
    await approve_and_activate_revision(db, a, revision, approval)

    a.head = "e" * 40
    a.pull["head"]["sha"] = a.head
    a.pull.update(mergeable=True, mergeable_state="clean")
    github_client.get_commit_snapshot.return_value = GithubCommitSnapshot(sha=a.head, tree_sha=a.tree)
    served_checks.return_value = green_runs(a.head)
    await submit_revision(db, a, revision)
    await bind_submitted_review(db, a, revision)
    with pytest.raises(GithubApprovalError, match="submitted_revision_required"):
        await record_accepted(db, a, head_sha=previous_head)
    assert (await record_accepted(db, a)).head_sha == a.head
    assert a.item.pr_number == 5 and settled.status == "completed" and settled.submitted_head_sha == previous_head


async def attempt_facts(db, a):
    for row in (a.item, a.revision, a.workspace):
        await db.refresh(row)
    return (a.item.dispatch_status, a.item.active_scope_revision, a.item.retry_count, a.item.diagnostic_retry_count,
            a.item.approval_round_count, a.item.last_verified_sha, a.revision.failed_head_count,
            a.workspace.leased_item_id, a.workspace.lease_token, a.workspace.leased_at)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_bound_independent_reviewer_records_an_accepted_fact(db, submitted_attempt):
    a = submitted_attempt
    before = await attempt_facts(db, a)
    fact = await record_accepted(db, a)
    assert fact.verdict == "accepted" and fact.status == "active" and fact.head_sha == a.head
    assert fact.reviewer_member_id == a.reviewer.id and fact.revision_id == a.revision.id
    assert await attempt_facts(db, a) == before and a.revision.status == "submitted"
    assert (await record_accepted(db, a)).id == fact.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_records_accepted_at_a_submitted_continuation_head(tmp_path_factory):
    for escalated in (False, True):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_continuation = await _make_submitted_continuation(db, attempt, monkeypatch)
            await _assert_review_records_accepted_at_a_submitted_continuation_head(
                db, submitted_continuation, escalated,
            )


async def _assert_review_records_accepted_at_a_submitted_continuation_head(db, submitted_continuation, escalated):
    from app.api.v1.agent_teams import _named_reviewer_binding

    a = submitted_continuation
    if escalated:
        await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    before = await attempt_facts(db, a)
    assert a.revision.acknowledged_at is not None and a.revision.status == "submitted"
    fact = await record_accepted(db, a)
    assert fact.verdict == "accepted" and fact.head_sha == a.head and fact.revision_id == a.revision.id
    assert fact.reviewer_member_id == a.reviewer.id and fact.status == "active"
    assert (await record_accepted(db, a)).id == fact.id
    assert await attempt_facts(db, a) == before
    if escalated:
        assert a.item.escalation_reason == "plan_blocked"
        with pytest.raises(GithubApprovalError):
            await settle_accepted(db, a, fact)
    binding, _ = await _named_reviewer_binding(db, a.item, a.scope, a.reviewer.id)
    assert binding.pr_number == a.item.pr_number and binding.active_scope_revision == a.revision.revision


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_escalated_review_recording_requires_current_submitted_authority(tmp_path_factory):
    for stop, error in (
        ('abandoned', 'revision_review_context_unavailable'),
        ('paused', 'revision_review_context_unavailable'),
        ('exhausted_revision', 'submitted_revision_required'),
        ('unacknowledged', 'submitted_revision_required'),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_continuation = await _make_submitted_continuation(db, attempt, monkeypatch)
            await _assert_escalated_review_recording_requires_current_submitted_authority(
                db, submitted_continuation, stop, error,
            )


async def _assert_escalated_review_recording_requires_current_submitted_authority(db, submitted_continuation, stop, error):
    from app.models.database import GithubOwnerObservationPause, GithubRevisionReview

    a = submitted_continuation
    item_id = a.item.id
    reason = "abandoned_by_operator" if stop == "abandoned" else "plan_blocked"
    await github_dispatch_service.escalate_without_notification(db, a.item, reason)
    if stop == "paused":
        db.add(GithubOwnerObservationPause(work_item_id=item_id, wait_key="synthetic-wait",
            authority_sha256="synthetic-authority", deadline=datetime.utcnow(), status="paused"))
    elif stop == "exhausted_revision":
        a.revision.status = "exhausted"
    elif stop == "unacknowledged":
        a.revision.acknowledged_at = None
    await db.commit()

    with pytest.raises(GithubApprovalError, match=error):
        await record_accepted(db, a)
    assert await db.scalar(select(GithubRevisionReview.id).where(GithubRevisionReview.work_item_id == item_id)) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_escalated_named_reviewer_binding_requires_submitted_authority(tmp_path_factory):
    for changed in ('approval', 'acknowledgement', 'owner', 'lease'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_continuation = await _make_submitted_continuation(db, attempt, monkeypatch)
            await _assert_escalated_named_reviewer_binding_requires_submitted_authority(
                db, submitted_continuation, changed,
            )


async def _assert_escalated_named_reviewer_binding_requires_submitted_authority(db, submitted_continuation, changed):
    from fastapi import HTTPException
    from app.api.v1.agent_teams import _named_reviewer_binding

    a = submitted_continuation
    await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    if changed == "approval":
        approval = await db.get(GithubApprovalRequest, a.revision.approval_request_id)
        approval.status = "superseded"
    elif changed == "acknowledgement":
        a.revision.acknowledged_at = None
    elif changed == "owner":
        a.revision.owner_member_id = a.leader.id
    else:
        a.workspace.lease_token = "replacement-lease"
    await db.commit()

    with pytest.raises(HTTPException) as error:
        await _named_reviewer_binding(db, a.item, a.scope, a.reviewer.id)
    assert (error.value.status_code, error.value.detail) == (409, "review_binding_unavailable")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_named_reviewer_binding_rechecks_attempt_and_stops_before_return(tmp_path_factory):
    for changed in ('attempt', 'pause', 'hold'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_continuation = await _make_submitted_continuation(db, attempt, monkeypatch)
            await _assert_named_reviewer_binding_rechecks_attempt_and_stops_before_return(
                db, submitted_continuation, monkeypatch, changed,
            )


async def _assert_named_reviewer_binding_rechecks_attempt_and_stops_before_return(
    db, submitted_continuation, monkeypatch, changed,
):
    from fastapi import HTTPException
    from app.api.v1.agent_teams import _named_reviewer_binding
    from app.models.database import GithubOwnerObservationPause
    from app.services import github_coordination_service
    from app.services.github_ci_watch_service import github_ci_watch_service

    a = submitted_continuation
    await github_dispatch_service.escalate_without_notification(db, a.item, "plan_blocked")
    require_reviewer = github_ci_watch_service._reviewer

    async def change_after_reviewer_check(*args):
        result = await require_reviewer(*args)
        if changed == "attempt":
            a.item.dispatch_nonce = "replacement"
        elif changed == "pause":
            db.add(GithubOwnerObservationPause(work_item_id=a.item.id, wait_key="synthetic-wait",
                authority_sha256="synthetic-authority", deadline=datetime.utcnow(), status="paused"))
        else:
            monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "factory_hold")
        await db.commit()
        return result

    monkeypatch.setattr(github_ci_watch_service, "_reviewer", change_after_reviewer_check)
    with pytest.raises(HTTPException) as error:
        await _named_reviewer_binding(db, a.item, a.scope, a.reviewer.id)
    assert (error.value.status_code, error.value.detail) == (409, "review_binding_unavailable")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["owner", "leader", "leader_named", "old_head", "bad_verdict", "bad_evidence",
                                    "empty_summary"])
async def test_an_accepted_fact_needs_the_same_binding_and_evidence_as_a_negative_one(db, submitted_attempt, invalid):
    a = submitted_attempt
    if invalid == "leader_named":
        a.watch.reviewer_member_id = a.leader.id
        await db.commit()
    kwargs = {"owner": {"reviewer_member_id": a.owner.id}, "leader": {"reviewer_member_id": a.leader.id},
        "leader_named": {"reviewer_member_id": a.leader.id},
        "old_head": {"head_sha": "a" * 40}, "bad_verdict": {"verdict": "approved"},
        "bad_evidence": {"evidence_url": "https://example.com/o/approval/pull/5#pullrequestreview-1"},
        "empty_summary": {"summary": "  "}}[invalid]
    with pytest.raises(GithubApprovalError):
        await record_accepted(db, a, **kwargs)
    assert a.revision.status == "submitted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_leader_settles_an_accepted_fact_when_every_required_job_succeeded(db, submitted_attempt, monkeypatch):
    from app.models.database import FactoryAuditEvent, GithubRevisionReview
    a = submitted_attempt
    served = await require_jobs(db, a, monkeypatch)
    fact = await record_accepted(db, a)
    before = await attempt_facts(db, a)
    revision = await settle_accepted(db, a, fact)
    assert revision.id == a.revision.id and revision.status == "completed" and revision.completed_at is not None
    assert revision.cancelled_at is None and revision.submitted_head_sha == a.head
    await db.refresh(fact)
    assert fact.status == "consumed" and fact.settled_by_member_id == a.leader.id
    assert fact.settlement_reason == "Accepted at the exact head"
    assert await attempt_facts(db, a) == before, "settlement must not change the item, counters, rounds or lease"
    assert a.item.dispatch_status == "verifying"
    served.assert_awaited()
    assert served.await_args.args[2] == a.head
    audit = list((await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "revision_review", FactoryAuditEvent.revision_id == a.revision.id))).all())
    assert any(row.after_values.get("outcome") == "settled" and row.after_values.get("verdict") == "accepted"
               for row in audit)
    assert (await settle_accepted(db, a, fact)).id == revision.id
    with pytest.raises(GithubApprovalError):
        await settle_accepted(db, a, fact, reason="A different settlement is not a replay")
    assert (await db.get(GithubRevisionReview, fact.id)).settlement_reason == "Accepted at the exact head"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [
    "missing_job", "pending_job", "failed_job", "skipped_job", "wrong_app", "wrong_head", "duplicate_run", "no_required_jobs",
])
async def test_settlement_needs_every_required_job_successful_with_github_actions_provenance(
        db, submitted_attempt, monkeypatch, problem):
    a = submitted_attempt
    runs = green_runs(a.head)
    if problem == "missing_job":
        runs = runs[:1]
    elif problem == "pending_job":
        runs[1].update(status="in_progress", conclusion=None)
    elif problem == "failed_job":
        runs[1]["conclusion"] = "failure"
    elif problem == "skipped_job":
        runs[1]["conclusion"] = "skipped"
    elif problem == "wrong_app":
        runs[1]["app"] = {"slug": "some-other-app"}
    elif problem == "wrong_head":
        runs[1]["head_sha"] = "b" * 40
    elif problem == "duplicate_run":
        runs.append(dict(runs[1]))
    await require_jobs(db, a, monkeypatch, runs=runs)
    if problem == "no_required_jobs":
        a.item.delivery_policy = {"required_checks": []}
        from app.services.factory_delivery_policy import effective_policy
        from app.services.github_ci_watch_service import _digest
        await db.commit()
        a.watch.policy_digest = _digest(effective_policy(a.item, a.scope))
        await db.commit()
    fact = await record_accepted(db, a)
    before = await attempt_facts(db, a)
    with pytest.raises(GithubApprovalError, match="required_checks_not_successful"):
        await settle_accepted(db, a, fact)
    await db.refresh(fact)
    assert fact.status == "active" and a.revision.status == "submitted" and a.revision.completed_at is None
    assert await attempt_facts(db, a) == before


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [
    "owner_as_leader", "other_member", "pending_approval", "newer_negative", "withdrawn", "negative_fact_given",
    "pr_head_moved", "hold", "autonomy_off", "lease", "wrong_nonce", "revision_not_submitted", "reviewer_replaced",
])
async def test_settlement_refuses_stale_or_unbound_authority_before_any_mutation(
        db, submitted_attempt, monkeypatch, tmp_path, problem):
    from app.models.database import GithubApprovalRequest, MailTeamMember
    from app.services.github_terminal_revision_service import withdraw_revision_review
    a = submitted_attempt
    await require_jobs(db, a, monkeypatch)
    fact = await record_accepted(db, a)
    kwargs = {}
    if problem == "owner_as_leader":
        kwargs["leader_member_id"] = a.owner.id
    elif problem == "other_member":
        kwargs["leader_member_id"] = a.reviewer.id
    elif problem == "pending_approval":
        db.add(GithubApprovalRequest(work_item_id=a.item.id, request_kind="continuation",
            dispatch_nonce=a.item.dispatch_nonce, approval_round=9, owner_member_id=a.owner.id,
            leader_member_id=a.leader.id, request_fingerprint="f" * 64, status="pending"))
        await db.commit()
    elif problem == "newer_negative":
        await record_changes(db, a)
    elif problem == "withdrawn":
        await withdraw_revision_review(db, a.item, review_id=fact.id, reviewer_member_id=a.reviewer.id,
            dispatch_nonce=a.item.dispatch_nonce)
    elif problem == "negative_fact_given":
        fact = await record_changes(db, a)
    elif problem == "pr_head_moved":
        a.pull["head"] = {**a.pull["head"], "sha": "c" * 40}
    elif problem == "hold":
        marker = tmp_path / "hold.json"
        marker.write_text("{}")
        monkeypatch.setattr(settings, "github_coordination_hold_paths", [str(marker)])
        monkeypatch.setattr(settings, "github_recovery_only_attempt", "")
    elif problem == "autonomy_off":
        a.preset.autonomy_enabled = False
        await db.commit()
    elif problem == "lease":
        a.workspace.lease_token = "replacement-lease"
        await db.commit()
    elif problem == "wrong_nonce":
        kwargs["dispatch_nonce"] = "another-nonce"
    elif problem == "revision_not_submitted":
        a.revision.status = "active"
        await db.commit()
    else:
        newer = await db.get(MailTeamMember, a.reviewer.id)
        newer.updated_at = datetime.utcnow().replace(year=2099)
        db.add(MailTeamMember(identity_key=f"newer:{a.reviewer.id}", repo_id="approval", repo_path=str(a.repo),
            repo_name="approval", display_name="Replacement reviewer", participant_kind="team_slot",
            team_preset_id=a.preset.id, team_slot_id=a.reviewer.team_slot_id, updated_at=datetime.utcnow().replace(year=2100)))
        await db.commit()
    status_before = a.revision.status
    with pytest.raises(GithubApprovalError):
        await settle_accepted(db, a, fact, **kwargs)
    await db.refresh(a.revision)
    assert a.revision.status == status_before and a.revision.completed_at is None
    assert a.item.dispatch_status == "verifying" and a.item.active_scope_revision == a.revision.revision


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_head_or_authority_change_during_settlement_refuses_before_the_revision_changes(tmp_path_factory):
    for boundary in ('check_read', 'final_write'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_a_head_or_authority_change_during_settlement_refuses_before_the_revision_changes(
                db, submitted_attempt, monkeypatch, boundary,
            )


async def _assert_a_head_or_authority_change_during_settlement_refuses_before_the_revision_changes(
        db, submitted_attempt, monkeypatch, boundary):
    from app.services.github_terminal_revision_service import settle_accepted_revision  # noqa: F401
    a = submitted_attempt
    await require_jobs(db, a, monkeypatch)
    fact = await record_accepted(db, a)
    moved = []

    async def move_head():
        if not moved:
            moved.append(True)
            a.pull["head"] = {**a.pull["head"], "sha": "d" * 40}

    if boundary == "check_read":
        runs = green_runs(a.head)

        async def checks(*_args, **_kwargs):
            await move_head()
            return runs

        monkeypatch.setattr(github_client, "list_check_runs_for_ref", AsyncMock(side_effect=checks))
    else:
        from app.services import github_terminal_revision_service as terminal
        original = terminal._review_audit

        async def audited(*args, **kwargs):
            await move_head()
            # An uncommitted conflicting write: the final claim must see it and the rollback must undo the settlement.
            await db.execute(update(GithubWorkspace).where(GithubWorkspace.id == a.workspace.id)
                .values(lease_token="replacement-lease"))
            return await original(*args, **kwargs)

        monkeypatch.setattr(terminal, "_review_audit", audited)
    with pytest.raises(GithubApprovalError):
        await settle_accepted(db, a, fact)
    await db.refresh(a.revision)
    await db.refresh(fact)
    assert a.revision.status == "submitted" and a.revision.completed_at is None and fact.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_accepted_review_http_routes_derive_identity_and_settle(db, submitted_attempt, monkeypatch):
    from fastapi import HTTPException
    from app.api.v1 import agent_teams
    from app.models.schemas import GithubRevisionReviewCreate, GithubSubmittedRevisionEnd
    from app.models.database import GithubAttemptScopeRevision, MailAgentSession
    a = submitted_attempt
    await require_jobs(db, a, monkeypatch)
    reviewer_session = MailAgentSession(member_id=a.reviewer.id, provider="codex-cli", source="mcp",
        session_key="synthetic-accepted-reviewer", cwd=str(a.repo), team_preset_id=a.preset.id,
        team_slot_id=a.reviewer.team_slot_id, mailbox_status="connected",
        capability_token_hash="synthetic-accepted-token", bound_pane_pid=1004, bound_pane_proc_start="start-4")
    db.add(reviewer_session)
    await db.commit()
    created = GithubRevisionReviewCreate(dispatch_nonce=a.item.dispatch_nonce, revision=a.revision.revision,
        head_sha=a.head, summary="Accepted at the exact head", verdict="accepted",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-789")
    response = await agent_teams.record_github_revision_review(a.item.id, created, reviewer_session, db)
    assert response.verdict == "accepted" and response.reviewer_member_id == a.reviewer.id
    assert GithubRevisionReviewCreate(dispatch_nonce="n", revision=1, head_sha="a" * 40, summary="s",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-1").verdict == "changes_required"
    body = GithubSubmittedRevisionEnd(review_id=response.id, dispatch_nonce=a.item.dispatch_nonce,
        reason="Settle accepted review")
    item_id, revision_id, leader_id = a.item.id, a.revision.id, a.leader.id
    with pytest.raises(HTTPException) as refused:
        await agent_teams.settle_github_accepted_revision(item_id, body, reviewer_session, db)
    assert refused.value.status_code in {403, 409}
    assert (await db.get(GithubAttemptScopeRevision, revision_id, populate_existing=True)).status == "submitted"
    leader_session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == leader_id))
    settled = await agent_teams.settle_github_accepted_revision(item_id, body, leader_session, db)
    assert settled.status == "completed" and settled.origin_kind == "scope_amendment"


async def require_jobs_from_apps(db, a, monkeypatch, apps):
    """A delivery policy whose required checks name the given apps, with matching successful exact-head runs."""
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_ci_watch_service import _digest
    a.item.delivery_policy = {"required_checks": [
        {"name": name, "app_slug": app} for name, app in zip(REQUIRED_JOBS, apps)]}
    await db.commit()
    a.watch.policy_digest = _digest(effective_policy(a.item, a.scope))
    await db.commit()
    runs = [{"name": name, "status": "completed", "conclusion": "success", "app": {"slug": app},
             "head_sha": a.head} for name, app in zip(REQUIRED_JOBS, apps)]
    served = AsyncMock(return_value=runs)
    monkeypatch.setattr(github_client, "list_check_runs_for_ref", served)
    return served


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_settlement_requires_github_actions_for_every_required_check_even_with_a_matching_policy_and_runs(tmp_path_factory):
    for apps in (
        ('another-app', 'another-app'),
        ('github-actions', 'another-app'),
        ('another-app', 'github-actions'),
        ('github-actions-lookalike', 'github-actions'),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_settlement_requires_github_actions_for_every_required_check_even_with_a_matching_policy_and_runs(
                db, submitted_attempt, monkeypatch, apps,
            )


async def _assert_settlement_requires_github_actions_for_every_required_check_even_with_a_matching_policy_and_runs(
        db, submitted_attempt, monkeypatch, apps):
    a = submitted_attempt
    served = await require_jobs_from_apps(db, a, monkeypatch, apps)
    fact = await record_accepted(db, a)
    before = await attempt_facts(db, a)
    with pytest.raises(GithubApprovalError, match="required_checks_not_successful"):
        await settle_accepted(db, a, fact)
    await db.refresh(fact)
    assert fact.status == "active" and a.revision.status == "submitted" and a.revision.completed_at is None
    assert await attempt_facts(db, a) == before
    served.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_settlement_still_completes_when_every_required_check_is_from_github_actions(
        db, submitted_attempt, monkeypatch):
    a = submitted_attempt
    served = await require_jobs_from_apps(db, a, monkeypatch, ("github-actions", "github-actions"))
    fact = await record_accepted(db, a)
    revision = await settle_accepted(db, a, fact)
    assert revision.status == "completed" and revision.completed_at is not None
    served.assert_awaited()


# --- #906: only amendments the Leader approved count toward the limit of three ---------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_rejected_amendment_does_not_spend_the_correction_budget(db, healthy_attempt):
    a = healthy_attempt
    await prior_amendment(a, db, 1, [])
    await prior_amendment(a, db, 2, [], status="completed", approved=True)
    await prior_amendment(a, db, 3, [], status="completed", approved=True)
    revision, approval, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a))
    assert created and revision.revision == 4
    await github_approval_service.ensure_continuation_request_message(db, a.item, approval, revision)
    await github_approval_service.decide_continuation(db, a.item, authenticated_leader_member_id=a.leader.id,
        decision="approved", reason="Third approved amendment", request_id=approval.id)
    assert revision.status == "approved" and revision.approved_at is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_every_amendment_ever_approved_counts_once_whatever_it_became(tmp_path_factory):
    for status in ('completed', 'superseded', 'expired', 'cancelled', 'active'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            a = healthy_attempt
            await prior_amendment(a, db, 1, [], status="completed", approved=True)
            await prior_amendment(a, db, 2, [], status="completed", approved=True)
            await prior_amendment(a, db, 3, [], status=status, approved=True)
            with pytest.raises(GithubApprovalError, match="amendment_count_limit"):
                await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_amendments_that_were_never_approved_are_not_charged(tmp_path_factory):
    for status in ('rejected', 'expired', 'superseded', 'cancelled'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            a = healthy_attempt
            for number in range(1, 4):
                await prior_amendment(a, db, number, [], status=status)
            revision, _, created = await github_approval_service.create_scope_amendment_request(
                db, a.item, a.scope, **amendment(a))
            assert created and revision.revision == 4


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_total_request_cap_is_separate_named_and_leaves_its_final_slot(tmp_path_factory):
    for limit, prior, allowed in ((8, 7, True), (8, 8, False), (1, 0, True), (1, 1, False)):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_the_total_request_cap_is_separate_named_and_leaves_its_final_slot(
                db, healthy_attempt, limit, prior, allowed,
            )


async def _assert_the_total_request_cap_is_separate_named_and_leaves_its_final_slot(db, healthy_attempt, limit, prior, allowed):
    a = healthy_attempt
    a.scope.max_continuation_revisions = 10  # the production scope budget; the request cap is under test
    a.scope.max_scope_amendment_requests = limit
    await db.commit()
    for number in range(1, prior + 1):
        await prior_amendment(a, db, number, [])
    if allowed:
        revision, _, created = await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a))
        assert created and revision.revision == limit
    else:
        with pytest.raises(GithubApprovalError, match="amendment_request_limit"):
            await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_two_limits_name_themselves_differently(db, healthy_attempt):
    a = healthy_attempt
    a.scope.max_continuation_revisions = 10
    for number in range(1, 4):
        await prior_amendment(a, db, number, [], status="completed", approved=True)
    with pytest.raises(GithubApprovalError, match="amendment_count_limit"):
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    for number in range(4, 9):
        await prior_amendment(a, db, number, [])
    with pytest.raises(GithubApprovalError) as refused:
        await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    assert refused.value.detail in {"amendment_count_limit", "amendment_request_limit"}
    assert (a.scope.max_scope_amendments, a.scope.max_scope_amendment_requests) == (3, 8)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_revision_settlement_reads_current_scope_caps(tmp_path_factory):
    for field in ('max_scope_amendments', 'max_scope_amendment_requests'):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            submitted_attempt = await _make_submitted_attempt(db, attempt)
            await _assert_revision_settlement_reads_current_scope_caps(db, submitted_attempt, field)


async def _assert_revision_settlement_reads_current_scope_caps(db, submitted_attempt, field):
    from app.services.github_terminal_revision_service import end_submitted_revision

    a = submitted_attempt
    setattr(a.scope, field, 1)
    await db.commit()
    fact = await record_changes(db, a)
    await end_submitted_revision(db, a.item, review_id=fact.id, leader_member_id=a.leader.id,
        dispatch_nonce=a.item.dispatch_nonce, reason="Settle at the scope's changed cap")
    assert a.item.dispatch_status == "escalated" and a.item.escalation_reason == "amendment_budget_exhausted"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_decision_time_budget_charges_the_candidate_once(db, healthy_attempt):
    a = healthy_attempt
    await prior_amendment(a, db, 1, [], status="completed", approved=True)
    await prior_amendment(a, db, 2, [])
    revision, _, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)
    a.scope.max_scope_amendments = 1
    await db.commit()
    with pytest.raises(GithubApprovalError, match="amendment_count_limit"):
        await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_approval_rechecks_tightened_amendment_count_and_request_caps(tmp_path_factory):
    for field, approved, code in (
        ('max_scope_amendments', True, 'amendment_count_limit'),
        ('max_scope_amendment_requests', False, 'amendment_request_limit'),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_approval_rechecks_tightened_amendment_count_and_request_caps(
                db, healthy_attempt, field, approved, code,
            )


async def _assert_approval_rechecks_tightened_amendment_count_and_request_caps(db, healthy_attempt, field, approved, code):
    a = healthy_attempt
    await prior_amendment(a, db, 1, [], status="completed" if approved else "rejected", approved=approved)
    revision, request, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await github_approval_service.ensure_continuation_request_message(db, a.item, request, revision)
    setattr(a.scope, field, 1)
    await db.commit()
    with pytest.raises(GithubApprovalError) as refused:
        await github_approval_service.decide_continuation(
            db, a.item, authenticated_leader_member_id=a.leader.id,
            decision="approved", reason="Review the amendment", request_id=request.id)
    assert refused.value.detail == code
    await db.refresh(request)
    await db.refresh(revision)
    assert request.status == "pending" and revision.status == "proposed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_activation_time_budget_does_not_charge_an_approved_revision_twice(db, healthy_attempt):
    a = healthy_attempt
    await prior_amendment(a, db, 1, [], status="completed", approved=True)
    await prior_amendment(a, db, 2, [], status="completed", approved=True)
    revision, _, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    revision.status, revision.approved_at = "approved", datetime.utcnow()
    await db.commit()
    await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_decision_time_request_cap_names_itself_and_keeps_the_final_slot(tmp_path_factory):
    for limit in (2, 8):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            await _assert_the_decision_time_request_cap_names_itself_and_keeps_the_final_slot(
                db, healthy_attempt, limit,
            )


async def _assert_the_decision_time_request_cap_names_itself_and_keeps_the_final_slot(db, healthy_attempt, limit):
    a = healthy_attempt
    a.scope.max_continuation_revisions = 10
    a.scope.max_scope_amendment_requests = limit
    await db.commit()
    for number in range(1, limit - 1):
        await prior_amendment(a, db, number, [])
    revision, _, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)
    await prior_amendment(a, db, limit, [])
    await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)
    await prior_amendment(a, db, limit + 1, [])
    with pytest.raises(GithubApprovalError, match="amendment_request_limit"):
        await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_rejected_history_does_not_block_the_decision_time_budget(db, healthy_attempt):
    a = healthy_attempt
    revision, _, _ = await github_approval_service.create_scope_amendment_request(db, a.item, a.scope, **amendment(a))
    for number in range(2, 5):
        await prior_amendment(a, db, number, [])
    await github_approval_service.validate_amendment_budget(db, a.item, a.scope, revision)


# --- #1154 (Supervisor option A): an amendment names its whole effective set; withdrawals are explicit ------------

async def _amendment_rows(db, item_id):
    from app.models.database import GithubAttemptScopeRevision
    return (await db.scalars(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item_id))).all()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_amendment_that_omits_a_base_path_is_refused_before_anything_is_stored(db, healthy_attempt):
    # #1055: the owner named only the added path, the approved base fell out of allowed_paths, and completion then
    # refused the base-path changes. The omission is now refused when the amendment is proposed.
    a = healthy_attempt
    item_id, round_before = a.item.id, a.item.approval_round_count
    with pytest.raises(GithubApprovalError) as refused:
        await github_approval_service.create_scope_amendment_request(
            db, a.item, a.scope, **amendment(a, ["src/added.py"]))
    assert refused.value.detail == "amendment_base_paths_omitted"
    await db.rollback()
    assert await _amendment_rows(db, item_id) == []
    await db.refresh(a.item)
    assert a.item.approval_round_count == round_before


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_explicit_withdrawal_narrows_the_scope(db, healthy_attempt):
    a = healthy_attempt
    revision, approval, created = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a, ["src/added.py"]), withdrawn_paths=["src/base.py"])
    assert created and approval.status == "pending"
    assert revision.allowed_paths == ["src/added.py"]  # literal: the withdrawn base path is not allowed
    assert revision.amendment_base_paths == ["src/base.py"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_withdrawal_must_be_exactly_the_omitted_base_paths(tmp_path_factory):
    for paths, withdrawn in (
        (['src/added.py'], ['src/other.py']),
        (['src/base.py', 'src/added.py'], ['src/base.py']),
        (['src/added.py'], ['src/base.py', 'src/added.py']),
    ):
        async with _amendment_case(tmp_path_factory) as (db, tmp_path, monkeypatch):
            healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
            a = healthy_attempt
            item_id = a.item.id
            with pytest.raises(GithubApprovalError) as refused:
                await github_approval_service.create_scope_amendment_request(
                    db, a.item, a.scope, **amendment(a, paths), withdrawn_paths=withdrawn)
            assert refused.value.detail == "amendment_withdrawn_paths_invalid"
            await db.rollback()
            assert await _amendment_rows(db, item_id) == []


@pytest.mark.asyncio
async def test_the_api_passes_withdrawn_paths_through(db, healthy_attempt):
    from app.api.v1 import agent_teams
    from app.models.schemas import GithubScopeAmendmentCreate

    a = healthy_attempt
    args = amendment(a, ["src/added.py"])
    args.pop("authenticated_owner_member_id")
    args.pop("authenticated_owner_slot_id")
    session = await db.scalar(select(MailAgentSession).where(MailAgentSession.member_id == a.owner.id))
    accepted = await agent_teams.request_github_scope_amendment(
        a.item.id, GithubScopeAmendmentCreate(**args, withdrawn_paths=["src/base.py"]), session, db)
    assert accepted.revision.allowed_paths == ["src/added.py"]
    assert GithubScopeAmendmentCreate(**args).withdrawn_paths == []  # optional: old clients send nothing
