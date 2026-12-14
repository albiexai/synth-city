"""Run the throwaway fixtures on a private, named tmux server."""

import os
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

TMUX = "/usr/bin/tmux"


def private_environment(directory: Path) -> dict[str, str]:
    return {
        "LC_ALL": "C.UTF-8",
        "PATH": os.defpath,
        "SHELL": "/bin/sh",
        "TERM": "xterm-256color",
        "TMUX_TMPDIR": str(directory),
    }


class Server:
    def __init__(self) -> None:
        if not os.access(TMUX, os.X_OK):
            raise RuntimeError(f"The spike requires the system tmux at {TMUX}")
        self._directory = tempfile.TemporaryDirectory(prefix="spike-tmux-", dir="/tmp")
        self.root = Path(self._directory.name)
        self.name = f"spike-{uuid4().hex}"
        self.env = private_environment(self.root)

    def __enter__(self) -> "Server":
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            self.run("kill-server")
        finally:
            self._directory.cleanup()

    def run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [TMUX, "-L", self.name, "-f", "/dev/null", *args],
            cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
        )

    def tmux(self, *args: str) -> str:
        result = self.run(*args)
        result.check_returncode()
        return result.stdout.decode(errors="replace").strip()

    def new_session(self, name: str) -> str:
        return self.tmux(
            "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", name, "-x", "80", "-y", "24", "/bin/cat", "-",
        )

    def split(self, pane_id: str) -> str:
        return self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", pane_id, "/bin/cat", "-")

    def pane_text(self, pane_id: str) -> str:
        return self.tmux("capture-pane", "-p", "-t", pane_id)

    def pane_layout(self) -> str:
        return self.tmux(
            "list-panes", "-a", "-F",
            "#{session_id} #{window_id} #{pane_id} #{pane_pid} #{pane_active} #{pane_width}x#{pane_height}",
        )
