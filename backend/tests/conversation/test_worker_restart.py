"""What a start, the sweep and a shutdown do with the deliveries to the Supervisor (v4.7, #2751)."""
import asyncio
import logging
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.models.database import ConversationMessage, SupervisorWriterReservation
from app.services.conversation import signals, states, worker
from app.services.supervisor_sessions import pane_hub
from tests.conversation.conftest import ACTOR
from tests.conversation.test_worker import MAYBE, NOW, WAITS, WORDS, Barrier, desk as desk, layout as layout, running

pytestmark = pytest.mark.asyncio

DELIVERED, ABANDONED = ("delivered", None), ("may_not_have_arrived", None, MAYBE)
AGE = timedelta(seconds=15)


def reservation(session_id, kind="chat", at=NOW):
    return SupervisorWriterReservation(supervisor_session_id=session_id, holder_kind=kind, holder_ref=f"{kind}-seeded",
                                       acquired_at=at, heartbeat_at=at)


async def released(desk) -> dict:
    """The reason for each session, None while its reservation is live."""
    row = SupervisorWriterReservation
    async with desk.sessions() as db:
        return dict((await db.execute(select(row.supervisor_session_id, row.release_reason))).all())


async def abandon(desk, *, at=NOW) -> int:
    """A message in delivery that nobody works on."""
    message = await desk.receive()
    async with desk.sessions.begin() as db:
        await states.move(db, ConversationMessage, message, from_="waiting", to="delivering", now=at)
    return message


def new_process(desk, monkeypatch):
    """Nothing of the old controller's memory is left. The terminal and the database stay."""
    monkeypatch.setattr(pane_hub, "_hubs", {})
    desk.worker = worker.ConversationWorker(desk.sessions, hub=desk.hub, clock=lambda: desk.now)


@asynccontextmanager
async def controller(desk, monkeypatch):
    """The lifespan with the worker of the desk. ``sweep`` is one round of its loop."""
    looked, go = asyncio.Queue(), asyncio.Queue()

    async def pause(seconds):
        assert seconds == 15
        looked.put_nowait(None)
        await go.get()

    async def sweep():
        go.put_nowait(None)
        await asyncio.wait_for(looked.get(), 20)

    monkeypatch.setattr(signals, "_wake", {})
    monkeypatch.setattr(worker, "_pause", pause)
    monkeypatch.setattr(worker, "ConversationWorker", lambda sessions: desk.worker)
    async with worker.conversation_lifespan(desk.sessions, {}):
        await asyncio.wait_for(looked.get(), 20)
        yield sweep


@pytest.mark.parametrize(("stops", "end", "pasted", "enters"), [
    (("lock", 1), DELIVERED, 1, 1), (("read", 2), ABANDONED, 0, 0), (("read", 3), ABANDONED, 1, 0),
    (("read", 6), ABANDONED, 1, 1), (("lock", 2), ABANDONED, 1, 1), (None, DELIVERED, 1, 1),
], ids=["writer-reserved", "message-reserved", "pasted", "entered", "writer-released", "end-stored"])
async def test_crash_while_delivering_is_not_sent_again(desk, monkeypatch, stops, end, pasted, enters):
    """The old controller stops for good after each of its commits. Only a message that still waits is sent."""
    await desk.receive()
    crash, lock, locks = Barrier(), worker.lock_transaction, []

    async def locked(db):
        locks.append(db)
        if stops == ("lock", len(locks)):
            await crash()
        return await lock(db)

    if stops:
        desk.terminal.at[stops] = crash
    with monkeypatch.context() as patch:
        patch.setattr(worker, "lock_transaction", locked)
        old = asyncio.create_task(desk.worker.tick(ACTOR))
        await asyncio.wait({old, reached := asyncio.create_task(crash.reached.wait())},
                           timeout=20, return_when=asyncio.FIRST_COMPLETED)
        reached.cancel()
        assert old.done() == (stops is None)
    new_process(desk, monkeypatch)
    try:
        await desk.worker.recover()
        await desk.tick()
        assert await desk.end() == end
        assert (len(desk.terminal.pasted), desk.terminal.steps.count("Enter")) == (pasted, enters)
    finally:
        old.cancel()
        crash.go.set()
        await asyncio.wait({old}, timeout=20)
    assert await desk.end() == end


async def test_recover_releases_chat_reservations(desk):
    """Also one from a moment ago. The owner's terminal keeps its own."""
    async with desk.sessions.begin() as db:
        ended = running(2)
        ended.state, ended.ended_at = "ended", NOW
        db.add(ended)
        await db.flush()
        db.add_all([reservation(1, at=datetime.utcnow()), reservation(2, "terminal")])
    await desk.worker.recover()
    assert await released(desk) == {1: "timeout", 2: None}
    await desk.receive()
    await desk.tick()
    async with desk.sessions() as db:
        assert (await db.get_one(ConversationMessage, 1)).state == "delivered"


async def test_failed_last_commit_is_swept_without_waiting_messages(desk, monkeypatch):
    end_delivery, failed = worker.end_delivery, []

    async def fails_twice(*args, **kwargs):
        if len(failed) < 2:
            failed.append(kwargs)
            raise OperationalError("UPDATE", {"body": WORDS}, RuntimeError(WORDS))
        return await end_delivery(*args, **kwargs)

    monkeypatch.setattr(worker, "end_delivery", fails_twice)
    async with controller(desk, monkeypatch) as sweep:
        await desk.receive()
        await desk.tick()
        desk.now += AGE
        await sweep()
        assert await desk.end() == ("delivering", None)
        desk.now += timedelta(microseconds=1)
        await sweep()
        assert await desk.end() == ABANDONED and desk.terminal.steps.count("Enter") == 1


async def test_sweep_leaves_a_delivery_that_runs(desk):
    await desk.receive()
    desk.terminal.at["read", 3] = pasted = Barrier()
    task = asyncio.create_task(desk.worker.tick(ACTOR))
    await asyncio.wait_for(pasted.reached.wait(), 20)
    await desk.change(SupervisorWriterReservation, acquired_at=NOW)
    desk.now += 4 * AGE
    await desk.worker.sweep()
    assert await released(desk) == {1: None}
    pasted.go.set()
    await asyncio.wait_for(task, 20)
    assert await desk.end() == DELIVERED


async def test_sweep_releases_an_abandoned_reservation(desk):
    async with desk.sessions.begin() as db:
        db.add(reservation(1))
    desk.now += AGE
    await desk.worker.sweep()
    assert await released(desk) == {1: None}
    desk.now += timedelta(microseconds=1)
    await desk.worker.sweep()
    assert await released(desk) == {1: "timeout"}


@pytest.mark.parametrize("meanwhile", ["ended", "delivered_again"])
async def test_sweep_judges_again_under_the_lock(desk, monkeypatch, meanwhile):
    """Between the look of the sweep and its lock, the delivery ends without a paste, or the next one starts."""
    message = await abandon(desk)
    desk.now += 2 * AGE
    lock = worker.lock_transaction

    async def change_before_the_lock(db):
        monkeypatch.setattr(worker, "lock_transaction", lock)
        if meanwhile == "delivered_again":
            desk.worker.running[message] = "chat-next"
        else:
            async with desk.sessions.begin() as other:
                await states.end_delivery(other, message, delivered=False, paste_started=False, now=desk.now)
        return await lock(db)

    monkeypatch.setattr(worker, "lock_transaction", change_before_the_lock)
    await desk.worker.sweep()
    desk.worker.running.clear()
    assert await desk.end() == (WAITS if meanwhile == "ended" else ("delivering", None))


async def test_recover_comes_before_the_channels(desk, monkeypatch):
    """The body of the lifespan is where the caller starts them."""
    await abandon(desk)
    async with desk.sessions.begin() as db:
        db.add(reservation(1))
    monkeypatch.setattr(signals, "_wake", {})
    async with worker.conversation_lifespan(desk.sessions, {}):
        assert await desk.end() == ABANDONED


@pytest.mark.parametrize("fails", ["recover", "end_delivery", "release_ref"])
async def test_failed_recovery_is_repeated(desk, monkeypatch, caplog, fails):
    """The controller starts, the next message and the other clean-ups go on, and no log quotes the text."""
    caplog.set_level(logging.DEBUG, logger="app")
    await abandon(desk)
    second = await abandon(desk)
    async with desk.sessions.begin() as db:
        db.add(reservation(1))
    where = {"recover": desk.worker, "end_delivery": worker, "release_ref": worker.writer}[fails]
    works, calls = getattr(where, fails), []

    async def fail(*args, **kwargs):
        calls.append(fails)
        if len(calls) <= (2 if fails == "end_delivery" else 1):  # with its notice, and alone
            raise OperationalError("UPDATE", {"body": WORDS}, RuntimeError(WORDS))
        return await works(*args, **kwargs)

    monkeypatch.setattr(where, fails, fail)
    async with controller(desk, monkeypatch) as sweep:
        async with desk.sessions() as db:
            ended = (await db.get_one(ConversationMessage, second)).state == "may_not_have_arrived"
        assert ended == (fails != "recover")
        assert await released(desk) == {1: "timeout" if fails == "end_delivery" else None}
        desk.now += 2 * AGE
        await sweep()
        assert await desk.end(1) == await desk.end(second) == ABANDONED
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    assert "OperationalError" in logged and WORDS not in logged


async def test_waiting_actor_gets_a_task_after_start(desk, monkeypatch):
    """Also one whose wake was lost. After the shutdown a wake starts nothing."""
    await desk.receive()
    async with controller(desk, monkeypatch) as sweep:
        await desk.finish()
        assert await desk.end(1) == DELIVERED
        await desk.receive()
        signals.wake_worker(ACTOR)
        await desk.finish()
        assert await desk.end(2) == DELIVERED
        await desk.receive()
        await sweep()
        await desk.finish()
        assert await desk.end(3) == DELIVERED
    signals.wake_worker(ACTOR)
    assert desk.worker._tasks == set()


@pytest.mark.parametrize("hangs", [False, True])
async def test_shutdown_ends_a_running_delivery(desk, monkeypatch, caplog, hangs):
    """An end that takes too long does not hold the shutdown, and it is not stopped in the middle."""
    await desk.receive()
    desk.terminal.at["read", 3] = pasted = Barrier()
    ending, end_delivery = Barrier(), worker.end_delivery

    async def slow_end(*args, **kwargs):
        await ending()
        return await end_delivery(*args, **kwargs)

    if hangs:
        monkeypatch.setattr(worker, "end_delivery", slow_end)
    async with asyncio.timeout(30):
        async with controller(desk, monkeypatch):
            await pasted.reached.wait()
            left = set(desk.worker._tasks)
            if hangs:
                monkeypatch.setattr(worker, "_STOP_LIMIT", timedelta(seconds=0.1))
        assert [task.done() for task in left] == [not hangs]
        assert ("Chat message 1: its end is left to the next start" in caplog.messages) == hangs
        ending.go.set()
        await asyncio.wait(left)
    assert await desk.end() == ABANDONED and "Enter" not in desk.terminal.steps


@pytest.mark.parametrize(("test_instance", "tokens", "expected"), [
    (False, ("xapp-invented", "xoxb-invented"), ["start slack", "socket", "socket stops", "stop"]),
    (False, ("xapp-invented", ""), ["start nothing", "stop"]), (True, ("xapp-invented", "xoxb-invented"), []),
], ids=["slack", "no slack", "test instance"])
async def test_chat_starts_before_the_socket(sessions, monkeypatch, test_instance, tokens, expected):
    """The sender has its adapters before ``recover``, and the socket starts after it. A test instance has neither."""
    from app import main
    from app.services import provider_upgrade
    from app.services.cc_bridge import pty_relay

    calls = []

    @asynccontextmanager
    async def observe(factory, adapters):
        assert factory is sessions
        calls.append(f"start {' '.join(adapters) or 'nothing'}")
        yield
        calls.append("stop")

    @asynccontextmanager
    async def socket(self, factory):
        assert factory is sessions
        calls.append("socket")
        yield
        calls.append("socket stops")

    monkeypatch.setattr(main.SlackChannel, "running", socket)
    for name, token in zip(("slack_app_token", "slack_bot_token"), tokens):
        monkeypatch.setattr(main.settings, name, token)
    monkeypatch.setattr(main.settings, "test_instance", test_instance)
    monkeypatch.setattr(main, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(main, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(main, "GithubRateLimitHistory", lambda _: SimpleNamespace(
        install_on_startup=nullcontext, marker_id=None, close=AsyncMock()))
    for component in ("memory_diagnostics", "reconcile_supervisor_sessions", "installation_runner_lifespan",
                      "revocation_sweep", "campaign_finish_poller"):
        monkeypatch.setattr(main, component, lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(main, "campaign_reading_job", SimpleNamespace(poller=nullcontext))
    for component in ("host_levels", "time_away"):
        monkeypatch.setattr(main, component, SimpleNamespace(running=nullcontext))
    # The real reader of the host asks tmux for the agents when it knows their user, so it must not start here (#3744).
    monkeypatch.setattr(main.host_reader, "running", Mock(side_effect=AssertionError("The real host reader started")))
    for name in ("github_dispatch_scheduler", "test_instance_campaign_poller"):
        monkeypatch.setattr(main, name, SimpleNamespace(start=AsyncMock(), shutdown=AsyncMock()))
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "stop_live_snapshot_reads", AsyncMock())
    monkeypatch.setattr(main.agent_bridge_attachment_service, "cleanup_expired", AsyncMock())
    monkeypatch.setattr(provider_upgrade, "upgrade_providers", AsyncMock())
    monkeypatch.setattr(pty_relay, "cleanup_orphaned_relays", lambda: None)
    monkeypatch.setattr(pty_relay, "close_all_relays", AsyncMock())
    monkeypatch.setattr(main, "conversation_lifespan", observe)
    async with main.lifespan(main.app):
        assert calls == expected[:len(expected) // 2]
    assert calls == expected
