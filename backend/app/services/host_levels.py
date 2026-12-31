"""Levels and holds of the disks from their readings, and the 48 hours (#3442).

The levels in memory are the ones that count; the database keeps them for the next start. This is the only writer of
the tables of levels and holds: `record_host_levels` takes the complete list of levels, so other signals belong here.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models.database import HostHold, HostLevel, HostReading
from app.services import host_settings
from app.services.host_growth import GrowthHistory, GrowthLimits
from app.services.host_monitoring_storage import prepare_host_monitoring_start, prune_host_readings
from app.services.conversation.tasks import stop_if_cancelled
from app.services.host_reader import STALE_SECONDS
from app.services.host_reader_process import DiskReading, Space
from app.services.instance_identity import read_factory_instance_id
from app.services.operations_health_service import HostStart, operations_health_service

logger = logging.getLogger(__name__)

GIB = 1024**3
BETTER_SECONDS = 300  # a level ends, or steps down, after this long with better readings only
FIRST_READ_SECONDS = 20.0  # the longest time that the start of the controller waits for the restore and the host
QUEUE_SECONDS = 600.0  # rounds that are not stored yet are kept and tried again for this long
RETRY_SECONDS = 60.0  # waiting rounds are tried again at least this often, also when the reader gives no round
STOP_SECONDS = 5.0  # the longest time of a stop: the reader's end, the restore and the last attempt to store
RESTORE_LIMIT_SECONDS = 300.0  # then the restore of the stored levels is given up
_RANK = {None: 0, "warning": 1, "critical": 2}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def levels_of(space: Space) -> dict[str, str]:
    """A level starts below the configured bytes or share, whichever is less. Files have only the share."""
    found = {}
    policy = host_settings.current()
    limits = (("warning", policy.free_warning_gib * GIB, policy.free_warning_percent),
              ("critical", policy.free_critical_gib * GIB, policy.free_critical_percent))
    for level, free_bytes, percent in limits:  # a worse level replaces the warning
        if space.free_bytes < min(free_bytes, space.total_bytes * percent / 100):
            found["free_space"] = level
        if space.total_files and space.free_files * 100 < space.total_files * percent:
            found["free_files"] = level
    if space.read_only:
        found["read_only"] = "critical"
    return found


def _may_hold(policy, disk: str, reason: str) -> bool:
    """Whether the settings let a critical level of this disk hold new work."""
    return getattr(policy, f"hold_{reason}", True) and (policy.hold_windows or not disk.startswith("windows:"))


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
        self._growth = GrowthHistory()
        # The time, readings and levels of each round that is not yet stored, and the levels not yet told.
        self._rounds: deque[tuple[float, list[dict], dict]] = deque()
        self._untold: deque[dict] = deque()
        self._round: float | None = None
        self._restoring = self._given_up = False  # `running` restores; `restoring` lasts until then
        self._stopping = False
        self._early: list[tuple] = []  # the rounds of the restore time, to apply again after it
        self._first, self._new, self._settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def levels(self) -> dict[tuple[str, str], Level]:
        return {key: replace(level) for key, level in self._levels.items()}

    def holds(self) -> Holds:
        """What holds new work. It asks no database. While `restoring`, more holds can still come."""
        policy = host_settings.current()
        return Holds(self._restoring, frozenset(
            key for key, level in self._levels.items() if level.level == "critical" and level.read_at
            and _may_hold(policy, *key)))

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
            self._growth.clear()
        self._round = clock
        if not readings:
            self._wake(clock)
            return
        found = {row.disk.device: levels_of(row.space) for row in readings if row.space}
        policy = host_settings.current()
        growth = self._growth.observe(readings, now, clock, {
            disk for (disk, reason), level in self._levels.items()
            if reason == "growth" and level.level == "critical" and level.read_at
        }, GrowthLimits(policy.growth_gib_per_day, policy.growth_warning_hours, policy.growth_critical_hours))
        for disk, level in growth.items():
            if level is not None:
                found[disk]["growth"] = level
        folders = {row.disk.device: frozenset((folder.role, folder.path) for folder in row.disk.folders)
                   for row in readings if row.space}
        unknown = frozenset((folder.role, folder.path)
                            for row in readings if not row.space for folder in row.disk.folders)
        keys = set(self._levels) | {(disk, reason) for disk, levels in found.items() for reason in levels}
        for key in keys:
            disk, reason = key
            seen, here = found.get(disk, {}).get(reason), folders.get(disk)
            before = self._levels.get(key)
            if reason == "growth" and disk not in growth:
                if before is not None:
                    before.better_since = None
                continue  # no trend: an unknown reading starts and ends no hold
            # A Windows drive that does not answer (#3447) says nothing about a Linux disk.
            silent = unknown if disk.startswith("windows:") else frozenset(
                folder for folder in unknown if folder[0] != "windows_drive")
            hidden = before is not None and before.may_be_hidden(reason, here, silent)
            if before is not None and _RANK[seen] < _RANK[before.level] and hidden:
                before.better_since = None
                continue
            self._change(key, seen, now, clock)
            level = self._levels.get(key)
            if level is not None and seen == level.level and not hidden:
                level.folders, level.unknown = here, unknown
        levels = self.levels()
        self._untold.append(levels)
        self._rounds.append((clock, [self._reading(row, now) for row in readings], levels))
        self._wake(clock)

    def _wake(self, clock: float) -> None:
        """Age the queue and wake the writer, also after a failed round: what waits is tried again."""
        while self._rounds and clock - self._rounds[0][0] > QUEUE_SECONDS:  # the oldest readings go first
            _, _, levels = self._rounds.popleft()
            if not self._rounds:  # the newest levels and holds stay, without their old readings
                self._rounds.append((clock, [], levels))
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

        The age of a kept hold counts to `started`, the start of the controller. It reads without the writer
        lock. A restore that is given up changes nothing.
        """
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            rows = list(await db.scalars(select(HostLevel).where(HostLevel.factory_id == factory_id)))
            start = started or _now()
            if start.utcoffset() is not None:
                start = start.astimezone(timezone.utc).replace(tzinfo=None)
            samples = (await db.execute(select(HostReading.observed_at, HostReading.source_key, HostReading.values)
                .where(HostReading.factory_id == factory_id, HostReading.kind == "disk",
                       HostReading.observed_at >= start - timedelta(hours=24))
                .order_by(HostReading.id))).all()  # stored order detects a backwards wall-clock change
        async with self._sessions() as db:  # one short write: nothing else runs while it holds the lock
            holds = {(hold.disk_key, hold.reason): hold.last_read_at
                     for hold in await prepare_host_monitoring_start(db, now=start)}
            if self._given_up:
                return
            await db.commit()
        if self._given_up:
            return
        # The stored levels, then the rounds that came in the meantime: as if the restore had come first.
        self._levels = {(row.source_key, row.reason): Level(
            row.level, row.started_at, row.start_id, holds.get((row.source_key, row.reason))) for row in rows}
        self._growth = GrowthHistory()
        self._growth.restore(samples, start)
        self._round = None
        self._rounds.clear()
        self._untold.clear()
        for early in self._early:
            self._apply(*early)
        self._end_restoring()

    def _give_up(self, restore: asyncio.Task) -> None:
        """Stop a restore at its limit. Its transaction is rolled back before `restoring` ends."""
        if self._restoring and not restore.done() and not self._given_up:
            self._given_up = True
            restore.cancel()  # once: a second stop could leave the connection in a bad state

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
        """Keep the waiting rounds in their order: readings, levels and holds. Then tell the levels of each.

        A round that the database refuses stays, and the next call tries it again; its levels are told all the
        same. While the stored levels are being restored, the rounds wait: a write or a list now would replace them.
        """
        refused = False
        while (self._rounds or self._untold) and not self._restoring and not refused:
            while self._rounds and not refused:
                waiting = self._rounds[0]
                try:
                    await self._save(*waiting[1:])
                except Exception as error:  # noqa: BLE001  (a full disk can stop the database)
                    stop_if_cancelled()
                    refused = True
                    if not self._stopping:
                        logger.warning("Host levels: not stored: %s", type(error).__name__)
                else:
                    if self._rounds and self._rounds[0] is waiting:  # it can have become too old meanwhile
                        self._rounds.popleft()
            while self._untold:
                levels = self._untold.popleft()
                await self._record([HostStart(level.start_id, level.level, level.started_at)
                                    for level in levels.values()])
                stop_if_cancelled()

    async def _save(self, readings: list[dict], levels: dict) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            await db.execute(delete(HostLevel).where(HostLevel.factory_id == factory_id))
            await db.execute(delete(HostHold).where(HostHold.factory_id == factory_id))
            policy = host_settings.current()
            for (disk, reason), level in levels.items():
                db.add(HostLevel(factory_id=factory_id, source_key=disk, reason=reason, level=level.level,
                                 started_at=level.started_at, start_id=level.start_id))
                if level.level == "critical" and level.read_at and _may_hold(policy, disk, reason):
                    db.add(HostHold(factory_id=factory_id, disk_key=disk, reason=reason,
                                    started_at=level.started_at, last_read_at=level.read_at))
            db.add_all(HostReading(factory_id=factory_id, **reading) for reading in readings)
            await prune_host_readings(db, factory_id, now=_now())
            await db.commit()

    async def _write(self, ended: asyncio.Event) -> None:
        """One write at a time, beside the reader: a slow database does not stop the readings."""
        while not ended.is_set():
            with suppress(TimeoutError):  # a reader that hangs gives no round for a long time
                async with asyncio.timeout(RETRY_SECONDS):
                    await self._new.wait()
            self._new.clear()
            if not ended.is_set():
                await self.store()

    @asynccontextmanager
    async def running(self, reader):
        """Restore and read the host once, before new work can start. Both together wait 20 seconds at most."""
        self._first, self._new, self._settled, ended = (asyncio.Event() for _ in range(4))
        self._restoring, self._given_up, self._stopping, self._early = True, False, False, []
        self._growth.clear()
        reader.on_readings = self.observe
        restore = asyncio.create_task(self._restore_at_start(_now()))
        limit = asyncio.get_running_loop().call_later(RESTORE_LIMIT_SECONDS, self._give_up, restore)
        writer = asyncio.create_task(self._write(ended), name="host-levels")
        loop, stop = asyncio.get_running_loop(), None

        def begin_stop() -> tuple[float, asyncio.Task]:
            """One deadline for all that follows. The last attempt starts beside the end of the reader."""
            reader.on_readings = None
            self._stopping = True
            return loop.time() + STOP_SECONDS, asyncio.create_task(self._store_last(ended, writer))

        try:
            async with reader.running(first_after=0):  # its end has its own limits, below STOP_SECONDS together
                try:
                    first = asyncio.create_task(self._first.wait())
                    await asyncio.wait({restore, first}, timeout=FIRST_READ_SECONDS)
                    first.cancel()
                    yield
                finally:
                    stop = begin_stop()
        finally:
            deadline, last = stop or begin_stop()
            await asyncio.wait({last}, timeout=max(0.0, deadline - loop.time()))
            limit.cancel()
            self._give_up(restore)
            for task in (last, writer):
                task.cancel()  # what still runs is rolled back, and nothing waits for it
            if self._rounds:
                logger.warning("Host levels: %d rounds were not stored", len(self._rounds))

    async def _store_last(self, ended: asyncio.Event, writer: asyncio.Task) -> None:
        """The one last attempt at a stop: after the restore and the write that still run."""
        await self._settled.wait()
        ended.set()
        self._new.set()
        await asyncio.wait({writer})
        await self.store()

    async def _restore_at_start(self, started: datetime) -> None:
        problem = "no answer"  # after a success, `restore` has ended `restoring` already
        try:
            await self.restore(started)
        except asyncio.CancelledError:
            if not self._given_up:
                raise
        except Exception as error:  # noqa: BLE001  (the state then comes from new readings)
            problem = "no answer" if self._given_up else type(error).__name__
        self._end_restoring(problem)


host_levels = HostLevels(AsyncSessionLocal)
