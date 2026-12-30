"""A Supervisor tmux server without sessions is no sessions, not an error.

It exited with its last session (#2509), or it runs on without one, as `tmux -D` does (#3570).
"""

import subprocess
import sys
import time

import pytest

from app.services.supervisor_sessions import tmux
from app.services.supervisor_sessions.tmux import PaneProbe

STALE = "no server running on /fixture/tmux-supervisor.sock\n"
DENIED = "error connecting to /fixture/tmux-supervisor.sock (Permission denied)\n"
REFUSED = "agent-tmux: refusing an overridden Supervisor socket\n"
EMPTY = "no current target\n"


def fake_tmux(monkeypatch, *, list_stderr, probe=None, sessions=None):
    calls = []

    def run(command, **_kwargs):
        args = tuple(command[2:])
        calls.append(args)
        if args[0] == "list-panes":
            return subprocess.CompletedProcess(command, 1, "", list_stderr)
        if args[0] == "list-sessions":
            assert sessions is not None, "the sessions must not be asked for"
            if isinstance(sessions, Exception):
                raise sessions
            return subprocess.CompletedProcess(command, *sessions)
        assert args == ("--probe-socket-state",)
        assert probe is not None, "the probe must not run"
        return subprocess.CompletedProcess(command, probe[0], probe[1], "")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    return calls


def test_a_stale_socket_with_no_server_is_no_sessions(monkeypatch):
    calls = fake_tmux(monkeypatch, list_stderr=STALE)
    assert PaneProbe().panes() == {}
    assert [call[0] for call in calls] == ["list-panes"]


@pytest.mark.parametrize("stderr", [DENIED, REFUSED, "", "list-panes: unknown failure\n", f"fixture: {EMPTY}"])
def test_any_other_failure_with_a_present_socket_fails_closed(monkeypatch, stderr):
    calls = fake_tmux(monkeypatch, list_stderr=stderr, probe=(0, "present\n"))
    with pytest.raises(OSError):
        PaneProbe().panes()
    assert [call[0] for call in calls] == ["list-panes", "--probe-socket-state"]


def test_an_unknown_probe_result_fails_closed(monkeypatch):
    fake_tmux(monkeypatch, list_stderr=DENIED, probe=(1, ""))
    with pytest.raises(OSError):
        PaneProbe().panes()


def test_an_absent_socket_is_still_no_sessions(monkeypatch):
    fake_tmux(monkeypatch, list_stderr=DENIED, probe=(0, "absent\n"))
    assert PaneProbe().panes() == {}


def test_a_running_server_without_sessions_is_no_sessions(monkeypatch):
    calls = fake_tmux(monkeypatch, list_stderr=EMPTY, sessions=(0, "", ""))
    assert PaneProbe().panes() == {}
    assert [call[0] for call in calls] == ["list-panes", "list-sessions"]


@pytest.mark.parametrize("sessions", [
    (0, "$1\n", ""),
    (0, "", "fixture warning\n"),
    (1, "", ""),
    (1, "", STALE),
    subprocess.TimeoutExpired("tmux", 5),
], ids=["a session", "a warning", "failed", "server gone", "too late"])
def test_an_empty_server_needs_a_clear_second_answer(monkeypatch, sessions):
    calls = fake_tmux(monkeypatch, list_stderr=EMPTY, sessions=sessions)
    with pytest.raises(OSError):
        PaneProbe().panes()
    assert [call[0] for call in calls] == ["list-panes", "list-sessions"]


def test_a_real_server_that_outlives_its_last_session(private_tmux, monkeypatch):
    """The dedicated factory's unit starts tmux with -D. This server has its own socket in the folder of the test."""
    command, environment = private_tmux
    prefix, variables = command("outlives"), environment()
    monkeypatch.setenv("TMUX_TMPDIR", variables["TMUX_TMPDIR"])
    monkeypatch.setattr(tmux, "supervisor_tmux_command", lambda: prefix)

    def ask(*args):
        return subprocess.run([*prefix, *args], env=variables, capture_output=True, text=True, timeout=5)

    def start(name):
        pane, pid = ask("new-session", "-d", "-s", name, "-P", "-F", "#{pane_id} #{pane_pid}",
                        sys.executable, "-c", "import time; time.sleep(60)").stdout.split()
        return {name: [(pane, int(pid))]}

    server = subprocess.Popen([*prefix, "-D"], env=variables, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while ask("list-sessions").returncode:
            assert time.monotonic() < deadline, "the server did not start"
            time.sleep(0.02)
        for name in ("synth-supervisor-7-8", "synth-supervisor-7-9"):
            assert PaneProbe().panes() == {}
            started = start(name)
            assert PaneProbe().panes() == started
            assert ask("kill-session", "-t", f"={name}").returncode == 0
        assert PaneProbe().panes() == {}
        assert server.poll() is None
        assert ask("display-message", "-p", "#{pid}").stdout.strip() == str(server.pid)
    finally:
        server.terminate()
        server.wait(timeout=10)
