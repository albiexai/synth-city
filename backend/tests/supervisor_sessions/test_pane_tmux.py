import asyncio
import os
import re
import shlex
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.supervisor_sessions import pane_tmux
from app.services.supervisor_sessions.pane_input import InputDecoder
from app.services.supervisor_sessions.pane_tmux import (
    BoundPane, BracketedPasteOff, PaneInputRefused, SupervisorTmux, clean_chat_text, paste_block, send_input,
)


PANE = BoundPane(session_id=17, pane_id="%4", pane_pid=42)
MARKER = "fixture-input"
FORMAT_TERM = re.compile(r"#\{([^{}]+)\}")


@dataclass(frozen=True)
class FakePane:
    pane_id: str = "%4"
    pane_pid: int = 42
    pane_dead: int = 0
    pane_in_mode: int = 0
    bracket_paste_flag: str = "1"  # Empty before tmux 3.7.
    version: str = "3.7c"


def expand(text, pane):
    fields = {
        "pane_id": pane.pane_id,
        "pane_pid": str(pane.pane_pid),
        "pane_dead": str(pane.pane_dead),
        "pane_in_mode": str(pane.pane_in_mode),
        "bracket_paste_flag": pane.bracket_paste_flag,
        "version": pane.version,
    }

    def replace(match):
        term = match.group(1)
        if term in fields:
            return fields[term]
        operator, arguments = term.split(":", 1)
        left, right = arguments.split(",")
        if operator == "==":
            result = left == right
        elif operator == "&&":
            result = left == right == "1"
        elif operator == "||":
            result = "1" in (left, right)
        else:
            pytest.fail(f"Unexpected fixture format operator {operator}")
        return "1" if result else "0"

    while "#{" in text:
        text, replaced = FORMAT_TERM.subn(replace, text)
        assert replaced
    return text


def allows_write(condition, pane):
    condition = expand(condition, pane)
    assert condition in {"0", "1"}
    return condition == "1"


class FakeTmux:
    def __init__(self, *, pane=FakePane(), leak_marker=False, load_exit_status=0):
        self.calls = []
        self.writes = []
        self.panes = {} if pane is None else {PANE.pane_id: pane}
        self.leak_marker = leak_marker
        self.load_exit_status = load_exit_status

    async def run(self, *args, stdin=None):
        if self.leak_marker and stdin is not None:
            args = (*args, MARKER)
        self.calls.append((args, stdin))
        if args[0] == "load-buffer":
            return self.load_exit_status, b""
        if args[0] == "if-shell":
            assert args[1:3] == ("-F", "-t")
            pane = self.panes.get(args[3])
            if pane is None:
                return 1, b""
            if not allows_write(args[4], pane):
                command = shlex.split(args[6])
                if len(command) > 3:  # Only a block asks why.
                    assert command[:4] == ["display-message", "-p", "-t", PANE.pane_id] and "-p" in shlex.split(args[5])
                    return 0, expand(command[4], pane).encode() + b"\n"
                assert args[6] == "display-message -p S5_BOUND_PANE_REFUSED"
                return 0, b"S5_BOUND_PANE_REFUSED\n"
            self.writes.append(args[5])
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
        assert "bracket" not in paste[4]  # Only chat needs the sign, and tmux 3.7.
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
    assert tmux.writes == ["send-keys -t %4 Up"]


@pytest.mark.asyncio
async def test_invalid_key_and_target_are_rejected_before_tmux():
    tmux = FakeTmux()
    with pytest.raises(ValueError):
        await send_input(tmux, PANE, [("key", "not-a-key")])
    with pytest.raises(ValueError):
        BoundPane(session_id=17, pane_id="arbitrary-target", pane_pid=42)
    assert tmux.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pane", [
    FakePane(pane_id="%9"), FakePane(pane_pid=43), FakePane(pane_dead=1), FakePane(pane_in_mode=1), None,
], ids=["changed-id", "changed-pid", "dead", "copy-mode", "missing"])
async def test_refused_paste_cleans_its_buffer_and_stops_before_next_item(pane):
    tmux = FakeTmux(pane=pane)
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, PANE, [("text", MARKER), ("key", "Enter")])
    assert [args[0] for args, _ in tmux.calls] == ["load-buffer", "if-shell", "delete-buffer"]
    assert tmux.calls[-1] == (("delete-buffer", "-b", tmux.calls[0][0][2]), None)
    assert tmux.writes == []


@pytest.mark.asyncio
async def test_missing_pane_refuses_a_key():
    tmux = FakeTmux(pane=None)
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, PANE, [("key", "Up")])
    assert tmux.writes == []


@pytest.mark.asyncio
async def test_failed_buffer_load_stops_before_pasting():
    tmux = FakeTmux(load_exit_status=1)
    with pytest.raises(PaneInputRefused):
        await send_input(tmux, PANE, [("text", MARKER)])
    assert [args[0] for args, _ in tmux.calls] == ["load-buffer", "delete-buffer"]
    assert tmux.writes == []


@pytest.mark.asyncio
async def test_block_paste_uses_stdin_and_bracketed_mode():
    tmux = FakeTmux()
    text = f"{MARKER}; #{{pane_id}}\nsecond line "
    await paste_block(tmux, PANE, text)
    (load, data), (paste, no_stdin) = tmux.calls
    assert load[:2] == ("load-buffer", "-b") and load[3:] == ("-",)
    assert (data, no_stdin) == (text.encode(), None)
    assert tmux.writes == [f"paste-buffer -p -d -r -b {load[2]} -t %4"]
    assert all(MARKER not in arg for args, _ in tmux.calls for arg in args)
    for guard in ("#{pane_id},%4", "#{pane_pid},42", "#{pane_dead},0", "#{pane_in_mode},0", "#{bracket_paste_flag},1"):
        assert guard in paste[4]


@pytest.mark.asyncio
@pytest.mark.parametrize(("pane", "version"), [
    (FakePane(bracket_paste_flag="", version="3.4"), "3.4"), (FakePane(bracket_paste_flag="0"), "3.7c"),
    (FakePane(bracket_paste_flag="0", pane_in_mode=1), None), (FakePane(bracket_paste_flag="", pane_pid=43), None),
    (FakePane(pane_dead=1), None), (None, None),
], ids=["old-tmux", "switched-off", "copy-mode", "changed-pid", "dead", "missing"])
async def test_no_sign_of_bracketed_paste_writes_nothing_and_names_the_version(pane, version):
    tmux = FakeTmux(pane=pane)
    with pytest.raises(PaneInputRefused) as refused:
        await paste_block(tmux, PANE, MARKER + " ")
    assert [args[0] for args, _ in tmux.calls] == ["load-buffer", "if-shell", "delete-buffer"]
    assert tmux.writes == [] and MARKER not in str(refused.value)
    # Only a pane that takes input can lack just the sign. Every other refusal keeps its present meaning.
    assert isinstance(refused.value, BracketedPasteOff) is (version is not None)
    assert getattr(refused.value, "tmux_version", None) == version


@pytest.mark.parametrize(("text", "cleaned"), [
    ("one\ntwo ", "one\ntwo "), ("one\r\ntwo\n", "one\ntwo\n"), ("a\tb ", "a b "),
    ("a\x1b[201~\rrm\n", "a[201~rm\n"), ("a\x9b201~b ", "a201~b "), ("a\x00\x03\x08\x7f\x85b ", "ab "),
    ("see @file", "see @file "), ("use $name", "use $name "), ("\ud83d half ", " half "), ("Grüße 👍🏽 ", "Grüße 👍🏽 "),
])
def test_escape_and_paste_end_marker_are_removed(text, cleaned):
    assert clean_chat_text(text) == cleaned
    assert clean_chat_text(cleaned) == cleaned


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [f"{MARKER}\x1b[201~ ", f"@{MARKER}", f"{MARKER}\ud83d "])
async def test_a_block_that_was_not_cleaned_is_refused_without_its_text(text):
    tmux = FakeTmux()
    with pytest.raises(ValueError) as refused:
        await paste_block(tmux, PANE, text)
    assert tmux.calls == [] and MARKER not in repr(refused.value) and refused.value.__cause__ is None


@pytest.mark.parametrize("field", ["session_id", "pane_pid"])
@pytest.mark.parametrize("value", [0, "42", True])
def test_bound_pane_requires_positive_integer_ids(field, value):
    binding = {"session_id": 17, "pane_id": "%4", "pane_pid": 42, field: value}
    with pytest.raises(ValueError):
        BoundPane(**binding)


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


@pytest.mark.parametrize("error", [TimeoutError, asyncio.CancelledError])
@pytest.mark.asyncio
async def test_runner_kills_and_reaps_tmux_on_timeout_or_cancellation(monkeypatch, error):
    process = SimpleNamespace(
        returncode=None, communicate=AsyncMock(side_effect=error), kill=Mock(), wait=AsyncMock(),
    )
    monkeypatch.setattr(pane_tmux.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(error):
        await SupervisorTmux().run("delete-buffer", "-b", "s5-fixture")
    process.kill.assert_called_once_with()
    process.wait.assert_awaited_once_with()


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
