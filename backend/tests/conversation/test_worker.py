"""What the worker decides about the owner's waiting messages, before it touches a terminal (v4.7, #2750)."""
import asyncio
import logging
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.models.database import (
    AgentTeamPreset, ConversationLink, ConversationMessage, FactoryUser, MailExternalActor, SupervisorSession,
    TeamDirector, TeamGithubScope,
)
from app.services.conversation import outbound, states, store, worker
from tests.conversation.conftest import ACTOR, link

pytestmark = pytest.mark.asyncio

SENT, NOW = datetime(2026, 12, 23, 14, 2), datetime(2026, 12, 23, 14, 5)
WORDS = "synthetic words of the owner"
OTHER_ACTOR = 8
WAITS = ("waiting", None)
CANNOT_READ, STOPPED = "Your Supervisor cannot read messages right now", "Your Supervisor is stopped"
EXPIRED = "Your message was not delivered in 20 minutes"


class Barrier:
    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.go.wait()


class Desk:
    def __init__(self, sessions):
        self.sessions, self.now = sessions, NOW
        self.worker = worker.ConversationWorker(sessions, clock=lambda: self.now)

    async def receive(self, *, chat=1, sent=SENT) -> int:
        async with self.sessions.begin() as db:
            message = await store.add_message(
                db, await db.get_one(ConversationLink, chat), direction="in", speaker="owner", kind="text",
                state="waiting", body=WORDS, now=sent, sent_at=sent, expires_at=sent + timedelta(minutes=20))
        return message.id

    async def change(self, table, **values):
        async with self.sessions.begin() as db:
            await db.execute(update(table).values(**values))

    async def tick(self):
        await asyncio.wait_for(self.worker.tick(ACTOR), 20)

    async def finish(self):
        """Until every task of the worker has ended by itself."""
        await asyncio.wait_for(asyncio.gather(*self.worker._tasks), 20)
        assert self.worker._woken == {}

    async def end(self, number=1) -> tuple:
        """The state, its reason and the first sentence of each notice."""
        table = ConversationMessage
        async with self.sessions() as db:
            row = await db.get_one(table, number)
            told = (await db.scalars(select(table.body).where(table.in_reply_to_id == number).order_by(table.id))).all()
        return row.state, row.state_reason, *(text.removeprefix("Synth City: ").split(".")[0] for text in told)


@pytest_asyncio.fixture
async def desk(sessions):
    """The Supervisor of user 1 serves team 1, and its session can have chat. The other one serves no team."""
    async with sessions.begin() as db:
        await db.execute(update(MailExternalActor).values(owner_user_id=1))
        db.add(MailExternalActor(id=OTHER_ACTOR, actor_key="other", display_name="Other", token_hash="y",
                                 owner_user_id=1))
        await db.flush()
        db.add_all([AgentTeamPreset(id=1, name="Team", supervisor_actor_id=ACTOR), link(3, actor_id=OTHER_ACTOR)])
        await db.flush()
        db.add_all([TeamDirector(preset_id=1, user_id=1),
                    TeamGithubScope(id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path="/r")])
        await db.flush()
        db.add(SupervisorSession(
            id=1, actor_id=ACTOR, owner_user_id=1, preset_id=1, scope_id=1, provider="claude-code", state="running",
            created_at=NOW, chat_revision=worker.CHAT_REVISION))
    desk = Desk(sessions)
    yield desk
    tasks = list(desk.worker._tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_expired_message_does_not_block(desk):
    """The first one waits and blocks the second. The third one expires behind them, before the first."""
    await desk.receive()
    await desk.receive(sent=NOW)
    await desk.receive(sent=SENT - timedelta(minutes=17))
    await desk.change(SupervisorSession, state="stopping")
    await desk.tick()
    assert [await desk.end(number) for number in (1, 2, 3)] == [
        (*WAITS, CANNOT_READ), WAITS, ("expired", "expired", EXPIRED)]
    desk.now = SENT + timedelta(minutes=20)
    await desk.tick()
    assert await desk.end(1) == ("expired", "expired", CANNOT_READ, EXPIRED)
    assert await desk.end(2) == (*WAITS, CANNOT_READ)


async def test_stopped_supervisor_means_wait(desk):
    """Each reason is told once. When the Supervisor can have chat again, the message is still there for it."""
    await desk.receive()
    for state, ended_at in (("starting", None), ("stopping", None), ("ended", NOW), ("ended", NOW), ("running", None)):
        await desk.change(SupervisorSession, state=state, ended_at=ended_at)
        await desk.tick()
    assert await desk.end() == (*WAITS, CANNOT_READ, STOPPED)


@pytest.mark.parametrize(("table", "reason", "notices"), [
    (ConversationLink, "link_removed", 0), (FactoryUser, "user_removed", 0), (TeamDirector, "no_team", 1)])
async def test_removed_user_between_queue_and_delivery(desk, caplog, table, reason, notices):
    """Only the removed row itself says it. For a chat that is gone, no notice is even tried."""
    await desk.receive()
    if table is TeamDirector:
        await desk.change(AgentTeamPreset, supervisor_actor_id=None)
    else:
        await desk.change(table, removed_at=NOW)
    await desk.tick()
    state, found, *told = await desk.end()
    assert (state, found, len(told)) == ("failed", reason, notices)
    assert all(text == "This chat's Supervisor no longer serves a team" for text in told) and caplog.messages == []


async def test_outside_supervisor_is_refused(desk):
    await desk.change(SupervisorSession, state="ended", ended_at=NOW)
    await desk.change(AgentTeamPreset, supervisor_checkin_via="token", supervisor_checked_at=NOW + timedelta(seconds=1))
    await desk.receive()
    await desk.tick()
    assert await desk.end() == (
        "failed", "outside", "Your Supervisor runs outside the factory, so chat cannot reach it")


async def test_unsupported_harness(desk):
    await desk.change(SupervisorSession, provider="another-harness")
    await desk.receive()
    await desk.tick()
    assert await desk.end() == (
        "failed", "harness_unsupported", "This Supervisor's harness does not support chat yet")


@pytest.mark.parametrize("revision", [None, worker.CHAT_REVISION - 1])
async def test_session_from_before_the_upgrade_gets_no_chat(desk, revision):
    await desk.change(SupervisorSession, chat_revision=revision)
    await desk.receive()
    await desk.tick()
    assert await desk.end() == (
        "failed", "start_fresh",
        "This Supervisor was started before chat was available, or continues an old conversation")


@pytest.mark.parametrize("change", ["deleted", "deleted_after_a_failed_notice", "fresh_session"])
async def test_decision_is_made_again_under_the_lock(desk, monkeypatch, change):
    """Another session commits between the look and the lock. The old decision does not count any more.

    After a failed notice the change is stored alone. That is for the same message only: the next one gets its notice.
    """
    await desk.change(SupervisorSession, chat_revision=None)
    await desk.receive()
    await desk.receive()
    lock, notify, calls = worker.lock_transaction, worker.notify, []

    async def change_before_the_lock(db):
        calls.append("lock")
        if calls.count("lock") == (2 if "notice" in change else 1):
            if change == "fresh_session":
                await desk.change(SupervisorSession, chat_revision=worker.CHAT_REVISION)
            else:
                async with desk.sessions.begin() as other:
                    await states.move(
                        other, ConversationMessage, 1, from_="waiting", to="failed", reason="deleted", now=NOW)
        return await lock(db)

    async def fails_once(*args, **kwargs):
        calls.append("notify")
        if "notice" in change and calls.count("notify") == 1:
            raise store.MessageNotStored("refused")
        await notify(*args, **kwargs)

    monkeypatch.setattr(worker, "lock_transaction", change_before_the_lock)
    monkeypatch.setattr(worker, "notify", fails_once)
    await desk.tick()
    first, second = await desk.end(1), await desk.end(2)
    if change == "fresh_session":
        assert first == second == WAITS
    else:
        assert first == ("failed", "deleted") and second[:2] == ("failed", "start_fresh") and len(second) == 3


async def test_one_actor_does_not_block_another(desk, monkeypatch, caplog):
    """The look at the first Supervisor hangs, and then it fails. The other one's message ends meanwhile."""
    monkeypatch.setattr(worker, "WORKER_TICK", timedelta(0))
    await desk.change(SupervisorSession, chat_revision=None)
    await desk.receive()
    other = await desk.receive(chat=3)
    barrier, resolve_link = Barrier(), worker.resolve_link

    async def hangs_once(db, link_id, *, now):
        if link_id == 1 and not barrier.reached.is_set():
            await barrier()
            raise RuntimeError(WORDS)
        return await resolve_link(db, link_id, now=now)

    monkeypatch.setattr(worker, "resolve_link", hangs_once)
    desk.worker.wake(ACTOR)
    await asyncio.wait_for(barrier.reached.wait(), 10)
    [first] = desk.worker._tasks
    desk.worker.wake(OTHER_ACTOR)
    await asyncio.wait_for(*(desk.worker._tasks - {first}), 10)
    assert (await desk.end(other))[:2] == ("failed", "no_team") and not first.done()
    barrier.go.set()
    await desk.finish()
    assert (await desk.end())[:2] == ("failed", "start_fresh")
    assert f"Chat messages of Supervisor {ACTOR} wait (RuntimeError)" in caplog.messages


async def test_wake_during_the_last_look_is_not_lost(desk, monkeypatch):
    """The message arrives after the task saw that nothing waits, and before the task has ended."""
    monkeypatch.setattr(worker, "WORKER_TICK", timedelta(0))
    await desk.change(SupervisorSession, chat_revision=None)
    next_waiting, looks = worker.next_waiting, []

    async def arrives_after_the_last_look(db, actor_id):
        found = await next_waiting(db, actor_id)
        looks.append(found)
        if len(looks) == 2:  # the first look is the one of the tick
            await db.rollback()
            await desk.receive()
            desk.worker.wake(ACTOR)
        return found

    monkeypatch.setattr(worker, "next_waiting", arrives_after_the_last_look)
    desk.worker.wake(ACTOR)
    assert len(desk.worker._tasks) == 1
    await desk.finish()
    assert looks[:2] == [None, None] and (await desk.end())[:2] == ("failed", "start_fresh")


async def test_failed_notice_keeps_the_end(desk, monkeypatch):
    await desk.change(SupervisorSession, chat_revision=None)
    await desk.receive()

    async def refuse(*_, **__):
        raise store.MessageNotStored("refused")

    monkeypatch.setattr(outbound, "add_message", refuse)
    await desk.tick()
    assert await desk.end() == ("failed", "start_fresh")


@pytest.mark.parametrize("fails", ["resolve_link", "notify", "move"])
async def test_no_text_in_logs(desk, monkeypatch, caplog, fails):
    """Each step fails with an error that quotes the text. ``notify`` always fails, the others at first."""
    caplog.set_level(logging.DEBUG, logger="app")
    monkeypatch.setattr(worker, "WORKER_TICK", timedelta(0))
    await desk.change(SupervisorSession, chat_revision=None)
    await desk.receive()
    works, calls = getattr(worker, fails), []

    async def fail(*args, **kwargs):
        calls.append(fails)
        if fails == "notify" or len(calls) < 3:
            raise OperationalError("INSERT", {"body": WORDS}, RuntimeError(WORDS))
        return await works(*args, **kwargs)

    monkeypatch.setattr(worker, fails, fail)
    desk.worker.wake(ACTOR)
    await desk.finish()
    assert (await desk.end())[:2] == ("failed", "start_fresh")
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    assert "OperationalError" in logged and WORDS not in logged
