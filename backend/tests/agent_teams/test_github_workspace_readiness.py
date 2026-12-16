"""Workspace readiness distinguishes capacity from operator-repairable blockers."""
import asyncio
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.database import _run_sqlite_compat_migrations
from app.models.database import AgentTeamPreset, GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.services.github_workspace_readiness import (
    WorkspaceReadinessLimitExceeded, explain_workspace_wait, read_workspace_readiness,
)
from app.services.github_workspace_service import github_workspace_service
from tests.agent_teams.test_github_workspace_service import _workspace_database


async def _seed_workspace_scope(db, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    preset = AgentTeamPreset(name="Workspace readiness", created_by="test")
    db.add(preset)
    await db.flush()
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="owner", repo_name="repo", repo_path=str(repo))
    db.add(scope)
    await db.flush()
    return scope


@pytest_asyncio.fixture
async def workspace_scope(db, tmp_path):
    return await _seed_workspace_scope(db, tmp_path)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", ["workspaces", "waiting_items"])
async def test_director_workspace_readiness_detects_overflow_before_probing(db, workspace_scope, tmp_path, monkeypatch, overflow):
    if overflow == "workspaces":
        db.add_all([
            GithubWorkspace(scope_id=workspace_scope.id, path=str(tmp_path / f"workspace-{number}"))
            for number in range(65)
        ])
    else:
        db.add(GithubWorkspace(scope_id=workspace_scope.id, path=str(tmp_path / "workspace")))
        db.add_all([
            GithubWorkItem(scope_id=workspace_scope.id, issue_number=number + 1, issue_title="Waiting",
                           issue_url="https://example.test/issues", github_updated_at=datetime.utcnow(),
                           dispatch_status="pending", pending_reason="queued_no_workspace")
            for number in range(65)
        ])
    await db.flush()

    def unexpected_probe(_workspace):
        pytest.fail("Overflow must be detected before reading any workspace path")

    monkeypatch.setattr("app.services.github_workspace_readiness._workspace_path_blocker", unexpected_probe)
    with pytest.raises(WorkspaceReadinessLimitExceeded):
        await read_workspace_readiness(db, workspace_scope, director_view=True)


@pytest.mark.asyncio
async def test_cancelled_workspace_probe_reaps_the_git_child(monkeypatch):
    started = asyncio.Event()
    actions = []

    class Process:
        async def communicate(self):
            started.set()
            await asyncio.Future()

        def kill(self):
            actions.append("kill")

        async def wait(self):
            actions.append("wait")

    async def create_process(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    probe = asyncio.create_task(github_workspace_service._run_git(["rev-parse", "--show-toplevel"]))
    await started.wait()
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert actions == ["kill", "wait"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_dispatch_eligibility(tmp_path_factory):
    for case, state, reason, wait_reason in (
        ('linked', 'free', None, 'no_free_workspace'),
        ('primary', 'blocked', 'workspace_primary', 'no_free_workspace'),
        ('disabled', 'blocked', 'workspace_disabled', 'no_free_workspace'),
        ('not-dispatchable', 'blocked', 'workspace_not_dispatchable', 'no_free_workspace'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                workspace_scope = await _seed_workspace_scope(db, tmp_path)
                await _assert_workspace_readiness_cases(
                    db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
                )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_missing_checkout(tmp_path_factory):
    case, state, reason, wait_reason = ('missing', 'missing', 'workspace_missing', 'workspace_missing')
    tmp_path = tmp_path_factory.mktemp("case")
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _workspace_database() as db:
            workspace_scope = await _seed_workspace_scope(db, tmp_path)
            await _assert_workspace_readiness_cases(
                db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
            )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_repository_identity_mismatch(tmp_path_factory):
    for case, state, reason, wait_reason in (
        ('mismatch', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('standalone', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('linked-path', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('file-path', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('scope-checkout-path', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('scope-top-level-elsewhere', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('main-checkout', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
        ('worktree-top-level-elsewhere', 'blocked', 'repository_identity_mismatch', 'repository_identity_mismatch'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                workspace_scope = await _seed_workspace_scope(db, tmp_path)
                await _assert_workspace_readiness_cases(
                    db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
                )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_identity_unavailable(tmp_path_factory):
    for case, state, reason, wait_reason in (
        ('unreadable-worktree', 'blocked', 'workspace_identity_unavailable', 'workspace_identity_unavailable'),
        ('unreadable-repo', 'blocked', 'repository_identity_unavailable', 'repository_identity_unavailable'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                workspace_scope = await _seed_workspace_scope(db, tmp_path)
                await _assert_workspace_readiness_cases(
                    db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
                )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_incomplete_provisioning(tmp_path_factory):
    for case, state, reason, wait_reason in (
        ('provision-pending', 'blocked', 'workspace_provision_incomplete', 'workspace_provision_incomplete'),
        ('provision-failed', 'blocked', 'workspace_provision_incomplete', 'workspace_provision_incomplete'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                workspace_scope = await _seed_workspace_scope(db, tmp_path)
                await _assert_workspace_readiness_cases(
                    db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
                )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_failed_preparation(tmp_path_factory):
    case, state, reason, wait_reason = ('preparation-failed', 'blocked', 'workspace_preparation_failed', 'workspace_preparation_failed')
    tmp_path = tmp_path_factory.mktemp("case")
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _workspace_database() as db:
            workspace_scope = await _seed_workspace_scope(db, tmp_path)
            await _assert_workspace_readiness_cases(
                db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
            )


async def _assert_workspace_readiness_cases(
    db, tmp_path, monkeypatch, workspace_scope, case, state, reason, wait_reason,
):
    scope = workspace_scope
    repo = tmp_path / "repo"
    path = tmp_path / "checkout"
    if case == "scope-checkout-path":
        path = repo
    elif case == "linked-path":
        path.symlink_to(repo, target_is_directory=True)
    elif case == "file-path":
        path.touch()
    elif case not in {"missing", "provision-pending", "provision-failed"}:
        path.mkdir()
    if case == "mismatch":
        db.add(GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "other-missing")))
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(path),
        kind="primary" if case == "primary" else "worktree",
        enabled=case not in {"disabled", "provision-pending", "provision-failed"},
        dispatchable=case not in {"not-dispatchable", "provision-pending", "provision-failed"},
        provision_error={
            "provision-pending": "workspace_auto_provision_pending",
            "provision-failed": "workspace_auto_provision_failed: private diagnostic",
            "preparation-failed": "private diagnostic",
        }.get(case),
    )
    db.add(workspace)
    await db.commit()

    async def git_read(args):
        assert args[2:] == ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"]
        assert case not in {"linked-path", "file-path"}, "Invalid paths must be rejected before the Git read"
        common = (path if case == "main-checkout" else repo) / ".git"
        if args[1] == str(repo):
            if case == "unreadable-repo":
                raise OSError("private diagnostic")
            # A repository scope can point at a linked checkout of the same repository.
            git_dir = common / "worktrees" / repo.name if case in {"main-checkout", "scope-checkout-path"} else common
            top_level = repo.parent if case == "scope-top-level-elsewhere" else repo
            return 0, f"{git_dir}\n{common}\n{top_level}"
        assert args[1] == str(path)
        if case == "unreadable-worktree":
            return 128, "private diagnostic"
        if case == "mismatch":
            common = tmp_path / "unrelated" / ".git"
        git_dir = common / "worktrees" / path.name
        if case == "standalone":
            git_dir = common = path / ".git"
        if case == "main-checkout":
            git_dir = common
        top_level = path.parent if case == "worktree-top-level-elsewhere" else path
        return 0, f"{git_dir}\n{common}\n{top_level}"

    monkeypatch.setattr(github_workspace_service, "_runner", git_read)
    result = await read_workspace_readiness(db, scope)
    row = next(row for row in result.workspaces if row.workspace_id == workspace.id)
    assert (row.state, row.reason, row.leased_issue_number) == (state, reason, None)
    assert "private diagnostic" not in result.model_dump_json()
    assert await explain_workspace_wait(db, scope) == wait_reason


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_wait_reason_migration_preserves_waiting_item(db, workspace_scope):
    item = GithubWorkItem(
        scope_id=workspace_scope.id,
        issue_number=7,
        issue_title="An existing workspace wait",
        issue_url="https://example.test/issues/7",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        pending_reason="queued_no_workspace",
    )
    db.add(item)
    await db.commit()

    async with db.bind.connect() as conn:
        await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN workspace_wait_reason"))
        await conn.commit()
        await _run_sqlite_compat_migrations(conn)
        await _run_sqlite_compat_migrations(conn)
        row = (await conn.execute(
            text(
                "SELECT dispatch_status, pending_reason, workspace_wait_reason "
                "FROM github_work_items WHERE id = :id"
            ),
            {"id": item.id},
        )).one()
        assert row == ("pending", "queued_no_workspace", None)
