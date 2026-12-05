"""Read pinned oh-my-pi activity under the current process and session identity."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from app.services.providers.base import ProviderLaunchError, cli_search_path
from app.services.providers.omp_cli import (
    OmpMemberArgv, omp_member_argv, omp_session_directory, omp_session_id, resolve_omp_session,
    verified_omp_tmux_command,
)
from app.utils import peer_process

_PROC = Path("/proc")
_MAX_PROCESSES = 64
_MAX_DEPTH = 6
_MAX_PROC_INPUT = 4096
_MAX_MARKER_BYTES = 16384
_MARKER_EVENTS = {
    ("working", "agent_start"): {"native_turn_started"},
    ("working", "native_progress"): {"native_progress"},
    ("idle", "session_stop"): {"native_turn_completed", "native_turn_interrupted"},
    ("idle", "agent_end"): {"native_turn_completed", "native_turn_interrupted"},
    ("idle", "tool_approval_requested"): {"native_input_requested"},
}
_TITLE = re.compile(r"π ([>!:\u2801-\u28ff])(?: [^\n\r]*)?")


@dataclass(frozen=True)
class OmpProcess:
    pid: int
    start: str
    argv: OmpMemberArgv


def _process_tree(pane_pid: int, pane_start: str):
    """Walk only the controller's bound pane descendants, with lifetime fences."""
    pending: list[tuple[int, str, int | None, int]] = [(pane_pid, pane_start, None, 0)]
    visited: set[int] = set()
    while pending:
        if len(visited) >= _MAX_PROCESSES:
            raise ValueError("oh-my-pi process tree exceeds its bound")
        pid, start, parent, depth = pending.pop()
        if depth > _MAX_DEPTH:
            raise ValueError("oh-my-pi process tree exceeds its depth")
        if pid in visited:
            continue
        visited.add(pid)
        identity = peer_process.read_proc_stat(pid)
        if identity is None or identity[1] != start or (parent is not None and identity[0] != parent):
            continue
        yield pid, start
        children_file = _PROC / str(pid) / "task" / str(pid) / "children"
        with children_file.open() as stream:
            children = stream.read(_MAX_PROC_INPUT + 1)
        if len(children) > _MAX_PROC_INPUT:
            raise ValueError("oh-my-pi child list exceeds its bound")
        for value in children.split():
            child = int(value)
            child_stat = peer_process.read_proc_stat(child)
            if child_stat is not None and child_stat[0] == pid:
                pending.append((child, child_stat[1], pid, depth + 1))


def _known_executables() -> set[Path]:
    executables = set()
    for name in ("bun", "omp"):
        candidate = shutil.which(name, path=cli_search_path())
        if candidate:
            executables.add(Path(candidate).resolve())
    return executables


def _matches(pane_pid: int, pane_start: str) -> list[OmpProcess]:
    executables = _known_executables()
    matches = []
    for pid, start in _process_tree(pane_pid, pane_start):
        argv = omp_member_argv(peer_process.pane_agent_argv(pid, start))
        if argv is None:
            continue
        proc = _PROC / str(pid)
        with (proc / "comm").open() as stream:
            name = stream.read(32).strip()
        if name != "omp" or Path(os.readlink(proc / "exe")).resolve() not in executables:
            continue
        matches.append(OmpProcess(pid, start, argv))
    return matches


def omp_pane_has_member(pid: str) -> bool:
    """Discovery identifies provider processes. Slot ownership uses the separate bound check."""
    try:
        pane_pid = int(pid)
        identity = peer_process.read_proc_stat(pane_pid)
        return bool(identity and len(_matches(pane_pid, identity[1])) == 1)
    except (OSError, ValueError, RuntimeError):
        return False


def omp_registration_matches(pane: peer_process.PeerPane, claimed_pid: int | None,
                             cwd: str, slot_id: int | None) -> bool:
    """The authenticated request's shim must be a child of the exact trusted OMP member."""
    try:
        matches = _matches(pane.pane_pid, pane.pane_proc_start)
        if len(matches) != 1:
            return False
        member = matches[0]
        peer = peer_process.read_proc_stat(pane.peer_pid)
        if peer is None or peer[0] != member.pid or claimed_pid != member.pid or not member.argv.trusted_mail:
            return False
        # The request value is compared as text. Only the verified process directory is used for filesystem access.
        native_cwd = (_PROC / str(member.pid) / "cwd").resolve(strict=True)
        if cwd != str(native_cwd):
            return False
        session_dir = omp_session_directory(str(native_cwd), slot_id)
        native = peer_process.read_proc_stat(member.pid)
        return bool(
            member.argv.session_dir == session_dir
            and native and native[1] == member.start
            and peer_process.pane_is_alive(pane.pane_pid, pane.pane_proc_start)
        )
    except (OSError, ValueError, RuntimeError, ProviderLaunchError):
        return False


def bound_omp_process(pane_pid: int, pane_start: str, slot_id: int, session_id: str | None,
                      cwd: str) -> OmpProcess | None:
    if omp_session_id(session_id) is None:
        return None
    try:
        session_dir = omp_session_directory(cwd, slot_id)
        identity, path = resolve_omp_session(cwd, session_dir, session_id or "")
        matches = _matches(pane_pid, pane_start)
        if len(matches) != 1:
            return None
        member = matches[0]
        if (
            member.argv.session_dir != session_dir
            or member.argv.selector != (str(path) if member.argv.resumed else identity)
            or Path(os.readlink(_PROC / str(member.pid) / "cwd")).resolve() != Path(cwd).resolve()
        ):
            return None
        if not peer_process.pane_is_alive(pane_pid, pane_start):
            return None
        member_stat = peer_process.read_proc_stat(member.pid)
        if member_stat is None or member_stat[1] != member.start:
            return None
        return member
    except (OSError, ValueError, RuntimeError, ProviderLaunchError):
        return None


def omp_title_state(title: str) -> str | None:
    if len(title) > _MAX_PROC_INPUT or (match := _TITLE.fullmatch(title)) is None:
        return None
    return {">": "idle", "!": "waiting_input"}.get(match[1], "working")


def observe_omp_pane(pane_pid: int, pane_start: str, slot_id: int, session_id: str | None,
                     cwd: str, target: str | None) -> tuple[str | None, str]:
    if not target:
        return None, "observation_unavailable"
    before = bound_omp_process(pane_pid, pane_start, slot_id, session_id, cwd)
    if before is None:
        return None, "native_identity_mismatch"
    try:
        result = subprocess.run(
            [*verified_omp_tmux_command(), "display-message", "-p", "-t", target, "#{pane_pid}\t#{pane_title}"],
            check=False, capture_output=True, text=True, timeout=0.5,
        )
        reported_pid, separator, title = result.stdout.rstrip("\n").partition("\t")
        if result.returncode or not separator or reported_pid != str(pane_pid):
            return None, "observation_unavailable"
        if bound_omp_process(pane_pid, pane_start, slot_id, session_id, cwd) != before:
            return None, "binding_changed"
        state = omp_title_state(title)
        return state, "native_pane_title" if state else "observation_unavailable"
    except (OSError, subprocess.SubprocessError, UnicodeError, ProviderLaunchError):
        return None, "observation_unavailable"


def _read_marker(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Unsafe oh-my-pi activity file")
        data = stream.read(_MAX_MARKER_BYTES + 1)
    if len(data) > _MAX_MARKER_BYTES:
        raise ValueError("Oversized oh-my-pi activity file")
    return data


def observe_omp_extension(pane_pid: int, pane_start: str, slot_id: int, session_id: str,
                          cwd: str, native_pid: int | None, now: datetime,
                          registered_at: datetime | None) -> tuple[str, str, datetime, str, str] | None:
    if native_pid is None or registered_at is None:
        return None
    try:
        member = bound_omp_process(pane_pid, pane_start, slot_id, session_id, cwd)
        if member is None or member.pid != native_pid or not member.argv.trusted_mail:
            return None
        _, path = resolve_omp_session(cwd, member.argv.session_dir, member.argv.selector)
        marker = path.with_name(f".deck-native-{pane_pid}-{pane_start}.json")
        raw = _read_marker(marker)
        value = json.loads(raw)
        header = value["session_header"]
        if (
            type(value["version"]) is not int or value["version"] != 1
            or value["pane"] != {"pid": pane_pid, "start": pane_start}
            or value["native"] != {"pid": member.pid, "start": member.start}
            or value["session_id"] != session_id or value["session_file"] != str(path)
            or Path(value["cwd"]).resolve(strict=True) != Path(cwd).resolve(strict=True)
            or header["type"] != "session" or type(header["version"]) is not int or header["version"] != 3
            or header["id"] != session_id or Path(header["cwd"]).resolve(strict=True) != Path(cwd).resolve(strict=True)
        ):
            return None
        state, source, reason = value["state"], value["event_source"], value["reason"]
        if reason not in _MARKER_EVENTS.get((state, source), ()):
            return None
        event_id = value["event_id"]
        observed_at = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        attested_at = datetime.fromisoformat(value["attested_at"].replace("Z", "+00:00"))
        registered_at = registered_at.replace(tzinfo=now.tzinfo) if registered_at.tzinfo is None else registered_at
        if (
            str(UUID(event_id)) != event_id or not registered_at <= observed_at <= attested_at
            or attested_at > now + timedelta(seconds=5)
        ):
            return None
        sdk_idle = source in {"session_stop", "agent_end"} and value["attestation_source"] == "sdk_idle"
        timestamp = attested_at if sdk_idle else observed_at
        if now - timestamp > timedelta(seconds=30):
            return None
        if _read_marker(marker) != raw or bound_omp_process(pane_pid, pane_start, slot_id, session_id, cwd) != member:
            return None
        if source == "tool_approval_requested":
            state = "waiting_input"
        return state, reason, observed_at, event_id, source
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ProviderLaunchError):
        return None
