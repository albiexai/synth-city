import os
import pty
import pwd
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.installation import checks, layout as layout_module
from app.services.installation.checks import layout_checks, permissions, resources, secrets_env, services
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult, load_layout
from app.services.supervisor_sessions.tmux import supervisor_tmux_command


@pytest.fixture
def machine(tmp_path, monkeypatch):
    layout = InstallationLayout(
        mode="dedicated", controller_user="controller", agent_user="agent", shared_group="operators",
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit="controller.service", tmux_unit="agent-tmux.service", wsl=False,
    )
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(settings, "harness_agent_user", None)
    return CheckContext(LayoutResult(layout, "file", None, []), settings, datetime.now(UTC), None, True)


async def check(context, check_id):
    [result] = await run_checks(context, ids={check_id})
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("check_id", ["permissions.agent_tmux_sudoers", "permissions.agent_config_helper"])
async def test_sudo_listing_unavailable_is_unknown(machine, monkeypatch, check_id):
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", True)
    calls = []

    async def unavailable(*argv):
        calls.append(argv)
        return None

    monkeypatch.setattr(permissions, "read_command", unavailable)
    result = await check(machine, check_id)

    assert (result.state, calls) == ("unknown", [("sudo", "-n", "-l")])


@pytest.mark.asyncio
async def test_helper_disabled_is_info_not_fail(machine, monkeypatch):
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", False)

    async def forbidden(*argv):
        pytest.fail("A disabled helper must not run a command")

    monkeypatch.setattr(permissions, "read_command", forbidden)
    result = await check(machine, "permissions.agent_config_helper")

    assert result.state == "pass"
    assert result.fix.kind == "info"
    assert result.fix.text == "agent-config helper not enabled; extending it arrives with 5.0"


@pytest.mark.asyncio
@pytest.mark.parametrize(("scoped_default", "extra_rule", "state"), [
    (True, "", "pass"), (False, "", "unknown"), (True, "    (root) NOPASSWD: ALL\n", "fail"),
])
async def test_tmux_sudo_listing_requires_the_scoped_rule(machine, monkeypatch, scoped_default, extra_rule, state):
    wrapper = machine.layout.layout.install_root / "libexec/agent-tmux"

    async def listing(*argv):
        if argv == ("sudo", "--version"):
            assert not extra_rule
            return "Sudo version 1.9.15p5\n"
        assert argv == ("sudo", "-n", "-l")
        defaults = f"Runas and Command-specific defaults:\n    Defaults!{wrapper} !use_pty\n" if scoped_default else ""
        return (
            f"Matching Defaults entries:\n{defaults}"
            f"User controller may run the following commands:\n    (agent) NOPASSWD: {wrapper}\n"
            f"{extra_rule}"
        )

    monkeypatch.setattr(permissions, "read_command", listing)
    result = await check(machine, "permissions.agent_tmux_sudoers")
    assert result.state == state


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["matches", "different-tty", "no-proof", "refused", "unavailable", "wrong-user"])
async def test_sudo_rs_requires_wrapper_terminal_proof(machine, monkeypatch, outcome):
    wrapper = machine.layout.layout.install_root / "libexec/agent-tmux"
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", False)

    async def read(*argv):
        if argv == ("sudo", "--version"):
            return "sudo-rs 0.2.13\n"
        assert argv == ("sudo", "-n", "-l")
        return f"User controller may run the following commands:\n    (agent) NOPASSWD: {wrapper}\n"

    def account(user):
        assert user == "controller"
        return SimpleNamespace(pw_uid=os.getuid() + (outcome == "wrong-user"))

    def run(argv, *, stdin, stdout, stderr, timeout, env):
        if outcome == "wrong-user":
            pytest.fail("The probe must start as the configured controller.")
        assert argv == ("setsid", "--ctty", "--wait", "--", "sudo", "-n", "-u", "agent", "--",
                        str(wrapper), "-V", "--probe-stdin-tty")
        assert stdin == stdout and os.isatty(stdin) and stderr == subprocess.PIPE
        if outcome == "unavailable":
            raise FileNotFoundError("setsid")
        terminal = os.fstat(stdin)
        if outcome == "different-tty":
            master, slave = pty.openpty()
            try:
                terminal = os.fstat(slave)
            finally:
                os.close(slave)
                os.close(master)
        proof = f"agent-tmux-stdin-tty={terminal.st_dev}:{terminal.st_ino}:{terminal.st_rdev}\n".encode("ascii")
        return SimpleNamespace(returncode=int(outcome == "refused"), stderr=b"" if outcome == "no-proof" else proof)

    monkeypatch.setattr(permissions, "read_command", read)
    monkeypatch.setattr(permissions.pwd, "getpwnam", account)
    monkeypatch.setattr(permissions.subprocess, "run", run)
    result = await check(machine, "permissions.agent_tmux_sudoers")

    if outcome == "matches":
        assert result.state == "pass"
        assert result.summary == "sudo-rs does not insert a terminal"
    else:
        assert result.state == "unknown"
        assert result.fix.kind == "info"
        assert "sudo-rs" in result.fix.text
        assert "Checking a setup" in result.fix.text and "docs/features/agent-bridge.md" in result.fix.text


@pytest.mark.asyncio
@pytest.mark.parametrize("uses_wrapper", [True, False])
async def test_dedicated_tmux_refuses_a_different_path(machine, monkeypatch, uses_wrapper):
    wrapper = machine.layout.layout.install_root / "bin/tmux"
    monkeypatch.setattr(checks.shutil, "which", lambda binary: str(wrapper) if uses_wrapper else "/usr/bin/tmux")
    calls = []

    async def read(*argv):
        calls.append(argv)
        return "present" if argv[-1] == "--probe-socket-state" else "$1\n"

    monkeypatch.setattr(checks, "read_command", read)
    row = await check(machine, "permissions.tmux_socket_reachable")

    assert row.state == ("pass" if uses_wrapper else "unknown")
    assert {argv[0] for argv in calls} == ({str(wrapper)} if uses_wrapper else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_uid", [0, 1001, 1002])
async def test_dedicated_user_accounts_must_be_distinct_and_non_root(machine, monkeypatch, agent_uid):
    monkeypatch.setattr(settings, "harness_agent_user", "effective-agent")
    accounts = {"controller": 1001, "effective-agent": agent_uid}
    monkeypatch.setattr(layout_checks.pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=accounts[user]))
    monkeypatch.setattr(layout_checks.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=123))

    result = await check(machine, "layout.users")

    assert result.state == ("pass" if agent_uid == 1002 else "fail")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty home for a real `load_layout`, without a layout file and with the user of this test."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(layout_module, "DEDICATED_LAYOUT_PATH", tmp_path / "system/layout.toml")
    monkeypatch.setattr(layout_module.Path, "home", lambda: home)
    monkeypatch.setattr(layout_module.getpass, "getuser", lambda: pwd.getpwuid(os.getuid()).pw_name)
    monkeypatch.setattr(settings, "installation_layout_path", None)
    return home


@pytest.mark.asyncio
@pytest.mark.parametrize(("folder_mode", "state", "summary"), [
    (None, "pass", "Quick start does not use a workspace root"),
    (0o700, "pass", "Workspace root is usable"),
    (0o500, "fail", "Workspace root permissions do not match the layout"),
])
async def test_a_derived_quick_start_needs_no_workspace_root(machine, home, folder_mode, state, summary):
    if folder_mode is not None:
        (home / "work").mkdir(mode=folder_mode)
    machine.layout = load_layout()
    assert (machine.layout.source, machine.layout.layout.mode) == ("derived", "quick_start")

    result = await check(machine, "layout.work_root")

    assert (result.state, result.severity, result.summary) == (state, "required", summary)
    assert (home / "work").exists() is (folder_mode is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["quick_start", "dedicated"])
async def test_a_workspace_root_from_a_layout_file_must_exist(machine, home, mode):
    user = pwd.getpwuid(os.getuid()).pw_name
    file = home / "layout.toml"
    file.write_text(
        f'mode = "{mode}"\ncontroller_user = "{user}"\nagent_user = "{user}"\nshared_group = "operators"\n'
        f'install_root = "{home}"\nstate_dir = "{home}"\nwork_root = "{home / "work"}"\n'
        'controller_unit = "controller.service"\ntmux_unit = "agent-tmux.service"\n',
        encoding="utf-8",
    )
    machine.layout = load_layout(file)
    assert (machine.layout.source, machine.layout.layout.mode, machine.layout.errors) == ("file", mode, [])

    result = await check(machine, "layout.work_root")

    assert (result.state, result.summary) == ("fail", "The workspace root does not exist")
    assert not (home / "work").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_resources_low_is_warn_not_fail(machine, monkeypatch, tmp_path, readable):
    memory = tmp_path / "meminfo"
    if readable:
        memory.write_text("MemAvailable: 1024 kB\n", encoding="utf-8")
    monkeypatch.setattr(resources, "MEMINFO", memory)
    monkeypatch.setattr(resources.shutil, "disk_usage", lambda path: SimpleNamespace(free=1024))

    mem = await check(machine, "resources.memory")
    disk = await check(machine, "resources.disk")

    assert mem.state == ("warn" if readable else "unknown")
    assert disk.state == "warn"
    assert mem.severity == disk.severity == "recommended"


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "severity"), [("quick_start", "recommended"), ("dedicated", "required")])
async def test_operator_key_severity_by_mode(machine, monkeypatch, mode, severity):
    monkeypatch.setattr(settings, "operator_token", "")
    machine.layout.layout.mode = mode
    result = await check(machine, "users.operator_key_present")
    assert (result.severity, result.state) == (severity, "pass")


@pytest.mark.asyncio
async def test_agent_user_mismatch_warns(machine, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", "different-agent")
    result = await check(machine, "layout.agent_user_consistent")
    assert (result.state, result.severity) == ("warn", "recommended")
    assert result.evidence["effective_agent_user"] == "different-agent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("main_pid", "scope", "capabilities", "state"),
    [
        ("314", "2", 0x80004, "pass"), ("314", "3", 0x80004, "fail"),
        ("314", "2", 0x80000, "fail"), ("314", None, 0x80004, "unknown"),
        ("314", "2", None, "unknown"), ("0", "2", 0x80004, "unknown"),
        (None, "2", 0x80004, "unknown"),
    ],
    ids=["controller-capable", "ptrace-disabled", "missing-capability", "unreadable-policy",
         "unreadable-status", "stopped-controller", "unreadable-unit"],
)
async def test_ptrace_does_not_pass_without_policy_and_capabilities(
    machine, monkeypatch, tmp_path, main_pid, scope, capabilities, state,
):
    proc = tmp_path / "proc"
    caller_status = proc / "self/status"
    caller_status.parent.mkdir(parents=True)
    caller_status.write_text("CapEff:\t0\n", encoding="utf-8")
    controller = proc / "314/status"
    controller.parent.mkdir()
    if capabilities is not None:
        controller.write_text(f"CapEff:\t{capabilities:x}\n", encoding="utf-8")
    policy = tmp_path / "ptrace_scope"
    if scope is not None:
        policy.write_text(scope, encoding="utf-8")

    async def unit(*argv):
        assert argv == ("systemctl", "show", "--property=MainPID", "--", "controller.service")
        return f"MainPID={main_pid}\n" if main_pid is not None else None

    monkeypatch.setattr(permissions, "read_command", unit)
    monkeypatch.setattr(permissions, "PROC_ROOT", proc)
    monkeypatch.setattr(permissions, "PTRACE_SCOPE", policy)
    assert (await check(machine, "permissions.ptrace")).state == state


@pytest.mark.asyncio
@pytest.mark.parametrize(("tmux", "state"), [("active", "pass"), ("inactive", "fail"), (None, "unknown")])
async def test_unavailable_service_state_does_not_pass(machine, monkeypatch, tmux, state):
    async def unit(*argv):
        assert argv[:3] == ("systemctl", "show", "--property=LoadState,ActiveState")
        active = "active" if argv[-1] == "controller.service" else tmux
        return f"LoadState=loaded\nActiveState={active}\n" if active else None

    monkeypatch.setattr(services, "read_command", unit)
    assert (await check(machine, "services.units_active")).state == state


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["existing", "missing", "disappears"])
async def test_database_probe_targets_existing_configured_file(machine, monkeypatch, tmp_path, condition):
    database = tmp_path / "configured fixture.sqlite"
    if condition != "missing":
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE fixture (id INTEGER)")
            connection.commit()
        before = database.read_bytes()
    if condition == "disappears":
        connect = sqlite3.connect

        def lose_file(*args, **kwargs):
            database.unlink()
            return connect(*args, **kwargs)

        monkeypatch.setattr(services.sqlite3, "connect", lose_file)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")
    result = await check(machine, "services.database_writable")
    existing = condition == "existing"
    assert result.state == ("pass" if existing else "unknown")
    assert database.exists() is existing
    if existing:
        assert database.read_bytes() == before


@pytest.mark.asyncio
async def test_database_probe_detects_write_lock(machine, monkeypatch, tmp_path):
    database = tmp_path / "locked.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")
        monkeypatch.setattr(services, "SQLITE_PROBE_TIMEOUT_SECONDS", 0.01)
        result = await check(machine, "services.database_writable")
        assert result.state == "unknown"
    finally:
        connection.rollback()
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("restrictions", "state"), [
    ("mode=ro", "fail"), ("immutable=1", "fail"), ("immutable=true", "fail"),
    ("immutable=ON", "fail"), ("immutable=yes", "fail"), ("immutable=off", "pass"),
    ("nolock=true", "unknown"), ("vfs=unix-none", "unknown"), ("mode=memory", "unknown"),
    ("immutable=maybe", "unknown"), ("mode=rw&mode=rwc", "unknown"),
])
async def test_database_probe_respects_configured_read_only_mode(machine, monkeypatch, tmp_path, restrictions, state):
    database = tmp_path / "read-only.sqlite"
    with closing(sqlite3.connect(database)):
        pass
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database.as_uri()}?{restrictions}&uri=true")
    result = await check(machine, "services.database_writable")
    assert result.state == state


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "state"), [(0o600, "pass"), (0o644, "fail")])
async def test_operator_key_file_checks_mode_without_revealing_value(
    machine, monkeypatch, tmp_path, caplog, mode, state,
):
    settings_file = tmp_path / "fixture.env"
    key = "synthetic-operator-key"
    settings_file.write_text(f"OPERATOR_TOKEN={key}\n", encoding="utf-8")
    settings_file.chmod(mode)
    monkeypatch.setattr(secrets_env, "DOTENV", settings_file)
    monkeypatch.setattr(secrets_env.pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=settings_file.stat().st_uid))

    result = await check(machine, "secrets.operator_key_file")

    assert result.state == state
    assert result.evidence["mode"] == oct(mode)
    assert key not in result.model_dump_json()
    assert key not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("layout_mode", ["dedicated", "quick_start"])
@pytest.mark.parametrize(("mode", "owner_offset", "last_line", "state"), [
    (0o600, 0, "OPERATOR_TOKEN=\n", "pass"),
    (0o644, 0, "OPERATOR_TOKEN=\n", "fail"),
    (0o600, 1, "OPERATOR_TOKEN=\n", "fail"),
    (0o644, 0, "OPERATOR_TOKEN='unfinished\n", "unknown"),
])
async def test_a_later_empty_line_does_not_hide_a_stored_key(
    machine, monkeypatch, tmp_path, layout_mode, mode, owner_offset, last_line, state,
):
    machine.layout.layout.mode = layout_mode
    settings_file = tmp_path / "fixture.env"
    settings_file.write_text(f"OPERATOR_TOKEN=synthetic-operator-key\n{last_line}", encoding="utf-8")
    settings_file.chmod(mode)
    owner = settings_file.stat().st_uid + owner_offset
    monkeypatch.setattr(secrets_env, "DOTENV", settings_file)
    monkeypatch.setattr(secrets_env.pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=owner))

    row = await check(machine, "secrets.operator_key_file")

    assert row.state == state
    assert "synthetic-operator-key" not in row.model_dump_json()
    if state != "unknown":
        assert row.evidence["key_present"] == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize(("file", "state"), [
    ("no key", "pass"), ("absent", "pass"), ("unreadable", "unknown"), ("behind a closed folder", "unknown"),
])
async def test_a_missing_operator_key_passes_only_when_the_file_can_be_checked(
    machine, monkeypatch, tmp_path, file, state,
):
    settings_file = tmp_path / "fixture.env"
    if file != "absent":
        settings_file.write_text("GITHUB_TOKEN=\n", encoding="utf-8")
    machine.dotenv_readable = file == "no key"
    monkeypatch.setattr(secrets_env, "DOTENV", settings_file)
    monkeypatch.setattr(secrets_env.pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=os.getuid()))
    if file == "behind a closed folder":
        def closed(path):
            raise PermissionError(path)

        monkeypatch.setattr(secrets_env.os, "lstat", closed)

    assert (await check(machine, "secrets.operator_key_file")).state == state


@pytest.mark.asyncio
async def test_check_commands_do_not_inherit_secret_variables(monkeypatch):
    monkeypatch.setenv("OPERATOR_TOKEN", "synthetic-operator-key")
    monkeypatch.setenv("OTHER_TOKEN_NAME", "synthetic-operator-key")

    def run(argv, *, env, timeout, **kwargs):
        assert argv == ("sudo", "-n", "-l")
        assert "OPERATOR_TOKEN" not in env and "OTHER_TOKEN_NAME" not in env
        assert 0 < timeout <= 10
        return SimpleNamespace(returncode=0, stdout=b"fixture")

    monkeypatch.setattr(checks.subprocess, "run", run)
    assert await checks.read_command("sudo", "-n", "-l") == "fixture"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,status,sessions,expected", [
    ("dedicated", "present", "$1\n", "pass"),
    ("dedicated", "present", "", "pass"),
    ("dedicated", "present", None, "unknown"),
    ("dedicated", "absent", None, "fail"),
    ("dedicated", None, None, "unknown"),
    ("dedicated", "unrecognized", None, "unknown"),
    ("quick_start", "present", "", "pass"),
    ("quick_start", "absent", None, "pass"),
    ("quick_start", None, None, "unknown"),
])
async def test_tmux_permissions_checks_the_signin_supervisor_socket(
    machine, monkeypatch, mode, status, sessions, expected,
):
    machine.layout.layout.mode = mode
    wrapper = str(machine.layout.layout.install_root / "bin/tmux")
    monkeypatch.setattr(checks.shutil, "which", lambda binary: wrapper)
    calls = []

    async def read(*argv):
        calls.append(argv)
        if argv[-1] == "--probe-socket-state":
            return status
        if argv[0] != wrapper or "--supervisor-server" in argv:
            return sessions
        return "$1\n"

    monkeypatch.setattr(checks, "read_command", read)
    row = await check(machine, "permissions.tmux_socket_reachable")
    assert row.state == expected
    # A quick start asks as its launch does (#3547).
    supervisor = supervisor_tmux_command(machine.layout) if mode == "quick_start" else (wrapper, "--supervisor-server")
    expected_calls = [(wrapper, "list-sessions", "-F", "#{session_id}"), (*supervisor, "--probe-socket-state")]
    if status == "present":
        expected_calls.append((*supervisor, "list-sessions", "-F", "#{session_id}"))
    assert calls == expected_calls


# What a tmux program does when the check asks it for the Supervisor's server, as shell code.
SUPERVISOR_ANSWERS = {
    "plain": "echo 'usage: tmux [-2CDlNuVv] [-c shell-command]' >&2; exit 1",
    "plain, option named first": """printf "tmux: invalid option -- '-'\\nusage: tmux [-2CDlNuVv]\\n" >&2; exit 1""",
    "wrapper, no server": "echo absent",
    "wrapper, server": "echo present",
    "socket refused": "exit 1",
    "socket refused with a reason": "echo 'error connecting to /fixture/socket (Permission denied)' >&2; exit 1",
    "wrapper refuses": "echo 'agent-tmux: refusing an overridden Supervisor socket' >&2; exit 1",
    "usage of another program": "echo 'usage: agent-tmux [options]' >&2; exit 1",
    "usage, but no failure": "echo 'usage: tmux [-2CDlNuVv]' >&2",
    "usage and output": "echo unrecognized; echo 'usage: tmux [-2CDlNuVv]' >&2; exit 1",
    "timeout": "exit 1",
}
ORDINARY_ANSWERS = {
    "reachable": "echo '$1'",
    "refused": "echo 'error connecting to /fixture/socket (Permission denied)' >&2; exit 1",
}
UNVERIFIED = "The Supervisor tmux server could not be verified"
BOTH_REACHABLE = "The ordinary and Supervisor tmux servers are reachable"
ON_LAUNCH = "The Supervisor tmux server is configured to start on launch"
real_run = subprocess.run


def fake_tmux(install_root, monkeypatch, supervisor, ordinary="reachable"):
    """Resolve tmux to a path without a program, and run a small script in its place: these tests start no tmux."""
    (install_root / "bin").mkdir(exist_ok=True)
    tmux, script = str(install_root / "bin/tmux"), install_root / "bin/fixture-program"
    script.write_text(
        f'#!/bin/sh\nif [ "$1" = --supervisor-server ]; then\n{SUPERVISOR_ANSWERS[supervisor]}\n'
        f"else\n{ORDINARY_ANSWERS[ordinary]}\nfi\n", encoding="utf-8")
    script.chmod(0o700)
    (install_root / "path").mkdir(exist_ok=True)
    (install_root / "path/tmux").unlink(missing_ok=True)
    (install_root / "path/tmux").symlink_to(script)

    def run(argv, **options):
        if argv[0] == sys.executable:  # a quick start: the real program of this installation, with the script as tmux
            assert argv[1] == "-I" and argv[2].endswith("/scripts/supervisor-tmux.py")
            return real_run(argv, **options | {"env": {"PATH": f"{install_root / 'path'}{os.pathsep}{os.defpath}"}})
        assert argv[0] == tmux
        if supervisor == "timeout" and argv[1] == "--supervisor-server":
            raise subprocess.TimeoutExpired(argv, options["timeout"], stderr=b"usage: tmux [-2CDlNuVv]\n")
        return real_run((str(script), *argv[1:]), **options)

    monkeypatch.setattr(checks.shutil, "which", lambda binary: tmux)
    monkeypatch.setattr(checks.subprocess, "run", run)


@pytest.mark.asyncio
@pytest.mark.parametrize("supervisor,quick_start,dedicated", [
    ("plain", ("pass", ON_LAUNCH), ("unknown", UNVERIFIED)),
    ("plain, option named first", ("pass", ON_LAUNCH), ("unknown", UNVERIFIED)),
    ("wrapper, no server", ("pass", ON_LAUNCH), ("fail", "The dedicated Supervisor tmux server is not running")),
    ("wrapper, server", ("pass", BOTH_REACHABLE), ("pass", BOTH_REACHABLE)),
    *((name, ("unknown", UNVERIFIED), ("unknown", UNVERIFIED)) for name in (
        "socket refused", "socket refused with a reason", "wrapper refuses", "usage of another program",
        "usage, but no failure", "usage and output", "timeout")),
])
async def test_a_quick_start_has_a_supervisor_server_with_plain_tmux(
    machine, monkeypatch, tmp_path, supervisor, quick_start, dedicated,
):
    fake_tmux(tmp_path, monkeypatch, supervisor)
    for mode, expected in (("quick_start", quick_start), ("dedicated", dedicated)):
        machine.layout.layout.mode = mode
        row = await check(machine, "permissions.tmux_socket_reachable")
        assert (row.state, row.summary) == expected
        assert row.evidence == {}

    # An ordinary server that cannot be reached is never a pass, whatever the program is.
    fake_tmux(tmp_path, monkeypatch, supervisor, ordinary="refused")
    for mode in ("quick_start", "dedicated"):
        machine.layout.layout.mode = mode
        row = await check(machine, "permissions.tmux_socket_reachable")
        assert (row.state, row.summary) == ("unknown", "The tmux server could not be reached")


@pytest.mark.asyncio
async def test_installation_memory_effective_policy(machine, monkeypatch):
    from app.config import Settings
    from app.services import host_settings

    machine.settings = Settings(_env_file=None, github_min_available_memory_mb=3500)
    monkeypatch.setattr(host_settings, "_overrides", {})
    monkeypatch.setattr(resources, "_memory_mib", lambda: 3600)
    result = await check(machine, "resources.memory")
    assert result.state == "pass" and result.evidence["threshold_MiB"] == "3500"
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 4000, "hold_memory": False})
    result = await check(machine, "resources.memory")
    assert result.state == "warn" and result.evidence["threshold_MiB"] == "4000"
    assert result.evidence["hold_new_work"] == "false" and "hold disabled" in result.summary
    monkeypatch.setattr(resources, "_memory_mib", lambda: 4100)
    assert (await check(machine, "resources.memory")).state == "pass"
