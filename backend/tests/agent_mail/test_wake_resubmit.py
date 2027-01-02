"""#2725: one Enter for a wake whose text stayed in the input line. tmux and the process table are fakes."""
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubOwnerObservationPause, GithubWorkItem, MailAgentSession, MailMessage,
    MailReceipt, MailTeamMember, MailWakeAttempt, TeamGithubScope,
)
from app.services import agent_mail_service as agent_mail_module
from app.services import unsent_prompt_service as unsent
from app.services.agent_mail_service import INBOX_CHECK_PROMPT, MailWakeError, agent_mail_service
from app.utils import peer_process

pytestmark = [pytest.mark.invariant, pytest.mark.asyncio]

FOLLOW_UP = unsent.follow_up_wake


class Pane:
    """A Claude Code pane. It swallows the wake's Enter unless `swallow` is off."""

    def __init__(self, monkeypatch):
        self.typed, self.swallow, self.busy, self.sign = "", True, False, "❯"
        self.identity, self.start = "%8|41000", "27"
        self.enters = self.typings = self.lookups = self.captures = self.looks_only = 0
        self.on_lookup = self.on_enter = self.on_capture = self.on_typing = None
        self.elapsed = 0  # seconds on the fake monotonic clock of the wake and its follow-up
        self.generations_at_typing = []
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(peer_process, "pane_is_alive",
                            lambda pid, start: None if self.start is None else start == self.start)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def run(self, args, **options):
        shown = ""
        if args[1] == "display-message":
            self.lookups += 1
            if self.on_lookup:
                self.on_lookup(self.lookups)
            shown = self.identity + "\n"
        elif args[1] == "capture-pane":
            self.captures += 1
            if self.on_capture:
                self.on_capture(self.captures)
            rule = "─" * 40
            shown = f"{'* Working (esc to interrupt)' if self.busy else ''}\n{rule}\n{self.sign} {self.typed}\n{rule}\n"
        elif "-l" in args:
            self.generations_at_typing.append(agent_mail_service.wake_generation("%8"))
            self.typed += args[-1]
            self.typings += 1
            if self.on_typing:
                self.on_typing()
        elif args[-1] == "Enter":
            self.enters += 1
            if not self.swallow:
                self.typed = ""
            if self.on_enter:
                self.on_enter()
        return SimpleNamespace(returncode=0, stdout=shown)


@pytest_asyncio.fixture
async def world(db, monkeypatch):
    preset = AgentTeamPreset(name="Team")
    db.add(preset)
    await db.flush()
    where = {"repo_id": "r", "repo_path": "/tmp/r", "repo_name": "r"}
    slot = AgentTeamSlot(preset_id=preset.id, display_name="b2", provider="claude-code", **where)
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key="slot:b2", display_name="b2", participant_kind="team_slot",
                            team_preset_id=preset.id, team_slot_id=slot.id, **where)
    db.add(member)
    await db.flush()
    shared = {"member_id": member.id, "provider": "claude-code", "pid": 41000, "team_preset_id": preset.id,
              "team_slot_id": slot.id}
    observed = MailAgentSession(source="observed", session_key="tmux:%8", pane_id="%8", tmux_target="t:0.0",
                                mailbox_status="observed", **shared)
    mcp = MailAgentSession(source="mcp", session_key="mcp:b2", wake_enabled=True, capability_token_hash="synthetic",
                           bound_pane_pid=41000, bound_pane_proc_start="27", **shared)
    message = MailMessage(body_markdown="Approval decision.")
    db.add_all([observed, mcp, message])
    await db.flush()
    receipt = MailReceipt(message_id=message.id, member_id=member.id)
    db.add(receipt)
    await db.commit()
    scheduled = []

    async def record(wake, *, session_factory, sleep=asyncio.sleep, press=True):
        scheduled.append((wake, session_factory))
        pane.looks_only += not press

    monkeypatch.setattr(unsent, "follow_up_wake", record)
    pane = Pane(monkeypatch)
    monkeypatch.setattr(agent_mail_module, "time",
                        SimpleNamespace(monotonic=lambda: pane.elapsed, sleep=lambda seconds: None))
    return SimpleNamespace(db=db, preset=preset, slot=slot, member=member, mcp=mcp, observed=observed, receipt=receipt,
                           pane=pane, scheduled=scheduled)


async def wake(world, **options):
    await agent_mail_service._wake_member(world.db, world.member.id, datetime.utcnow(), **options)
    await asyncio.sleep(0)  # the recording task runs


async def follow_up(world, press=True):
    """Run the real follow-up for the one scheduled wake, without waiting."""
    [(sent, session_factory)] = world.scheduled
    slept, before_last_look, world.pane.captures = [], 0, 0

    async def sleep(seconds):
        nonlocal before_last_look
        before_last_look = world.pane.captures
        slept.append(seconds)
        world.pane.elapsed += seconds

    pressed = await FOLLOW_UP(sent, session_factory=session_factory, sleep=sleep, clock=lambda: world.pane.elapsed,
                             press=press)
    world.pane.captures = before_last_look  # count the reads of the second Enter, not the last look
    return pressed, slept[:-1]  # the last wait is for the last look, which sends nothing


async def test_text_left_in_box_gets_one_enter(world):
    world.pane.on_typing = lambda: setattr(world.pane, "elapsed", 3)  # the wake's Enter comes 3 seconds in
    await wake(world)

    pressed, slept = await follow_up(world)

    assert pressed is True and slept == [2]  # timed from that Enter
    assert (world.pane.enters, world.pane.typings) == (2, 1)  # the wake's Enter and one more; nothing typed again


async def test_sent_wake_gets_no_extra_enter(world):
    world.pane.swallow = False
    await wake(world)

    pressed, _ = await follow_up(world)

    assert pressed is False and world.pane.enters == 1


@pytest.mark.parametrize("left", ["a note of my own", INBOX_CHECK_PROMPT + " and more", INBOX_CHECK_PROMPT[:20]])
async def test_other_text_gets_no_enter(world, left):
    await wake(world)
    world.pane.typed = left

    pressed, _ = await follow_up(world)

    assert pressed is False and world.pane.enters == 1


async def test_custom_prompt_is_compared(world):
    await wake(world, nudge_prompt="Collect the dispatch brief.")

    pressed, _ = await follow_up(world)

    assert pressed is True and world.pane.enters == 2


@pytest.mark.parametrize("change", ["another process in the pane", "restarted and bound again", "member moved"])
async def test_replaced_pane_gets_no_enter(world, change):
    await wake(world)
    if change == "another process in the pane":
        world.pane.identity = "%8|999"
    elif change == "restarted and bound again":
        world.pane.start = world.mcp.bound_pane_proc_start = "99"
    else:
        world.observed.pane_id = "%9"  # the old pane still shows the text
    await world.db.commit()

    pressed, slept = await follow_up(world)

    assert pressed is False and world.pane.enters == 1
    if change != "another process in the pane":
        assert slept == [2]  # refused by the fresh read, before the pane is looked at


@pytest.mark.parametrize("missing", ["process start", "send time"])
async def test_no_start_time_no_follow_up(world, monkeypatch, missing):
    if missing == "process start":
        world.pane.on_enter = lambda: setattr(world.pane, "start", None)  # the process can no longer be observed
    else:
        monkeypatch.setattr(agent_mail_service, "_send_tmux_inbox_check", lambda session, prompt: {"target": "t:0.0"})

    await wake(world)

    assert world.scheduled == []


@pytest.mark.parametrize("command_seconds,waits", [(0, [2, 3, 9]), (3, [0, 2, 9])], ids=["quick-send", "3s-send"])
async def test_stops_after_three_checks(world, command_seconds, waits):
    world.pane.on_enter = lambda: setattr(world.pane, "elapsed", command_seconds)  # the wake's Enter command
    await wake(world)
    world.pane.busy = True

    pressed, slept = await follow_up(world)

    assert pressed is False and slept == waits  # 2, 5 and 14 seconds after the wake's Enter command began
    assert (world.pane.captures, world.pane.enters) == (3, 1)


async def test_a_slow_check_does_not_move_the_later_ones(world):
    await wake(world)
    world.pane.busy = True
    world.pane.on_capture = lambda count: setattr(world.pane, "elapsed", world.pane.elapsed + 4)

    _, slept = await follow_up(world)

    assert slept == [2, 0, 4]  # the checks start at 2, 6 (due at 5, the first ended at 6) and 14 seconds


@pytest.mark.parametrize("capture_seconds,presses", [(0.49, True), (0.5, False), (0.51, False)],
                         ids=["ends-before-15", "ends-at-15", "ends-after-15"])
async def test_no_enter_at_or_after_15_seconds(world, capture_seconds, presses):
    await wake(world)
    world.pane.busy = True

    def capture(count):
        if count >= 3:  # the two captures of the third check, which starts at 14 seconds
            world.pane.busy = False
            world.pane.elapsed += capture_seconds

    world.pane.on_capture = capture

    pressed, _ = await follow_up(world)

    assert pressed is presses and world.pane.enters == (2 if presses else 1)


@pytest.mark.parametrize("times_out", ["the Enter", "the first capture"])
async def test_a_timeout_never_leads_to_a_second_enter(world, times_out):
    def timeout(count=1):
        if count == 1:
            raise subprocess.TimeoutExpired("tmux", 5)

    await wake(world)
    if times_out == "the Enter":
        world.pane.on_enter = timeout  # tmux got the Enter and the call still failed
    else:
        world.pane.on_capture = timeout  # nothing was sent, so the next check still may

    pressed, slept = await follow_up(world)

    [attempt] = (await world.db.scalars(select(MailWakeAttempt).execution_options(populate_existing=True))).all()
    assert world.pane.enters == 2  # the wake's and one more, never a third
    if times_out == "the Enter":
        assert pressed is False and slept == [2] and attempt.resubmitted_at is None
    else:
        assert pressed is True and slept == [2, 3] and attempt.resubmitted_at is not None


@pytest.mark.parametrize("second", ["ordinary", "guarded"])
async def test_a_second_real_wake_stops_the_first_follow_up(world, second):
    async def allow():
        return True

    await wake(world)
    guard = {"expected_session_id": world.mcp.id, "delivery_guard": allow} if second == "guarded" else {}
    before = agent_mail_service.wake_generation("%8")
    world.pane.typed = ""  # the first text was submitted, so the second wake types again
    await wake(world, **guard)
    del world.scheduled[1:]  # the first wake's follow-up is the one under test
    world.pane.typed = INBOX_CHECK_PROMPT  # the box shows exactly the first wake's text

    pressed, _ = await follow_up(world)

    assert world.pane.generations_at_typing[-1] > before  # raised before the second wake typed its text
    assert pressed is False and world.pane.enters == 2  # one for each wake and no more


def _hold(tmp_path, monkeypatch):
    marker = tmp_path / "HOLD.json"
    monkeypatch.setattr(settings, "github_coordination_hold_paths", [str(marker)])
    return marker


@pytest.mark.parametrize("stop", ["newer wake", "HOLD"])
async def test_newer_wake_stops_a_helper_that_is_already_in_its_thread(world, tmp_path, monkeypatch, stop):
    marker = _hold(tmp_path, monkeypatch)
    await wake(world)
    last = world.pane.lookups + 3  # the helper's last tmux call before its Enter

    def barrier(lookup):
        if lookup == last:
            if stop == "HOLD":
                marker.write_text("{}")
            else:
                agent_mail_service._next_wake_generation("%8")

    world.pane.on_lookup = barrier

    pressed, _ = await follow_up(world)

    assert world.pane.lookups >= last and pressed is False and world.pane.enters == 1


@pytest.mark.parametrize("change", ["HOLD", "team paused", "observation pause", "wake switched off", "mail read"])
async def test_refused_async_check_gets_no_enter(world, tmp_path, monkeypatch, change):
    marker = _hold(tmp_path, monkeypatch)
    world.preset.autonomy_enabled = True
    await world.db.commit()
    await wake(world)
    if change == "HOLD":
        marker.write_text("{}")
    elif change == "team paused":
        world.preset.autonomy_enabled = False
    elif change == "wake switched off":
        world.mcp.wake_enabled = False
    elif change == "mail read":
        world.receipt.read_at = world.receipt.acked_at = datetime.utcnow()
    else:
        scope = TeamGithubScope(preset_id=world.preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
        world.db.add(scope)
        await world.db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="t", issue_url="u",
                              github_updated_at=datetime.utcnow(), owner_slot_id=world.slot.id)
        world.db.add(item)
        await world.db.flush()
        world.db.add(GithubOwnerObservationPause(work_item_id=item.id, wait_key="k", authority_sha256="a",
                                                 status="paused", deadline=datetime.utcnow()))
    await world.db.commit()

    pressed, _ = await follow_up(world)

    assert pressed is False and (world.pane.captures, world.pane.enters) == (0, 1)


@pytest.mark.parametrize("lands", [True, False], ids=["the second Enter lands", "the text stays"])
async def test_resubmit_is_recorded(world, lands):
    await wake(world)
    world.pane.swallow = not lands

    await follow_up(world)

    [attempt] = (await world.db.scalars(select(MailWakeAttempt).execution_options(populate_existing=True))).all()
    assert attempt.resubmitted_at is not None
    assert (attempt.result, attempt.failure_code) == (
        ("delivered", None) if lands else ("unsent", "wake_text_unsent"))


@pytest.mark.parametrize("guard", ["transport", "delivery", "expected session"])
async def test_guarded_wake_gets_the_last_look_and_no_second_enter(world, guard):
    async def allow():
        return True

    options = {"transport": {"transport_guard": lambda: True}, "delivery": {"delivery_guard": allow},
               "expected session": {"expected_session_id": world.mcp.id, "delivery_guard": allow}}[guard]

    await wake(world, **options)
    assert world.pane.looks_only == 1
    pressed, _ = await follow_up(world, press=False)

    [attempt] = (await world.db.scalars(select(MailWakeAttempt).execution_options(populate_existing=True))).all()
    assert pressed is False and world.pane.enters == 1 and attempt.result == "unsent"


async def attempt_of(world):
    rows = select(MailWakeAttempt).order_by(MailWakeAttempt.id.desc())
    return (await world.db.scalars(rows.execution_options(populate_existing=True))).first()


async def options_for(world, path):
    async def allow():
        return True

    return {"expected_session_id": world.mcp.id, "delivery_guard": allow} if path == "guarded" else {}


@pytest.mark.parametrize("path", ["ordinary", "guarded"])
async def test_the_enter_waits_until_the_typed_text_is_in_the_box(world, path):
    seen = []

    def capture(count):
        if count == 6:  # the box was empty before, then showed nothing for four reads
            world.pane.typed, world.pane.swallow = world.pane.hidden, False

    def typing():
        world.pane.hidden, world.pane.typed = world.pane.typed, ""

    world.pane.on_capture, world.pane.on_typing = capture, typing
    world.pane.on_enter = lambda: seen.append(world.pane.captures)

    await wake(world, **await options_for(world, path))

    assert seen == [7] and (await attempt_of(world)).result == "delivered"


@pytest.mark.parametrize("shown", ["", INBOX_CHECK_PROMPT[:40], "my note " + INBOX_CHECK_PROMPT],
                         ids=["never visible", "only a part", "a person types too"])
@pytest.mark.parametrize("path", ["ordinary", "guarded"])
async def test_the_limit_never_presses_enter_on_other_box_text(world, path, shown):
    world.pane.on_typing = lambda: setattr(world.pane, "typed", shown)

    with pytest.raises(MailWakeError, match="wake_transport_uncertain"):
        await wake(world, **await options_for(world, path))

    attempt = await attempt_of(world)
    assert (world.pane.typings, world.pane.enters) == (1, 0)
    assert (attempt.result, attempt.failure_code) == ("unsent", "wake_text_unsent")


@pytest.mark.parametrize("path", ["ordinary", "guarded"])
@pytest.mark.parametrize("sign,left", [("❯", "a note of my own"), ("!", "rm -r build"), ("!", "")],
                         ids=["text", "a shell command", "an empty shell line"])
async def test_a_persons_text_gets_no_typing_and_no_enter(world, path, sign, left):
    world.pane.sign, world.pane.typed = sign, left

    with pytest.raises(MailWakeError, match="wake_input_not_clear"):
        await wake(world, **await options_for(world, path))

    attempt = await attempt_of(world)
    assert (world.pane.typings, world.pane.enters, world.pane.typed) == (0, 0, left)
    assert (attempt.result, attempt.failure_code) == ("deferred", "wake_input_not_clear")


@pytest.mark.parametrize("left", [INBOX_CHECK_PROMPT, f"{INBOX_CHECK_PROMPT}\n{INBOX_CHECK_PROMPT}\n"],
                         ids=["one", "two"])
async def test_a_wake_on_our_waiting_text_types_nothing_and_presses_once(world, left):
    """Also after a restart: the standard inbox text needs no memory."""
    unsent._typed.clear()
    world.pane.typed = left

    await wake(world)

    assert (world.pane.typings, world.pane.enters) == (0, 1)
    assert (await attempt_of(world)).result == "delivered"


@pytest.mark.parametrize("restarted", [False, True])
async def test_another_wake_text_is_ours_only_while_it_is_remembered(world, monkeypatch, restarted):
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda pid: (1, "27"))
    unsent._typed.clear()
    await wake(world, nudge_prompt="Collect the dispatch brief.")  # the Enter does not land
    if restarted:
        unsent._typed.clear()
        with pytest.raises(MailWakeError, match="wake_input_not_clear"):
            await wake(world)
    else:
        await wake(world)

    assert (world.pane.typings, world.pane.enters) == (1, 1 if restarted else 2)


@pytest.mark.parametrize("screen", ["not recognised", "capture fails"])
async def test_an_unreadable_screen_gets_one_enter_after_the_fixed_wait(world, monkeypatch, caplog, screen):
    waits = []
    monkeypatch.setattr(agent_mail_module.time, "sleep", waits.append)
    run = world.pane.run

    def unreadable(args, **options):
        if args[1] != "capture-pane":
            return run(args, **options)
        if screen == "capture fails":
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(returncode=0, stdout="a screen of a later version\n")

    monkeypatch.setattr(subprocess, "run", unreadable)

    await wake(world)

    assert waits == [1.0] and (world.pane.typings, world.pane.enters) == (1, 1)
    assert "not recognised" in caplog.text and "a screen of a later version" not in caplog.text


@pytest.mark.parametrize("path", ["ordinary", "guarded"])
async def test_a_change_during_the_last_read_stops_the_enter(world, path):
    allowed = [True]

    async def guard():
        return allowed[0]

    def capture(count):
        if count == 3:  # the last read before the Enter
            if path == "guarded":
                allowed[0] = False
            else:
                world.pane.identity = "%8|99999"

    world.pane.on_capture = capture
    options = {"expected_session_id": world.mcp.id, "delivery_guard": guard} if path == "guarded" else {}
    with pytest.raises(MailWakeError):
        await wake(world, **options)

    assert (world.pane.typings, world.pane.enters) == (1, 0)


@pytest.mark.parametrize("failure", ["refused before the typing", "the write fails"])
async def test_text_that_was_not_written_is_not_ours(world, monkeypatch, failure):
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda pid: (1, "27"))
    unsent._typed.clear()
    note, run, answers, options = "Collect the dispatch brief.", world.pane.run, [True], {}

    async def guard():
        return bool(answers and answers.pop())

    def fail(args, **kwargs):
        if "-l" in args:
            raise subprocess.CalledProcessError(1, args)
        return run(args, **kwargs)

    if failure == "the write fails":
        monkeypatch.setattr(subprocess, "run", fail)
    else:
        options = {"expected_session_id": world.mcp.id, "delivery_guard": guard}
    with pytest.raises(MailWakeError):
        await wake(world, nudge_prompt=note, **options)

    monkeypatch.setattr(subprocess, "run", run)
    world.pane.typed = note  # the same words, typed by a person
    with pytest.raises(MailWakeError, match="wake_input_not_clear"):
        await wake(world, nudge_prompt=note)
    assert (world.pane.typings, world.pane.enters) == (0, 0)


@pytest.mark.parametrize("after,enters", [("unreadable", 1), ("a person's note", 0)])
@pytest.mark.parametrize("path", ["ordinary", "guarded"])
async def test_a_lost_last_read_waits_the_full_time_from_the_typing(world, monkeypatch, path, after, enters):
    waits, run = [], world.pane.run
    monkeypatch.setattr(agent_mail_module.time, "sleep", waits.append)

    def lost(args, **options):
        shown = run(args, **options)
        count = world.pane.captures
        if args[1] == "capture-pane" and (count == 3 or (count > 3 and after == "unreadable")):
            return SimpleNamespace(returncode=0, stdout="a screen of a later version\n")
        return shown

    def note(count):
        if count == 4 and after != "unreadable":
            world.pane.typed = after

    world.pane.on_capture = note
    monkeypatch.setattr(subprocess, "run", lost)
    with contextlib.suppress(MailWakeError):
        await wake(world, **await options_for(world, path))

    assert world.pane.enters == enters and sum(waits) >= 1.0


async def test_a_working_member_is_woken(world):
    world.pane.busy = True

    await wake(world)

    assert (world.pane.typings, world.pane.enters) == (1, 1)


# A small program that does what Codex does: it shows typed text a little late, and an Enter soon after
# text is a new line, not a send.
_HASTY = """
import os, select, sys, textwrap, time, tty
text, typed_at, drawn = "", 0.0, True
def draw():
    rows = [row for line in text.split("\\n") for row in textwrap.wrap(line, 100) or [""]]
    box = "\\r\\n  ".join(rows) if text else "\\x1b[2mAsk Codex to do anything\\x1b[0m"
    rule = chr(0x2500) * 110
    screen = f"\\x1b[H\\x1b[2J{rule}\\r\\n{chr(0x203a)} {box}\\r\\n{rule}\\r\\n  synthetic {chr(0xb7)} ~/work"
    os.write(1, screen.encode())
tty.setraw(0)
draw()
open(sys.argv[1], "w").close()
while True:
    if select.select([0], [], [], 0.02)[0]:
        data = os.read(0, 65536)
        if data != b"\\r":
            text, typed_at, drawn = text + data.decode(), time.monotonic(), False
        elif time.monotonic() - typed_at < 0.5:
            text += "\\n"
            draw()
        else:
            with open(sys.argv[1], "a") as log:
                log.write(repr(text) + "\\n")
            text = ""
            draw()
    if not drawn and time.monotonic() - typed_at >= 0.4:
        drawn = True
        draw()
"""


async def test_a_real_tmux_pane_gets_the_wake_submitted_once(private_tmux, monkeypatch, tmp_path):
    command, environment = private_tmux
    prefix, env = command("hasty"), environment({"PATH": os.defpath, "TERM": "xterm", "LANG": "C.UTF-8"})
    real, log = subprocess.run, tmp_path / "sent"

    def private(args, **options):
        if args[0] == "tmux":
            args, options = [*prefix, *args[1:]], {**options, "env": env}
        return real(args, **options)

    monkeypatch.setattr(subprocess, "run", private)

    def waited(ready):
        deadline = time.monotonic() + 5
        while not ready() and time.monotonic() < deadline:
            time.sleep(0.02)
        return ready()

    try:
        shown = private(["tmux", "new-session", "-d", "-x", "120", "-y", "40", "-P", "-F", "#{pane_id} #{pane_pid}",
                         sys.executable, "-c", _HASTY, str(log)], capture_output=True, text=True, check=True)
        pane, pid = shown.stdout.split()
        assert waited(log.exists)
        session = SimpleNamespace(provider="codex-cli", pane_id=pane, pid=int(pid), tmux_target=pane)

        await asyncio.to_thread(agent_mail_service._send_tmux_inbox_check, session, INBOX_CHECK_PROMPT)

        assert waited(lambda: log.read_text() != "")
        assert log.read_text() == repr(INBOX_CHECK_PROMPT) + "\n"  # one send, with no added line
    finally:
        private(["tmux", "kill-server"], capture_output=True, text=True, check=False)
