"""Checked native log reads and one byte-budgeted cache of parsed cost facts."""
from __future__ import annotations

import stat
import sys
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock


_CACHE_BUDGET_BYTES = 64 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
# Allow for the entry object, its scalar metadata and the ordered mapping node.
_ENTRY_OVERHEAD_BYTES = 256


class UnknownFacts(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _complete_lines(stream, remaining: int):
    """Read at most the observed size and omit an unterminated final line."""
    pending = bytearray()
    while remaining:
        chunk = stream.read(min(remaining, _READ_CHUNK_BYTES))
        if not chunk:
            return
        remaining -= len(chunk)
        sections = chunk.split(b"\n")
        for section in sections[:-1]:
            if pending:
                pending.extend(section)
                yield bytes(pending)
                pending.clear()
            else:
                yield section
        pending.extend(sections[-1])


def _rows(stream, size, loads):
    for line in _complete_lines(stream, size):
        if not line.strip():
            continue
        try:
            row = loads(line)
        except ValueError:
            raise UnknownFacts("format_unknown") from None
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise UnknownFacts("format_unknown")
        yield row


@dataclass(frozen=True, slots=True)
class _Entry:
    identity: tuple[int, int, int, int]
    parser: object
    facts: tuple
    size: int


_CacheKey = tuple[str, str, tuple[Path, ...]]
_FACTS_CACHE: OrderedDict[_CacheKey, _Entry] = OrderedDict()
_cache_lock = Lock()
_cache_bytes = 0
_cache_generation = 0


def _size_of(value) -> int:
    """Estimate retained bytes, charging shared objects to each entry that references them."""
    size = sys.getsizeof(value)
    if isinstance(value, tuple):
        return size + sum(_size_of(part) for part in value)
    if isinstance(value, dict):
        return size + sum(sys.getsizeof(key) + sys.getsizeof(item) for key, item in value.items())
    if isinstance(value, Path):
        return size + sys.getsizeof(str(value))
    return size


def clear_cache(parser) -> None:
    global _cache_bytes, _cache_generation
    with _cache_lock:
        _cache_generation += 1
        for key, entry in tuple(_FACTS_CACHE.items()):
            if entry.parser is parser:
                del _FACTS_CACHE[key]
                _cache_bytes -= entry.size


def _remember(key, identity, parser, facts, previous, generation) -> None:
    global _cache_bytes
    size = _ENTRY_OVERHEAD_BYTES + _size_of(key) + _size_of(identity) + _size_of(facts)
    with _cache_lock:
        # Another read may have published while this file was being parsed. Keep its entry in that case.
        if generation != _cache_generation or _FACTS_CACHE.get(key) is not previous:
            return
        if previous is not None:
            del _FACTS_CACHE[key]
            _cache_bytes -= previous.size
        if size > _CACHE_BUDGET_BYTES:
            return
        while _cache_bytes + size > _CACHE_BUDGET_BYTES:
            _, oldest = _FACTS_CACHE.popitem(last=False)
            _cache_bytes -= oldest.size
        _FACTS_CACHE[key] = _Entry(identity, parser, facts, size)
        _cache_bytes += size


def read_facts(path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int, *,
               parser, file_ops, loads, writable_by_others, missing_reason: str = "native_log_unreadable") -> tuple:
    try:
        descriptor = file_ops.open(path, file_ops.O_RDONLY | file_ops.O_NOFOLLOW | file_ops.O_NONBLOCK)
    except FileNotFoundError:
        return None, None, missing_reason
    except OSError:
        return None, None, "native_log_unreadable"

    try:
        info = file_ops.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or writable_by_others(info, uid)
                or info.st_size > max_bytes):
            return None, None, "native_log_unreadable"
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        key = (str(path), session_id, workspaces)
        stream = file_ops.fdopen(descriptor, "rb")
        descriptor = None  # The stream now owns the descriptor.
        with stream:
            with _cache_lock:
                previous = _FACTS_CACHE.get(key)
                generation = _cache_generation
                if previous is not None and previous.identity == identity and previous.parser is parser:
                    _FACTS_CACHE.move_to_end(key)
                    return previous.facts
            try:
                # Read from the underlying file to keep buffered read-ahead within the observed size too.
                facts = parser(_rows(stream.raw, identity[2], loads), session_id, workspaces)
            except UnknownFacts as unknown:
                facts = (None, None, unknown.reason)
    except OSError:
        return None, None, "native_log_unreadable"
    finally:
        if descriptor is not None:
            file_ops.close(descriptor)

    _remember(key, identity, parser, facts, previous, generation)
    return facts
