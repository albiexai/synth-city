"""Supervisor worktrees use the scope's checkout and factory Git identity."""

import subprocess
from types import SimpleNamespace

import pytest

from app.models.database import GithubWorkspace
from app.services.github_workspace_service import (
    GithubWorkspaceConfigError, GithubWorkspaceError, GithubWorkspaceService,
)


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "core.hooksPath=/dev/null", *args],
        stderr=subprocess.PIPE, text=True,
    ).strip()


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for role in ("AUTHOR", "COMMITTER"):
        for field in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{field}", raising=False)
    checkout = tmp_path / "source"
    checkout.mkdir()
    git(checkout, "init", "-b", "release")
    git(checkout, "config", "--local", "user.name", "Clone Author")
    git(checkout, "config", "--local", "user.email", "clone@example.invalid")
    git(checkout, "commit", "--allow-empty", "-m", "Seed")
    git(checkout, "remote", "add", "origin", "https://github.com/acme/widget.git")
    return SimpleNamespace(repo_path=str(checkout), repo_owner="acme", repo_name="widget", base_ref="release")


@pytest.mark.asyncio
async def test_checkout_is_reusable_without_a_dispatch_helper(scope, tmp_path):
    service = GithubWorkspaceService()
    path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    assert path == tmp_path / "supervisors" / "7"
    assert git(path, "branch", "--show-current") == "supervisor/7"
    assert git(path, "rev-parse", "HEAD") == git(scope.repo_path, "rev-parse", "release")
    with pytest.raises(subprocess.CalledProcessError) as raised:
        git(path, "config", "--get-regexp", r"^credential(\..*)?\.helper$")
    assert raised.value.returncode == 1
    (path / "local-note").write_text("Keep local changes")
    assert await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace") == path
    assert (path / "local-note").read_text() == "Keep local changes"


@pytest.mark.parametrize("position", [["-c", "topic"], ["--detach"]], ids=["another-branch", "detached"])
@pytest.mark.asyncio
async def test_checkout_on_another_branch_is_reused_unchanged(scope, position):
    service = GithubWorkspaceService()
    path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    (path / "tracked").write_text("committed")
    git(path, "add", "tracked")
    git(path, "commit", "-m", "Own work")
    git(path, "switch", *position)
    git(path, "commit", "--allow-empty", "-m", "Work on the other branch")
    (path / "tracked").write_text("changed")
    (path / "staged").write_text("staged")
    git(path, "add", "staged")
    (path / "untracked").write_text("untracked")

    def state():
        return (git(path, "rev-parse", "HEAD"), git(path, "branch", "--show-current"), git(path, "status", "--porcelain"),
                git(path, "for-each-ref"), {file.name: file.read_text() for file in path.iterdir() if file.name != ".git"})

    before = state()
    assert before[1] == ("topic" if "topic" in position else "") and before[2].splitlines() == [
        "A  staged", " M tracked", "?? untracked"]
    assert await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace") == path
    assert state() == before


@pytest.mark.parametrize("mismatch", [
    "fetch_remote", "push_remote", "helper", "foreign_repo", "foreign_worktree", "symbolic_checkout",
])
@pytest.mark.asyncio
async def test_checkout_refuses_mismatches(scope, tmp_path, mismatch):
    service = GithubWorkspaceService()
    if mismatch == "foreign_repo":
        path = tmp_path / "supervisors" / "7"
        path.mkdir(parents=True)
        git(path, "init", "-b", "supervisor/7")
        git(path, "remote", "add", "origin", "https://github.com/acme/widget.git")
    elif mismatch == "foreign_worktree":
        other = tmp_path / "other"
        git(tmp_path, "clone", scope.repo_path, str(other))
        git(other, "remote", "set-url", "origin", "https://github.com/acme/widget.git")
        git(other, "worktree", "add", "-b", "supervisor/7", str(tmp_path / "supervisors" / "7"))
    else:
        path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
        if mismatch == "fetch_remote":
            git(path, "remote", "set-url", "origin", "https://github.com/acme/other.git")
        if mismatch == "push_remote":
            git(path, "remote", "set-url", "--push", "origin", "https://github.com/acme/other.git")
        if mismatch == "symbolic_checkout":
            git(scope.repo_path, "worktree", "move", str(path), str(tmp_path / "moved"))
            path.symlink_to(tmp_path / "moved", target_is_directory=True)
        if mismatch == "helper":
            git(path, "config", "extensions.worktreeConfig", "true")
            git(path, "config", "--worktree", "credential.https://github.com.helper", "!git_credential_helper.py")
    with pytest.raises(GithubWorkspaceError) as raised:
        await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    assert raised.value.block_code == "supervisor_checkout_mismatch"


@pytest.mark.asyncio
async def test_checkout_refuses_a_symbolic_workspace_root(scope, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "supervisors").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(GithubWorkspaceError) as raised:
        await GithubWorkspaceService().prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    assert raised.value.block_code == "supervisor_checkout_mismatch"
    assert list(elsewhere.iterdir()) == []


async def _commit_as_supervisor(service, scope):
    path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    git(path, "commit", "--allow-empty", "-m", "Supervisor fixture")
    name = "Synth City Supervisor Ada Lovelace"
    email = "ada-lovelace+actor7@synth-city.local"
    assert git(path, "log", "-1", "--format=%an|%ae|%cn|%ce") == f"{name}|{email}|{name}|{email}", (
        "The worktree commit must use the managed author and committer identity"
    )
    return path


@pytest.mark.asyncio
async def test_checkout_commit_and_managed_config_removal(scope):
    service = GithubWorkspaceService()
    path = await _commit_as_supervisor(service, scope)
    assert git(scope.repo_path, "config", "--local", "user.name") == "Clone Author"
    assert git(scope.repo_path, "config", "--local", "user.email") == "clone@example.invalid"
    await service.remove_managed_worktree_config(GithubWorkspace(path=str(path), kind="worktree"))
    assert git(path, "config", "user.name") == "Clone Author"
    assert git(path, "config", "user.email") == "clone@example.invalid"


@pytest.mark.asyncio
async def test_failed_identity_update_restores_both_worktree_values(scope):
    service = GithubWorkspaceService()
    path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Ada Lovelace")
    run_git = service._runner

    async def fail_email_write(args):
        if args[4:6] == ["--replace-all", "user.email"]:
            return 1, "fixture write failure"
        return await run_git(args)

    service._runner = fail_email_write
    with pytest.raises(GithubWorkspaceConfigError, match="fixture write failure"):
        await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Changed Author")
    assert git(path, "config", "--worktree", "user.name") == "Synth City Supervisor Ada Lovelace"
    assert git(path, "config", "--worktree", "user.email") == "ada-lovelace+actor7@synth-city.local"


@pytest.mark.removal_probe
@pytest.mark.asyncio
async def test_commit_detects_missing_supervisor_identity(scope, monkeypatch):
    async def omit_identity(*args):
        return None

    service = GithubWorkspaceService()
    monkeypatch.setattr(service, "_configure_supervisor_identity", omit_identity)
    with pytest.raises(AssertionError, match="worktree commit must use the managed author"):
        await _commit_as_supervisor(service, scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["branch", "worktree", "origin", "origin spelling", "existing head", "existing removed", "base ref"])
async def test_setup_checkout_obeys_approved_worktree_and_commit(scope, tmp_path, monkeypatch, change):
    from app.services.factory_setup import preflight, supervisor as setup

    monkeypatch.setattr(preflight, "factory_home", lambda: tmp_path)
    service = GithubWorkspaceService()
    commit = git(scope.repo_path, "rev-parse", "HEAD")
    if change in ("existing head", "existing removed"):
        path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Fixture")
    expected = await setup.observe_worktree(scope.repo_path, scope.repo_owner, scope.repo_name, 7)
    if change == "branch":
        git(scope.repo_path, "branch", "supervisor/7")
    elif change == "worktree":
        await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Fixture")
    elif change == "origin":
        git(scope.repo_path, "remote", "set-url", "origin", "https://github.com/acme/other.git")
    elif change == "origin spelling":
        git(scope.repo_path, "remote", "set-url", "origin", "https://github.com/acme/widget.git ")
    elif change == "existing head":
        git(path, "commit", "--allow-empty", "-m", "New work")
    elif change == "existing removed":
        git(scope.repo_path, "worktree", "remove", str(path))
    else:
        git(scope.repo_path, "commit", "--allow-empty", "-m", "Base moved")
    if change == "base ref":
        path = await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Fixture",
                                                         setup_expected=expected, setup_base_commit=commit)
        assert git(path, "rev-parse", "HEAD") == commit
    else:
        with pytest.raises((GithubWorkspaceError, setup.SetupSupervisorError)):
            await service.prepare_supervisor_checkout(scope, 7, actor_display_name="Fixture",
                                                      setup_expected=expected, setup_base_commit=commit)
