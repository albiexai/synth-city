"""Supervisor worktrees use the scope's checkout and factory Git identity."""

import subprocess
from types import SimpleNamespace

import pytest

from app.services.github_workspace_service import GithubWorkspaceError, GithubWorkspaceService


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Supervisor Test", "-c", "user.email=test@example.invalid",
         "-c", "core.hooksPath=/dev/null", *args],
        stderr=subprocess.PIPE, text=True,
    ).strip()


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "source"
    checkout.mkdir()
    git(checkout, "init", "-b", "release")
    git(checkout, "commit", "--allow-empty", "-m", "Seed")
    git(checkout, "remote", "add", "origin", "https://github.com/acme/widget.git")
    return SimpleNamespace(repo_path=str(checkout), repo_owner="acme", repo_name="widget", base_ref="release")


@pytest.mark.asyncio
async def test_checkout_is_reusable_without_a_dispatch_helper(scope, tmp_path):
    service = GithubWorkspaceService()
    path = await service.prepare_supervisor_checkout(scope, 7)
    assert path == tmp_path / "supervisors" / "7"
    assert git(path, "branch", "--show-current") == "supervisor/7"
    assert git(path, "rev-parse", "HEAD") == git(scope.repo_path, "rev-parse", "release")
    with pytest.raises(subprocess.CalledProcessError) as raised:
        git(path, "config", "--get-regexp", r"^credential(\..*)?\.helper$")
    assert raised.value.returncode == 1
    (path / "local-note").write_text("Keep local changes")
    assert await service.prepare_supervisor_checkout(scope, 7) == path
    assert (path / "local-note").read_text() == "Keep local changes"


@pytest.mark.parametrize("mismatch", ["fetch_remote", "push_remote", "branch", "helper", "foreign_repo"])
@pytest.mark.asyncio
async def test_checkout_refuses_mismatches(scope, tmp_path, mismatch):
    service = GithubWorkspaceService()
    if mismatch == "foreign_repo":
        path = tmp_path / "supervisors" / "7"
        path.mkdir(parents=True)
        git(path, "init", "-b", "supervisor/7")
        git(path, "remote", "add", "origin", "https://github.com/acme/widget.git")
    else:
        path = await service.prepare_supervisor_checkout(scope, 7)
        if mismatch == "fetch_remote":
            git(path, "remote", "set-url", "origin", "https://github.com/acme/other.git")
        if mismatch == "push_remote":
            git(path, "remote", "set-url", "--push", "origin", "https://github.com/acme/other.git")
        if mismatch == "branch":
            git(path, "switch", "-c", "wrong-branch")
        if mismatch == "helper":
            git(path, "config", "extensions.worktreeConfig", "true")
            git(path, "config", "--worktree", "credential.https://github.com.helper", "!git_credential_helper.py")
    with pytest.raises(GithubWorkspaceError) as raised:
        await service.prepare_supervisor_checkout(scope, 7)
    assert raised.value.block_code == "supervisor_checkout_mismatch"


@pytest.mark.asyncio
async def test_checkout_refuses_a_symbolic_workspace_root(scope, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "supervisors").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(GithubWorkspaceError) as raised:
        await GithubWorkspaceService().prepare_supervisor_checkout(scope, 7)
    assert raised.value.block_code == "supervisor_checkout_mismatch"
    assert list(elsewhere.iterdir()) == []
