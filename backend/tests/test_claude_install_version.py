"""#1069, #2876: the Harnesses status shows the version of the Claude Code that an agent launch starts.

A launch runs plain `claude`, so the pane's PATH decides. The controller proves that PATH from the shipped tmux wrapper
pair, takes the first `claude` on it that the agent user can run, and reads the version from disk, or uses its own
`--version` result for the same native file. Nothing runs as the agent user. Everything else is unknown.
Every test uses temporary homes and an installed copy of the shipped wrappers, never a real user's home.
"""
import json
import os
import pwd
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services import claude_install_version as reader
from app.services.claude_install_version import UNKNOWN, UNPROVEN, agent_can_run, agent_launch_path, proven_launch, read_launched_claude
from app.utils import path_utils

from tests.test_harness_scope import (  # noqa: F401  (fixtures)
    AGENT, HEADER, admin_client as client, homes, member_client, session_maker,
)

API = "/api/v1"
CONTROLLER_VERSION = "9.9.9"
UNKNOWN_TEXT = "version unknown (cannot read the agent user's install)"
UNPROVEN_TEXT = "version unknown (cannot determine which Claude Code a launch starts)"


def program(path: Path, content: bytes = b"\x7fELF not a real binary\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    return path


def native_install(home: Path, version: str) -> Path:
    """The native installer: ~/.local/bin/claude is a symlink to ~/.local/share/claude/versions/<version>."""
    binary = home / ".local" / "share" / "claude" / "versions" / version
    program(binary)
    launcher = home / ".local" / "bin" / "claude"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if launcher.is_symlink() or launcher.exists():
        launcher.unlink()
    launcher.symlink_to(binary)
    return launcher


def npm_install(home: Path, version: object, *, prefix: str = ".npm-global", launch: bool = True) -> Path:
    """An npm install under the user's own prefix: <prefix>/bin/claude -> ../lib/node_modules/@anthropic-ai/claude-code/cli.js."""
    package = home / prefix / "lib" / "node_modules" / "@anthropic-ai" / "claude-code"
    package.mkdir(parents=True, exist_ok=True)
    program(package / "cli.js", b"#!/usr/bin/env node\n")
    (package / "package.json").write_text(json.dumps({"name": "@anthropic-ai/claude-code", "version": version}),
                                          encoding="utf-8")
    launcher = home / prefix / "bin" / "claude"
    if launch:
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.symlink_to(Path("..") / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js")
    return launcher


@pytest.fixture
def scoped(homes, tmp_path, monkeypatch):  # noqa: F811
    """Two-user install. No real program ever runs.

    The controller's own `--version` call goes through the standard library, which is one module object in every
    test run, so it is faked there (`shutil.which` and `subprocess.run`) and not on an app class that an earlier test
    may have replaced. Every program the status code tries to run is recorded in `homes.executed`.
    """
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    executed: list[list[str]] = []

    def fake_run(argv, *args, **kwargs):
        executed.append([str(part) for part in argv])
        return subprocess.CompletedProcess(argv, 0, stdout=f"{CONTROLLER_VERSION} (fake)\n", stderr="")

    def launch(*dirs):
        homes.tmux = wrapper_pair(homes.root, *dirs)

    def account(uid=None, shell="/bin/sh"):
        """The agent user as the password database lists it; by default it owns the temporary files."""
        entry = SimpleNamespace(pw_name=AGENT, pw_dir=str(homes.agent), pw_shell=shell,
                                pw_uid=os.getuid() if uid is None else uid, pw_gid=os.getgid() if uid is None else uid)
        monkeypatch.setattr(pwd, "getpwnam", lambda name: {AGENT: entry}[name])

    def which(name, *args, **kwargs):
        if name == "tmux":
            return homes.tmux and str(homes.tmux)
        return homes.controller_claude if name == "claude" else f"/fake-bin/{name}"

    homes.root, homes.tools = tmp_path / "install", tmp_path / "install" / "tools"
    homes.controller_claude, homes.launch, homes.account = "/fake-bin/claude", launch, account
    account()
    monkeypatch.setattr(reader, "_SYSTEM_TMUX_CONFIG", tmp_path / "etc-tmux.conf")     # never this machine's own
    launch(homes.agent / ".npm-global" / "bin", homes.agent / ".local" / "bin", homes.tools)
    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", fake_run)
    homes.executed = executed
    return homes


def fixed_copy(homes) -> Path:
    """The factory's own native copy in its tools folder; the controller's PATH finds the same file."""
    homes.controller_claude = str(program(homes.tools / "claude"))
    return homes.tools / "claude"


def cannot_read_inside(monkeypatch, folder: Path) -> None:
    """The controller cannot look inside this folder, which the agent user can search, like the agent's own 0700 home."""
    for name in ("stat", "lstat"):
        def guarded(path, *args, real=getattr(os, name), **kwargs):
            if not isinstance(path, int) and folder in Path(os.fsdecode(path)).parents:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, guarded)


async def claude_status(client, headers=None) -> dict:
    response = await client.get(API + "/providers/claude-code/status", headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


async def listed_claude(client, headers=None) -> dict:
    response = await client.get(API + "/providers", headers=headers or {})
    assert response.status_code == 200, response.text
    return next(p for p in response.json()["providers"] if p["id"] == "claude-code")


# ---- the agent user's version, read from the active launcher ---------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_agent_users_native_version_is_shown_by_default_and_names_its_user(scoped, client, member_client):
    native_install(scoped.agent, "2.1.400")

    for status in (await claude_status(client), await listed_claude(member_client)):
        assert status["version"] == "2.1.400"
        assert status["version_user"] == AGENT
        assert status["version_source"] == "native"
        assert status["version_unknown_reason"] is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_controllers_own_scope_keeps_its_existing_version_and_adds_nothing(scoped, client):
    native_install(scoped.agent, "2.1.400")
    controller = path_utils.controller_user_name()

    status = await claude_status(client, {HEADER: controller})

    assert status["version"] == CONTROLLER_VERSION
    assert not {"version_user", "version_source", "version_unknown_reason"} & set(status)


@pytest.mark.asyncio
async def test_a_single_user_install_keeps_the_controllers_version(scoped, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", None)
    native_install(scoped.agent, "2.1.400")

    status = await claude_status(client)

    assert status["version"] == CONTROLLER_VERSION and "version_user" not in status


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_switching_users_leaks_nothing_between_requests(scoped, client):
    native_install(scoped.agent, "2.1.400")
    controller = path_utils.controller_user_name()

    seen = [(await claude_status(client, h))["version"] for h in ({HEADER: AGENT}, {HEADER: controller}, {}, {HEADER: controller})]

    assert seen == ["2.1.400", CONTROLLER_VERSION, "2.1.400", CONTROLLER_VERSION]


@pytest.mark.asyncio
async def test_an_npm_install_is_read_through_its_launcher(scoped, client):
    npm_install(scoped.agent, "2.1.350")

    status = await claude_status(client)

    assert status["version"] == "2.1.350" and status["version_source"] == "npm"


@pytest.mark.asyncio
async def test_the_active_launcher_wins_over_folders_and_packages_that_merely_exist(scoped, client):
    native_install(scoped.agent, "2.1.400")
    (scoped.agent / ".local" / "share" / "claude" / "versions" / "2.1.999").write_bytes(b"x")     # a newer, unlaunched one
    npm_install(scoped.agent, "3.0.0", launch=False)                                                  # a package nobody launches

    assert (await claude_status(client))["version"] == "2.1.400"


# ---- no authoritative active metadata: unknown, never a guess -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["versions_folder_only", "package_only", "single_version_no_launcher"])
async def test_an_install_without_an_active_launcher_is_unknown(scoped, client, layout):
    if layout == "versions_folder_only":
        (scoped.agent / ".local" / "share" / "claude" / "versions").mkdir(parents=True)
        (scoped.agent / ".local" / "share" / "claude" / "versions" / "2.1.400").write_bytes(b"x")
        (scoped.agent / ".local" / "share" / "claude" / "versions" / "2.1.401").write_bytes(b"x")
    elif layout == "package_only":
        npm_install(scoped.agent, "2.1.350", launch=False)
    else:
        (scoped.agent / ".local" / "share" / "claude" / "versions").mkdir(parents=True)
        (scoped.agent / ".local" / "share" / "claude" / "versions" / "2.1.400").write_bytes(b"x")   # a lone version proves nothing

    status = await claude_status(client)

    assert status["version"] is None and status["version_unknown_reason"] == UNKNOWN_TEXT
    assert status["version_user"] == AGENT and status["version_source"] is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["regular_file", "dangling", "outside_shape", "not_a_version", "path_like"])
async def test_a_launcher_that_is_not_a_clean_active_native_install_is_unknown(scoped, client, case):
    launcher = scoped.agent / ".local" / "bin" / "claude"
    launcher.parent.mkdir(parents=True)
    versions = scoped.agent / ".local" / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    if case == "regular_file":
        program(launcher, b"#!/bin/sh\n")                                         # a wrapper, not a symlink
    elif case == "dangling":
        launcher.symlink_to(versions / "2.1.400")                                # the target does not exist
    elif case == "outside_shape":
        elsewhere = program(scoped.agent / "bin-elsewhere" / "2.1.400")
        launcher.symlink_to(elsewhere)                                           # not under claude/versions
    elif case == "not_a_version":
        program(versions / "latest")
        launcher.symlink_to(versions / "latest")
    else:
        program(versions / "2.1.4;rm")
        launcher.symlink_to(versions / "2.1.4;rm")

    status = await claude_status(client)

    assert status["version"] is None and status["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["latest", "2.1", "v2.1.3", "../2.1.3", 2, None, ["2.1.3"]])
async def test_a_package_version_that_is_not_a_plain_semantic_version_is_unknown(scoped, client, version):
    npm_install(scoped.agent, version)

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_a_script_that_cannot_run_does_not_hide_the_launcher_behind_it(scoped, client):
    """A file without the execute bit does not start, so the search goes on."""
    native_install(scoped.agent, "2.1.400")
    wrapper = scoped.agent / ".npm-global" / "bin" / "claude"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\nexec something\n")

    status = await claude_status(client)

    assert status["version"] == "2.1.400" and status["version_source"] == "native"
    assert status["version_note"] is None                  # a file that cannot run is not a different copy


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["some-other-tool", "@anthropic-ai/sdk"])
async def test_an_npm_launcher_that_resolves_into_another_package_is_unknown(scoped, client, name):
    """The launcher must lead into the claude-code package; another package's version says nothing about it."""
    other = scoped.agent / ".npm-global" / "lib" / "node_modules" / name
    other.mkdir(parents=True)
    program(other / "cli.js", b"#!/usr/bin/env node\n")
    (other / "package.json").write_text(json.dumps({"name": name, "version": "1.2.3"}), encoding="utf-8")
    launcher = scoped.agent / ".npm-global" / "bin" / "claude"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(Path("..") / "lib" / "node_modules" / name / "cli.js")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_a_malformed_package_file_is_unknown(scoped, client):
    launcher = npm_install(scoped.agent, "2.1.350")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text("{not json")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("package_json", ["[]", "5", "null", '"2.1.350"', "true", '["2.1.350"]'])
async def test_a_package_file_that_is_valid_json_but_not_an_object_is_unknown_and_not_an_error(scoped, client, member_client, package_json):
    launcher = npm_install(scoped.agent, "2.1.350")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text(package_json)

    for status in (await claude_status(client), await listed_claude(member_client)):      # 200 with the message, never a server error
        assert status["version"] is None
        assert status["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_an_empty_package_object_is_unknown(scoped, client):
    launcher = npm_install(scoped.agent, "2.1.350")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text("{}")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


# ---- two supported launchers: only an agreement is a version ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_of_two_launchers_that_disagree_the_first_on_the_launch_path_is_shown(scoped, client):
    native = native_install(scoped.agent, "2.1.400")
    npm = npm_install(scoped.agent, "2.0.1")

    status = await claude_status(client)

    assert (status["version"], status["version_path"]) == ("2.0.1", str(npm))
    assert f"{native} (version 2.1.400)" in status["version_note"]


@pytest.mark.asyncio
async def test_two_launchers_that_agree_are_that_version(scoped, client):
    native_install(scoped.agent, "2.1.400")
    npm_install(scoped.agent, "2.1.400")

    status = await claude_status(client)

    assert status["version"] == "2.1.400"
    assert status["version_unknown_reason"] is None


@pytest.mark.asyncio
async def test_a_live_launcher_whose_version_cannot_be_read_next_to_a_valid_one_is_unknown(scoped, client):
    """The unreadable launcher might be the one that runs, so the valid one is not asserted either."""
    native_install(scoped.agent, "2.1.400")
    launcher = npm_install(scoped.agent, "2.0.1")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text("[]")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_an_agent_user_without_an_install_is_unknown_with_the_exact_message(scoped, client):
    status = await claude_status(client)

    assert status["version"] is None and status["version_unknown_reason"] == UNKNOWN_TEXT
    assert UNKNOWN == UNKNOWN_TEXT


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_install_the_controller_cannot_read_is_unknown_with_the_exact_message(scoped, client):
    if os.geteuid() == 0:
        pytest.skip("root can read everywhere")
    native_install(scoped.agent, "2.1.400")
    local = scoped.agent / ".local"
    local.chmod(0o000)
    try:
        status = await claude_status(client)
    finally:
        local.chmod(0o755)

    assert status["version"] is None and status["version_unknown_reason"] == UNKNOWN_TEXT


# ---- nothing is executed, other providers and refusals are unchanged -----------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_nothing_is_executed_to_find_the_agent_users_version(scoped, client, member_client):
    """The agent user's version comes from disk. The only programs the status code runs are the controller's own."""
    native_install(scoped.agent, "2.1.400")

    assert (await claude_status(client))["version"] == "2.1.400"
    assert (await listed_claude(member_client))["version"] == "2.1.400"

    assert scoped.executed, "the controller's own --version still runs, as it always did"
    assert all(argv[0].startswith("/fake-bin/") for argv in scoped.executed)               # only the controller's PATH lookups
    assert [part for argv in scoped.executed for part in argv if str(scoped.agent) in part] == []
    assert not hasattr(reader, "subprocess")                                              # the reader cannot run anything


@pytest.mark.asyncio
async def test_other_providers_are_unchanged(scoped, member_client):
    native_install(scoped.agent, "2.1.400")

    providers = (await member_client.get(API + "/providers")).json()["providers"]

    others = [p for p in providers if p["id"] != "claude-code"]
    assert others and all("version_user" not in p and p["version"] in (CONTROLLER_VERSION, None) for p in others)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/providers", "/providers/claude-code/status"])
async def test_a_user_outside_the_allowed_list_is_refused(scoped, client, member_client, route):
    caller = member_client if route == "/providers" else client
    response = await caller.get(API + route, headers={HEADER: "somebody-else"})

    assert response.status_code == 400, response.text


# ---- the binary that a launch starts (#2876) ---------------------------------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_fixed_copy_first_on_the_launch_path_wins_over_a_native_copy_in_the_home(scoped, client, member_client):
    native = native_install(scoped.agent, "2.1.400")
    fixed = fixed_copy(scoped)
    scoped.launch(scoped.tools, native.parent)

    for status in (await claude_status(client), await listed_claude(member_client)):
        assert (status["version"], status["version_source"], status["version_path"]) == (CONTROLLER_VERSION, "controller", str(fixed))
        assert status["binary_path"] == str(fixed) and status["installed"] is True
        assert status["version_note"] == (f"The agent user's home has a different Claude Code: {native} (version 2.1.400). "
                                          "A launch does not start it.")


@pytest.mark.asyncio
async def test_only_a_native_copy_is_shown_when_the_launch_path_includes_its_folder(scoped, client):
    native = native_install(scoped.agent, "2.1.400")
    (scoped.agent / ".npm-global" / "bin" / "claude").mkdir(parents=True)     # a folder is neither a launcher nor a copy

    status = await claude_status(client)

    assert (status["version"], status["version_path"], status["version_note"]) == ("2.1.400", str(native), None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_native_copy_outside_the_launch_path_is_never_the_version(scoped, client):
    native_install(scoped.agent, "2.1.400")
    scoped.launch(scoped.tools)

    status = await claude_status(client)

    assert (status["version"], status["version_path"], status["version_note"]) == (None, None, None)
    assert status["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_only_a_fixed_copy_is_shown_without_a_note(scoped, client):
    fixed = fixed_copy(scoped)
    scoped.launch(scoped.tools)

    status = await claude_status(client)

    assert (status["version"], status["version_path"], status["version_note"]) == (CONTROLLER_VERSION, str(fixed), None)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("home_first", [True, False])
async def test_an_unreadable_home_never_gives_the_home_version(scoped, client, monkeypatch, home_first):
    native = native_install(scoped.agent, "2.1.400")
    fixed = fixed_copy(scoped)
    scoped.launch(*((native.parent, scoped.tools) if home_first else (scoped.tools, native.parent)))
    cannot_read_inside(monkeypatch, scoped.agent / ".local")

    status = await claude_status(client)

    expected = (None, None) if home_first else (CONTROLLER_VERSION, str(fixed))
    assert (status["version"], status["version_path"], status["version_note"]) == (*expected, None)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["file", "folder"])
async def test_a_copy_that_the_agent_user_cannot_run_is_passed_over(scoped, client, closed):
    """The controller owns both copies and can run them. The agent user is another user and can run only the second."""
    with tempfile.TemporaryDirectory(dir="/tmp") as made:       # pytest's own folders are closed to other users
        root = Path(made)
        first, second = program(root / "first" / "claude"), npm_install(root, "2.2.2", prefix="second")
        for folder in (root, *(entry for entry in root.rglob("*") if entry.is_dir())):
            folder.chmod(0o755)
        (first if closed == "file" else first.parent).chmod(0o700)
        scoped.account(uid=os.getuid() + 1)
        scoped.launch(first.parent, second.parent)

        status = await claude_status(client)

        assert (status["version"], status["version_path"]) == ("2.2.2", str(second))


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["relative_entry", "empty_entry", "unreadable_folder", "access_list"])
async def test_a_path_entry_that_cannot_be_judged_hides_every_later_copy(scoped, client, monkeypatch, case):
    fixed_copy(scoped)
    first = scoped.root / "first"
    first.mkdir()
    scoped.launch({"relative_entry": "bin", "empty_entry": ""}.get(case, first), scoped.tools)
    if case == "access_list":
        monkeypatch.setattr(reader.os, "listxattr", lambda path: ["system.posix_acl_access"] if Path(path) == first else [])
    elif case == "unreadable_folder":
        cannot_read_inside(monkeypatch, first)

    status = await claude_status(client)

    assert (status["version"], status["version_path"]) == (None, None)
    assert status["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_an_npm_copy_outside_the_home_is_read_from_disk_and_not_from_the_controller(scoped, client):
    launcher = npm_install(scoped.root, "2.1.292", prefix="shared")
    scoped.launch(launcher.parent)

    status = await claude_status(client)

    assert (status["version"], status["version_source"], status["version_path"]) == ("2.1.292", "npm", str(launcher))


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["another_file", "a_script", "the_controller_version_is_not_semantic"])
async def test_the_controllers_version_serves_only_the_same_native_file(scoped, client, monkeypatch, case):
    fixed = fixed_copy(scoped)
    scoped.launch(scoped.tools)
    if case == "another_file":
        scoped.controller_claude = str(program(scoped.root / "controller-bin" / "claude"))
    elif case == "a_script":
        program(fixed, b"#!/bin/sh\nexec something\n")
    else:
        monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: subprocess.CompletedProcess(argv, 0, "nightly\n", ""))

    status = await claude_status(client)

    assert (status["version"], status["version_source"], status["version_path"]) == (None, None, str(fixed))
    assert status["binary_path"] == scoped.controller_claude                  # still the controller's own file
    assert status["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_tmux", "another_shell", "tmux_configuration"])
async def test_an_unproven_launch_contract_is_unknown(scoped, client, case):
    native_install(scoped.agent, "2.1.400")
    if case == "no_tmux":
        scoped.tmux = None
    elif case == "another_shell":
        scoped.account(shell="/usr/bin/zsh")
    else:
        (scoped.agent / ".tmux.conf").write_text("set -g default-shell /usr/bin/zsh\n")

    status = await claude_status(client)

    assert (status["version"], status["version_path"], status["version_note"]) == (None, None, None)
    assert status["version_unknown_reason"] == UNPROVEN_TEXT == UNPROVEN


# ---- the reader on its own ---------------------------------------------------------------------------------------------------------


def test_the_reader_returns_the_version_and_its_source(scoped):
    native = native_install(scoped.agent, "2.1.400")

    found = read_launched_claude(scoped.agent, AGENT, str(scoped.tmux), str(native), CONTROLLER_VERSION)

    assert (found.version, found.source, found.path) == ("2.1.400", "native", str(native))     # the disk wins


def test_the_reader_never_raises_for_a_missing_home(scoped, tmp_path):
    found = read_launched_claude(tmp_path / "no-such-home", AGENT, str(scoped.tmux), None, None)

    assert (found.version, found.source, found.path, found.note) == (None, None, None, None)


# ---- the launch proof (#2705) ------------------------------------------------------------------------------------------------------


SHIPPED = Path(__file__).resolve().parents[2] / "scripts" / "product-factory"
NO_BIN = "/nonexistent-bin"


def wrapper_pair(root: Path, *dirs, user: str = AGENT) -> Path:
    """The shipped tmux pair, installed with this launch PATH and agent user. Only string literals change."""
    root.mkdir(parents=True, exist_ok=True)
    first, tools, *rest = [str(folder) for folder in dirs] + [NO_BIN] * max(0, 3 - len(dirs))
    source = (SHIPPED / "agent-tmux").read_text(encoding="utf-8")
    for old, new in (("/opt/albiex-synth-city-product/agent-bin:", f"{first}:"),
                     ("/opt/albiex-synth-city-product/tools", tools), (":/usr/bin:/bin", ":" + ":".join(rest)),
                     ('getpwnam("deckproduct")', f'getpwnam("{user}")'),
                     ('LIVE_SOCKET = "/home/deckproduct/', 'LIVE_SOCKET = "/home/other/'), ("for agent panes.", "of this install.")):
        assert old in source
        source = source.replace(old, new)
    wrapper, tmux = root / "agent-tmux", root / "tmux"
    wrapper.write_text(source, encoding="utf-8")
    tmux.write_text(f'#!/bin/sh\nexec /usr/bin/sudo -n -u {user} {wrapper} "$@"\n', encoding="utf-8")
    return tmux


WRAPPER_EDITS = {   # one change each to an installed wrapper; every one can start something else than the proof says
    "wrapper_changes_the_path_later": ("    env = sanitized_env()\n", "    env = sanitized_env()\n    env['PATH'] = '/x'\n"),
    "wrapper_reads_another_user": (f'getpwnam("{AGENT}")', 'getpwnam("somebody")'),
    "wrapper_runs_another_tmux": ('TMUX = "/usr/bin/tmux"', 'TMUX = "/opt/other/tmux"'),
    "wrapper_has_a_second_path": ('"LANG": ', '"PATH": '),
    "wrapper_has_another_interpreter": ("#!/usr/bin/python3\n", "#!/usr/bin/other\n"),
    "wrapper_never_runs": ('"__main__"', '"never"'),
    "wrapper_changes_another_environment_value": ('"xterm-256color"', '"other"'),
    "wrapper_declares_a_coding": ("#!/usr/bin/python3\n", "#!/usr/bin/python3\n# -*- coding: utf-7 -*-\n"),
}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """An agent account and the shipped wrapper pair in a temporary installation. Nothing here runs a program."""
    home, root = tmp_path / "agent", tmp_path / "install"
    home.mkdir()
    account = SimpleNamespace(pw_dir=str(home), pw_shell="/bin/sh")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: {AGENT: account}[name])
    monkeypatch.setattr(reader, "_SYSTEM_TMUX_CONFIG", tmp_path / "etc-tmux.conf")     # never this machine's own
    return SimpleNamespace(home=home, root=root, account=account, tmux=wrapper_pair(root, root / "bin", root / "tools"))


def prove(installed):
    return proven_launch(installed.tmux and str(installed.tmux), AGENT)


@pytest.mark.invariant
def test_the_installed_pair_proves_the_launch_path_and_names_the_account(installed):
    assert prove(installed) == (f"{installed.root}/bin:{installed.root}/tools:{NO_BIN}", installed.account)


@pytest.mark.invariant
@pytest.mark.parametrize("case", ["no_tmux", "tmux_is_a_program", "another_shell", "a_second_command", "sudo_to_another_user",
                                  "no_wrapper", "tmux_too_large", "tmux_is_a_fifo", "a_command_after_exec",
                                  "tmux_has_windows_line_ends", "wrapper_has_windows_line_ends", *WRAPPER_EDITS])
def test_an_unproven_launch_contract_proves_nothing(installed, case):
    wrapper, tmux = installed.root / "agent-tmux", installed.tmux
    text = tmux.read_text()
    if case == "no_tmux":
        installed.tmux = None
    elif case == "tmux_is_a_program":
        tmux.write_bytes(b"\x7fELF\x00\xff")
    elif case == "another_shell":
        tmux.write_text(text.replace("#!/bin/sh", "#!/bin/bash"))
    elif case == "a_second_command":
        tmux.write_text(text.replace("exec ", "PATH=/elsewhere\nexec "))
    elif case == "sudo_to_another_user":
        tmux.write_text(text.replace(f"-u {AGENT}", "-u somebody"))
    elif case == "tmux_too_large":
        tmux.write_text(text + "#" * 300_000)
    elif case == "tmux_is_a_fifo":                                       # reading one would wait for a writer
        tmux.unlink()
        os.mkfifo(tmux)
    elif case == "a_command_after_exec":
        tmux.write_text(text + 'exec /usr/bin/tmux "$@"\n')
    elif case.endswith("_has_windows_line_ends"):     # the kernel would read the interpreter's name with the CR
        file = tmux if case.startswith("tmux") else wrapper
        file.write_bytes(file.read_bytes().replace(b"\n", b"\r\n"))
    elif case == "no_wrapper":
        wrapper.rename(installed.root / "moved")
    else:
        source, (old, new) = wrapper.read_text(), WRAPPER_EDITS[case]
        assert old in source
        wrapper.write_text(source.replace(old, new, 1))

    assert prove(installed) is None


@pytest.mark.invariant
def test_the_shipped_wrapper_pair_proves_its_own_launch_path(tmp_path):
    """The only edit is the wrapper's install folder, so a change to either shipped file that loses the proof fails here."""
    shipped = (SHIPPED / "controller-tmux").read_text(encoding="utf-8")
    installed = "/opt/albiex-synth-city-product/libexec/agent-tmux"
    assert installed in shipped
    tmux = tmp_path / "tmux"
    tmux.write_text(shipped.replace(installed, str(SHIPPED / "agent-tmux")), encoding="utf-8")

    assert agent_launch_path(str(tmux), "deckproduct") == (
        "/opt/albiex-synth-city-product/agent-bin:/opt/albiex-synth-city-product/tools:/usr/bin:/bin")


@pytest.mark.invariant
@pytest.mark.parametrize(("shell", "known"), [("/bin/sh", True), ("/usr/bin/dash", True), ("/bin/bash", True),
                                              ("/usr/bin/zsh", False), ("/usr/bin/fish", False), ("", False),
                                              ("/opt/other/bash", False), ("/usr/local/bin/sh", False), ("bash", False)])
def test_only_a_shell_without_a_startup_file_proves_the_path(installed, shell, known):
    installed.account.pw_shell = shell

    assert (prove(installed) is not None) is known


@pytest.mark.invariant
@pytest.mark.parametrize("case", ["system", "home_file", "xdg_file", "folder_closed"])
def test_a_tmux_configuration_that_exists_or_may_exist_proves_nothing(installed, case):
    if case == "folder_closed" and os.geteuid() == 0:
        pytest.skip("root can read everywhere")
    folder = installed.home / ".config" / "tmux"
    folder.mkdir(parents=True)
    if case != "folder_closed":
        {"system": reader._SYSTEM_TMUX_CONFIG, "home_file": installed.home / ".tmux.conf",
         "xdg_file": folder / "tmux.conf"}[case].write_text("set -g default-shell /usr/bin/zsh\n")
    folder.chmod(0o000 if case == "folder_closed" else 0o755)
    try:
        assert prove(installed) is None
    finally:
        folder.chmod(0o755)


def test_a_user_that_does_not_exist_proves_nothing(installed):
    tmux = wrapper_pair(installed.root, installed.root / "bin", user="nobody-2705")

    assert proven_launch(str(tmux), "nobody-2705") is None


# ---- what the agent user can run (#2865) -------------------------------------------------------------------------------------------


def other_user(uid=None, gid=None):
    """An agent account that does not own the files, unless its ids are given."""
    return SimpleNamespace(pw_name="nobody-2865", pw_uid=os.getuid() + 1 if uid is None else uid,
                           pw_gid=os.getgid() + 1 if gid is None else gid)


@pytest.fixture
def shared():
    """A program in folders that every user can search. pytest's own folders are closed to other users."""
    with tempfile.TemporaryDirectory(dir="/tmp") as made:
        root = Path(made)
        folder = root / "bin"
        folder.mkdir()
        (folder / "claude").write_bytes(b"\x7fELF not a real binary\n")
        for entry, mode in ((root, 0o755), (folder, 0o755), (folder / "claude", 0o755)):
            entry.chmod(mode)
        yield SimpleNamespace(root=root, folder=folder, program=folder / "claude")


@pytest.mark.invariant
@pytest.mark.parametrize(("mode", "ids", "runs"), [(0o755, {}, True), (0o700, {"uid": os.getuid()}, True),
                                                   (0o710, {"gid": os.getgid()}, True), (0o700, {}, False),
                                                   (0o701, {"gid": os.getgid()}, False), (0o601, {"uid": os.getuid()}, False)])
def test_the_file_is_judged_with_the_agent_users_own_rights(shared, mode, ids, runs):
    shared.program.chmod(mode)

    assert agent_can_run(shared.program, other_user(**ids)) is runs


@pytest.mark.invariant
@pytest.mark.parametrize(("case", "runs"), [("closed_folder", False), ("link_into_a_closed_folder", False),
                                            ("relative_link", True), ("missing", False), ("dangling_link", False),
                                            ("a_folder", False), ("link_loop", None), ("root_agent", None),
                                            ("a_file_as_a_folder", False), ("link_through_a_file", False),
                                            ("link_with_a_slash_after_a_file", False)])
def test_each_folder_and_link_on_the_way_is_judged(shared, case, runs):
    program, agent = shared.program, other_user()
    link = shared.root / "claude"
    if case == "closed_folder":
        shared.folder.chmod(0o700)
    elif case == "link_into_a_closed_folder":
        link.symlink_to(program)
        shared.folder.chmod(0o700)
        program = link
    elif case == "relative_link":
        link.symlink_to(Path("bin") / ".." / "bin" / "claude")
        program = link
    elif case == "missing":
        program = shared.folder / "no-such-file"
    elif case == "dangling_link":
        link.symlink_to(shared.root / "gone")
        program = link
    elif case == "a_folder":
        program = shared.folder
    elif case == "link_loop":
        link.symlink_to(link)
        program = link
    elif case == "a_file_as_a_folder":
        program = program / ".." / "claude"
    elif case.startswith("link_"):        # the kernel wants a folder before "/.." and before a final "/"
        link.symlink_to("bin/claude/../claude" if case == "link_through_a_file" else "bin/claude/")
        program = link
    else:
        agent = other_user(uid=0)             # mode bits do not limit root

    assert agent_can_run(program, agent) is runs


@pytest.mark.invariant
@pytest.mark.parametrize("case", ["acl_on_the_file", "acl_on_a_folder", "attributes_unreadable", "controller_cannot_search"])
def test_evidence_that_mode_bits_cannot_settle_is_unknown(shared, monkeypatch, case):
    if case == "controller_cannot_search":
        if os.geteuid() == 0:
            pytest.skip("root can read everywhere")
        shared.folder.chmod(0o011)       # the agent user may search it; the owner, who runs this, may not
    else:
        marked = shared.program if case == "acl_on_the_file" else shared.root

        def attributes(path, *args, **kwargs):
            if case == "attributes_unreadable":
                raise OSError("not supported")
            return ["system.posix_acl_access"] if Path(path) == marked else []

        monkeypatch.setattr(reader.os, "listxattr", attributes)

    try:
        assert agent_can_run(shared.program, other_user()) is None
    finally:
        shared.folder.chmod(0o755)


@pytest.mark.invariant
@pytest.mark.parametrize(("case", "runs"), [("noexec", False), ("flags_unreadable", None)])
def test_a_mount_that_forbids_programs_is_not_runnable(shared, monkeypatch, case, runs):
    def flags(path):
        if case == "flags_unreadable":
            raise OSError("not supported")
        return SimpleNamespace(f_flag=os.ST_NOEXEC if Path(path) == shared.program else 0)

    monkeypatch.setattr(reader.os, "statvfs", flags)

    assert agent_can_run(shared.program, other_user()) is runs
