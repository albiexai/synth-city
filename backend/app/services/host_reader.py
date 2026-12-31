"""The controller's side of the process that reads the disks (#3441). It uses none of the shared threads.

The values are in memory only. They are unknown (None) while no process gives them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.database import GithubWorkspace
from app.services import host_reader_process, host_settings
from app.services.host_sign_of_life import progress as loop_progress
from app.services.host_disks import Disk, FolderDisk
from app.services.host_reader_process import DiskReading, Space

logger = logging.getLogger(__name__)

FIRST_SECONDS = 5.0  # a start that stops at once must not leave a cancelled query
QUERY_SECONDS = 5.0  # for the workspaces; then the round goes on with the last known folders
INTERVAL_SECONDS = 60.0
ANSWER_SECONDS = 45.0  # more than all time limits of one round together
STALE_SECONDS = 150.0
RETRY_SECONDS = 10.0
END_SECONDS = 2.0
_COMMAND = (sys.executable, "-I", str(Path(host_reader_process.__file__).resolve()))


def _decode(line: bytes) -> tuple[DiskReading, ...]:
    def folder(role, path, *rest) -> FolderDisk:
        return FolderDisk(role, Path(path) if path else None, *rest)

    return tuple(
        DiskReading(Disk(device, filesystem, tuple(folder(*entry) for entry in folders), main), space and Space(*space))
        for (device, filesystem, folders, main), space in json.loads(line))


class HostReader:
    def __init__(self, sessions, command: Sequence[str] = _COMMAND) -> None:
        self._sessions, self._command = sessions, command
        self._process: asyncio.subprocess.Process | None = None
        self._latest: tuple[DiskReading, ...] | None = None
        self._read_at = 0.0
        self._workspaces: list[str] = []
        self._query: asyncio.Task[list[str]] | None = None
        self.on_readings: Callable[[tuple[DiskReading, ...]], None] | None = None  # called after each round

    def readings(self) -> tuple[DiskReading, ...] | None:
        """One entry for each disk and for each unknown folder, or None when nothing is known."""
        return self._latest if monotonic() - self._read_at < STALE_SECONDS else None

    async def _ask_database(self) -> list[str]:
        async with self._sessions() as db:
            return list(await db.scalars(select(GithubWorkspace.path).distinct()))

    async def _update_workspaces(self) -> None:
        """Take the workspaces from the database, or keep the last known ones.

        A query without an answer is not cancelled: its end can wait for the same database. Only one query waits.
        """
        if self._query is None:
            self._query = asyncio.create_task(self._ask_database())
        if not (await asyncio.wait({self._query}, timeout=QUERY_SECONDS))[0]:
            logger.warning("Host reader: workspaces unavailable: no answer")
            return
        query, self._query = self._query, None
        try:
            self._workspaces = query.result()
        # All errors: a full disk can stop the database, and the errors of its driver come without a wrapper.
        except Exception as error:  # noqa: BLE001  (the disks must still be read)
            logger.warning("Host reader: workspaces unavailable: %s", type(error).__name__)

    async def _read(self) -> None:
        await self._update_workspaces()
        asked_at = monotonic()
        policy = host_settings.current()
        request = {"workspaces": self._workspaces, "added": policy.added_folders, "windows_drive": policy.windows_drive}
        async with asyncio.timeout(ANSWER_SECONDS):
            self._process.stdin.write(json.dumps(request).encode() + b"\n")
            await self._process.stdin.drain()
            line = await self._process.stdout.readline()
        # Some folders are always watched, so no rows means that the new process could not find them yet.
        self._latest, self._read_at = _decode(line) or None, asked_at
        if self._latest is None:
            logger.warning("Host reader process: no watched folder found. The disks are unknown.")
        if self.on_readings:
            self.on_readings(self._latest or ())

    async def _run(self, first_after: float | None = None) -> None:
        await asyncio.sleep(FIRST_SECONDS if first_after is None else first_after)
        while True:
            began = monotonic()
            try:
                if self._process is None:
                    self._process = await asyncio.create_subprocess_exec(
                        *self._command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=2**20)
                await self._read()
                loop_progress.completed("host-reader")
                try:
                    # The rest of the interval. A round that took longer leaves out the starts that it missed.
                    await asyncio.wait_for(
                        self._process.wait(), INTERVAL_SECONDS - (monotonic() - began) % INTERVAL_SECONDS)
                except TimeoutError:
                    continue
                problem = "ended"
            except Exception as error:  # noqa: BLE001  (the next process must still start)
                problem = type(error).__name__
            self._latest = None
            if self.on_readings:
                self.on_readings(())
            logger.warning("Host reader process: %s. The disks are unknown until a new one answers.", problem)
            if self._process is not None:
                # Without a time limit: a second process beside one that cannot end would be the start of a pile.
                with suppress(ProcessLookupError):
                    self._process.kill()
                await self._process.wait()
                self._process = None
            loop_progress.completed("host-reader")
            await asyncio.sleep(RETRY_SECONDS)

    @asynccontextmanager
    async def running(self, first_after: float | None = None):
        task = asyncio.create_task(self._run(first_after), name="host-reader")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self._latest = None
            if self._query is not None:
                self._query.cancel()
                await asyncio.wait({self._query}, timeout=END_SECONDS)  # its end can wait for the database
                self._query = None
            if self._process is not None:
                self._process.stdin.close()  # this ends it
                try:
                    await asyncio.wait_for(self._process.wait(), END_SECONDS)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        self._process.kill()  # not awaited: the kernel ends it when the disk answers


host_reader = HostReader(AsyncSessionLocal)
