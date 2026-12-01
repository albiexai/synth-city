"""Shared identity, file safety and versioned facts for native cost readers."""
from __future__ import annotations

import grp
import json
import os
import pwd
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock
from typing import BinaryIO
from uuid import UUID

MAX_BYTES = 256 * 1_048_576
_CACHE_LIMIT = 512
_CACHE_LOCK = Lock()

Facts = tuple[tuple | None, Path | None, str | None]
FactsCache = dict[tuple, Facts]
Parser = Callable[[Iterator[dict], str, tuple[Path, ...]], tuple[tuple, Path | None]]


@dataclass(frozen=True)
class CostMember:
    member: str
    workspace: str
    session_id: str | None  # the session the product recorded for this member's launch
    provider: str


@dataclass
class ModelUsage:
    model: str
    messages: int = 0
    input: int = 0
    cache_creation: int = 0
    cache_read: int = 0
    output: int = 0
    cost_usd: float | None = 0.0  # None when the model has no dated price


@dataclass
class MemberCost:
    member: str
    messages: int = 0
    models: list[ModelUsage] = field(default_factory=list)
    cost_usd: float | None = None
    unknown_reasons: list[str] = field(default_factory=list)


@dataclass
class UnattributedUsage:
    workspace: str
    session_id: str
    messages: int = 0
    models: list[ModelUsage] = field(default_factory=list)
    unknown_reasons: list[str] = field(default_factory=list)


@dataclass
class UnlistedFolder:
    """A project folder whose sessions could not be listed (#1410)."""
    workspaces: list[str]
    reason: str


@dataclass
class CostReport:
    prices_as_of: date
    members: list[MemberCost]
    unattributed: list[UnattributedUsage]
    unlisted: list[UnlistedFolder] = field(default_factory=list)


class Unknown(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def canonical(session_id: str | None) -> bool:
    """A recorded session is a canonical UUID, so it names one session file."""
    try:
        return isinstance(session_id, str) and str(UUID(session_id)) == session_id
    except ValueError:
        return False


def resolve(path: str) -> Path | None:
    """Return the canonical path when it can be resolved."""
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("a window edge needs a time zone")
    return value.astimezone(UTC)


def member_cost(name: str, models: list[ModelUsage], unpriced: list[str]) -> MemberCost:
    cost = None if unpriced else sum(m.cost_usd for m in models if m.cost_usd is not None)
    return MemberCost(name, sum(m.messages for m in models), models, cost, unpriced)


def clear_facts_cache(cache: FactsCache) -> None:
    with _CACHE_LOCK:
        cache.clear()


def _private_group(gid: int, uid: int) -> bool:
    """An agent's own primary group permits group write only if no other user belongs to it (#1565)."""
    try:
        user, group = pwd.getpwuid(uid), grp.getgrgid(gid)
    except KeyError:
        return False
    return (user.pw_gid == gid and set(group.gr_mem) <= {user.pw_name}
            and all(other.pw_gid != gid or other.pw_uid == uid for other in pwd.getpwall()))


def _writable_by_others(info: os.stat_result, uid: int) -> bool:
    return bool(info.st_mode & stat.S_IWOTH or info.st_mode & stat.S_IWGRP and not _private_group(info.st_gid, uid))


def _rows(stream: BinaryIO, remaining: int) -> Iterator[dict]:
    # Read only complete rows within the version named by fstat. A growing final row can wait for the next build.
    while remaining > 0:
        line = stream.readline(remaining)
        if not line.endswith(b"\n"):
            return
        remaining -= len(line)
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise Unknown("format_unknown") from None
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise Unknown("format_unknown")
        yield row


def cached_facts(
    path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int, *,
    cache: FactsCache, parse: Parser, missing_reason: str = "native_log_unreadable",
) -> Facts:
    """Validate the opened file before checking its version-keyed cache, and close it on every return."""
    unreadable = (None, None, "native_log_unreadable")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, None, missing_reason
    except OSError:
        return unreadable
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or _writable_by_others(info, uid)
                or info.st_size > max_bytes):
            return unreadable
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        key = (str(path), identity, session_id, workspaces)
        with _CACHE_LOCK:
            hit = cache.get(key)
        if hit is not None:
            return hit
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None  # the stream owns it from here
            try:
                facts, workspace = parse(_rows(stream, info.st_size), session_id, workspaces)
                result = (facts, workspace, None)
            except Unknown as unknown:
                result = (None, None, unknown.reason)
            except OSError:
                result = unreadable
        with _CACHE_LOCK:
            if len(cache) >= _CACHE_LIMIT and key not in cache:
                cache.pop(next(iter(cache)))
            cache[key] = result
        return result
    except OSError:
        return unreadable
    finally:
        if descriptor is not None:
            os.close(descriptor)
