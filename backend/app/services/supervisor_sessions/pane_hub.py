"""Own one guarded output pipe and distribute it within the controller."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
import ctypes
import errno
import grp
import json
import logging
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import stat
import time

from app.database import AsyncSessionLocal
from app.models.database import SupervisorSession, SupervisorWriterReservation
from app.services import factory_audit_service as audit
from app.services.installation.layout import InstallationLayout, load_layout, supervisor_stream_directory_matches

from . import writer
from .chat_delivery import ChatDelivery, DeliveryProgress, DeliveryResult, PromptLook, look_for_prompt, stopped
from .control_tmux import ControlTmux
from .pane_input import InputItem
from .pane_tmux import BoundPane, PaneInputRefused, PaneTmux, SupervisorTmux, send_input
from .tmux import PaneProbe

# The largest screen must fit. At 200 by 60, with other colours and styles in each cell, tmux gave 933,925 bytes (#3673).
SUBSCRIBER_BYTES = 1024 * 1024
PING_SECONDS = 20
PONG_TIMEOUT_SECONDS = 60
PANE_GONE_CODE = 4404
PANE_GONE_REASON = "supervisor_pane_gone"
# Chat needs 80 columns, and reading the screen for chat was measured up to the largest size (#3563).
DEFAULT_SIZE = (80, 24)
LARGEST_SIZE = (200, 60)
# The harness draws its whole screen again after a new size. Until then no chat message is typed.
REDRAW_SECONDS = 1
# The end for a client that does not know the size of the pane, and its last output. The released Android app connects
# again after every code but 4401, 4403 and 4404.
UPDATE_NEEDED = (4403, "update_needed",
                 b"\x1b[0m\r\n\x1b[JThis terminal needs a newer version of the app. Please update it.\r\n")
_REFUSAL = "S5_BOUND_PANE_REFUSED"
_READ_BYTES = 64 * 1024
_SIZE = "#{pane_width} #{pane_height}"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# session-<id>-<16 hex> from 4.6.1, and the 4.6.0 mkdtemp form (8 of [a-z0-9_]) that an upgrade can find (#2568).
_SESSION_NAME = re.compile(r"session-[0-9]+-(?:[0-9a-f]{16}|[a-z0-9_]{8})")
_RENAME_NOREPLACE = 1
logger = logging.getLogger(__name__)
OUTPUT_UNAVAILABLE: dict[str, str | int] = {"type": "output_unavailable", "reason": "pipe_closed"}
STREAM_REFUSED: dict[str, str | int] = {"type": "output_unavailable", "reason": "stream_folder_refused"}
STREAM_FAILED: dict[str, str | int] = {"type": "output_unavailable", "reason": "stream_setup_failed"}
OUTPUT_AVAILABLE: dict[str, str | int] = {"type": "output_available"}

Frame = bytes | dict[str, str | int]


class PaneGone(OSError):
    """The recorded pane is unavailable or its identity changed."""


class PaneUnanswered(PaneGone):
    """tmux gave no answer. Callers that cannot wait treat it as a lost pane."""


class PaneBusy(Exception):
    """The pane is in copy mode and can still be watched."""


class StreamFolderRefused(OSError):
    """The factory refused the stream folder. Any other OSError during stream setup has another cause (#2864)."""


class Subscriber:
    def __init__(self, clock: Callable[[], float], *, knows_sizes: bool = True) -> None:
        self._clock = clock
        self.knows_sizes = knows_sizes
        self._last_pong = clock()
        self._pending_bytes = 0
        self._queue: asyncio.Queue[tuple[Frame, int]] = asyncio.Queue()

    def pong(self) -> None:
        self._last_pong = self._clock()

    def expired(self, now: float) -> bool:
        return now - self._last_pong >= PONG_TIMEOUT_SECONDS

    async def receive(self) -> Frame:
        frame, size = await self._queue.get()
        self._queue.task_done()
        self._pending_bytes -= size
        return frame

    def offer(self, frame: Frame) -> bool:
        size = len(frame) if isinstance(frame, bytes) else len(json.dumps(frame))
        if self._pending_bytes + size > SUBSCRIBER_BYTES:
            return False
        self._queue.put_nowait((frame, size))
        self._pending_bytes += size
        return True

    def discard(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        self._pending_bytes = 0

    def replace(self, frame: Frame) -> bool:
        self.discard()
        return self.offer(frame)

    def close(self, code: int, reason: str, last_output: bytes = b"") -> None:
        self.discard()
        if last_output:
            self.offer(last_output)
        self.offer({"type": "closed", "code": code, "reason": reason})


def _stream_owner(layout: InstallationLayout) -> tuple[int, int | None]:
    owner = os.geteuid()
    if layout.mode != "dedicated":
        return owner, None
    if not layout.shared_group:
        raise OSError("Folders of the controller require the installation shared group")
    try:
        controller = pwd.getpwnam(layout.controller_user)
        group = grp.getgrnam(layout.shared_group).gr_gid
    except KeyError as exc:
        raise OSError("The accounts of the installation are unavailable") from exc
    if controller.pw_uid != owner:
        raise OSError("The owner of this folder must be the configured controller")
    return owner, group


def _rename_noreplace(source: str, target: str, directory: int) -> None:
    """Rename within one folder, never replacing an existing entry (renameat2 RENAME_NOREPLACE)."""
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is not None:
        if renameat2(directory, os.fsencode(source), directory, os.fsencode(target), _RENAME_NOREPLACE) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(code, os.strerror(code))
    try:
        os.stat(target, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(source, target, src_dir_fd=directory, dst_dir_fd=directory)
        return
    raise FileExistsError(errno.EEXIST, "Folder appeared during creation")


def _create_stream_root(parent: int, name: str, owner: int, group: int | None) -> None:
    """Create the root under a fresh random name and move it into place without replacing anything (#2568).

    The parent can be writable by the agent user, so permissions change only on a folder that is still exactly what
    this call's mkdir made: controller-owned, empty and 0700 (plus an inherited setgid bit). Any other folder is
    refused unchanged.
    """
    for _ in range(8):
        temporary = f"{name}-new-{secrets.token_hex(8)}"
        try:
            os.mkdir(temporary, 0o700, dir_fd=parent)
            break
        except FileExistsError:
            continue
    else:
        raise OSError("Folder could not be created")
    created = None
    try:
        directory = os.open(temporary, _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            info = os.fstat(directory)
            # A setgid parent passes its setgid bit to the new folder; nothing else may differ from mkdir's 0700.
            if info.st_uid != owner or stat.S_IMODE(info.st_mode) & ~stat.S_ISGID != 0o700 or os.listdir(directory):
                raise StreamFolderRefused("Folder changed during creation")
            created = (info.st_dev, info.st_ino)
            if group is not None:
                os.fchown(directory, -1, group)
            os.fchmod(directory, 0o700 if group is None else 0o2750)
        finally:
            os.close(directory)
        _rename_noreplace(temporary, name, parent)
    except BaseException:
        if created is not None:
            # Remove only this call's own empty folder, never one put there by someone else.
            with suppress(OSError):
                info = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == created:
                    os.rmdir(temporary, dir_fd=parent)
        raise


def _root_problem(info: os.stat_result, owner: int, group: int | None) -> str | None:
    """Why an existing stream root is refused, named for the controller log; None when it matches."""
    if not stat.S_ISDIR(info.st_mode):
        return "is not a folder"
    if info.st_uid != owner:
        return "has the wrong owner"
    if group is not None and info.st_gid != group:
        return "has the wrong group"
    if not supervisor_stream_directory_matches(info, owner, group):
        return "has the wrong mode"
    return None


def _open_folder(parent: int, name: str, owner: int, group: int | None) -> int:
    try:
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except OSError as exc:
        # An entry that fails the folder check is refused also when it cannot be opened: a file, a link, a closed
        # folder of another account. A correct folder that cannot be opened now is a setup failure.
        try:
            problem = _root_problem(os.stat(name, dir_fd=parent, follow_symlinks=False), owner, group)
        except OSError:
            problem = None
        if problem is None:
            raise
        raise StreamFolderRefused(exc.errno, exc.strerror) from exc


def _open_stream_root(layout: InstallationLayout, *, create: bool) -> tuple[int, int | None]:
    return open_controller_folder(layout, layout.supervisor_stream_dir, create=create)


def open_controller_folder(layout: InstallationLayout, path: Path, *, create: bool) -> tuple[int, int | None]:
    """Open a folder that only the controller writes, once, and check it on the fd (#2568). Its group comes with it.

    In Dedicated mode the root sits in the group-writable work root, so the agent user can rename or replace it. An
    existing folder is used only when it already has the expected owner, group and mode, and is never changed, so a
    swap can only deny live output or images. Every later controller operation goes through this fd.
    """
    owner, group = _stream_owner(layout)
    path = path.absolute()
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            root = _open_folder(parent, path.name, owner, group)
        except FileNotFoundError:
            if not create:
                raise
            with suppress(FileExistsError):
                # Someone else's folder appeared at the name: it gets the same checks as any existing folder.
                _create_stream_root(parent, path.name, owner, group)
            root = _open_folder(parent, path.name, owner, group)
        try:
            problem = _root_problem(os.fstat(root), owner, group)
            if problem is not None:
                raise StreamFolderRefused(f"Folder {problem}")
        except BaseException:
            os.close(root)
            raise
    finally:
        os.close(parent)
    return root, group


def _remove_session(root: int, name: str, owner: int) -> bool:
    """Remove one stream session folder, only when it is exactly what the controller makes (#2568).

    A session is a non-symlink folder named session-<id>-<hex>, owned by the controller, holding nothing but the
    controller's FIFO `output`. Anything else stays in place.
    """
    if not _SESSION_NAME.fullmatch(name):
        return False
    try:
        directory = os.open(name, _DIRECTORY_FLAGS, dir_fd=root)
    except OSError:
        return False
    try:
        if os.fstat(directory).st_uid != owner or os.listdir(directory) != ["output"]:
            return False
        output = os.stat("output", dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISFIFO(output.st_mode) or output.st_uid != owner:
            return False
        os.unlink("output", dir_fd=directory)
    finally:
        os.close(directory)
    os.rmdir(name, dir_fd=root)
    return True


def _open_fifo(name: str, directory: int, owner: int, flags: int = os.O_RDONLY) -> int:
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode) or info.st_uid != owner:
            raise StreamFolderRefused("Supervisor stream is not a controller-owned FIFO")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _make_fifo(root: int, name: str, owner: int, group: int | None) -> tuple[int, int]:
    """Create the session folder's FIFO through fds only, and open its read and keeper ends."""
    directory = os.open(name, _DIRECTORY_FLAGS, dir_fd=root)
    try:
        if os.fstat(directory).st_uid != owner:
            raise StreamFolderRefused("Supervisor stream folder is not controller-owned")
        if group is not None:
            os.fchown(directory, -1, group)
            os.fchmod(directory, 0o2750)
        os.mkfifo("output", 0o620, dir_fd=directory)
        reader = _open_fifo("output", directory, owner)
        try:
            os.fchmod(reader, 0o620)
            # Keep the read side open while tmux's pipe process starts.
            keeper = _open_fifo("output", directory, owner, os.O_WRONLY)
            if not os.path.samestat(os.fstat(reader), os.fstat(keeper)):
                os.close(keeper)
                raise StreamFolderRefused("Supervisor stream FIFO changed while it was opened")
        except BaseException:
            os.close(reader)
            raise
        return reader, keeper
    finally:
        os.close(directory)


@dataclass(frozen=True)
class _Stream:
    path: Path
    root: int
    name: str
    reader: int
    keeper: int

    @classmethod
    def open(cls, layout: InstallationLayout, session_id: int) -> "_Stream":
        try:
            return cls._open(layout, session_id)
        except OSError as exc:
            # The cause and the stream folder, which is inside the work root, so an admin can find and fix it.
            reason = exc.strerror or (exc.args[0] if exc.args and isinstance(exc.args[0], str) else type(exc).__name__)
            logger.warning("Supervisor live output is unavailable for %s: %s", layout.supervisor_stream_dir, reason)
            raise

    @classmethod
    def _open(cls, layout: InstallationLayout, session_id: int) -> "_Stream":
        root, group = _open_stream_root(layout, create=True)
        owner = os.geteuid()
        try:
            # Only the controller writes here, so anything but session folders means this is not the stream folder.
            if any(not _SESSION_NAME.fullmatch(entry) for entry in os.listdir(root)):
                raise StreamFolderRefused("Supervisor stream directory holds unexpected entries")
            name = f"session-{session_id}-{secrets.token_hex(8)}"
            os.mkdir(name, 0o700, dir_fd=root)
            try:
                reader, keeper = _make_fifo(root, name, owner, group)
            except BaseException:
                with suppress(OSError):
                    _remove_session(root, name, owner)
                with suppress(OSError):
                    os.rmdir(name, dir_fd=root)
                raise
        except BaseException:
            os.close(root)
            raise
        path = layout.supervisor_stream_dir.absolute() / name / "output"
        return cls(path, root, name, reader, keeper)

    def close(self) -> None:
        os.close(self.keeper)
        os.close(self.reader)
        try:
            _remove_session(self.root, self.name, os.geteuid())
        finally:
            os.close(self.root)


@dataclass(frozen=True)
class _Screen:
    """What the pane shows and the size it was drawn for (#3385)."""
    size: tuple[int, int]
    content: bytes

    def frames(self) -> tuple[Frame, ...]:
        """The size comes right before the screen: a viewer that keeps another size puts later output in the wrong row.

        The terminal client takes no message above 64 KiB, so a large screen comes in parts.
        """
        cols, rows = self.size
        parts = (self.content[start:start + _READ_BYTES] for start in range(0, len(self.content), _READ_BYTES))
        return {"type": "size", "cols": cols, "rows": rows}, *parts


@dataclass(frozen=True)
class _Pane:
    bound: BoundPane
    start: str
    boot: str
    tmux: PaneTmux
    probe: PaneProbe

    @classmethod
    def from_record(cls, record: SupervisorSession, tmux: PaneTmux, probe: PaneProbe) -> "_Pane":
        if record.state != "running" or record.ended_at is not None or not record.boot_id or not record.pane_proc_start:
            raise PaneGone(PANE_GONE_REASON)
        try:
            bound = BoundPane(record.id, record.pane_id, record.pane_pid)
        except (TypeError, ValueError):
            raise PaneGone(PANE_GONE_REASON) from None
        return cls(bound, record.pane_proc_start, record.boot_id, tmux, probe)

    def _process_matches(self) -> bool:
        return self.probe.boot_id() == self.boot and self.probe.process_matches(self.bound.pane_pid, self.start)

    async def verify_process(self) -> None:
        try:
            if await asyncio.to_thread(self._process_matches):
                return
        except (OSError, ValueError):
            pass
        raise PaneGone(PANE_GONE_REASON)

    async def command(self, command: str, last_check: Callable[[], Awaitable[None]] | None = None) -> bytes:
        await self.verify_process()
        if last_check is not None:
            await last_check()
        pane = self.bound
        identity = f"#{{&&:#{{==:#{{pane_id}},{pane.pane_id}}},#{{==:#{{pane_pid}},{pane.pane_pid}}}}}"
        condition = f"#{{&&:{identity},#{{==:#{{pane_dead}},0}}}}"
        try:
            code, output = await self.tmux.run(
                "if-shell", "-F", "-t", pane.pane_id, condition, command, f"display-message -p {_REFUSAL}",
            )
        except (OSError, TimeoutError):
            raise PaneUnanswered(PANE_GONE_REASON) from None
        if code or output.strip() == _REFUSAL.encode():
            raise PaneGone(PANE_GONE_REASON)
        return output

    async def display(self, fmt: str) -> bytes:
        return await self.command(shlex.join(("display-message", "-p", "-t", self.bound.pane_id, fmt)))

    async def numbers(self, fmt: str) -> list[int]:
        """Read whole numbers from tmux. The last two are the size of the pane, which is never empty."""
        answer = await self.display(f"{fmt} {_SIZE}".strip())
        try:
            values = [int(value) for value in answer.split()]
        except ValueError:
            raise PaneGone(PANE_GONE_REASON) from None
        if len(values) != fmt.count("#{") + 2 or min(values[-2:]) < 1:
            raise PaneGone(PANE_GONE_REASON)
        return values

    async def copy_mode(self) -> bool:
        mode = (await self.display("#{pane_in_mode}")).strip()
        if mode not in {b"0", b"1"}:
            raise PaneGone(PANE_GONE_REASON)
        return mode == b"1"

    async def replace_pipe(self, path: Path) -> None:
        target = self.bound.pane_id
        off = shlex.join(("pipe-pane", "-t", target))
        on = shlex.join(("pipe-pane", "-O", "-t", target, f"exec /bin/cat > {shlex.quote(str(path))}"))
        await self.command(f"{off} ; {on}")

    async def resize(self, size: tuple[int, int], last_check: Callable[[], Awaitable[None]]) -> None:
        cols, rows = map(str, size)
        await self.command(shlex.join(("resize-window", "-t", self.bound.pane_id, "-x", cols, "-y", rows)), last_check)

    async def stop_pipe(self) -> None:
        await self.command(shlex.join(("pipe-pane", "-t", self.bound.pane_id)))

    async def snapshot(self) -> _Screen:
        alternate, x, y, visible, cols, rows = await self.numbers("#{alternate_on} #{cursor_x} #{cursor_y} #{cursor_flag}")
        screen = await self.command(shlex.join(("capture-pane", "-p", "-e", "-N", "-t", self.bound.pane_id)))
        start = b"\x1b[?1049h" if alternate else b""
        cursor = f"\x1b[{y + 1};{x + 1}H".encode() + (b"" if visible else b"\x1b[?25l")
        content = screen.rstrip(b"\n").replace(b"\n", b"\r\n")
        return _Screen((cols, rows), start + b"\x1b[0m\x1b[H\x1b[2J" + content + b"\x1b[0m" + cursor)


@dataclass(frozen=True)
class _InputTransport:
    pane: _Pane
    hold: Callable[[], Awaitable[None]]

    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        # A failed paste still owns the temporary buffer, even after pane loss.
        if args[0] != "delete-buffer":
            await self.pane.verify_process()
        if args[0] == "if-shell":
            await self.hold()  # last: a takeover can finish during each wait before it (#3692)
        return await self.pane.tmux.run(*args, stdin=stdin)


class PaneHub:
    def __init__(
        self, record: SupervisorSession, layout: InstallationLayout, *, session_factory=AsyncSessionLocal,
        tmux: PaneTmux | None = None, probe: PaneProbe | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pane = _Pane.from_record(record,
                                      tmux if tmux is not None else ControlTmux(record.pane_id, SupervisorTmux()),
                                      probe if probe is not None else PaneProbe())
        self._layout = layout
        self._session_factory = session_factory
        self._clock = clock
        self._subscribers: dict[str, Subscriber] = {}
        self._stream: _Stream | None = None
        self._tasks: tuple[asyncio.Task, ...] = ()
        self._lock = asyncio.Lock()
        self._closed = False
        # The last input from a terminal, on this hub's clock. Not the writer's heartbeat, which also runs without a keystroke.
        self.last_input_at = clock()
        # Goes up when somebody takes the pane from a live holder. Input compares it without a wait (#3692).
        self.takeovers = 0
        # The output_unavailable frame in force for this stream, if any (#2568).
        self._unavailable: Frame | None = None
        # The pane size that every viewer has (#3385).
        self._size: tuple[int, int] | None = None
        self._resized_at: float | None = None

    async def subscribe(self, conn_id: str, *, knows_sizes: bool = True) -> Subscriber:
        """An old client does not know the size of the pane. It is served only at 80 by 24 (#3563)."""
        async with self._lock:
            if self._closed:
                raise PaneGone(PANE_GONE_REASON)
            if conn_id in self._subscribers:
                return self._subscribers[conn_id]
            # A new stream stays local until this viewer is attached to it. A failure leaves no half-open stream.
            opened: _Stream | None = None
            try:
                if self._stream is None:
                    try:
                        opened = _Stream.open(self._layout, self._pane.bound.session_id)
                    except OSError as exc:
                        # #2568: a stream setup failure denies live output only, never the attach or input.
                        self._unavailable = STREAM_REFUSED if isinstance(exc, StreamFolderRefused) else STREAM_FAILED
                    else:
                        await self._pane.replace_pipe(opened.path)
                snapshot = await self._pane.snapshot()
            except PaneGone:
                try:
                    await self._discard_stream(opened)
                finally:
                    # A failed stream cleanup must not leave the viewers or the writer attached to a lost pane.
                    await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                raise
            except BaseException:
                await self._discard_stream(opened)
                if not self._subscribers:
                    await self._stop_stream()
                raise
            subscriber = Subscriber(self._clock, knows_sizes=knows_sizes)
            old = not knows_sizes and snapshot.size != DEFAULT_SIZE
            if old or not all(map(subscriber.offer, snapshot.frames())):
                subscriber.close(*UPDATE_NEEDED if old else (1001, "snapshot_too_large"))
                await self._discard_stream(opened)
                if not self._subscribers:
                    await self._stop_stream()
                return subscriber
            if opened is not None:
                self._stream, self._unavailable = opened, None
                # Earlier viewers missed output, so the current screen follows before any live bytes (#2588).
                self._show(snapshot, self._subscribers, OUTPUT_AVAILABLE)
            elif snapshot.size != self._size:
                self._show(snapshot, self._subscribers)
            self._size = snapshot.size
            self._subscribers[conn_id] = subscriber
            if self._unavailable is not None:
                subscriber.offer(self._unavailable)
            if not self._tasks:
                self._tasks = (asyncio.create_task(self._monitor()),)
            if opened is not None:
                self._tasks += (asyncio.create_task(self._pump(opened)),)
            return subscriber

    def _show(self, screen: _Screen, viewers: dict[str, Subscriber], *notices: Frame) -> None:
        """Send the notices, the size and the screen to these viewers. They stay together in this order."""
        self._refuse_old_viewers(screen.size)
        frames = (*notices, *screen.frames())
        for conn_id, viewer in tuple(viewers.items()):
            if conn_id not in self._subscribers:
                continue
            if not all(map(viewer.offer, frames)):
                viewer.discard()
                if not all(map(viewer.offer, frames)):
                    self._subscribers.pop(conn_id).close(1001, "snapshot_too_large")

    def _refuse_old_viewers(self, size: tuple[int, int]) -> None:
        """Before anything that was drawn for this size."""
        if size == DEFAULT_SIZE:
            return
        for conn_id, viewer in tuple(self._subscribers.items()):
            if not viewer.knows_sizes:
                self._subscribers.pop(conn_id).close(*UPDATE_NEEDED)

    async def _refresh(self, viewers: dict[str, Subscriber]) -> None:
        """Send the current screen to these viewers, and to all of them when the pane has a new size."""
        screen = await self._pane.snapshot()
        self._show(screen, viewers if screen.size == self._size else self._subscribers)
        self._size = screen.size
        if not self._subscribers:
            await self._stop_stream()

    async def unsubscribe(self, conn_id: str) -> None:
        async with self._lock:
            self._subscribers.pop(conn_id, None)
            if not self._subscribers:
                await self._stop_stream()

    async def _stop_stream(self) -> None:
        stream, self._stream = self._stream, None
        self._unavailable = None
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._tasks = ()
        try:
            if stream is not None:
                asyncio.get_running_loop().remove_reader(stream.reader)
                await self._discard_stream(stream)
        finally:
            await self._release_client()

    async def _release_client(self) -> None:
        """A tmux client stays only while the hub has a viewer (#3562)."""
        if isinstance(self._pane.tmux, ControlTmux):
            await self._pane.tmux.release()

    async def _discard_stream(self, stream: _Stream | None) -> None:
        if stream is None:
            return
        try:
            with suppress(PaneGone):
                await self._pane.stop_pipe()
        finally:
            stream.close()

    async def _distribute(self, frame: Frame) -> None:
        slow = {conn: sub for conn, sub in self._subscribers.items() if not sub.offer(frame)}
        if slow:
            for subscriber in slow.values():
                subscriber.discard()
            await self._refresh(slow)

    async def _pump(self, stream: _Stream) -> None:
        loop = asyncio.get_running_loop()
        readable = asyncio.Event()

        def wake() -> None:
            loop.remove_reader(stream.reader)
            readable.set()

        while self._stream is stream:
            loop.add_reader(stream.reader, wake)
            await readable.wait()
            readable.clear()
            async with self._lock:
                if self._stream is not stream:
                    return
                try:
                    data = os.read(stream.reader, _READ_BYTES)
                    if not data:
                        raise PaneGone(PANE_GONE_REASON)
                    size = tuple(await self._pane.numbers(""))
                    self._refuse_old_viewers(size)
                    await self._distribute(data)
                    if size != self._size:
                        await self._refresh(self._subscribers)
                except BlockingIOError:
                    continue
                except OSError:
                    await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                    return

    async def _heartbeat(self) -> None:
        async with self._lock:
            if not self._subscribers:
                return
            now = self._clock()
            for conn_id, subscriber in tuple(self._subscribers.items()):
                if subscriber.expired(now):
                    self._subscribers.pop(conn_id).close(1001, "heartbeat_timeout")
            if not self._subscribers:
                await self._stop_stream()
                return
            try:
                pipe, *size = await self._pane.numbers("#{pane_pipe}")
                # #2568: tmux closes the pipe when its process exits, for example when the agent cannot reach the FIFO.
                if pipe == 0 and self._stream is not None and self._unavailable is None:
                    self._unavailable = OUTPUT_UNAVAILABLE
                    await self._distribute(OUTPUT_UNAVAILABLE)
                if tuple(size) != self._size:
                    await self._refresh(self._subscribers)
                await self._distribute({"type": "ping"})
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)

    async def _monitor(self) -> None:
        while self._tasks:
            await asyncio.sleep(PING_SECONDS)
            await self._heartbeat()
            if asyncio.current_task() not in self._tasks:
                return

    async def _distribute_waiting(self) -> None:
        if self._stream is not None:
            with suppress(BlockingIOError):
                await self._distribute(os.read(self._stream.reader, _READ_BYTES))

    async def _show_redrawn(self) -> None:
        """The screen right after a new size can hold a part of the redraw that also comes as output. Show it again."""
        await asyncio.sleep(REDRAW_SECONDS)
        async with self._lock:
            try:
                await self._distribute_waiting()
                await self._refresh(self._subscribers)
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)

    async def resize(
        self, reservation: SupervisorWriterReservation, cols: int, rows: int, *, end_old_viewers: bool,
        authorize: Callable[[], Awaitable[bool]], still_typing: Callable[[], bool],
    ) -> bool:
        """Give the pane the size of the window of the person who types (#3563).

        False says that an old client is connected, so nothing changed. ``end_old_viewers`` ends it instead. The lock
        keeps the size during a chat delivery. When tmux refuses, the pane keeps its size and every viewer stays.
        """
        async with self._lock:
            if self._closed:
                raise PaneGone(PANE_GONE_REASON)
            size = tuple(min(max(side, least), most)
                         for side, least, most in zip((cols, rows), DEFAULT_SIZE, LARGEST_SIZE))
            try:
                if tuple(await self._pane.numbers("")) == size:
                    return True
                if not end_old_viewers and not all(viewer.knows_sizes for viewer in self._subscribers.values()):
                    return False
                await self._distribute_waiting()  # drawn for the size that viewers still have

                async def last_check() -> None:
                    """Directly before tmux gets the command: the right to type can end during each step before."""
                    if reservation.supervisor_session_id != self._pane.bound.session_id or not await authorize():
                        raise writer.WriterLost()
                    async with self._session_factory() as db:
                        held = await writer.hold(db, reservation.id, holder_ref=reservation.holder_ref, now=datetime.utcnow())
                    if not held or not still_typing():  # a takeover can finish while the session closes
                        raise writer.WriterLost()
                    self.last_input_at = self._resized_at = self._clock()  # as after a key, chat waits

                with suppress(PaneGone):  # a lost pane also refuses the next command
                    await self._pane.resize(size, last_check)
                await self._refresh(self._subscribers)
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                raise
            if self._tasks:  # without a viewer there is no monitor, and nobody to show it to
                self._tasks = *(task for task in self._tasks if not task.done()), asyncio.create_task(self._show_redrawn())
            if self._size != size:
                logger.warning("tmux kept the size of the Supervisor pane session=%s", self._pane.bound.session_id)
            return True

    async def write(
        self, reservation: SupervisorWriterReservation, items: Iterable[InputItem], *,
        still_typing: Callable[[], bool] | None, authorize: Callable[[], Awaitable[bool]] | None = None, typing: bool = True,
    ) -> None:
        """``still_typing`` says that the holder's connection is open and holds the same reservation. None: it has none."""
        takeovers = self.takeovers
        async with self._lock:
            if self._closed:
                raise PaneGone(PANE_GONE_REASON)

            async def hold() -> None:
                if reservation.supervisor_session_id != self._pane.bound.session_id:
                    raise writer.WriterLost()
                if authorize is not None and not await authorize():
                    raise writer.WriterLost()
                async with self._session_factory() as db:
                    held = await writer.hold(db, reservation.id, holder_ref=reservation.holder_ref, now=datetime.utcnow(),
                                             typing=typing)
                # Without a wait, because the close of the database session was one more.
                if not held or self.takeovers != takeovers or (still_typing is not None and not still_typing()):
                    raise writer.WriterLost()

            await hold()
            if reservation.holder_kind in ("terminal", "emergency"):
                self.last_input_at = self._clock()
            try:
                if await self._pane.copy_mode():
                    raise PaneBusy("pane_busy")
                await send_input(_InputTransport(self._pane, hold), self._pane.bound, items)
            except (PaneInputRefused, OSError):
                # Copy mode can start after the first observation. Recheck
                # on the matching pane before treating the refusal as loss.
                try:
                    if await self._pane.copy_mode():
                        raise PaneBusy("pane_busy") from None
                except PaneGone:
                    pass
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                raise PaneGone(PANE_GONE_REASON) from None
            finally:
                if not self._subscribers:
                    await self._release_client()

    async def paste_text(
        self, reservation: SupervisorWriterReservation, text: str, *, submit: bool,
        still_typing: Callable[[], bool] | None, authorize: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        items: list[InputItem] = [("text", text)]
        if submit:
            items.append(("key", "Enter"))
        await self.write(reservation, items, authorize=authorize, still_typing=still_typing, typing=False)

    async def deliver_chat(
        self, *, provider: str, holder_ref: str, reserve: Callable[[], Awaitable[str | None]],
        recheck: Callable[[], Awaitable[str | None]], progress: DeliveryProgress,
    ) -> DeliveryResult:
        """Type one chat message and press Enter once, or say why not. See ``chat_delivery``.

        ``reserve`` commits the message as in delivery and returns its text, or None. ``recheck`` gives a reason to stop.
        """
        async def hold() -> None:
            """The owner's reservation is borrowed. A renewal would keep a dead terminal's reservation alive.

            The delivery reads the database itself. Here a wait could let a prompt open after its last look.
            """
            if self.takeovers != takeovers:
                raise writer.WriterLost()

        async with self._lock:
            takeovers = self.takeovers
            if self._closed:
                return stopped(progress, "pane_gone")
            if self._resized_at is not None and self._clock() - self._resized_at < REDRAW_SECONDS:
                return stopped(progress, "not_now")
            try:
                return await ChatDelivery(
                    pane=self._pane, tmux=_InputTransport(self._pane, hold), sessions=self._session_factory,
                    clock=self._clock, last_input_at=self.last_input_at, provider=provider, holder_ref=holder_ref,
                    reserve=reserve, recheck=recheck, progress=progress,
                ).run()
            except PaneUnanswered:
                return stopped(progress, "tmux_unanswered")
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                return stopped(progress, "pane_gone")
            finally:
                if not self._subscribers:
                    await self._release_client()

    async def look_for_prompt(self, provider: str) -> PromptLook:
        """Whether the harness waits at a prompt. It writes nothing, and a lost pane is left to the others."""
        async with self._lock:
            if self._closed or (self._resized_at is not None and self._clock() - self._resized_at < REDRAW_SECONDS):
                return PromptLook(None)
            try:
                return await look_for_prompt(self._pane, sessions=self._session_factory, provider=provider,
                                             idle_seconds=self._clock() - self.last_input_at)
            except PaneGone:
                return PromptLook(None)
            finally:
                if not self._subscribers:
                    await self._release_client()

    async def _close_locked(self, code: int, reason: str, *, release_writer: bool) -> None:
        if self._closed:
            return
        self._closed = True
        session_id = self._pane.bound.session_id
        try:
            await self._stop_stream()
        finally:
            try:
                if release_writer:
                    async with self._session_factory() as db:
                        record = await db.get(SupervisorSession, session_id)
                        if record is not None:
                            await writer.release_for_session(
                                db, record, now=datetime.utcnow(), actor=audit.derive_actor(actor_kind="system"),
                            )
                            await db.commit()
            finally:
                for subscriber in self._subscribers.values():
                    subscriber.close(code, reason)
                self._subscribers.clear()

    async def close(self, code: int, reason: str, *, release_writer: bool = True) -> None:
        async with self._lock:
            await self._close_locked(code, reason, release_writer=release_writer)


_hubs: dict[int, PaneHub] = {}


def get_pane_hub(
    record: SupervisorSession, *, layout: InstallationLayout | None = None, session_factory=AsyncSessionLocal,
    tmux: PaneTmux | None = None, probe: PaneProbe | None = None,
) -> PaneHub:
    hub = _hubs.get(record.id)
    if hub is not None:
        binding = _Pane.from_record(record, hub._pane.tmux, hub._pane.probe)
        if hub._closed or binding != hub._pane:
            raise PaneGone(PANE_GONE_REASON)
        return hub
    if layout is None:
        result = load_layout()
        if result.errors:
            raise OSError("Supervisor stream layout is unavailable")
        layout = result.layout
    hub = _hubs[record.id] = PaneHub(record, layout, session_factory=session_factory, tmux=tmux, probe=probe)
    return hub


async def close_lost_hub(session_id: int) -> None:
    hub = _hubs.get(session_id)
    if hub is not None:
        try:
            await hub.close(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=False)
        finally:
            if _hubs.get(session_id) is hub:
                _hubs.pop(session_id)


async def cleanup_startup(
    layout: InstallationLayout, records: Iterable[SupervisorSession], *,
    tmux: PaneTmux | None = None, probe: PaneProbe | None = None,
) -> None:
    records = tuple(records)
    if layout.mode == "quick_start" and not records and not layout.supervisor_stream_dir.exists():
        return
    root, _ = _open_stream_root(layout, create=True)
    try:
        tmux = tmux if tmux is not None else SupervisorTmux()
        probe = probe if probe is not None else PaneProbe()
        for record in records:
            with suppress(PaneGone):
                await _Pane.from_record(record, tmux, probe).stop_pipe()
        owner = os.geteuid()
        kept = sum(not _remove_session(root, name, owner) for name in os.listdir(root))
        if kept:
            logger.warning("Supervisor stream cleanup left %d unexpected entries in place", kept)
    finally:
        os.close(root)
