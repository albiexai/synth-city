"""The separate process that reads the watched disks (#3441). `host_reader` starts it and sends one request a minute.

Nothing can end a read on a disk that hangs. So each read runs in a thread of this process, and only one at a time can
wait for a disk: the others, also those of the next rounds, give up without asking it.
"""
from __future__ import annotations

import json
import os
import queue
import select
import sys
import threading
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from time import monotonic
from typing import NamedTuple

if __name__ == "__main__":
    # Isolated Python ignores ambient import paths; use this checkout's own backend package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config import settings
from app.services import host_disks, host_windows_drive
from app.services.host_disks import Disk, Folder, FolderDisk
from app.services.installation.layout import load_layout

READ_SECONDS = 5.0
AGENTS_SECONDS = 15.0  # tmux answers, for each of the two servers
MAX_WAITING = 16


class Space(NamedTuple):
    free_bytes: int  # what a normal user can still write
    total_bytes: int
    free_files: int | None  # None: this filesystem has no fixed number of files
    total_files: int | None
    read_only: bool


class DiskReading(NamedTuple):
    disk: Disk
    space: Space | None  # None: unknown


class NoAnswer(Exception):
    pass


class _Turn:
    """The right of one thread to ask one disk. A thread that hangs keeps it until the disk answers."""

    def __init__(self, locks: dict, slots: threading.Semaphore, deadline: float):
        self.locks, self.slots, self.deadline, self.held = locks, slots, deadline, None

    def ask(self, device: str | None) -> None:
        lock = self.locks.setdefault(device, threading.Lock())
        if lock is not self.held:
            self.end()
            for wanted in (lock, self.slots):
                if not wanted.acquire(timeout=max(0.0, self.deadline - monotonic())):
                    if wanted is self.slots:
                        lock.release()
                    raise NoAnswer
            self.held = lock
        if monotonic() > self.deadline:  # nobody waits for this thread any more
            raise NoAnswer

    def end(self) -> None:
        if self.held is not None:
            self.slots.release()
            self.held.release()
            self.held = None


def _space(path: Path) -> Space:
    found = os.statvfs(path)
    if not found.f_blocks:
        raise OSError("no size")  # "0 of 0 bytes free" would look like a full disk
    files = (found.f_favail, found.f_files) if found.f_files else (None, None)
    return Space(found.f_bavail * found.f_frsize, found.f_blocks * found.f_frsize, *files,
                 bool(found.f_flag & os.ST_RDONLY))


class Reader:
    def __init__(self) -> None:
        self._locks: dict[str | None, threading.Lock] = {}
        self._slots = threading.Semaphore(MAX_WAITING)
        self._watched: tuple[str | None, list[Folder], bool] = None, [], False
        self._drive: str | None = None  # the answer of Windows, kept while this process lives

    def _start(self, seconds: float, work: Callable, step: str | None = None) -> Callable:
        """Run work(ask) in a thread, or work() of a named step. The result is its answer, None after the limit."""
        deadline, answers = monotonic() + seconds, queue.SimpleQueue()

        def run() -> None:
            # Only the disks share the limit.
            turn = _Turn(self._locks, threading.Semaphore() if step else self._slots, deadline)
            try:
                if step:
                    turn.ask(step)
                answers.put(work() if step else work(turn.ask))
            except Exception:  # noqa: BLE001  (without an answer it is unknown)
                answers.put(None)
            finally:
                turn.end()

        def result():
            try:
                return answers.get(timeout=max(0.0, deadline - monotonic()))
            except queue.Empty:
                return None

        threading.Thread(target=run, daemon=True).start()
        return result

    def read(self, workspaces: Iterable[str], added: Iterable[str] = (),
             windows_drive: str | None = None) -> list[DiskReading]:
        """One reading of every watched disk. ``windows_drive`` is the letter that an admin chose."""
        def watched():
            found, user = load_layout(), settings.harness_agent_user
            folders = host_disks.watched_folders(
                found, database_url=settings.database_url, harness_user=user, workspaces=workspaces, added=added)
            return (host_disks.agent_account(found, user), folders, bool(found and found.layout.wsl)), found

        def mounts():
            return self._start(READ_SECONDS, lambda: host_disks.read_mounts("self"), "mounts")()

        def one(folder: Folder, ask: Callable) -> tuple[FolderDisk | None, Space | None]:
            if folder.role == "windows_drive":  # no agent writes to it, so their view does not matter
                found = FolderDisk(folder.role, folder.path, drive.device, drive.filesystem, None)
            else:
                found = host_disks.locate(folder, own, views, ask)
            if found is None or found.device is None:
                return found, None
            ask(found.device)
            try:
                space = _space(found.path)
            except OSError:
                return found._replace(device=None, filesystem=None, reason="cannot_read"), None
            if found.device in aliases:
                # One row for the drive, under a name that a restart keeps. Its counts of files are made up.
                found = found._replace(device=f"windows:{letter}")
                space = space._replace(free_files=None, total_files=None)
            return found, space

        # Keep the last known folders if the layout hangs, but require a fresh layout to use the reader's view.
        observed, layout = self._start(READ_SECONDS, watched, "layout")(), None
        if observed is not None:
            self._watched, layout = observed
        agent, folders, wsl = self._watched
        views = self._start(AGENTS_SECONDS, lambda: host_disks.agent_views(agent, layout), "agents")() if agent else None
        own = mounts()
        if views == [] and own is not None:
            views = [own]
        letter = drive = unseen = None
        aliases: set[str] = set()  # the devices of every mount of the drive
        if wsl:
            if not windows_drive and not self._drive:
                def ask_windows() -> None:  # an answer after the limit counts from the next round
                    self._drive = host_windows_drive.ask_windows(own or [])

                # A short limit: the controller ends a process that takes too long for one round.
                self._start(READ_SECONDS, ask_windows, "windows")()
            letter = windows_drive or self._drive
            mounted = host_windows_drive.drive_mounts(own or []).get(letter, [])
            aliases = {mount.device for mount in mounted}  # known also when the drive itself is not visible
            if drive := host_windows_drive.whole_drive(mounted):
                folders = [*folders, Folder("windows_drive", Path(drive.point))]
            else:
                reason = "not_visible" if letter else "windows_no_answer"
                unseen = FolderDisk("windows_drive", None, None, None, reason)
        answers = [self._start(READ_SECONDS, partial(one, folder)) for folder in folders]
        found_all = [(folder, *(answer() or (FolderDisk(folder.role, folder.path, None, None, "no_answer"), None)))
                     for folder, answer in zip(folders, answers, strict=True)]
        after = mounts() or []
        spaces: dict[FolderDisk, Space | None] = {}
        for folder, found, space in found_all:
            if space and any(host_disks._mount_of(after, str(path)) != host_disks._mount_of(own, str(path))
                             for path in (folder.path, found.path)):
                # The numbers can be those of another disk.
                found, space = found._replace(device=None, filesystem=None, reason="mount_changed"), None
            if found is not None:
                spaces[found] = space
        if unseen is not None:
            spaces[unseen] = None
        rows = []
        for disk in host_disks.disk_rows(spaces):
            space = spaces[disk.folders[0]]
            # One disk can be mounted twice, once read-only.
            rows.append(DiskReading(disk, space and space._replace(
                read_only=any(spaces[folder].read_only for folder in disk.folders))))
        return rows


def _end_with_controller(requests: int) -> None:
    """The kernel closes the other end of the pipe when the controller ends, in whatever way."""
    waiting = select.poll()
    waiting.register(requests, 0)
    waiting.poll()
    os._exit(0)


def main() -> None:
    requests, answers = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    nothing = os.open(os.devnull, os.O_RDWR)
    for standard in (0, 1):  # tmux and sudo must not get the pipes
        os.dup2(nothing, standard)
    threading.Thread(target=_end_with_controller, args=(requests.fileno(),), daemon=True).start()
    reader = Reader()
    for line in requests:
        request = json.loads(line)
        rows = reader.read(**request) if isinstance(request, dict) else reader.read(request)
        answers.write(json.dumps(rows, default=str).encode() + b"\n")
        answers.flush()


if __name__ == "__main__":
    try:
        main()
    finally:
        os._exit(1)  # a normal exit can wait for a thread that hangs
