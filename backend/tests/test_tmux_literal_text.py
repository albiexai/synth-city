"""Regression checks for literal text ending in a tmux command separator."""

import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from app.utils.tmux_text import literal_send_commands


@pytest.mark.parametrize(("text", "arguments"), [
    ("a;", [["-l", "a"], ["-H", "3b"]]),
    ("a;;", [["-l", "a"], ["-H", "3b", "3b"]]),
    ("a; b", [["-l", "a; b"]]),
    ("", [["-l", ""]]),
    (";;", [["-H", "3b", "3b"]]),
])
def test_literal_send_commands(text, arguments):
    assert literal_send_commands("%1", text) == [["tmux", "send-keys", "-t", "%1", *args] for args in arguments]


def test_private_tmux_keeps_trailing_semicolon():
    tmux = Path("/usr/bin/tmux")
    if not os.access(tmux, os.X_OK):
        pytest.skip("The system tmux executable is required for the private-server test")
    server = f"literal-{uuid4().hex}"
    with TemporaryDirectory(prefix="tmux-literal-", dir="/tmp") as socket_dir:
        # Use the system binary and an explicit private socket on every call.
        env = {"PATH": os.defpath, "TERM": "xterm", "TMUX_TMPDIR": socket_dir}

        def private_tmux(*args, check=True):
            return subprocess.run(
                [str(tmux), "-L", server, "-f", "/dev/null", *args],
                cwd=socket_dir, env=env, capture_output=True, text=True, timeout=5, check=check,
            )

        try:
            pane = private_tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "fixture", "/bin/cat").stdout.strip()
            assert pane.startswith("%") and pane[1:].isdigit()
            sent = "echo ok;"
            for command in literal_send_commands(pane, sent):
                private_tmux(*command[1:])
            private_tmux("send-keys", "-t", pane, "Enter")

            deadline = time.monotonic() + 2
            while True:
                lines = private_tmux("capture-pane", "-p", "-t", pane).stdout.splitlines()
                if sent in lines or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            assert sent in lines
        finally:
            private_tmux("kill-server", check=False)
