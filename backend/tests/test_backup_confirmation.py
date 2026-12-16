import json
import shutil
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.models.schemas import DependencyInstallRequest, RestoreOptions
from app.services import backup_service


@pytest.mark.asyncio
async def test_foreign_backup_requires_separate_confirmations_for_the_reviewed_bytes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    skills = home / ".claude" / "skills"
    skill = skills / "example-skill"
    skill.mkdir(parents=True)
    package = skill / "package.json"
    package.write_text('{"name": "example-skill"}')
    (skill / "requirements.txt").write_text("# fixture\n")
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "fixture hook"}]}]}}))
    mcp = home / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"example": {"command": "fixture-mcp", "args": ["example"]}}}))
    notes = home / "CLAUDE.md"
    notes.write_text("fixture notes")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(backup_service, "get_claude_user_skills_dir", lambda: skills)
    monkeypatch.setattr(backup_service, "_get_claude_code_version", lambda: None)
    instance_id = uuid4()
    read_identity = AsyncMock(return_value=instance_id)
    monkeypatch.setattr(backup_service, "read_factory_instance_id", read_identity)
    db = Mock(commit=AsyncMock(), refresh=AsyncMock())
    service = backup_service.BackupService(db)
    monkeypatch.setattr(service, "_get_user_config_paths", lambda: [settings, mcp, notes, package])
    install = Mock(return_value=(True, ""))
    monkeypatch.setattr(service, "_install_skill_dependencies", install)
    backup, _ = await service.create_backup("fixture", "user")
    service.get_backup = AsyncMock(return_value=backup)
    options = RestoreOptions(install_dependencies=True)

    assert (await service.restore_backup(1, options=options)).success
    install.assert_called_once_with(skill, ("npm", "pip"))
    install.reset_mock()

    local_archive = Path(backup.file_path)
    archive = local_archive.with_name("copied.zip")
    shutil.copyfile(local_archive, archive)
    backup.file_path = str(archive)
    read_identity.return_value = uuid4()
    for path in (settings, mcp, notes):
        path.unlink()

    preview = await service.restore_backup(1, options=RestoreOptions(dry_run=True))
    assert preview.success and preview.files_restored == 4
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
    install.assert_not_called()

    with zipfile.ZipFile(archive, "a") as zf:
        zf.comment = b"changed fixture"
    restore_request = RestoreOptions(confirmation_token=confirmation.token)
    stale = await service.restore_backup(1, options=restore_request)
    assert stale.confirmation_required.token != confirmation.token
    assert not notes.exists()
    restore_request.confirmation_token = stale.confirmation_required.token
    assert (await service.restore_backup(1, options=restore_request)).success
    assert settings.exists() and mcp.exists() and notes.read_text() == "fixture notes"
    install.assert_not_called()

    request = DependencyInstallRequest(install_pip=False, install_plugins=False, skill_names=["example-skill"])
    first_install = await service.install_dependencies(1, request)
    assert not first_install.success
    confirmation = first_install.confirmation_required
    assert [(action.kind, action.name) for action in confirmation.actions] == [("npm", "example-skill")]
    install.assert_not_called()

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
    install.assert_not_called()
    request.confirmation_token = stale.confirmation_required.token
    assert (await service.install_dependencies(1, request)).success
    install.assert_called_once_with(skill, ("npm", "pip"))

    install.reset_mock()
    read_identity.return_value = instance_id
    shutil.copyfile(archive, local_archive)
    backup.file_path = str(local_archive)
    modified = await service.install_dependencies(1, DependencyInstallRequest())
    assert not modified.success and modified.confirmation_required
    install.assert_not_called()
