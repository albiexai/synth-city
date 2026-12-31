"""Levels and holds of the disks from their readings, and the 48 hours (#3442).

The levels in memory are the ones that count; the database keeps them for the next start. This is the only writer of
the tables of levels and holds: `record_host_levels` takes the complete list of levels, so other signals belong here.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from time import monotonic
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models.database import HostHold, HostLevel, HostReading
from app.services.host_monitoring_storage import prepare_host_monitoring_start, prune_host_readings
from app.services.host_reader import STALE_SECONDS
from app.services.host_reader_process import DiskReading, Space
from app.services.instance_identity import read_factory_instance_id
from app.services.operations_health_service import HostStart, operations_health_service

logger = logging.getLogger(__name__)

GIB = 1024**3
# A level starts below the number of bytes or below the share, whichever is less. Files have only the share.
LIMITS = (("critical", 5 * GIB, 3), ("warning", 20 * GIB, 10))  # level, bytes, percent; the worst first
BETTER_SECONDS = 300  # a level ends, or steps down, after this long with better readings only
FIRST_READ_SECONDS = 20.0  # the longest time that the start of the controller waits for the restore and the host
PENDING_ROUNDS = 2880  # rounds that can wait for a write: the 48 hours of readings, one round each minute
RESTORE_LIMIT_SECONDS = 300.0  # then the restore of the stored levels is given up
_RANK = {None: 0, "warning": 1, "critical": 2}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def levels_of(space: Space) -> dict[str, str]:
    """The level of each condition that a known reading shows."""
    found = {}
    for level, free_bytes, percent in reversed(LIMITS):  # a worse level replaces the warning
        if space.free_bytes < min(free_bytes, space.total_bytes * percent / 100):
            found["free_space"] = level
        if space.total_files and space.free_files * 100 < space.total_files * percent:
            found["free_files"] = level
    if space.read_only:
        found["read_only"] = "critical"
    return found


class Holds(NamedTuple):
    restoring: bool  # the kept holds are not restored yet: that is not "no hold"
    held: frozenset[tuple[str, str]]  # the disks and conditions whose holds count now


@dataclass
class Level:
    level: str
    started_at: datetime
    start_id: UUID
    read_at: datetime | None  # the last reading of its disk. A critical level holds only when it has one.
    better_since: float | None = None
    best_level: str | None = None  # the worst level of the better readings: the next one
    # The folders of the disk, and the unknown folders, when this level was last seen. None: not since the start.
    folders: frozenset | None = None
    unknown: frozenset = frozenset()

    def may_be_hidden(self, reason: str, folders: frozenset | None, unknown: frozenset) -> bool:
        """Can a folder of this level be one that does not answer now? Then a better reading proves nothing.

        A known folder can be reported by its parent and an unknown one by its own path, so paths do not tell.
        """
        if folders is not None and reason != "read_only":
            return False  # every mount of a disk that answers shows its free space
        if self.folders is None:
            return bool(unknown)
        return bool(self.folders - (folders or frozenset()) and unknown - self.unknown)


class HostLevels:
    def __init__(self, sessions, record: Callable[[list[HostStart]], Awaitable[None]] | None = None) -> None:
        self._sessions = sessions
        self._record = record or operations_health_service.record_host_levels
        self._levels: dict[tuple[str, str], Level] = {}  # (disk, condition)
        # The readings and the levels of each round that is not yet stored.
        self._rounds: deque[tuple[list[dict], dict]] = deque(maxlen=PENDING_ROUNDS)
        self._round: float | None = None
        self._restoring = self._given_up = False  # `running` restores; `restoring` lasts until then
        self._early: list[tuple] = []  # the rounds of the restore time, to apply again after it
        self._first, self._new, self._settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def levels(self) -> dict[tuple[str, str], Level]:
        return {key: replace(level) for key, level in self._levels.items()}

    def holds(self) -> Holds:
        """What holds new work. It asks no database. While `restoring`, more holds can still come."""
        return Holds(self._restoring, frozenset(
            key for key, level in self._levels.items() if level.level == "critical" and level.read_at))

    def observe(self, readings: tuple[DiskReading, ...]) -> None:
        """Take one round of the reader, empty when it failed. An unknown reading starts no level and ends none."""
        now, clock = _now(), monotonic()
        if self._restoring:
            self._early.append((readings, now, clock))
        if readings:
            self._first.set()
        self._apply(readings, now, clock)

    def _apply(self, readings: tuple[DiskReading, ...], now: datetime, clock: float) -> None:
        if not readings or (self._round is not None and clock - self._round > STALE_SECONDS):
            for level in self._levels.values():
                level.better_since = None
        self._round = clock
        if not readings:
            return
        found = {row.disk.device: levels_of(row.space) for row in readings if row.space}
        folders = {row.disk.device: frozenset((folder.role, folder.path) for folder in row.disk.folders)
                   for row in readings if row.space}
        unknown = frozenset((folder.role, folder.path)
                            for row in readings if not row.space for folder in row.disk.folders)
        keys = set(self._levels) | {(disk, reason) for disk, levels in found.items() for reason in levels}
        for key in keys:
            disk, reason = key
            seen, here = found.get(disk, {}).get(reason), folders.get(disk)
            before = self._levels.get(key)
            hidden = before is not None and before.may_be_hidden(reason, here, unknown)
            if before is not None and _RANK[seen] < _RANK[before.level] and hidden:
                before.better_since = None
                continue
            self._change(key, seen, now, clock)
            level = self._levels.get(key)
            if level is not None and seen == level.level and not hidden:
                level.folders, level.unknown = here, unknown
        if len(self._rounds) == self._rounds.maxlen:
            logger.warning("Host levels: a round was dropped before it was stored")
        self._rounds.append(([self._reading(row, now) for row in readings], self.levels()))
        self._new.set()

    def _change(self, key: tuple[str, str], found: str | None, now: datetime, clock: float) -> None:
        level = self._levels.get(key)
        if level is None:
            if found:
                self._levels[key] = Level(found, now, uuid4(), now)
            return
        # A critical level of an old start holds nothing yet: the first known reading decides it alone.
        old = level.level == "critical" and level.read_at is None
        level.read_at = now
        if _RANK[found] >= _RANK[level.level]:
            if found != level.level:
                self._levels[key] = Level(found, now, uuid4(), now)
            level.better_since = None
            return
        if level.better_since is None:
            level.better_since, level.best_level = clock, found
        else:
            level.best_level = max(level.best_level, found, key=_RANK.get)
        if old or clock - level.better_since >= BETTER_SECONDS:
            if level.best_level:
                self._levels[key] = Level(level.best_level, now, uuid4(), now)
            else:
                del self._levels[key]

    @staticmethod
    def _reading(row: DiskReading, now: datetime) -> dict:
        folders = [[folder.role, folder.path and str(folder.path)] for folder in row.disk.folders]
        return {
            "source_key": row.disk.device or f"folder:{folders[0][1] or folders[0][0]}", "kind": "disk",
            "observed_at": now,
            "values": row.space and row.space._asdict() | {"main": row.disk.main, "folders": folders},
        }

    async def restore(self, started: datetime | None = None) -> None:
        """The levels and the kept holds of the database, under the rules for a start (#3438).

        The age of a kept hold counts to `started`, the start of the controller. A restore that ends after
        `_end_restoring` gave it up changes nothing.
        """
        async with self._sessions() as db:
            holds = {(hold.disk_key, hold.reason): hold.last_read_at
                     for hold in await prepare_host_monitoring_start(db, now=started or _now())}
            factory_id = await read_factory_instance_id(db)
            rows = list(await db.scalars(select(HostLevel).where(HostLevel.factory_id == factory_id)))
            if self._given_up:
                return
            await db.commit()
        if self._given_up:
            return
        # The stored levels, then the rounds that came in the meantime: as if the restore had come first.
        self._levels = {(row.source_key, row.reason): Level(
            row.level, row.started_at, row.start_id, holds.get((row.source_key, row.reason))) for row in rows}
        self._round = None
        self._rounds.clear()
        for early in self._early:
            self._apply(*early)
        self._end_restoring()

    def _end_restoring(self, problem: str | None = None) -> None:
        """Success, an error or the time limit. With a problem, the state comes only from new readings."""
        if not self._restoring:
            return
        self._restoring = False
        if problem:
            self._given_up = True
            logger.warning("Host levels: the kept holds are not restored: %s", problem)
        self._early.clear()
        self._settled.set()
        self._new.set()  # the waiting rounds can be stored now

    async def store(self) -> None:
        """Keep the waiting rounds in their order: readings, levels and holds. Tell about the levels of each.

        While the stored levels are being restored, the rounds wait: a write or a list now would replace them.
        """
        while self._rounds and not self._restoring:
            readings, levels = self._rounds.popleft()
            try:
                await self._save(readings, levels)
            except Exception as error:  # noqa: BLE001  (a full disk can stop the database: these readings are lost)
                logger.warning("Host levels: not stored: %s", type(error).__name__)
            await self._record([HostStart(level.start_id, level.level, level.started_at) for level in levels.values()])

    async def _save(self, readings: list[dict], levels: dict) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            await db.execute(delete(HostLevel).where(HostLevel.factory_id == factory_id))
            await db.execute(delete(HostHold).where(HostHold.factory_id == factory_id))
            for (disk, reason), level in levels.items():
                db.add(HostLevel(factory_id=factory_id, source_key=disk, reason=reason, level=level.level,
                                 started_at=level.started_at, start_id=level.start_id))
                if level.level == "critical" and level.read_at:
                    db.add(HostHold(factory_id=factory_id, disk_key=disk, reason=reason,
                                    started_at=level.started_at, last_read_at=level.read_at))
            db.add_all(HostReading(factory_id=factory_id, **reading) for reading in readings)
            await prune_host_readings(db, factory_id, now=_now())
            await db.commit()

    async def _write(self, ended: asyncio.Event) -> None:
        """One write at a time, beside the reader: a slow database does not stop the readings."""
        while not ended.is_set():
            await self._new.wait()
            self._new.clear()
            if not ended.is_set():
                await self.store()

    @asynccontextmanager
    async def running(self, reader):
        """Restore and read the host once, before new work can start. Both together wait 20 seconds at most."""
        self._first, self._new, self._settled, ended = (asyncio.Event() for _ in range(4))
        self._restoring, self._given_up, self._early = True, False, []
        limit = asyncio.get_running_loop().call_later(RESTORE_LIMIT_SECONDS, self._end_restoring, "no answer")
        reader.on_readings = self.observe
        # Never cancelled: a cancelled database call can hang later ones.
        restore = self._restore = asyncio.create_task(self._restore_at_start(_now()))
        writer = asyncio.create_task(self._write(ended), name="host-levels")
        try:
            async with reader.running(first_after=0):
                first = asyncio.create_task(self._first.wait())
                await asyncio.wait({restore, first}, timeout=FIRST_READ_SECONDS)
                first.cancel()
                yield
        finally:
            reader.on_readings = None
            await self._settled.wait()  # the end of the restore, or its time limit
            limit.cancel()
            ended.set()
            self._new.set()
            await asyncio.wait({writer})  # wait() cancels no task, so a write in progress ends
            await self.store()  # the rounds that still wait

    async def _restore_at_start(self, started: datetime) -> None:
        try:
            await self.restore(started)
        except Exception as error:  # noqa: BLE001  (the state then comes from new readings)
            self._end_restoring(type(error).__name__)


host_levels = HostLevels(AsyncSessionLocal)
