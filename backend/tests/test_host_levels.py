"""Levels and holds from the disk readings (#3442)."""
import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.database import HostHold, HostLevel, HostReading
from app.services import host_levels, host_reader
from app.services.host_disks import Disk, FolderDisk
from app.services.host_reader_process import DiskReading, Space
from tests.test_host_monitoring_storage import NOW, monitoring_db  # noqa: F401 - the fixture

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
    assert state(watch) == {"free_space": "warning"} and watch.holds() == set()
    warning = ids(watch)

    watch.read(disk(**CRITICAL))  # worse acts at once, and is a new start
    assert state(watch) == {"free_space": "critical"} and watch.holds() == {("8:1", "free_space")}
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
    assert state(watch) == {"free_space": "warning"} and watch.holds() == set()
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
    assert watch.holds() == {("8:1", "free_space")}

    for rows in (disk(), unknown(), disk()):  # an unknown reading also breaks the better minutes
        for _ in range(4):
            watch.read(rows)
    assert watch.holds() == {("8:1", "free_space")}


async def test_a_pause_in_the_rounds_starts_the_five_minutes_again(watch):
    watch.read(disk(**WARNING))
    watch.read(disk())
    watch.read(disk(), seconds=600)
    assert state(watch) == {"free_space": "warning"}


async def test_a_disk_that_is_no_longer_watched_ends_its_level(watch):
    other = disk("8:2", "/tmp")
    watch.read(disk(**CRITICAL), other)
    for _ in range(6):
        watch.read(other, unknown("/data"))  # its own folder is unknown: it can still be there
    assert state(watch) == {"free_space": "critical"}

    for _ in range(6):
        watch.read(other, unknown("/elsewhere"))
    assert state(watch) == {}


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
    assert ids(second) == ids(first) and second.holds() == {("8:1", "free_space")}

    for _ in range(5):  # the better minutes count from the new start
        clock.seconds += 60
        second.observe((disk(),))
    assert second.holds() == {("8:1", "free_space")}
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
    assert second.holds() == set() and ids(second) == ids(first)

    second.observe((reading,))
    assert bool(second.holds()) is holds and len(second.levels()) == levels
    if levels:
        assert ids(second) == ids(first)  # no second message


async def test_the_hold_stays_in_memory_when_the_database_fails(clock, monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    first = recorded_levels(session, [])
    await first.restore()
    first.observe((disk(**CRITICAL),))
    await first.store()
    database = SimpleNamespace(down=True)

    def sessions():
        if database.down:
            raise OSError("disk full")
        return session()

    recorded = []
    second = recorded_levels(sessions, recorded)
    second.observe((disk(**CRITICAL),))
    await second.store()
    assert second.holds() == {("8:1", "free_space")}
    assert recorded == []  # without the stored levels, a list would end them and start new ones

    database.down = False
    await second.store()
    assert ids(second) == ids(first)
    assert [level for _, level in recorded[-1]] == ["critical"]


class Reader:
    """A reader that gives one round after `seconds`, or none."""

    def __init__(self, seconds=None, *rows):
        self.seconds, self.rows, self.on_readings = seconds, rows, None

    @asynccontextmanager
    async def running(self, first_after=None):
        assert first_after == 0
        if self.seconds is not None:
            asyncio.get_running_loop().call_later(self.seconds, self.on_readings, self.rows)
        yield


async def test_the_start_waits_for_the_first_reading(monitoring_db):  # noqa: F811
    _, session, _ = monitoring_db
    levels = recorded_levels(session, [])
    async with asyncio.timeout(10):
        async with levels.running(Reader(0.2, disk(**CRITICAL))):
            assert levels.holds() == {("8:1", "free_space")}


@pytest.mark.parametrize("kept", [False, True], ids=["nothing-kept", "kept-hold"])
async def test_a_reading_that_does_not_come_does_not_stop_the_start(
        clock, monitoring_db, monkeypatch, kept):  # noqa: F811
    _, session, _ = monitoring_db
    monkeypatch.setattr(host_levels, "FIRST_READ_SECONDS", 0.2)
    if kept:
        before = recorded_levels(session, [])
        await before.restore()
        before.observe((disk(**CRITICAL),))
        await before.store()
        clock.seconds += 600
    levels = recorded_levels(session, [])
    async with asyncio.timeout(10):
        async with levels.running(Reader()):  # without a reading: nothing new, and a kept hold stays
            assert levels.holds() == ({("8:1", "free_space")} if kept else set())
            assert len(levels.levels()) == kept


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
            assert ("8:1", "free_space") in levels.holds()
            assert asyncio.get_running_loop().time() - started < host_reader.FIRST_SECONDS
