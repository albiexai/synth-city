"""One chat message, typed into a fake managed pane that shows the captured screens of CV-X1b (CV-R4b, #2746)."""
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
import logging
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event

from app.models.database import SupervisorSession, SupervisorWriterReservation as Reservation
from app.services.supervisor_sessions import chat_delivery, pane_hub, writer
from app.services.supervisor_sessions.chat_delivery import DeliveryProgress, DeliveryResult
from tests.supervisor_sessions.test_chat_screen import BOTH, CAPTURES, HELLO, TEXTS, in_width, screen, with_art
from tests.supervisor_sessions.test_pane_hub import layout as layout
from tests.supervisor_sessions.test_pane_tmux import FakePane, allows_write, expand
from tests.supervisor_sessions.test_writer_reservation import env as env, rows, take

pytestmark = pytest.mark.asyncio

PROMPTS = [(provider, name) for (provider, name), entry in CAPTURES.items()
           if entry["want"] == "prompt" and not entry.get("text") and "120x40" in name]
DELIVERED = DeliveryResult("delivered", "sent")
PERMISSION = "tool_permission-120x40"


class Terminal:
    """tmux with one harness. ``at`` runs something directly before a step, for example ``("read", 2)``."""

    def __init__(self, provider):
        self.provider = provider
        self.pane = FakePane(pane_id="%7", pane_pid=4242)
        self.width, self.height = "120", "40"
        self.steps, self.calls, self.at = [], [], {("reserve", 1): lambda: HELLO}
        self.after_paste, self.after_enter = "idle-one_line-header-pasted", "idle-one_line-header-after"
        self.show("idle-120x40")

    def show(self, name):
        self.screen = screen(self.provider, name)

    def at_step(self, step, show=None, **pane):
        """Directly before this step, show another screen or change the pane."""
        def change():
            self.pane = replace(self.pane, **pane)
            if show:
                self.show(show)

        self.at[step] = change

    async def step(self, name):
        self.steps.append(name)
        action = self.at.get((name, Counter(self.steps)[name]))
        result = action() if action else None
        return await result if asyncio.iscoroutine(result) else result

    async def run(self, *args, stdin=None):
        self.calls.append((args, stdin))
        if args[0] in ("load-buffer", "delete-buffer"):
            return 0, b""
        assert args[:4] == ("if-shell", "-F", "-t", "%7")
        command = shlex.split(args[5])
        if command[0] == "resize-window":
            self.width, self.height = command[4], command[6]
            self.steps.append("resize")
            return 0, b""
        name = {"paste-buffer": "paste", "send-keys": command[-1]}.get(command[0], "read" if ";" in command else "mode")
        await self.step(name)
        if not allows_write(args[4], self.pane):
            return 0, expand(shlex.split(args[6])[-1], self.pane).encode()
        if name == "read":
            assert command[6:] == ["capture-pane", "-p", "-e", "-t", "%7"]
            sized = command[4].replace("#{pane_width}", self.width).replace("#{pane_height}", self.height)
            state = expand(sized, self.pane)
            return 0, f"{state}\n{self.screen}".encode()
        if name in ("paste", "Enter"):
            self.show(self.after_paste if name == "paste" else self.after_enter)
        return 0, str(self.pane.pane_in_mode).encode()


@pytest_asyncio.fixture
async def chat(env, layout, monkeypatch, request):
    provider = getattr(request.node, "callspec", SimpleNamespace(params={})).params.get("provider", "claude-code")
    clock = SimpleNamespace(now=1000.0)
    terminal, progress = Terminal(provider), DeliveryProgress()
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, 1)
    probe = SimpleNamespace(boot_id=lambda: "boot", process_matches=lambda pid, start: (pid, start) == (4242, "1234"))
    hub = pane_hub.PaneHub(
        record, layout, session_factory=env.sessions, tmux=terminal, probe=probe, clock=lambda: clock.now)

    async def pause(seconds):
        clock.now += seconds

    async def deliver(progress=progress):
        return await hub.deliver_chat(
            provider=provider, holder_ref="chat-1", reserve=partial(terminal.step, "reserve"),
            recheck=partial(terminal.step, "recheck"), progress=progress)

    async def owner():
        """The owner's terminal in Type mode, one minute after the last keystroke."""
        taken = await take(env, "owner", at=datetime.utcnow() - timedelta(seconds=20))
        hub.last_input_at = clock.now - 60
        return taken.reservation

    monkeypatch.setattr(chat_delivery, "_pause", pause)
    yield SimpleNamespace(env=env, hub=hub, terminal=terminal, clock=clock, progress=progress, deliver=deliver, owner=owner)
    await hub.close(1001, "fixture_done")


def _delivery_asyncio(monkeypatch, **changed):
    """Change ``asyncio`` for the delivery code only."""
    monkeypatch.setattr(chat_delivery, "asyncio", SimpleNamespace(**{**vars(chat_delivery.asyncio), **changed}))


def operation_limit(monkeypatch):
    """The 8 s limit of a delivery ends only when the test asks, so a slow runner cannot end it too early.

    ``end()`` ends it now. ``block`` is a step action: it ends the limit and then waits.
    """
    assert chat_delivery.OPERATION_SECONDS == 8
    never, deadlines = 60.125, []  # the value marks the operation's own deadline

    def timeout(delay):
        deadline = asyncio.timeout(delay)
        if delay == never:
            deadlines.append(deadline)
        return deadline

    def end():
        for deadline in deadlines:
            deadline.reschedule(asyncio.get_running_loop().time())

    async def block():
        end()
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_delivery, "OPERATION_SECONDS", never)
    _delivery_asyncio(monkeypatch, timeout=timeout)
    return SimpleNamespace(end=end, block=block)


def clean_up_limit(monkeypatch, seconds, reached):
    """Shorten the clean-up limit. Its time starts only when ``reached`` is set, at the step that the test blocks."""
    assert chat_delivery.CLEAN_UP_SECONDS == 2
    started = []

    def clock():
        if not reached.is_set():
            return 0.0
        now = asyncio.get_running_loop().time()
        if not started:
            started.append(now)
        return now - started[0]

    monkeypatch.setattr(chat_delivery, "CLEAN_UP_SECONDS", seconds)
    _delivery_asyncio(monkeypatch, get_running_loop=lambda: SimpleNamespace(time=clock))


@BOTH
async def test_empty_line_gets_text_then_one_enter(chat, provider):
    assert await chat.deliver() == DELIVERED
    assert chat.terminal.steps == [
        "read", "reserve", "read", "recheck", "paste", "read", "read", "recheck", "read", "Enter", "read"]
    assert await rows(chat.env) == {"chat-1": (False, "done")}


@BOTH
async def test_no_enter_when_reading_the_last_screen_passes_the_limit(chat, monkeypatch, provider):
    """The screen comes in time, but reading it ends after the limit. A large screen takes time to read (#3673)."""
    held, reads = chat_delivery.box_holds, []
    limit = chat_delivery.ENTER_WITHIN_SECONDS.get(provider, chat_delivery.TEXT_SHOWS_SECONDS)

    def slow(*args, **kwargs):
        reads.append(args)
        if len(reads) == 3:  # the look directly before the Enter, after the two equal ones
            chat.clock.now += limit
        return held(*args, **kwargs)

    monkeypatch.setattr(chat_delivery, "box_holds", slow)
    assert await chat.deliver() == DeliveryResult("unclear", "text_left_in_line", "no_match")
    assert len(reads) == 3 and "Enter" not in chat.terminal.steps


@BOTH
async def test_large_colourful_screen_gets_text_then_one_enter(chat, provider):
    terminal = chat.terminal
    terminal.show = lambda name: setattr(terminal, "screen", with_art(screen(provider, name)))
    terminal.width, terminal.height = "200", "60"
    terminal.show("idle-120x40")
    assert len(terminal.screen) > 400_000
    assert await chat.deliver() == DELIVERED
    assert await rows(chat.env) == {"chat-1": (False, "done")}


@pytest.mark.parametrize("provider", ["codex-cli"])
@pytest.mark.parametrize("case", ["exact", "changed letter", "long folder"])
async def test_text_that_fills_the_line_exactly_or_a_long_folder_gets_one_enter(chat, provider, case):
    """Codex shows no status line for a full line, and four status lines for a long folder (#3555)."""
    changed, text = case == "changed letter", TEXTS["texts"]["rows_14"]
    shown = "fill-80x24-14-after", "fill-80x24-14-pasted"
    if case == "long folder":
        text, shown = "a second message", ("status-80x24-path230-title-idle", "status-80x24-path230-title-pasted")
        chat.terminal.show(shown[0])
    chat.terminal.at["reserve", 1] = lambda: text.replace("row 7 of", "row 7 oF") if changed else text
    chat.terminal.width, (chat.terminal.after_enter, chat.terminal.after_paste) = "80", shown
    result = await chat.deliver()
    assert chat.terminal.steps.count("Enter") == (0 if changed else 1)
    assert result == (DeliveryResult("unclear", "unknown_screen", "no_match") if changed else DELIVERED)


@pytest.mark.parametrize("provider", ["codex-cli"])
@pytest.mark.parametrize("read", [3, 4, 5], ids=["first look", "second look", "last look"])
@pytest.mark.parametrize("size", [{"height": "22"}, {"width": "81"}], ids=["height", "width"])
@pytest.mark.parametrize("back", [False, True], ids=["stays", "comes back"])
async def test_full_line_gets_no_enter_after_a_resize(chat, provider, read, size, back):
    """A smaller terminal cuts the status lines of Codex. Then a line that is not full looks full."""
    terminal = chat.terminal
    before = {key: getattr(terminal, key) for key in size}
    terminal.after_paste, terminal.at["reserve", 1] = "fill-80x24-14-pasted", lambda: TEXTS["texts"]["rows_14"]
    terminal.at["read", read] = lambda: vars(terminal).update(size)
    if back:
        terminal.at["read", read + 1] = lambda: vars(terminal).update(before)
    assert await chat.deliver() == DeliveryResult("unclear", "unknown_screen", "no_match")
    assert "Enter" not in terminal.steps and terminal.steps.count("read") >= read


@pytest.mark.parametrize(("provider", "name"), PROMPTS)
async def test_each_prompt_kind_gets_nothing(chat, provider, name):
    chat.terminal.show(name)
    result = await chat.deliver()
    assert result.outcome == "wait" and result.reason.startswith("prompt_") and result.reason != "prompt_None"
    assert chat.terminal.steps == ["read"]


@pytest.mark.parametrize(("provider", "name", "is_open"), [
    *((*prompt, None if "recap_notice" in prompt[1] else True) for prompt in PROMPTS),
    *((provider, name, is_open) for provider in ("claude-code", "codex-cli") for name, is_open in (
        ("idle-120x40", False), ("working-120x40", False), ("unsent_text-120x40", False), ("exited-120x40", None))),
    # A real prompt above text that waits in the line, and a menu without a known sentence.
    ("claude-code", "tool_permission-one_line-header-pasted", True), ("claude-code", "idle-slash-plain-after", None)])
async def test_look_for_prompt_only_reads(chat, provider, name, is_open):
    """Codex works on below its recap banner, so that one is no question to the owner (#3566)."""
    chat.terminal.show(name)
    assert await chat.hub.look_for_prompt(provider) == chat_delivery.PromptLook(is_open)
    assert chat.terminal.steps == ["read"] and await rows(chat.env) == {}


@BOTH
@pytest.mark.parametrize(("change", "reason", "detail"), [
    ({"show": "exited-120x40"}, "unknown_screen", None), ({"show": "idle-one_line-header-pasted"}, "unsent_text", None),
    ({"width": "79", "show": PERMISSION}, "narrow_terminal", "79"), ({"width": ""}, "unknown_screen", None),
    ({"pane_in_mode": 1}, "copy_mode", None), ({"pane_in_mode": ""}, "unknown_screen", None),
], ids=["exited", "unsent", "narrow-prompt", "no-width", "copy-mode", "no-mode"])
async def test_unknown_screen_gets_nothing(chat, provider, change, reason, detail):
    chat.terminal.width = change.get("width", "120")
    chat.terminal.at_step(("read", 1), **{key: value for key, value in change.items() if key != "width"})
    assert await chat.deliver() == DeliveryResult("wait", reason, detail)
    assert chat.terminal.steps == ["read"]


@BOTH
async def test_narrow_terminal_is_named(chat, provider):
    chat.terminal.width, chat.terminal.screen = "79", in_width(chat.terminal.screen, 79)
    assert await chat.deliver() == DeliveryResult("wait", "narrow_terminal", "79")
    assert chat.terminal.steps == ["read"]


@BOTH
async def test_prompt_between_the_two_reads_gets_nothing(chat, provider):
    chat.terminal.at_step(("read", 2), show=PERMISSION)
    assert await chat.deliver() == DeliveryResult("not_written", "prompt_permission")
    assert "paste" not in chat.terminal.steps and await rows(chat.env) == {"chat-1": (False, "done")}


@pytest.mark.parametrize(("sign", "version"), [("", "3.4"), ("0", "3.7c")])
@pytest.mark.parametrize(("step", "outcome"), [(("read", 1), "wait"), (("read", 2), "not_written"), (("paste", 1), "not_written")])
async def test_no_sign_of_bracketed_paste_gets_nothing(chat, sign, version, step, outcome):
    chat.terminal.at_step(step, bracket_paste_flag=sign, version=version)
    assert await chat.deliver() == DeliveryResult(outcome, "no_bracketed_paste", f"tmux {version}")
    assert "Enter" not in chat.terminal.steps and not chat.progress.paste_started
    assert chat.terminal.screen == screen("claude-code", "idle-120x40")


@BOTH
async def test_enter_only_when_the_line_holds_the_text(chat, provider):
    chat.terminal.after_paste = "idle-sixty_lines-header-pasted"  # another text
    assert await chat.deliver() == DeliveryResult("unclear", "text_left_in_line", "no_match")
    assert "Enter" not in chat.terminal.steps
    assert chat.clock.now == pytest.approx(1000 + {"claude-code": 3, "codex-cli": 0.8}[provider], abs=0.06)


async def test_text_that_shows_only_once_gets_no_enter(chat):
    chat.terminal.at_step(("read", 4), show="idle-120x40")
    assert await chat.deliver() == DeliveryResult("unclear", "no_match")
    assert "Enter" not in chat.terminal.steps


@BOTH
async def test_prompt_before_the_enter_gets_no_enter(chat, provider):
    """The prompt opens while the database answers, after the line held the text."""
    chat.terminal.at_step(("recheck", 2), show="tool_permission-one_line-header-pasted")
    result = await chat.deliver()
    assert result.outcome == "unclear" and "Enter" not in chat.terminal.steps
    assert result.reason == {"claude-code": "text_left_in_line", "codex-cli": "prompt_permission"}[provider]


@BOTH
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("step", [("paste", 1), ("read", 3), ("read", 4), ("recheck", 2), ("read", 5)])
async def test_text_that_shows_too_late_gets_no_enter(chat, provider, step, late):
    """This step takes the time. The limit starts before the paste and is checked after each look."""
    limit = {"claude-code": 3, "codex-cli": 0.8}[provider]
    chat.terminal.at[step] = lambda: setattr(chat.clock, "now", 1000 + limit + (0.01 if late else -0.06))
    assert await chat.deliver() == (DeliveryResult("unclear", "text_left_in_line", "no_match") if late else DELIVERED)
    assert ("Enter" in chat.terminal.steps) is not late


@pytest.mark.parametrize("late", [False, True])
async def test_empty_line_that_shows_too_late_is_not_delivered(chat, late):
    chat.terminal.at["read", 6] = lambda: setattr(chat.clock, "now", 1000.05 + 2 + (0.01 if late else -0.01))
    assert await chat.deliver() == (DeliveryResult("unclear", "no_proof") if late else DELIVERED)
    assert chat.terminal.steps.count("Enter") == 1


@BOTH
@pytest.mark.parametrize(("step", "result"), [
    (("read", 4), DeliveryResult("unclear", "text_left_in_line", "no_match")),
    (("read", 5), DeliveryResult("unclear", "text_left_in_line", "no_match")),
    (("read", 6), DeliveryResult("unclear", "no_proof"))])
async def test_read_that_stalls_ends_at_its_limit(chat, provider, monkeypatch, step, result):
    monkeypatch.setattr(chat_delivery, "TEXT_SHOWS_SECONDS", 0.3)
    monkeypatch.setitem(chat_delivery.ENTER_WITHIN_SECONDS, "codex-cli", 0.3)
    monkeypatch.setattr(chat_delivery, "SENT_SECONDS", 0.3)
    chat.terminal.at[step] = asyncio.Event().wait
    assert await asyncio.wait_for(chat.deliver(), 5) == result
    assert chat.terminal.steps.count("Enter") == (step == ("read", 6))


@BOTH
async def test_text_that_stays_after_enter_gets_no_second_enter(chat, provider):
    chat.terminal.after_enter = chat.terminal.after_paste
    assert await chat.deliver() == DeliveryResult("unclear", "text_left_in_line", "no_proof")
    assert chat.terminal.steps.count("Enter") == 1 and chat.clock.now >= 1002


async def test_screen_that_changes_is_read_again(chat):
    """The text goes and comes back before the Enter. After it, the old line shows for one more read."""
    chat.terminal.at_step(("read", 4), show="idle-120x40")
    chat.terminal.at_step(("read", 5), show=chat.terminal.after_paste)
    chat.terminal.after_enter = chat.terminal.after_paste
    chat.terminal.at_step(("read", 9), show="idle-one_line-header-after")
    assert await chat.deliver() == DELIVERED
    assert chat.terminal.steps[5:] == ["read"] * 4 + ["recheck", "read", "Enter", "read", "read"]


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize(("borrowed", "reason"), [(True, "writer_lost"), (False, "writer_lost"), (False, "link_removed")])
async def test_recheck_or_the_emergency_key_stops_the_delivery(chat, borrowed, reason, count):
    async def stop():
        if reason == "link_removed":
            return reason
        await take(chat.env, "emergency", kind="emergency", at=datetime.utcnow())

    if borrowed:
        await chat.owner()
    chat.terminal.at["recheck", count] = stop
    assert await chat.deliver() == (DeliveryResult("not_written", reason) if count == 1 else
                                    DeliveryResult("unclear", "text_left_in_line", reason))
    assert "Enter" not in chat.terminal.steps and ("paste" in chat.terminal.steps) is (count == 2)
    assert await rows(chat.env) == ({"chat-1": (False, "done")} if reason == "link_removed" else {
        "owner" if borrowed else "chat-1": (False, "break_glass"), "emergency": (True, None)})


@pytest.mark.parametrize("borrowed", [True, False])
@pytest.mark.parametrize("before", ["paste", "Enter"])
async def test_a_takeover_in_the_last_wait_stops_the_delivery(chat, monkeypatch, borrowed, before):
    """#3692: during the check of the process, after the database and the screen were read for the last time."""
    real, steps = pane_hub._Pane.verify_process, chat.terminal.steps

    async def verify(pane):
        await real(pane)
        now = "paste" if chat.terminal.calls and chat.terminal.calls[-1][0][0] == "load-buffer" else (
            "Enter" if steps[-2:] == ["recheck", "read"] else None)
        if now == before:
            await take(chat.env, "emergency", kind="emergency", at=datetime.utcnow())
            chat.hub.takeovers += 1

    if borrowed:
        await chat.owner()
    monkeypatch.setattr(pane_hub._Pane, "verify_process", verify)
    assert await chat.deliver() == (DeliveryResult("not_written", "writer_lost") if before == "paste" else
                                    DeliveryResult("unclear", "text_left_in_line", "writer_lost"))
    assert "Enter" not in steps and ("paste" in steps) is chat.progress.paste_started is (before == "Enter")
    assert [args[0] for args, _ in chat.terminal.calls].count("delete-buffer") == (before == "paste")
    assert await rows(chat.env) == {"owner" if borrowed else "chat-1": (False, "break_glass"), "emergency": (True, None)}


async def test_owner_keystroke_during_delivery_arrives_after_enter(chat):
    reservation, typed = await chat.owner(), []

    async def type_now():
        typed.append(asyncio.create_task(chat.hub.write(reservation, [("key", "Up")], still_typing=None)))
        while not chat.hub._lock._waiters:
            await asyncio.sleep(0)

    chat.terminal.at["read", 3] = type_now
    assert await chat.deliver() == DELIVERED
    await typed[0]
    steps = [step for step in chat.terminal.steps if step in ("paste", "Enter", "Up")]
    assert steps == ["paste", "Enter", "Up"]


async def test_type_mode_stays_on(chat):
    reservation = await chat.owner()
    assert await chat.deliver() == DELIVERED
    await chat.hub.write(reservation, [("key", "Up")], still_typing=None)
    assert chat.terminal.steps[-1] == "Up" and await rows(chat.env) == {"owner": (True, None)}


async def test_owner_row_is_not_renewed(chat):
    reservation = await chat.owner()
    assert await chat.deliver() == DELIVERED
    async with chat.env.sessions() as db:
        assert (await db.get(Reservation, reservation.id)).heartbeat_at == reservation.heartbeat_at


async def test_sixty_seconds_count_from_the_last_keystroke(chat):
    reservation = await chat.owner()
    await chat.hub.write(reservation, [("key", "Up")], still_typing=None)
    chat.clock.now += 59.9
    async with chat.env.sessions() as db:  # A heartbeat is not a keystroke.
        assert await writer.hold(db, reservation.id, holder_ref="owner", now=datetime.utcnow())
    assert await chat.deliver() == DeliveryResult("wait", "typing")
    chat.clock.now += 0.1
    assert await chat.deliver() == DELIVERED


@pytest.mark.parametrize("kind", ["emergency", "paste", "chat"])
async def test_another_writer_is_not_borrowed(chat, kind):
    await take(chat.env, "other", kind=kind, at=datetime.utcnow())
    chat.hub.last_input_at = 0
    assert await chat.deliver() == DeliveryResult("wait", kind)
    assert chat.terminal.steps == [] and await rows(chat.env) == {"other": (True, None)}


async def test_terminal_of_another_session_does_not_hold_up_a_message(chat):
    await take(chat.env, "other", at=datetime.utcnow(), session_id=2)
    chat.hub.last_input_at = chat.clock.now
    assert await chat.deliver() == DELIVERED
    assert await rows(chat.env) == {"other": (True, None), "chat-1": (False, "done")}


async def test_terminal_that_opens_first_makes_the_message_wait(chat):
    chat.terminal.at["read", 1] = chat.owner
    assert await chat.deliver() == DeliveryResult("wait", "typing")
    assert chat.terminal.steps == ["read"] and await rows(chat.env) == {"owner": (True, None)}


async def test_dead_terminal_does_not_block_chat(chat):
    await take(chat.env, "dead", at=datetime.utcnow() - timedelta(seconds=61))
    chat.hub.last_input_at = chat.clock.now
    assert await chat.deliver() == DELIVERED
    assert await rows(chat.env) == {"dead": (False, "timeout"), "chat-1": (False, "done")}


@pytest.mark.parametrize("typing", [True, False])
async def test_waiting_writes_nothing_to_the_database(chat, typing):
    await chat.owner()
    if typing:
        chat.hub.last_input_at = chat.clock.now
    chat.terminal.show(PERMISSION)
    statements, engine = [], chat.env.sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2].split()[0]))
    assert (await chat.deliver()).outcome == "wait"
    assert statements == ["SELECT"] and "reserve" not in chat.terminal.steps


async def test_message_that_is_not_due_waits(chat):
    reserved = []  # It is set before the commit, which can be interrupted.
    chat.terminal.at["reserve", 1] = lambda: reserved.append(chat.progress.reserved)
    assert await chat.deliver() == DeliveryResult("wait", "not_now")
    assert reserved == [True] and chat.progress == DeliveryProgress() and chat.terminal.steps == ["read", "reserve"]
    assert await rows(chat.env) == {"chat-1": (False, "done")}


async def test_text_is_never_an_argument(chat, caplog):
    caplog.set_level(logging.DEBUG)
    words = HELLO.split("\n")[-1].strip()
    chat.terminal.after_enter = chat.terminal.after_paste
    result = await chat.deliver()
    assert words and [words in data.decode() for _, data in chat.terminal.calls if data is not None] == [True]
    shown = [str(args) for args, _ in chat.terminal.calls] + [repr(result), repr(chat.progress), caplog.text]
    assert not any(words in part for part in shown)


@pytest.mark.parametrize(("starts", "step", "outcome", "reason"), [
    ("copy mode", ("read", 1), "wait", "copy_mode"), ("copy mode", ("paste", 1), "unclear", "copy_mode"),
    ("copy mode", ("read", 3), "unclear", "text_left_in_line"), ("copy mode", ("Enter", 1), "unclear", "text_left_in_line"),
    ("copy mode", ("read", 6), "unclear", "copy_mode"), ("silence", ("read", 1), "wait", "tmux_unanswered"),
    ("silence", ("read", 3), "unclear", "tmux_unanswered"), ("silence", ("paste", 1), "unclear", "input_refused"),
    ("silence", ("Enter", 1), "unclear", "text_left_in_line")])
async def test_refusal_before_paste_keeps_the_hub_open(chat, starts, step, outcome, reason):
    """The same later on. Only a lost pane closes the hub, as the next test shows."""
    async def no_answer():
        raise TimeoutError

    await chat.owner()
    chat.terminal.at_step(step, pane_in_mode=1)
    if starts == "silence":
        chat.terminal.at[step] = no_answer
    result = await chat.deliver()
    assert (result.outcome, result.reason) == (outcome, reason)
    assert chat.terminal.steps.count("Enter") == (step in (("Enter", 1), ("read", 6)))
    assert not chat.hub._closed and await rows(chat.env) == {"owner": (True, None)}


async def test_new_viewer_without_an_answer_from_tmux_closes_the_hub(chat):
    """Only a delivery takes silence for a passing fault. All other callers treat it as a lost pane, as before."""
    async def no_answer():
        raise TimeoutError

    await chat.owner()
    chat.terminal.at["read", 1] = no_answer
    with pytest.raises(pane_hub.PaneGone):
        await chat.hub.subscribe("viewer")
    assert chat.hub._closed and await rows(chat.env) == {"owner": (False, "session_ended")}


@pytest.mark.parametrize(("step", "outcome"), [
    (("read", 1), "wait"), (("read", 2), "not_written"), (("paste", 1), "unclear"), (("Enter", 1), "unclear")])
async def test_lost_pane_closes_the_hub(chat, step, outcome):
    await chat.owner()
    chat.terminal.at_step(step, pane_dead=1)
    assert await chat.deliver() == DeliveryResult(outcome, "pane_gone")
    assert chat.hub._closed and await rows(chat.env) == {"owner": (False, "session_ended")}
    chat.terminal.steps.clear()
    assert await chat.deliver(DeliveryProgress()) == DeliveryResult("wait", "pane_gone")
    assert chat.terminal.steps == []


@pytest.mark.parametrize(("step", "outcome"), [(("read", 1), "wait"), (("read", 2), "not_written"), (("paste", 1), "unclear")])
async def test_the_operation_ends_after_its_time(chat, monkeypatch, step, outcome):
    chat.terminal.at[step] = operation_limit(monkeypatch).block
    monkeypatch.setattr(chat_delivery, "CLEAN_UP_SECONDS", 30)  # a slow runner still releases the reservation
    assert await asyncio.wait_for(chat.deliver(), 30) == DeliveryResult(outcome, "timeout")
    assert not chat.hub._closed and not chat.hub._lock.locked()
    assert not any(live for live, _ in (await rows(chat.env)).values())


async def test_the_size_changes_after_a_delivery_and_the_next_one_waits(chat, monkeypatch):
    """#3563: a new size in the middle of a delivery could make it unclear."""
    reservation = await chat.owner()
    monkeypatch.setattr(pane_hub._Pane, "numbers", AsyncMock(return_value=[120, 40]))
    monkeypatch.setattr(chat.hub, "_refresh", AsyncMock())
    asked = []

    def ask():
        asked.append(asyncio.create_task(chat.hub.resize(
            reservation, 200, 50, end_old_viewers=True, authorize=AsyncMock(return_value=True), still_typing=lambda: True)))

    chat.terminal.at["paste", 1] = ask
    assert await chat.deliver() == DELIVERED
    assert await asked[0]
    assert chat.terminal.steps[-1] == "resize" and chat.terminal.steps.count("resize") == 1  # after the last look
    # The harness draws again. This does not depend on somebody who still types.
    chat.terminal.steps.clear()
    assert await chat.deliver(DeliveryProgress()) == DeliveryResult("wait", "not_now") and chat.terminal.steps == []
    chat.clock.now += pane_hub.REDRAW_SECONDS
    assert await chat.deliver(DeliveryProgress()) == DeliveryResult("wait", "typing")
    chat.clock.now += 59
    chat.terminal.show("idle-200x50")
    assert await chat.deliver(DeliveryProgress()) == DELIVERED
