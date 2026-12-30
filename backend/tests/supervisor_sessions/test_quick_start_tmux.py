"""#3547: a quick start installation runs its Supervisors on a tmux server of its own, with the distribution's tmux.

HOME, the default tmux folder and every socket are in a new folder of the test. Nothing here can reach another server.
"""

import asyncio
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from app.services.agent_bridge import discovery, spawn
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.services.providers.base import SpawnCommandOptions
from app.services.supervisor_sessions import pane_tmux, tmux

HELPER = Path(__file__).resolve().parents[3] / "scripts" / "supervisor-tmux.py"
NAME = "synth-supervisor-7-8"
PLAIN = "echo 'usage: tmux [-2CDlNuVv] [-c shell-command]' >&2; exit 1"
needs_tmux = pytest.mark.skipif(shutil.which("tmux", path=os.defpath) is None, reason="needs the system's tmux")
_ECHO = """import os, tty
tty.setraw(0)
os.write(1, b'fixture ready ')
while data := os.read(0, 4096):
    os.write(1, data)
"""


def ask(found, *args):
    """What every caller does: the command of this installation with tmux arguments."""
    return subprocess.run([*tmux.supervisor_tmux_command(found), *args], capture_output=True, text=True, timeout=10)


@pytest.fixture
def install(monkeypatch):
    """Make an installation of this user. The first one is the current one."""
    made = []
    with tempfile.TemporaryDirectory(prefix="sc-quick-", dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        monkeypatch.setenv("TMUX_TMPDIR", home)
        monkeypatch.setenv("PATH", os.defpath)

        def make(name="one", mode="quick_start", errors=()):
            place = Path(home, name)
            found = LayoutResult(InstallationLayout(
                mode=mode, controller_user="controller", agent_user="agent", shared_group=None, install_root=place,
                state_dir=place / "state", work_root=place, controller_unit=None, tmux_unit=None, wsl=False,
            ), "file", None, list(errors))
            made.append(found)
            monkeypatch.setattr(tmux, "load_layout", lambda: made[0])
            return found

        yield make
        for found in made:  # a server ends with its last session
            if found.layout.mode == "quick_start" and not found.errors:
                for session in ask(found, "list-sessions", "-F", "#{session_name}").stdout.split():
                    ask(found, "kill-session", "-t", f"={session}")


@pytest.fixture
def program(monkeypatch, tmp_path):
    """Put a small script in the place of tmux. It answers the option, and prints the arguments of any other call."""
    def write(answer):
        script = tmp_path / "bin" / "tmux"
        script.parent.mkdir(exist_ok=True)
        script.write_text(f'#!/bin/sh\nif [ "$1" = --supervisor-server ]; then\n{answer}\nfi\necho "ran $*"\n')
        script.chmod(0o700)
        monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.defpath}")
    return write


def start(monkeypatch, tmp_path, name=NAME):
    provider = SimpleNamespace(
        id="codex-cli", display_name="Test process", is_process_match=lambda command, pid: True,
        build_spawn_command=lambda options: [sys.executable, "-c", _ECHO], build_spawn_env=lambda options: {},
    )
    for module in (spawn, discovery):  # the suite has doubles there
        monkeypatch.setattr(module, "subprocess", subprocess)
    monkeypatch.setattr(spawn, "get_provider", lambda name: provider)
    monkeypatch.setattr(discovery, "get_providers", lambda: [provider])
    monkeypatch.setattr(discovery, "_team_context_for_session", lambda *args: {})
    options = SpawnCommandOptions(directory=str(tmp_path), mode="plain")
    return spawn.spawn_session("codex-cli", options, session_name=name, supervisor=True)


async def shows(pane, text):
    deadline = time.monotonic() + 10
    while text not in (tmux.PaneProbe().capture(pane) or ""):
        assert time.monotonic() < deadline, f"the pane never showed {text!r}"
        await asyncio.sleep(0.02)


@needs_tmux
@pytest.mark.asyncio
async def test_start_read_type_and_stop_with_the_plain_tmux(install, monkeypatch, tmp_path):
    socket = install().layout.supervisor_tmux_socket
    kept = {"HTTPS_PROXY": "fixture"}
    dropped = ("OPERATOR_TOKEN", "github_token", "SYNTH_CITY_FIXTURE_TOKEN", "TMUX_PANE")
    for name, value in {**kept, **dict.fromkeys(dropped, "fixture")}.items():
        monkeypatch.setenv(name, value)
    assert tmux.supervisor_tmux_problem() is None and tmux.PaneProbe().panes() == {}
    assert not socket.parent.exists()  # a question makes nothing
    # The Codex Mail check needs the exit code of its command.
    assert ask(None, "start-server", ";", "run-shell", "exit 10").returncode == 10

    started = start(monkeypatch, tmp_path)
    pane = started["pane_id"]
    assert tmux.supervisor_tmux_problem() is None
    assert ask(None, "display-message", "-p", "#{socket_path}").stdout.strip() == str(socket)
    assert socket.parent.stat().st_mode & 0o777 == 0o700
    assert not list(Path(os.environ["TMUX_TMPDIR"]).glob("tmux-*"))  # no default server
    await shows(pane, "fixture ready")
    bound = pane_tmux.BoundPane(1, pane, started["pane_pid"])
    await pane_tmux.send_input(pane_tmux.SupervisorTmux(), bound, [("text", "typed words")])
    await shows(pane, "typed words")
    variables = {line.partition("=")[0] for line in ask(None, "show-environment", "-g").stdout.splitlines()}
    assert variables >= {"PATH", "HOME", *kept} and variables.isdisjoint({*dropped, "TMUX"})

    # A new controller finds it, and the server is no child of the one that started it.
    assert tmux.PaneProbe().panes() == {NAME: [(pane, started["pane_pid"])]}
    assert [found["session_name"] for found in discovery.discover_agent_sessions(supervisor_server=True)] == [NAME]
    server = int(ask(None, "display-message", "-p", "#{pid}").stdout)
    assert os.getsid(server) == server != os.getsid(0)

    assert spawn.kill_session(NAME, supervisor=True) == {"killed": True}
    deadline = time.monotonic() + 10
    while ask(None, "--probe-socket-state").stdout.strip() != "absent":
        assert time.monotonic() < deadline, "the server did not end with its last session"
        await asyncio.sleep(0.02)
    assert tmux.PaneProbe().panes() == {}


@needs_tmux
def test_two_installations_of_one_user_do_not_share_a_server(install, monkeypatch, tmp_path):
    first, second = install("one"), install("two")
    start(monkeypatch, tmp_path)
    assert first.layout.supervisor_tmux_socket != second.layout.supervisor_tmux_socket
    assert ask(first, "has-session", "-t", f"={NAME}").returncode == 0
    assert ask(second, "--probe-socket-state").stdout == "absent\n"
    link = Path(os.environ["HOME"], "link")
    link.symlink_to(first.layout.install_root)
    same = first.layout.model_copy(update={"install_root": link, "state_dir": link / "state"})
    assert same.supervisor_tmux_socket == first.layout.supervisor_tmux_socket


@pytest.mark.parametrize("answer,problem", [
    (PLAIN, None), ("echo absent; exit", None), ("echo present; exit", None),
    *((unclear, "supervisor_tmux_unavailable") for unclear in (
        "exit 1", "echo 'error connecting to /fixture (Permission denied)' >&2; exit 1", "echo unrecognized; exit")),
])
def test_only_a_plain_tmux_gets_the_own_server(install, program, answer, problem):
    found = install()
    program(answer)
    assert tmux.supervisor_tmux_problem() == problem
    used = ask(found, "start-server")
    assert ("-S" in used.stdout) == (answer == PLAIN)
    assert found.layout.supervisor_tmux_socket.parent.exists() == (answer == PLAIN)


@pytest.mark.parametrize("mode,errors", [("dedicated", ()), ("quick_start", ("layout: unreadable",))])
@pytest.mark.parametrize("answer,problem", [
    ((0, "absent\n", ""), None), ((0, "present\n", ""), None),
    ((1, "", "usage: tmux [-2CDlNuVv]\n"), "supervisor_tmux_wrapper_missing"),
    (FileNotFoundError(), "supervisor_tmux_wrapper_missing"),
    ((1, "", "agent-tmux: refusing an overridden Supervisor socket\n"), "supervisor_tmux_unavailable"),
    ((0, "", ""), "supervisor_tmux_unavailable"), (PermissionError(), "supervisor_tmux_unavailable"),
    (subprocess.TimeoutExpired("fixture", 5, stderr=b"usage: tmux "), "supervisor_tmux_unavailable"),
])
def test_dedicated_and_unreadable_layouts_never_leave_the_wrapper(install, monkeypatch, mode, errors, answer, problem):
    install(mode=mode, errors=errors)
    calls = []

    def run(argv, **options):
        calls.append(argv)
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, *answer)

    monkeypatch.setattr(tmux.subprocess, "run", run)
    assert tmux.supervisor_tmux_problem() == problem
    assert calls == [["tmux", "--supervisor-server", "--probe-socket-state"]]
    assert not Path(os.environ["HOME"], ".albiex-synth-city").exists()


@pytest.mark.parametrize("args", [
    ["-S", "/fixture", "list-panes"], ["-S/fixture", "list-panes"], ["-vS", "/fixture", "list-panes"],
    ["-L", "other", "list-panes"], ["-Lother", "--probe-socket-state"],
])
def test_another_socket_is_refused(install, program, args):
    found = install()
    program(PLAIN)
    refused = ask(found, *args)
    assert (refused.returncode, refused.stdout) == (1, "") and refused.stderr.startswith("supervisor-tmux: refusing ")
    # The same letters behind a command belong to the command.
    allowed = ask(found, "capture-pane", "-p", "-S", "-5")
    assert allowed.stdout == f"ran -f /dev/null -S {found.layout.supervisor_tmux_socket} capture-pane -p -S -5\n"


@pytest.mark.parametrize("command", ["kill-ser", "kill-serv", "kill-serve", "kill-server"])
@pytest.mark.parametrize("prefix", [(), ("list-panes", ";"), ("list-panes", "\\;"), ("list-panes;",)])
def test_kill_server_is_refused(install, program, command, prefix):
    found = install()
    program(PLAIN)

    refused = ask(found, *prefix, command)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "refusing kill-server" in refused.stderr


@pytest.mark.parametrize("command", ["kill-ses", "kill-sess", "kill-sessi", "kill-sessio", "kill-session"])
def test_kill_session_is_allowed(install, program, command):
    found = install()
    program(PLAIN)
    args = ("list-panes", ";", command, "-t", "fixture")

    allowed = ask(found, *args)

    assert allowed.returncode == 0
    assert allowed.stdout == f"ran -f /dev/null -S {found.layout.supervisor_tmux_socket} {' '.join(args)}\n"


@pytest.mark.parametrize("damage", ["open folder", "linked folder", "linked socket", "socket is a file", "long path"])
def test_a_place_that_is_not_private_is_refused(install, program, monkeypatch, damage):
    found = install()
    program(PLAIN)
    if damage == "long path":
        monkeypatch.setenv("HOME", os.path.join(os.environ["HOME"], "x" * 70))
    socket = found.layout.supervisor_tmux_socket
    if damage != "long path":
        socket.parent.mkdir(parents=True, mode=0o700)
        elsewhere = Path(os.environ["HOME"], "elsewhere")
        if damage == "open folder":
            socket.parent.chmod(0o750)
        elif damage == "linked folder":
            socket.parent.rename(elsewhere)
            socket.parent.symlink_to(elsewhere)
        elif damage == "linked socket":
            socket.symlink_to(elsewhere)
        else:
            socket.touch()
    assert tmux.supervisor_tmux_problem() == "supervisor_tmux_unavailable"
    started = ask(found, "new-session", "-d")
    assert (started.returncode, started.stdout) == (1, "") and started.stderr.startswith("supervisor-tmux: the ")


def test_a_folder_or_socket_of_someone_else_is_refused(install, monkeypatch):
    helper = runpy.run_path(str(HELPER))
    socket = install().layout.supervisor_tmux_socket
    socket.parent.mkdir(parents=True, mode=0o700)
    with helper["socket"].socket(helper["socket"].AF_UNIX) as server:
        server.bind(str(socket))
        server.listen()
        assert helper["folder_is_private"](str(socket.parent)) and helper["socket_state"](str(socket)) == "present"
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # now both belong to another user
        assert not helper["folder_is_private"](str(socket.parent)) and helper["socket_state"](str(socket)) is None


def test_a_tmux_that_answers_too_late_is_not_a_plain_one(monkeypatch):
    def late(argv, **options):
        raise subprocess.TimeoutExpired(argv, options["timeout"], stderr=b"usage: tmux [-2CDlNuVv]\n")

    monkeypatch.setattr(subprocess, "run", late)
    assert not runpy.run_path(str(HELPER))["is_plain"]("tmux")
