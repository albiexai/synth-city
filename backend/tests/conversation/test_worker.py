"""What happens to the owner's waiting messages, on their way to the Supervisor's terminal (v4.7, #2750, #3045).

The hub is the real one. Its terminal is a fake pane that shows the captured screens of CV-X1b.
"""
import asyncio
import gc
import logging
import re
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.models.database import (
    AgentTeamPreset, ConversationImage, ConversationLink, ConversationMessage, FactoryUser, MailExternalActor,
    SupervisorSession, SupervisorWriterReservation, TeamDirector, TeamGithubScope,
)
from app.services.conversation import channels, outbound, states, store, worker
from app.services.conversation.authority import cancel_for
from app.services.principal import Principal
from app.services.supervisor_sessions import chat_delivery, pane_hub, service, writer
from app.services.user_sessions import create_session
from tests.conversation.conftest import ACTOR, link
from tests.supervisor_sessions.test_chat_delivery import PERMISSION, Terminal, layout as layout, operation_limit
from tests.supervisor_sessions.test_chat_screen import TEXTS

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[3]

SENT, NOW = datetime(2026, 12, 23, 14, 2), datetime(2026, 12, 23, 14, 5)  # as in the captured header
WORDS = TEXTS["texts"]["one_line"]
OTHER_ACTOR = 8
WAITS = ("waiting", None)
SECOND = timedelta(seconds=1)
CANNOT_READ, STOPPED = "Your Supervisor cannot read messages right now", "Your Supervisor is stopped"
EXPIRED = "Your message was not delivered in 20 minutes"
OLD = ("failed", "not_connected", "The factory was not connected")
MAYBE = "Your message may not have arrived, and its text may still be in the terminal's input line"
IDLE, PASTED = "idle-120x40", "idle-one_line-header-pasted"


class Barrier:
    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.go.wait()


class Pane(Terminal):
    """It shows the reference of the text that it got. ``in_use`` has the open database connections at each step."""

    def __init__(self, pool):
        super().__init__("claude-code")
        self.pool, self.pasted, self.in_use = pool, [], set()
        self.after_enter = IDLE

    async def step(self, name):
        self.in_use.add(self.pool.checkedout())
        return await super().step(name)

    async def run(self, *args, stdin=None):
        if args[0] == "load-buffer":
            self.pasted.append(re.search("Message (.{6}) from", stdin.decode()).group(1))
        code, output = await super().run(*args, stdin=stdin)
        return code, output.replace(b"K7M2QX", self.pasted[-1].encode()) if self.pasted else output


class Desk:
    def __init__(self, sessions, terminal, hub):
        self.sessions, self.terminal, self.hub, self.now = sessions, terminal, hub, NOW
        self.connected_since = SENT - timedelta(hours=1)
        self.worker = worker.ConversationWorker(sessions, hub=hub, clock=lambda: self.now)

    async def receive(self, reference=None, *, chat=1, sent=SENT, received=None) -> int:
        async with self.sessions.begin() as db:
            message = await store.add_message(
                db, await db.get_one(ConversationLink, chat), direction="in", speaker="owner", kind="text",
                state="waiting", body=WORDS, now=received or sent, sent_at=sent, expires_at=sent + timedelta(minutes=20))
            message.reference = reference or message.reference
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
        """The state, its reason and the first sentence of each notice. Nothing is left in work."""
        table, writer = ConversationMessage, SupervisorWriterReservation
        async with self.sessions() as db:
            row = await db.get_one(table, number)
            assert await db.scalar(select(writer.id).where(writer.released_at.is_(None))) is None
            assert self.worker.running == {}
            told = (await db.scalars(select(table.body).where(table.in_reply_to_id == number).order_by(table.id))).all()
        return row.state, row.state_reason, *(text.removeprefix("Synth City: ").split(".")[0] for text in told)


def running(number=1) -> SupervisorSession:
    return SupervisorSession(
        id=number, actor_id=ACTOR, owner_user_id=1, preset_id=1, scope_id=1, provider="claude-code", state="running",
        pane_id="%7", pane_pid=4242, pane_proc_start="1234", boot_id="boot", created_at=NOW,
        chat_revision=worker.CHAT_REVISION)


@pytest_asyncio.fixture
async def desk(sessions, layout, monkeypatch):  # noqa: F811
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
        db.add(running())
    terminal, seconds = Pane(sessions.kw["bind"].pool), [1000.0]
    probe = SimpleNamespace(boot_id=lambda: "boot", process_matches=lambda pid, start: (pid, start) == (4242, "1234"))

    async def pause(delay):
        seconds[0] += delay

    def hub(session):
        opened = pane_hub.get_pane_hub(session, layout=layout, session_factory=sessions, tmux=terminal, probe=probe)
        opened._clock = lambda: seconds[0]
        return opened

    monkeypatch.setattr(chat_delivery, "_pause", pause)
    monkeypatch.setattr(chat_delivery, "CLEAN_UP_SECONDS", 10)  # a slow runner still releases the reservation
    monkeypatch.setattr(pane_hub, "_hubs", {})
    desk = Desk(sessions, terminal, hub)
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: desk.connected_since})
    desk.limit = operation_limit(monkeypatch)
    yield desk
    tasks = list(desk.worker._tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for opened in list(pane_hub._hubs.values()):
        await opened.close(1001, "fixture_done")


async def test_messages_arrive_in_order(desk):
    """Over both chats of the Supervisor. The order is the one of receipt, not of the sender's clock."""
    for number, chat in enumerate((2, 1, 2)):
        await desk.receive(f"K7M2Q{number + 2}", chat=chat, sent=SENT - timedelta(minutes=number))
    await desk.tick()
    assert desk.terminal.pasted == ["K7M2Q2", "K7M2Q3", "K7M2Q4"] and desk.terminal.steps.count("Enter") == 3
    assert [await desk.end(number) for number in (1, 2, 3)] == [("delivered", None)] * 3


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


@pytest.mark.parametrize(("since", "received", "end"), [
    (SENT - 10 * SECOND, SENT, ("delivered", None)), (SENT - 9 * SECOND, SENT, OLD),
    (SENT + SECOND, SENT + 2 * SECOND, OLD),  # it arrives late
    (SENT - 20 * SECOND, SENT - 21 * SECOND, OLD),  # it waited, and Slack's clock is ahead
])
async def test_only_a_message_of_this_connection_is_delivered(desk, since, received, end):
    """While nothing is connected it waits without a notice. Its files are not needed for its end."""
    message, desk.connected_since = await desk.receive(received=received), None
    if end == OLD:
        async with desk.sessions.begin() as db:
            db.add(ConversationImage(message_id=message, position=1, state="waiting", created_at=SENT))
    await desk.tick()
    assert await desk.end() == WAITS
    desk.connected_since = since
    await desk.tick()
    assert await desk.end() == end and len(desk.terminal.pasted) == (end != OLD)


async def test_expiry_does_not_wait_for_the_connection(desk):
    await desk.receive(sent=NOW - timedelta(minutes=20))
    desk.connected_since = None
    await desk.tick()
    assert await desk.end() == ("expired", "expired", EXPIRED)


@pytest.mark.parametrize("step", [("read", 2), ("Enter", 1)])
async def test_gap_does_not_stop_a_delivery(desk, step):
    await desk.receive()
    desk.terminal.at[step] = lambda: setattr(desk, "connected_since", None)
    await desk.tick()
    assert await desk.end() == ("delivered", None)


async def test_waiting_message_survives_a_restart_of_the_supervisor(desk):
    """Each reason is told once. The next session gets the message."""
    await desk.receive()
    for state, ended_at in (("starting", None), ("stopping", None), ("ended", NOW), ("ended", NOW)):
        await desk.change(SupervisorSession, state=state, ended_at=ended_at)
        await desk.tick()
    assert await desk.end() == (*WAITS, CANNOT_READ, STOPPED) and desk.terminal.steps == []
    async with desk.sessions.begin() as db:
        db.add(running(2))
    await desk.tick()
    assert await desk.end() == ("delivered", None, CANNOT_READ, STOPPED)
    async with desk.sessions() as db:
        assert (await db.get_one(ConversationMessage, 1)).delivered_session_id == 2


@pytest.mark.parametrize(("table", "reason", "notices"), [
    (ConversationLink, "link_removed", 0), (FactoryUser, "user_removed", 0), (TeamDirector, "no_team", 1)])
@pytest.mark.parametrize("looked_at", [False, True])
async def test_removed_user_between_queue_and_delivery(desk, caplog, table, reason, notices, looked_at):
    """Only the removed row itself says it. For a chat that is gone, no notice is even tried."""
    await desk.receive()
    remove = partial(desk.change, table, removed_at=NOW)
    if table is TeamDirector:
        remove = partial(desk.change, AgentTeamPreset, supervisor_actor_id=None)
    if looked_at:  # after the worker chose the message, before ``reserve``
        desk.terminal.at["read", 1] = remove
        await desk.tick()
        assert await desk.end() == WAITS
    else:
        await remove()
    await desk.tick()
    assert desk.terminal.steps == ["read"] * looked_at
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


@pytest.mark.parametrize("revision", [None, 1])
async def test_session_from_before_the_upgrade_gets_no_chat(desk, revision):
    await desk.change(SupervisorSession, chat_revision=revision)
    await desk.receive()
    await desk.tick()
    assert await desk.end() == (
        "failed", "start_fresh",
        "This Supervisor was started before chat was available, or continues an old conversation")


async def test_no_old_name_is_left():
    """What a caller or a person reads says "file". The table and the names in Python stay (#3479)."""
    old = re.compile(
        r"\b(?:conversation_images?_[a-z]|reply_image_|too_many_images|images?_unavailable|image_(?:not_loaded|"
        r"too_large|permission_missing|wrong_type|empty|load_failed)\b)|[Aa]n image (?:of (?:your|this)|could|is too)")
    assert old.search('"conversation_image_empty"') and not old.search('"conversation_images"')
    places = ["backend/app/api/v1/conversation_agent.py", "backend/mcp_shim/agent_mail_server.py",
              "backend/app/services/tool_catalog_schemas.json", "integrations/pi-agent-mail/manifest.ts",
              "docs/api/agent-mail.md", "docs/features/supervisor-chat.md",
              *(ROOT / "backend/app/services/conversation").rglob("*.py")]
    assert [found for place in places if (found := old.findall((ROOT / place).read_text()))] == []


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
        assert first == second == ("delivered", None)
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


@pytest.mark.parametrize(("fails", "end"), [
    ("resolve_link", "failed"), ("notify", "failed"), ("move", "failed"),
    ("read", "may_not_have_arrived"), ("end_delivery", "delivering")])
async def test_no_text_in_logs(desk, monkeypatch, caplog, fails, end):
    """Each step fails with an error that quotes the text. ``notify`` always fails, the others at first.

    An end that cannot be stored twice leaves the row to the sweep of #2751.
    """
    caplog.set_level(logging.DEBUG, logger="app")
    monkeypatch.setattr(worker, "WORKER_TICK", timedelta(0))
    if end == "failed":
        await desk.change(SupervisorSession, chat_revision=None)
    await desk.receive()
    works, calls = getattr(worker, fails, None), []

    async def fail(*args, **kwargs):
        calls.append(fails)
        if fails == "notify" or len(calls) < 3:
            raise OperationalError("INSERT", {"body": WORDS}, RuntimeError(WORDS))
        return await works(*args, **kwargs)

    if fails == "read":
        desk.terminal.at["read", 3] = fail
    else:
        monkeypatch.setattr(worker, fails, fail)
    desk.worker.wake(ACTOR)
    await desk.finish()
    assert (await desk.end())[:2] == (end, "start_fresh" if end == "failed" else None)
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    assert "OperationalError" in logged and WORDS not in logged


@pytest.mark.parametrize("stop", ["cancelled", "cancelled_twice", "database_error"])
async def test_error_after_the_paste_ends_the_row(desk, monkeypatch, stop):
    """A read that is interrupted can end as a database error. Both end the row by what was possibly pasted."""
    await desk.receive()
    pasted, ending = Barrier(), Barrier()
    end_delivery, resolve_link = worker.end_delivery, worker.resolve_link

    async def slow_end(*args, **kwargs):
        await ending()
        return await end_delivery(*args, **kwargs)

    async def fails_once(*args, **kwargs):
        if "paste" in desk.terminal.steps:
            monkeypatch.setattr(worker, "resolve_link", resolve_link)
            raise OperationalError("SELECT", {"body": WORDS}, RuntimeError(WORDS))
        return await resolve_link(*args, **kwargs)

    if stop == "database_error":
        monkeypatch.setattr(worker, "resolve_link", fails_once)
        await desk.tick()
    else:
        desk.terminal.at["read", 3] = pasted
        task = asyncio.create_task(desk.worker.tick(ACTOR))
        await asyncio.wait_for(pasted.reached.wait(), 10)
        if stop == "cancelled_twice":
            monkeypatch.setattr(worker, "end_delivery", slow_end)
        task.cancel()
        if stop == "cancelled_twice":
            await asyncio.wait_for(ending.reached.wait(), 10)
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            assert not task.done() and list(desk.worker.running) == [1]
            ending.go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    assert await desk.end() == ("may_not_have_arrived", None, MAYBE)
    await desk.tick()
    assert len(desk.terminal.pasted) == 1 and "Enter" not in desk.terminal.steps


@pytest.mark.parametrize("committed", [False, True])
async def test_cancelled_while_reserving(desk, monkeypatch, committed):
    """Nothing was pasted, so the message waits again, also when the commit came first."""
    await desk.receive()
    barrier = Barrier()
    with monkeypatch.context() as patch:
        if committed:
            desk.terminal.at["read", 2] = barrier
        else:
            patch.setattr(worker, "render", lambda *_, **__: asyncio.current_task().cancel())
            barrier.reached.set()
        task = asyncio.create_task(desk.worker.tick(ACTOR))
        await asyncio.wait_for(barrier.reached.wait(), 10)
        if committed:
            async with desk.sessions() as db:
                assert (await db.get_one(ConversationMessage, 1)).state == "delivering"
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    assert await desk.end() == WAITS and desk.terminal.pasted == []
    await desk.tick()
    assert await desk.end() == ("delivered", None)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize(("statement", "number"), [
    ("SELECT conversation_messages", 2),  # The first one looks for expired messages and finds no row.
    ("SELECT conversation_links", 1), ("UPDATE conversation_messages", 1)])
async def test_cancelled_during_a_statement_of_reserve(desk, monkeypatch, statement, number, fails):
    """An unfinished statement kept SQLite's write lock, and the end waited for it twice, 15 seconds each time."""
    if desk.sessions.kw["bind"].dialect.name != "sqlite":
        pytest.skip("The driver of SQLite")
    await desk.receive()
    lock, execute, seen = worker.lock_transaction, aiosqlite.Connection._execute, []

    async def locked(db):
        await lock(db)
        seen.append("locked")

    async def cancelled_meanwhile(connection, work, *args, **kwargs):
        if seen and args and str(args[0]).startswith(statement):
            seen.append(statement)
        if seen == ["locked"] + [statement] * number and args:
            seen.append("cancelled")
            ticks[0].cancel()
            if fails:
                await asyncio.sleep(0)
                raise RuntimeError(WORDS)
        return await execute(connection, work, *args, **kwargs)

    monkeypatch.setattr(worker, "lock_transaction", locked)
    monkeypatch.setattr(aiosqlite.Connection, "_execute", cancelled_meanwhile)
    ticks = [asyncio.create_task(desk.worker.tick(ACTOR))]
    await asyncio.wait(ticks, timeout=8)
    assert ticks[0].cancelled() and "cancelled" in seen
    assert await desk.end() == WAITS and desk.terminal.pasted == []


@pytest.mark.parametrize(("owner", "read"), [
    (chat_delivery.ChatDelivery, "_with_writer"), (worker.ConversationWorker, "_recheck"), (writer, "is_live")],
    ids=["first-read", "recheck", "is-live"])
async def test_limit_and_shutdown_during_a_read_lose_no_connection(desk, monkeypatch, owner, read):
    """The limit stops the read. The shutdown came while the connection went back, and its place in the pool was lost."""
    pool = desk.sessions.kw["bind"].pool
    if desk.sessions.kw["bind"].dialect.name != "sqlite":
        pytest.skip("The driver of SQLite")
    await desk.receive()
    begin, execute, seen = getattr(owner, read), aiosqlite.Connection._execute, []

    async def begins(*args, **kwargs):
        seen.append("read")
        return await begin(*args, **kwargs)

    async def stopped_meanwhile(connection, work, *args, **kwargs):
        if seen == ["read"]:
            seen.append("limit")
            desk.limit.end()
            while not tick.cancelling():
                await asyncio.sleep(0)
        elif seen == ["read", "limit"]:
            seen.append("shutdown")
            tick.cancel()
        return await execute(connection, work, *args, **kwargs)

    monkeypatch.setattr(owner, read, begins)
    monkeypatch.setattr(aiosqlite.Connection, "_execute", stopped_meanwhile)
    tick = asyncio.create_task(desk.worker.tick(ACTOR))
    await asyncio.wait({tick}, timeout=10)
    assert tick.done() and seen[:3] == ["read", "limit", "shutdown"]
    assert pool.checkedout() == 0
    assert tick.cancelled()
    async with asyncio.timeout(10), AsyncExitStack() as every:
        for _ in range(pool.size() + pool._max_overflow):
            await (await every.enter_async_context(desk.sessions())).execute(select(1))
    assert await desk.end() == WAITS and desk.terminal.pasted == []


async def test_error_during_a_cancellation_is_not_logged(caplog):
    """asyncio logs an error that nobody looked at, and the error of a database can quote the text."""
    started, stopped = asyncio.Event(), asyncio.Event()

    async def fails():
        started.set()
        await stopped.wait()
        raise RuntimeError(WORDS)

    task = asyncio.create_task(worker.to_the_end(fails()))
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    stopped.set()
    await asyncio.wait({task}, timeout=10)
    assert task.cancelled()
    del task
    gc.collect()  # it logs when the task goes away
    assert caplog.text == ""


@pytest.mark.parametrize(("event", "reason", "notices"), [
    ("link", "link_removed", 0), ("team", "team_lost", 1), ("edit", "edited", 1), ("user", "user_removed", 0),
    ("time", "expired", 1), ("sweep", None, 1)])
async def test_link_removed_after_reserve_is_failed_not_waiting(desk, event, reason, notices):
    """Another session changes this between ``reserve`` and the paste. Not all of it leaves a cancel request."""
    await desk.receive()

    async def change():
        if event == "user":
            await desk.change(FactoryUser, removed_at=NOW)
        elif event == "time":
            desk.now = SENT + timedelta(minutes=20)
        elif event == "sweep":
            await desk.change(ConversationMessage, state="may_not_have_arrived")
        else:
            async with desk.sessions.begin() as db:
                if event == "link":
                    await db.execute(update(ConversationLink).where(ConversationLink.id == 1).values(removed_at=NOW))
                await cancel_for(db, **{"link_id": 1} if event == "link" else {"actor_id": ACTOR}, reason=reason,
                                 now=NOW)

    desk.terminal.at["read", 2] = change
    await desk.tick()
    if event in ("user", "time"):
        assert await desk.end() == WAITS
        await desk.tick()
    state, found, *told = await desk.end()
    ends = {"time": "expired", "sweep": "may_not_have_arrived"}.get(event, "failed")
    assert (state, found, len(told)) == (ends, reason, notices)
    assert desk.terminal.steps == ["read", "read"] and desk.terminal.pasted == []


@pytest.mark.parametrize("why", ["closed", "layout"])
async def test_closed_hub_means_wait(desk, caplog, why):
    """Both are ordinary, so nothing is logged as an error."""
    await desk.receive()
    async with desk.sessions() as db:
        opened = desk.hub(await db.get_one(SupervisorSession, 1))
    if why == "closed":
        await opened.close(1001, "test")
    else:
        def unreadable(_):
            raise OSError("the layout cannot be read")
        desk.worker._hub = unreadable
    await desk.tick()
    assert await desk.end() == (*WAITS, CANNOT_READ) and desk.terminal.steps == [] and caplog.messages == []


@pytest.mark.parametrize("step", [1, 2])
@pytest.mark.parametrize("changed", [
    {"pane_id": "%8"}, {"pane_pid": 4343}, {"pane_proc_start": "5678"}, {"boot_id": "next"}])
async def test_replaced_pane_gets_nothing(desk, step, changed):
    """The record names another pane before ``reserve``, or before the paste. The old pane still answers."""
    await desk.receive()
    desk.terminal.at["read", step] = partial(desk.change, SupervisorSession, **changed)
    await desk.tick()
    assert await desk.end() == WAITS
    assert desk.terminal.pasted == [] and desk.terminal.steps == ["read"] * step


@pytest.mark.parametrize("by", ["owner", "admin"])
@pytest.mark.parametrize(("step", "end"), [(2, "waiting"), (3, "may_not_have_arrived")], ids=["before", "after the paste"])
async def test_a_stop_during_a_delivery_has_the_same_end_for_owner_and_admin(desk, by, step, end):
    """#3564. Nothing more is typed, the writer is released, and a message that was not pasted waits."""
    await desk.receive()
    name, states = service.session_name(running()), []
    await desk.change(SupervisorSession, tmux_session=name)
    async with desk.sessions.begin() as db:
        db.add(FactoryUser(id=2, display_name="Admin", role="admin"))
        await db.flush()
        await create_session(db, 2, "browser", None)
    panes = {name: [("%7", 4242)]}
    probe = SimpleNamespace(
        boot_id=lambda: "boot", panes=lambda: panes, process_matches=lambda pid, start: (pid, start) == (4242, "1234"))
    spawner = SimpleNamespace(kill_session=lambda name, *, supervisor: {"killed": panes.pop(name) is not None})
    caller = Principal(1, "member", "session", "api") if by == "owner" else Principal(2, "admin", "session", "api", session_id=1)

    async def stop():
        async with desk.sessions() as db:
            states.append((await service.stop(db, caller, 1, probe=probe, spawner=spawner)).state)

    desk.terminal.at["read", step] = stop
    await desk.tick()
    assert (states, (await desk.end())[0]) == (["stopped"], end)
    assert "Enter" not in desk.terminal.steps and len(desk.terminal.pasted) == step - 2


async def test_no_transaction_is_open_during_tmux_work(desk):
    """Not even an open connection, so the policy lock is free."""
    await desk.receive()
    await desk.tick()
    assert await desk.end() == ("delivered", None) and {"paste", "Enter"} < set(desk.terminal.steps)
    assert desk.terminal.in_use == {0}


async def test_withdrawn_message_is_not_reserved(desk):
    """The owner deletes the first message before ``reserve``. The second one is then first in line."""
    await desk.receive("K7M2Q2")
    await desk.receive("K7M2Q3")

    async def delete():
        async with desk.sessions.begin() as db:
            await states.move(db, ConversationMessage, 1, from_="waiting", to="failed", reason="deleted", now=NOW)

    desk.terminal.at["read", 1] = delete
    await desk.tick()
    assert desk.terminal.steps == ["read"]  # The second message did not take the place of the first one.
    await desk.tick()
    assert desk.terminal.pasted == ["K7M2Q3"]
    assert (await desk.end(1), await desk.end(2)) == (("failed", "deleted"), ("delivered", None))


@pytest.mark.parametrize(("terminal", "state", "told"), [
    ({"show": PERMISSION}, "waiting", "Your Supervisor is waiting at a prompt"),
    ({"show": PASTED}, "waiting", "There is unsent text in your Supervisor's terminal"),
    ({"width": "79"}, "waiting", "Your Supervisor's terminal is too narrow for chat. It has 79 columns"),
    ({"pane": {"bracket_paste_flag": "", "version": "3.4"}}, "waiting",
     "Your Supervisor's terminal cannot take a chat message now. Chat needs tmux 3.7 or newer, and this terminal "
     "runs in tmux 3.4"),
    ({"pane": {"pane_in_mode": 1}}, "waiting", CANNOT_READ),
    ({"session": "stopping"}, "waiting", CANNOT_READ),
    ({"after_enter": PASTED}, "may_not_have_arrived", "Your message was not sent to your Supervisor"),
], ids=["prompt", "unsent", "narrow", "tmux", "copy-mode", "stopping", "left-in-line"])
async def test_reason_is_told_once(desk, monkeypatch, terminal, state, told):
    """The second look has nothing new to tell, so it does not even take the lock."""
    await desk.receive()
    desk.terminal.width = terminal.get("width", "120")
    desk.terminal.after_enter = terminal.get("after_enter", IDLE)
    desk.terminal.at_step(None, show=terminal.get("show"), **terminal.get("pane", {}))
    desk.terminal.at[None]()
    if "session" in terminal:
        await desk.change(SupervisorSession, state=terminal["session"])
    lock, locks = worker.lock_transaction, []

    async def counted(db):
        locks.append(db)
        return await lock(db)

    await desk.tick()
    monkeypatch.setattr(worker, "lock_transaction", counted)
    await desk.tick()
    assert locks == []
    async with desk.sessions() as db:
        [notice] = (await db.scalars(select(ConversationMessage.body).where(
            ConversationMessage.in_reply_to_id == 1))).all()
    assert notice.startswith(f"Synth City: {told}") and (await desk.end())[0] == state
    assert desk.terminal.steps.count("Enter") == (state != "waiting")


@pytest.mark.parametrize("table", [ConversationLink, FactoryUser])
async def test_expired_message_of_a_removed_chat_is_not_told(desk, table):
    await desk.receive(sent=NOW - timedelta(minutes=20))
    await desk.change(table, removed_at=NOW)
    await desk.tick()
    assert await desk.end() == ("expired", "expired")
