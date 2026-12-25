"""Opt-in: one chat delivery through a real tmux, on a disposable private server (CV-R4c, #2747).

A small program replays the captured screens and records each byte that it gets. It is not a real harness.
SYNTH_CITY_CHAT_TMUX names another tmux binary. Chat needs 3.7 or newer; with an older one it must type nothing.
"""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.models.database import SupervisorSession
from app.services.supervisor_sessions import pane_hub, pane_tmux
from app.services.supervisor_sessions.chat_delivery import DeliveryProgress, DeliveryResult
from app.services.supervisor_sessions.pane_tmux import SupervisorTmux, clean_chat_text
from app.services.supervisor_sessions.tmux import PaneProbe
from tests.supervisor_sessions.test_chat_screen import BOTH, HELLO, MEASURED_VERSIONS, ROOT
from tests.supervisor_sessions.test_pane_hub import layout as layout
from tests.supervisor_sessions.test_writer_reservation import env as env, rows

pytestmark = [
    pytest.mark.tmux_live,
    pytest.mark.skipif(os.environ.get("SYNTH_CITY_RUN_TMUX_LIVE") != "1", reason="opt-in private tmux check"),
    pytest.mark.asyncio,
]

PASTE = b"\x1b[200~" + clean_chat_text(HELLO).encode() + b"\x1b[201~"
_REPLAY = """
import os, pathlib, sys, tty
folder, log = pathlib.Path(sys.argv[1]), sys.argv[2]
def show(name):
    shown = (folder / f"{name}.ansi").read_bytes().rstrip(b"\\n").replace(b"\\n", b"\\r\\n")
    os.write(1, b"\\x1b[0m\\x1b[H\\x1b[2J" + shown)
tty.setraw(0)
os.write(1, b"\\x1b[?2004h")
show("idle-120x40")
pathlib.Path(log).touch()
got = b""
while data := os.read(0, 65536):
    with open(log, "ab") as file:
        file.write(data)
    got += data
    if b"\\x1b[201~" in got:
        after = got.split(b"\\x1b[201~", 1)[1]
        show("idle-one_line-header-after" if b"\\r" in after else "idle-one_line-header-pasted")
"""


class StoppableTmux(SupervisorTmux):
    """Real tmux. It can stand still directly before or after one command."""

    def __init__(self):
        self.stop, self.reached = None, asyncio.Event()

    async def run(self, *args, stdin=None):
        command = args[5].split()[0] if args[0] == "if-shell" else args[0]
        if self.stop == ("before", command):
            await self.stand_still()
        answer = await super().run(*args, stdin=stdin)
        if self.stop == ("after", command):
            await self.stand_still()
        return answer

    async def stand_still(self):
        self.reached.set()
        await asyncio.Event().wait()


@pytest_asyncio.fixture
async def live(env, layout, private_tmux, isolate_host_tmux, monkeypatch, tmp_path, request):  # noqa: F811
    provider = request.node.callspec.params["provider"]
    command, environment = private_tmux
    variables, prefix = environment(), command("chat")
    if binary := os.environ.get("SYNTH_CITY_CHAT_TMUX"):
        prefix = (binary, *prefix[1:])
        isolate_host_tmux.private_commands[prefix] = variables["TMUX_TMPDIR"]
    monkeypatch.setenv("TMUX_TMPDIR", variables["TMUX_TMPDIR"])
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command", lambda: prefix)

    def tmux(*args, check=True):
        done = subprocess.run([*prefix, *args], env=variables, check=check, capture_output=True, timeout=5)
        return done.stdout.decode()

    log = tmp_path / "received"
    try:
        # One line more than the captured screens, for the status line of tmux.
        pane, pid = tmux(
            "new-session", "-d", "-x", "120", "-y", "41", "-P", "-F", "#{pane_id} #{pane_pid}", sys.executable, "-c",
            _REPLAY, str(ROOT / provider / MEASURED_VERSIONS[provider]), str(log)).split()
        async with asyncio.timeout(5):
            while not log.exists():
                await asyncio.sleep(0.01)
        start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        record = SupervisorSession(id=1, state="running", pane_id=pane, pane_pid=int(pid), pane_proc_start=start,
                                   boot_id=PaneProbe().boot_id())
        transport, progress = StoppableTmux(), DeliveryProgress()
        hub = pane_hub.PaneHub(record, layout, session_factory=env.sessions, tmux=transport)

        async def reserve():
            return HELLO

        async def recheck():
            return None

        yield SimpleNamespace(
            env=env, hub=hub, transport=transport, progress=progress, tmux=tmux, received=log.read_bytes,
            sign=tmux("display-message", "-p", "-t", pane, "#{bracket_paste_flag}").strip(),
            version=tmux("display-message", "-p", "#{version}").strip(),
            deliver=lambda: hub.deliver_chat(
                provider=provider, holder_ref="chat-1", reserve=reserve, recheck=recheck, progress=progress))
        await hub.close(1001, "fixture_done")
    finally:
        tmux("kill-server", check=False)


@BOTH
async def test_message_is_pasted_and_sent_once(live, provider):
    result = await live.deliver()
    if live.sign != "1":  # tmux before 3.7
        assert result == DeliveryResult("wait", "no_bracketed_paste", f"tmux {live.version}")
        assert live.received() == b"" and await rows(live.env) == {}
        return
    assert result == DeliveryResult("delivered", "sent")
    assert live.received() == PASTE + b"\r"
    assert live.tmux("list-buffers") == "" and await rows(live.env) == {"chat-1": (False, "done")}


@BOTH
@pytest.mark.parametrize(("stop", "received"), [
    (("after", "load-buffer"), b""), (("before", "paste-buffer"), b""), (("after", "paste-buffer"), PASTE),
    (("before", "send-keys"), PASTE)], ids=["loaded", "before the paste", "pasted", "before the Enter"])
async def test_cancelled_delivery_leaves_no_buffer_and_no_enter(live, provider, stop, received):
    if live.sign != "1":
        pytest.skip("Nothing is pasted with a tmux before 3.7")
    live.transport.stop = stop
    delivery = asyncio.create_task(live.deliver())
    await asyncio.wait_for(live.transport.reached.wait(), 5)
    # The buffer exists until tmux has pasted it.
    assert bool(live.tmux("list-buffers")) is (received == b"")
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(delivery, 5)
    async with asyncio.timeout(5):
        while len(live.received()) < len(received):
            await asyncio.sleep(0.01)
    assert live.received() == received and live.progress.paste_started
    assert live.tmux("list-buffers") == "" and await rows(live.env) == {"chat-1": (False, "done")}
