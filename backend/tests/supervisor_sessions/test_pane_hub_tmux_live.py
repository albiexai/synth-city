"""Opt-in routing and restart checks on disposable named tmux servers."""

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.database import SupervisorSession
from app.services.supervisor_sessions import pane_hub, pane_tmux
from app.services.supervisor_sessions.tmux import PaneProbe
from tests.supervisor_sessions.test_pane_hub import layout as layout


pytestmark = [
    pytest.mark.tmux_live,
    pytest.mark.skipif(os.environ.get("SYNTH_CITY_RUN_TMUX_LIVE") != "1", reason="opt-in private tmux check"),
    pytest.mark.asyncio,
]

_ECHO = (
    "import os, tty\n"
    "tty.setraw(0)\n"
    "os.write(1, b'fixture ready\\n')\n"
    "while data := os.read(0, 4096):\n"
    "    os.write(1, data)\n"
)


@asynccontextmanager
async def no_database():
    yield SimpleNamespace(get=AsyncMock(return_value=None))


class FixtureServer:
    def __init__(self, command, environment):
        self.command = command
        self.environment = environment

    def run(self, *args, check=True):
        return subprocess.run([*self.command, *args], env=self.environment, check=check,
                              capture_output=True, timeout=5).stdout

    async def start(self, name):
        pane, pid = self.run(
            "new-session", "-d", "-s", name, "-x", "85", "-y", "27", "-P", "-F", "#{pane_id} #{pane_pid}",
            sys.executable, "-c", _ECHO,
        ).decode().split()
        for _ in range(100):
            if b"fixture ready" in self.run("capture-pane", "-p", "-t", pane):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("The private fixture did not start")
        # The fixture process is ours and never accepts shell commands.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return SupervisorSession(id=1, state="running", pane_id=pane, pane_pid=int(pid),
                                 pane_proc_start=fields[19], boot_id=PaneProbe().boot_id())


@pytest.fixture
def server(private_tmux, monkeypatch):
    command, environment = private_tmux
    server = FixtureServer(command("pane-hub"), environment())
    monkeypatch.setenv("TMUX_TMPDIR", server.environment["TMUX_TMPDIR"])
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command", lambda: server.command)
    monkeypatch.setattr(pane_hub.writer, "hold", AsyncMock(return_value=True))
    try:
        yield server
    finally:
        server.run("kill-server", check=False)


async def expect_text(watcher, marker):
    captured = bytearray()
    async with asyncio.timeout(3):
        while marker not in captured:
            frame = await watcher.receive()
            if isinstance(frame, bytes):
                captured.extend(frame)
            else:
                assert frame["type"] == "size"


async def test_private_pipe_stays_on_the_bound_pane_and_keeps_its_size(server, layout, tmp_path):
    directory = tmp_path / "state with spaces"
    directory.mkdir()
    layout = layout.model_copy(update={"state_dir": directory})
    bound, other = await server.start("bound"), await server.start("other")
    size_before = server.run("display-message", "-p", "-t", bound.pane_id, "#{pane_width} #{pane_height}")
    reservation = SimpleNamespace(id=1, supervisor_session_id=bound.id, holder_ref="fixture", holder_kind="paste")
    hub = pane_hub.PaneHub(bound, layout, session_factory=no_database)
    try:
        first = await hub.subscribe("first")
        second = await hub.subscribe("second")
        await expect_text(first, b"fixture ready")
        await expect_text(second, b"fixture ready")
        literal = "literal; #{pane_id} fixture"
        await hub.paste_text(reservation, literal, submit=False, still_typing=None)
        await expect_text(first, literal.encode())
        await expect_text(second, literal.encode())
        assert literal.encode() not in server.run("capture-pane", "-p", "-t", other.pane_id)
        assert server.run("display-message", "-p", "-t", bound.pane_id, "#{pane_width} #{pane_height}") == size_before
    finally:
        await hub.close(1001, "fixture_done", release_writer=False)


async def test_viewers_get_the_size_of_a_real_pane_and_its_change(server, layout):
    record = await server.start("bound")
    reservation = SimpleNamespace(id=1, supervisor_session_id=record.id, holder_ref="fixture", holder_kind="paste")

    def real_size():
        answer = server.run("display-message", "-p", "-t", record.pane_id, "#{pane_width} #{pane_height}")
        cols, rows = map(int, answer.split())
        return {"type": "size", "cols": cols, "rows": rows}

    hub = pane_hub.PaneHub(record, layout, session_factory=no_database)
    try:
        viewer = await hub.subscribe("viewer")
        assert await viewer.receive() == (before := real_size())
        await expect_text(viewer, b"fixture ready")
        server.run("resize-window", "-t", record.pane_id, "-x", "100", "-y", "30")
        await hub.paste_text(reservation, "typed after the change", submit=False, still_typing=None)
        async with asyncio.timeout(3):
            while isinstance(frame := await viewer.receive(), bytes):
                pass
            assert frame == real_size() != before
            assert b"typed after the change" in await viewer.receive()
    finally:
        await hub.close(1001, "fixture_done", release_writer=False)


async def test_recreated_fixture_pane_refuses_the_old_binding(server, layout):
    original = await server.start("original")
    server.run("kill-server")
    replacement = await server.start("replacement")
    assert replacement.pane_id == original.pane_id and replacement.pane_pid != original.pane_pid
    old_hub = pane_hub.PaneHub(original, layout, session_factory=no_database)
    with pytest.raises(pane_hub.PaneGone):
        await old_hub.subscribe("stale")
    assert server.run("display-message", "-p", "-t", replacement.pane_id, "#{pane_pipe}").strip() == b"0"


async def test_restarted_hub_replaces_the_stale_pipe_and_receives_output(server, layout):
    record = await server.start("bound")
    reservation = SimpleNamespace(id=1, supervisor_session_id=record.id, holder_ref="fixture", holder_kind="paste")
    old_hub = pane_hub.PaneHub(record, layout, session_factory=no_database)
    await expect_text(await old_hub.subscribe("old"), b"fixture ready")
    # Simulate controller exit: discard local tasks and descriptors, leaving tmux and the FIFO path.
    for task in old_hub._tasks:
        task.cancel()
    await asyncio.gather(*old_hub._tasks, return_exceptions=True)
    stream = old_hub._stream
    asyncio.get_running_loop().remove_reader(stream.reader)
    os.close(stream.reader)
    os.close(stream.keeper)
    assert stream.path.exists()
    assert server.run("display-message", "-p", "-t", record.pane_id, "#{pane_pipe}").strip() == b"1"

    new_hub = pane_hub.PaneHub(record, layout, session_factory=no_database)
    try:
        watcher = await new_hub.subscribe("replacement")
        await expect_text(watcher, b"fixture ready")
        await new_hub.paste_text(reservation, "output after restart", submit=False, still_typing=None)
        await expect_text(watcher, b"output after restart")
    finally:
        await new_hub.close(1001, "fixture_done", release_writer=False)
    await pane_hub.cleanup_startup(layout, [record])
    assert not stream.path.parent.exists()


async def test_real_pane_takes_the_size_and_keeps_it_for_a_new_hub(server, layout, monkeypatch):
    """#3563: tmux keeps the size, so it is still there after a restart of the controller."""
    monkeypatch.setattr(pane_hub, "REDRAW_SECONDS", 600)
    record = await server.start("bound")
    reservation = SimpleNamespace(id=1, supervisor_session_id=record.id, holder_ref="fixture", holder_kind="terminal")

    async def allowed():
        return True

    def real_size():
        return tuple(map(int, server.run("display-message", "-p", "-t", record.pane_id,
                                         "#{pane_width} #{pane_height}").split()))

    async def next_size(viewer):
        async with asyncio.timeout(3):
            while isinstance(frame := await viewer.receive(), bytes):
                pass
        return frame["cols"], frame["rows"]

    hub = pane_hub.PaneHub(record, layout, session_factory=no_database)
    try:
        viewer = await hub.subscribe("viewer")
        assert await next_size(viewer) == real_size()
        for wanted, size in (((180, 50), (180, 50)), ((40, 10), (80, 24)), ((150, 45), (150, 45))):
            assert await hub.resize(reservation, *wanted, end_old_viewers=False, authorize=allowed, still_typing=lambda: True)
            assert await next_size(viewer) == real_size() == size
    finally:
        await hub.close(1001, "fixture_done", release_writer=False)

    restarted = pane_hub.PaneHub(record, layout, session_factory=no_database)
    try:
        assert await next_size(await restarted.subscribe("viewer")) == (150, 45)
    finally:
        await restarted.close(1001, "fixture_done", release_writer=False)
