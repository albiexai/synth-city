"""Keep managed panes distinct from legacy tmux targets."""

from collections.abc import Mapping

SUPERVISOR_SESSION_PREFIX = "synth-supervisor-"
SUPERVISOR_SOCKET_OPTION = "--supervisor-server"


def supervisor_tmux_command() -> tuple[str, str]:
    # Only the agent-tmux wrapper interprets this option. Never retry on its default server.
    return ("tmux", SUPERVISOR_SOCKET_OPTION)


def is_supervisor_session(session: Mapping[str, object]) -> bool:
    name = session.get("session_name")
    return session.get("supervisor") is True or (
        isinstance(name, str) and name.startswith(SUPERVISOR_SESSION_PREFIX)
    )
