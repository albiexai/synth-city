"""Keep managed panes distinct from legacy tmux targets."""

from collections.abc import Mapping
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.installation.layout import LayoutResult

SUPERVISOR_SESSION_PREFIX = "synth-supervisor-"
SUPERVISOR_SOCKET_OPTION = "--supervisor-server"
# tmux prints this only when the socket file refuses connections: the server exited with its last
# session and left the file behind (#2509). A missing file or any other error takes the probe path.
_NO_SERVER = "no server running on "
# What `list-panes -a` prints on a server that runs without sessions, as `tmux -D` does (#3570).
_NO_TARGET = "no current target"
# sudo writes this before the answer of the wrapped tmux when the controller's unit has no CAP_AUDIT_WRITE (#3575).
_AUDIT_WARNING = "sudo: unable to send audit message: Operation not permitted"
_OWN_SERVER = Path(__file__).resolve().parents[4] / "scripts" / "supervisor-tmux.py"
_WRAPPED = ("tmux", SUPERVISOR_SOCKET_OPTION)


def load_layout() -> "LayoutResult":
    from app.services.installation import layout

    return layout.load_layout()


def supervisor_tmux_command(found: "LayoutResult | None" = None) -> tuple[str, ...]:
    """The start of every tmux command for the Supervisors' server. The caller adds the tmux arguments."""
    layout, _, _, errors = found or load_layout()
    # Only the agent-tmux wrapper interprets this option. Never retry on its default server. A layout that cannot
    # be read may be a Dedicated one.
    if errors or layout.mode != "quick_start":
        return _WRAPPED
    from app.config import Settings  # not at the top: the upgrade check must also run with a damaged .env

    # #3547: a quick start has a server of its own. Its panes do not get the controller's settings.
    settings = ",".join(sorted(name for name in os.environ if name.lower() in Settings.model_fields))
    return (sys.executable, "-I", str(_OWN_SERVER), str(layout.supervisor_tmux_socket), settings)


def supervisor_tmux_problem() -> str | None:
    """The code of what stops a Supervisor's start, or None when its server runs or can be started."""
    command = supervisor_tmux_command()
    try:
        answer = subprocess.run([*command, "--probe-socket-state"], capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        return "supervisor_tmux_wrapper_missing" if command == _WRAPPED else "supervisor_tmux_unavailable"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "supervisor_tmux_unavailable"
    if answer.returncode == 0 and answer.stdout.strip() in ("absent", "present"):
        return None
    # Only tmux's own usage text proves that it does not know the option (#2892).
    plain = answer.returncode == 1 and not answer.stdout and any(
        line.startswith("usage: tmux ") for line in answer.stderr.splitlines())
    return "supervisor_tmux_wrapper_missing" if plain and command == _WRAPPED else "supervisor_tmux_unavailable"


def is_supervisor_session(session: Mapping[str, object]) -> bool:
    name = session.get("session_name")
    return session.get("supervisor") is True or (
        isinstance(name, str) and name.startswith(SUPERVISOR_SESSION_PREFIX)
    )


def _tmux_errors(answer: subprocess.CompletedProcess) -> list[str]:
    """The lines on stderr without that one warning. Any other line stays, also one of sudo."""
    return [line for line in answer.stderr.splitlines() if line != _AUDIT_WARNING]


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
            errors = _tmux_errors(result)
            if len(errors) == 1 and errors[0].startswith(_NO_SERVER):
                return {}
            if (result.returncode, result.stdout, errors) == (1, "", [_NO_TARGET]):
                # The text is no proof. Only a clear answer without one session is.
                sessions = self._run("list-sessions", "-F", "#{session_id}")
                if sessions.returncode == 0 and not sessions.stdout and not _tmux_errors(sessions):
                    return {}
                raise OSError("Supervisor tmux observation failed")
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

    def capture_chat(self, pane_id: str) -> str | None:
        result = self._run("display-message", "-p", "-t", pane_id, "#{pane_in_mode}:#{pane_dead}",
                           ";", "capture-pane", "-p", "-e", "-t", pane_id)
        state, separator, screen = result.stdout.partition("\n")
        return screen if result.returncode == 0 and separator and state == "0:0" else None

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
