import asyncio
import os
import statistics
import subprocess
import sys
import time
from unittest.mock import AsyncMock

import pytest

from app.services.supervisor_sessions import pane_tmux
from app.services.supervisor_sessions.pane_input import InputDecoder
from app.services.supervisor_sessions.pane_tmux import BoundPane, PaneInputRefused, SupervisorTmux, send_input


PANE = BoundPane(session_id=17, pane_id="%4", pane_pid=42)
MARKER = "fixture-input"


class FakeTmux:
    def __init__(self, *, refuse=False, leak_marker=False):
        self.calls = []
        self.refuse = refuse
        self.leak_marker = leak_marker

    async def run(self, *args, stdin=None):
        if self.leak_marker and stdin is not None:
            args = (*args, MARKER)
        self.calls.append((args, stdin))
        if self.refuse and args[0] == "if-shell":
            return 0, b"S5_BOUND_PANE_REFUSED\n"
        return 0, b""


def assert_stdin_only(calls):
    assert all(MARKER not in arg for args, _ in calls for arg in args)
    assert sum(data is not None and MARKER.encode() in data for _, data in calls) == 2


async def send_fixture_input(tmux):
    await send_input(tmux, PANE, InputDecoder().feed(MARKER.encode()))
    literal = MARKER + "; #{pane_id}\x1b\n"
    await send_input(tmux, PANE, [("text", literal)])
    return literal


@pytest.mark.asyncio
async def test_typed_text_never_in_argv():
    tmux = FakeTmux()
    literal = await send_fixture_input(tmux)
    assert_stdin_only(tmux.calls)
    assert [data for _, data in tmux.calls if data is not None] == [MARKER.encode(), literal.encode()]
    for (load, data), (paste, no_stdin) in zip(tmux.calls[::2], tmux.calls[1::2], strict=True):
        assert load[:2] == ("load-buffer", "-b")
        assert load[2].startswith("s5-17-") and load[3:] == ("-",)
        assert paste[:4] == ("if-shell", "-F", "-t", "%4")
        assert paste[5] == f"paste-buffer -d -r -b {load[2]} -t %4"
        assert paste[6] == "display-message -p S5_BOUND_PANE_REFUSED"
        assert data is not None and no_stdin is None


@pytest.mark.removal_probe
@pytest.mark.asyncio
async def test_stdin_invariant_detects_synthetic_marker_in_argv():
    tmux = FakeTmux(leak_marker=True)
    await send_fixture_input(tmux)
    with pytest.raises(AssertionError):
        assert_stdin_only(tmux.calls)


@pytest.mark.asyncio
async def test_allowlisted_key_uses_pane_identity_and_normal_mode():
    tmux = FakeTmux()
    await send_input(tmux, PANE, [("key", "Up")])
    (args, stdin), = tmux.calls
    assert args[:4] == ("if-shell", "-F", "-t", "%4")
    for guard in ("#{==:#{pane_id},%4}", "#{==:#{pane_pid},42}", "#{==:#{pane_dead},0}", "#{==:#{pane_in_mode},0}"):
        assert guard in args[4]
    assert args[5] == "send-keys -t %4 Up"
    assert stdin is None


@pytest.mark.asyncio
async def test_invalid_key_and_target_are_rejected_before_tmux():
    tmux = FakeTmux()
    with pytest.raises(ValueError):
        await send_input(tmux, PANE, [("key", "not-a-key")])
    with pytest.raises(ValueError):
        BoundPane(session_id=17, pane_id="arbitrary-target", pane_pid=42)
    assert tmux.calls == []


@pytest.mark.asyncio
async def test_refused_paste_cleans_its_buffer_and_stops_before_next_item():
    tmux = FakeTmux(refuse=True)
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, PANE, [("text", MARKER), ("key", "Enter")])
    assert [args[0] for args, _ in tmux.calls] == ["load-buffer", "if-shell", "delete-buffer"]
    assert tmux.calls[-1] == (("delete-buffer", "-b", tmux.calls[0][0][2]), None)


@pytest.mark.asyncio
async def test_runner_uses_only_the_supervisor_socket(monkeypatch):
    process = AsyncMock()
    process.communicate.return_value = (b"", None)
    process.returncode = 0
    create = AsyncMock(return_value=process)
    monkeypatch.setattr(pane_tmux.asyncio, "create_subprocess_exec", create)
    await SupervisorTmux().run("load-buffer", "-b", "s5-fixture", "-", stdin=MARKER.encode())
    assert create.await_args.args == ("tmux", "--supervisor-server", "load-buffer", "-b", "s5-fixture", "-")
    process.communicate.assert_awaited_once_with(MARKER.encode())


@pytest.mark.tmux_live
@pytest.mark.skipif(os.environ.get("SYNTH_CITY_RUN_TMUX_LIVE") != "1", reason="opt-in private tmux check")
@pytest.mark.asyncio
async def test_private_tmux_literal_round_trip(private_tmux, monkeypatch, tmp_path):
    command, environment = private_tmux
    prefix = command("pane-input")
    env = environment()
    monkeypatch.setenv("TMUX_TMPDIR", env["TMUX_TMPDIR"])
    monkeypatch.setattr(pane_tmux, "supervisor_tmux_command", lambda: prefix)

    ready, received = tmp_path / "ready", tmp_path / "received"
    literal = "fixture; #{pane_id}\n"
    rounds = 20
    expected = literal.encode() * rounds
    program = (
        "import pathlib, sys, tty; tty.setraw(0); pathlib.Path(sys.argv[1]).touch(); "
        "data = sys.stdin.buffer.read(int(sys.argv[3])); pathlib.Path(sys.argv[2]).write_bytes(data)"
    )

    def tmux(*args):
        return subprocess.run([*prefix, *args], env=env, capture_output=True, check=True, timeout=5).stdout

    async def wait_for(path, size=0):
        for _ in range(250):
            if path.exists() and path.stat().st_size >= size:
                return
            await asyncio.sleep(0.02)
        pytest.fail(f"Private pane did not create {path.name}")

    try:
        pane_id, pane_pid = tmux(
            "new-session", "-d", "-P", "-F", "#{pane_id} #{pane_pid}",
            sys.executable, "-c", program, str(ready), str(received), str(len(expected)),
        ).decode().split()
        await wait_for(ready)
        pane = BoundPane(session_id=17, pane_id=pane_id, pane_pid=int(pane_pid))
        timings = []
        for _ in range(rounds):
            started = time.perf_counter()
            await send_input(SupervisorTmux(), pane, [("text", literal)])
            timings.append((time.perf_counter() - started) * 1_000)
        await wait_for(received, len(expected))
        assert received.read_bytes() == expected
        p95 = statistics.quantiles(timings, n=20, method="inclusive")[-1]
        print(f"Private tmux send_input, {rounds} rounds: p50={statistics.median(timings):.2f} ms, p95={p95:.2f} ms")
    finally:
        subprocess.run([*prefix, "kill-server"], env=env, capture_output=True, timeout=5, check=False)
