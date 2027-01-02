"""#2434: the Dedicated-mode check for dispatch worktree entries the shared group cannot write.

The worktrees are temporary folders and the shared group is the test user's own primary group, so no real
user, group or root is needed."""
import asyncio
import grp
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.database import AgentTeamPreset, GithubWorkspace, TeamGithubScope
from app.services.installation import engine
from app.services.installation.checks import scopes
from app.services.installation.layout import InstallationLayout, LayoutResult

NOW = datetime(2026, 12, 15, tzinfo=UTC)
GROUP = grp.getgrgid(os.getgid()).gr_name
CLEAN_FOLDER, CLEAN_FILE = 0o2770, 0o660


@pytest_asyncio.fixture
async def database():
    db_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with db_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)

    @asynccontextmanager
    async def factory():
        async with sessions() as session:
            yield session

    yield factory
    await db_engine.dispose()


def context(database, tmp_path, shared_group=GROUP):
    layout = InstallationLayout(
        mode="dedicated", controller_user="controller", agent_user="agent", shared_group=shared_group,
        install_root=tmp_path / "install", state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    return engine.CheckContext(LayoutResult(layout, "derived", None, []), settings, NOW, database, False)


async def workspaces(database, *paths, **fields) -> list[int]:
    async with database() as session:
        preset = AgentTeamPreset(name="Team", created_by="test")
        session.add(preset)
        await session.flush()
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="owner", repo_name="repo", repo_path="/absent",
                                enabled=True)
        session.add(scope)
        await session.flush()
        rows = [GithubWorkspace(scope_id=scope.id, path=str(path), **fields) for path in paths]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


def worktree(root, *bad_files, folder_mode=CLEAN_FOLDER):
    root.mkdir(parents=True)
    root.chmod(folder_mode)
    (root / "README.md").write_text("ok", encoding="utf-8")
    (root / "README.md").chmod(CLEAN_FILE)
    for name in bad_files:
        (root / name).write_text("agent only", encoding="utf-8")
        (root / name).chmod(0o600)
    return root


async def readings(database, tmp_path, **layout):
    return {row.subject: row for row in await scopes._workspace_group_write(context(database, tmp_path, **layout))}


def test_the_check_is_dedicated_only_and_recommended(database, tmp_path):
    [check] = [check for check in scopes.CHECKS if check.id == "scope.workspace_group_write"]

    assert check.modes == frozenset({"dedicated"})
    assert check.severity(context(database, tmp_path)) == "recommended"


@pytest.mark.asyncio
async def test_reports_a_worktree_the_shared_group_cannot_write_and_passes_a_clean_one(database, tmp_path,
                                                                                        monkeypatch):
    dirty = worktree(tmp_path / "dirty", "secret.txt")
    (dirty / "node_modules").mkdir()
    (dirty / "node_modules").chmod(0o700)  # an agent-only folder: listed by its owner, counted once
    (dirty / "node_modules" / "package.json").write_text("{}", encoding="utf-8")
    (dirty / "node_modules" / "package.json").chmod(CLEAN_FILE)
    (dirty / "no_search").mkdir()
    (dirty / "no_search").chmod(0o2760)  # group write without group search
    clean = worktree(tmp_path / "clean")
    outside = worktree(tmp_path / "outside", "private.txt", folder_mode=0o700)
    (clean / "linked").symlink_to(outside, target_is_directory=True)  # neither followed nor judged
    dirty_id, clean_id = await workspaces(database, dirty, clean)
    judged = []
    real = scopes._group_writable
    monkeypatch.setattr(scopes, "_group_writable", lambda info, gid: judged.append(info.st_mode) or real(info, gid))

    rows = await readings(database, tmp_path)

    flagged, passed = rows[f"workspace:{dirty_id}"], rows[f"workspace:{clean_id}"]
    assert (flagged.state, flagged.summary) == ("warn", "A dispatch workspace has entries the shared group cannot write")
    assert flagged.evidence["entries"] == "3" and flagged.evidence["path"] == str(dirty)
    assert flagged.fix is not None and flagged.fix.kind == "info"
    assert (passed.state, passed.summary) == ("pass", "The shared group can write every workspace entry")
    assert "entries" not in passed.evidence
    assert not [mode for mode in judged if stat.S_ISLNK(mode)]


@pytest.mark.asyncio
@pytest.mark.skipif(os.getgid() == 0, reason="needs a group other than the test user's own")
async def test_an_entry_outside_the_shared_group_is_counted(database, tmp_path):
    root = worktree(tmp_path / "workspace")  # group-writable, but owned by the test user's group
    [workspace_id] = await workspaces(database, root)

    row = (await readings(database, tmp_path, shared_group=grp.getgrgid(0).gr_name))[f"workspace:{workspace_id}"]

    assert (row.state, row.evidence["entries"]) == ("warn", "2")  # the root and README.md


@pytest.mark.asyncio
async def test_only_dispatch_pool_worktrees_are_checked(database, tmp_path):
    [dispatch_id] = await workspaces(database, worktree(tmp_path / "dispatch"))
    await workspaces(database, worktree(tmp_path / "primary", "secret.txt"), kind="primary")
    await workspaces(database, worktree(tmp_path / "manual", "secret.txt"), dispatchable=False)

    rows = await readings(database, tmp_path)

    assert {subject: row.state for subject, row in rows.items()} == {f"workspace:{dispatch_id}": "pass"}


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["link", "link-to-the-moved-folder", "folder"])
async def test_a_folder_swapped_after_its_check_is_not_read(database, tmp_path, monkeypatch, replacement):
    root = worktree(tmp_path / "workspace")
    (root / "sub").mkdir()
    (root / "sub").chmod(CLEAN_FOLDER)
    outside = worktree(tmp_path / "outside", "private.txt", folder_mode=0o700)
    checked = (root / "sub").stat()
    [workspace_id] = await workspaces(database, root)
    real = scopes._group_writable

    def swap_after_check(info, gid):
        if (info.st_dev, info.st_ino) == (checked.st_dev, checked.st_ino):
            (root / "sub").rename(tmp_path / "moved")
            if replacement == "link":
                (root / "sub").symlink_to(outside, target_is_directory=True)
            elif replacement == "link-to-the-moved-folder":  # the same inode, now outside the worktree
                (root / "sub").symlink_to(tmp_path / "moved", target_is_directory=True)
            else:
                worktree(root / "sub", "private.txt", folder_mode=0o700)
        return real(info, gid)

    monkeypatch.setattr(scopes, "_group_writable", swap_after_check)

    row = (await readings(database, tmp_path))[f"workspace:{workspace_id}"]

    assert (row.state, row.summary) == ("unknown", "Part of the dispatch workspace could not be read")
    assert (row.evidence["unread"], "entries" in row.evidence) == ("1", False)


@pytest.mark.asyncio
async def test_git_entries_are_excluded_at_every_depth(database, tmp_path):
    root = worktree(tmp_path / "workspace")
    (root / ".git").mkdir()
    (root / ".git").chmod(0o700)
    (root / ".git" / "index").write_text("index", encoding="utf-8")
    (root / ".git" / "index").chmod(0o600)
    (root / "vendor").mkdir()
    (root / "vendor").chmod(CLEAN_FOLDER)
    (root / "vendor" / ".git").write_text("gitdir: elsewhere", encoding="utf-8")  # a nested worktree file
    (root / "vendor" / ".git").chmod(0o600)
    [workspace_id] = await workspaces(database, root)

    rows = await readings(database, tmp_path)

    assert rows[f"workspace:{workspace_id}"].state == "pass"


@pytest.mark.asyncio
@pytest.mark.parametrize(("folder_mode", "state", "summary", "entries"), [
    (0o700, "warn",
     "A dispatch workspace has entries the shared group cannot write; counting stopped at the entry limit", "1"),
    (CLEAN_FOLDER, "unknown", "Counting stopped at the entry limit before the whole workspace was checked", None),
], ids=["entries-found", "none-found-is-not-a-pass"])
async def test_the_walk_stops_at_the_entry_limit_and_says_so(database, tmp_path, monkeypatch, folder_mode, state,
                                                             summary, entries):
    monkeypatch.setattr(scopes, "GROUP_WRITE_ENTRY_LIMIT", 3)
    root = worktree(tmp_path / "workspace", folder_mode=folder_mode)  # the root is checked first
    for name in ("f", "g", "h", "i"):
        (root / name).write_text("ok", encoding="utf-8")
        (root / name).chmod(CLEAN_FILE)
    [workspace_id] = await workspaces(database, root)

    row = (await readings(database, tmp_path))[f"workspace:{workspace_id}"]

    assert (row.state, row.summary, row.evidence.get("entries")) == (state, summary, entries)
    assert (row.evidence["limit_reached"], row.evidence["limit"], row.evidence["checked"]) == ("true", "3", "3")


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["root", "subfolder"])
async def test_the_limit_also_stops_reading_a_large_folder(database, tmp_path, monkeypatch, placement):
    monkeypatch.setattr(scopes, "GROUP_WRITE_ENTRY_LIMIT", 3)
    root = worktree(tmp_path / "workspace")
    big = root if placement == "root" else root / "big"
    if placement == "subfolder":
        big.mkdir()
        big.chmod(CLEAN_FOLDER)
    for number in range(200):
        (big / f"file{number}").write_text("ok", encoding="utf-8")
        (big / f"file{number}").chmod(CLEAN_FILE)
    [workspace_id] = await workspaces(database, root)
    pulled = []
    real_scandir, real_listdir = os.scandir, os.listdir

    class CountingListing:
        def __init__(self, listing):
            self.listing = listing

        def __next__(self):
            entry = next(self.listing)
            pulled.append(entry.name)
            return entry

        def close(self):
            self.listing.close()

    def refuse_descriptor_listdir(path="."):
        if isinstance(path, int):  # a full listing through a descriptor would defeat the limit
            raise AssertionError("listdir on a folder descriptor")
        return real_listdir(path)

    monkeypatch.setattr(os, "scandir",
                        lambda path=".": CountingListing(real_scandir(path)) if isinstance(path, int) else real_scandir(path))
    monkeypatch.setattr(os, "listdir", refuse_descriptor_listdir)

    row = (await readings(database, tmp_path))[f"workspace:{workspace_id}"]

    assert (row.state, row.evidence["limit_reached"]) == ("unknown", "true")
    assert len(pulled) <= 3 + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", [
    pytest.param("subfolder", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can list any folder")),
    "root-listing",
    "listing-fails-part-way",
])
async def test_an_unreadable_folder_is_not_a_pass(database, tmp_path, monkeypatch, unreadable):
    root = worktree(tmp_path / "workspace")
    (root / "locked").mkdir()
    (root / "locked").chmod(0o2070 if unreadable == "subfolder" else CLEAN_FOLDER)  # group-writable either way
    if unreadable == "root-listing":
        real = os.scandir

        def refuse_descriptor_listing(path="."):
            if isinstance(path, int):  # only the walk lists through a descriptor
                raise PermissionError("listing refused")
            return real(path)

        monkeypatch.setattr(os, "scandir", refuse_descriptor_listing)
    if unreadable == "listing-fails-part-way":
        real = os.scandir

        class FailingAfterOneEntry:
            def __init__(self, listing):
                self.listing, self.taken = listing, 0

            def __next__(self):
                if self.taken:
                    raise OSError("the folder listing failed")
                self.taken += 1
                return next(self.listing)

            def close(self):
                self.listing.close()

        monkeypatch.setattr(os, "scandir",
                            lambda path=".": FailingAfterOneEntry(real(path)) if isinstance(path, int) else real(path))
    [workspace_id] = await workspaces(database, root)
    try:
        row = (await readings(database, tmp_path))[f"workspace:{workspace_id}"]
    finally:
        (root / "locked").chmod(CLEAN_FOLDER)

    assert (row.state, row.summary) == ("unknown", "Part of the dispatch workspace could not be read")
    assert row.evidence["unread"] == "1"


@pytest.mark.asyncio
async def test_the_folders_are_walked_one_after_the_other_in_one_thread(database, tmp_path, monkeypatch):
    roots = [worktree(tmp_path / name) for name in ("first", "second", "third")]
    ids = await workspaces(database, *roots)
    walking, walks = [], []
    real = scopes._count_group_unwritable

    def walk(root, *rest):
        walking.append(root)
        walks.append((root, len(walking), threading.get_ident()))
        time.sleep(0.05)  # long enough for another thread to start its walk, if there is one
        try:
            return real(root, *rest)
        finally:
            walking.remove(root)

    monkeypatch.setattr(scopes, "_count_group_unwritable", walk)

    rows = await scopes._workspace_group_write(context(database, tmp_path))

    assert [(root, at_once) for root, at_once, _thread in walks] == [(str(root), 1) for root in roots]
    assert len({thread for _root, _at_once, thread in walks}) == 1
    assert [(row.subject, row.state) for row in rows] == [(f"workspace:{each}", "pass") for each in ids]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["controller stop", "time limit"])
async def test_a_cancelled_check_stops_its_walk(database, tmp_path, monkeypatch, ended_by):
    first = worktree(tmp_path / "first")
    worktree(first / "sub")
    deep = []
    for number in range(20):
        (first / "sub" / f"file{number}").write_text("ok", encoding="utf-8")
        (first / "sub" / f"file{number}").chmod(CLEAN_FILE)
        deep.append((first / "sub" / f"file{number}").stat().st_ino)
    await workspaces(database, first, worktree(tmp_path / "second"))
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))  # so the next job runs only after the walk ended
    inside, release = asyncio.Event(), threading.Event()
    judged, opened, still_open = [], [], set()
    real_judge, real_open, real_close = scopes._group_writable, os.open, os.close

    def judge(info, gid):
        judged.append(info.st_ino)
        if info.st_ino in deep and not release.is_set():
            loop.call_soon_threadsafe(inside.set)
            assert release.wait(10)
        return real_judge(info, gid)

    def open_folder(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if flags == scopes._FOLDER_FLAGS:
            opened.append(descriptor)
            still_open.add(descriptor)
        return descriptor

    def close(descriptor):
        still_open.discard(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(scopes, "_group_writable", judge)
    monkeypatch.setattr(os, "open", open_folder)
    monkeypatch.setattr(os, "close", close)
    limits = []

    async def check():
        async with asyncio.timeout(None) as limit:  # the engine ends a slow check with the same tool
            limits.append(limit)
            return await scopes._workspace_group_write(context(database, tmp_path))

    task = asyncio.create_task(check())
    async with asyncio.timeout(10):
        await inside.wait()
    judged_before = len(judged)
    if ended_by == "controller stop":
        task.cancel()
    else:
        limits[0].reschedule(loop.time())
    done, _ = await asyncio.wait({task}, timeout=10)
    release.set()
    async with asyncio.timeout(10):
        await asyncio.to_thread(lambda: None)

    assert done  # no result of a part: the call raised
    assert task.cancelled() if ended_by == "controller stop" else isinstance(task.exception(), TimeoutError)
    assert len(judged) == judged_before  # no entry after the one in hand
    assert len(opened) == 2 and not still_open  # the first folder and its subfolder, both closed again


@pytest.mark.asyncio
async def test_a_missing_workspace_or_shared_group_is_unknown(database, tmp_path):
    [workspace_id] = await workspaces(database, tmp_path / "absent")

    missing = (await readings(database, tmp_path))[f"workspace:{workspace_id}"]
    no_group = await scopes._workspace_group_write(context(database, tmp_path, shared_group="synth-city-absent-group"))

    assert (missing.state, missing.summary) == ("unknown", "The dispatch workspace could not be read")
    assert [(row.state, row.summary) for row in no_group] == [("unknown", "The shared group could not be read")]
