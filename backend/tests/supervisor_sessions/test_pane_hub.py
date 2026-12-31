"""Exercise the pane hub using local FIFOs and a fake managed server."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import errno
import grp
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.models.database import SupervisorSession
from app.services.installation import layout as installation_layout
from app.services.installation.checks import layout_checks
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.services.supervisor_sessions import pane_hub, reconcile, writer
from tests.supervisor_sessions.test_launch import _launch, env as env
from tests.supervisor_sessions.test_pane_tmux import FakePane, allows_write
from tests.supervisor_sessions.test_stop_restart import FakePaneProbe as ReconcileProbe
from tests.users.test_user_sessions import signin_config as signin_config


pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signin_config")]


class FakeProbe:
    boot = "fixture-boot"
    start = "1234"

    def boot_id(self):
        return self.boot

    def process_matches(self, pid, start):
        return pid == 42 and self.start == start


class FakeTmux:
    def __init__(self, pane=FakePane()):
        self.pane = pane
        self.target = pane.pane_id
        self.piped = False
        self.calls = []
        self.output_pipe = None
        self.screen = b"fixture screen\n"
        self.size = (80, 24)
        self.keeps_size = False
        self.attachments = 0
        self.refuse = False
        self.exit_code = 0

    async def run(self, *args, stdin=None):
        self.calls.append((args, stdin))
        if args[0] == "load-buffer":
            assert args[1] == "-b" and args[3] == "-" and stdin is not None
            return 0, b""
        if args[0] == "delete-buffer":
            assert args[1] == "-b" and stdin is None
            return 0, b""
        assert args[:4] == ("if-shell", "-F", "-t", self.target)
        assert args[6] == "display-message -p S5_BOUND_PANE_REFUSED"
        if self.exit_code:
            return self.exit_code, b""
        if self.refuse or not allows_write(args[4], self.pane):
            return 0, b"S5_BOUND_PANE_REFUSED\n"
        cmd = shlex.split(args[5])
        if cmd[:3] == ["pipe-pane", "-t", self.target]:
            self.piped = False
            self.output_pipe = None
            if len(cmd) > 3:
                assert cmd[3:8] == [";", "pipe-pane", "-O", "-t", self.target]
                shell = shlex.split(cmd[8])
                assert shell[:3] == ["exec", "/bin/cat", ">"]
                self.output_pipe = Path(shell[3])
                self.piped = True
                self.attachments += 1
        elif cmd[0] == "resize-window":
            assert cmd[1:4:2] == ["-t", "-x"] and cmd[2] == self.target and cmd[5] == "-y"
            if self.keeps_size:
                return 1, b""
            self.size, self.screen = (int(cmd[4]), int(cmd[6])), b"redrawn screen\n"
        elif cmd[0] == "capture-pane":
            assert cmd == ["capture-pane", "-p", "-e", "-N", "-t", self.target]
            return 0, self.screen
        elif cmd[:4] == ["display-message", "-p", "-t", self.target]:
            fields = {
                "alternate_on": 0, "cursor_x": 1, "cursor_y": 2, "cursor_flag": 1,
                "pane_in_mode": self.pane.pane_in_mode, "pane_pid": self.pane.pane_pid, "pane_pipe": int(self.piped),
                "pane_width": self.size[0], "pane_height": self.size[1],
            }
            result = re.sub(r"#\{(\w+)\}", lambda field: str(fields[field[1]]), cmd[4])
            return 0, result.encode() + b"\n"
        else:
            assert cmd[0] in {"paste-buffer", "send-keys"}
            assert cmd[cmd.index("-t") + 1] == self.target
        return 0, b""

    def emit(self, data):
        fd = os.open(self.output_pipe, os.O_WRONLY | os.O_NONBLOCK)
        try:
            assert os.write(fd, data) == len(data)
        finally:
            os.close(fd)


@pytest.fixture
def layout(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    return InstallationLayout(
        mode="quick_start", controller_user=user, agent_user=user, shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )


@pytest_asyncio.fixture
async def harness(layout, monkeypatch):
    record = SupervisorSession(
        id=17, actor_id=2, owner_user_id=3, preset_id=4, scope_id=5, provider="codex-cli",
        state="running", pane_id="%4", pane_pid=42, pane_proc_start="1234", boot_id="fixture-boot",
    )
    tmux, probe = FakeTmux(), FakeProbe()
    clock = SimpleNamespace(now=0.0)
    db = SimpleNamespace(get=AsyncMock(return_value=record), commit=AsyncMock())
    db.close = AsyncMock()

    @asynccontextmanager
    async def session_factory():
        yield db
        await db.close(db)

    hold = AsyncMock(return_value=True)
    release = AsyncMock()
    monkeypatch.setattr(pane_hub.writer, "hold", hold)
    monkeypatch.setattr(pane_hub.writer, "release_for_session", release)
    monkeypatch.setattr(pane_hub, "REDRAW_SECONDS", 600)  # the later picture comes only where a test asks for it
    hub = pane_hub.PaneHub(
        record, layout, session_factory=session_factory, tmux=tmux, probe=probe, clock=lambda: clock.now,
    )
    yield SimpleNamespace(hub=hub, tmux=tmux, probe=probe, clock=clock, record=record, hold=hold, release=release,
                          authorize=AsyncMock(return_value=True), typing=SimpleNamespace(return_value=True), db=db)
    await hub.close(1001, "fixture_done")


async def receive(subscriber):
    return await asyncio.wait_for(subscriber.receive(), timeout=2)


async def shown(subscriber, cols=80, rows=24):
    """The next two frames are the size of the pane and then its screen (#3385)."""
    assert await receive(subscriber) == {"type": "size", "cols": cols, "rows": rows}
    screen = await receive(subscriber)
    assert isinstance(screen, bytes)
    return screen


async def test_one_output_pipe_and_snapshot_first_for_three_subscribers(harness, layout):
    hub, tmux = harness.hub, harness.tmux
    watchers = await asyncio.gather(*(hub.subscribe(str(n)) for n in range(3)))
    assert tmux.attachments == 1
    fifo = tmux.output_pipe
    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert stat.S_IMODE(fifo.lstat().st_mode) == 0o620
    assert fifo.parent.parent == layout.supervisor_stream_dir
    tmux.emit(b"new output")
    # The size and the cursor come from one tmux command, so that both belong to the same moment.
    assert sum("#{cursor_y}" in str(args) and "#{pane_width} #{pane_height}" in str(args) for args, _ in tmux.calls) == 3
    for watcher in watchers:
        assert b"fixture screen" in await shown(watcher)
        assert await receive(watcher) == b"new output"
    await hub.unsubscribe("1")
    await hub.unsubscribe("2")
    assert tmux.piped
    await hub.unsubscribe("0")
    assert not tmux.piped and not fifo.parent.exists()


async def test_dedicated_stream_uses_the_controller_and_shared_group(harness, layout):
    group = os.getegid()
    dedicated = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(group).gr_name})
    # #2568: the agent user's tmux must reach the folder, so it lives in the shared work root.
    assert dedicated.supervisor_stream_dir == dedicated.work_root / ".supervisor-streams"
    await pane_hub.cleanup_startup(dedicated, [], tmux=harness.tmux, probe=harness.probe)
    stream = pane_hub._Stream.open(dedicated, harness.record.id)
    try:
        for directory in (stream.path.parent, dedicated.supervisor_stream_dir):
            info = directory.lstat()
            assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (os.geteuid(), group, 0o2750)
        info = os.fstat(stream.reader)
        assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (os.geteuid(), group, 0o620)
    finally:
        stream.close()


async def test_other_account_cannot_create_dedicated_stream_root(layout, monkeypatch):
    dedicated = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})
    monkeypatch.setattr(pane_hub.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.geteuid() + 1))
    with pytest.raises(OSError):
        pane_hub._open_stream_root(dedicated, create=True)
    assert not dedicated.supervisor_stream_dir.exists()


async def test_attach_takes_over_an_existing_pipe_in_one_command(harness):
    tmux = harness.tmux
    tmux.piped = True
    watcher = await harness.hub.subscribe("watcher")
    assert tmux.attachments == 1
    pipe_calls = [args[5] for args, _ in tmux.calls if args[0] == "if-shell" and args[5].startswith("pipe-pane")]
    assert len(pipe_calls) == 1
    assert pipe_calls[0].startswith("pipe-pane -t %4 ; pipe-pane -O -t %4 ")
    assert b"fixture screen" in await shown(watcher)


@pytest.mark.removal_probe
@pytest.mark.parametrize(("field", "changed", "check"), [
    ("pane_id", "%8", "#{==:#{pane_id},%4}"),
    ("pane_pid", 43, "#{==:#{pane_pid},42}"),
    ("pane_dead", 1, "#{==:#{pane_dead},0}"),
])
async def test_each_pane_condition_is_required_in_the_fake_table(harness, field, changed, check):
    await harness.hub.subscribe("watcher")
    args, _ = harness.tmux.calls[0]
    original = args[4]
    observed = replace(harness.tmux.pane, **{field: changed})
    assert check in original
    assert not allows_write(original, observed)
    # This is just a format string evaluated by the fixture. The runner is untouched.
    with pytest.raises(AssertionError):
        assert not allows_write(original.replace(check, "1"), observed)


async def test_startup_removes_stale_directories_and_turns_off_matching_pipes(harness, layout, tmp_path):
    directory = layout.supervisor_stream_dir / "session-17-0123456789abcdef"
    layout.supervisor_stream_dir.mkdir(mode=0o700)
    directory.mkdir(mode=0o700)
    os.mkfifo(directory / "output")
    outside = tmp_path / "controller-data"
    outside.mkdir()
    (outside / "keep").write_bytes(b"fixture")
    (layout.supervisor_stream_dir / "session-link").symlink_to(outside, target_is_directory=True)
    harness.tmux.piped = True
    await pane_hub.cleanup_startup(layout, [harness.record], tmux=harness.tmux, probe=harness.probe)
    assert not directory.exists() and not harness.tmux.piped
    # Cleanup never follows a link out of the stream folder (#2568).
    assert (outside / "keep").read_bytes() == b"fixture"
    assert len(harness.tmux.calls) == 1
    assert harness.tmux.calls[0][0][5] == "pipe-pane -t %4"


async def test_supervisor_layout_lookups_are_pinned_to_tmp_path(tmp_path, isolated_supervisor_stream_layout):
    assert reconcile.load_layout is isolated_supervisor_stream_layout
    assert pane_hub.load_layout is isolated_supervisor_stream_layout
    result = isolated_supervisor_stream_layout()
    assert result.path.resolve().is_relative_to(tmp_path.resolve())
    assert result.layout.supervisor_stream_dir.resolve().is_relative_to(tmp_path.resolve())


async def test_supervisor_fixture_refuses_layout_with_state_outside_tmp_path(
    tmp_path, layout, monkeypatch, isolated_supervisor_stream_layout,
):
    unrelated = layout.model_copy(update={"state_dir": tmp_path.parent / "other-test-state"})
    monkeypatch.setattr(installation_layout, "load_layout", lambda path: LayoutResult(unrelated, "file", path, []))
    with pytest.raises(pytest.fail.Exception, match="outside tmp_path"):
        isolated_supervisor_stream_layout()


async def test_reconciler_runs_stream_cleanup_at_startup(env, isolated_supervisor_stream_layout, monkeypatch):
    record = await _launch(env)
    probe = ReconcileProbe(record)
    tmux = FakeTmux(FakePane(pane_id=record.pane_id, pane_pid=record.pane_pid))
    tmux.piped = True
    monkeypatch.setattr(reconcile, "PaneProbe", lambda: probe)
    monkeypatch.setattr(pane_hub, "SupervisorTmux", lambda: tmux)
    root = isolated_supervisor_stream_layout().layout.supervisor_stream_dir
    root.mkdir(mode=0o700)
    stale = root / "session-17-0123456789abcdef"
    stale.mkdir(mode=0o700)
    os.mkfifo(stale / "output")
    async with reconcile.reconcile_supervisor_sessions(env.sessions):
        assert not stale.exists()
        assert not tmux.piped
        assert [args[5] for args, _ in tmux.calls] == [f"pipe-pane -t {record.pane_id}"]


@pytest.mark.parametrize("kind", ["symlink", "regular", "wrong-owner"])
async def test_open_refuses_bad_fifo_before_any_read(tmp_path, kind):
    name = tmp_path / "output"
    owner = os.geteuid()
    if kind == "symlink":
        fifo = tmp_path / "fixture-fifo"
        os.mkfifo(fifo)
        name.symlink_to(fifo)
    elif kind == "wrong-owner":
        os.mkfifo(name)
        owner += 1
    else:
        name.write_bytes(b"fixture")
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # The link does not open at all; the other two open and are refused.
        with pytest.raises(OSError if kind == "symlink" else pane_hub.StreamFolderRefused):
            pane_hub._open_fifo("output", directory, owner)
    finally:
        os.close(directory)


@pytest.mark.parametrize("mismatch", ["boot", "start", "id", "pid", "dead", "refusal", "exit-code"])
async def test_lost_identity_closes_every_subscriber_before_delivering_output(harness, mismatch):
    first = await harness.hub.subscribe("first")
    second = await harness.hub.subscribe("second")
    await shown(first)
    await shown(second)
    if mismatch in {"boot", "start"}:
        setattr(harness.probe, mismatch, "changed")
    elif mismatch == "refusal":
        harness.tmux.refuse = True
    elif mismatch == "exit-code":
        harness.tmux.exit_code = 1
    else:
        field, value = {"id": ("pane_id", "%8"), "pid": ("pane_pid", 43), "dead": ("pane_dead", 1)}[mismatch]
        harness.tmux.pane = replace(harness.tmux.pane, **{field: value})
    harness.tmux.emit(b"fixture after identity changed")
    for watcher in (first, second):
        assert await receive(watcher) == {"type": "closed", "code": 4404, "reason": "supervisor_pane_gone"}
    harness.release.assert_awaited_once()


@pytest.mark.parametrize("state", ["stopping", "lost"])
async def test_nonrunning_record_cannot_bind_a_hub(harness, layout, monkeypatch, state):
    record = harness.record
    record.state = state
    assert record.ended_at is None
    with pytest.raises(pane_hub.PaneGone):
        pane_hub.PaneHub(record, layout, tmux=harness.tmux, probe=harness.probe)
    monkeypatch.setitem(pane_hub._hubs, record.id, harness.hub)
    with pytest.raises(pane_hub.PaneGone):
        pane_hub.get_pane_hub(record)
    assert harness.tmux.calls == []


async def test_overflow_resnapshots_only_the_slow_subscriber(harness, monkeypatch):
    monkeypatch.setattr(pane_hub, "SUBSCRIBER_BYTES", 100)
    fast = await harness.hub.subscribe("fast")
    slow = await harness.hub.subscribe("slow")
    await shown(fast)
    await shown(slow)
    packet = b"x" * 60
    harness.tmux.emit(packet)
    assert await receive(fast) == packet
    harness.tmux.screen = b"refreshed screen\n"
    harness.tmux.emit(packet)
    assert await receive(fast) == packet
    assert b"refreshed screen" in await shown(slow)


@pytest.mark.parametrize("found_by", ["output", "heartbeat", "new viewer", "slow viewer"])
async def test_changed_pane_size_sends_the_size_and_the_screen_again(harness, monkeypatch, found_by):
    """#3385: a viewer that keeps the old size shows later output in the wrong row."""
    tmux = harness.tmux
    monkeypatch.setattr(pane_hub, "SUBSCRIBER_BYTES", 120)
    viewer, other = await harness.hub.subscribe("viewer"), await harness.hub.subscribe("other")
    await shown(viewer)
    await shown(other)
    packet = b"x" * 80
    if found_by == "slow viewer":
        tmux.emit(packet)
        assert await receive(viewer) == packet
    tmux.size, tmux.screen = (100, 30), b"redrawn screen\n"
    if found_by == "heartbeat":
        await harness.hub._heartbeat()
    elif found_by == "new viewer":
        assert b"redrawn screen" in await shown(await harness.hub.subscribe("new"), 100, 30)
    else:
        tmux.emit(packet if found_by == "slow viewer" else b"output")
        assert await receive(viewer) == (packet if found_by == "slow viewer" else b"output")
        if found_by == "output":
            assert await receive(other) == b"output"
    for each in (viewer, other):
        assert b"redrawn screen" in await shown(each, 100, 30)
        if found_by == "heartbeat":
            assert await receive(each) == {"type": "ping"}
    # Everyone has the new size now, so it is not sent again.
    tmux.emit(b"later output")
    assert await receive(viewer) == await receive(other) == b"later output"


@pytest.mark.parametrize("size", [(0, 24), (80, 0), ("", 24), ("wide", 24)])
async def test_a_pane_without_a_real_size_is_refused(harness, size):
    harness.tmux.size = size
    with pytest.raises(pane_hub.PaneGone):
        await harness.hub.subscribe("viewer")


async def test_heartbeat_timeout_closes_only_the_idle_subscriber(harness):
    alive = await harness.hub.subscribe("alive")
    idle = await harness.hub.subscribe("idle")
    await shown(alive)
    await shown(idle)
    harness.clock.now = 20
    await harness.hub._heartbeat()
    assert await receive(alive) == {"type": "ping"}
    assert await receive(idle) == {"type": "ping"}
    harness.clock.now = 50
    alive.pong()
    harness.clock.now = 60
    await harness.hub._heartbeat()
    assert (await receive(idle))["code"] == 1001
    assert await receive(alive) == {"type": "ping"}
    assert harness.tmux.piped


@pytest.fixture
def reservation(harness):
    return SimpleNamespace(id=12, supervisor_session_id=harness.record.id, holder_ref="fixture", holder_kind="terminal")


async def test_last_input_is_a_keystroke_not_a_heartbeat(harness, reservation):
    hub, clock = harness.hub, harness.clock
    assert hub.last_input_at == 0.0  # The hub's creation.
    await hub.subscribe("viewer")
    clock.now = 10.0
    await hub._heartbeat()
    reservation.holder_kind = "paste"
    await hub.write(reservation, [("text", "pasted")], still_typing=None)
    reservation.holder_kind = "terminal"
    harness.hold.return_value = False
    with pytest.raises(writer.WriterLost):
        await hub.write(reservation, [("text", "too late")], still_typing=None)
    harness.hold.return_value = True
    assert hub.last_input_at == 0.0
    for now, kind in ((20.0, "terminal"), (30.0, "emergency")):
        clock.now, reservation.holder_kind = now, kind
        await hub.write(reservation, [("key", "Up")], still_typing=None)
        assert hub.last_input_at == now


async def test_write_refuses_a_lost_or_different_session_reservation(harness, reservation):
    harness.hold.return_value = False
    with pytest.raises(writer.WriterLost):
        await harness.hub.write(reservation, [("key", "Up")], still_typing=None)
    harness.hold.return_value = True
    reservation.supervisor_session_id += 1
    with pytest.raises(writer.WriterLost):
        await harness.hub.write(reservation, [("key", "Up")], still_typing=None)
    assert harness.tmux.calls == []


async def test_copy_mode_refuses_without_closing_watchers(harness, reservation):
    watcher = await harness.hub.subscribe("watcher")
    await shown(watcher)
    harness.tmux.pane = replace(harness.tmux.pane, pane_in_mode=1)
    with pytest.raises(pane_hub.PaneBusy, match="pane_busy"):
        await harness.hub.write(reservation, [("key", "Up")], still_typing=None)
    harness.tmux.emit(b"still watching")
    assert await receive(watcher) == b"still watching"
    assert not any(args[5].startswith("send-keys") for args, _ in harness.tmux.calls)


async def test_paste_is_stdin_only_and_checks_the_writer_again_for_submit(harness, reservation):
    text = "fixture; #{pane_id}\n"
    await harness.hub.paste_text(reservation, text, submit=True, still_typing=None)
    calls = harness.tmux.calls
    assert not any(text in arg for args, _ in calls for arg in args)
    assert [(args[0], data) for args, data in calls if data is not None] == [("load-buffer", text.encode())]
    sent = [args[5] for args, _ in calls if args[0] == "if-shell"]
    assert sent[-1] == "send-keys -t %4 Enter"
    assert harness.hold.await_count >= 2


async def test_paste_discards_its_buffer_if_writer_is_lost_during_the_send(harness, reservation):
    harness.hold.side_effect = [True, False]
    with pytest.raises(writer.WriterLost):
        await harness.hub.paste_text(reservation, "fixture", submit=False, still_typing=None)
    assert [args[0] for args, _ in harness.tmux.calls] == ["if-shell", "load-buffer", "delete-buffer"]


@pytest.mark.parametrize("use", ["write", "paste_text"])
@pytest.mark.parametrize(("wait", "count", "lost"), [
    *(("verify_process", count, lost) for count in range(1, 5) for lost in ("reservation", "access", "connection", "takeover")),
    *(("close", count, lost) for count in range(1, 4) for lost in ("connection", "takeover")),
])
async def test_input_stops_when_the_right_ends_in_any_wait(harness, reservation, monkeypatch, use, wait, count, lost):
    """One text and Enter wait for four checks of the process, and three times for the close of a database session."""
    hub, harness.clock.now = harness.hub, 5
    owner = harness.db if wait == "close" else pane_hub._Pane
    real, seen, sent_before = getattr(owner, wait), [], []

    def sent():
        return [args[5].split()[0] for args, _ in harness.tmux.calls
                if args[0] == "if-shell" and args[5].startswith(("paste-buffer", "send-keys"))]

    async def lose(self, *args):
        await real(self, *args)
        seen.append(wait)
        if len(seen) == count:
            sent_before.extend(sent())
            if lost == "takeover":
                hub.takeovers += 1
            else:
                right = {"reservation": harness.hold, "access": harness.authorize, "connection": harness.typing}[lost]
                right.return_value = False

    monkeypatch.setattr(owner, wait, lose)
    items = {"write": ([("text", "fixture"), ("key", "Enter")],), "paste_text": ("fixture",)}[use]
    with pytest.raises(writer.WriterLost):
        await getattr(hub, use)(reservation, *items, **({"submit": True} if use == "paste_text" else {}),
                                authorize=harness.authorize, still_typing=lambda: harness.typing.return_value)
    assert sent() == sent_before == (["paste-buffer"] if (wait, count) in (("verify_process", 4), ("close", 3)) else [])
    commands = [args[0] for args, _ in harness.tmux.calls]
    assert commands.count("load-buffer") == commands.count("delete-buffer") + len(sent_before)
    assert hub.last_input_at == (0 if (wait, count) == ("close", 1) else 5) and not hub._closed


async def test_process_change_during_paste_refuses_input_and_closes_the_hub(harness, reservation, monkeypatch):
    watcher = await harness.hub.subscribe("watcher")
    await shown(watcher)
    run = harness.tmux.run

    async def observe_process_change(*args, stdin=None):
        result = await run(*args, stdin=stdin)
        if args[0] == "load-buffer":
            harness.probe.start = "replaced"
        return result

    monkeypatch.setattr(harness.tmux, "run", observe_process_change)
    with pytest.raises(pane_hub.PaneGone):
        await harness.hub.paste_text(reservation, "fixture", submit=True, still_typing=None)
    calls = [args for args, _ in harness.tmux.calls]
    assert not any(args[0] == "if-shell" and args[5].startswith(("paste-buffer", "send-keys")) for args in calls)
    assert calls[-1][0] == "delete-buffer"
    assert await receive(watcher) == {"type": "closed", "code": 4404, "reason": "supervisor_pane_gone"}
    harness.release.assert_awaited_once()


async def test_reconciler_closes_a_lost_hub_after_releasing_writer(env, layout, monkeypatch):
    record = await _launch(env)
    probe = ReconcileProbe(record)
    probe.rows.clear()
    hub = pane_hub.get_pane_hub(record, layout=layout, session_factory=env.sessions, tmux=FakeTmux(), probe=probe)
    assert pane_hub.get_pane_hub(record) is hub
    close = AsyncMock(wraps=hub.close)
    monkeypatch.setattr(hub, "close", close)
    async with env.sessions() as db:
        result = await reconcile.reconcile_all(db, probe=probe, now=datetime.now(timezone.utc), spawner=env.spawner)
    assert result["lost"] == 1
    close.assert_awaited_once_with(4404, "supervisor_pane_gone", release_writer=False)


async def test_dedicated_layout_checks_controller_owned_stream_root(layout, monkeypatch):
    layout = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})
    layout.work_root.chmod(0o2750)
    account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid(), pw_name=layout.agent_user)
    monkeypatch.setattr(layout_checks.pwd, "getpwnam", lambda _: account)
    ctx = SimpleNamespace(layout=SimpleNamespace(layout=layout))
    assert (await layout_checks._work_root(ctx)).state == "fail"
    stream_root = layout.supervisor_stream_dir
    stream_root.mkdir(mode=0o750)
    stream_root.chmod(0o750)
    assert (await layout_checks._work_root(ctx)).state == "fail"
    stream_root.chmod(0o2750)
    assert (await layout_checks._work_root(ctx)).state == "pass"


class _RootFstat:
    """pane_hub's own ``os`` name, with one field of the stream root's fstat changed."""

    def __init__(self, root, field):
        self._inode, self._field = root.stat().st_ino, field

    def __getattr__(self, name):
        return getattr(os, name)

    def fstat(self, fd):
        info = os.fstat(fd)
        if not (stat.S_ISDIR(info.st_mode) and info.st_ino == self._inode):
            return info
        values = {name: getattr(info, name) for name in ("st_mode", "st_uid", "st_gid")}
        values[self._field] = (stat.S_IFDIR | 0o2770) if self._field == "st_mode" else values[self._field] + 1
        return SimpleNamespace(**values)


@pytest.mark.parametrize("field", ["st_mode", "st_uid", "st_gid"])
async def test_existing_stream_root_requires_each_layout_property(layout, monkeypatch, caplog, field):
    layout = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})
    layout.work_root.chmod(0o2750)
    root = layout.supervisor_stream_dir
    root.mkdir(mode=0o750)
    root.chmod(0o2750)
    # The check is made on the opened fd, so a swap after the check cannot change what is used (#2568).
    monkeypatch.setattr(pane_hub, "os", _RootFstat(root, field))
    cause = {"st_mode": "has the wrong mode", "st_uid": "has the wrong owner", "st_gid": "has the wrong group"}[field]
    with caplog.at_level("WARNING", logger=pane_hub.logger.name), pytest.raises(OSError, match=cause):
        pane_hub._Stream.open(layout, 17)
    # Supervisor decision on V2 1311: the controller log names the folder and the cause.
    assert f"live output is unavailable for {root}: Folder {cause}" in caplog.text
    monkeypatch.undo()
    # #2568 (d): a folder that does not match is refused and left exactly as it was.
    info = root.stat()
    assert (stat.S_IMODE(info.st_mode), info.st_gid, list(root.iterdir())) == (0o2750, os.getegid(), [])
    lstat = Path.lstat

    def fixture_lstat(path):
        info = lstat(path)
        if path != root:
            return info
        values = {name: getattr(info, name) for name in ("st_mode", "st_uid", "st_gid")}
        values[field] = (stat.S_IFDIR | 0o2770) if field == "st_mode" else values[field] + 1
        return SimpleNamespace(**values)

    monkeypatch.setattr(Path, "lstat", fixture_lstat)
    ctx = SimpleNamespace(layout=SimpleNamespace(layout=layout))
    assert (await layout_checks._work_root(ctx)).state == "fail"


async def test_stream_root_refuses_a_symlink_to_a_valid_folder(layout):
    layout = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})
    elsewhere = layout.work_root / "controller-folder"
    elsewhere.mkdir(mode=0o750)
    elsewhere.chmod(0o2750)
    layout.supervisor_stream_dir.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        pane_hub._Stream.open(layout, 17)
    assert list(elsewhere.iterdir()) == []


async def test_swapped_stream_root_only_denies_output(layout, monkeypatch):
    """#2568: the agent may rename the root in the group-writable work root; controller writes stay in the original."""
    layout = layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    root = layout.supervisor_stream_dir
    moved = root.with_name("moved-by-agent")
    token_hex = pane_hub.secrets.token_hex

    def swap_then_name(size):
        root.rename(moved)
        root.mkdir(mode=0o750)
        root.chmod(0o2750)
        return token_hex(size)

    monkeypatch.setattr(pane_hub.secrets, "token_hex", swap_then_name)
    stream = pane_hub._Stream.open(layout, 17)
    try:
        assert [entry.name for entry in moved.iterdir()] == [stream.name]
        assert stat.S_ISFIFO((moved / stream.name / "output").lstat().st_mode)
        assert list(root.iterdir()) == []
    finally:
        stream.close()
    assert list(moved.iterdir()) == []


def _dedicated(layout):
    return layout.model_copy(update={"mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name})


def _tree(folder):
    """Mode, owner, group and bytes of every entry under a folder, keyed by relative path."""
    entries = {}
    for current, folders, files in os.walk(folder):
        for name in ("", *folders, *files):
            path = Path(current, name)
            info = path.lstat()
            data = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
            entries[str(path.relative_to(folder))] = (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, data)
    return entries


async def test_swapped_in_folder_with_contents_is_never_changed(layout):
    """#2568 (V1 1309, V2 1310): a controller-owned folder renamed onto the stream root keeps everything it has."""
    layout = _dedicated(layout)
    root = layout.supervisor_stream_dir
    root.mkdir(mode=0o750)
    root.chmod(0o2750)
    (root / "keep").write_bytes(b"fixture")
    (root / "data").mkdir()
    (root / "data" / "inner").write_bytes(b"inner")
    before = _tree(root)
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    with pytest.raises(OSError, match="unexpected entries"):
        pane_hub._Stream.open(layout, 17)
    assert _tree(root) == before


class _SwapDuringCreation:
    """pane_hub's own ``os`` name, moving a controller-owned folder in while the root is created."""

    def __init__(self, moment):
        self._moment = moment

    def __getattr__(self, name):
        return getattr(os, name)

    def mkdir(self, path, mode=0o777, *, dir_fd=None):
        os.mkdir(path, mode, dir_fd=dir_fd)
        if not str(path).startswith(".supervisor-streams-new-"):
            return
        if self._moment == "before-open":
            os.rename(path, "moved-by-agent", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.rename("controller-folder", path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.rename("controller-folder", ".supervisor-streams", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


@pytest.mark.parametrize("moment", ["after-creation", "before-open", "before-rename"])
async def test_folder_swapped_in_during_creation_keeps_its_mode(layout, monkeypatch, moment):
    """#2568: permissions change only on the folder this call created; anything swapped in is refused unchanged."""
    layout = _dedicated(layout)
    work, root = layout.work_root, layout.supervisor_stream_dir
    foreign = work / "controller-folder"
    foreign.mkdir()
    foreign.chmod(0o755)
    original = foreign.stat()
    if moment == "after-creation":
        await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
        root.rename(work / "moved-by-agent")
        foreign.rename(root)
    else:
        monkeypatch.setattr(pane_hub, "os", _SwapDuringCreation(moment))
    with pytest.raises(OSError):
        await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    monkeypatch.undo()
    [found] = [entry.stat() for entry in work.iterdir() if entry.stat().st_ino == original.st_ino]
    assert (found.st_mode, found.st_uid, found.st_gid) == (original.st_mode, original.st_uid, original.st_gid)


async def test_empty_0700_folder_swapped_in_during_creation_becomes_the_root(layout, monkeypatch):
    """Accepted residual (Supervisor decision on V2 1311): only an empty controller-owned 0700 folder can pass the
    creation check. It becomes the stream root; nothing is read or deleted, and this call's own folder is untouched."""
    layout = _dedicated(layout)
    work, root = layout.work_root, layout.supervisor_stream_dir
    foreign = work / "controller-folder"
    foreign.mkdir()
    foreign.chmod(0o700)
    inode = foreign.stat().st_ino
    monkeypatch.setattr(pane_hub, "os", _SwapDuringCreation("before-open"))
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    monkeypatch.undo()
    info = root.stat()
    assert (info.st_ino, stat.S_IMODE(info.st_mode), info.st_gid, list(root.iterdir())) == (
        inode, 0o2750, os.getegid(), [])
    own = (work / "moved-by-agent").stat()
    assert (stat.S_IMODE(own.st_mode), list((work / "moved-by-agent").iterdir())) == (0o700, [])


async def test_cleanup_removes_only_verified_session_folders(layout, tmp_path):
    root = layout.supervisor_stream_dir
    root.mkdir(mode=0o700)
    session = root / "session-17-0123456789abcdef"
    session.mkdir()
    os.mkfifo(session / "output")
    other = root / "not-a-session"
    other.mkdir()
    os.mkfifo(other / "output")
    empty_other = root / "also-not-a-session"
    empty_other.mkdir()
    extra = root / "session-18-0123456789abcdef"
    extra.mkdir()
    os.mkfifo(extra / "output")
    (extra / "note").write_bytes(b"fixture")
    regular = root / "session-19-0123456789abcdef"
    regular.mkdir()
    (regular / "output").write_bytes(b"fixture")
    outside = tmp_path / "outside-session"
    outside.mkdir()
    os.mkfifo(outside / "output")
    link = root / "session-20-0123456789abcdef"
    link.symlink_to(outside, target_is_directory=True)
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    assert sorted(entry.name for entry in root.iterdir()) == sorted(
        [other.name, empty_other.name, extra.name, regular.name, link.name])
    assert (extra / "note").read_bytes() == b"fixture" and (regular / "output").read_bytes() == b"fixture"
    assert link.is_symlink() and stat.S_ISFIFO((outside / "output").lstat().st_mode)


async def test_cleanup_upgrades_from_4_6_0_session_folders(layout):
    """#2568 (V2 1311): a stale 4.6.0 session (mkdtemp name) must not block the terminal after an upgrade."""
    root = layout.supervisor_stream_dir
    root.mkdir(mode=0o700)
    legacy = root / "session-17-k3j_x8ab"
    legacy.mkdir()
    os.mkfifo(legacy / "output", 0o620)
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    assert list(root.iterdir()) == []
    pane_hub._Stream.open(layout, 17).close()


def _cannot_set_up_the_stream(cause, harness, layout, monkeypatch):
    """Make the next stream setup fail for one cause."""
    folder = layout.supervisor_stream_dir
    if cause == "wrong mode":
        folder.mkdir(mode=0o700)
        folder.chmod(0o755)
    elif cause == "a file at the folder name":
        folder.write_bytes(b"fixture")
    elif cause == "another file in the folder":
        folder.mkdir(mode=0o700)
        (folder / "note").write_bytes(b"fixture")
    elif cause == "full disk":
        def full(*_args, **_values):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        monkeypatch.setattr(pane_hub.os, "mkfifo", full)
    elif cause == "no free file handle":
        folder.mkdir(mode=0o700)  # A correct folder that only cannot be opened now.
        real_open = os.open

        def no_handle(path, *args, **values):
            if path == folder.name:
                raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
            return real_open(path, *args, **values)

        monkeypatch.setattr(pane_hub.os, "open", no_handle)
    else:
        assert cause == "no shared group"
        harness.hub._layout = layout.model_copy(update={"mode": "dedicated", "shared_group": None})


@pytest.mark.parametrize("cause, reason, logged", [
    ("wrong mode", "stream_folder_refused", "has the wrong mode"),
    ("a file at the folder name", "stream_folder_refused", "Not a directory"),
    ("another file in the folder", "stream_folder_refused", "holds unexpected entries"),
    ("full disk", "stream_setup_failed", "No space left on device"),
    ("no free file handle", "stream_setup_failed", "Too many open files"),
    ("no shared group", "stream_setup_failed", "require the installation shared group"),
])
async def test_stream_setup_failure_keeps_the_attach_and_says_why(
    harness, layout, reservation, caplog, monkeypatch, cause, reason, logged,
):
    """Supervisor decision on V2 1311: it denies live output only, never the attach or input. #2864: say which."""
    _cannot_set_up_the_stream(cause, harness, layout, monkeypatch)
    with caplog.at_level("WARNING", logger=pane_hub.logger.name):
        watcher = await harness.hub.subscribe("watcher")
    assert b"fixture screen" in await shown(watcher)
    assert await receive(watcher) == {"type": "output_unavailable", "reason": reason}
    assert logged in caplog.text and harness.tmux.attachments == 0
    await harness.hub.write(reservation, [("key", "Up")], still_typing=None)
    assert any("send-keys" in " ".join(args) for args, _ in harness.tmux.calls)
    # With no stream there is no pipe, so the heartbeat must not add a pipe_closed frame.
    await harness.hub._heartbeat()
    assert await receive(watcher) == {"type": "ping"}


async def _refused_viewer(harness, layout):
    """Attach one viewer while the stream folder is refused, then remove the folder as an admin does."""
    layout.supervisor_stream_dir.mkdir(mode=0o700)
    layout.supervisor_stream_dir.chmod(0o755)
    viewer = await harness.hub.subscribe("refused")
    layout.supervisor_stream_dir.rmdir()
    return viewer


@pytest.mark.parametrize("failure", ["replace_pipe", "snapshot", "snapshot_too_large"])
async def test_failed_pipe_with_a_viewer_leaves_no_half_open_stream(harness, layout, monkeypatch, failure):
    first = await _refused_viewer(harness, layout)
    with monkeypatch.context() as patch:
        if failure == "snapshot_too_large":
            patch.setattr(harness.tmux, "screen", b"x" * pane_hub.SUBSCRIBER_BYTES)
            await harness.hub.subscribe("second")
        else:
            real = getattr(pane_hub._Pane, failure)

            async def cancelled(pane, *args):
                # tmux can finish the command before the cancellation arrives.
                await real(pane, *args)
                raise asyncio.CancelledError

            patch.setattr(pane_hub._Pane, failure, cancelled)
            with pytest.raises(asyncio.CancelledError):
                await harness.hub.subscribe("second")
    assert not harness.tmux.piped and not list(layout.supervisor_stream_dir.iterdir())
    third = await harness.hub.subscribe("third")
    assert b"fixture screen" in await shown(third)
    harness.tmux.emit(b"new output")
    assert await receive(third) == b"new output"
    assert first in harness.hub._subscribers.values()


async def test_pane_lost_during_attach_removes_the_new_stream(harness, layout):
    harness.tmux.exit_code = 1
    with pytest.raises(pane_hub.PaneGone):
        await harness.hub.subscribe("watcher")
    assert not list(layout.supervisor_stream_dir.iterdir())


@pytest.mark.parametrize(("target", "method", "failure"), [
    ("_Stream", "close", OSError),
    ("_Pane", "stop_pipe", asyncio.CancelledError),
])
async def test_pane_lost_during_attach_closes_the_hub_when_stream_cleanup_fails(
    harness, layout, monkeypatch, target, method, failure,
):
    first = await _refused_viewer(harness, layout)

    async def lost(*args):
        raise pane_hub.PaneGone(pane_hub.PANE_GONE_REASON)

    def fail(*args):
        raise failure("fixture cleanup failure")

    monkeypatch.setattr(pane_hub._Pane, "replace_pipe", lost)
    monkeypatch.setattr(getattr(pane_hub, target), method, fail)
    with pytest.raises(failure, match="fixture cleanup failure"):
        await harness.hub.subscribe("second")
    assert await receive(first) == {"type": "closed", "code": 4404, "reason": pane_hub.PANE_GONE_REASON}
    harness.release.assert_awaited_once()
    with pytest.raises(pane_hub.PaneGone):
        await harness.hub.subscribe("third")


@pytest.mark.parametrize("unread", [False, True])
async def test_existing_viewers_are_told_when_output_returns(harness, layout, monkeypatch, unread):
    first = await _refused_viewer(harness, layout)
    if unread:
        # The first viewer has read nothing, so its queue has no room for one more screen.
        monkeypatch.setattr(pane_hub, "SUBSCRIBER_BYTES", first._pending_bytes + 20)
    else:
        assert b"fixture screen" in await shown(first)
        assert await receive(first) == {"type": "output_unavailable", "reason": "stream_folder_refused"}
    harness.tmux.screen = b"screen after the fix\n"
    second = await harness.hub.subscribe("second")
    assert await receive(first) == {"type": "output_available"}
    assert b"screen after the fix" in await shown(first)
    assert b"screen after the fix" in await shown(second)
    harness.tmux.emit(b"new output")
    for viewer in (first, second):
        assert await receive(viewer) == b"new output"


async def test_closed_output_pipe_tells_subscribers_once(harness):
    first = await harness.hub.subscribe("first")
    assert b"fixture screen" in await shown(first)
    await harness.hub._heartbeat()
    assert await receive(first) == {"type": "ping"}
    # tmux closes the pipe when its process exits, for example when the agent user cannot reach the FIFO.
    harness.tmux.piped = False
    await harness.hub._heartbeat()
    assert await receive(first) == {"type": "output_unavailable", "reason": "pipe_closed"}
    assert await receive(first) == {"type": "ping"}
    await harness.hub._heartbeat()
    assert await receive(first) == {"type": "ping"}
    second = await harness.hub.subscribe("second")
    assert b"fixture screen" in await shown(second)
    assert await receive(second) == {"type": "output_unavailable", "reason": "pipe_closed"}


@pytest.mark.parametrize(("case", "state"), [
    ("reachable", "pass"),
    ("0700-parent", "fail"),
    ("unreadable", "unknown"),
    ("symlinked-reachable", "pass"),
    ("symlinked-0700-parent", "fail"),
    ("symlinked-0700-target-parent", "fail"),
    ("symlinked-chain-reachable", "pass"),
    ("symlinked-chain-blocked", "fail"),
    ("symlinked-parent-traversal-reachable", "pass"),
    ("symlinked-parent-traversal-blocked", "fail"),
    ("symlinked-readlink-error", "unknown"),
    ("symlinked-readlink-loop", "unknown"),
])
async def test_layout_check_requires_agent_reach_to_the_stream_root(tmp_path, layout, monkeypatch, case, state):
    home = tmp_path / "controller-home"
    home.mkdir(mode=0o700)
    home.chmod(0o700 if case in {"0700-parent", "symlinked-0700-parent"} else 0o710)
    work = home / "work"
    if case.startswith("symlinked-"):
        target_parent = tmp_path / "target-home"
        target_parent.mkdir()
        target_parent.chmod(0o700 if case == "symlinked-0700-target-parent" else 0o710)
        target = target_parent / "shared-work"
        target.mkdir()
        target.chmod(0o2770)
        if case.startswith(("symlinked-chain-", "symlinked-parent-traversal-")):
            intermediate = tmp_path / "intermediate"
            intermediate.mkdir()
            intermediate.chmod(0o700 if case.endswith("-blocked") else 0o710)
            if case.startswith("symlinked-chain-"):
                link = intermediate / "link"
                link.symlink_to(target, target_is_directory=True)
                work.symlink_to(link, target_is_directory=True)
            else:
                work.symlink_to(Path("..") / intermediate.name / ".." / target_parent.name / target.name,
                                target_is_directory=True)
        else:
            work.symlink_to(target, target_is_directory=True)
    else:
        work.mkdir()
        work.chmod(0o2770)
    tmp_path.chmod(0o710)
    layout = layout.model_copy(update={
        "mode": "dedicated", "shared_group": grp.getgrgid(os.getegid()).gr_name, "work_root": work,
        "agent_user": "fixture-agent",
    })
    await pane_hub.cleanup_startup(layout, [], tmux=FakeTmux(), probe=FakeProbe())
    controller = pwd.getpwuid(os.geteuid())
    agent = SimpleNamespace(pw_name="fixture-agent", pw_uid=os.geteuid() + 1, pw_gid=os.getegid())
    monkeypatch.setattr(layout_checks.pwd, "getpwnam", lambda name: agent if name == "fixture-agent" else controller)
    monkeypatch.setattr(layout_checks.os, "getgrouplist", lambda name, gid: [gid])
    inside = tmp_path.resolve()

    def folder_stat(folder):
        if case == "unreadable" and folder == inside.parent:
            raise PermissionError("fixture")
        if folder.is_relative_to(tmp_path.absolute()) or folder.is_relative_to(inside):
            return os.stat(folder)
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o755)

    monkeypatch.setattr(layout_checks, "_folder_stat", folder_stat)
    if case in {"symlinked-readlink-error", "symlinked-readlink-loop"}:
        readlink = Path.readlink
        fixture_link = home.resolve() / work.name

        def fixture_readlink(folder):
            if folder == fixture_link:
                if case == "symlinked-readlink-error":
                    raise PermissionError("fixture")
                return Path(work.name)
            return readlink(folder)

        monkeypatch.setattr(Path, "readlink", fixture_readlink)
    reading = await layout_checks._work_root(SimpleNamespace(layout=SimpleNamespace(layout=layout)))
    assert reading.state == state, f"Expected layout state {state}, got {reading.state}"
    if case in {"0700-parent", "symlinked-0700-parent"}:
        assert reading.evidence["blocked_folder"] == str(home.absolute())
    elif case == "symlinked-0700-target-parent":
        assert reading.evidence["blocked_folder"] == str(target_parent.resolve())
    elif case in {"symlinked-chain-blocked", "symlinked-parent-traversal-blocked"}:
        assert reading.evidence["blocked_folder"] == str(intermediate.resolve())


@pytest.mark.removal_probe
async def test_layout_reach_probe_requires_the_lexical_prefixes(tmp_path, layout, monkeypatch):
    original = layout_checks._first_blocked_folder
    # Resolving the input up front removes the lexical prefixes, as the old
    # check did. The fixture has a reachable target and a blocked lexical parent.
    monkeypatch.setattr(layout_checks, "_first_blocked_folder", lambda path, agent: original(path.resolve(strict=True), agent))
    with pytest.raises(AssertionError, match="Expected layout state fail, got pass"):
        await test_layout_check_requires_agent_reach_to_the_stream_root(
            tmp_path, layout, monkeypatch, "symlinked-0700-parent", "fail",
        )


def resizes(harness):
    return [shlex.split(args[5])[4::2] for args, _ in harness.tmux.calls
            if args[0] == "if-shell" and args[5].startswith("resize-window")]


async def assert_told_to_update(viewer):
    """The line and the end, and nothing of the screen (#3563)."""
    line = await receive(viewer)
    assert b"This terminal needs a newer version of the app. Please update it." in line
    assert b"screen" not in line and b"drawn" not in line
    # The released Android app connects again after every code but 4401, 4403 and 4404.
    assert await receive(viewer) == {"type": "closed", "code": 4403, "reason": "update_needed"}
    assert viewer._queue.empty()


async def old_and_new(harness):
    viewers = await harness.hub.subscribe("old", knows_sizes=False), await harness.hub.subscribe("new")
    for viewer in viewers:
        await shown(viewer)
    return viewers


async def resize(harness, reservation, cols=120, rows=40, end_old_viewers=False):
    return await harness.hub.resize(reservation, cols, rows, end_old_viewers=end_old_viewers,
                                    authorize=harness.authorize, still_typing=lambda: harness.typing.return_value)


@pytest.mark.parametrize(("wanted", "size"), [
    ((120, 40), (120, 40)), ((200, 60), (200, 60)), ((201, 61), (200, 60)), ((79, 23), (80, 24)), ((1, 10**9), (80, 60)),
])
async def test_typing_person_changes_the_size_within_the_limits(harness, reservation, wanted, size):
    harness.tmux.size = (100, 30)
    viewers = [await harness.hub.subscribe(name) for name in ("typist", "watcher")]
    for viewer in viewers:
        await shown(viewer, 100, 30)
    harness.clock.now = 500
    assert await resize(harness, reservation, *wanted)
    for viewer in viewers:
        assert b"redrawn screen" in await shown(viewer, *size)
    assert harness.hub.last_input_at == 500  # chat waits, as after a key
    # The same size again changes nothing and does not hold chat back.
    harness.clock.now = 600
    assert await resize(harness, reservation, *wanted)
    assert len(resizes(harness)) == 1 and harness.hub.last_input_at == 500
    assert all(viewer._queue.empty() for viewer in viewers)


async def test_output_of_the_old_size_comes_before_the_new_size(harness, reservation, monkeypatch):
    monkeypatch.setattr(pane_hub, "REDRAW_SECONDS", 0.05)
    viewer = await harness.hub.subscribe("viewer")
    await shown(viewer)
    async with harness.hub._lock:  # the pump cannot read it first
        harness.tmux.emit(b"drawn for 80 by 24")
        waiting = asyncio.create_task(resize(harness, reservation))
        await asyncio.sleep(0)
    assert await waiting
    assert await receive(viewer) == b"drawn for 80 by 24"
    await shown(viewer, 120, 40)
    # The harness redraws a moment later, and then everybody gets the finished screen.
    harness.tmux.screen = b"finished screen\n"
    assert b"finished screen" in await shown(viewer, 120, 40)


@pytest.mark.parametrize(("step", "lost"), [("close", "typing"), *(
    (step, lost) for step in ("numbers", "_distribute", "verify_process") for lost in ("hold", "authorize", "typing"))])
async def test_resize_needs_the_typing_right_and_the_access_right_before_the_change(
        harness, reservation, monkeypatch, step, lost):
    """Another person can take over in each step before tmux gets the command. The last one closes the database session."""
    viewers = await old_and_new(harness)
    harness.clock.now = 5
    owner = {"_distribute": pane_hub.PaneHub, "close": harness.db}.get(step, pane_hub._Pane)
    real, done = getattr(owner, step), []

    async def lose(self, *args):
        result = await real(self, *args)
        done.append(step)
        if step != "verify_process" or len(done) == 2:  # the first one belongs to the read of the size
            getattr(harness, lost).return_value = False
        return result

    async with harness.hub._lock:  # the pump cannot read it first
        harness.tmux.emit(b"waiting")
        monkeypatch.setattr(owner, step, lose)
        waiting = asyncio.create_task(resize(harness, reservation, end_old_viewers=True))
        await asyncio.sleep(0)
    with pytest.raises(writer.WriterLost):
        await waiting
    assert resizes(harness) == [] and harness.hub.last_input_at == 0 and harness.tmux.size == (80, 24)
    assert [await receive(viewer) for viewer in viewers] == [b"waiting"] * 2 and len(harness.hub._subscribers) == 2


async def test_refusal_by_tmux_keeps_the_size_and_every_viewer(harness, reservation):
    harness.tmux.keeps_size = True
    viewers = await old_and_new(harness)
    assert await resize(harness, reservation, end_old_viewers=True)
    for viewer in viewers:
        await shown(viewer)
    assert not harness.hub._closed and len(harness.hub._subscribers) == 2


async def test_resize_after_the_last_viewer_left_keeps_the_heartbeat_of_the_next_one(harness, reservation):
    assert await resize(harness, reservation)
    await harness.hub.subscribe("next")
    assert "PaneHub._monitor" in [task.get_coro().__qualname__ for task in harness.hub._tasks]


@pytest.mark.parametrize("change", ["pane_pid", "pane_dead"])
async def test_resize_never_reaches_another_pane(harness, reservation, change):
    viewer = await harness.hub.subscribe("viewer")
    await shown(viewer)
    harness.tmux.pane = replace(harness.tmux.pane, **{change: 1})
    with pytest.raises(pane_hub.PaneGone):
        await resize(harness, reservation)
    assert harness.tmux.size == (80, 24)
    assert (await receive(viewer))["code"] == pane_hub.PANE_GONE_CODE


@pytest.mark.parametrize("size", [(120, 40), (70, 24), (80, 25)])
async def test_an_old_client_gets_no_screen_of_another_size(harness, size):
    harness.tmux.size = size
    old = await harness.hub.subscribe("old", knows_sizes=False)
    await assert_told_to_update(old)
    assert harness.hub._subscribers == {} and not harness.tmux.piped and not harness.hub._tasks
    await shown(await harness.hub.subscribe("new"), *size)


@pytest.mark.parametrize("leaves", [True, False])
async def test_an_old_client_holds_the_size_until_it_leaves_or_its_time_is_over(harness, reservation, leaves):
    old, new = await old_and_new(harness)
    assert not await resize(harness, reservation)
    assert resizes(harness) == [] and old._queue.empty()
    assert await resize(harness, reservation, 80, 24)  # nothing to wait for
    if leaves:
        await harness.hub.unsubscribe("old")
    assert await resize(harness, reservation, end_old_viewers=not leaves)
    await shown(new, 120, 40)
    if not leaves:
        await assert_told_to_update(old)
    assert list(harness.hub._subscribers) == ["new"]


@pytest.mark.parametrize("found_by", ["output", "heartbeat", "new viewer"])
async def test_a_size_from_the_host_ends_old_clients_before_its_output(harness, found_by):
    old, new = await old_and_new(harness)
    harness.tmux.size = (100, 30)
    if found_by == "heartbeat":
        await harness.hub._heartbeat()
    elif found_by == "new viewer":
        await shown(await harness.hub.subscribe("another"), 100, 30)
    else:
        harness.tmux.emit(b"drawn for 100 by 30")
        assert await receive(new) == b"drawn for 100 by 30"
    await shown(new, 100, 30)
    await assert_told_to_update(old)


async def test_the_largest_screen_reaches_every_viewer_in_parts_that_every_client_takes(harness):
    """At 200 by 60, measured with tmux: 492,060 bytes with two colours in each cell, 933,925 with changing styles too."""
    connected = await harness.hub.subscribe("connected")
    await shown(connected)
    harness.tmux.size = (200, 60)
    harness.tmux.screen = b"".join(b"%078d" % cell for cell in range(200 * 60)) + b"\n"
    await harness.hub._heartbeat()
    for viewer in connected, await harness.hub.subscribe("new"):
        assert await receive(viewer) == {"type": "size", "cols": 200, "rows": 60}
        frames = [await receive(viewer) for _ in range(viewer._queue.qsize())]
        parts = [frame for frame in frames if frame != {"type": "ping"}]
        assert max(map(len, parts)) <= 65536  # the limit of the terminal client
        assert harness.tmux.screen[:-1] in b"".join(parts)
