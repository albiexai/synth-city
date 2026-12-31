"""Workspace lease, provisioning, adoption, and reset tests."""
import asyncio
import os
import subprocess
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.config import settings
from app.database import Base
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    GithubWorkItem,
    GithubWorkspace,
    HostGap,
    TeamGithubScope,
)
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.github_workspace_service import (
    GIT_TIMEOUT_SECONDS,
    GithubWorkspaceConfigError,
    GithubWorkspaceCredentialRevokeError,
    GithubWorkspaceError,
    GithubWorkspaceRemoteError,
    GithubWorkspaceResetError,
    GithubWorkspaceService,
    WorktreeConfigSnapshot,
)
from tests.test_host_time_away import asleep, start_without_database, stores_fail


@asynccontextmanager
async def _workspace_database():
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
async def db():
    async with _workspace_database() as session:
        yield session


@contextmanager
def _row_overrides():
    """Give a table row its own patches and process-wide GitHub rate-limit state."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(github_rate_limit_service, "_observations", OrderedDict())
        yield monkeypatch


class FakeGitRunner:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.identities: dict[str, tuple[str, str, str] | None] = {}
        self.statuses: dict[str, str] = {}
        self.rev_counts: dict[str, str] = {}
        self.failures: dict[str, str] = {}

    async def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(args)
        path = args[1] if len(args) > 1 and args[0] == "-C" else ""
        command = args[2] if len(args) > 2 else ""
        failure = self.failures.get(command)
        if failure is not None:
            return 1, failure
        if command == "rev-parse":
            identity = self.identities.get(path)
            if identity is None:
                return 128, "fatal: not a git repository"
            return 0, "\n".join(identity) + "\n"
        if command == "status":
            return 0, self.statuses.get(path, "")
        if command == "rev-list":
            return 0, self.rev_counts.get(path, "0") + "\n"
        return 0, ""


async def _context(db, repo_path: Path):
    preset = AgentTeamPreset(name="Workspace Team", description="", created_by="test")
    db.add(preset)
    await db.flush()
    slot = AgentTeamSlot(
        preset_id=preset.id,
        position=0,
        display_name="Generalist",
        provider="codex-cli",
        repo_id="repo",
        repo_path=str(repo_path),
        repo_name="repo",
        launch_mode="plain",
        launch_options={},
        enabled=True,
    )
    db.add(slot)
    await db.flush()
    scope = TeamGithubScope(
        preset_id=preset.id,
        repo_owner="owner",
        repo_name="repo",
        repo_path=str(repo_path),
    )
    db.add(scope)
    await db.flush()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=304,
        issue_title="Provision workspaces",
        issue_url="https://github.com/owner/repo/issues/304",
        github_updated_at=datetime.utcnow(),
        owner_slot_id=slot.id,
    )
    db.add(item)
    await db.commit()
    return scope, slot, item


def _set_identity(runner: FakeGitRunner, path: Path, common_dir: Path, *, linked: bool):
    git_dir = common_dir / "worktrees" / path.name if linked else common_dir
    runner.identities[str(path)] = (str(git_dir), str(common_dir), str(path))


@pytest.mark.asyncio
async def test_lease_columns_default_to_null(db, tmp_path):
    """A lease predating G2 must read as no information."""
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
    )
    db.add(workspace)
    await db.commit()

    assert workspace.lease_token is None
    assert workspace.push_token_expires_at is None
    assert workspace.leased_owner_pid is None
    assert workspace.leased_owner_proc_start is None
    assert workspace.lease_last_owner_contact_at is None
    assert workspace.lease_release_reminded_at is None
    assert item.retry_requested_at is None
    assert item.brief_delivery_nudge_at is None
    assert item.brief_delivery_nudge_count is None
    assert item.brief_message_id is None


def test_read_proc_start_handles_comm_containing_spaces_and_parens():
    """Field 2 of /proc/<pid>/stat is parenthesized and may contain spaces or parens.

    A naive split() puts starttime at the wrong index. Spec §3.2 pins the
    rindex(")") recipe; this fixture is the case that breaks the naive version.

    Correction (2026-08-03): an earlier draft used range(100, 118) filler and
    landed the sentinel at index 25, so the test failed on its own arithmetic
    before reaching any production code. The field list is now built explicitly
    and its length asserted, because the bug was a hand-count and a hand-count
    is exactly what must not be trusted twice.
    """
    service = GithubWorkspaceService(runner=FakeGitRunner())

    # Everything after comm and before starttime: state + the six fixed numeric
    # fields (ppid pgrp session tty_nr tpgid flags), then filler. starttime is
    # field 22 overall = index 19 counting from state, so exactly 19 values
    # precede it.
    before_starttime = ["S", "1", "12345", "12345", "0", "-1", "4194560"] + [
        str(n) for n in range(100, 112)
    ]
    assert len(before_starttime) == 19  # guards the fixture, not the code
    raw = (
        "12345 (weird (proc) name) "
        + " ".join(before_starttime)
        + " 987654321 "
        + " ".join(str(n) for n in range(200, 210))
    )

    assert raw[raw.rindex(")") + 2:].split()[19] == "987654321"
    # The fixture must also DISCRIMINATE: every naive parse has to miss. If any
    # of these ever equals the sentinel, the fixture stopped testing the defect.
    assert raw.split()[19] != "987654321"
    assert raw.split()[21] != "987654321"
    assert raw[raw.index(")") + 2:].split()[19] != "987654321"

    assert service._parse_proc_start(raw) == "987654321"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_by_owner_requires_current_owner_and_token(db, tmp_path):
    scope, slot, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "merged"
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        lease_token="current-token",
        push_token_expires_at=datetime.utcnow() + timedelta(minutes=30),
        leased_owner_pid=123,
        leased_owner_proc_start="456",
        lease_last_owner_contact_at=datetime.utcnow(),
        lease_release_reminded_at=datetime.utcnow(),
    )
    db.add(workspace)
    await db.commit()
    workspace_id = workspace.id
    item_id = item.id
    slot_id = slot.id
    service = GithubWorkspaceService(runner=FakeGitRunner())
    item_id = item.id

    assert await service.release_by_owner(
        db,
        item_id,
        lease_token="wrong-token",
        workspace_id=workspace.id,
        scope_id=scope.id,
        owner_slot_id=slot.id,
        expected_leased_at=workspace.leased_at,
    ) is False
    await db.refresh(workspace)
    await db.refresh(item)
    await db.refresh(scope)
    await db.refresh(slot)
    assert workspace.leased_item_id == item_id

    other = AgentTeamSlot(
        preset_id=scope.preset_id,
        position=1,
        display_name="Replacement",
        provider="codex-cli",
        repo_id="repo",
        repo_path=str(tmp_path / "repo"),
        repo_name="repo",
        launch_mode="plain",
        launch_options={},
        enabled=True,
    )
    db.add(other)
    await db.flush()
    item.owner_slot_id = other.id
    await db.commit()
    assert await service.release_by_owner(
        db,
        item_id,
        lease_token="current-token",
        workspace_id=workspace.id,
        scope_id=scope.id,
        owner_slot_id=slot.id,
        expected_leased_at=workspace.leased_at,
    ) is False
    await db.refresh(workspace)
    await db.refresh(item)
    await db.refresh(scope)
    await db.refresh(other)
    assert workspace.leased_item_id == item_id

    assert await service.release_by_owner(
        db,
        item_id,
        lease_token="current-token",
        workspace_id=workspace.id,
        scope_id=scope.id,
        owner_slot_id=other.id,
        expected_leased_at=workspace.leased_at,
    ) is True
    await db.refresh(workspace)
    assert workspace.leased_item_id is None
    assert workspace.lease_token is None
    assert workspace.push_token_expires_at is None
    assert workspace.leased_owner_pid is None
    assert workspace.leased_owner_proc_start is None
    assert workspace.lease_last_owner_contact_at is None
    assert workspace.lease_release_reminded_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_clears_lease_when_worktree_directory_is_gone(tmp_path_factory):
    for app_auth in [False, True]:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_force_release_clears_lease_when_worktree_directory_is_gone(
                    db, tmp_path, monkeypatch, app_auth,
                )


async def _assert_force_release_clears_lease_when_worktree_directory_is_gone(
    db, tmp_path, monkeypatch, app_auth
):
    scope, _, item = await _context(db, tmp_path / "repo")
    revoked = []
    if app_auth:
        scope.github_auth_mode = "app"
        scope.github_app_installation_id = 55

        async def revoke(installation_id, owner, repo, **kwargs):
            revoked.append((installation_id, owner, repo, kwargs["cache_subject"]))
            return True

        monkeypatch.setattr(
            "app.services.github_workspace_service.github_app_auth_service."
            "revoke_cached_repository_token",
            revoke,
        )
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "missing-worktree"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="acquisition-token",
        push_token_expires_at=(
            datetime.utcnow() + timedelta(minutes=30) if app_auth else None
        ),
    )
    db.add(workspace)
    await db.commit()

    assert await GithubWorkspaceService().force_release_acquisition(
        db,
        workspace_id=workspace.id,
        scope_id=scope.id,
        item_id=item.id,
        expected_leased_at=workspace.leased_at,
        lease_token=workspace.lease_token,
    ) is True

    await db.refresh(workspace)
    assert workspace.leased_item_id is None
    assert workspace.lease_token is None
    assert len(revoked) == int(app_auth)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_skips_unavailable_worktree_config(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    repo = tmp_path / "repo"
    worktree = tmp_path / "linked-worktree"
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "test-worktree", str(worktree)], check=True, capture_output=True)
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(worktree),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="acquisition-token",
    )
    db.add(workspace)
    await db.commit()

    assert await GithubWorkspaceService().force_release_acquisition(
        db,
        workspace_id=workspace.id,
        scope_id=scope.id,
        item_id=item.id,
        expected_leased_at=workspace.leased_at,
        lease_token=workspace.lease_token,
    ) is True
    await db.refresh(workspace)
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_release_does_not_revoke_any_acquisition_token(
    db, tmp_path, monkeypatch
):
    scope, slot, item = await _context(db, tmp_path / "repo")
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    item.dispatch_status = "merged"
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="captured-token",
    )
    db.add(workspace)
    await db.commit()
    workspace_id = workspace.id
    item_id = item.id
    slot_id = slot.id
    scope_id = scope.id
    leased_at = workspace.leased_at
    service = GithubWorkspaceService(runner=FakeGitRunner())
    subjects = []

    async def replace_acquisition(_workspace):
        await db.execute(
            update(GithubWorkspace)
            .where(GithubWorkspace.id == workspace_id)
            .values(lease_token="replacement-token")
        )
        await db.commit()
        return WorktreeConfigSnapshot(values={})

    async def revoke(_installation_id, _owner, _repo, **kwargs):
        subjects.append(kwargs["cache_subject"])
        return True

    monkeypatch.setattr(service, "snapshot_worktree_config", replace_acquisition)
    monkeypatch.setattr(
        "app.services.github_workspace_service.github_app_auth_service."
        "revoke_cached_repository_token",
        revoke,
    )

    assert await service.release_by_owner(
        db,
        item_id,
        lease_token="captured-token",
        workspace_id=workspace_id,
        scope_id=scope_id,
        owner_slot_id=slot_id,
        expected_leased_at=leased_at,
    ) is False

    assert subjects == []
    await db.refresh(workspace)
    assert workspace.lease_token == "replacement-token"
    assert workspace.leased_item_id == item_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_successful_release_revokes_the_captured_push_token(
    db, tmp_path, monkeypatch
):
    scope, slot, item = await _context(db, tmp_path / "repo")
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="captured-token",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())
    subjects = []

    async def revoke(_installation_id, _owner, _repo, **kwargs):
        subjects.append(kwargs["cache_subject"])
        return True

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_app_auth_service."
        "revoke_cached_repository_token",
        revoke,
    )

    assert await service.release(db, item.id) is True

    assert subjects == [
        f"workspace:{workspace.id}:lease:captured-token:slot:{slot.id}"
    ]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_quarantines_a_live_token_after_backend_cache_loss(
    db, tmp_path, monkeypatch
):
    scope, _, item = await _context(db, tmp_path / "repo")
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="captured-token",
        push_token_expires_at=datetime.utcnow() + timedelta(minutes=30),
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    service = GithubWorkspaceService(runner=FakeGitRunner())

    async def cache_miss(*_args, **_kwargs):
        return False

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_app_auth_service."
        "revoke_cached_repository_token",
        cache_miss,
    )

    with pytest.raises(
        GithubWorkspaceCredentialRevokeError,
        match="backend token cache was lost",
    ):
        await service.release(db, item_id)

    await db.refresh(workspace)
    assert workspace.leased_item_id == item_id
    assert workspace.lease_token == "captured-token"

    workspace.push_token_expires_at = datetime.utcnow() - timedelta(minutes=1)
    await db.commit()

    assert await service.release(db, item_id) is True
    await db.refresh(workspace)
    assert workspace.leased_item_id is None
    assert workspace.push_token_expires_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_refreshes_quarantine_after_waiting_for_the_config_lock(
    db, tmp_path, monkeypatch
):
    scope, _, item = await _context(db, tmp_path / "repo")
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="captured-token",
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    future_expiry = datetime.utcnow() + timedelta(minutes=30)
    await db.execute(
        update(GithubWorkspace)
        .where(GithubWorkspace.id == workspace.id)
        .values(push_token_expires_at=future_expiry)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    assert workspace.push_token_expires_at is None
    service = GithubWorkspaceService(runner=FakeGitRunner())

    async def cache_miss(*_args, **_kwargs):
        return False

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_app_auth_service."
        "revoke_cached_repository_token",
        cache_miss,
    )

    with pytest.raises(GithubWorkspaceCredentialRevokeError):
        await service.release(db, item_id)

    await db.refresh(workspace)
    assert workspace.leased_item_id == item_id
    assert workspace.push_token_expires_at == future_expiry


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_preserves_unflushed_caller_item_state(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease",
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    item.dispatch_status = "failed"
    item.pending_reason = "queued_auth_mode_unresolved"
    item.status_note = "Preserve this release diagnostic."
    service = GithubWorkspaceService(runner=FakeGitRunner())

    assert await service.release(db, item_id) is True

    await db.refresh(item)
    assert item.dispatch_status == "failed"
    assert item.pending_reason == "queued_auth_mode_unresolved"
    assert item.status_note == "Preserve this release diagnostic."


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_cancellation_rolls_back_lease_and_restores_config(
    db, tmp_path, monkeypatch
):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease",
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    service = GithubWorkspaceService(runner=FakeGitRunner())
    snapshot = WorktreeConfigSnapshot(values={})
    restored = []

    async def snapshot_config(_workspace):
        return snapshot

    async def cancel_cleanup(_workspace):
        raise asyncio.CancelledError

    async def restore(_workspace, restored_snapshot):
        restored.append(restored_snapshot)

    monkeypatch.setattr(service, "snapshot_worktree_config", snapshot_config)
    monkeypatch.setattr(service, "remove_managed_worktree_config", cancel_cleanup)
    monkeypatch.setattr(service, "restore_worktree_config", restore)

    with pytest.raises(asyncio.CancelledError):
        await service.release(db, item_id)

    await db.refresh(workspace)
    assert workspace.leased_item_id == item_id
    assert workspace.lease_token == "lease"
    assert restored == [snapshot]


@pytest.mark.asyncio
async def test_touch_owner_contact_is_owner_and_acquisition_conditional(db, tmp_path):
    scope, slot, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        lease_token="current-token",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    await service.touch_owner_contact(
        db,
        item.id,
        lease_token=None,
        owner_slot_id=slot.id,
    )
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at is None

    await service.touch_owner_contact(
        db,
        item.id,
        lease_token="wrong-token",
        owner_slot_id=slot.id,
    )
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at is None

    await service.touch_owner_contact(
        db,
        item.id,
        lease_token="current-token",
        owner_slot_id=slot.id + 999,
    )
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at is None

    await service.touch_owner_contact(
        db,
        item.id,
        lease_token="current-token",
        owner_slot_id=slot.id,
    )
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at is not None


@pytest.mark.asyncio
async def test_owner_process_alive_is_true_when_pid_is_null(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(tmp_path / "ws"), leased_item_id=item.id
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    assert service._owner_process_is_alive(workspace) is True


@pytest.mark.asyncio
async def test_owner_process_alive_is_false_for_dead_pid(db, tmp_path, monkeypatch):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        leased_owner_pid=123456,
        leased_owner_proc_start="123",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    def _dead(_pid):
        raise ProcessLookupError()

    monkeypatch.setattr(service, "_read_proc_start", _dead)

    assert service._owner_process_is_alive(workspace) is False


@pytest.mark.asyncio
async def test_owner_process_alive_is_false_when_proc_start_differs(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        leased_owner_pid=os.getpid(),
        leased_owner_proc_start="999999999",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    assert service._owner_process_is_alive(workspace) is False


@pytest.mark.asyncio
async def test_owner_process_alive_is_true_for_this_process(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    service = GithubWorkspaceService(runner=FakeGitRunner())
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        leased_owner_pid=os.getpid(),
        leased_owner_proc_start=service._read_proc_start(os.getpid()),
    )
    db.add(workspace)
    await db.commit()

    assert service._owner_process_is_alive(workspace) is True


@pytest.mark.asyncio
async def test_owner_process_alive_is_true_when_proc_unreadable(db, tmp_path, monkeypatch):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        leased_owner_pid=os.getpid(),
        leased_owner_proc_start="123",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    def _boom(_pid):
        raise PermissionError("denied")

    monkeypatch.setattr(service, "_read_proc_start", _boom)

    assert service._owner_process_is_alive(workspace) is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acquire_leases_oldest_available_workspace(db, tmp_path):
    repo_path = tmp_path / "repo"
    scope, _, item = await _context(db, repo_path)
    runner = FakeGitRunner()
    service = GithubWorkspaceService(runner=runner)
    first = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws1"))
    second = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws2"))
    db.add_all([first, second])
    await db.commit()

    acquired = await service.acquire(db, scope, item)

    assert acquired.id == first.id
    assert acquired.leased_item_id == item.id
    assert acquired.leased_at is not None


@pytest.mark.asyncio
async def test_acquire_mints_a_fresh_token_each_acquisition(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    service = GithubWorkspaceService(runner=FakeGitRunner())
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add(workspace)
    await db.commit()

    first = await service.acquire(db, scope, item)
    first_token = first.lease_token
    await service.release(db, item.id)
    second = await service.acquire(db, scope, item)

    assert first_token is not None
    assert second.lease_token is not None
    assert second.lease_token != first_token


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acquire_returning_held_lease_does_not_remint(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    service = GithubWorkspaceService(runner=FakeGitRunner())
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add(workspace)
    await db.commit()

    first = await service.acquire(db, scope, item)
    token = first.lease_token
    again = await service.acquire(db, scope, item)

    assert again.id == first.id
    assert again.lease_token == token


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acquire_returns_none_when_every_workspace_is_leased(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    other = GithubWorkItem(
        scope_id=scope.id,
        issue_number=305,
        issue_title="Other",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(other)
    await db.flush()
    db.add(GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"), leased_item_id=other.id))
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).acquire(db, scope, item) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acquire_is_idempotent_for_existing_lease(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
    )
    db.add(workspace)
    await db.commit()
    runner = FakeGitRunner()

    acquired = await GithubWorkspaceService(runner=runner).acquire(db, scope, item)

    assert acquired.id == workspace.id
    assert runner.calls == []


@pytest.mark.asyncio
async def test_acquire_ignores_unavailable_workspace(tmp_path_factory):
    for field in ['enabled', 'dispatchable']:
        tmp_path = tmp_path_factory.mktemp("case")
        async with _workspace_database() as db:
            scope, _, item = await _context(db, tmp_path / "repo")
            values = {"enabled": True, "dispatchable": True}
            values[field] = False
            db.add(GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"), **values))
            await db.commit()

            assert await GithubWorkspaceService(runner=FakeGitRunner()).acquire(db, scope, item) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_non_dispatchable_primary_never_wins_acquire(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    primary = GithubWorkspace(
        scope_id=scope.id,
        path=scope.repo_path,
        kind="primary",
        dispatchable=False,
    )
    worktree = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add_all([primary, worktree])
    await db.commit()

    acquired = await GithubWorkspaceService(runner=FakeGitRunner()).acquire(db, scope, item)

    assert acquired.id == worktree.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatchable_primary_is_skipped_by_default(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    primary = GithubWorkspace(
        scope_id=scope.id,
        path=scope.repo_path,
        kind="primary",
        dispatchable=True,
    )
    worktree = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add_all([primary, worktree])
    await db.commit()

    acquired = await GithubWorkspaceService(runner=FakeGitRunner()).acquire(
        db, scope, item
    )

    assert acquired.id == worktree.id
    assert primary.leased_item_id is None
    assert primary.lease_token is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_allow_primary_is_the_only_positive_primary_path(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    primary = GithubWorkspace(
        scope_id=scope.id,
        path=scope.repo_path,
        kind="primary",
        dispatchable=True,
    )
    db.add(primary)
    await db.commit()

    service = GithubWorkspaceService(runner=FakeGitRunner())
    assert await service.acquire(db, scope, item) is None
    acquired = await service.acquire(db, scope, item, allow_primary=True)

    assert acquired.id == primary.id
    assert acquired.leased_item_id == item.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_held_primary_is_metadata_released_before_worktree_selection(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    primary = GithubWorkspace(
        scope_id=scope.id,
        path=scope.repo_path,
        kind="primary",
        dispatchable=True,
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="legacy-primary",
    )
    worktree = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add_all([primary, worktree])
    await db.commit()
    runner = FakeGitRunner()

    acquired = await GithubWorkspaceService(runner=runner).acquire(db, scope, item)

    assert acquired.id == worktree.id
    assert primary.leased_item_id is None
    assert all(call[1] != primary.path for call in runner.calls if len(call) > 1)


def test_slot_email_is_ascii_bounded_and_has_a_safe_fallback():
    service = GithubWorkspaceService(runner=FakeGitRunner())

    assert service.slot_email("Backend SME", 12) == (
        "backend-sme+slot12@synth-city.local"
    )
    assert service.slot_email("... !!!", 3) == "agent+slot3@synth-city.local"
    assert service.slot_email("工程師", 4) == "agent+slot4@synth-city.local"
    email = service.slot_email("A" * 200, 987)
    assert len(email.split("@", 1)[0].encode()) <= 64


def test_credential_helper_uses_configured_loopback_port(monkeypatch):
    monkeypatch.setattr(settings, "port", 9123)

    command = GithubWorkspaceService._credential_helper_command("lease-value")

    assert "http://127.0.0.1:9123" in command
    assert "0.0.0.0" not in command
    assert "127.0.0.1:8000" not in command


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_configure_cancellation_restores_the_previous_worktree_config(
    monkeypatch
):
    workspace = GithubWorkspace(
        id=44,
        scope_id=1,
        path="/tmp/cancelled-config",
        kind="worktree",
        lease_token="lease",
    )
    service = GithubWorkspaceService(runner=FakeGitRunner())
    snapshot = WorktreeConfigSnapshot(values={})
    restored = []

    async def take_snapshot(_workspace):
        return snapshot

    async def cancel_identity(*args, **kwargs):
        raise asyncio.CancelledError

    async def restore(_workspace, restored_snapshot):
        restored.append(restored_snapshot)

    monkeypatch.setattr(service, "snapshot_worktree_config", take_snapshot)
    monkeypatch.setattr(service, "apply_slot_identity", cancel_identity)
    monkeypatch.setattr(service, "restore_worktree_config", restore)

    with pytest.raises(asyncio.CancelledError):
        await service.configure_dispatch_worktree(
            workspace,
            display_name="Owner",
            slot_id=1,
            app_mode=True,
        )

    assert restored == [snapshot]


def _git(env, *args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        text=True,
        capture_output=True,
    ).stdout


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("pull_state", ["merged", "open", "closed_unmerged"])
async def test_release_accepts_clean_pushed_pr_head_outside_stale_base(
    db, tmp_path, monkeypatch, pull_state
):
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    repo = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    worktree = tmp_path / "worktree"
    _git(env, "init", "-b", "master", str(repo))
    _git(env, "config", "user.name", "Tester", cwd=repo)
    _git(env, "config", "user.email", "tester@example.com", cwd=repo)
    (repo / "README").write_text("base\n")
    _git(env, "add", "README", cwd=repo)
    _git(env, "commit", "-m", "base", cwd=repo)
    base_sha = _git(env, "rev-parse", "HEAD", cwd=repo).strip()
    _git(env, "init", "--bare", str(remote))
    _git(env, "remote", "add", "origin", str(remote), cwd=repo)
    _git(env, "push", "-u", "origin", "master", cwd=repo)
    _git(env, "worktree", "add", "-b", "deck/test-attempt", str(worktree), cwd=repo)
    (worktree / "change.txt").write_text("pushed change\n")
    _git(env, "add", "change.txt", cwd=worktree)
    _git(env, "commit", "-m", "change", cwd=worktree)
    pushed_sha = _git(env, "rev-parse", "HEAD", cwd=worktree).strip()
    _git(env, "push", "-u", "origin", "deck/test-attempt", cwd=worktree)
    if pull_state == "merged":
        _git(env, "merge", "--squash", "deck/test-attempt", cwd=repo)
        _git(env, "commit", "-m", "squash", cwd=repo)
        _git(env, "push", "origin", "master", cwd=repo)
    _git(env, "update-ref", "refs/remotes/origin/master", base_sha, cwd=repo)
    assert int(_git(env, "rev-list", "--count", "origin/master..HEAD", cwd=worktree)) > 0

    scope, _, item = await _context(db, repo)
    scope.base_ref = "origin/master"
    scope.github_auth_mode = "ambient"
    item.pr_number = 42
    item.dispatch_head_ref = "deck/test-attempt"
    if pull_state == "closed_unmerged":
        item.dispatch_status = "completed"
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(worktree), kind="worktree", leased_item_id=item.id
    )
    db.add(workspace)
    await db.commit()
    monkeypatch.setattr(
        "app.services.github_workspace_service._GIT_ENV",
        {**env, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""},
    )

    async def get_pull(*_args, **_kwargs):
        return {
            "state": "open" if pull_state == "open" else "closed",
            "merged_at": "2026-09-29T08:46:06Z" if pull_state == "merged" else None,
            "head": {
                "sha": pushed_sha,
                "ref": "deck/test-attempt",
                "repo": {"full_name": "owner/repo"},
            },
        }

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_client.get_pull", get_pull
    )
    service = GithubWorkspaceService()
    assert await service.release_blocker(scope, workspace, item) is None

    if pull_state == "closed_unmerged":
        item.dispatch_status = "escalated"
        assert "not the pushed head" in await service.release_blocker(scope, workspace, item)
        item.dispatch_status = "completed"

    (worktree / "change.txt").write_text("not committed\n")
    assert "uncommitted" in await service.release_blocker(scope, workspace, item)
    _git(env, "checkout", "--", "change.txt", cwd=worktree)
    (worktree / "local.txt").write_text("not pushed\n")
    _git(env, "add", "local.txt", cwd=worktree)
    _git(env, "commit", "-m", "local only", cwd=worktree)
    assert "not the pushed head" in await service.release_blocker(scope, workspace, item)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_refuses_unverifiable_or_unrelated_pr_head(db, tmp_path, monkeypatch):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.pr_number = 42
    item.dispatch_head_ref = "deck/test-attempt"
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(tmp_path / "worktree"), kind="worktree"
    )
    runner = FakeGitRunner()
    runner.statuses[workspace.path] = ""
    runner.rev_counts[workspace.path] = "2"
    runner.identities[workspace.path] = ("a" * 40,)
    service = GithubWorkspaceService(runner=runner)

    async def get_pull(*_args, **_kwargs):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_client.get_pull", get_pull
    )
    assert "could not be verified" in await service.release_blocker(scope, workspace, item)

    async def unrelated_pull(*_args, **_kwargs):
        return {
            "state": "open",
            "merged_at": None,
            "head": {
                "sha": "a" * 40,
                "ref": "deck/test-attempt",
                "repo": {"full_name": "other/repo"},
            },
        }

    monkeypatch.setattr(
        "app.services.github_workspace_service.github_client.get_pull", unrelated_pull
    )
    assert "not the pushed head" in await service.release_blocker(scope, workspace, item)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_completed_release_requires_exact_closed_pr_proof(tmp_path_factory):
    for bad_proof in ['head', 'branch', 'repository', 'merge_state']:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_completed_release_requires_exact_closed_pr_proof(
                    db, tmp_path, monkeypatch, bad_proof,
                )


async def _assert_completed_release_requires_exact_closed_pr_proof(db, tmp_path, monkeypatch, bad_proof):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.pr_number = 42
    item.dispatch_head_ref = "deck/test-attempt"
    item.dispatch_status = "completed"
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "worktree"), kind="worktree")
    runner = FakeGitRunner()
    runner.statuses[workspace.path] = ""
    runner.rev_counts[workspace.path] = "2"
    runner.identities[workspace.path] = ("a" * 40,)
    pull = {
        "state": "closed", "merged_at": None,
        "head": {"sha": "a" * 40, "ref": item.dispatch_head_ref, "repo": {"full_name": "owner/repo"}},
    }
    if bad_proof == "head":
        pull["head"]["sha"] = "b" * 40
    elif bad_proof == "branch":
        pull["head"]["ref"] = "deck/other-attempt"
    elif bad_proof == "repository":
        pull["head"]["repo"] = {"full_name": "fork/repo"}
    else:
        del pull["merged_at"]

    async def get_pull(*_args, **_kwargs):
        return pull

    monkeypatch.setattr("app.services.github_workspace_service.github_client.get_pull", get_pull)
    service = GithubWorkspaceService(runner=runner)
    assert "not the pushed head" in await service.release_blocker(scope, workspace, item)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_worktree_identity_and_app_helper_are_isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    sibling = tmp_path / "sibling"
    _git(env, "init", "-b", "main", str(repo))
    _git(env, "config", "user.name", "Human", cwd=repo)
    _git(env, "config", "user.email", "human@example.com", cwd=repo)
    (repo / "README").write_text("base\n")
    _git(env, "add", "README", cwd=repo)
    _git(env, "commit", "-m", "base", cwd=repo)
    _git(env, "worktree", "add", "--detach", str(worktree), cwd=repo)
    _git(env, "worktree", "add", "--detach", str(sibling), cwd=repo)
    _git(
        env,
        "config",
        "--global",
        "credential.https://github.com.helper",
        "ambient-helper",
    )
    monkeypatch.setattr(
        "app.services.github_workspace_service._GIT_ENV",
        {**env, "GIT_ASKPASS": "", "SSH_ASKPASS": ""},
    )
    workspace = GithubWorkspace(
        id=42,
        scope_id=1,
        path=str(worktree),
        kind="worktree",
        lease_token="lease-value",
    )
    service = GithubWorkspaceService()

    await service.configure_dispatch_worktree(
        workspace,
        display_name="Backend SME",
        slot_id=12,
        app_mode=True,
    )

    assert _git(env, "config", "--worktree", "--get", "user.name", cwd=worktree).strip() == (
        "Backend SME (Synth City agent)"
    )
    assert _git(env, "config", "--worktree", "--get", "user.email", cwd=worktree).strip() == (
        "backend-sme+slot12@synth-city.local"
    )
    helper_values = _git(
        env,
        "config",
        "--worktree",
        "--get-all",
        "credential.https://github.com.helper",
        cwd=worktree,
    ).splitlines()
    assert helper_values[0] == ""
    assert "127.0.0.1" in helper_values[1]
    assert "--lease lease-value" in helper_values[1]
    assert _git(env, "config", "--get", "user.name", cwd=repo).strip() == "Human"
    assert _git(env, "config", "--get", "user.name", cwd=sibling).strip() == "Human"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambient_identity_does_not_shadow_global_helper(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    _git(env, "init", "-b", "main", str(repo))
    _git(env, "config", "user.name", "Human", cwd=repo)
    _git(env, "config", "user.email", "human@example.com", cwd=repo)
    (repo / "README").write_text("base\n")
    _git(env, "add", "README", cwd=repo)
    _git(env, "commit", "-m", "base", cwd=repo)
    _git(env, "worktree", "add", "--detach", str(worktree), cwd=repo)
    _git(
        env,
        "config",
        "--global",
        "credential.https://github.com.helper",
        "ambient-helper",
    )
    monkeypatch.setattr(
        "app.services.github_workspace_service._GIT_ENV",
        {**env, "GIT_ASKPASS": "", "SSH_ASKPASS": ""},
    )
    workspace = GithubWorkspace(
        id=43,
        scope_id=1,
        path=str(worktree),
        kind="worktree",
        lease_token="lease-value",
    )

    await GithubWorkspaceService().configure_dispatch_worktree(
        workspace,
        display_name="Architect",
        slot_id=1,
        app_mode=False,
    )

    result = subprocess.run(
        [
            "git",
            "config",
            "--worktree",
            "--get-all",
            "credential.https://github.com.helper",
        ],
        cwd=worktree,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1
    assert _git(
        env,
        "config",
        "--get",
        "credential.https://github.com.helper",
        cwd=worktree,
    ).strip() == "ambient-helper"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_removes_managed_worktree_identity_and_helper(tmp_path_factory):
    for app_mode in [False, True]:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_release_removes_managed_worktree_identity_and_helper(
                    db, tmp_path, monkeypatch, app_mode,
                )


async def _assert_release_removes_managed_worktree_identity_and_helper(
    db, tmp_path, monkeypatch, app_mode
):
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    _git(env, "init", "-b", "main", str(repo))
    _git(env, "config", "user.name", "Human", cwd=repo)
    _git(env, "config", "user.email", "human@example.com", cwd=repo)
    (repo / "README").write_text("base\n")
    _git(env, "add", "README", cwd=repo)
    _git(env, "commit", "-m", "base", cwd=repo)
    _git(env, "worktree", "add", "--detach", str(worktree), cwd=repo)
    monkeypatch.setattr(
        "app.services.github_workspace_service._GIT_ENV",
        {**env, "GIT_ASKPASS": "", "SSH_ASKPASS": ""},
    )
    scope, slot, item = await _context(db, repo)
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(worktree),
        kind="worktree",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-value",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService()
    await service.configure_dispatch_worktree(
        workspace,
        display_name=slot.display_name,
        slot_id=slot.id,
        app_mode=app_mode,
    )

    assert await service.release(db, item.id) is True

    for key in (
        "user.name",
        "user.email",
        "credential.https://github.com.useHttpPath",
        "credential.https://github.com.helper",
    ):
        result = subprocess.run(
            ["git", "config", "--worktree", "--get-all", key],
            cwd=worktree,
            env=env,
            text=True,
            capture_output=True,
        )
        assert result.returncode == 1
    await db.refresh(workspace)
    assert workspace.leased_item_id is None
    assert workspace.lease_token is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_app_remote_validation_refuses_unsafe_urls():
    for url in (
        'git@github.com:owner/repo.git',
        'https://github.com/other/repo.git',
        'https://user@github.com/owner/repo.git',
        'https://github.com:443/owner/repo.git',
        'https://github.com/owner/repo.git?x=1',
    ):
        await _assert_app_remote_validation_refuses_unsafe_urls(url)


async def _assert_app_remote_validation_refuses_unsafe_urls(url):
    async def remote_runner(args):
        return 0, f"{url}\n"

    scope = TeamGithubScope(repo_owner="owner", repo_name="repo")
    workspace = GithubWorkspace(path="/tmp/worktree")

    with pytest.raises(GithubWorkspaceRemoteError) as exc_info:
        await GithubWorkspaceService(runner=remote_runner).validate_app_remote(
            scope, workspace
        )
    assert "origin" in str(exc_info.value)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attempt_base_freezes_origin_head_to_the_worktree_branch():
    async def base_runner(args):
        assert args[-3:] == [
            "symbolic-ref",
            "--short",
            "refs/remotes/origin/HEAD",
        ]
        return 0, "origin/main\n"

    scope = TeamGithubScope(base_ref="origin/HEAD")
    workspace = GithubWorkspace(path="/tmp/worktree")

    resolved = await GithubWorkspaceService(
        runner=base_runner
    ).resolve_attempt_base_ref(scope, workspace)

    assert resolved == "origin/main"


@pytest.mark.asyncio
async def test_attempt_base_refuses_an_unresolved_origin_head():
    async def base_runner(_args):
        return 1, "fatal: ref refs/remotes/origin/HEAD is not a symbolic ref"

    scope = TeamGithubScope(base_ref="origin/HEAD")
    workspace = GithubWorkspace(path="/tmp/worktree")

    with pytest.raises(GithubWorkspaceConfigError, match="immutable dispatch base"):
        await GithubWorkspaceService(runner=base_runner).resolve_attempt_base_ref(
            scope,
            workspace,
        )


@pytest.mark.asyncio
async def test_attempt_base_keeps_an_explicit_ref_without_git_lookup():
    async def unexpected_runner(_args):
        raise AssertionError("explicit bases do not need resolution")

    scope = TeamGithubScope(base_ref="origin/release")
    workspace = GithubWorkspace(path="/tmp/worktree")

    resolved = await GithubWorkspaceService(
        runner=unexpected_runner
    ).resolve_attempt_base_ref(scope, workspace)

    assert resolved == "origin/release"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_is_idempotent(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())

    await service.release(db, item.id)
    await service.release(db, item.id)

    assert workspace.leased_item_id is None
    assert workspace.released_at is not None


def _mock_dead_owner(monkeypatch):
    def _dead(self, pid):
        raise ProcessLookupError()

    monkeypatch.setattr(GithubWorkspaceService, "_read_proc_start", _dead)


@pytest.fixture
def dead_owner(monkeypatch):
    _mock_dead_owner(monkeypatch)


def _stale_lease(scope, tmp_path, item, **overrides):
    fields = dict(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
        leased_at=datetime.utcnow() - timedelta(seconds=25000),
        lease_token="t1",
        leased_owner_pid=123456,
        leased_owner_proc_start="123",
        lease_last_owner_contact_at=None,
    )
    fields.update(overrides)
    return GithubWorkspace(**fields)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_releases_dead_silent_clean_lease(tmp_path_factory):
    for status in ['escalated', 'failed', 'merged', 'completed']:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            _mock_dead_owner(monkeypatch)
            async with _workspace_database() as db:
                scope, _, item = await _context(db, tmp_path / "repo")
                item.dispatch_status = status
                db.add(_stale_lease(scope, tmp_path, item))
                await db.commit()

                count = await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope)

                assert count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("record", [True, False], ids=["stored gap", "gap not noticed yet"])
@pytest.mark.parametrize(("silent", "contact", "released"), [
    (14, None, 0), (20, 14, 0), (20, None, 1), (20, 19.5, 1),
], ids=["leased 1 h before", "contact 1 h before", "leased 7 h before", "contact 6.5 h before"])
async def test_a_lease_does_not_grow_old_during_a_gap(
    db, tmp_path, dead_owner, monkeypatch, record, silent, contact, released,
):
    """The factory slept for 13 hours. Only the other hours count against the limit of 6."""
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    now = datetime.utcnow()
    db.add(_stale_lease(scope, tmp_path, item, leased_at=now - timedelta(hours=silent),
                        lease_last_owner_contact_at=contact and now - timedelta(hours=contact)))
    await db.commit()
    await start_without_database(monkeypatch)
    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0
    await asleep(db.bind, monkeypatch, record=record)
    if not record:
        with monkeypatch.context() as patch:
            stores_fail(patch)
            assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0
    # This pass stores the gap first when it must. So the first pass that can release does it.
    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == released


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["not proven", "from before the column"])
async def test_a_gap_without_a_proven_start_gives_a_lease_no_time(db, tmp_path, dead_owner, monkeypatch, start):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    now, silent = datetime.utcnow(), 7 if start == "not proven" else 14
    db.add(_stale_lease(scope, tmp_path, item, leased_at=now - timedelta(hours=silent)))
    await db.commit()
    if start == "not proven":  # a controller without the boot ID ran, then 13 hours of sleep, the lease and 7 hours
        await asleep(db.bind, monkeypatch, record=False, awake=7, blind=True)
    else:
        await asleep(db.bind, monkeypatch)
        assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0
        await db.execute(update(HostGap).values(start_proven=None))
        await db.commit()
    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 1
    assert await db.scalar(select(HostGap.start_proven)) is (False if start == "not proven" else None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_with_live_owner_process(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    service = GithubWorkspaceService(runner=FakeGitRunner())
    db.add(
        _stale_lease(
            scope,
            tmp_path,
            item,
            leased_owner_pid=os.getpid(),
            leased_owner_proc_start=service._read_proc_start(os.getpid()),
        )
    )
    await db.commit()

    assert await service.reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_within_threshold(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    db.add(
        _stale_lease(
            scope,
            tmp_path,
            item,
            leased_at=datetime.utcnow() - timedelta(seconds=60),
        )
    )
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_with_dirty_tree(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    runner = FakeGitRunner()
    runner.statuses[str(tmp_path / "ws")] = " M src/foo.c\n"
    db.add(_stale_lease(scope, tmp_path, item))
    await db.commit()

    assert await GithubWorkspaceService(runner=runner).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_with_unpushed_commits(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    runner = FakeGitRunner()
    runner.statuses[str(tmp_path / "ws")] = ""
    runner.rev_counts[str(tmp_path / "ws")] = "3"
    db.add(_stale_lease(scope, tmp_path, item))
    await db.commit()

    assert await GithubWorkspaceService(runner=runner).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_when_quiescence_cannot_be_determined(tmp_path_factory):
    for failing_command in ['status', 'rev-list']:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            _mock_dead_owner(monkeypatch)
            async with _workspace_database() as db:
                scope, _, item = await _context(db, tmp_path / "repo")
                item.dispatch_status = "escalated"
                runner = FakeGitRunner()
                runner.failures[failing_command] = "fatal: not a git repository"
                db.add(_stale_lease(scope, tmp_path, item))
                await db.commit()

                assert await GithubWorkspaceService(runner=runner).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_checks_unpushed_commits_against_the_scope_base_ref(
    db, tmp_path, dead_owner
):
    scope, _, item = await _context(db, tmp_path / "repo")
    scope.base_ref = "origin/feature/integration"
    item.dispatch_status = "escalated"
    runner = FakeGitRunner()
    db.add(_stale_lease(scope, tmp_path, item))
    await db.commit()

    await GithubWorkspaceService(runner=runner).reclaim_stale(db, scope)

    rev_list = [call for call in runner.calls if len(call) > 2 and call[2] == "rev-list"]
    assert rev_list
    assert "origin/feature/integration..HEAD" in rev_list[0]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_retains_lease_with_recent_owner_contact(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    db.add(
        _stale_lease(
            scope,
            tmp_path,
            item,
            lease_last_owner_contact_at=datetime.utcnow() - timedelta(seconds=60),
        )
    )
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_releases_when_owner_contact_has_aged_out(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    db.add(
        _stale_lease(
            scope,
            tmp_path,
            item,
            lease_last_owner_contact_at=datetime.utcnow() - timedelta(seconds=25000),
        )
    )
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_rechecks_liveness_in_the_release_write(tmp_path, dead_owner):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'reclaim-race.db'}"
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as setup:
        scope, _, item = await _context(setup, tmp_path / "repo")
        item.dispatch_status = "merged"
        workspace = _stale_lease(scope, tmp_path, item)
        setup.add(workspace)
        await setup.commit()
        scope_id = scope.id
        item_id = item.id
        workspace_id = workspace.id

    service = GithubWorkspaceService(runner=FakeGitRunner())

    async def owner_contact_arrives(_scope, _workspace):
        async with maker() as concurrent:
            await concurrent.execute(
                update(GithubWorkspace)
                .where(GithubWorkspace.id == workspace_id)
                .values(lease_last_owner_contact_at=datetime.utcnow())
            )
            await concurrent.commit()
        return True

    service._worktree_is_quiescent = owner_contact_arrives
    async with maker() as reclaim_db:
        scope = await reclaim_db.get(TeamGithubScope, scope_id)
        assert await service.reclaim_stale(reclaim_db, scope) == 0

    async with maker() as verify:
        workspace = await verify.get(GithubWorkspace, workspace_id)
        assert workspace.leased_item_id == item_id
        assert workspace.lease_last_owner_contact_at is not None
    await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reclaim_never_touches_a_leased_primary_workspace(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    db.add(_stale_lease(scope, tmp_path, item, kind="primary"))
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ready_for_review_is_not_reclaimable(db, tmp_path, dead_owner):
    scope, _, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "ready_for_review"
    db.add(_stale_lease(scope, tmp_path, item))
    await db.commit()

    assert await GithubWorkspaceService(runner=FakeGitRunner()).reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_provisions_fresh_worktree(db, tmp_path):
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    _set_identity(runner, repo_path, repo_path / ".git", linked=False)
    workspace_path = tmp_path / "ws"

    workspace = await GithubWorkspaceService(runner=runner).register_workspace(
        db, scope, str(workspace_path), kind="worktree"
    )

    assert workspace.path == str(workspace_path)
    assert [
        "-C", str(repo_path), "worktree", "add", "--detach",
        str(workspace_path), "origin/HEAD",
    ] in runner.calls


@pytest.mark.asyncio
async def test_register_empty_directory_takes_provisioning_path(db, tmp_path):
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    workspace_path = tmp_path / "ws"
    workspace_path.mkdir()
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    _set_identity(runner, repo_path, repo_path / ".git", linked=False)

    await GithubWorkspaceService(runner=runner).register_workspace(
        db, scope, str(workspace_path), kind="worktree"
    )

    assert any(call[2:4] == ["worktree", "add"] for call in runner.calls)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_worktree_outside_direct_sibling_root(tmp_path_factory):
    for relative_candidate in ['../outside', 'nested/ws']:
        tmp_path = tmp_path_factory.mktemp("case")
        async with _workspace_database() as db:
            await _assert_register_rejects_worktree_outside_direct_sibling_root(
                db, tmp_path, relative_candidate,
            )


async def _assert_register_rejects_worktree_outside_direct_sibling_root(
    db, tmp_path, relative_candidate
):
    workspace_root = tmp_path / "pool"
    repo_path = workspace_root / "repo"
    repo_path.mkdir(parents=True)
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    candidate = os.path.realpath(workspace_root / relative_candidate)

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, candidate, kind="worktree"
        )

    assert exc_info.value.block_code == "workspace_path_outside_root"
    assert runner.calls == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_adopts_existing_linked_worktree(db, tmp_path):
    repo_path = tmp_path / "repo"
    workspace_path = tmp_path / "ws"
    repo_path.mkdir()
    workspace_path.mkdir()
    (workspace_path / "tracked").write_text("clean")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    common_dir = repo_path / ".git"
    _set_identity(runner, repo_path, common_dir, linked=False)
    _set_identity(runner, workspace_path, common_dir, linked=True)

    workspace = await GithubWorkspaceService(runner=runner).register_workspace(
        db, scope, str(workspace_path), kind="worktree"
    )

    assert workspace.kind == "worktree"
    assert not any(call[2:4] == ["worktree", "add"] for call in runner.calls)
    assert all("--path-format=absolute" in call for call in runner.calls if "rev-parse" in call)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_invalid_existing_worktree(tmp_path_factory):
    for candidate_kind in ['foreign', 'nested', 'plain']:
        tmp_path = tmp_path_factory.mktemp("case")
        async with _workspace_database() as db:
            await _assert_register_rejects_invalid_existing_worktree(db, tmp_path, candidate_kind)


async def _assert_register_rejects_invalid_existing_worktree(db, tmp_path, candidate_kind):
    repo_path = tmp_path / "repo"
    workspace_path = tmp_path / "ws"
    repo_path.mkdir()
    workspace_path.mkdir()
    (workspace_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    common_dir = repo_path / ".git"
    _set_identity(runner, repo_path, common_dir, linked=False)
    if candidate_kind == "foreign":
        _set_identity(runner, workspace_path, tmp_path / "other" / ".git", linked=True)
    elif candidate_kind == "nested":
        runner.identities[str(workspace_path)] = (
            str(common_dir / "worktrees" / "real"),
            str(common_dir),
            str(tmp_path / "real-root"),
        )

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(workspace_path), kind="worktree"
        )

    assert exc_info.value.block_code == "workspace_not_a_worktree"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_primary_as_worktree(db, tmp_path):
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    _set_identity(runner, repo_path, repo_path / ".git", linked=False)

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(repo_path), kind="worktree"
        )

    assert exc_info.value.block_code == "workspace_is_primary"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_linked_worktree_as_primary(db, tmp_path):
    repo_path = tmp_path / "repo"
    workspace_path = tmp_path / "ws"
    repo_path.mkdir()
    workspace_path.mkdir()
    (workspace_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    common_dir = repo_path / ".git"
    _set_identity(runner, repo_path, common_dir, linked=False)
    _set_identity(runner, workspace_path, common_dir, linked=True)

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(workspace_path), kind="primary"
        )

    assert exc_info.value.block_code == "workspace_not_a_worktree"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_primary_validates_repository_identity(db, tmp_path):
    repo_path = tmp_path / "repo"
    other_path = tmp_path / "other"
    repo_path.mkdir()
    other_path.mkdir()
    (other_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    _set_identity(runner, repo_path, repo_path / ".git", linked=False)
    _set_identity(runner, other_path, other_path / ".git", linked=False)

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(other_path), kind="primary"
        )

    assert exc_info.value.block_code == "workspace_not_a_worktree"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_dirty_adopted_worktree(db, tmp_path):
    repo_path = tmp_path / "repo"
    workspace_path = tmp_path / "ws"
    repo_path.mkdir()
    workspace_path.mkdir()
    (workspace_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    common_dir = repo_path / ".git"
    _set_identity(runner, repo_path, common_dir, linked=False)
    _set_identity(runner, workspace_path, common_dir, linked=True)
    runner.statuses[str(workspace_path)] = "?? untracked.txt\n"

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(workspace_path), kind="worktree"
        )

    assert exc_info.value.block_code == "workspace_dirty"
    assert "untracked.txt" in str(exc_info.value)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_register_rejects_occupied_adopted_worktree(db, tmp_path, monkeypatch):
    repo_path = tmp_path / "repo"
    workspace_path = tmp_path / "ws"
    repo_path.mkdir()
    workspace_path.mkdir()
    (workspace_path / "content").write_text("x")
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    common_dir = repo_path / ".git"
    _set_identity(runner, repo_path, common_dir, linked=False)
    _set_identity(runner, workspace_path, common_dir, linked=True)
    monkeypatch.setattr(
        "app.services.github_workspace_service.discover_agent_sessions",
        lambda: [{"cwd": str(workspace_path / ".." / "ws")}],
    )

    with pytest.raises(GithubWorkspaceError) as exc_info:
        await GithubWorkspaceService(runner=runner).register_workspace(
            db, scope, str(workspace_path), kind="worktree"
        )

    assert exc_info.value.block_code == "workspace_occupied"


@pytest.mark.asyncio
async def test_register_honors_explicit_workspace_flags(db, tmp_path):
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    scope, _, _ = await _context(db, repo_path)
    runner = FakeGitRunner()
    _set_identity(runner, repo_path, repo_path / ".git", linked=False)

    workspace = await GithubWorkspaceService(runner=runner).register_workspace(
        db,
        scope,
        str(tmp_path / "ws"),
        kind="worktree",
        dispatchable=False,
        enabled=False,
    )

    assert workspace.dispatchable is False
    assert workspace.enabled is False


@pytest.mark.asyncio
async def test_reset_uses_safe_commands_and_preserves_ignored_files(db, tmp_path):
    scope, _, _ = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    runner = FakeGitRunner()

    await GithubWorkspaceService(runner=runner).reset_workspace(db, scope, workspace)

    assert ["-C", workspace.path, "switch", "--detach", "--force", "origin/HEAD"] in runner.calls
    assert ["-C", workspace.path, "reset", "--hard", "origin/HEAD"] in runner.calls
    assert ["-C", workspace.path, "clean", "-fd"] in runner.calls
    assert not any("-fdx" in call or "-x" in call for call in runner.calls)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reset_primary_runs_no_git_commands(db, tmp_path):
    scope, _, _ = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=scope.repo_path,
        kind="primary",
    )
    runner = FakeGitRunner()

    await GithubWorkspaceService(runner=runner).reset_workspace(db, scope, workspace)

    assert runner.calls == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_fetch_failure_is_transient_and_releases_lease(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add(workspace)
    await db.commit()
    runner = FakeGitRunner()
    runner.failures["fetch"] = "network down"

    acquired = await GithubWorkspaceService(runner=runner).acquire(db, scope, item)

    assert acquired is None
    assert workspace.enabled is True
    assert workspace.provision_error == "network down"
    assert workspace.leased_item_id is None


@pytest.mark.asyncio
async def test_local_reset_failure_disables_workspace(db, tmp_path):
    scope, _, item = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add(workspace)
    await db.commit()
    runner = FakeGitRunner()
    runner.failures["switch"] = "broken tree"

    acquired = await GithubWorkspaceService(runner=runner).acquire(db, scope, item)

    assert acquired is None
    assert workspace.enabled is False
    assert workspace.provision_error == "broken tree"
    assert workspace.leased_item_id is None


@pytest.mark.asyncio
async def test_successful_reset_clears_provision_error(db, tmp_path):
    scope, _, _ = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        provision_error="old failure",
    )

    await GithubWorkspaceService(runner=FakeGitRunner()).reset_workspace(db, scope, workspace)

    assert workspace.provision_error is None


@pytest.mark.asyncio
async def test_reset_error_reports_transient_classification(db, tmp_path):
    scope, _, _ = await _context(db, tmp_path / "repo")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    runner = FakeGitRunner()
    runner.failures["fetch"] = "offline"

    with pytest.raises(GithubWorkspaceResetError) as exc_info:
        await GithubWorkspaceService(runner=runner).reset_workspace(db, scope, workspace)

    assert exc_info.value.transient is True


def _dedicated_reset(monkeypatch, tmp_path, install="dedicated"):
    """Configure a Dedicated split-user install, or one condition short of it, and record the calls in order."""
    from types import SimpleNamespace

    from app.services import github_workspace_service as service
    from app.services.agent_config_settings import AgentConfigSettings

    monkeypatch.setattr(service.settings, "harness_agent_user", "fixture-agent")
    monkeypatch.setattr(service.settings, "team_workspace_trust_helper_enabled", install != "helper-disabled")
    agent_uid = os.geteuid() + int(install != "single-user")
    monkeypatch.setattr(service.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=agent_uid))
    policy = AgentConfigSettings(
        agent_config_agent_user="other-agent" if install == "other-agent" else "fixture-agent",
        agent_config_work_root=str(tmp_path / "elsewhere" if install == "outside-work-root" else tmp_path))
    if install == "outside-work-root":
        (tmp_path / "elsewhere").mkdir()

    def read_policy(_settings):
        if install == "policy-unreadable":
            raise ValueError("Invalid agent-config policy")
        return policy

    monkeypatch.setattr(type(service.settings), "agent_config", property(read_policy))
    events, runner = [], FakeGitRunner()

    async def git(args):
        events.append(("git", args[2]))
        return await runner(args)

    def helper(folder, repo, identity):
        events.append(("helper", folder, repo, identity))
        return True

    return events, runner, git, helper


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("install", [
    "dedicated", "single-user", "helper-disabled", "other-agent", "outside-work-root", "policy-unreadable"])
async def test_dedicated_reset_restores_group_access_as_the_agent_before_git(db, tmp_path, monkeypatch, install):
    """#2394: agent files only their owner may change are opened to the shared group before the controller resets."""
    scope, _, _ = await _context(db, tmp_path / "repo")
    destination = tmp_path / "dispatch-1"
    destination.mkdir()
    workspace = GithubWorkspace(scope_id=scope.id, path=str(destination))
    events, _, git, helper = _dedicated_reset(monkeypatch, tmp_path, install)

    await GithubWorkspaceService(runner=git, group_access_helper=helper).reset_workspace(db, scope, workspace)

    git_steps = [("git", step) for step in ("fetch", "switch", "reset", "clean")]
    if install != "dedicated":
        # The reset still runs as before, without the helper, when any Dedicated condition is missing or unreadable.
        assert events == git_steps
        return
    identity = destination.lstat()
    assert events == [("helper", str(destination), scope.repo_path, (identity.st_dev, identity.st_ino)), *git_steps]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("reset_fails,cause", [
    (False, "agent_config_refused"), (True, "agent_config_refused"), (True, "agent_config_policy_unreadable")])
async def test_refused_group_access_restore_is_reported_only_with_a_failed_reset(
    db, tmp_path, monkeypatch, reset_fails, cause,
):
    from app.services.agent_config_client import AgentConfigError

    scope, _, _ = await _context(db, tmp_path / "repo")
    destination = tmp_path / "dispatch-1"
    destination.mkdir()
    workspace = GithubWorkspace(scope_id=scope.id, path=str(destination), provision_error="old failure")
    install = "policy-unreadable" if cause == "agent_config_policy_unreadable" else "dedicated"
    _, runner, git, _ = _dedicated_reset(monkeypatch, tmp_path, install)

    def refuse(*_args):
        raise AgentConfigError

    if reset_fails:
        runner.failures["switch"] = "unable to unlink 'node_modules/package/index.js': Permission denied"
        with pytest.raises(GithubWorkspaceResetError):
            await GithubWorkspaceService(runner=git, group_access_helper=refuse).reset_workspace(db, scope, workspace)
        assert workspace.enabled is False
        assert workspace.provision_error == (
            f"group access restore failed ({cause}): "
            "unable to unlink 'node_modules/package/index.js': Permission denied")
        return
    await GithubWorkspaceService(runner=git, group_access_helper=refuse).reset_workspace(db, scope, workspace)
    assert workspace.provision_error is None


@pytest.mark.asyncio
async def test_git_runner_is_noninteractive_and_timed(monkeypatch):
    captured = {}

    class Process:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def create_process(*args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs["env"]
        return Process()

    real_wait_for = __import__("asyncio").wait_for

    async def timed(awaitable, *, timeout):
        captured["timeout"] = timeout
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(
        "app.services.github_workspace_service.asyncio.create_subprocess_exec",
        create_process,
    )
    monkeypatch.setattr(
        "app.services.github_workspace_service.asyncio.wait_for",
        timed,
    )

    result = await GithubWorkspaceService()._run_git(["status"])

    assert result == (0, "ok")
    assert captured["args"] == ("git", "status")
    assert captured["timeout"] == GIT_TIMEOUT_SECONDS
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GIT_ASKPASS"] == ""
    assert captured["env"]["SSH_ASKPASS"] == ""


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_timeout_diagnostic_redacts_the_workspace_lease(monkeypatch):
    class Process:
        returncode = None

        async def communicate(self):
            return b"", b""

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def create_process(*args, **kwargs):
        return Process()

    async def timeout(awaitable, *, timeout):
        awaitable.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(
        "app.services.github_workspace_service.asyncio.create_subprocess_exec",
        create_process,
    )
    monkeypatch.setattr(
        "app.services.github_workspace_service.asyncio.wait_for",
        timeout,
    )

    return_code, diagnostic = await GithubWorkspaceService()._run_git(
        [
            "config",
            "credential.https://github.com.helper",
            "python helper.py --lease lease-secret-value",
        ]
    )

    assert return_code == 124
    assert "lease-secret-value" not in diagnostic
    assert "--lease <redacted>" in diagnostic


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_review_round_stop_retains_lease_until_resolved(db, tmp_path):
    scope, slot, item = await _context(db, tmp_path / "repo")
    item.dispatch_status = "escalated"
    item.escalation_reason = "review_rounds_exhausted"
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(tmp_path / "ws"), leased_item_id=item.id,
        leased_at=datetime.utcnow() - timedelta(days=1), lease_token="review-stop",
    )
    db.add(workspace)
    await db.commit()
    service = GithubWorkspaceService(runner=FakeGitRunner())
    arguments = dict(lease_token=workspace.lease_token, workspace_id=workspace.id,
                     scope_id=scope.id, owner_slot_id=slot.id, expected_leased_at=workspace.leased_at)
    item_id = item.id
    assert await service.reclaim_stale(db, scope) == 0
    assert await service.release_by_owner(db, item_id, **arguments) is False
    await db.refresh(item)
    await db.refresh(workspace)
    assert workspace.leased_item_id == item_id
    item.escalation_reason = "plan_blocked"
    await db.commit()
    assert await service.release_by_owner(db, item_id, **arguments) is True
    await db.refresh(workspace)
    assert workspace.leased_item_id is None
