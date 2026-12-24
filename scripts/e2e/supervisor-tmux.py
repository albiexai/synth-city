#!/usr/bin/python3
"""The E2E instance's `tmux --supervisor-server` (#2810).

The instance's tmux shim calls this as: supervisor-tmux.py TMUX SOCKET [tmux arguments].
It keeps the contract of scripts/product-factory/agent-tmux for one socket: the one it is given.
It never uses another socket and never uses a default server.
"""
import errno
import os
import runpy
import socket
import stat
import sys
from pathlib import Path

AGENT_TMUX = Path(__file__).resolve().parents[1] / "product-factory" / "agent-tmux"
# The Supervisor pane gets the same base environment as an agent pane, not the backend's settings.
PANE_ENV = {"PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "TMUX_TMPDIR",
            "SYNTH_CITY_URL", "E2E_NO_TMUX"}


def socket_state(path):
    """`absent`, `present`, or None when neither is proved."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return None
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        return None
    # A server that exits with its last session leaves the socket file behind (#2509).
    with socket.socket(socket.AF_UNIX) as probe:
        probe.setblocking(False)
        code = probe.connect_ex(path)
    if code in (errno.ECONNREFUSED, errno.ENOENT):
        return "absent"
    return "present" if code in (0, errno.EAGAIN, errno.EINPROGRESS) else None


def main(argv):
    tmux, path, args = argv[0], argv[1], argv[2:]
    # agent-tmux's own reading of tmux's global options: -S and -L in every spelling. An option
    # after the command name belongs to the command and passes.
    if runpy.run_path(str(AGENT_TMUX))["caller_socket"](args) is not None or os.path.islink(path):
        print("e2e supervisor tmux: refusing an overridden Supervisor socket", file=sys.stderr)
        return 1
    if args == ["--probe-socket-state"]:
        state = socket_state(path)
        if state is None:
            return 1
        print(state)
        return 0
    env = {key: value for key, value in os.environ.items() if key in PANE_ENV or key.startswith("XDG_")}
    os.execve(tmux, ["tmux", "-f", "/dev/null", "-S", path, *args], env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
