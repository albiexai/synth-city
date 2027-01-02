"""PtyRelay.close() must release its stderr stream even when signalling the child fails."""
from app.services.cc_bridge import pty_relay


class _PermissionDeniedProcess:
    """A child owned by another user: signalling it raises PermissionError."""

    def __init__(self):
        self.stderr = _ClosableStream()

    def terminate(self):
        raise PermissionError(1, "Operation not permitted")

    def kill(self):
        raise PermissionError(1, "Operation not permitted")

    def wait(self, timeout=None):
        return 0


class _ClosableStream:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_close_releases_stderr_when_terminate_raises_permission_error():
    relay = pty_relay.PtyRelay("sess:0.0")
    relay.process = _PermissionDeniedProcess()

    relay.close()

    assert relay.process.stderr.closed is True


class _ExitedProcess:
    """A child that is already gone on terminate() but must still be killed and reaped."""

    def __init__(self):
        self.stderr = _ClosableStream()
        self.calls = []

    def terminate(self):
        self.calls.append("terminate")
        raise ProcessLookupError()

    def kill(self):
        self.calls.append("kill")

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        return -9


def test_close_kills_and_reaps_child_after_terminate_fails():
    relay = pty_relay.PtyRelay("sess:0.0")
    relay.process = _ExitedProcess()

    relay.close()

    assert relay.process.calls == ["terminate", "kill", ("wait", 2)]
    assert relay.process.stderr.closed is True


class _KillDeniedProcess(_ExitedProcess):
    def kill(self):
        self.calls.append("kill")
        raise PermissionError(1, "Operation not permitted")


def test_close_logs_warning_when_kill_is_denied(caplog):
    relay = pty_relay.PtyRelay("sess:0.0")
    relay.process = _KillDeniedProcess()

    with caplog.at_level("WARNING"):
        relay.close()

    assert "Could not kill or reap pty child" in caplog.text
    assert relay.process.stderr.closed is True
