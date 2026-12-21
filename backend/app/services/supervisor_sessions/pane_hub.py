"""Own one guarded output pipe and distribute it within the controller."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
import grp
import json
import os
from pathlib import Path
import pwd
import secrets
import shlex
import shutil
import stat
import time

from app.database import AsyncSessionLocal
from app.models.database import SupervisorSession, SupervisorWriterReservation
from app.services import factory_audit_service as audit
from app.services.installation.layout import InstallationLayout, load_layout, supervisor_stream_directory_matches

from . import writer
from .pane_input import InputItem
from .pane_tmux import BoundPane, PaneInputRefused, PaneTmux, SupervisorTmux, send_input
from .tmux import PaneProbe

SUBSCRIBER_BYTES = 256 * 1024
PING_SECONDS = 20
PONG_TIMEOUT_SECONDS = 60
PANE_GONE_CODE = 4404
PANE_GONE_REASON = "supervisor_pane_gone"
_REFUSAL = "S5_BOUND_PANE_REFUSED"
_READ_BYTES = 64 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
OUTPUT_UNAVAILABLE: dict[str, str | int] = {"type": "output_unavailable", "reason": "pipe_closed"}

Frame = bytes | dict[str, str | int]


class PaneGone(OSError):
    """The recorded pane is unavailable or its identity changed."""


class PaneBusy(Exception):
    """The pane is in copy mode and can still be watched."""


class Subscriber:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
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

    def close(self, code: int, reason: str) -> None:
        self.replace({"type": "closed", "code": code, "reason": reason})


def _stream_owner(layout: InstallationLayout) -> tuple[int, int | None]:
    owner = os.geteuid()
    if layout.mode != "dedicated":
        return owner, None
    if not layout.shared_group:
        raise OSError("Supervisor streams require the installation shared group")
    try:
        controller = pwd.getpwnam(layout.controller_user)
        group = grp.getgrnam(layout.shared_group).gr_gid
    except KeyError as exc:
        raise OSError("Supervisor stream accounts are unavailable") from exc
    if controller.pw_uid != owner:
        raise OSError("Supervisor stream owner must be the configured controller")
    return owner, group


def _open_stream_root(layout: InstallationLayout, *, create: bool) -> tuple[int, int | None]:
    """Open the stream root once and check it on the fd (#2568).

    In dedicated mode the root sits in the group-writable work root, so the agent user can rename or replace it.
    Every later controller operation goes through this fd, so a swap can only deny live output.
    """
    owner, group = _stream_owner(layout)
    path = layout.supervisor_stream_dir.absolute()
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        created = False
        if create:
            try:
                os.mkdir(path.name, 0o700, dir_fd=parent)
                created = True
            except FileExistsError:
                pass
        root = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            if created and group is not None:
                os.fchown(root, -1, group)
                os.fchmod(root, 0o2750)
            if not supervisor_stream_directory_matches(os.fstat(root), owner, group):
                raise OSError("Supervisor stream directory permissions are invalid")
        except BaseException:
            os.close(root)
            if created:
                with suppress(OSError):
                    os.rmdir(path.name, dir_fd=parent)
            raise
    finally:
        os.close(parent)
    return root, group


def _open_fifo(name: str, directory: int, owner: int, flags: int = os.O_RDONLY) -> int:
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode) or info.st_uid != owner:
            raise OSError("Supervisor stream is not a controller-owned FIFO")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _make_fifo(root: int, name: str, owner: int, group: int | None) -> tuple[int, int]:
    """Create the session folder's FIFO through fds only, and open its read and keeper ends."""
    directory = os.open(name, _DIRECTORY_FLAGS, dir_fd=root)
    try:
        if os.fstat(directory).st_uid != owner:
            raise OSError("Supervisor stream folder is not controller-owned")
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
                raise OSError("Supervisor stream FIFO changed while it was opened")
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
        root, group = _open_stream_root(layout, create=True)
        try:
            name = f"session-{session_id}-{secrets.token_hex(8)}"
            os.mkdir(name, 0o700, dir_fd=root)
            try:
                reader, keeper = _make_fifo(root, name, os.geteuid(), group)
            except BaseException:
                shutil.rmtree(name, dir_fd=root)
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
            shutil.rmtree(self.name, dir_fd=self.root)
        finally:
            os.close(self.root)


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

    async def command(self, command: str) -> bytes:
        await self.verify_process()
        pane = self.bound
        identity = f"#{{&&:#{{==:#{{pane_id}},{pane.pane_id}}},#{{==:#{{pane_pid}},{pane.pane_pid}}}}}"
        condition = f"#{{&&:{identity},#{{==:#{{pane_dead}},0}}}}"
        try:
            code, output = await self.tmux.run(
                "if-shell", "-F", "-t", pane.pane_id, condition, command, f"display-message -p {_REFUSAL}",
            )
        except (OSError, TimeoutError):
            raise PaneGone(PANE_GONE_REASON) from None
        if code or output.strip() == _REFUSAL.encode():
            raise PaneGone(PANE_GONE_REASON)
        return output

    async def display(self, fmt: str) -> bytes:
        return await self.command(shlex.join(("display-message", "-p", "-t", self.bound.pane_id, fmt)))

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

    async def stop_pipe(self) -> None:
        await self.command(shlex.join(("pipe-pane", "-t", self.bound.pane_id)))

    async def snapshot(self) -> bytes:
        position = await self.display("#{alternate_on} #{cursor_x} #{cursor_y} #{cursor_flag}")
        try:
            alternate, x, y, visible = map(int, position.split())
        except ValueError:
            raise PaneGone(PANE_GONE_REASON) from None
        screen = await self.command(shlex.join(("capture-pane", "-p", "-e", "-N", "-t", self.bound.pane_id)))
        start = b"\x1b[?1049h" if alternate else b""
        cursor = f"\x1b[{y + 1};{x + 1}H".encode() + (b"" if visible else b"\x1b[?25l")
        return start + b"\x1b[0m\x1b[H\x1b[2J" + screen.rstrip(b"\n").replace(b"\n", b"\r\n") + b"\x1b[0m" + cursor


@dataclass(frozen=True)
class _InputTransport:
    pane: _Pane
    hold: Callable[[], Awaitable[None]]

    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        # A failed paste still owns the temporary buffer, even after pane loss.
        if args[0] == "if-shell":
            await self.hold()
        if args[0] != "delete-buffer":
            await self.pane.verify_process()
        return await self.pane.tmux.run(*args, stdin=stdin)


class PaneHub:
    def __init__(
        self, record: SupervisorSession, layout: InstallationLayout, *, session_factory=AsyncSessionLocal,
        tmux: PaneTmux | None = None, probe: PaneProbe | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pane = _Pane.from_record(record, tmux if tmux is not None else SupervisorTmux(),
                                      probe if probe is not None else PaneProbe())
        self._layout = layout
        self._session_factory = session_factory
        self._clock = clock
        self._subscribers: dict[str, Subscriber] = {}
        self._stream: _Stream | None = None
        self._tasks: tuple[asyncio.Task, ...] = ()
        self._lock = asyncio.Lock()
        self._closed = False
        self._output_unavailable = False

    async def subscribe(self, conn_id: str) -> Subscriber:
        async with self._lock:
            if self._closed:
                raise PaneGone(PANE_GONE_REASON)
            if conn_id in self._subscribers:
                return self._subscribers[conn_id]
            try:
                if self._stream is None:
                    self._stream = _Stream.open(self._layout, self._pane.bound.session_id)
                    self._output_unavailable = False
                    await self._pane.replace_pipe(self._stream.path)
                snapshot = await self._pane.snapshot()
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)
                raise
            except BaseException:
                if not self._subscribers:
                    await self._stop_stream()
                raise
            subscriber = Subscriber(self._clock)
            if not subscriber.offer(snapshot):
                subscriber.close(1001, "snapshot_too_large")
                if not self._subscribers:
                    await self._stop_stream()
                return subscriber
            self._subscribers[conn_id] = subscriber
            if self._output_unavailable:
                subscriber.offer(OUTPUT_UNAVAILABLE)
            if not self._tasks:
                self._tasks = (asyncio.create_task(self._pump(self._stream)), asyncio.create_task(self._monitor()))
            return subscriber

    async def unsubscribe(self, conn_id: str) -> None:
        async with self._lock:
            self._subscribers.pop(conn_id, None)
            if not self._subscribers:
                await self._stop_stream()

    async def _stop_stream(self) -> None:
        stream, self._stream = self._stream, None
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._tasks = ()
        if stream is not None:
            asyncio.get_running_loop().remove_reader(stream.reader)
            try:
                with suppress(PaneGone):
                    await self._pane.stop_pipe()
            finally:
                stream.close()

    async def _distribute(self, frame: Frame) -> None:
        slow = [(conn, sub) for conn, sub in self._subscribers.items() if not sub.offer(frame)]
        if slow:
            for _, subscriber in slow:
                subscriber.discard()
            snapshot = await self._pane.snapshot()
            for conn, subscriber in slow:
                if not subscriber.offer(snapshot):
                    self._subscribers.pop(conn).close(1001, "snapshot_too_large")
            if not self._subscribers:
                await self._stop_stream()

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
                    await self._pane.display("#{pane_pid}")
                    await self._distribute(data)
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
                pipe = (await self._pane.display("#{pane_pid} #{pane_pipe}")).split()[-1:]
                # #2568: tmux closes the pipe when its process exits, for example when the agent cannot reach the FIFO.
                if pipe == [b"0"] and not self._output_unavailable:
                    self._output_unavailable = True
                    await self._distribute(OUTPUT_UNAVAILABLE)
                await self._distribute({"type": "ping"})
            except PaneGone:
                await self._close_locked(PANE_GONE_CODE, PANE_GONE_REASON, release_writer=True)

    async def _monitor(self) -> None:
        while self._tasks:
            await asyncio.sleep(PING_SECONDS)
            await self._heartbeat()
            if asyncio.current_task() not in self._tasks:
                return

    async def write(
        self, reservation: SupervisorWriterReservation, items: Iterable[InputItem], *,
        authorize: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        async with self._lock:
            if self._closed:
                raise PaneGone(PANE_GONE_REASON)

            async def hold() -> None:
                if reservation.supervisor_session_id != self._pane.bound.session_id:
                    raise writer.WriterLost()
                if authorize is not None and not await authorize():
                    raise writer.WriterLost()
                async with self._session_factory() as db:
                    if not await writer.hold(db, reservation.id, holder_ref=reservation.holder_ref, now=datetime.utcnow()):
                        raise writer.WriterLost()

            await hold()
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

    async def paste_text(
        self, reservation: SupervisorWriterReservation, text: str, *, submit: bool,
        authorize: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        items: list[InputItem] = [("text", text)]
        if submit:
            items.append(("key", "Enter"))
        await self.write(reservation, items, authorize=authorize)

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
    if not shutil.rmtree.avoids_symlink_attacks:
        raise OSError("Supervisor stream cleanup needs a symlink-safe removal")
    root, _ = _open_stream_root(layout, create=True)
    try:
        tmux = tmux if tmux is not None else SupervisorTmux()
        probe = probe if probe is not None else PaneProbe()
        for record in records:
            with suppress(PaneGone):
                await _Pane.from_record(record, tmux, probe).stop_pipe()
        with os.scandir(root) as entries:
            stale = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
        for name in stale:
            shutil.rmtree(name, dir_fd=root)
    finally:
        os.close(root)
