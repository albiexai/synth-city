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
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.database import HostHold, HostHoldException, HostLevel, HostReading
from app.services import factory_audit_service as audit, host_settings
from app.services.host_sign_of_life import progress as loop_progress
from app.services.host_growth import GrowthHistory, GrowthLimits
from app.services.host_memory import MEMORY_KEY, MEMORY_KEYS, SWAP_KEY, MemoryCondition, MemoryHold, MemoryReading, read_memory
from app.services.host_monitoring_storage import prepare_host_monitoring_start, prune_host_readings
from app.services.conversation.tasks import stop_if_cancelled
from app.services.host_reader import INTERVAL_SECONDS, STALE_SECONDS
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
EXCEPTION_SECONDS = 4 * 3600  # an admin can start new work despite one problem for this long at most (#3705)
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
    held: frozenset[tuple[str, str]]  # the sources and conditions whose holds count now


class ExceptionRefused(Exception):
    """An exception that cannot start: the message is the code of the reason."""


@dataclass(frozen=True)
class HoldException:
    """New work starts despite this one problem. A problem that ends and comes back is another one."""
    id: UUID
    granted_at: datetime
    expires_at: datetime
    problem: UUID | datetime  # the start of the level, or of the memory hold
    clock: float  # the steady clock at the start: nobody can set it, and it stands still while the host sleeps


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
    def __init__(self, sessions, record: Callable[[list[HostStart]], Awaitable[None]] | None = None,
                 memory_reader: Callable[[], MemoryReading] | None = None) -> None:
        self._sessions = sessions
        self._record = record or operations_health_service.record_host_levels
        self._levels: dict[tuple[str, str], Level] = {}  # (disk, condition)
        self._growth = GrowthHistory()
        self._memory = MemoryCondition()
        self._memory_reader = memory_reader
        # The time, readings, levels and immediate memory hold of each round not yet stored.
        self._rounds: deque[tuple[float, list[dict], dict, MemoryHold | None]] = deque()
        self._untold: deque[dict] = deque()
        self._exceptions: dict[tuple[str, str], HoldException] = {}
        self._ended: list[tuple[HoldException, tuple[str, str], str, dict]] = []  # still to be stored: reason, actor
        self._exception_writes = asyncio.Lock()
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
        held = {key for key, level in self._levels.items() if key not in MEMORY_KEYS
                and level.level == "critical" and level.read_at and _may_hold(policy, *key)}
        if self._memory.hold and policy.hold_memory:
            held.add(MEMORY_KEY)
        return Holds(self._restoring, frozenset(held - self.exceptions().keys()))

    def _problem(self, key: tuple[str, str]) -> UUID | datetime | None:
        """What tells this problem from an earlier one with the same key. None: there is no problem that can hold."""
        if key == MEMORY_KEY:
            return self._memory.hold and self._memory.hold.started_at
        level = self._levels.get(key)
        return level.start_id if level and level.level == "critical" else None

    def _why_ended(self, key: tuple[str, str], granted: HoldException) -> str | None:
        if self._problem(key) != granted.problem:
            return "problem_ended"
        if _now() >= granted.expires_at or monotonic() - granted.clock >= EXCEPTION_SECONDS:
            return "expired"
        return None

    def exceptions(self) -> dict[tuple[str, str], HoldException]:
        """The exceptions that count now. An ended one is gone here at once, before its end is stored."""
        return {key: granted for key, granted in self._exceptions.items() if not self._why_ended(key, granted)}

    def _note_ended_exceptions(self) -> None:
        for key, granted in list(self._exceptions.items()):
            if reason := self._why_ended(key, granted):
                self._end(key, reason, audit.derive_actor(actor_kind="system"))

    def _end(self, key: tuple[str, str], reason: str, actor: dict) -> None:
        self._ended.append((self._exceptions.pop(key), key, reason, actor))
        self._new.set()

    def end_exception(self, exception_id: UUID, actor: dict) -> bool:
        """The problem holds new work again at once. False: no such exception runs."""
        key = next((key for key, granted in self.exceptions().items() if granted.id == exception_id), None)
        if key is not None:
            self._end(key, "ended_by_admin", actor)
        return key is not None

    async def start_exception(self, db: AsyncSession, key: tuple[str, str], actor: dict,
                              authorize: Callable[[AsyncSession], Awaitable[None]]) -> HoldException:
        """Let new work start despite one problem that holds it now. It counts only after it is stored.

        `authorize` checks the caller again, inside the transaction that stores the exception.
        """
        await db.commit()  # the transaction of the request does not stay open while this waits
        async with self._exception_writes:
            await authorize(db)
            self._note_ended_exceptions()
            if self._restoring:
                raise ExceptionRefused("restoring")
            if key in self._exceptions:
                raise ExceptionRefused("exception_running")
            if key not in self.holds().held:
                raise ExceptionRefused("no_hold")
            now, ended = _now(), self._ended.copy()
            granted = HoldException(uuid4(), now, now + timedelta(seconds=EXCEPTION_SECONDS), self._problem(key), monotonic())
            try:
                await self._store_ended(db, ended)
                factory_id = await read_factory_instance_id(db)
                await db.execute(delete(HostHoldException).where(  # left by a start that could not read the database
                    HostHoldException.factory_id == factory_id, HostHoldException.disk_key == key[0],
                    HostHoldException.reason == key[1]))
                db.add(HostHoldException(id=granted.id, factory_id=factory_id, disk_key=key[0], reason=key[1],
                                         granted_at=granted.granted_at, expires_at=granted.expires_at))
                await audit.record_event(
                    db, event_kind="host_hold_exception_started", source=__name__, occurred_at=now, actor=actor,
                    action_outcome="accepted", correlation_id=str(granted.id), after_values={"host_condition": key[1]})
                await db.commit()
            except BaseException:  # nobody knows whether it was stored: then its row must go
                self._ended.append((granted, key, "not_started", audit.derive_actor(actor_kind="system")))
                raise
            del self._ended[:len(ended)]
            self._exceptions[key] = granted
            self._note_ended_exceptions()  # the problem can have ended during the store
            if key not in self._exceptions:
                raise ExceptionRefused("no_hold")
            return granted

    @staticmethod
    async def _store_ended(db: AsyncSession, ended: list) -> None:
        """Delete the rows of ended exceptions. The entry goes with the row, so a repeated write adds no second one."""
        for granted, key, reason, actor in ended:
            row = await db.execute(delete(HostHoldException).where(HostHoldException.id == granted.id))
            if row.rowcount:
                await audit.record_event(
                    db, event_kind="host_hold_exception_ended", source=__name__, occurred_at=_now(), actor=actor,
                    action_outcome="applied", correlation_id=str(granted.id), sanitized_reason=reason,
                    before_values={"host_condition": key[1]})

    async def store_ended_exceptions(self) -> None:
        """What the database refuses stays, and the writer of the levels tries it again."""
        async with self._exception_writes:
            ended = self._ended.copy()
            if not ended:
                return
            try:
                async with self._sessions() as db:
                    await self._store_ended(db, ended)
                    await db.commit()
            except Exception as error:  # noqa: BLE001  (a full disk can stop the database)
                stop_if_cancelled()
                logger.warning("Host levels: the end of an exception is not stored: %s", type(error).__name__)
            else:
                del self._ended[:len(ended)]

    def observe(self, readings: tuple[DiskReading, ...]) -> None:
        """Take one round of the reader, empty when it failed. An unknown reading starts no level and ends none."""
        now, clock = _now(), monotonic()
        if self._restoring:
            self._early.append((self._apply, readings, now, clock))
        if readings:
            self._first.set()
        self._apply(readings, now, clock)

    def _apply(self, readings: tuple[DiskReading, ...], now: datetime, clock: float) -> None:
        if not readings or (self._round is not None and clock - self._round > STALE_SECONDS):
            for key, level in self._levels.items():
                if key not in MEMORY_KEYS:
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
        keys = (self._levels.keys() - MEMORY_KEYS) | {(disk, reason) for disk, levels in found.items() for reason in levels}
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
        rows = [self._reading(row, now) for row in readings]
        for row in readings:
            if any(str(folder.path) == "/dev/shm" for folder in row.disk.folders):
                rows.append(dict(source_key="shm", kind="shm", observed_at=now,
                                 values=row.space and dict(total_bytes=row.space.total_bytes, free_bytes=row.space.free_bytes)))
                break
        self._enqueue_round(rows, clock)

    def observe_memory(self, reading: MemoryReading) -> None:
        now, clock = _now(), monotonic()
        if self._restoring:
            self._early.append((self._apply_memory, reading, now, clock))
        self._apply_memory(reading, now, clock)

    def _apply_memory(self, reading: MemoryReading, now: datetime, clock: float) -> None:
        policy = host_settings.current()
        low, gap, limit_changed = self._memory.observe(
            reading.free_bytes, policy.memory_min_mb, now, clock, BETTER_SECONDS)
        if (gap or limit_changed) and MEMORY_KEY in self._levels:
            self._levels[MEMORY_KEY].better_since = None
        if gap and SWAP_KEY in self._levels:
            self._levels[SWAP_KEY].better_since = None
        if low is not None:
            before = self._levels.get(MEMORY_KEY)
            remains = before is not None and before.level == "critical"
            self._change(MEMORY_KEY, "critical" if low and (remains or self._memory.critical(clock)) else None, now, clock)
        elif MEMORY_KEY in self._levels:
            self._levels[MEMORY_KEY].better_since = None
        swap_total, swap_free = reading.swap_total_bytes, reading.swap_free_bytes
        if swap_total == 0 or (swap_total is not None and swap_free is not None):
            warning = swap_total > 0 and (swap_total - swap_free) * 100 > policy.swap_warning_percent * swap_total
            self._change(SWAP_KEY, "warning" if warning else None, now, clock)
        elif SWAP_KEY in self._levels:
            self._levels[SWAP_KEY].better_since = None
        rows = [dict(source_key="memory", kind="memory", observed_at=now,
                     values=None if reading.free_bytes is None else dict(total_bytes=reading.total_bytes, free_bytes=reading.free_bytes))]
        if swap_total:  # no swap row on a machine without swap
            rows.append(dict(source_key="swap", kind="swap", observed_at=now,
                             values=None if swap_free is None else dict(total_bytes=swap_total, free_bytes=swap_free)))
        rows.extend(dict(source_key=f"pressure:{name}", kind="pressure", observed_at=now, values=values)
                    for name, values in reading.pressure.items())
        self._enqueue_round(rows, clock)

    async def _sample_memory(self) -> None:
        while True:
            self.observe_memory(self._memory_reader())
            loop_progress.completed("host-memory")
            await asyncio.sleep(INTERVAL_SECONDS)

    def _enqueue_round(self, rows: list[dict], clock: float) -> None:
        levels = self.levels()
        self._untold.append(levels)
        self._rounds.append((clock, rows, levels, self._memory.hold))
        self._wake(clock)

    def _wake(self, clock: float) -> None:
        """Age the queue and wake the writer, also after a failed round: what waits is tried again."""
        while self._rounds and clock - self._rounds[0][0] > QUEUE_SECONDS:  # the oldest readings go first
            _, _, levels, memory_hold = self._rounds.popleft()
            if not self._rounds:  # the newest levels and holds stay, without their old readings
                self._rounds.append((clock, [], levels, memory_hold))
        self._note_ended_exceptions()
        self._new.set()

    def _change(self, key: tuple[str, str], found: str | None, now: datetime, clock: float) -> None:
        level = self._levels.get(key)
        if level is None:
            if found:
                self._levels[key] = Level(found, now, uuid4(), now)
            return
        # An old disk hold needs a new known reading. An established memory level instead keeps
        # its start ID and recovers after five better minutes, separately from the immediate hold.
        old = key != MEMORY_KEY and level.level == "critical" and level.read_at is None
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
            retained = await prepare_host_monitoring_start(db, now=start)
            holds = {(hold.disk_key, hold.reason): hold.last_read_at for hold in retained}
            memory_hold = next((MemoryHold(hold.started_at, hold.last_read_at) for hold in retained
                                if (hold.disk_key, hold.reason) == MEMORY_KEY), None)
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
        self._memory = MemoryCondition()
        self._memory.hold = memory_hold
        self._round = None
        self._rounds.clear()
        self._untold.clear()
        for apply, *early in self._early:
            apply(*early)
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

    async def _save(self, readings: list[dict], levels: dict, memory_hold: MemoryHold | None) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            await db.execute(delete(HostLevel).where(HostLevel.factory_id == factory_id))
            await db.execute(delete(HostHold).where(HostHold.factory_id == factory_id))
            policy = host_settings.current()
            for (disk, reason), level in levels.items():
                db.add(HostLevel(factory_id=factory_id, source_key=disk, reason=reason, level=level.level,
                                 started_at=level.started_at, start_id=level.start_id))
                if (disk, reason) not in MEMORY_KEYS and level.level == "critical" and level.read_at and _may_hold(policy, disk, reason):
                    db.add(HostHold(factory_id=factory_id, disk_key=disk, reason=reason,
                                    started_at=level.started_at, last_read_at=level.read_at))
            if memory_hold and policy.hold_memory:
                db.add(HostHold(factory_id=factory_id, disk_key=MEMORY_KEY[0], reason=MEMORY_KEY[1],
                                started_at=memory_hold.started_at, last_read_at=memory_hold.read_at))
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
                self._note_ended_exceptions()
                await self.store_ended_exceptions()
                loop_progress.completed("host-levels")

    @asynccontextmanager
    async def running(self, reader):
        """Restore and read the host once, before new work can start. Both together wait 20 seconds at most."""
        self._first, self._new, self._settled, ended = (asyncio.Event() for _ in range(4))
        self._restoring, self._given_up, self._stopping, self._early = True, False, False, []
        self._growth.clear()
        self._memory = MemoryCondition()
        self._exceptions.clear()  # the restore ends the stored ones
        self._ended.clear()
        reader.on_readings = self.observe
        restore = asyncio.create_task(self._restore_at_start(_now()))
        limit = asyncio.get_running_loop().call_later(RESTORE_LIMIT_SECONDS, self._give_up, restore)
        writer = asyncio.create_task(self._write(ended), name="host-levels")
        memory = None
        if self._memory_reader:
            loop_progress.expect_optional("host-memory", 180)
            memory = asyncio.create_task(self._sample_memory(), name="host-memory")
        loop, stop = asyncio.get_running_loop(), None

        def begin_stop() -> tuple[float, asyncio.Task]:
            """One deadline for all that follows. The last attempt starts beside the end of the reader."""
            reader.on_readings = None
            if memory:
                memory.cancel()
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
        await self.store_ended_exceptions()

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


host_levels = HostLevels(AsyncSessionLocal, memory_reader=read_memory)
