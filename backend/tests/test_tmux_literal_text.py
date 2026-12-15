"""Regression checks for literal text ending in a tmux command separator."""

import os
import subprocess
import time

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


def test_private_tmux_keeps_trailing_semicolon(private_tmux):
    command, environment = private_tmux
    argv = command("literal")
    env = environment({"PATH": os.defpath, "TERM": "xterm"})

    def run_tmux(*args, check=True):
        return subprocess.run(
            [*argv, *args], cwd=env["TMUX_TMPDIR"], env=env,
            capture_output=True, text=True, timeout=5, check=check,
        )

    try:
        pane = run_tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "fixture", "/bin/cat").stdout.strip()
        assert pane.startswith("%") and pane[1:].isdigit()
        sent = "echo ok;"
        for args in literal_send_commands(pane, sent):
            run_tmux(*args[1:])
        run_tmux("send-keys", "-t", pane, "Enter")

        deadline = time.monotonic() + 2
        while True:
            lines = run_tmux("capture-pane", "-p", "-t", pane).stdout.splitlines()
            if sent in lines or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert sent in lines
    finally:
        run_tmux("kill-server", check=False)
