"""Private tmux server for the S0 spike (throwaway).

Every tmux call goes to a server named ``spike-<random>`` with no user config,
and with TMUX/TMUX_PANE removed from the environment, so nothing here can reach
the factory's agent server or the caller's own tmux server.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

TMUX = "/usr/bin/tmux"
HERE = Path(__file__).resolve().parent


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env["TERM"] = "xterm-256color"
    return env


class Server:
    """One private tmux server. Kill it only through ``kill()``."""

    def __init__(self, name: str | None = None) -> None:
        resolved = shutil.which("tmux")
        assert resolved and os.path.realpath(resolved) == os.path.realpath(TMUX), (
            f"tmux resolves to {resolved}, not {TMUX}: refusing (agent-tmux wrapper?)"
        )
        self.name = name or f"spike-{uuid.uuid4().hex[:12]}"
        assert self.name.startswith("spike-")
        self.env = clean_env()
        assert "TMUX" not in self.env and "TMUX_PANE" not in self.env
        self.argv0 = [TMUX, "-L", self.name, "-f", "/dev/null"]

    def tmux(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(
            [*self.argv0, *args],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
        if check and r.returncode != 0:
            raise RuntimeError(f"tmux {args!r}: {r.stderr.decode(errors='replace').strip()}")
        return r.stdout.decode(errors="replace")

    def socket_path(self) -> str:
        return self.tmux("display-message", "-p", "#{socket_path}").strip()

    def new_session(self, name: str, cmd: str, width: int = 80, height: int = 24) -> str:
        self.tmux("new-session", "-d", "-s", name, "-x", str(width), "-y", str(height), cmd)
        return self.tmux("display-message", "-p", "-t", f"{name}:", "#{pane_id}").strip()

    def split(self, session: str, cmd: str) -> str:
        return self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"{session}:", cmd).strip()

    def kill(self) -> None:
        self.tmux("kill-server", check=False)

    # --- observation -------------------------------------------------------

    def pane_text(self, pane_id: str) -> str:
        return self.tmux("capture-pane", "-p", "-t", pane_id, "-S", "-")

    def pane_styled(self, pane_id: str) -> str:
        return self.tmux("capture-pane", "-p", "-e", "-t", pane_id)

    def fmt(self, pane_id: str, fmt: str) -> str:
        return self.tmux("display-message", "-p", "-t", pane_id, fmt).strip()

    def server_state(self) -> dict[str, str]:
        """Everything a confinement escape could change, except pane contents."""
        keys = self.tmux("list-keys")
        return {
            "sessions": self.tmux("list-sessions", "-F", "#{session_id} #{session_name} #{session_windows} #{session_attached}"),
            "windows": self.tmux(
                "list-windows", "-a", "-F",
                "#{window_id} #{session_name}:#{window_index} #{window_name} active=#{window_active} "
                "#{window_width}x#{window_height} #{window_layout} zoom=#{window_zoomed_flag}",
            ),
            "panes": self.tmux(
                "list-panes", "-a", "-F",
                "#{pane_id} #{session_name}:#{window_index}.#{pane_index} active=#{pane_active} "
                "#{pane_width}x#{pane_height} pid=#{pane_pid} mode=#{pane_in_mode} dead=#{pane_dead} "
                "pipe=#{pane_pipe} sync=#{pane_synchronized} title=#{pane_title}",
            ),
            "clients": self.tmux("list-clients", "-F", "#{client_name} #{client_session}"),
            "buffers": self.tmux("list-buffers", "-F", "#{buffer_name} #{buffer_size}"),
            "options_server": self.tmux("show-options", "-s"),
            "options_global": self.tmux("show-options", "-g"),
            "options_window": self.tmux("show-options", "-gw"),
            "environment": self.tmux("show-environment", "-g"),
            "keys_sha256": hashlib.sha256(keys.encode()).hexdigest(),
        }


def recorder_cmd(log: Path) -> str:
    """A pane program that records every input byte and prints nothing."""
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(HERE / 'recorder.py'))} {shlex.quote(str(log))}"


def wait_stable(path: Path, quiet: float = 0.25, limit: float = 30.0) -> None:
    """Wait until a file has stopped growing for ``quiet`` seconds."""
    end = time.monotonic() + limit
    last, since = -1, time.monotonic()
    while time.monotonic() < end:
        size = path.stat().st_size if path.exists() else 0
        if size != last:
            last, since = size, time.monotonic()
        elif time.monotonic() - since >= quiet:
            return
        time.sleep(0.05)
