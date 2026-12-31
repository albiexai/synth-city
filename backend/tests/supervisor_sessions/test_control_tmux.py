"""Input over one lasting tmux client in control mode (#3562). Real tmux is always a private server of the test."""
import asyncio
from contextlib import contextmanager
import subprocess
import sys
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.database import FactoryAuditEvent, SupervisorSession
from app.services import factory_audit_service
from app.services.supervisor_sessions import control_tmux, pane_hub, pane_tmux, writer
from app.services.supervisor_sessions.control_tmux import ControlTmux, control_line, pipe_holding, quote
from app.services.supervisor_sessions.pane_tmux import (
    BoundPane, BracketedPasteOff, PaneInputRefused, SupervisorTmux, paste_block, send_input,
)
from app.services.supervisor_sessions.tmux import PaneProbe
from tests.supervisor_sessions.test_launch import _launch, env as launch_env  # noqa: F401 (a fixture)
from tests.tmux_guard import TmuxGuard
from tests.supervisor_sessions.test_pane_hub import layout as layout
from tests.supervisor_sessions.test_terminal_route import (
    connect, env as env, headers, issue, mode as writer_mode, terminal_client as terminal_client,
)
from tests.users.test_mobile_sessions import mobile_config as mobile_config
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = pytest.mark.asyncio

# Keeps the bytes that arrive in the pane. With "paste" it asks for bracketed paste.
_PANE = """
import os, sys, tty
tty.setraw(0)
with open(sys.argv[1], 'wb', buffering=0) as kept:
    os.write(1, (b'\\x1b[?2004h' if sys.argv[2:] else b'') + b'ready')
    while data := os.read(0, 4096):
        kept.write(data)
"""
# A control client that answers the marker, refuses the pipe test, and ends or stays silent at the next command.
_FAKE = """
import sys
for number, line in enumerate(sys.stdin):
    if line.startswith('display-message -p synth-'):
        print(f'%begin 1 {number} 1\\n{line.split()[-1]}\\n%end 1 {number} 1', flush=True)
    elif line.startswith('load-buffer '):
        print(f'%begin 1 {number} 1\\nrefused\\n%error 1 {number} 1', flush=True)
    else:
        with open(sys.argv[1], 'a') as kept:
            kept.write(line)
        if sys.argv[2] == 'hangs':
            sys.stdin.read()  # until the controller gives up
        break
"""


@pytest.fixture
def server(private_tmux, monkeypatch):
    command, environment = private_tmux
    prefix, variables = command("control"), environment()
    monkeypatch.setenv("TMUX_TMPDIR", variables["TMUX_TMPDIR"])
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command", lambda: prefix)

    def tmux(*args, check=True):
        return subprocess.run([*prefix, *args], env=variables, check=check, capture_output=True, timeout=10).stdout

    try:
        yield tmux
    finally:
        tmux("kill-server", check=False)


@pytest.fixture
def started(monkeypatch):
    """The arguments of each program that the controller starts."""
    calls, real = [], asyncio.create_subprocess_exec

    async def record(*args, **options):
        calls.append(args)
        return await real(*args, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    return calls


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


async def start(server, tmp_path, *mode):
    kept = tmp_path / "kept"
    pane, pid = server("new-session", "-d", "-x", "80", "-y", "24", "-P", "-F", "#{pane_id} #{pane_pid}",
                       sys.executable, "-c", _PANE, str(kept), *mode).decode().split()
    await until(lambda: b"ready" in server("capture-pane", "-p", "-t", pane))
    return BoundPane(17, pane, int(pid)), kept


@pytest.mark.invariant
async def test_the_guard_allows_only_the_attach_of_a_private_control_client(tmp_path):
    guard = TmuxGuard(tmp_path)
    prefix = ("/usr/bin/tmux", "-f", "/dev/null", "-L", "fixture-own")
    guard.private_commands[prefix] = str(tmp_path)

    def check(*words, **variables):
        guard.check(prefix[0], [*prefix, *words], {"TMUX_TMPDIR": str(tmp_path), **variables})

    check("-C", "attach-session", "-t", "$0")
    for words in (("-C",), ("-C", "kill-server"), ("-C", "-S", "/x", "attach-session"), ("-CC", "attach-session"),
                  ("-v", "-C", "attach-session")):
        with pytest.raises(RuntimeError):
            check(*words)
    with pytest.raises(RuntimeError):
        check("-C", "attach-session", TMUX="/a/live/socket,1,0")


async def test_only_commands_without_text_are_written_to_the_client():
    assert quote(b'a"\n;$') == '"\\141\\042\\012\\073\\044"'
    assert control_line(("load-buffer", "-b", "s5", "-")) is None
    for command in ("display-message -p -t %1 '#{pane_dead}' ; capture-pane -p -t %1", "capture-pane -p -t %1",
                    "pipe-pane -t %1"):
        assert control_line(("if-shell", "-F", "-t", "%1", "1", command, "display-message -p no")) is None
    with pipe_holding(b"text") as path, open(path, "rb") as given:
        assert given.read() == b"text"
    with pipe_holding(b"x" * (2 << 20)) as path:
        assert path is None  # more than a pipe holds: the caller loads it with a program


async def test_input_arrives_unchanged_through_one_client(server, started, tmp_path):
    pane, kept = await start(server, tmp_path)
    tmux = ControlTmux(pane.pane_id, SupervisorTmux())
    texts = ["plain ", "\"two\" 'one' \\back", "$HOME ~ #{pane_id} %end", "a;", ";", "-p --", "é 漢 🎉",
             "one\ntwo", "long" * 4096]
    for text in texts:
        await send_input(tmux, pane, [("text", text), ("key", "Enter")])
    expected = b"".join(text.encode() + b"\r" for text in texts)
    await until(lambda: len(kept.read_bytes()) >= len(expected))
    assert kept.read_bytes() == expected
    assert len(started) == 2  # one to learn the session, and the client: none for a text or a key
    assert len(server("list-clients").splitlines()) == 1
    assert not server("list-buffers")
    await tmux.close()


async def test_a_server_that_cannot_open_the_pipe_gets_text_by_a_program(server, started, tmp_path, monkeypatch):
    @contextmanager
    def of_another_user(data):
        yield "/proc/1/fd/0"  # as in a Dedicated installation: the server may not open the controller's files

    monkeypatch.setattr(control_tmux, "pipe_holding", of_another_user)
    pane, kept = await start(server, tmp_path)
    tmux = ControlTmux(pane.pane_id, SupervisorTmux())
    for text in ("one ", "two "):
        await send_input(tmux, pane, [("text", text)])
    await until(lambda: kept.read_bytes() == b"one two ")
    assert [argv.count("load-buffer") for argv in started] == [0, 0, 1, 1]  # the session, the client, two texts
    assert not any("one " in word or "two " in word for argv in started for word in argv)
    await tmux.close()


async def paste_outcome(tmux, pane):
    try:
        await paste_block(tmux, pane, "one\ntwo ")
    except BracketedPasteOff as error:
        return error.tmux_version
    return "pasted"


@pytest.mark.parametrize("mode", [["paste"], []], ids=["bracketed", "plain"])
async def test_a_chat_block_has_the_same_answer_over_the_client(server, tmp_path, mode):
    pane, kept = await start(server, tmp_path, *mode)
    expected = await paste_outcome(SupervisorTmux(), pane)  # tmux before 3.7 refuses every block
    first = kept.read_bytes()
    tmux = ControlTmux(pane.pane_id, SupervisorTmux())
    assert await paste_outcome(tmux, pane) == expected
    await tmux.close()
    if expected == "pasted":
        await until(lambda: len(kept.read_bytes()) >= 2 * len(first))
        assert kept.read_bytes() == first * 2 and b"\x1b[200~one\ntwo \x1b[201~" == first
    else:
        assert kept.read_bytes() == b""


async def test_the_pane_checks_refuse_over_the_client(server, tmp_path):
    pane, kept = await start(server, tmp_path)
    tmux = ControlTmux(pane.pane_id, SupervisorTmux())
    with pytest.raises(PaneInputRefused):  # another process
        await send_input(tmux, BoundPane(17, pane.pane_id, pane.pane_pid + 1), [("text", "no")])
    server("copy-mode", "-t", pane.pane_id)
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, pane, [("key", "Enter")])
    server("send-keys", "-t", pane.pane_id, "-X", "cancel")
    server("set-option", "-g", "remain-on-exit", "on")
    dead, pid = server("new-window", "-d", "-P", "-F", "#{pane_id} #{pane_pid}", "true").decode().split()
    await until(lambda: server("display-message", "-p", "-t", dead, "#{pane_dead}").strip() == b"1")
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, BoundPane(17, dead, int(pid)), [("text", "no")])
    assert kept.read_bytes() == b""
    assert not server("list-buffers")  # a refused text leaves no buffer
    await tmux.close()


async def test_a_client_that_ended_is_replaced_and_nothing_is_typed_twice(server, tmp_path):
    pane, kept = await start(server, tmp_path)
    tmux = ControlTmux(pane.pane_id, SupervisorTmux())
    await send_input(tmux, pane, [("text", "one ")])
    first = tmux._client
    server("detach-client", "-s", server("display-message", "-p", "-t", pane.pane_id, "#{session_id}").decode().strip())
    await until(lambda: first.broken)
    await send_input(tmux, pane, [("text", "two ")])
    await until(lambda: len(kept.read_bytes()) >= 8)
    assert kept.read_bytes() == b"one two " and tmux._client is not first
    await tmux.close()


@pytest.mark.parametrize("break_", ["ends", "hangs"])
async def test_a_command_that_was_written_is_never_sent_again(monkeypatch, tmp_path, break_):
    record, programs = tmp_path / "record", []
    monkeypatch.setattr(control_tmux, "TIMEOUT", 2)
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command",
                        lambda: (sys.executable, "-c", _FAKE, str(record), break_))

    async def program(*args, stdin=None):
        programs.append(args[0])
        return 0, b"$0\n"

    tmux = ControlTmux("%1", type("Programs", (), {"run": staticmethod(program)})())
    with pytest.raises(OSError):
        await tmux.run("if-shell", "-F", "-t", "%1", "1", "paste-buffer -b s5 -t %1", "display-message -p no")
    assert len(record.read_text().splitlines()) == 1
    assert programs == ["display-message"]  # only the session: the paste did not go to a program
    assert tmux._client is None


async def test_without_a_client_the_program_path_stays(monkeypatch, started):
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command",
                        lambda: (sys.executable, "-c", "raise SystemExit(1)"))  # as a tmux that cannot do it
    programs = []

    async def program(*args, stdin=None):
        programs.append(args[0])
        return 0, b"$0\n"

    tmux = ControlTmux("%1", type("Programs", (), {"run": staticmethod(program)})())
    for _ in range(2):
        await tmux.run("load-buffer", "-b", "s5", "-", stdin=b"text")
    assert programs == ["display-message", "load-buffer", "load-buffer"]
    assert len(started) == 1  # it is not tried for each letter


async def _hub(server, launch_env, layout, tmp_path):
    record = await _launch(launch_env)
    pane, kept = await start(server, tmp_path)
    fields = open(f"/proc/{pane.pane_pid}/stat").read().rsplit(")", 1)[1].split()
    bound = SupervisorSession(id=record.id, state="running", pane_id=pane.pane_id, pane_pid=pane.pane_pid,
                              pane_proc_start=fields[19], boot_id=PaneProbe().boot_id())
    layout.supervisor_stream_dir.mkdir(mode=0o700, exist_ok=True)
    return pane_hub.PaneHub(bound, layout, session_factory=launch_env.sessions), record, kept


async def test_typed_text_stands_in_no_argument_log_or_audit_record(server, started, launch_env, layout, tmp_path, caplog):
    caplog.set_level("DEBUG")
    hub, record, kept = await _hub(server, launch_env, layout, tmp_path)
    async with launch_env.sessions() as db:
        reservation = (await writer.acquire(db, session_id=record.id, holder_kind="terminal", holder_ref="one",
                                            user_id=record.owner_user_id, now=datetime.utcnow(),
                                            actor=factory_audit_service.derive_actor(actor_kind="system"))).reservation
    marker = "typed-marker-é9"
    await hub.subscribe("viewer")  # the client stays, and tmux's own log can be asked
    await hub.write(reservation, [("text", marker)], still_typing=None)
    await until(lambda: kept.read_bytes() == marker.encode())
    log = server("show-messages", "-t", server("list-clients", "-F", "#{client_name}").decode().strip()).decode()
    await hub.unsubscribe("viewer")
    async with launch_env.sessions() as db:
        audit = [repr({column.name: getattr(row, column.key) for column in FactoryAuditEvent.__table__.columns})
                 for row in await db.scalars(select(FactoryAuditEvent))]
    assert audit  # the writer's own events are there
    places = [repr(started), caplog.text, log, *audit]
    for form in (marker, "typed-marker", quote(marker.encode()), quote(marker.encode()).strip('"')):
        assert not [place for place in places if form in place]
    await until(lambda: not server("list-clients"))
    await hub.write(reservation, [("key", "Enter")], still_typing=None)
    await until(lambda: not server("list-clients"))  # a write without a viewer leaves no client
    await hub.close(1000, "done", release_writer=False)


async def test_the_client_leaves_with_the_last_viewer(server, launch_env, layout, tmp_path):
    hub, _, _ = await _hub(server, launch_env, layout, tmp_path)
    await hub.subscribe("viewer")
    assert len(server("list-clients").splitlines()) == 1
    assert server("display-message", "-p", "#{window_width} #{window_height}").split() == [b"80", b"24"]
    await hub.unsubscribe("viewer")
    await until(lambda: not server("list-clients"))
    await hub.close(1000, "done", release_writer=False)


def spy_on_hold(monkeypatch):
    calls, real = [], writer.hold

    async def hold(*args, **kwargs):
        calls.append(kwargs.get("typing", False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(writer, "hold", hold)
    return calls


@pytest.mark.invariant
async def test_a_hub_write_checks_as_often_as_before_and_a_paste_saves(server, launch_env, layout, tmp_path, monkeypatch):
    hub, record, _ = await _hub(server, launch_env, layout, tmp_path)
    async with launch_env.sessions() as db:
        reservation = (await writer.acquire(db, session_id=record.id, holder_kind="terminal", holder_ref="one",
                                            user_id=record.owner_user_id, now=datetime.utcnow(),
                                            actor=factory_audit_service.derive_actor(actor_kind="system"))).reservation
    calls, authorize = spy_on_hold(monkeypatch), AsyncMock(return_value=True)
    await hub.write(reservation, [("text", "a")], still_typing=None, authorize=authorize)
    assert calls == [True, True] and authorize.await_count == 2  # before the write, and before the paste
    calls.clear()
    await hub.paste_text(reservation, "pasted", submit=False, still_typing=None, authorize=authorize)
    assert calls == [False, False] and authorize.await_count == 4
    await hub.close(1000, "done", release_writer=False)


@pytest.mark.invariant
async def test_only_terminal_input_that_arrives_is_checked_as_typing(env, terminal_client, monkeypatch):
    client, _ = terminal_client
    calls = spy_on_hold(monkeypatch)
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        assert writer_mode(socket, False) == {"type": "mode", "readOnly": False}
        socket.send_bytes(b"a")
        assert socket.receive_json() == {"type": "fixture_written"}
    assert calls == [False, True]  # taking the writer saves; the letter is typing
