import json
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.models.schemas import DependencyInstallRequest, RestoreOptions
from app.services import backup_service


@pytest.fixture
def restore_workspace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(backup_service, "get_claude_user_skills_dir", lambda: home / ".claude" / "skills")
    monkeypatch.setattr(backup_service, "_get_claude_code_version", lambda: None)
    instance_id = uuid4()
    read_identity = AsyncMock(return_value=instance_id)
    monkeypatch.setattr(backup_service, "read_factory_instance_id", read_identity)
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(backup_service.subprocess, "run", run)
    db = Mock(commit=AsyncMock(), refresh=AsyncMock())
    return home, backup_service.BackupService(db), run, read_identity


def register_backup(service, archive, members, contents=None):
    manifest = {"created_at": "2026-12-01T00:00:00", "platform": "linux", "scope": "user", "contents": contents or {}}
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for path, data in members.items():
            zf.writestr(path, data if isinstance(data, str) else json.dumps(data))
    service.get_backup = AsyncMock(return_value=SimpleNamespace(scope="user", file_path=str(archive)))


@pytest.mark.asyncio
async def test_foreign_backup_requires_separate_confirmations_for_the_reviewed_bytes(restore_workspace, monkeypatch):
    home, service, run, read_identity = restore_workspace
    instance_id = read_identity.return_value
    skills = home / ".claude" / "skills"
    skill = skills / "example-skill"
    skill.mkdir(parents=True)
    package = skill / "package.json"
    package.write_text('{"name": "example-skill"}')
    requirements = skill / "requirements.txt"
    requirements.write_text("# fixture\n")
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "fixture hook"}]}]}}))
    mcp = home / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"example": {"command": "fixture-mcp", "args": ["example"]}}}))
    notes = home / "CLAUDE.md"
    notes.write_text("fixture notes")
    monkeypatch.setattr(service, "_get_user_config_paths", lambda: [settings, mcp, notes, package, requirements])
    backup, _ = await service.create_backup("fixture", "user")
    service.get_backup = AsyncMock(return_value=backup)
    options = RestoreOptions(install_dependencies=True)

    assert (await service.restore_backup(1, options=options)).success
    assert [call.args[0] for call in run.call_args_list] == [
        ["npm", "install"], ["pip", "install", "-r", "requirements.txt"],
    ]
    assert all(call.kwargs["cwd"] == str(skill) for call in run.call_args_list)
    run.reset_mock()

    local_archive = Path(backup.file_path)
    archive = local_archive.with_name("copied.zip")
    shutil.copyfile(local_archive, archive)
    backup.file_path = str(archive)
    read_identity.return_value = uuid4()
    for path in (settings, mcp, notes):
        path.unlink()

    preview = await service.restore_backup(1, options=RestoreOptions(dry_run=True))
    assert preview.success and preview.files_restored == 5
    auto_install = await service.restore_backup(1, options=options)
    assert not auto_install.success
    first_restore = await service.restore_backup(1)
    assert not first_restore.success
    confirmation = first_restore.confirmation_required
    assert [(action.kind, action.command) for action in confirmation.actions] == [
        ("hook", "fixture hook"),
        ("mcp", "fixture-mcp example"),
    ]
    assert not any(path.exists() for path in (settings, mcp, notes))
    run.assert_not_called()

    with zipfile.ZipFile(archive, "a") as zf:
        zf.comment = b"changed fixture"
    restore_request = RestoreOptions(confirmation_token=confirmation.token)
    stale = await service.restore_backup(1, options=restore_request)
    assert stale.confirmation_required.token != confirmation.token
    assert not notes.exists()
    restore_request.confirmation_token = stale.confirmation_required.token
    assert (await service.restore_backup(1, options=restore_request)).success
    assert settings.exists() and mcp.exists() and notes.read_text() == "fixture notes"
    run.assert_not_called()

    request = DependencyInstallRequest(install_pip=False, install_plugins=False, skill_names=["example-skill"])
    first_install = await service.install_dependencies(1, request)
    assert not first_install.success
    confirmation = first_install.confirmation_required
    assert [(action.kind, action.name) for action in confirmation.actions] == [("npm", "example-skill")]
    run.assert_not_called()

    package.write_text('{"name": "example-skill", "version": "2.0.0"}')
    request.confirmation_token = confirmation.token
    changed_package = await service.install_dependencies(1, request)
    assert changed_package.confirmation_required.token != confirmation.token
    assert [action.kind for action in changed_package.confirmation_required.actions] == ["npm"]
    request.confirmation_token = changed_package.confirmation_required.token
    request.install_pip = True
    stale = await service.install_dependencies(1, request)
    assert stale.confirmation_required.token != changed_package.confirmation_required.token
    assert [action.kind for action in stale.confirmation_required.actions] == ["npm", "pip"]
    run.assert_not_called()
    request.confirmation_token = stale.confirmation_required.token
    assert (await service.install_dependencies(1, request)).success
    assert [call.args[0] for call in run.call_args_list] == [
        ["npm", "install"], ["pip", "install", "-r", "requirements.txt"],
    ]

    run.reset_mock()
    read_identity.return_value = instance_id
    shutil.copyfile(archive, local_archive)
    backup.file_path = str(local_archive)
    modified = await service.install_dependencies(1, DependencyInstallRequest())
    assert not modified.success and modified.confirmation_required
    run.assert_not_called()


@pytest.mark.parametrize("changed_input", ["package.json", "support/setup.txt", "support/added.txt"])
@pytest.mark.asyncio
async def test_install_reviews_changed_skill_files_with_a_verified_archive(restore_workspace, changed_input):
    home, service, run, _ = restore_workspace
    skill = home / ".claude/skills/example-skill"
    skill.mkdir(parents=True)
    package = skill / "package.json"
    package.write_text('{"name": "example-skill", "version": "1.0.0"}')
    (skill / "requirements.txt").write_text("# fixture\n")
    (skill / "support").mkdir()
    (skill / "support/setup.txt").write_text("fixture before backup")
    backup, _ = await service.create_backup("fixture", "user")
    service.get_backup = AsyncMock(return_value=backup)
    updated = skill / changed_input
    content = '{"name": "example-skill", "version": "2.0.0"}' if updated == package else "changed fixture"
    updated.write_text(content)

    request = DependencyInstallRequest(install_pip=False)
    preview = await service.install_dependencies(1, request)
    assert not preview.success
    assert [(action.kind, action.name) for action in preview.confirmation_required.actions] == [
        ("npm", "example-skill"),
    ]
    run.assert_not_called()

    request.confirmation_token = preview.confirmation_required.token
    if updated != package:
        updated.write_text("changed again after review")
        stale = await service.install_dependencies(1, request)
        assert not stale.success and stale.confirmation_required
        assert stale.confirmation_required.token != request.confirmation_token
        run.assert_not_called()
        request.confirmation_token = stale.confirmation_required.token
    result = await service.install_dependencies(1, request)
    assert result.success
    assert [call.args[0] for call in run.call_args_list] == [["npm", "install"]]


@pytest.mark.asyncio
async def test_install_rechecks_skill_files_before_each_launch(restore_workspace, tmp_path):
    home, service, run, _ = restore_workspace
    skill = home / ".claude/skills/example-skill"
    skill.mkdir(parents=True)
    (skill / "package.json").write_text("{}")
    (skill / "requirements.txt").write_text("# fixture\n")
    helper = skill / "setup.txt"
    helper.write_text("fixture")
    register_backup(service, tmp_path / "copied.zip", {}, {"skills": [{"name": "example-skill", "path": str(skill)}]})
    request = DependencyInstallRequest()
    preview = await service.install_dependencies(1, request)
    request.confirmation_token = preview.confirmation_required.token

    def install(*args, **kwargs):
        helper.write_text("changed fixture")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    run.side_effect = install
    result = await service.install_dependencies(1, request)
    assert not result.success and "changed" in result.logs
    assert [call.args[0] for call in run.call_args_list] == [["npm", "install"]]


@pytest.mark.asyncio
async def test_install_refuses_unreviewable_linked_skill_inputs(restore_workspace, tmp_path):
    home, service, run, _ = restore_workspace
    skill = home / ".claude/skills/example-skill"
    skill.mkdir(parents=True)
    (skill / "package.json").write_text("{}")
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    (skill / "linked.txt").symlink_to(outside)
    register_backup(service, tmp_path / "copied.zip", {}, {"skills": [{"name": "example-skill", "path": str(skill)}]})

    result = await service.install_dependencies(1, DependencyInstallRequest())
    assert not result.success and not result.confirmation_required
    assert "could not be reviewed" in result.failed[0].message
    run.assert_not_called()


@pytest.mark.asyncio
async def test_foreign_plugin_install_is_listed_before_launch(restore_workspace, tmp_path):
    _, service, run, _ = restore_workspace
    register_backup(service, tmp_path / "copied.zip", {}, {
        "plugins": [{"name": "example", "install_command": "claude plugin install example"}],
    })
    request = DependencyInstallRequest(install_npm=False, install_pip=False)
    preview = await service.install_dependencies(1, request)
    assert [(action.kind, action.name) for action in preview.confirmation_required.actions] == [
        ("plugin", "example"),
    ]
    run.assert_not_called()
    request.confirmation_token = preview.confirmation_required.token
    assert (await service.install_dependencies(1, request)).success
    assert [call.args[0] for call in run.call_args_list] == [["claude", "plugin", "install", "example"]]


HOOKS = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "fixture hook"}]}]}}
SERVERS = {"example": {"command": "fixture-mcp"}}


@pytest.mark.parametrize(("path", "data", "command"), [
    (".claude.json", {"mcpServers": SERVERS}, "fixture-mcp"),
    (".claude.json", {"projects": {"example": {"mcpServers": SERVERS}}}, "fixture-mcp"),
    (".mcp.json", SERVERS, "fixture-mcp"),
    (".claude/settings.local.json", HOOKS, "fixture hook"),
    (".claude/plugins/example/hooks/hooks.json", HOOKS, "fixture hook"),
    (".claude/plugins/example/.mcp.json", {"mcpServers": SERVERS}, "fixture-mcp"),
    (".claude/plugins/example/.claude-plugin/plugin.json", {"mcpServers": SERVERS}, "fixture-mcp"),
    (".claude/alias.json", HOOKS, "fixture hook"),
])
@pytest.mark.asyncio
async def test_foreign_command_sources_are_reviewed_before_writes(restore_workspace, tmp_path, path, data, command):
    home, service, run, _ = restore_workspace
    if path == ".claude/alias.json":
        (home / ".claude").mkdir()
        (home / ".claude/alias.json").symlink_to("settings.json")
    register_backup(service, tmp_path / "copied.zip", {"CLAUDE.md": "fixture", path: data})

    preview = await service.restore_backup(1)
    assert not preview.success
    [action] = preview.confirmation_required.actions
    assert action.command == command
    if path == ".claude/alias.json":
        assert action.name == ".claude/settings.json"
    assert not (home / "CLAUDE.md").exists()
    assert not (home / path).exists()
    run.assert_not_called()


@pytest.mark.asyncio
async def test_plugin_references_use_reviewed_archive_members(restore_workspace, tmp_path):
    home, service, run, _ = restore_workspace
    plugin = ".claude/plugins/example"
    manifest_path = f"{plugin}/.claude-plugin/plugin.json"
    hooks_path = f"{plugin}/config/extra.json"
    mcp_path = f"{plugin}/config/servers.json"
    register_backup(service, tmp_path / "copied.zip", {
        manifest_path: {"hooks": ["./config/extra.json"], "mcpServers": "./config/servers.json"},
        hooks_path: HOOKS,
        mcp_path: SERVERS,
    })
    incomplete = await service.restore_backup(1, options=RestoreOptions(selective_restore=[manifest_path, hooks_path]))
    assert not incomplete.success and not incomplete.confirmation_required
    assert "could not be reviewed" in incomplete.message
    assert not (home / plugin).exists()

    preview = await service.restore_backup(1)
    assert not preview.success
    assert [(action.kind, action.command) for action in preview.confirmation_required.actions] == [
        ("hook", "fixture hook"), ("mcp", "fixture-mcp"),
    ]
    assert not (home / plugin).exists()
    assert (await service.restore_backup(1, options=RestoreOptions(
        confirmation_token=preview.confirmation_required.token,
    ))).success
    assert json.loads((home / hooks_path).read_text()) == HOOKS
    assert json.loads((home / mcp_path).read_text()) == SERVERS
    run.assert_not_called()


@pytest.mark.parametrize(("manifest_name", "replace_manifest"), [
    (".claude-plugin/plugin.json", False),
    ("plugin.json", False),
    (".claude-plugin/plugin.json", True),
])
@pytest.mark.asyncio
async def test_restore_reviews_files_referenced_by_an_installed_plugin(
    restore_workspace, tmp_path, manifest_name, replace_manifest,
):
    home, service, run, _ = restore_workspace
    plugin = ".claude/plugins/cache/market/example/1.0.0"
    manifest_path = home / plugin / manifest_name
    manifest_path.parent.mkdir(parents=True)
    manifest = {"hooks": "./config/extra.json", "mcpServers": "./config/servers.json"}
    manifest_path.write_text(json.dumps(manifest))
    hooks_path = f"{plugin}/config/extra.json"
    mcp_path = f"{plugin}/config/servers.json"
    members = {hooks_path: HOOKS, mcp_path: SERVERS}
    replacement = {"description": "archive fixture"}
    if replace_manifest:
        members[f"{plugin}/{manifest_name}"] = replacement
    register_backup(service, tmp_path / "copied.zip", members)

    preview = await service.restore_backup(1)
    assert not preview.success
    assert [(action.kind, action.command) for action in preview.confirmation_required.actions] == [
        ("hook", "fixture hook"), ("mcp", "fixture-mcp"),
    ]
    assert not (home / hooks_path).exists() and not (home / mcp_path).exists()

    manifest["description"] = "changed after review"
    manifest_path.write_text(json.dumps(manifest))
    options = RestoreOptions(confirmation_token=preview.confirmation_required.token)
    stale = await service.restore_backup(1, options=options)
    assert not stale.success and stale.confirmation_required.token != options.confirmation_token
    assert not (home / hooks_path).exists() and not (home / mcp_path).exists()

    options.confirmation_token = stale.confirmation_required.token
    assert (await service.restore_backup(1, options=options)).success
    assert json.loads((home / hooks_path).read_text()) == HOOKS
    assert json.loads((home / mcp_path).read_text()) == SERVERS
    assert json.loads(manifest_path.read_text()) == (replacement if replace_manifest else manifest)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_restore_refuses_unreviewable_installed_plugin_reference(restore_workspace, tmp_path):
    home, service, run, _ = restore_workspace
    plugin = ".claude/plugins/example"
    manifest = home / plugin / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"hooks": "./config/extra.json"}))
    hooks_path = f"{plugin}/config/extra.json"
    register_backup(service, tmp_path / "copied.zip", {"CLAUDE.md": "fixture", hooks_path: "[]"})

    refused = await service.restore_backup(1)
    assert not refused.success and "could not be reviewed" in refused.message
    assert not (home / "CLAUDE.md").exists() and not (home / hooks_path).exists()
    run.assert_not_called()


@pytest.mark.parametrize("configuration", ['{"fixture": 1, "fixture": 2}', "[]", "{"])
@pytest.mark.asyncio
async def test_restore_refuses_unreviewable_configuration_before_writes(restore_workspace, tmp_path, configuration):
    home, service, run, _ = restore_workspace
    register_backup(service, tmp_path / "copied.zip", {
        "CLAUDE.md": "fixture",
        ".claude/settings.json": configuration,
    })
    refused = await service.restore_backup(1)
    assert not refused.success and "could not be reviewed" in refused.message
    assert not (home / "CLAUDE.md").exists()
    run.assert_not_called()


@pytest.mark.parametrize("operation", ["restore", "install"])
@pytest.mark.asyncio
async def test_backup_archive_change_during_review_refuses(restore_workspace, tmp_path, monkeypatch, operation):
    home, service, run, _ = restore_workspace
    register_backup(service, tmp_path / "copied.zip", {"CLAUDE.md": "fixture"})
    snapshot = Mock(side_effect=[(1, 1, 1), (2, 1, 1)])
    monkeypatch.setattr(backup_service, "_archive_snapshot", snapshot)
    if operation == "restore":
        result = await service.restore_backup(1)
    else:
        result = await service.install_dependencies(1, DependencyInstallRequest())
    assert not result.success and "archive changed" in result.message
    assert not (home / "CLAUDE.md").exists()
    run.assert_not_called()
