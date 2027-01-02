"""The separate process that reads the disks (#3441). Disks, mount tables and the agents' view are fakes."""
import asyncio
import gc
import os
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import host_disks, host_reader, host_reader_process, host_windows_drive
from app.services.host_disks import Folder, Mount
from app.services.host_levels import levels_of

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def disks(tmp_path, monkeypatch):
    """Folders on "/" and on fake disks below `base`. A disk in `hangs` answers after its event is set."""
    base = tmp_path.resolve()
    fake = SimpleNamespace(base=base, mounts=[Mount(1, 1, "8:1", "/", "/", "ext4")], folders=[], hangs={}, asked=[],
                           values={}, step="statvfs")

    def disk(name):
        (base / name).mkdir()
        fake.mounts.append(Mount(len(fake.mounts) + 1, 1, f"0:{len(fake.mounts)}", "/", str(base / name), "ext4"))
        return base / name

    def folder(path, role="added"):
        path.mkdir(exist_ok=True)
        fake.folders.append(Folder(role, path))
        return path

    def hang(step, real):
        def call(path, *args, **options):
            for name, event in fake.hangs.items():
                if step == fake.step and Path(path).is_relative_to(base / name):
                    fake.asked.append(str(path))
                    event.wait(30)
            return real(path, *args, **options)
        return call

    def statvfs(path):
        return SimpleNamespace(**{"f_bavail": 5, "f_blocks": 10, "f_frsize": 4096, "f_favail": 3, "f_files": 9,
                                  "f_flag": 0} | fake.values.get(Path(path).name, {}))

    def read():
        return {str(entry.path.relative_to(base)): (entry.reason, row.space)
                for row in fake.reader.read([]) for entry in row.disk.folders}

    monkeypatch.setattr(host_reader_process, "READ_SECONDS", 1.0)
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: None)
    monkeypatch.setattr(host_disks, "agent_account", lambda *_: "agent")
    monkeypatch.setattr(host_disks, "watched_folders", lambda *_, **__: list(fake.folders))
    monkeypatch.setattr(host_disks, "read_mounts", lambda _: list(fake.mounts))
    monkeypatch.setattr(host_disks, "agent_views", lambda *_: [list(fake.mounts)])
    monkeypatch.setattr(os, "lstat", hang("lstat", os.lstat))
    monkeypatch.setattr(os, "statvfs", hang("statvfs", statvfs))
    fake.disk, fake.folder, fake.read, fake.reader = disk, folder, read, host_reader_process.Reader()
    gc.disable()  # a collection can take longer than a reading may
    yield fake
    gc.enable()
    for event in fake.hangs.values():
        event.set()


def until(condition, seconds=15):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.parametrize("step", ["lstat", "statvfs"])
def test_a_disk_that_hangs_blocks_only_its_own_reading(disks, step):
    bad = disks.disk("bad")
    (disks.base / "link").symlink_to(bad / "one")
    disks.folders.append(Folder("system", disks.base / "link"))  # on the good disk, but it leads to the bad one
    disks.folder(bad / "one"), disks.folder(bad / "two"), disks.folder(disks.base / "good")
    disks.step, disks.hangs["bad"] = step, threading.Event()
    before = threading.active_count()

    for free in (5, 4, 3):
        disks.values["good"] = {"f_bavail": free}
        found = disks.read()
        assert found.pop("good") == (None, (free * 4096, 40960, 3, 9, False))
        assert set(found.values()) == {("no_answer", None)}
        until(lambda: threading.active_count() == before + 1)
        assert len(disks.asked) == 1

    disks.hangs.pop("bad").set()
    until(lambda: threading.active_count() == before)
    assert {reason for reason, _ in disks.read().values()} == {None}


def test_a_hanging_disk_does_not_stop_the_disks_mounted_below_it(disks):
    healthy = disks.disk("healthy")
    disks.folder(disks.base / "data", "data"), disks.folder(healthy), disks.folder(healthy / "sub")
    (healthy / "link").symlink_to(healthy / "sub")
    disks.folders += [Folder("system", healthy / "link"), Folder("added", healthy / ".." / "healthy")]
    assert disks.read()["data"][0] is None
    disks.hangs["data"] = threading.Event()

    for free in (5, 4, 3):
        disks.values |= {"healthy": {"f_bavail": free}, "sub": {"f_bavail": free}}
        found = disks.read()
        assert found["data"] == ("no_answer", None)
        assert [found[name][1].free_bytes for name in ("healthy", "healthy/sub")] == [free * 4096] * 2
        assert found["healthy/../healthy"] == ("no_answer", None)  # the mount table does not prove a way with ".."
    assert len(disks.asked) == 1


def test_the_number_of_waiting_reads_has_a_limit(disks):
    for number in range(host_reader_process.MAX_WAITING + 3):
        disks.hangs[f"bad{number}"] = threading.Event()
        disks.folder(disks.disk(f"bad{number}"))

    for _ in range(2):
        assert set(disks.read().values()) == {("no_answer", None)}
        assert len(disks.asked) == host_reader_process.MAX_WAITING


@pytest.mark.parametrize("module, step, reason", [
    (host_reader_process, "load_layout", None), (host_disks, "agent_views", "agents_view_unknown")])
def test_a_support_step_that_hangs_is_not_started_again(disks, monkeypatch, module, step, reason):
    disks.folder(disks.base / "good")
    assert disks.read()["good"][0] is None
    calls, event = [], disks.hangs.setdefault(step, threading.Event())
    monkeypatch.setattr(host_reader_process, "AGENTS_SECONDS", 1.0)
    monkeypatch.setattr(module, step, lambda *_: calls.append(1) or event.wait(30) and None)

    assert [disks.read()["good"][0] for _ in range(2)] == [reason] * 2  # the last known folders stay
    assert len(calls) == 1


def test_only_proven_values_are_given(disks, monkeypatch):
    twice, moved, door = disks.disk("twice"), disks.disk("moved"), disks.disk("door")
    (door / "link").symlink_to(disks.base / "behind")
    disks.folder(disks.base / "behind"), disks.folders.append(Folder("system", door / "link"))
    disks.folders.pop(0)
    disks.folder(twice), disks.folder(disks.base / "data", "data"), disks.folder(moved)
    disks.mounts[1] = disks.mounts[1]._replace(device="8:1")  # the main disk, mounted again and read-only
    disks.folder(disks.disk("no_files")), disks.folder(disks.disk("no_size")), disks.folder(disks.disk("error"))
    disks.values |= {"twice": {"f_flag": os.ST_RDONLY}, "no_files": {"f_files": 0, "f_favail": 0},
                     "no_size": {"f_blocks": 0, "f_bavail": 0}}
    answer = os.statvfs

    def statvfs(path):
        if Path(path).name == "error":
            raise PermissionError
        if Path(path).name == "moved":
            disks.mounts = [mount for mount in disks.mounts if mount.point not in (str(moved), str(door))]
        return answer(path)

    monkeypatch.setattr(os, "statvfs", statvfs)

    assert disks.read() == {
        "twice": (None, (20480, 40960, 3, 9, True)), "data": (None, (20480, 40960, 3, 9, True)),
        "no_files": (None, (20480, 40960, None, None, False)), "no_size": ("cannot_read", None),
        "error": ("cannot_read", None), "moved": ("mount_changed", None),
        "behind": ("mount_changed", None)}  # the link to it was on a mount that is gone


def test_fallback_requires_the_readers_mount_table(disks, monkeypatch):
    disks.folder(disks.base / "data", "data")
    monkeypatch.setattr(host_disks, "agent_views", lambda *_: [])
    assert disks.read()["data"][0] is None
    monkeypatch.setattr(host_disks, "read_mounts", lambda _: None)
    assert disks.read()["data"] == ("not_visible", None)


# The real process, with a fake disk that hangs at `hangs`. In its first life it can fail as `failure` says.
CHILD = """
import os, sys, time
from pathlib import Path
backend, base, failure = sys.argv[1:]
os.chdir(base)
sys.path.insert(0, backend)
from app.services import host_disks, host_reader_process as child
from app.services.host_disks import Folder, Mount
mounts = [Mount(1, 1, "8:1", "/", "/", "ext4"), Mount(2, 1, "0:9", "/", base + "/hangs", "ext4")]
host_disks.read_mounts = lambda process: mounts
host_disks.agent_views = lambda *args: [mounts]
host_disks.agent_account = lambda *_: "agent"
host_disks.watched_folders = lambda found, workspaces, added=(), **_: [Folder("added", Path(path)) for path in [*workspaces, *added]]
child.load_layout, child.READ_SECONDS, real = lambda: None, 1.0, os.statvfs
def statvfs(path):
    if path.name == "hangs":
        Path(base, "hanging").touch()
        time.sleep(600)
    return real(path)
os.statvfs = statvfs
if failure == "layout":
    child.load_layout = lambda: time.sleep(600)
elif failure and not Path(base, "failed").exists():
    Path(base, "failed").touch()
    sys.stdin.readline()
    if failure == "wrong":
        print("[1]", flush=True)
    time.sleep(600)
child.main()
"""


def database(scalars):
    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(scalars=scalars)

    return sessions


@pytest.fixture
def controller(tmp_path, monkeypatch):
    """The controller's side with a real process, and the workspaces `good` and `hangs`."""
    base = tmp_path.resolve()
    paths = [str(base / name) for name in ("good", "hangs")]
    for path in paths:
        os.mkdir(path)

    async def scalars(_):
        return paths

    for name, seconds in {"FIRST": 0, "INTERVAL": 0.2, "RETRY": 0.1}.items():
        monkeypatch.setattr(host_reader, f"{name}_SECONDS", seconds)
    return lambda failure="": host_reader.HostReader(
        database(scalars), [sys.executable, "-c", CHILD, str(BACKEND), str(base), failure])


async def values(reader):
    async with asyncio.timeout(30):
        while (found := reader.readings()) is None:
            await asyncio.sleep(0.01)
    return {row.disk.folders[0].path.name: row.space for row in found}


async def next_values(reader):
    last = reader._read_at
    async with asyncio.timeout(30):
        while reader._read_at == last:
            await asyncio.sleep(0.01)
    return await values(reader)


class DriverError(Exception):
    """As of a server that starts: neither an OSError nor an error of SQLAlchemy."""


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionRefusedError, FileNotFoundError, DriverError])
async def test_a_database_server_that_is_down_leaves_the_last_known_folders(controller, error):
    reader, failed = controller(), []

    async def down(_):
        failed.append(1)
        raise error

    async with reader.running():
        await values(reader)
        process, reader._sessions = reader._process, database(down)
        while len(failed) < 2:
            found = await next_values(reader)
        assert set(found) == {"good", "hangs"}
        assert reader._process is process


@pytest.mark.asyncio
async def test_a_database_that_does_not_answer_does_not_stop_the_readings(controller, tmp_path, monkeypatch):
    monkeypatch.setattr(host_reader, "QUERY_SECONDS", 0.1)
    reader, asked, answer = controller(), [], asyncio.Event()

    async def silent(_):
        asked.append(1)
        await answer.wait()
        return [str(tmp_path.resolve() / "good")]

    async with reader.running():
        await values(reader)
        process, reader._sessions = reader._process, database(silent)
        for _ in range(3):
            assert set(await next_values(reader)) == {"good", "hangs"}
        assert len(asked) == 1
        assert reader._process is process
        answer.set()  # the late answer counts in a later round
        async with asyncio.timeout(30):
            while set(await next_values(reader)) != {"good"}:
                pass


@pytest.mark.asyncio
async def test_the_shutdown_does_not_wait_for_a_query_that_does_not_end(controller, monkeypatch):
    monkeypatch.setattr(host_reader, "QUERY_SECONDS", 0.1)
    reader, release = controller(), asyncio.Event()

    async def stuck(_):
        while not release.is_set():
            with suppress(asyncio.CancelledError):
                await release.wait()
        return []

    reader._sessions = database(stuck)
    asyncio.get_running_loop().call_later(20, release.set)  # so that a failure cannot hang the tests
    async with reader.running():
        async with asyncio.timeout(10):
            while not reader._read_at:
                await asyncio.sleep(0.01)
    assert not release.is_set()
    release.set()


@pytest.mark.asyncio
async def test_the_controller_keeps_working_while_a_disk_hangs(controller, tmp_path, monkeypatch):
    reader, turns = controller(), []

    async def tick():
        while True:
            turns.append(await asyncio.sleep(0.01))

    ticks = asyncio.create_task(tick())
    async with reader.running():
        found, real = await values(reader), os.statvfs(tmp_path)
        assert len(turns) > 20  # the first round waits a second for the disk, and the loop turned all the time
        assert found["hangs"] is None
        assert found["good"].total_bytes == real.f_blocks * real.f_frsize
        process, first = reader._process, reader._read_at
        async with asyncio.timeout(30):
            while reader._read_at == first:
                await asyncio.sleep(0.01)
        assert reader._process is process
        monkeypatch.setattr(host_reader, "STALE_SECONDS", 0)
        assert reader.readings() is None
    ticks.cancel()

    assert process.returncode == 0  # ended by itself, not killed
    assert reader.readings() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["killed", "silent", "wrong"])
async def test_a_process_that_fails_is_replaced(controller, monkeypatch, failure):
    if failure == "silent":
        monkeypatch.setattr(host_reader, "ANSWER_SECONDS", 4)
    reader = controller("" if failure == "killed" else failure)
    rounds = []
    reader.on_readings = rounds.append
    async with reader.running():
        async with asyncio.timeout(30):
            while reader._process is None:
                await asyncio.sleep(0.01)
            first = reader._process
            if failure == "killed":
                await values(reader)
                first.kill()
            while reader._process is first:
                assert failure == "killed" or reader.readings() is None
                await asyncio.sleep(0.01)
        assert reader.readings() is None
        assert first.returncode is not None
        assert () in rounds  # the failed round is told as one without readings
        assert (await values(reader))["good"] is not None


@pytest.mark.asyncio
async def test_a_new_process_that_finds_no_folders_knows_nothing(controller):
    reader = controller("layout")
    rounds = []
    reader.on_readings = rounds.append
    async with reader.running():
        async with asyncio.timeout(30):
            while not reader._read_at:
                await asyncio.sleep(0.01)
        assert reader.readings() is None and rounds[0] == ()


@pytest.mark.asyncio
async def test_a_round_starts_a_minute_after_the_start_of_the_last_one(controller, monkeypatch):
    clock, reads, starts, waits = SimpleNamespace(now=0.0), [35, 5, 130], [], []

    async def readline():
        clock.now += reads[len(starts) - 1]
        return b"[]"

    async def wait_for(ended, seconds):
        ended.close()
        waits.append(seconds)
        if len(waits) == len(reads):
            await asyncio.Event().wait()
        clock.now += seconds
        raise TimeoutError

    reader = controller()
    stream = SimpleNamespace(write=lambda _: starts.append(clock.now), drain=lambda: asyncio.sleep(0), readline=readline)
    reader._process = SimpleNamespace(stdin=stream, stdout=stream, wait=lambda: asyncio.sleep(0))
    monkeypatch.setattr(host_reader, "INTERVAL_SECONDS", 60)
    monkeypatch.setattr(host_reader, "monotonic", lambda: clock.now)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    rounds = asyncio.create_task(reader._run())
    async with asyncio.timeout(10):
        while len(waits) < len(reads):
            await asyncio.sleep(0.01)
    rounds.cancel()

    assert (starts, waits) == ([0, 60, 120], [25, 55, 50])


@pytest.mark.asyncio
async def test_no_second_process_starts_while_the_old_one_cannot_end(controller, monkeypatch):
    started, gone = [], asyncio.Event()

    async def start(*_, **__):
        stream = SimpleNamespace(write=lambda _: None, drain=lambda: asyncio.sleep(0), close=lambda: None,
                                 readline=lambda: asyncio.sleep(0, b""))
        started.append(SimpleNamespace(stdin=stream, stdout=stream, kill=lambda: None, wait=gone.wait))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(host_reader, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(host_reader, "END_SECONDS", 0.01)
    async with controller().running():
        await asyncio.sleep(0.3)
        assert len(started) == 1
        gone.set()
        async with asyncio.timeout(10):
            while len(started) < 2:
                await asyncio.sleep(0.01)
        gone.clear()  # and the shutdown does not wait for it for ever


def test_the_process_ends_when_the_controller_is_killed(tmp_path):
    base = tmp_path.resolve()
    (base / "hangs").mkdir()
    parent = ("import subprocess, sys, time\nchild = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE)\n"
              "child.stdin.write(sys.argv[1].encode())\nchild.stdin.flush()\ntime.sleep(600)")
    controller = subprocess.Popen(
        [sys.executable, "-c", parent, f'["{base}/hangs"]\n', sys.executable, "-c",
         CHILD.replace("READ_SECONDS, real = lambda: None, 1.0", "READ_SECONDS, real = lambda: None, 60.0"),
         str(BACKEND), str(base), ""], stdout=subprocess.PIPE)
    try:
        until((base / "hanging").exists)
    finally:
        controller.kill()
    # The reader has the same output pipe, so this returns when both have ended.
    assert controller.communicate(timeout=10) == (b"", None)


@pytest.mark.asyncio
async def test_added_folders_reach_reader(controller, tmp_path, monkeypatch):
    from app.services import host_settings

    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setattr(host_settings, "_overrides", {"added_folders": [str(extra)]})
    reader = controller()
    async with reader.running():
        await values(reader)
        assert any(folder.path == extra for row in reader.readings() for folder in row.disk.folders)


DRIVE_ROW = ("windows:D", ["windows_drive", "workspace"], None, None)


@pytest.mark.parametrize(("wsl", "chosen", "answer", "extra", "rows"), [
    (True, None, "D", None, [DRIVE_ROW]),
    (True, "D", None, None, [DRIVE_ROW]),  # the admin's letter
    (True, None, "D", "second", [DRIVE_ROW]),  # every mount of the drive, also of a folder of it
    (True, None, "D", "folder", [DRIVE_ROW]),
    # Another filesystem covers the drive: its space is not that of the drive.
    (True, None, "D", "covered", [("0:60", ["workspace"], None, 0), (None, ["windows_drive"], "not_visible", None)]),
    # A folder of the drive stays part of it when the drive itself is covered or not mounted.
    (True, "D", None, "covered_folder", [("0:60", ["workspace"], None, 0), ("windows:D", ["workspace"], None, None),
                                         (None, ["windows_drive"], "not_visible", None)]),
    (True, "D", None, "no_drive_folder", [("8:1", ["workspace"], None, 0), ("windows:D", ["workspace"], None, None),
                                          (None, ["windows_drive"], "not_visible", None)]),
    (True, "E", "D", None, [("0:50", ["workspace"], None, 0), (None, ["windows_drive"], "not_visible", None)]),
    (True, None, None, None, [("0:50", ["workspace"], None, 0), (None, ["windows_drive"], "windows_no_answer", None)]),
    (False, None, "D", None, [("0:50", ["workspace"], None, 0)]),  # normal Linux has no row
])
def test_only_wsl_has_a_row_for_the_windows_drive(disks, monkeypatch, wsl, chosen, answer, extra, rows):
    drive, other = disks.base / "d", disks.base / "other"
    drive.mkdir()
    other.mkdir()
    disks.mounts.append(Mount(9, 1, "0:50", "/", str(drive), "9p", "D:\\"))
    disks.folder(drive / "work", "workspace")
    if extra == "second":  # the workspace is on a mount that is not the one of the row
        disks.mounts.append(Mount(10, 1, "0:51", "/", str(other), "9p", "D:\\"))
    elif extra == "folder":
        disks.mounts.insert(1, Mount(10, 1, "0:51", "/", str(other), "9p", "D:\\wsl"))
        disks.folder(other / "more", "workspace")
    elif extra == "covered":
        disks.mounts.append(Mount(10, 9, "0:60", "/", str(drive), "tmpfs", "tmpfs"))
    elif extra in ("covered_folder", "no_drive_folder"):
        if extra == "no_drive_folder":
            disks.mounts.pop()
        else:
            disks.mounts.append(Mount(11, 9, "0:60", "/", str(drive), "tmpfs", "tmpfs"))
        disks.mounts.append(Mount(10, 1, "0:51", "/", str(other), "9p", "D:\\wsl"))
        disks.folder(other / "more", "workspace")
    # A drive mount makes its counts of files up: none free must not count.
    disks.values |= {name: {"f_favail": 0} for name in ("d", "other", "work", "more")}
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: SimpleNamespace(layout=SimpleNamespace(wsl=wsl)))
    monkeypatch.setattr(host_windows_drive, "ask_windows", lambda mounts: answer)

    read = disks.reader.read([], windows_drive=chosen)

    assert [(row.disk.device, sorted({folder.role for folder in row.disk.folders}), row.disk.folders[0].reason,
             row.space and row.space.free_files) for row in read] == rows
    # No level of the drive comes from its counts of files, so hold_windows alone decides its holds.
    assert not any(levels_of(row.space) for row in read if str(row.disk.device).startswith("windows:"))


def test_windows_drive_is_read_when_the_agent_view_is_unknown(disks, monkeypatch):
    drive = disks.base / "d"
    drive.mkdir()
    disks.mounts.append(Mount(9, 1, "0:50", "/", str(drive), "9p", "D:\\"))
    disks.folder(disks.base / "data", "data")
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: SimpleNamespace(layout=SimpleNamespace(wsl=True)))
    monkeypatch.setattr(host_disks, "agent_views", lambda *_: None)

    linux, windows = disks.reader.read([], windows_drive="D")
    assert linux.disk.folders[0].reason == "agents_view_unknown" and linux.space is None
    assert windows.disk.device == "windows:D" and windows.space is not None


def test_a_windows_that_does_not_answer_does_not_hold_the_round(disks, monkeypatch):
    drive, answer = disks.base / "d", threading.Event()
    drive.mkdir()
    disks.mounts.append(Mount(9, 1, "0:50", "/", str(drive), "9p", "D:\\"))
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: SimpleNamespace(layout=SimpleNamespace(wsl=True)))
    monkeypatch.setattr(host_windows_drive, "ask_windows", lambda mounts: answer.wait(30) and "D")

    def round_of_disks():
        began = time.monotonic()
        rows = disks.reader.read([])
        return [row.disk.folders[0].reason for row in rows], time.monotonic() - began

    reasons, seconds = round_of_disks()
    # The controller's limit for a round holds every limit of the reader, also this one.
    assert reasons == ["windows_no_answer"] and seconds < 2 * host_reader_process.READ_SECONDS + 1
    answer.set()
    until(lambda: disks.reader.read([])[0].disk.device == "windows:D")
