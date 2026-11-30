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

    listed = await client.get(f"{API}/config/raw", params={"path": str(settings_file)})
    secret = await client.get(f"{API}/config/raw", params={"path": str(homes.controller / "backend.env")})
    system = await client.get(f"{API}/config/raw", params={"path": "/etc/passwd"})

    assert listed.status_code == 200 and '"model"' in listed.json()["content"]
    assert [secret.status_code, system.status_code] == [403, 403]
    assert "secret" not in secret.text


@pytest.mark.asyncio
async def test_memory_routes_stay_inside_memory_files(client, homes, tmp_path):
    memory = homes.controller / ".claude" / "CLAUDE.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "private.md"
    outside.write_text("private notes\n")
    memory.write_text(f"# memory\n@{outside}\n")

    read = await client.get(f"{API}/memory/file", params={"file_path": str(memory)})
    escape = await client.get(f"{API}/memory/file", params={"file_path": str(outside)})
    write = await client.put(f"{API}/memory/file", params={"file_path": str(tmp_path / "planted.md")},
                             json={"content": "x"})
    tree = await client.get(f"{API}/memory/imports", params={"file_path": str(memory)})

    assert read.status_code == 200 and read.json()["content"].startswith("# memory")
    assert [escape.status_code, write.status_code] == [403, 403]
    assert not (tmp_path / "planted.md").exists()
    assert tree.status_code == 200
    assert tree.json()["tree"]["imports"][0]["error"] == "path_not_allowed"
    assert "private notes" not in tree.text


@pytest.mark.asyncio
async def test_a_command_path_cannot_leave_its_commands_folder(client, homes):
    commands = homes.controller / ".claude" / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "ok.md").write_text("---\ndescription: ok\n---\nBody\n")
    (homes.controller / ".claude" / "settings.json").write_text('{"secret": "value"}')

    victim = homes.controller / ".claude" / "victim.md"
    victim.write_text("keep\n")

    ok = await client.get(f"{API}/commands/user/ok.md")
    escape = await client.get(f"{API}/commands/user/..%2Fsettings.json")
    update = await client.put(f"{API}/commands/user/..%2Fvictim.md", json={"content": "overwritten"})
    delete = await client.delete(f"{API}/commands/user/..%2Fvictim.md")
    create = await client.post(f"{API}/commands", json={"name": "..:planted", "scope": "user", "content": "x"})

    assert ok.status_code == 200
    assert escape.status_code == 404 and "value" not in escape.text
    # V2 review of #1738: writes and deletes stay inside the commands folder too
    assert [update.status_code, delete.status_code, create.status_code] == [404, 404, 400]
    assert victim.read_text() == "keep\n"
    assert not (homes.controller / ".claude" / "planted.md").exists()
