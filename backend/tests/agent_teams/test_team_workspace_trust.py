"""Trust changes use synthetic native homes and repository metadata."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomlkit


def trust_fixture(monkeypatch, tmp_path):
    from app.services import team_workspace_trust as trust
    home = tmp_path / "native-home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(trust, "native_user", lambda: trust.NativeUser(home, os.getuid(), {}))
    return trust, home, repo


@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
@pytest.mark.invariant
def test_trust_preserves_other_entries_and_is_idempotent(monkeypatch, tmp_path, provider):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    if provider == "claude-code":
        path = home / ".claude.json"
        original = {"otherSetting": "preserved", "projects": {
            "/other/repo": {"hasTrustDialogAccepted": False, "allowedTools": ["Read"]},
            str(repo): {"allowedTools": ["Edit"]}}}
        path.write_text(json.dumps(original))
    else:
        path = home / ".codex" / "config.toml"
        path.parent.mkdir()
        path.write_text('# Keep this comment\nmodel = "example"\n[projects."/other/repo"]\ntrust_level = "untrusted"\n')
    path.chmod(0o640)
    assert trust.prepare_workspace_trust(provider, str(repo)) is True
    if provider == "claude-code":
        saved = json.loads(path.read_text())
        assert saved["otherSetting"] == original["otherSetting"]
        assert saved["projects"]["/other/repo"] == original["projects"]["/other/repo"]
        assert saved["projects"][str(repo)] == {"allowedTools": ["Edit"], "hasTrustDialogAccepted": True}
    else:
        saved = tomlkit.parse(path.read_text())
        assert saved["model"] == "example"
        assert saved["projects"]["/other/repo"]["trust_level"] == "untrusted"
        assert saved["projects"][str(repo)]["trust_level"] == "trusted"
        assert "# Keep this comment" in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o640
    before = path.read_bytes()
    assert trust.prepare_workspace_trust(provider, str(repo)) is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("provider,approved_target", [("claude-code", False), ("claude-code", True), ("codex-cli", True)])
def test_trust_uses_primary_checkout(monkeypatch, tmp_path, provider, approved_target):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    primary = tmp_path / "primary"
    primary.mkdir()
    def git(args, **kwargs):
        assert args[:3] == ["git", "-C", str(repo)]
        return SimpleNamespace(returncode=0, stdout=f"worktree {primary}\0HEAD abc\0branch refs/heads/main\0\0worktree {repo}\0HEAD abc\0\0", stderr="")
    monkeypatch.setattr(trust.subprocess, "run", git)
    config = home / (".claude.json" if provider == "claude-code" else ".codex/config.toml")
    if approved_target:
        with pytest.raises(ValueError, match="Workspace trust"):
            trust.prepare_workspace_trust(provider, str(repo), expected_workspace=str(repo))
        assert not config.exists()
        assert trust.prepare_workspace_trust(provider, str(repo), expected_workspace=str(primary)) is True
    else:
        assert trust.prepare_workspace_trust(provider, str(repo)) is True
    if provider == "claude-code":
        assert json.loads(config.read_text())["projects"] == {str(primary): {"hasTrustDialogAccepted": True}}
    else:
        assert tomlkit.parse(config.read_text())["projects"] == {str(primary): {"trust_level": "trusted"}}


@pytest.mark.parametrize("provider,relative_path,variants", [
    pytest.param("claude-code", ".claude.json", ("{", ""), id="claude-json"),
    pytest.param("codex-cli", ".codex/config.toml", ("[broken",), id="codex-toml"),
])
@pytest.mark.invariant
def test_invalid_trust_file_is_not_replaced(monkeypatch, tmp_path_factory, provider, relative_path, variants):
    for contents in variants:
        with monkeypatch.context() as patch:
            trust, home, repo = trust_fixture(patch, tmp_path_factory.mktemp("invalid-trust"))
            path = home / relative_path
            path.parent.mkdir(exist_ok=True)
            original = contents.encode("utf-8")
            path.write_bytes(original)
            with pytest.raises(ValueError, match="Workspace trust"):
                trust.prepare_workspace_trust(provider, str(repo))
            assert path.read_bytes() == original


@pytest.mark.invariant
def test_atomic_trust_failure_preserves_original(monkeypatch, tmp_path):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    path = home / ".claude.json"
    path.write_text('{"projects": {}}')
    def refuse(*args):
        raise PermissionError("fixture")
    monkeypatch.setattr(trust.os, "replace", refuse)
    with pytest.raises(ValueError, match="Workspace trust"):
        trust.prepare_workspace_trust("claude-code", str(repo))
    assert path.read_text() == '{"projects": {}}'
    assert list(home.iterdir()) == [path]


@pytest.mark.invariant
@pytest.mark.parametrize("command", [("tmux",), ("tmux", "-L", "fixture-supervisor")])
def test_native_user_uses_tmux_owner_and_environment(monkeypatch, tmp_path, command):
    from app.services import team_workspace_trust as trust
    proc = tmp_path / "proc"
    (proc / "123").mkdir(parents=True)
    monkeypatch.setattr(trust, "_PROC", proc)
    home = tmp_path / "native"
    home.mkdir()
    def tmux(args, **kwargs):
        assert tuple(args[:len(command)]) == command
        if args[len(command)] == "display-message":
            return SimpleNamespace(returncode=0, stdout="123\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=f"HOME={home}\nCODEX_HOME={home}/codex\n", stderr="")
    monkeypatch.setattr(trust.subprocess, "run", tmux)
    native = trust.native_user(command)
    assert native.home == home
    assert native.uid == (proc / "123").stat().st_uid
    assert native.environment["CODEX_HOME"] == str(home / "codex")


@pytest.mark.invariant
def test_trust_refuses_symlink_configuration(monkeypatch, tmp_path_factory):
    for provider, relative_path, original in (
        ("claude-code", ".claude.json", "{}"),
        ("codex-cli", ".codex/config.toml", ""),
        ("antigravity-cli", ".gemini/antigravity-cli/settings.json", "{}"),
    ):
        with monkeypatch.context() as patch:
            root = tmp_path_factory.mktemp("symlink-trust")
            trust, home, repo = trust_fixture(patch, root)
            outside = root / "outside"
            outside.write_text(original)
            path = home / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(outside)
            with pytest.raises(ValueError, match="Workspace trust"):
                trust.prepare_workspace_trust(provider, str(repo))
            assert path.is_symlink()
            assert path.readlink() == outside
            assert outside.read_text() == original


@pytest.mark.invariant
def test_trust_failure_does_not_expose_configuration(monkeypatch, tmp_path):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text('fixture_private_value = "secret"\n[broken')
    with pytest.raises(ValueError) as error:
        trust.prepare_workspace_trust("codex-cli", str(repo))
    assert "secret" not in str(error.value)
    assert str(home) not in str(error.value)


@pytest.mark.invariant
def test_new_native_config_directory_keeps_native_owner(monkeypatch, tmp_path):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    native_uid = os.getuid() + 1
    monkeypatch.setattr(trust, "native_user", lambda: trust.NativeUser(home, native_uid, {}))
    changed = []
    monkeypatch.setattr(trust.os, "chown", lambda path, uid, gid: changed.append((Path(path), uid)))
    monkeypatch.setattr(trust.os, "fchown", lambda *args: None)
    assert trust.prepare_workspace_trust("codex-cli", str(repo)) is True
    assert (home / ".codex", native_uid) in changed


@pytest.mark.invariant
def test_claude_primary_checkout_keeps_special_path_characters(monkeypatch, tmp_path):
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    primary = tmp_path / "primary with spaces é"
    primary.mkdir()
    def git(args, **kwargs):
        assert args[-1] == "-z"
        return SimpleNamespace(returncode=0, stdout=f"worktree {primary}\0HEAD abc\0\0worktree {repo}\0HEAD abc\0\0", stderr="")
    monkeypatch.setattr(trust.subprocess, "run", git)
    assert trust.prepare_workspace_trust("claude-code", str(repo)) is True
    assert list(json.loads((home / ".claude.json").read_text())["projects"]) == [str(primary)]


def antigravity_settings(home):
    return home / ".gemini" / "antigravity-cli" / "settings.json"


@pytest.mark.invariant
def test_antigravity_trust_registers_the_workspace_and_keeps_other_settings(monkeypatch, tmp_path):
    # Observed on agy 1.5.9 (#952): `trustedWorkspaces` in this file registers the workspace
    # (hook payloads gain workspacePaths and cwd). Suppressing a trust prompt was not observed.
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    settings = antigravity_settings(home)
    settings.parent.mkdir(parents=True)
    original = {"modelProvider": "gemini", "colorScheme": "dark", "trustedWorkspaces": ["/other/repo"]}
    settings.write_text(json.dumps(original))
    settings.chmod(0o640)
    assert trust.prepare_workspace_trust("antigravity-cli", str(repo)) is True
    saved = json.loads(settings.read_text())
    assert saved == {**original, "trustedWorkspaces": ["/other/repo", str(repo)]}
    assert settings.stat().st_mode & 0o777 == 0o640
    before = settings.read_bytes()
    assert trust.prepare_workspace_trust("antigravity-cli", str(repo)) is False
    assert settings.read_bytes() == before


@pytest.mark.invariant
def test_antigravity_trust_creates_only_the_trust_entry(monkeypatch, tmp_path):
    # Onboarding, terms and data-use choices belong to the user; nothing else is preset.
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    assert trust.prepare_workspace_trust("antigravity-cli", str(repo)) is True
    assert json.loads(antigravity_settings(home).read_text()) == {"trustedWorkspaces": [str(repo)]}
    assert sorted(path.relative_to(home).as_posix() for path in home.rglob("*")) == [
        ".gemini", ".gemini/antigravity-cli", ".gemini/antigravity-cli/settings.json"]


@pytest.mark.invariant
def test_antigravity_trust_uses_the_workspace_itself(monkeypatch, tmp_path):
    # Only a plain workspace directory was observed, so no primary checkout is looked up.
    trust, home, repo = trust_fixture(monkeypatch, tmp_path)
    def no_git(*args, **kwargs):
        raise AssertionError("git is not consulted for Antigravity trust")
    monkeypatch.setattr(trust.subprocess, "run", no_git)
    assert trust.prepare_workspace_trust("antigravity-cli", str(repo)) is True
    assert json.loads(antigravity_settings(home).read_text())["trustedWorkspaces"] == [str(repo.resolve())]


@pytest.mark.invariant
@pytest.mark.parametrize("variants", [
    pytest.param(("{", ""), id="json-decode"),
    pytest.param(("[]",), id="root-not-an-object"),
    pytest.param(('{"trustedWorkspaces": "/w"}', '{"trustedWorkspaces": null}'), id="workspaces-not-a-list"),
    pytest.param(('{"trustedWorkspaces": [1]}',), id="workspace-not-a-string"),
])
def test_invalid_antigravity_settings_are_not_replaced(monkeypatch, tmp_path_factory, variants):
    for contents in variants:
        with monkeypatch.context() as patch:
            trust, home, repo = trust_fixture(patch, tmp_path_factory.mktemp("invalid-antigravity"))
            settings = antigravity_settings(home)
            settings.parent.mkdir(parents=True)
            settings.write_text(contents)
            with pytest.raises(ValueError, match="Workspace trust"):
                trust.prepare_workspace_trust("antigravity-cli", str(repo))
            assert settings.read_text() == contents
