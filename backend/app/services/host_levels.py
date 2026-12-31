"""Levels and holds of the disks from their readings, and the 48 hours (#3442).

The levels in memory are the ones that count; the database keeps them for the next start. This is the only writer of
the tables of levels and holds: `record_host_levels` takes the complete list of levels, so other signals belong here.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from time import monotonic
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
FIRST_READ_SECONDS = 20.0  # the longest time that the start of the controller waits for the host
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


@dataclass
class Level:
    level: str
    started_at: datetime
    start_id: UUID
    read_at: datetime | None  # the last reading of its disk. A critical level holds only when it has one.
    better_since: float | None = None
    best_level: str | None = None  # the worst level of the better readings: the next one


class HostLevels:
    def __init__(self, sessions, record: Callable[[list[HostStart]], Awaitable[None]] | None = None) -> None:
        self._sessions = sessions
        self._record = record or operations_health_service.record_host_levels
        self._levels: dict[tuple[str, str], Level] = {}  # (disk, condition)
        self._folders: dict[str, set] = {}  # the folders of each disk when it was last read
        self._readings: list[dict] = []  # of the last round, not yet stored
        self._round: float | None = None
        self._restored = False
        self._first, self._new = asyncio.Event(), asyncio.Event()

    def levels(self) -> dict[tuple[str, str], Level]:
        return {key: replace(level) for key, level in self._levels.items()}

    def holds(self) -> set[tuple[str, str]]:
        """The disks and conditions that hold new work. It asks no database."""
        return {key for key, level in self._levels.items() if level.level == "critical" and level.read_at}

    def observe(self, readings: tuple[DiskReading, ...]) -> None:
        """Take one round of the reader. An unknown reading starts no level and ends none."""
        now, clock = _now(), monotonic()
        if self._round is not None and clock - self._round > STALE_SECONDS:
            for level in self._levels.values():
                level.better_since = None
        self._round = clock
        found = {row.disk.device: levels_of(row.space) for row in readings if row.space}
        self._folders |= {row.disk.device: {folder.path for folder in row.disk.folders}
                          for row in readings if row.space}
        unknown = {folder.path for row in readings if not row.space for folder in row.disk.folders}
        keys = set(self._levels) | {(disk, reason) for disk, levels in found.items() for reason in levels}
        for key in keys:
            disk, reason = key
            folders = self._folders.get(disk)
            if disk in found:
                self._change(key, found[disk].get(reason), now, clock)
            elif not unknown or (folders and not folders & unknown):  # the disk is not watched any more
                self._change(key, None, now, clock)
            else:
                self._levels[key].better_since = None
        self._readings = [self._reading(row, now) for row in readings]
        self._first.set()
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

    async def restore(self) -> None:
        """The levels and the kept holds of the database, under the rules for a start (#3438)."""
        async with self._sessions() as db:
            holds = {(hold.disk_key, hold.reason): hold.last_read_at
                     for hold in await prepare_host_monitoring_start(db, now=_now())}
            factory_id = await read_factory_instance_id(db)
            rows = list(await db.scalars(select(HostLevel).where(HostLevel.factory_id == factory_id)))
            await db.commit()
        for row in rows:
            key = row.source_key, row.reason
            level = self._levels.get(key)
            if level is None:
                self._levels[key] = Level(row.level, row.started_at, row.start_id, holds.get(key))
            elif level.level == row.level:  # read before the database answered: it is the same start
                level.started_at, level.start_id = row.started_at, row.start_id
        self._restored = True

    async def store(self) -> None:
        """Keep the last readings, the levels and the holds, and tell about the levels."""
        try:
            if not self._restored:
                await self.restore()
        except Exception as error:  # noqa: BLE001  (the levels in memory still hold)
            logger.warning("Host levels: not restored: %s", type(error).__name__)
            return
        readings, self._readings = self._readings, []
        levels = self.levels()  # they can change while this waits for the database
        try:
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
        except Exception as error:  # noqa: BLE001  (a full disk can stop the database)
            logger.warning("Host levels: not stored: %s", type(error).__name__)
        await self._record([HostStart(level.start_id, level.level, level.started_at) for level in levels.values()])

    async def _write(self, ended: asyncio.Event) -> None:
        """One write at a time, beside the reader: a slow database does not stop the readings."""
        while not ended.is_set():
            await self._new.wait()
            self._new.clear()
            if not ended.is_set():
                await self.store()

    @asynccontextmanager
    async def running(self, reader):
        """Restore, start the reader and wait for the first reading of the host, before new work can start."""
        self._first, self._new, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        try:
            await self.restore()
        except Exception as error:  # noqa: BLE001  (the next write tries again)
            logger.warning("Host levels: not restored: %s", type(error).__name__)
        reader.on_readings = self.observe
        writer = asyncio.create_task(self._write(ended), name="host-levels")
        try:
            async with reader.running(first_after=0):
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._first.wait(), FIRST_READ_SECONDS)
                yield
        finally:
            ended.set()
            self._new.set()
            await asyncio.wait({writer})  # wait() cancels no task, so a write in progress ends
            reader.on_readings = None


host_levels = HostLevels(AsyncSessionLocal)
