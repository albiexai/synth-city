"""Read bounded Claude Code turn evidence for an explicitly identified process."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
from threading import Lock
from typing import BinaryIO, NamedTuple

from app.utils.path_utils import convert_path_to_folder_name

_TAIL_BYTES = 1_048_576
_MAX_HISTORY_BYTES = 8 * _TAIL_BYTES
_RECOVERY_HISTORY_BYTES = 64 * _TAIL_BYTES
_MAX_RECOVERY_ENTRIES = 64
_MAX_RECOVERY_ID_LENGTH = 256
_PROOF_REQUIRED = frozenset({"native_progress_without_start", "completion_unconfirmed", "no_native_event"})
_INVALID_TURN = frozenset({"observation_invalid", "session_mismatch"})
# System events of these subtypes, validated like every other row, leave the activity state unchanged (#1072).
# Any other subtype still reads as unknown: only these two are known to be harmless.
_STATE_KEEPING_SYSTEM_SUBTYPES = frozenset({"compact_boundary", "informational"})
_PROC = Path("/proc")


class _Process(NamedTuple):
    pid: int
    uid: int
    session_id: str
    cwd: str
    started_at: datetime


class _Turn(NamedTuple):
    state: str = "unknown"
    reason: str = "no_native_event"
    observed_at: datetime | None = None
    last_timestamp: datetime | None = None
    terminal: str | None = None
    terminal_message: str | None = None
    terminal_last: str | None = None
    cursor: str | None = None


class _Recovery(NamedTuple):
    process: _Process
    file: tuple[int, ...]
    position: int
    turn: _Turn | None = None
    exhausted: bool = False


_RECOVERY: OrderedDict[Path, _Recovery] = OrderedDict()
_RECOVERY_LOCK = Lock()


def _home(pid: int) -> Path:
    process = _PROC / str(pid)
    try:
        env = dict(entry.split(b"=", 1) for entry in
                   (process / "environ").read_bytes().split(b"\0") if b"=" in entry)
        configured = env.get(b"CLAUDE_CONFIG_DIR")
        home = configured or env.get(b"HOME")
        if home:
            value = Path(os.fsdecode(home))
            if not value.is_absolute():
                raise ValueError("Relative native configuration directory")
            return value if configured else value / ".claude"
    except PermissionError:
        pass
    return Path(pwd.getpwuid(process.stat().st_uid).pw_dir) / ".claude"


def _identity(pid: int, session_id: str) -> bool:
    argv = (_PROC / str(pid) / "cmdline").read_bytes().split(b"\0")
    if not argv or Path(os.fsdecode(argv[0])).name != "claude":
        return False
    values = []
    for index, arg in enumerate(argv):
        if arg == b"--":
            break
        if arg in {b"--resume", b"--session-id"}:
            if index + 1 >= len(argv):
                return False
            values.append(os.fsdecode(argv[index + 1]))
        elif arg.startswith((b"--resume=", b"--session-id=")):
            values.append(os.fsdecode(arg.split(b"=", 1)[1]))
    return values == [session_id]


def _current_prompt_index(data: bytes, offset: int, started_at: datetime) -> int | None:
    """Find a main-turn start; the ordered parser validates its full binding."""
    lines = data.splitlines()
    if offset:
        lines = lines[1:]
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        row = json.loads(line)
        if (row.get("type") != "user" or row.get("isSidechain") is True
                or row.get("isReplay") is True):
            continue
        timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError("Native timestamp has no timezone")
        if timestamp < started_at:
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            raise ValueError("Invalid native user message")
        content = message.get("content")
        if isinstance(content, str) and content in {
            "[Request interrupted by user]", "[Request interrupted by user for tool use]",
        }:
            continue
        tool_result = (isinstance(content, list) and bool(content)
                       and all(isinstance(part, dict) and part.get("type") == "tool_result"
                               for part in content))
        if not tool_result:
            return index
    return None


def _parse_turn(lines: list[bytes], process: _Process, now: datetime, previous: _Turn = _Turn()) -> _Turn:
    session_id, cwd, started_at = process.session_id, process.cwd, process.started_at
    # Keep the last validated row time separately from the activity time. Terminal stays
    # the first block of the final message, while terminal_last follows its later blocks.
    state, reason, observed_at, last_timestamp, terminal, terminal_message, terminal_last, cursor = previous
    for line in lines:
        row = json.loads(line)
        kind = row.get("type")
        if kind not in {"user", "assistant", "system"}:
            continue
        if row.get("isSidechain") is True or row.get("isReplay") is True:
            continue
        timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None or timestamp > now + timedelta(seconds=5):
            return _Turn(reason="observation_invalid")
        if timestamp < started_at:
            continue
        if (row.get("sessionId") != session_id or not isinstance(row.get("cwd"), str)
                or not Path(row["cwd"]).is_absolute()
                or not Path(row["cwd"]).resolve().is_relative_to(Path(cwd).resolve())):
            return _Turn(reason="session_mismatch")
        if observed_at and timestamp < observed_at:
            return _Turn(reason="observation_invalid")
        if last_timestamp is not None and timestamp < last_timestamp:
            return _Turn(reason="observation_invalid")
        last_timestamp = timestamp
        if kind == "system":
            subtype = row.get("subtype")
            # Claude may append an away recap while the prompt is idle. It can keep a
            # proven completion, but it cannot establish one or renew its activity time.
            if (subtype in _STATE_KEEPING_SYSTEM_SUBTYPES
                    or (subtype == "away_summary" and state == "idle" and terminal is not None)):
                continue
            if subtype != "turn_duration":
                state, reason, terminal = "unknown", "native_event_unsupported", None
                observed_at = timestamp
                cursor = None
                continue
        message = row.get("message")
        if kind == "user":
            if not isinstance(message, dict) or message.get("role") != "user":
                return _Turn(reason="observation_invalid")
            content = message.get("content")
            tool_result = (isinstance(content, list) and bool(content)
                           and all(isinstance(part, dict) and part.get("type") == "tool_result"
                                   for part in content))
            if isinstance(content, str) and content in {
                "[Request interrupted by user]", "[Request interrupted by user for tool use]",
            }:
                state, reason = "idle", "native_turn_interrupted"
            elif tool_result:
                if state != "working":
                    state, reason = "unknown", "native_progress_without_start"
            else:
                state, reason = "working", "native_turn_started"
            terminal = None
        elif kind == "assistant":
            if not isinstance(message, dict) or message.get("role") != "assistant":
                return _Turn(reason="observation_invalid")
            if (state == "idle" and terminal is not None and message.get("stop_reason") == "end_turn"
                    and isinstance(terminal_message, str) and terminal_message
                    and message.get("id") == terminal_message and row.get("parentUuid") == terminal_last):
                # Another content block of the final message, not new activity: keep the completion.
                if not isinstance(row.get("uuid"), str) or not row["uuid"]:
                    return _Turn(reason="observation_invalid")
                terminal_last = row["uuid"]
                continue
            if state != "working":
                state, reason = "unknown", "native_progress_without_start"
                terminal = None
            elif message.get("stop_reason") == "end_turn":
                if not isinstance(row.get("uuid"), str) or not row["uuid"]:
                    return _Turn(reason="observation_invalid")
                state, reason = "idle", "native_turn_completed"
                terminal = terminal_last = row["uuid"]
                message_id = message.get("id")
                terminal_message = message_id if isinstance(message_id, str) else None
            elif message.get("stop_reason") in {"max_tokens", "refusal"}:
                state, reason = "idle", "native_turn_interrupted"
                terminal = None
            else:
                reason = "native_progress"
        else:
            # Duration is a second record for the same end_turn, not a new settlement.
            if state != "idle" or terminal is None or row.get("parentUuid") != terminal_last:
                state, reason, terminal = "unknown", "completion_unconfirmed", None
                observed_at = timestamp
            continue
        observed_at = timestamp
        cursor = hashlib.sha256(f"{session_id}:{row.get('uuid')}:{kind}".encode()).hexdigest()
    return _Turn(state, reason, observed_at, last_timestamp, terminal, terminal_message, terminal_last, cursor)


def _result(turn: _Turn, now: datetime, session_id: str,
            provenance: dict | None) -> tuple[str, str, datetime | None]:
    state, reason, observed_at = turn.state, turn.reason, turn.observed_at
    if reason in _INVALID_TURN or reason in {"binding_changed", "observation_incomplete"}:
        return state, reason, observed_at
    if turn.last_timestamp is not None and turn.last_timestamp > now + timedelta(seconds=5):
        return "unknown", "observation_invalid", None
    if provenance is not None:
        provenance.update(session_id=session_id, event_id=turn.cursor)
        if turn.terminal and state == "idle" and reason == "native_turn_completed":
            provenance.update(event_source="claude_end_turn", event_id=hashlib.sha256(
                f"{session_id}:{turn.terminal}:claude_end_turn".encode()).hexdigest())
    if state == "working" and observed_at and (now - observed_at).total_seconds() > 180:
        return "unknown", "native_event_stale", observed_at
    return state, reason, observed_at


def _read_tail(stream: BinaryIO, size: int, started_at: datetime) -> tuple[bytes, int, int | None] | None:
    length = min(size, _TAIL_BYTES, _MAX_HISTORY_BYTES)
    offset = size - length
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length:
        return None
    if not data.endswith(b"\n"):
        return data, offset, None
    prompt = _current_prompt_index(data, offset, started_at)
    while prompt is None and offset and len(data) < _MAX_HISTORY_BYTES:
        length = min(offset, _TAIL_BYTES, _MAX_HISTORY_BYTES - len(data))
        offset -= length
        stream.seek(offset)
        prefix = stream.read(length)
        if len(prefix) != length:
            return None
        data = prefix + data
        prompt = _current_prompt_index(data, offset, started_at)
    return data, offset, prompt


def _complete_line_offset(data: bytes, offset: int) -> int:
    # The first row in a backward window may be partial. The next window ends
    # after that row so it can consider it in full.
    return data.index(b"\n") + 1 if offset else 0


def _inspect_tail(stream: BinaryIO, before: os.stat_result, process: _Process,
                  now: datetime) -> tuple[_Turn, _Recovery | None]:
    tail = _read_tail(stream, before.st_size, process.started_at)
    if tail is None:
        return _Turn(reason="binding_changed"), None
    data, offset, prompt = tail
    if not data.endswith(b"\n"):
        return _Turn(reason="observation_incomplete"), None
    line_offset = _complete_line_offset(data, offset)
    lines = data[line_offset:].splitlines()
    if prompt is not None:
        # A fully bound new prompt makes earlier turns irrelevant.
        lines = lines[prompt:]
    turn = _parse_turn(lines, process, now)
    if offset and len(data) >= _MAX_HISTORY_BYTES and turn.reason in _PROOF_REQUIRED:
        recovery = _Recovery(process, _file_binding(before), offset + line_offset) if prompt is None else None
        return _Turn(reason="native_history_limit", observed_at=turn.observed_at), recovery
    return turn, None


def _recover_window(stream: BinaryIO, previous: _Recovery, size: int, now: datetime) -> _Recovery:
    if previous.exhausted or (previous.turn is not None and previous.position == size):
        return previous

    if previous.turn is None:
        # Locate the same latest prompt the tail search would use, one window at a time.
        end = previous.position
        start = max(0, size - _RECOVERY_HISTORY_BYTES, end - _MAX_HISTORY_BYTES)
    else:
        # Replay every complete row from that prompt through EOF using the same ordered parser.
        start = previous.position
        end = min(size, start + _MAX_HISTORY_BYTES)
    if start >= end:
        return previous._replace(exhausted=True)
    stream.seek(start)
    data = stream.read(end - start)
    if len(data) != end - start:
        return previous._replace(turn=_Turn(reason="binding_changed"), exhausted=True)

    if previous.turn is None:
        line_offset = _complete_line_offset(data, start)
        prompt = _current_prompt_index(data, start, previous.process.started_at)
        if prompt is None:
            position = start + line_offset
            return previous._replace(position=position, exhausted=position in (0, end))
        lines = data[line_offset:].splitlines(keepends=True)
        position = start + line_offset + sum(len(line) for line in lines[:prompt])
        return previous._replace(position=position, turn=_Turn())

    line_end = data.rfind(b"\n") + 1
    if not line_end:
        return previous._replace(turn=None, exhausted=True)
    turn = _parse_turn(data[:line_end].splitlines(), previous.process, now, previous.turn)
    if any(len(value) > _MAX_RECOVERY_ID_LENGTH for value in (
        turn.terminal, turn.terminal_message, turn.terminal_last,
    ) if value is not None):
        return previous._replace(turn=None, exhausted=True)
    return previous._replace(position=start + line_end, turn=turn, exhausted=turn.reason in _INVALID_TURN)


def _file_binding(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_uid, info.st_mode)


def _remember(path: Path, previous: _Recovery | None, following: _Recovery | None) -> None:
    with _RECOVERY_LOCK:
        if _RECOVERY.get(path) is not previous:
            return  # A concurrent reader already advanced or invalidated this cursor.
        if following is None:
            _RECOVERY.pop(path, None)
        else:
            _RECOVERY[path] = following
            _RECOVERY.move_to_end(path)
            if len(_RECOVERY) > _MAX_RECOVERY_ENTRIES:
                _RECOVERY.popitem(last=False)


def _state(path: Path, process: _Process, now: datetime,
           provenance: dict | None) -> tuple[str, str, datetime | None]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb", buffering=0) as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != process.uid
                or before.st_mode & stat.S_IWOTH):
            raise ValueError("Unsafe native observation file")
        file = _file_binding(before)
        with _RECOVERY_LOCK:
            previous = _RECOVERY.get(path)
        if previous is None:
            turn, following = _inspect_tail(stream, before, process, now)
        elif previous.file != file or previous.process != process:
            turn, following = _Turn(reason="binding_changed"), None
        else:
            following = _recover_window(stream, previous, before.st_size, now)
            evidence = following.turn
            if evidence and (following.position == before.st_size or following.exhausted):
                turn = evidence
            else:
                turn = _Turn(reason="native_history_limit")
        after = os.fstat(stream.fileno())
    current = path.stat(follow_symlinks=False)
    if file != _file_binding(after) or file != _file_binding(current) or turn.reason == "binding_changed":
        _remember(path, previous, None)
        return "unknown", "binding_changed", None
    _remember(path, previous, following)
    return _result(turn, now, process.session_id, provenance)


def observe_claude(pid: int, session_id: str, cwd: str, now: datetime,
                   started_at: datetime, *, provenance: dict | None = None):
    if not _identity(pid, session_id):
        return "unknown", "session_mismatch", None
    home = _home(pid)
    path = home / "projects" / convert_path_to_folder_name(str(Path(cwd).resolve())) / (session_id + ".jsonl")
    process = _Process(pid, (_PROC / str(pid)).stat().st_uid, session_id, cwd, started_at)
    return _state(path, process, now, provenance)
