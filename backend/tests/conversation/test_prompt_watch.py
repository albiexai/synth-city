"""The notice for a delivered message without an answer, while the Supervisor waits at a prompt (#3566).

The hub is the real one. Its terminal is a fake pane that shows the captured screens of CV-X1b.
"""
import asyncio
from datetime import datetime, timedelta
import logging
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.database import (
    AgentTeamPreset, ConversationLink, ConversationMessage, ConversationPart, SupervisorSession,
    SupervisorWriterReservation,
)
from app.services.conversation import prompt_watch, signals, worker
from app.services.conversation.outbound import enqueue
from app.services.supervisor_sessions import pane_hub
from app.services.supervisor_sessions.chat_screen import read_chat_screen
from tests.conversation.test_worker import Barrier, desk as desk, running
from tests.supervisor_sessions.test_chat_delivery import PERMISSION, layout as layout
from tests.supervisor_sessions.test_chat_screen import above_line
from tests.supervisor_sessions.test_pane_tmux import FakePane

pytestmark = pytest.mark.asyncio

NOTICE = "Synth City: Your Supervisor asks for a permission in its terminal. Open it to answer."
IDLE = "idle-120x40"
LIST = ["  1. Yes, merge now", "  2. No"]
HINT = "  \x1b[38;5;248mSend or clear your message to answer · ctrl+s to stash\x1b[39m"


class Owner:
    """The desk after one delivered message. ``watch`` is what a controller starts."""

    def __init__(self, desk):
        self.desk, self.terminal, self.seconds = desk, desk.terminal, 0.0
        self.restart()

    def restart(self):
        """A new controller: nothing of the old one's memory is left."""
        pane_hub._hubs.clear()
        self.watch = prompt_watch.PromptWatch(
            self.desk.sessions, hub=self.desk.hub, clock=lambda: self.desk.now, time=lambda: self.seconds)

    def pass_time(self, seconds):
        self.seconds += seconds
        self.desk.now += timedelta(seconds=seconds)

    async def looks(self, seconds, show=None):
        """One look each 3 seconds, or each 10 in a long time, and none at the end."""
        if show:
            self.terminal.show(show)
        step = 3 if seconds <= 60 else 10
        for _ in range(0, seconds, step):
            await self.watch.look()
            self.pass_time(step)

    async def notices(self) -> list[int]:
        """The messages that got the notice, in order."""
        table = ConversationMessage
        async with self.desk.sessions() as db:
            return list(await db.scalars(select(table.in_reply_to_id).where(
                table.kind == "notice", table.body == NOTICE).order_by(table.id)))

    async def reply(self, kind="final", number=1):
        async with self.desk.sessions.begin() as db:
            message = await db.get_one(ConversationMessage, number)
            await enqueue(db, await db.get_one(ConversationLink, message.link_id), kind=kind, body="Done.",
                          in_reply_to=message, now=self.desk.now)

    async def end(self, what):
        desk, now = self.desk, self.desk.now
        if what == "answered":
            await self.reply()
        elif what == "link removed":
            await desk.change(ConversationLink, removed_at=now)
        elif what == "session stops":
            await desk.change(SupervisorSession, state="stopping")
        elif what == "other session":
            await desk.change(SupervisorSession, state="stopped", ended_at=now)
            async with desk.sessions.begin() as db:
                db.add(running(2))
        elif what == "no team":
            await desk.change(AgentTeamPreset, supervisor_actor_id=None)

    async def deliver(self, **values):
        self.terminal.show(IDLE)
        number = await self.desk.receive(sent=self.desk.now, **values)
        await self.desk.tick()
        assert (await self.desk.end(number))[0] == "delivered"
        return number


@pytest_asyncio.fixture
async def owner(desk):  # noqa: F811
    owner = Owner(desk)
    await owner.deliver()
    return owner


@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
@pytest.mark.parametrize("prompt", ["tool_permission", "edit_permission", "plan_approval", "question"])
async def test_one_notice_after_thirty_seconds(owner, provider, prompt):
    """It is the fixed text, on the message's own chat, and it goes out as every notice does."""
    owner.terminal.provider = provider  # after the delivery: the captured text of the desk is the one of Claude Code
    await owner.desk.change(SupervisorSession, provider=provider)
    await owner.looks(30, show=f"{prompt}-120x40")
    assert await owner.notices() == []
    await owner.looks(700)
    assert await owner.notices() == [1]
    async with owner.desk.sessions() as db:
        notice = await db.scalar(select(ConversationMessage).where(ConversationMessage.kind == "notice"))
        assert (notice.body, notice.link_id, notice.speaker, notice.state) == (NOTICE, 1, "factory", "queued")
        assert await db.scalar(select(func.count()).where(ConversationPart.message_id == notice.id)) == 1


@pytest.mark.parametrize(("provider", "sentence"), [
    ("claude-code", "● Do you want to proceed?"), ("codex-cli", "• Would you like to run the following command?")])
@pytest.mark.parametrize("name", [IDLE, "working-120x40", "unsent_text-120x40"])
@pytest.mark.parametrize("text", [
    ["{}Merge now?", *LIST], ["{sentence}", *LIST], ["{sentence} Send or clear your message to answer"],
    ["{}Send or clear your message to answer", "{sentence}", *LIST], ["{sentence}", *LIST, "", HINT]],
                         ids=["list", "sentence", "hint in a line", "hint before", "copied hint"])
async def test_own_text_of_the_supervisor_is_no_prompt(owner, provider, sentence, name, text):
    """The delivery takes these texts for a prompt, which only makes it wait."""
    owner.terminal.provider = provider
    await owner.desk.change(SupervisorSession, provider=provider)
    owner.terminal.screen = above_line(
        provider, name, [line.format(sentence[:2], sentence=sentence) for line in [*text, ""]])
    assert read_chat_screen(provider, owner.terminal.screen).kind == "prompt"
    await owner.looks(40)
    assert await owner.notices() == []


@pytest.mark.parametrize("kind", ["progress", "final", "confirmation_request"])
async def test_no_notice_when_the_message_has_an_answer(owner, kind):
    await owner.looks(30, show=PERMISSION)
    await owner.reply(kind)
    owner.terminal.calls.clear()
    await owner.looks(60)
    assert await owner.notices() == [] and owner.terminal.calls == []  # and nobody looks at the terminal


async def test_prompt_that_is_answered_in_time_gives_no_notice(owner):
    for _ in range(3):
        await owner.looks(27, show=PERMISSION)
        await owner.looks(3, show=IDLE)
    assert await owner.notices() == []


async def test_answer_after_the_notice_and_two_questions_in_a_row(owner):
    """The second question comes in the 10 minutes and is told after them. A third one inside the next 10 is not."""
    await owner.looks(33, show=PERMISSION)
    assert await owner.notices() == [1]
    await owner.looks(3, show=IDLE)
    await owner.looks(560, show=PERMISSION)
    assert await owner.notices() == [1]
    await owner.looks(60)
    assert await owner.notices() == [1, 1]
    await owner.looks(3, show=IDLE)
    await owner.looks(300, show=PERMISSION)
    assert await owner.notices() == [1, 1]


async def test_a_later_message_gets_its_own_notice(owner):
    """Its delivery proves that the first question is over, also when no look saw that."""
    await owner.looks(33, show=PERMISSION)
    second = await owner.deliver(chat=2)
    await owner.looks(33, show=PERMISSION)
    assert await owner.notices() == [1, second]
    await owner.reply(number=second)  # The first message is the newest one again, and the question is still the same.
    await owner.looks(900)
    owner.restart()
    await owner.looks(900)
    assert await owner.notices() == [1, second]


@pytest.mark.parametrize("kind", ["terminal", "paste", "emergency"])
async def test_no_notice_while_somebody_types(owner, kind):
    """The last key is 59 seconds old, then 60. The terminal stays open."""
    async with owner.desk.sessions.begin() as db:
        db.add(SupervisorWriterReservation(
            id=90, supervisor_session_id=1, holder_kind=kind, holder_ref="owner", user_id=1,
            acquired_at=datetime.utcnow(), heartbeat_at=datetime.utcnow()))
    async with owner.desk.sessions() as db:
        hub = owner.desk.hub(await db.get_one(SupervisorSession, 1))
    hub.last_input_at = hub._clock() - 59
    await owner.looks(60, show=PERMISSION)
    assert await owner.notices() == []
    hub.last_input_at = hub._clock() - 60
    await owner.watch.look()
    assert await owner.notices() == ([1] if kind == "terminal" else [])
    await owner.desk.change(SupervisorWriterReservation, released_at=datetime.utcnow())
    owner.pass_time(3)
    await owner.watch.look()
    assert await owner.notices() == [1]


@pytest.mark.parametrize("gone", [None, IDLE])
async def test_restart_does_not_repeat_the_notice_of_an_open_question(owner, gone):
    """The new controller finds the same prompt. After a screen without a prompt, the next question is a new one."""
    await owner.looks(33, show=PERMISSION)
    owner.restart()
    await owner.looks(900)
    assert await owner.notices() == [1]
    if gone:
        await owner.looks(3, show=gone)
        await owner.looks(33, show=PERMISSION)
        assert await owner.notices() == [1, 1]


@pytest.mark.parametrize("gap", ["restart", "no looks"])
async def test_thirty_seconds_start_again(owner, gap):
    await owner.looks(27, show=PERMISSION)
    owner.restart() if gap == "restart" else owner.pass_time(60)
    await owner.looks(30)
    assert await owner.notices() == []
    await owner.watch.look()
    assert await owner.notices() == [1]


@pytest.mark.parametrize("change", [
    {"pane": FakePane(pane_id="%7", pane_pid=4242, pane_in_mode=1)}, {"width": "79"}, {"screen": ""},
    {"pane": FakePane(pane_id="%7", pane_pid=4242, pane_dead=1)}],
                         ids=["copy-mode", "narrow", "unknown", "ended"])
async def test_screen_that_proves_nothing(owner, change):
    """It gives no notice, starts the 30 seconds again, and does not make the open question a new one."""
    terminal, usual = vars(owner.terminal), {"pane": owner.terminal.pane, "width": "120"}
    await owner.looks(27, show=PERMISSION)
    terminal.update(change)
    await owner.looks(60)
    assert await owner.notices() == []
    terminal.update(usual)
    await owner.looks(30, show=PERMISSION)
    assert await owner.notices() == []
    await owner.watch.look()
    assert await owner.notices() == [1]
    terminal.update(change)
    await owner.looks(30)
    terminal.update(usual)
    await owner.looks(900, show=PERMISSION)
    assert await owner.notices() == [1]


async def test_terminal_that_cannot_be_opened_is_not_logged(owner, monkeypatch, caplog):
    await owner.looks(30, show=PERMISSION)
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(owner.watch, "_hub", Mock(side_effect=pane_hub.PaneGone("gone")))
        await owner.looks(9)
    assert caplog.records == [] and await owner.notices() == []


@pytest.mark.parametrize("case", ["old", "link removed", "session stops", "other session", "no team"])
async def test_who_gets_no_notice(owner, case):
    if case == "old":
        owner.desk.now += timedelta(hours=2)
    await owner.end(case)
    await owner.looks(60, show=PERMISSION)
    assert await owner.notices() == []


@pytest.mark.parametrize("case", ["answered", "link removed", "session stops", "no team", "late", None])
async def test_last_check_is_under_the_lock(owner, monkeypatch, case):
    """What changes while the notice waits for the lock counts."""
    lock, barrier = prompt_watch.lock_transaction, Barrier()

    async def waits(db):
        await barrier()
        return await lock(db)

    await owner.looks(30, show=PERMISSION)
    monkeypatch.setattr(prompt_watch, "lock_transaction", waits)
    look = asyncio.create_task(owner.watch.look())
    await asyncio.wait_for(barrier.reached.wait(), 20)
    await owner.end(case)
    if case == "late":
        owner.pass_time(4)
    barrier.go.set()
    await asyncio.wait_for(look, 20)
    assert await owner.notices() == ([1] if case is None else [])
    await owner.watch.look()  # A look that was too old is only late: the next one tells.
    assert await owner.notices() == ([1] if case in (None, "late") else [])


async def test_only_the_newest_message_gets_it_in_every_channel(owner):
    second = await owner.deliver(chat=2)
    await owner.desk.change(ConversationLink, channel="whatsapp")
    await owner.desk.change(ConversationMessage, channel="whatsapp")
    await owner.looks(60, show=PERMISSION)
    async with owner.desk.sessions() as db:
        notice = await db.scalar(select(ConversationMessage).where(ConversationMessage.kind == "notice"))
    assert (notice.channel, notice.link_id, notice.body) == ("whatsapp", 2, NOTICE)
    assert await owner.notices() == [second]


async def test_a_look_only_reads_and_holds_no_connection(owner):
    owner.terminal.in_use.clear()
    owner.terminal.steps.clear()
    await owner.looks(60, show=PERMISSION)
    assert set(owner.terminal.steps) == {"read"} and owner.terminal.in_use == {0}


async def test_a_failure_is_logged_without_text_and_tried_again(owner, monkeypatch, caplog):
    await owner.looks(30, show=PERMISSION)
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(prompt_watch, "enqueue", AsyncMock(side_effect=RuntimeError("a secret text")))
        await owner.watch.look()
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text
    await owner.looks(36)
    assert await owner.notices() == [1]


async def test_controller_starts_and_stops_the_watch(owner, monkeypatch):
    """It looks each 15 seconds for a message, and each 3 seconds at a terminal."""
    paused, go = asyncio.Queue(), asyncio.Queue()

    async def pause(seconds):
        paused.put_nowait(seconds)
        await go.get()

    monkeypatch.setattr(signals, "_wake", {})
    monkeypatch.setattr(prompt_watch, "_pause", pause)
    monkeypatch.setattr(worker, "PromptWatch", lambda sessions: owner.watch)
    before = asyncio.all_tasks()
    async with asyncio.timeout(20), worker.conversation_lifespan(owner.desk.sessions, {}):
        assert await paused.get() == 15
        go.put_nowait(None)
        assert await paused.get() == 3
        await owner.reply()
        go.put_nowait(None)
        assert await paused.get() == 15
    assert asyncio.all_tasks() == before
