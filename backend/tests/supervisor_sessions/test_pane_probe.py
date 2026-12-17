"""#2509: a Supervisor tmux server that exited with its last session is no sessions, not an error."""

import subprocess

import pytest

from app.services.supervisor_sessions import tmux
from app.services.supervisor_sessions.tmux import PaneProbe

STALE = "no server running on /fixture/tmux-supervisor.sock\n"
DENIED = "error connecting to /fixture/tmux-supervisor.sock (Permission denied)\n"
REFUSED = "agent-tmux: refusing an overridden Supervisor socket\n"


def fake_tmux(monkeypatch, *, list_stderr, probe=None):
    calls = []

    def run(command, **_kwargs):
        args = tuple(command[2:])
        calls.append(args)
        if args[0] == "list-panes":
            return subprocess.CompletedProcess(command, 1, "", list_stderr)
        assert args == ("--probe-socket-state",)
        assert probe is not None, "the probe must not run"
        return subprocess.CompletedProcess(command, probe[0], probe[1], "")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    return calls


def test_a_stale_socket_with_no_server_is_no_sessions(monkeypatch):
    calls = fake_tmux(monkeypatch, list_stderr=STALE)
    assert PaneProbe().panes() == {}
    assert [call[0] for call in calls] == ["list-panes"]


@pytest.mark.parametrize("stderr", [DENIED, REFUSED, "", "list-panes: unknown failure\n"])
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
