"""Codebase audit 2026-11-30, WS-3 CRIT-1: the routes that return or change a file the caller names.

The API process can read every file on the machine (CAP_DAC_READ_SEARCH, for the cost readers), so a route that reads
any path exposed the backend's .env and the Director key. These routes now read only their own files (the config files
the viewer lists, memory Markdown in ~/.claude or a registered project, commands inside their folder), never a
credential file, and they need the Director key when one is configured.
"""
import os
from pathlib import Path

import pytest

from app.config import settings
from app.utils.safe_paths import PathNotAllowed, allowed_path

from tests.test_harness_scope import client, homes  # noqa: F401  (fixtures)

pytestmark = pytest.mark.invariant
API = "/api/v1"
KEY = "director-key-for-tests"
FILE_READS = ["/config/raw?path=x", "/memory/file?file_path=x", "/memory/imports?file_path=x",
              "/codex-config/file?path=x", "/codex-config/raw?path=x"]


def _escape(root: Path, case: str) -> str:
    if case == "dotdot":
        return str(root / ".." / "outside.md")
    if case == "symlink":
        (root / "link.md").symlink_to(root.parent / "outside.md")
        return str(root / "link.md")
    return str(root / case)


@pytest.mark.parametrize(("case", "allowed"), [
    ("inside.md", True), ("dotdot", False), ("symlink", False), (".credentials.json", False), ("auth.json", False),
    (".env", False), ("prod.env", False), ("id_ed25519", False), (".ssh/config.md", False), ("inside.txt", False),
])
def test_a_path_is_allowed_only_inside_its_roots_and_never_a_secret(tmp_path, case, allowed):
    root = tmp_path / "root"
    (root / ".ssh").mkdir(parents=True)
    (tmp_path / "outside.md").write_text("secret\n")
    candidate = _escape(root, case)
    suffixes = (".md",) if case.endswith((".md", ".txt")) or case in ("dotdot", "symlink") else None
    if allowed:
        assert allowed_path(candidate, roots=[root], suffixes=suffixes) == Path(os.path.realpath(candidate))
    else:
        with pytest.raises(PathNotAllowed):
            allowed_path(candidate, roots=[root], suffixes=suffixes)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", FILE_READS)
async def test_file_content_reads_need_the_key_when_one_is_configured(client, homes, monkeypatch, route):
    monkeypatch.setattr(settings, "operator_token", KEY)
    refused = await client.get(API + route)
    allowed = await client.get(API + route, headers={"X-Synth-City-Operator-Token": KEY})
    assert (refused.status_code, refused.json()["detail"]) == (401, "operator_token_required")
    assert allowed.status_code not in {401, 503}


@pytest.mark.asyncio
async def test_the_config_viewer_reads_only_the_files_it_lists(client, homes):
    settings_file = homes.controller / ".claude" / "settings.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text('{"model": "x"}')
    (homes.controller / "backend.env").write_text("OPERATOR_TOKEN=secret\n")
    (homes.controller / "outside.json").write_text('{"leaked": 1}')
    linked = settings_file.parent / "settings.local.json"  # listed, but a link out of ~/.claude (V1 review)
    linked.symlink_to(homes.controller / "outside.json")

    listed = await client.get(f"{API}/config/raw", params={"path": str(settings_file)})
    via_link = await client.get(f"{API}/config/raw", params={"path": str(linked)})
    secret = await client.get(f"{API}/config/raw", params={"path": str(homes.controller / "backend.env")})
    system = await client.get(f"{API}/config/raw", params={"path": "/etc/passwd"})

    assert listed.status_code == 200 and '"model"' in listed.json()["content"]
    assert [secret.status_code, system.status_code, via_link.status_code] == [403, 403, 403]
    assert "secret" not in secret.text and "leaked" not in via_link.text


@pytest.mark.asyncio
async def test_memory_routes_stay_inside_memory_files(client, homes, tmp_path, monkeypatch):
    from app.services.memory_service import MemoryService

    memory = homes.controller / ".claude" / "CLAUDE.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "private.md"
    outside.write_text("private notes\n")
    memory.write_text(f"# memory\n@{outside}\n")
    managed = homes.controller / ".claude" / "managed" / "CLAUDE.md"
    managed.parent.mkdir()
    managed.write_text("policy\n")
    monkeypatch.setattr(MemoryService, "_get_managed_claude_md", staticmethod(lambda: managed))
    (memory.parent / "policy-link.md").symlink_to(managed)
    project = homes.controller / "project"
    rules = project / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "escape.md").symlink_to(outside)
    await client.post(f"{API}/projects", json={"name": "p", "path": str(project)})
    (project / "AGENTS.md").write_text("shared instructions\n")
    (project / "CLAUDE.md").symlink_to(project / "AGENTS.md")

    read = await client.get(f"{API}/memory/file", params={"file_path": str(memory)})
    escape = await client.get(f"{API}/memory/file", params={"file_path": str(outside)})
    write = await client.put(f"{API}/memory/file", params={"file_path": str(tmp_path / "planted.md")},
                             json={"content": "x"})
    tree = await client.get(f"{API}/memory/imports", params={"file_path": str(memory)})
    # V1 review: the managed file stays read-only by identity, and rules stay inside a registered project's folder
    policy = [await client.put(f"{API}/memory/file", params={"file_path": str(path)}, json={"content": "x"})
              for path in (memory.parent / "policy-link.md", managed.parent / ".." / "managed" / "CLAUDE.md")]
    drop_link = await client.delete(f"{API}/memory/file", params={"file_path": str(project / "CLAUDE.md")})
    (tmp_path / "outside-link.md").symlink_to(memory)  # an allowed target, but the entry itself is outside
    drop_outside = await client.delete(f"{API}/memory/file", params={"file_path": str(tmp_path / "outside-link.md")})
    unregistered = await client.get(f"{API}/memory/rules", params={"project_path": str(tmp_path)})
    listed = await client.get(f"{API}/memory/rules", params={"project_path": str(project)})
    planted = await client.post(f"{API}/memory/rules", params={"project_path": str(project)},
                                json={"name": "../../planted", "content": "x"})
    linked_project = homes.controller / "linked-project"
    (linked_project / ".claude").mkdir(parents=True)
    (linked_project / ".claude" / "rules").symlink_to(tmp_path)  # second review: the folder itself must stay inside
    await client.post(f"{API}/projects", json={"name": "q", "path": str(linked_project)})
    linked = await client.get(f"{API}/memory/rules", params={"project_path": str(linked_project)})
    into_link = await client.post(f"{API}/memory/rules", params={"project_path": str(linked_project)},
                                  json={"name": "planted2", "content": "x"})

    assert read.status_code == 200 and read.json()["content"].startswith("# memory")
    assert [escape.status_code, write.status_code] == [403, 403]
    assert not (tmp_path / "planted.md").exists()
    assert tree.status_code == 200
    assert tree.json()["tree"]["imports"][0]["error"] == "path_not_allowed"
    assert "private notes" not in tree.text
    assert [r.status_code for r in policy] == [400, 400] and managed.read_text() == "policy\n"
    # the service compares identities too, for callers that do not pass a real path
    assert not MemoryService.save_memory_file(str(memory.parent / "policy-link.md"), "x")["success"]
    assert not MemoryService.delete_memory_file(str(memory.parent / "policy-link.md"))["success"] and managed.exists()
    # fourth review: deleting a listed link removes the link the user chose, never the document it points to
    assert drop_link.status_code == 200 and not (project / "CLAUDE.md").is_symlink()
    assert (project / "AGENTS.md").read_text() == "shared instructions\n"
    assert drop_outside.status_code == 403 and (tmp_path / "outside-link.md").is_symlink() and memory.exists()
    assert unregistered.status_code == 403
    assert listed.status_code == 200 and listed.json()["rules"] == [] and "private notes" not in listed.text
    assert planted.status_code == 400 and not (project / "planted.md").exists()
    assert linked.json()["rules"] == [] and "private notes" not in linked.text
    assert into_link.status_code == 400 and not (tmp_path / "planted2.md").exists()


@pytest.mark.asyncio
async def test_a_command_path_cannot_leave_its_commands_folder(client, homes):
    commands = homes.controller / ".claude" / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "ok.md").write_text("---\ndescription: ok\n---\nBody\n")
    (homes.controller / "elsewhere.md").write_text("elsewhere body\n")
    (commands / "link.md").symlink_to(homes.controller / "elsewhere.md")
    (commands / "alias.md").symlink_to(commands / "ok.md")  # a link inside the folder: deleting it keeps ok.md
    outside_sub = homes.controller / "outside-sub"
    outside_sub.mkdir()
    (outside_sub / "victim-link.md").symlink_to(commands / "ok.md")
    (commands / "sub").symlink_to(outside_sub)  # fourth review: an entry whose folder leaves the commands folder
    (commands / "x.md").write_text("regular\n")  # fifth review: lnk/../x.md names a/x.md, not this file
    (commands / "a" / "b").mkdir(parents=True)
    (commands / "a" / "x.md").symlink_to(commands / "x.md")
    (commands / "lnk").symlink_to(commands / "a" / "b")
    plugin = homes.controller / ".claude" / "plugins" / "cache" / "p"
    (plugin / "commands").mkdir(parents=True)
    (plugin / "commands" / "fine.md").write_text("plugin body\n")
    (plugin / "commands" / "leak.md").symlink_to(homes.controller / "elsewhere.md")
    (plugin.parent.parent / "installed_plugins.json").write_text(
        '{"plugins": {"p@m": [{"installPath": "%s"}]}}' % plugin)
    (homes.controller / ".claude" / "settings.json").write_text('{"secret": "value", "enabledPlugins": {"p@m": true}}')
    outside_commands = homes.controller / "outside-commands"
    outside_commands.mkdir()
    (outside_commands / "x.md").write_text("outside folder body\n")
    project = homes.controller / "project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "commands").symlink_to(outside_commands)  # the folder itself leaves the project
    await client.post(f"{API}/projects", json={"name": "p", "path": str(project)})

    victim = homes.controller / ".claude" / "victim.md"
    victim.write_text("keep\n")

    ok = await client.get(f"{API}/commands/user/ok.md")
    listing = await client.get(f"{API}/commands")
    via_link = await client.get(f"{API}/commands/user/link.md")
    plugin_link = await client.get(f"{API}/commands/plugin:p/commands%2Fleak.md")
    in_project = await client.get(f"{API}/commands", params={"project_path": str(project)})
    unregistered = await client.get(f"{API}/commands", params={"project_path": str(homes.controller)})
    escape = await client.get(f"{API}/commands/user/..%2Fsettings.json")
    update = await client.put(f"{API}/commands/user/..%2Fvictim.md", json={"content": "overwritten"})
    delete = await client.delete(f"{API}/commands/user/..%2Fvictim.md")
    create = await client.post(f"{API}/commands", json={"name": "..:planted", "scope": "user", "content": "x"})
    drop_outside = await client.delete(f"{API}/commands/user/sub%2Fvictim-link.md")
    drop_alias = await client.delete(f"{API}/commands/user/alias.md")
    drop_dotdot = await client.delete(f"{API}/commands/user/lnk%2F..%2Fx.md")

    assert ok.status_code == 200
    # V1 review: a symlink out of the folder is neither listed nor read, and a project must be registered
    assert "elsewhere body" not in listing.text and via_link.status_code == 404
    # second review: plugins follow the same policy, and a commands folder must itself stay inside its owner
    assert "plugin body" in listing.text and plugin_link.status_code == 404
    assert in_project.status_code == 200 and "outside folder body" not in in_project.text
    assert unregistered.status_code == 403
    assert escape.status_code == 404 and "value" not in escape.text
    # V2 review of #1738: writes and deletes stay inside the commands folder too
    assert [update.status_code, delete.status_code, create.status_code] == [404, 404, 400]
    assert victim.read_text() == "keep\n"
    # third review: a delete removes the command's own entry, so deleting a link never deletes its target
    assert drop_alias.status_code in (200, 204) and not (commands / "alias.md").is_symlink()
    assert (commands / "ok.md").read_text().endswith("Body\n")
    assert drop_outside.status_code == 404 and (outside_sub / "victim-link.md").is_symlink()
    assert drop_dotdot.status_code in (200, 204) and not (commands / "a" / "x.md").is_symlink()
    assert (commands / "x.md").read_text() == "regular\n"
    assert not (homes.controller / ".claude" / "planted.md").exists()
