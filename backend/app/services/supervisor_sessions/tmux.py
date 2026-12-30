"""Keep managed panes distinct from legacy tmux targets."""

from collections.abc import Mapping
from pathlib import Path
import subprocess

SUPERVISOR_SESSION_PREFIX = "synth-supervisor-"
SUPERVISOR_SOCKET_OPTION = "--supervisor-server"
# tmux prints this only when the socket file refuses connections: the server exited with its last
# session and left the file behind (#2509). A missing file or any other error takes the probe path.
_NO_SERVER = "no server running on "


def supervisor_tmux_command() -> tuple[str, str]:
    # Only the agent-tmux wrapper interprets this option. Never retry on its default server.
    return ("tmux", SUPERVISOR_SOCKET_OPTION)


def is_supervisor_session(session: Mapping[str, object]) -> bool:
    name = session.get("session_name")
    return session.get("supervisor") is True or (
        isinstance(name, str) and name.startswith(SUPERVISOR_SESSION_PREFIX)
    )


class PaneProbe:
    """Observe the managed server without accepting a caller-supplied target."""

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [*supervisor_tmux_command(), *args], capture_output=True, text=True, timeout=5,
            )
        except subprocess.SubprocessError as exc:
            raise OSError("Supervisor tmux observation failed") from exc

    def panes(self) -> dict[str, list[tuple[str, int]]]:
        result = self._run("list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}")
        if result.returncode:
            if result.stderr.startswith(_NO_SERVER):
                return {}
            socket = self._run("--probe-socket-state")
            if socket.returncode == 0 and socket.stdout.strip() == "absent":
                return {}
            raise OSError("Supervisor tmux observation failed")

        panes: dict[str, list[tuple[str, int]]] = {}
        for line in result.stdout.splitlines():
            name, *identity = line.split("\t")
            if not name.startswith(SUPERVISOR_SESSION_PREFIX):
                continue
            if len(identity) != 2 or not identity[0].startswith("%") or not identity[1].isdigit():
                raise OSError("Invalid Supervisor pane observation")
            panes.setdefault(name, []).append((identity[0], int(identity[1])))
        return panes

    def capture(self, pane_id: str) -> str | None:
        result = self._run("capture-pane", "-p", "-t", pane_id)
        return result.stdout if result.returncode == 0 else None

    def boot_id(self) -> str:
        value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if not value:
            raise OSError("Supervisor boot identity unavailable")
        return value

    def process_matches(self, pid: int, start_time: str) -> bool:
        from app.utils.peer_process import pane_is_alive_strict

        matches = pane_is_alive_strict(pid, start_time)
        if matches is None:
            raise OSError("Supervisor process identity unavailable")
        return matches
