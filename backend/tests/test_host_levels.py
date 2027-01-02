"""Levels and holds from the disk readings (#3442)."""
import asyncio
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.base import stop_broken_connections_at_once
from app.models.database import FactoryAuditEvent, HostHold, HostHoldException, HostLevel, HostReading
from app.services import factory_audit_service as audit, host_disks, host_levels, host_reader
from app.services.host_disks import Disk, FolderDisk
from app.services.host_reader_process import DiskReading, Space
from tests.test_host_monitoring_storage import NOW, monitoring_db  # noqa: F401 - the fixture
from tests.test_host_reader import disks  # noqa: F401 - the fixture

pytestmark = pytest.mark.asyncio
GIB = 1024**3
PLENTY = {"free": 100 * GIB, "total": 1000 * GIB, "files": 900, "total_files": 1000}
WARNING, CRITICAL = {"free": 12 * GIB}, {"free": 1 * GIB}


def disk(device="8:1", folder="/data", read_only=False, **space):
    values = PLENTY | space
    folders = (FolderDisk("data", Path(folder), device, "ext4", None),)
    return DiskReading(Disk(device, "ext4", folders, True), Space(
        values["free"], values["total"], values["files"], values["total_files"], read_only))


def unknown(folder="/data"):
    folders = (FolderDisk("data", Path(folder), None, None, "no_answer"),)
    return DiskReading(Disk(None, None, folders, False), None)


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(host_levels, "monotonic", lambda: now.seconds)
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=now.seconds))
    return now


@pytest.fixture
def watch(clock):
    """Levels without a database, and `read` to give them the next round, a minute later."""
    levels = host_levels.HostLevels(None)

    def read(*rows, seconds=60):
        clock.seconds += seconds
        levels.observe(rows)

    levels.read = read
    return levels


def state(levels):
    return {reason: level.level for (_, reason), level in levels.levels().items()}


def ids(levels):
    return {level.start_id for level in levels.levels().values()}


@pytest.mark.parametrize(("free", "total", "level"), [
    (20 * GIB, 1000 * GIB, None), (20 * GIB - 1, 1000 * GIB, "warning"),
    (5 * GIB, 1000 * GIB, "warning"), (5 * GIB - 1, 1000 * GIB, "critical"),
    # On a small disk the share is the lower limit.
    (10 * GIB, 100 * GIB, None), (10 * GIB - 1, 100 * GIB, "warning"),
    (3 * GIB, 100 * GIB, "warning"), (3 * GIB - 1, 100 * GIB, "critical"),
])
async def test_each_limit_of_free_space_gives_its_level(free, total, level):
    space = disk(free=free, total=total).space
    assert host_levels.levels_of(space) == ({"free_space": level} if level else {})


@pytest.mark.parametrize(("space", "found"), [
    ({"files": 100}, {}), ({"files": 99}, {"free_files": "warning"}), ({"files": 30}, {"free_files": "warning"}),
    ({"files": 29}, {"free_files": "critical"}), ({"files": 0}, {"free_files": "critical"}),
    ({"files": None, "total_files": None}, {}),  # a filesystem without a fixed number of files
    ({"read_only": True}, {"read_only": "critical"}),
])
async def test_free_files_and_read_only(space, found):
    assert host_levels.levels_of(disk(**space).space) == found


async def test_only_a_critical_level_holds(watch):
    watch.read(disk(**WARNING))
    assert state(watch) == {"free_space": "warning"} and watch.holds().held == set()
    warning = ids(watch)

    watch.read(disk(**CRITICAL))  # worse acts at once, and is a new start
    assert state(watch) == {"free_space": "critical"} and watch.holds().held == {("8:1", "free_space")}
    assert ids(watch).isdisjoint(warning)


async def test_a_level_ends_only_after_five_better_minutes(watch):
    watch.read(disk(**CRITICAL))
    critical = ids(watch)
    watch.read(disk(**WARNING))
    for _ in range(3):
        watch.read(disk())
    watch.read(disk(), seconds=119)
    assert state(watch) == {"free_space": "critical"} and ids(watch) == critical

    watch.read(disk(), seconds=1)  # the worst of those five minutes was a warning
    assert state(watch) == {"free_space": "warning"} and watch.holds().held == set()
    assert ids(watch).isdisjoint(critical)

    for _ in range(5):
        watch.read(disk())
    assert state(watch) == {"free_space": "warning"}
    watch.read(disk())
    assert state(watch) == {}


async def test_a_value_that_moves_around_the_limit_keeps_one_level(watch):
    watch.read(disk(**WARNING))
    first = ids(watch)
    for _ in range(15):
        watch.read(disk())
        watch.read(disk(**WARNING))
    assert state(watch) == {"free_space": "warning"} and ids(watch) == first


async def test_an_unknown_reading_starts_and_ends_no_level(watch):
    watch.read(unknown())
    assert state(watch) == {}

    watch.read(disk(**CRITICAL))
    for _ in range(20):
        watch.read(unknown())
    assert watch.holds().held == {("8:1", "free_space")}

    for rows in (disk(), unknown(), disk()):  # an unknown reading also breaks the better minutes
        for _ in range(4):
            watch.read(rows)
    assert watch.holds().held == {("8:1", "free_space")}


async def test_a_failed_round_or_a_pause_starts_the_five_minutes_again(watch):
    watch.read(disk(**CRITICAL))
    for rows in [(disk(),)] * 3 + [()] + [(disk(),)] * 3:  # an empty round: nothing is known
        watch.read(*rows)
    assert watch.holds().held
    watch.read(disk(), seconds=600)
    assert watch.holds().held


async def test_a_disk_that_is_no_longer_watched_ends_its_level(watch):
    other = disk("8:2", "/tmp")
    always = unknown("/elsewhere")  # already unknown when the level was seen: it proves nothing
    watch.read(disk(**CRITICAL), other, always)
    for _ in range(6):
        watch.read(other, always, unknown("/data/nested"))  # a new unknown folder: the disk can still be there
    assert state(watch) == {"free_space": "critical"}

    for _ in range(6):
        watch.read(other, always)
    assert state(watch) == {}


async def test_an_unknown_workspace_below_a_mount_keeps_its_hold(watch, disks, monkeypatch):  # noqa: F811
    mount = disks.disk("mount")
    disks.folder(mount / "workspace", role="workspace")  # read as its parent, unknown as itself
    disks.values["mount"] = {"f_bavail": 0}
    watch.read(*disks.reader.read([]))
    assert watch.holds().held

    monkeypatch.setattr(host_disks, "agent_views", lambda *_: None)
    for _ in range(6):
        watch.read(*disks.reader.read([]))
    assert watch.holds().held


async def test_a_read_only_mount_that_does_not_answer_stays_read_only(watch):
    def device(*folders, read_only, **space):
        row = disk(read_only=read_only, **space)
        return DiskReading(row.disk._replace(folders=tuple(
            FolderDisk("added", Path(folder), "8:1", "ext4", None) for folder in folders)), row.space)

    watch.read(device("/writable", "/read-only", read_only=True, **WARNING))
    for _ in range(6):
        watch.read(device("/writable", read_only=False), unknown("/read-only"))
    assert state(watch) == {"read_only": "critical"}  # the free space is the same for every mount, so it ended


def recorded_levels(sessions, recorded):
    async def record(starts):
        recorded.append([(start.start_id, start.level) for start in starts])

    return host_levels.HostLevels(sessions, record=record)


async def test_each_round_stores_readings_levels_and_holds(clock, monitoring_db):  # noqa: F811
    _, session, factory_id = monitoring_db
    recorded = []
    levels = recorded_levels(session, recorded)
    async with session.begin() as db:
        db.add(HostReading(factory_id=factory_id, source_key="old", kind="disk",
                           observed_at=NOW - timedelta(hours=49), values=None))
    await levels.restore()

    levels.observe((disk(**CRITICAL), disk("8:2", "/tmp", **WARNING), unknown("/var/tmp")))
    await levels.store()

    async with session() as db:
        readings = {row.source_key: row.values for row in await db.scalars(select(HostReading))}
        stored = {(row.source_key, row.level) for row in await db.scalars(select(HostLevel))}
        holds = list(await db.scalars(select(HostHold)))
    assert set(readings) == {"8:1", "8:2", "folder:/var/tmp"} and readings["folder:/var/tmp"] is None
    assert readings["8:1"] == {"free_bytes": GIB, "total_bytes": 1000 * GIB, "free_files": 900, "total_files": 1000,
                               "read_only": False, "main": True, "folders": [["data", "/data"]]}
    assert stored == {("8:1", "critical"), ("8:2", "warning")}
    assert [(hold.disk_key, hold.reason, hold.last_read_at) for hold in holds] == [("8:1", "free_space", NOW)]
    assert sorted(level for _, level in recorded[-1]) == ["critical", "warning"]


async def stored_critical_level(clock, session, down_seconds):
    """A controller stores a critical level and stops. The next one starts `down_seconds` later."""
    first = recorded_levels(session, [])
    await first.restore()
    first.observe((disk(**CRITICAL),))
    await first.store()
    clock.seconds += down_seconds
    second = recorded_levels(session, [])
    await second.restore()
    return first, second


async def test_a_restart_in_the_middle_of_a_level_keeps_it(clock, monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    first, second = await stored_critical_level(clock, session, 600)
    assert ids(second) == ids(first) and second.holds().held == {("8:1", "free_space")}

    for _ in range(5):  # the better minutes count from the new start
        clock.seconds += 60
        second.observe((disk(),))
    assert second.holds().held == {("8:1", "free_space")}
    clock.seconds += 60
    second.observe((disk(),))
    assert second.levels() == {}


@pytest.mark.parametrize(("reading", "holds", "levels"), [
    (unknown(), False, 1), (disk(**CRITICAL), True, 1), (disk(), False, 0),
], ids=["unknown", "still-critical", "better"])
async def test_an_old_critical_level_holds_only_when_the_reading_shows_it(
        clock, monitoring_db, reading, holds, levels):  # noqa: F811
    _, session, _ = monitoring_db
    first, second = await stored_critical_level(clock, session, 660)
    assert second.holds().held == set() and ids(second) == ids(first)

    second.observe((reading,))
    assert bool(second.holds().held) is holds and len(second.levels()) == levels
    if levels:
        assert ids(second) == ids(first)  # no second message


async def test_the_hold_stays_in_memory_when_the_database_fails(clock):
    def sessions():
        raise OSError("disk full")

    recorded = []
    levels = recorded_levels(sessions, recorded)
    levels.observe((disk(**CRITICAL),))
    await levels.store()  # the readings are lost, the hold is not
    assert levels.holds() == (False, {("8:1", "free_space")})
    assert [level for _, level in recorded[-1]] == ["critical"]


async def test_a_slow_write_loses_no_round_and_no_start(clock, monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    calls, started, release = [], set(), asyncio.Event()

    async def record(starts):
        calls.append([start.level for start in starts])
        started.update(start.start_id for start in starts)
        await release.wait()

    levels = host_levels.HostLevels(session, record=record)
    levels.observe((disk(),))
    writing = asyncio.create_task(levels.store())
    async with asyncio.timeout(30):
        while not calls:
            await asyncio.sleep(0.01)
    for space in (WARNING, *[CRITICAL] * 11):
        clock.seconds += 60
        levels.observe((disk(**space),))
    release.set()
    await writing
    assert calls == [[], ["warning"], *[["critical"]] * 11] and len(started) == 2  # also the warning
    async with session() as db:  # the first was stored; then 10 minutes of rounds: the warning's sample went
        assert len(list(await db.scalars(select(HostReading)))) == 12


async def test_refused_writes_keep_ten_minutes_of_rounds(clock, monitoring_db, monkeypatch):  # noqa: F811
    _, session, _ = monitoring_db
    database, recorded = SimpleNamespace(down=True, refused=0), []

    def sessions():
        if database.down:
            database.refused += 1
            raise OSError("database")
        return session()

    levels = recorded_levels(sessions, recorded)
    for minute in range(13):
        clock.seconds = 60 * minute
        levels.observe((disk(**(CRITICAL if minute else WARNING)),))
        await levels.store()
    assert levels.holds().held == {("8:1", "free_space")}
    assert [level for _, level in recorded[0]] == ["warning"]  # told although nothing was stored

    database.down = False
    await levels.store()
    async with session() as db:
        stored = sorted(row.observed_at.replace(tzinfo=None) for row in await db.scalars(select(HostReading)))
        holds = [(hold.disk_key, hold.reason) for hold in await db.scalars(select(HostHold))]
    assert stored == [(NOW + timedelta(minutes=minute)).replace(tzinfo=None) for minute in range(2, 13)]
    assert holds == [("8:1", "free_space")]

    async def rows(model):
        async with session() as db:
            return len(list(await db.scalars(select(model))))

    database.down = True  # a failed round after longer than the queue: the sample goes, the holds stay
    levels.observe((disk(device="8:2", **CRITICAL),))
    clock.seconds += 660
    levels.observe(())
    database.down = False
    await levels.store()
    assert (await rows(HostReading), await rows(HostHold)) == (11, 2)

    # The running writer tries again while the reader fails: at a failed round, and by its own clock.
    for failed_round in (True, False):
        monkeypatch.setattr(host_levels, "RETRY_SECONDS", 60 if failed_round else 0.05, raising=False)
        clock.seconds += 60
        before = await rows(HostReading)
        async with asyncio.timeout(15):
            async with levels.running(Reader(0, disk(**CRITICAL))):
                while await rows(HostReading) < before + 1:  # the first round is stored
                    await asyncio.sleep(0.01)
                database.down, refused = True, database.refused
                clock.seconds += 60
                levels.observe((disk(**CRITICAL),))
                await until(lambda: database.refused > refused)
                database.down = False
                if failed_round:
                    levels.observe(())
                while await rows(HostReading) < before + 2:
                    await asyncio.sleep(0.01)


class Reader:
    """A reader that gives one round after `seconds`, or none. With `failed`, a failed round comes first."""

    def __init__(self, seconds=None, *rows, failed=False, slow_stop=0):
        self.seconds, self.rows, self.failed, self.on_readings = seconds, rows, failed, None
        self.slow_stop = slow_stop

    @asynccontextmanager
    async def running(self, first_after=None):
        assert first_after == 0
        if self.failed:
            asyncio.get_running_loop().call_soon(self.on_readings, ())
        if self.seconds is not None:
            asyncio.get_running_loop().call_later(self.seconds, self.on_readings, self.rows)
        yield
        await asyncio.sleep(self.slow_stop)  # the child process that takes its time to end


async def test_the_start_waits_for_the_first_reading(monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    levels = recorded_levels(session, [])
    async with asyncio.timeout(10):
        async with levels.running(Reader(0.2, disk(**CRITICAL), failed=True)):  # the reader tries again
            assert levels.holds().held == {("8:1", "free_space")}


@pytest.mark.parametrize("first", ["fallback", "unknown", "late"])
async def test_reader_fallback_uses_the_existing_first_read_hold(monitoring_db, disks, monkeypatch, first):  # noqa: F811
    _, session, _ = monitoring_db
    disks.folder(disks.base / "data", "data")
    disks.values["data"] = {"f_bavail": 0}
    monkeypatch.setattr(host_disks, "agent_views", lambda *_: [])
    rows = disks.reader.read([])
    levels = recorded_levels(session, [])
    monkeypatch.setattr(host_levels, "FIRST_READ_SECONDS", 0.2)
    reader = Reader(0.01, *rows) if first == "fallback" else (
        Reader(0.01, unknown()) if first == "unknown" else Reader())
    async with asyncio.timeout(10):
        async with levels.running(reader):
            assert levels.holds().held == ({("8:1", "free_space")} if first == "fallback" else set())
            levels.observe(rows)
            assert levels.holds().held == {("8:1", "free_space")}


async def test_a_reading_that_does_not_come_does_not_stop_the_start(
        clock, monitoring_db, monkeypatch):  # noqa: F811
    _, session, _ = monitoring_db
    monkeypatch.setattr(host_levels, "FIRST_READ_SECONDS", 0.2)
    await stored_critical_level(clock, session, 0)
    clock.seconds += 600
    levels = recorded_levels(session, [])
    async with asyncio.timeout(10):
        started = asyncio.get_running_loop().time()
        async with levels.running(Reader(failed=True)):  # nothing new, and the kept hold stays
            assert asyncio.get_running_loop().time() - started >= 0.2
            assert levels.holds() == (False, {("8:1", "free_space")})


def slow_restore(monkeypatch, fails=False):
    """The restore waits for `release`; then it goes on, or fails."""
    release, prepare = asyncio.Event(), host_levels.prepare_host_monitoring_start

    async def waiting(db, *, now):
        holds = await prepare(db, now=now)  # the cleanup: the writer lock is held from here
        await release.wait()
        if fails:
            raise OSError("database")
        return holds

    monkeypatch.setattr(host_levels, "prepare_host_monitoring_start", waiting)
    return release


async def until(condition):
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("restore", ["fast", "slow"])
@pytest.mark.parametrize(("age", "reading", "last"), [
    (540, {}, {}), (540, WARNING, {"free_space": "warning"}), (540, CRITICAL, {"free_space": "critical"}),
    (660, {}, {}),
], ids=["healthy", "weaker", "critical", "healthy-after-an-old-hold"])
async def test_a_kept_hold_counts_when_a_slow_restore_ends(
        clock, monitoring_db, monkeypatch, age, reading, last, restore):  # noqa: F811
    _, session, _ = monitoring_db
    await stored_critical_level(clock, session, 0)
    clock.seconds += age  # up to 10 minutes after the last reading, the hold is kept
    monkeypatch.setattr(host_levels, "FIRST_READ_SECONDS", 0.05)
    release, recorded = slow_restore(monkeypatch), []
    levels = recorded_levels(session, recorded)
    held = {("8:1", "free_space")} if age <= 600 else set()
    async with asyncio.timeout(30):
        async with levels.running(Reader()):
            if restore == "fast":
                release.set()
                await until(lambda: not levels.holds().restoring)
            for minute in range(6):
                clock.seconds += 60 if minute else 0
                levels.observe((disk(**reading),))
                if minute == 2:  # the slow one ends now: the age of the hold counts to the start
                    read_at = host_levels._now().replace(tzinfo=None)
                    release.set()
                    await until(lambda: len(recorded) == 3)
                    async with session() as db:  # what a second restart would read
                        stored = [hold.last_read_at.replace(tzinfo=None) for hold in await db.scalars(select(HostHold))]
                    assert stored == ([read_at] if held else [])
                    assert levels.holds() == (False, held) and (held or not any(recorded))
                elif minute == 4:
                    assert levels.holds().held == held
            assert state(levels) == last  # five minutes after the first reading


@pytest.mark.parametrize(("ending", "stop"), [
    ("error", False), ("time-limit", False), ("restored", True), ("time-limit", True),
], ids=["error", "time-limit", "stop-before-the-limit", "stop-past-the-limit"])
async def test_a_restore_that_fails_or_takes_too_long_keeps_no_hold(
        clock, monitoring_db, monkeypatch, caplog, ending, stop):  # noqa: F811
    path, session, _ = monitoring_db
    await stored_critical_level(clock, session, 0)
    monkeypatch.setattr(host_levels, "FIRST_READ_SECONDS", 0.05)
    if ending == "time-limit":
        monkeypatch.setattr(host_levels, "RESTORE_LIMIT_SECONDS", 0.4)
    release, recorded = slow_restore(monkeypatch, fails=ending == "error"), []
    levels = recorded_levels(session, recorded)
    async with asyncio.timeout(30):
        async with levels.running(Reader(0, disk("8:2", "/new", **CRITICAL))):
            assert levels.holds() == (True, {("8:2", "free_space")}) and recorded == []
            if ending == "error":
                release.set()
            if not stop:
                await until(lambda: recorded)
                other = sqlite3.connect(path, timeout=1)  # another writer can write at once
                other.execute("BEGIN IMMEDIATE")
                other.close()
            elif ending == "restored":
                asyncio.get_running_loop().call_later(0.2, release.set)
        release.set()  # a late end changes nothing
        await asyncio.sleep(0.2)
    held = {("8:2", "free_space")} | ({("8:1", "free_space")} if ending == "restored" else set())
    assert levels.holds() == (False, held) and set(levels.levels()) == held and len(recorded[-1]) == len(held)
    async with session() as db:  # also a stop keeps what was seen
        assert {(hold.disk_key, hold.reason) for hold in await db.scalars(select(HostHold))} == held
    assert [record.message for record in caplog.records if "not restored" in record.message] == (
        [] if ending == "restored" else
        ["Host levels: the kept holds are not restored: " + ("OSError" if ending == "error" else "no answer")])


@pytest.mark.parametrize("next_reading", [CRITICAL, {}], ids=["still-critical", "better"])
async def test_a_stop_that_cannot_write_is_short_and_counts_the_lost_rounds(
        clock, monitoring_db, monkeypatch, caplog, next_reading):  # noqa: F811
    path, session, _ = monitoring_db
    stop_broken_connections_at_once(session.kw["bind"].sync_engine)  # as the engine of the application (#3185)
    monkeypatch.setattr(host_levels, "STOP_SECONDS", 3.0)
    levels, loop = recorded_levels(session, []), asyncio.get_running_loop()

    async def readings():
        async with session() as db:
            return len(list(await db.scalars(select(HostReading))))

    engine, threads = session.kw["bind"], set()  # the worker threads of the connections that this case uses

    def used(connection, *_):
        threads.add(connection.driver_connection._thread)

    event.listen(engine.sync_engine, "checkout", used)
    other = sqlite3.connect(path)
    try:
        async with asyncio.timeout(20):
            async with levels.running(Reader(0, disk(**WARNING), slow_stop=2.5)):
                while not await readings():
                    await asyncio.sleep(0.01)
                other.execute("BEGIN IMMEDIATE")  # from now the database refuses every write
                clock.seconds += 60
                levels.observe((disk(**CRITICAL),))
                assert levels.holds().held == {("8:1", "free_space")}
                stopping = loop.time()
            assert loop.time() - stopping < 4.5  # one budget: the reader's 2.5 seconds are a part of it
    finally:
        other.close()
    # The stop does not wait for what still runs. Let it end while this loop runs: a worker thread reports to it.
    assert any(thread.is_alive() for thread in threads)  # else the wait below checks nothing
    await engine.dispose()
    await until(lambda: not any(thread.is_alive() for thread in threads))
    assert [record.message for record in caplog.records if record.name == host_levels.__name__] == [
        "Host levels: 1 rounds were not stored"]

    second = recorded_levels(session, [])  # the next start: the first reading decides
    async with asyncio.timeout(20):
        async with second.running(Reader(0, disk(**next_reading))):
            await until(lambda: not second.holds().restoring)
            assert second.holds().held == ({("8:1", "free_space")} if next_reading else set())


ONE_ROUND = """
import json, sys
sys.stdin.readline()
folders = [["data", "/data", "8:1", "ext4", None]]
print(json.dumps([[["8:1", "ext4", folders, True], [1, 1000, 1, 1000, False]]]), flush=True)
sys.stdin.read()
"""


async def test_the_reader_gives_its_first_round_to_the_levels(monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    reader = host_reader.HostReader(session, [sys.executable, "-c", ONE_ROUND])
    levels = recorded_levels(session, [])
    started = asyncio.get_running_loop().time()
    async with asyncio.timeout(30):
        async with levels.running(reader):
            assert ("8:1", "free_space") in levels.holds().held
            assert asyncio.get_running_loop().time() - started < host_reader.FIRST_SECONDS
            async with session() as db:  # and the reading is stored, beside the reader
                while not list(await db.scalars(select(HostReading))):
                    await asyncio.sleep(0.01)


async def test_configured_limits_and_holds(watch, monkeypatch):
    from app.services import host_settings

    monkeypatch.setattr(host_settings, "_overrides", {"free_critical_gib": 10, "hold_free_space": False})
    watch.read(disk(free=8 * GIB, files=1))
    assert state(watch) == {"free_space": "critical", "free_files": "critical"}
    assert watch.holds().held == {("8:1", "free_files")}
    monkeypatch.setattr(host_settings, "_overrides", {"free_critical_gib": 10})
    assert watch.holds().held == {("8:1", "free_files"), ("8:1", "free_space")}


async def test_configured_hold_persists_only_enabled(monitoring_db, monkeypatch):
    from app.services import host_settings

    _, session, _ = monitoring_db
    levels = recorded_levels(session, [])
    monkeypatch.setattr(host_settings, "_overrides", {"hold_free_space": False})
    levels.observe((disk(**CRITICAL, files=1),))
    await levels.store()
    async with session() as db:
        assert {hold.reason for hold in await db.scalars(select(HostHold))} == {"free_files"}
        assert {level.reason for level in await db.scalars(select(HostLevel))} == {"free_files", "free_space"}


@pytest.mark.parametrize(("path", "reason"), [
    (None, "windows_no_answer"), (Path("/mnt/d"), "cannot_read"), (Path("/mnt/d"), "no_answer")])
async def test_the_windows_drive_has_its_own_hold_setting_and_unknown_answer(watch, monkeypatch, path, reason):
    from app.services import host_settings

    drive = disk(device="windows:D", folder="/mnt/d", **CRITICAL)
    silent = DiskReading(Disk(None, None, (FolderDisk("windows_drive", path, None, None, reason),), False), None)
    watch.read(disk(**CRITICAL), drive)
    assert watch.holds().held == {("8:1", "free_space"), ("windows:D", "free_space")}
    monkeypatch.setattr(host_settings, "_overrides", {"hold_windows": False})
    assert watch.holds().held == {("8:1", "free_space")}
    monkeypatch.setattr(host_settings, "_overrides", {})

    for _ in range(7):  # another Linux disk took the place of the first: its level ends, the silent drive keeps its own
        watch.read(silent, disk(device="8:2"))
    assert watch.holds().held == {("windows:D", "free_space")}


SPACE, OTHER = ("8:1", "free_space"), ("8:2", "free_space")
HOURS = 3600


async def allowed(_db):
    """The route checks who asks. These tests are about what happens then."""


async def grant(levels, sessions, key=SPACE, check=allowed):
    async with sessions() as db:
        return await levels.start_exception(db, key, audit.derive_actor(actor_kind="operator"), check)


async def exception_events(sessions):
    async with sessions() as db:
        assert len(list(await db.scalars(select(HostHoldException)))) <= 1
        return [(event.event_kind.removeprefix("host_hold_exception_"), event.sanitized_reason, event.actor_kind)
                for event in await db.scalars(select(FactoryAuditEvent).order_by(FactoryAuditEvent.id))]


@pytest.fixture
def excepted(clock, monitoring_db):  # noqa: F811
    """A disk that holds new work, and the database of its exception."""
    _, sessions, _ = monitoring_db
    levels = recorded_levels(sessions, [])

    def read(*rows, seconds=60):
        clock.seconds += seconds
        levels.observe(rows)

    levels.read = read
    read(disk(**CRITICAL), disk("8:2", "/tmp", **CRITICAL))
    return levels, sessions


@pytest.mark.parametrize("end", ["4 hours", "wall clock", "steady clock", "problem", "admin"])
async def test_an_exception_ends_and_work_waits_again(excepted, clock, monkeypatch, end):
    """#3705. Each end counts at once, and the audit log has one entry for it."""
    levels, sessions = excepted
    granted = await grant(levels, sessions)
    assert levels.holds() == (False, {OTHER}) and levels.levels()[SPACE].level == "critical"
    for row in (disk(**CRITICAL), unknown()):  # neither a repeated nor an unknown reading ends it
        levels.read(row, disk("8:2", "/tmp", **CRITICAL))
        assert set(levels.exceptions()) == {SPACE}
    if end != "problem":
        clock.seconds = 60 + 4 * HOURS - 1
        assert set(levels.exceptions()) == {SPACE}

    reason, actor = "expired", "system"
    if end == "4 hours":
        clock.seconds += 1
    elif end == "wall clock":  # the host slept: only the wall clock went on
        monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(hours=5))
    elif end == "steady clock":  # someone set the wall clock back
        monkeypatch.setattr(host_levels, "_now", lambda: NOW - timedelta(days=1))
        clock.seconds += 1
    elif end == "problem":
        reason = "problem_ended"
        for _ in range(6):
            levels.read(disk(), disk("8:2", "/tmp", **CRITICAL))
    else:
        reason, actor = "ended_by_admin", "operator"
        assert levels.end_exception(granted.id, audit.derive_actor(actor_kind="operator"))
        assert not levels.end_exception(granted.id, audit.derive_actor(actor_kind="operator"))
    assert not levels.exceptions()
    if end == "problem":
        assert levels.holds().held == {OTHER}
        levels.read(disk(**CRITICAL), disk("8:2", "/tmp", **CRITICAL))  # the same condition again is a new problem
    assert levels.holds().held == {SPACE, OTHER}

    levels.observe(())  # also a failed round notes the end
    await levels.store_ended_exceptions()
    await levels.store_ended_exceptions()
    assert await exception_events(sessions) == [("started", None, "operator"), ("ended", reason, actor)]


async def test_an_exception_is_only_for_a_problem_that_holds_and_never_longer(excepted, clock):
    """#3705. A refused request changes nothing, so nobody extends an exception."""
    levels, sessions = excepted
    first = await grant(levels, sessions)
    clock.seconds += HOURS
    for key, code in ((SPACE, "exception_running"), (("8:1", "read_only"), "no_hold"), (("8:9", "free_space"), "no_hold")):
        with pytest.raises(host_levels.ExceptionRefused, match=code):
            await grant(levels, sessions, key)
    levels._restoring = True
    with pytest.raises(host_levels.ExceptionRefused, match="restoring"):
        await grant(levels, sessions, OTHER)
    levels._restoring = False
    assert levels.exceptions() == {SPACE: first}
    assert await exception_events(sessions) == [("started", None, "operator")]


async def test_two_requests_at_once_start_one_exception(excepted):
    levels, sessions = excepted
    both = await asyncio.gather(*(grant(levels, sessions) for _ in range(2)), return_exceptions=True)
    assert sorted(type(one).__name__ for one in both) == ["ExceptionRefused", "HoldException"]
    assert await exception_events(sessions) == [("started", None, "operator")]


async def test_a_problem_that_ends_during_the_store_starts_no_exception(excepted):
    levels, sessions = excepted

    async def ends_meanwhile(_db):
        original, levels._levels = levels._levels, {OTHER: levels._levels[OTHER]}
        assert original.keys() == {SPACE, OTHER}

    with pytest.raises(host_levels.ExceptionRefused, match="no_hold"):
        await grant(levels, sessions, check=ends_meanwhile)
    levels.read(disk(**CRITICAL), disk("8:2", "/tmp", **CRITICAL))

    async with sessions() as db:
        commit, commits = db.commit, []

        async def commit_and_end():
            await commit()
            commits.append(1)
            if len(commits) == 2:  # stored: now the same condition starts again as a new problem
                levels._levels[SPACE] = host_levels.Level("critical", NOW, host_levels.uuid4(), NOW)

        db.commit = commit_and_end
        with pytest.raises(host_levels.ExceptionRefused, match="no_hold"):
            await levels.start_exception(db, SPACE, audit.derive_actor(actor_kind="operator"), allowed)
    assert levels.holds().held == {SPACE, OTHER}
    await levels.store_ended_exceptions()
    assert await exception_events(sessions) == [
        ("started", None, "operator"), ("ended", "problem_ended", "system")]


async def test_a_database_that_refuses_starts_no_exception_and_delays_no_end(excepted, monkeypatch):
    """#3705. The start is stored before it counts. The end counts first, and its row and entry follow."""
    levels, sessions = excepted
    record = audit.record_event

    async def refuse(*_, **__):
        raise OSError("disk full")

    monkeypatch.setattr(audit, "record_event", refuse)
    with pytest.raises(OSError):
        await grant(levels, sessions)
    assert not levels.exceptions() and levels.holds().held == {SPACE, OTHER}
    monkeypatch.setattr(audit, "record_event", record)

    monkeypatch.setattr(host_levels, "RETRY_SECONDS", 0.05)
    async with asyncio.timeout(30), levels.running(Reader(0, disk(**CRITICAL))):  # with the real writer
        granted = await grant(levels, sessions)
        monkeypatch.setattr(audit, "record_event", refuse)
        levels.end_exception(granted.id, audit.derive_actor(actor_kind="operator"))
        await levels.store_ended_exceptions()
        assert levels.holds().held == {SPACE}
        assert await exception_events(sessions) == [("started", None, "operator")]
        monkeypatch.setattr(audit, "record_event", record)
        while len(await exception_events(sessions)) < 2:
            await asyncio.sleep(0.02)
    assert await exception_events(sessions) == [("started", None, "operator"), ("ended", "ended_by_admin", "operator")]


@pytest.mark.parametrize("seconds, held, end", [
    (60, {SPACE, OTHER}, ("ended_on_start", None, "system")),
    (4 * HOURS + 1, set(), ("ended", "expired", "system"))])  # the stored holds are too old as well
async def test_no_exception_after_a_start_with_a_restored_backup(excepted, clock, tmp_path, seconds, held, end):
    levels, sessions = excepted
    await grant(levels, sessions)
    await levels.store()
    async with sessions() as db:  # the hold stays stored, whatever the exception says
        assert {(row.disk_key, row.reason) for row in await db.scalars(select(HostHold))} == {SPACE, OTHER}
        source = db.get_bind().url.database
    backup = tmp_path / "backup.db"
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(backup)) as copy:
        original.backup(copy)
    clock.seconds += seconds
    engine = create_async_engine(f"sqlite+aiosqlite:///{backup}")
    try:
        restored = async_sessionmaker(engine, expire_on_commit=False)
        second = recorded_levels(restored, [])
        await second.restore()
        assert second.holds().held == held and not second.exceptions()
        assert await exception_events(restored) == [("started", None, "operator"), end]
    finally:
        await engine.dispose()
