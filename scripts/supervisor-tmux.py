#!/usr/bin/python3
"""The Supervisors' tmux server of a quick start installation (#3547).

The controller calls this as: supervisor-tmux.py SOCKET NAMES [tmux arguments].
NAMES is a list with commas: the environment variables that the server must not get.
It keeps the contract of scripts/product-factory/agent-tmux for one socket: the one it is given. It never uses
another socket and never a default server. A tmux that knows --supervisor-server chooses the socket itself.
"""
import errno
import os
import runpy
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

AGENT_TMUX = Path(__file__).resolve().parent / "product-factory" / "agent-tmux"
OPTION = "--supervisor-server"
PROBE = "--probe-socket-state"
SOCKET_PATH_LIMIT = 107  # bytes; what fits in sockaddr_un


def is_plain(tmux):
    """Only tmux's own usage text proves that it does not know the option (#2892)."""
    try:
        answer = subprocess.run([tmux, OPTION, PROBE], stdin=subprocess.DEVNULL, capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    return (answer.returncode == 1 and not answer.stdout
            and any(line.startswith(b"usage: tmux ") for line in answer.stderr.splitlines()))


def folder_is_private(folder):
    """True also when there is no folder yet."""
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700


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


def refuse(reason):
    print(f"supervisor-tmux: {reason}", file=sys.stderr)
    return 1


def main(argv):
    path, dropped, args = argv[0], argv[1].split(","), argv[2:]
    # agent-tmux's own reading of tmux's arguments: -S and -L in every spelling. An option after the
    # command name belongs to the command and passes.
    wrapper = runpy.run_path(str(AGENT_TMUX))
    if wrapper["caller_socket"](args) is not None:
        return refuse("refusing an overridden Supervisor socket")
    commands = wrapper["command_names"](args)
    if any(name.startswith("kill-ser") for name in commands):  # tmux accepts a short form that is clear
        return refuse("refusing kill-server against the Supervisor server")
    tmux = shutil.which("tmux")
    if tmux is None:
        return refuse("tmux is not installed or not in PATH")
    if not is_plain(tmux):
        os.execv(tmux, ["tmux", OPTION, *args])

    if len(os.fsencode(path)) > SOCKET_PATH_LIMIT:
        return refuse("the path of the socket is too long")
    folder = os.path.dirname(path)
    if {"new-session", "start-server"} & set(commands):
        os.makedirs(os.path.dirname(folder), mode=0o700, exist_ok=True)
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass
    state = socket_state(path) if folder_is_private(folder) else None
    if state is None:
        return refuse("the socket or its folder is not private to this user")
    if args == [PROBE]:
        print(state)
        return 0
    env = {name: value for name, value in os.environ.items()
           if name not in dropped and name not in ("TMUX", "TMUX_PANE")
           and not (name.startswith("SYNTH_CITY_") and "TOKEN" in name)}
    # No tmux.conf of the person: the factory reads these screens. The last -S wins, also behind a launcher script.
    os.execve(tmux, ["tmux", "-f", "/dev/null", "-S", path, *args], env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
