"""#1069, #2705: the Harnesses status shows the version of the Claude Code that an agent launch starts.

A launch runs plain `claude`, so the pane's PATH decides. The controller proves that PATH only from the shipped tmux
wrapper pair, which it reads and never runs. It reads the version of the first `claude` on that PATH from disk, or uses
its own `--version` result for the same native file. Nothing runs as the agent user. Everything else is unknown.
Every test uses temporary homes and an installed copy of the shipped wrappers, never a real user's home.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import settings
from app.services.claude_install_version import UNKNOWN, UNPROVEN, agent_launch_path, read_launched_claude
from app.utils import path_utils

from tests.test_harness_scope import AGENT, HEADER, client, homes  # noqa: F401  (fixtures)

API = "/api/v1"
CONTROLLER_VERSION = "9.9.9"
UNKNOWN_TEXT = "version unknown (cannot read the agent user's install)"
UNPROVEN_TEXT = "version unknown (cannot determine which Claude Code a launch starts)"
SHIPPED = Path(__file__).resolve().parents[2] / "scripts" / "product-factory"
NO_BIN = "/nonexistent-bin"


def wrapper_pair(root: Path, *dirs, user: str = AGENT) -> Path:
    """The shipped tmux pair, installed with this launch PATH and agent user. Only string literals change."""
    root.mkdir(parents=True, exist_ok=True)
    first, tools, *rest = [str(folder) for folder in dirs] + [NO_BIN] * max(0, 3 - len(dirs))
    source = (SHIPPED / "agent-tmux").read_text(encoding="utf-8")
    for old, new in (("/opt/albiex-synth-city-product/agent-bin:", f"{first}:"),
                     ("/opt/albiex-synth-city-product/tools", tools), (":/usr/bin:/bin", ":" + ":".join(rest)),
                     ('getpwnam("deckproduct")', f'getpwnam("{user}")')):
        assert old in source
        source = source.replace(old, new)
    wrapper, tmux = root / "agent-tmux", root / "tmux"
    wrapper.write_text(source, encoding="utf-8")
    tmux.write_text(f'#!/bin/sh\nexec /usr/bin/sudo -n -u {user} {wrapper} "$@"\n', encoding="utf-8")
    return tmux


def program(path: Path, content: bytes = b"\x7fELF not a real binary\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    return path


def native_install(home: Path, version: str) -> Path:
    """The native installer: ~/.local/bin/claude is a symlink to ~/.local/share/claude/versions/<version>."""
    binary = home / ".local" / "share" / "claude" / "versions" / version
    binary.parent.mkdir(parents=True, exist_ok=True)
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

    def which(name, *args, **kwargs):
        if name == "tmux":
            return homes.tmux and str(homes.tmux)
        return homes.controller_claude if name == "claude" else f"/fake-bin/{name}"

    homes.root = tmp_path / "install"
    homes.tools = homes.root / "tools"
    homes.controller_claude = "/fake-bin/claude"
    homes.launch = launch
    launch(homes.agent / ".npm-global" / "bin", homes.agent / ".local" / "bin", homes.tools)
    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", fake_run)
    homes.executed = executed
    return homes


def fixed_copy(homes) -> Path:
    """The factory's own native copy in its tools folder; the controller's PATH finds the same file."""
    homes.controller_claude = str(program(homes.tools / "claude"))
    return homes.tools / "claude"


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
async def test_the_agent_users_native_version_is_shown_by_default_and_names_its_user(scoped, client):
    native_install(scoped.agent, "2.1.400")

    for status in (await claude_status(client), await listed_claude(client)):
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
        launcher.write_text("#!/bin/sh\n")                                       # a wrapper, not a symlink
    elif case == "dangling":
        launcher.symlink_to(versions / "2.1.400")                                # the target does not exist
    elif case == "outside_shape":
        elsewhere = scoped.agent / "bin-elsewhere"
        elsewhere.write_bytes(b"x")
        launcher.symlink_to(elsewhere)                                           # not under claude/versions
    elif case == "not_a_version":
        (versions / "latest").write_bytes(b"x")
        launcher.symlink_to(versions / "latest")
    else:
        (versions / "2.1.4;rm").write_bytes(b"x")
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
async def test_a_wrapper_script_at_one_prefix_does_not_hide_the_real_launcher_at_the_other(scoped, client):
    """The search goes on past a launcher that is not a symlink: a regular file is not the active install."""
    native_install(scoped.agent, "2.1.400")
    wrapper = scoped.agent / ".npm-global" / "bin" / "claude"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\nexec something\n")

    status = await claude_status(client)

    assert status["version"] == "2.1.400" and status["version_source"] == "native"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_npm_launcher_that_resolves_into_another_package_is_unknown(scoped, client):
    """The launcher must lead into the claude-code package; another package's version says nothing about it."""
    other = scoped.agent / ".npm-global" / "lib" / "node_modules" / "some-other-tool"
    other.mkdir(parents=True)
    (other / "cli.js").write_text("// other\n", encoding="utf-8")
    (other / "package.json").write_text(json.dumps({"name": "some-other-tool", "version": "1.2.3"}), encoding="utf-8")
    launcher = scoped.agent / ".npm-global" / "bin" / "claude"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(Path("..") / "lib" / "node_modules" / "some-other-tool" / "cli.js")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
async def test_a_malformed_package_file_is_unknown(scoped, client):
    launcher = npm_install(scoped.agent, "2.1.350")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text("{not json")

    assert (await claude_status(client))["version_unknown_reason"] == UNKNOWN_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("package_json", ["[]", "5", "null", '"2.1.350"', "true", '["2.1.350"]'])
async def test_a_package_file_that_is_valid_json_but_not_an_object_is_unknown_and_not_an_error(scoped, client, package_json):
    launcher = npm_install(scoped.agent, "2.1.350")
    (launcher.parent.parent / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json").write_text(package_json)

    for status in (await claude_status(client), await listed_claude(client)):      # 200 with the message, never a server error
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
async def test_nothing_is_executed_to_find_the_agent_users_version(scoped, client):
    """The agent user's version comes from disk. The only programs the status code runs are the controller's own."""
    import app.services.claude_install_version as reader

    native_install(scoped.agent, "2.1.400")

    assert (await claude_status(client))["version"] == "2.1.400"
    assert (await listed_claude(client))["version"] == "2.1.400"

    assert scoped.executed, "the controller's own --version still runs, as it always did"
    assert all(argv[0].startswith("/fake-bin/") for argv in scoped.executed)               # only the controller's PATH lookups
    assert [part for argv in scoped.executed for part in argv if str(scoped.agent) in part] == []
    assert not hasattr(reader, "subprocess")                                              # the reader cannot run anything


@pytest.mark.asyncio
async def test_other_providers_are_unchanged(scoped, client):
    native_install(scoped.agent, "2.1.400")

    providers = (await client.get(API + "/providers")).json()["providers"]

    others = [p for p in providers if p["id"] != "claude-code"]
    assert others and all("version_user" not in p and p["version"] in (CONTROLLER_VERSION, None) for p in others)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/providers", "/providers/claude-code/status"])
async def test_a_user_outside_the_allowed_list_is_refused(scoped, client, route):
    response = await client.get(API + route, headers={HEADER: "somebody-else"})

    assert response.status_code == 400, response.text


# ---- the binary that a launch starts (#2705) ---------------------------------------------------------------------------------------


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_fixed_copy_first_on_the_launch_path_wins_over_a_native_copy_in_the_home(scoped, client):
    native = native_install(scoped.agent, "2.1.400")
    fixed = fixed_copy(scoped)
    scoped.launch(scoped.tools, native.parent)

    for status in (await claude_status(client), await listed_claude(client)):
        assert (status["version"], status["version_source"], status["version_path"]) == (CONTROLLER_VERSION, "controller", str(fixed))
        assert status["binary_path"] == str(fixed) and status["installed"] is True
        assert status["version_note"] == (f"The agent user's home has a different Claude Code: {native} (version 2.1.400). "
                                          "A launch does not start it.")


@pytest.mark.asyncio
async def test_only_a_native_copy_is_shown_when_the_launch_path_includes_its_folder(scoped, client):
    native = native_install(scoped.agent, "2.1.400")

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
async def test_an_unreadable_home_never_gives_the_home_version(scoped, client, home_first):
    if os.geteuid() == 0:
        pytest.skip("root can read everywhere")
    native = native_install(scoped.agent, "2.1.400")
    fixed = fixed_copy(scoped)
    scoped.launch(*((native.parent, scoped.tools) if home_first else (scoped.tools, native.parent)))
    local = scoped.agent / ".local"
    local.chmod(0o000)
    try:
        status = await claude_status(client)
    finally:
        local.chmod(0o755)

    expected = (None, None) if home_first else (CONTROLLER_VERSION, str(fixed))
    assert (status["version"], status["version_path"], status["version_note"]) == (*expected, None)


@pytest.mark.asyncio
async def test_a_file_that_is_not_executable_is_passed_over(scoped, client):
    native = native_install(scoped.agent, "2.1.400")
    scoped.launch(scoped.tools, native.parent)
    (scoped.tools).mkdir(parents=True, exist_ok=True)
    (scoped.tools / "claude").write_text("not a program\n")

    status = await claude_status(client)

    assert (status["version"], status["version_path"]) == ("2.1.400", str(native))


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
@pytest.mark.parametrize("case", ["relative_entry", "empty_entry", "folder_not_searchable"])
async def test_a_path_entry_that_cannot_be_judged_hides_every_later_copy(scoped, client, case):
    if case == "folder_not_searchable" and os.geteuid() == 0:
        pytest.skip("root can read everywhere")
    fixed_copy(scoped)
    closed = scoped.root / "closed"
    closed.mkdir()
    scoped.launch({"relative_entry": "bin", "empty_entry": "", "folder_not_searchable": closed}[case], scoped.tools)
    closed.chmod(0o000 if case == "folder_not_searchable" else 0o755)
    try:
        status = await claude_status(client)
    finally:
        closed.chmod(0o755)

    assert (status["version"], status["version_path"]) == (None, None)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_tmux", "tmux_is_a_program", "another_shell", "a_second_command", "sudo_to_another_user",
                                  "no_wrapper", "wrapper_changes_the_path_later", "wrapper_reads_another_user",
                                  "tmux_too_large", "tmux_is_a_fifo", "a_command_after_exec"])
async def test_an_unproven_launch_contract_is_unknown(scoped, client, case):
    native_install(scoped.agent, "2.1.400")
    wrapper, tmux = scoped.root / "agent-tmux", scoped.tmux
    text = tmux.read_text()
    if case == "no_tmux":
        scoped.tmux = None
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
    elif case == "no_wrapper":
        wrapper.rename(scoped.root / "moved")
    elif case == "wrapper_changes_the_path_later":
        source = wrapper.read_text()
        assert "    env = sanitized_env()\n" in source
        wrapper.write_text(source.replace("    env = sanitized_env()\n", "    env = sanitized_env()\n    env['PATH'] = '/x'\n"))
    else:
        wrapper.write_text(wrapper.read_text().replace(f'getpwnam("{AGENT}")', 'getpwnam("somebody")'))

    status = await claude_status(client)

    assert (status["version"], status["version_path"], status["version_note"]) == (None, None, None)
    assert status["version_unknown_reason"] == UNPROVEN_TEXT == UNPROVEN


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


# ---- the reader on its own ---------------------------------------------------------------------------------------------------------


def test_the_reader_returns_the_version_and_its_source(scoped):
    native = native_install(scoped.agent, "2.1.400")

    found = read_launched_claude(scoped.agent, AGENT, str(scoped.tmux), None, None)

    assert (found.version, found.source, found.path) == ("2.1.400", "native", str(native))


def test_the_reader_never_raises_for_a_missing_home(tmp_path):
    tmux = wrapper_pair(tmp_path / "install", tmp_path / "no-such-home" / "bin")

    found = read_launched_claude(tmp_path / "no-such-home", AGENT, str(tmux), None, None)

    assert (found.version, found.source, found.path, found.note) == (None, None, None, None)
