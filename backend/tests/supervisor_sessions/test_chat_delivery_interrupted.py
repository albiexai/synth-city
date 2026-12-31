"""A chat delivery that something interrupts, stopped by a barrier at each of its steps (CV-R4c, #2747)."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.models.database import SupervisorWriterReservation as Reservation
from app.services.supervisor_sessions import chat_delivery, writer
from app.services.supervisor_sessions.chat_delivery import stopped
from tests.supervisor_sessions.test_chat_delivery import (
    DELIVERED, PERMISSION, chat as chat, clean_up_limit, layout as layout, operation_limit)
from tests.supervisor_sessions.test_writer_reservation import env as env, rows, take

pytestmark = pytest.mark.asyncio

# Every await of one delivery, in order. A stop is directly before the step takes effect. "answer" is after it, before
# the operation hears of it. The database steps are named by what they do.
OWN = ["held 1", "read 1", "acquire 1", "reserve 1", "read 2", "recheck 1", "live 1", "paste 1", "paste answer 1",
       "read 3", "read 4", "recheck 2", "live 2", "read 5", "Enter 1", "Enter answer 1", "read 6", "release 1"]
BORROWED = [step for step in OWN if step not in ("acquire 1", "release 1")]
REASONS = {"link": "link_removed", "team": "team_lost", "user": "user_removed", "expiry": "expired"}
CANCELS = ("link", "team", "user")  # These set a cancel request on the message. Expiry does not.


def row_end(outcome, event):
    """The delivery rules for a message in ``delivering``. One that was not reserved stays as it is."""
    if outcome == "not_written":
        return "failed" if event in CANCELS else "waiting"
    return {"wait": "waiting", "delivered": "delivered", "unclear": "may_not_have_arrived"}[outcome]


def expected_end(event, stop, steps):
    """The last stop at which the event still leaves the message unreserved, unwritten or unproven."""
    unreserved, unwritten, unproven = {
        "pane": ("read 1", "read 2", "read 6"), "cancel": ("acquire 1", "live 1", "release 1"),
        "emergency": ("acquire 1" if steps is OWN else "held 1", "live 1", "live 2"),
    }.get(event, (None, "recheck 1", "recheck 2"))
    at = OWN.index(stop)
    if unreserved and at <= OWN.index(unreserved):
        return "waiting"
    if at <= OWN.index(unwritten):
        return "failed" if event in CANCELS else "waiting"
    return "may_not_have_arrived" if at <= OWN.index(unproven) else "delivered"


class Barrier:
    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.go.wait()


@pytest_asyncio.fixture
async def stage(chat, monkeypatch):  # noqa: F811
    """The delivery of test_chat_delivery.py, which can also stop in the database and before an answer."""
    terminal, buffers, tmux_run = chat.terminal, set(), chat.terminal.run
    ended = SimpleNamespace(reason=None)

    async def run(*args, stdin=None):
        if args[0] == "delete-buffer":
            await terminal.step("delete")
        code, output = await tmux_run(*args, stdin=stdin)
        if args[0] == "load-buffer":
            buffers.add(args[2])
        elif args[0] == "delete-buffer":
            buffers.discard(args[2])
        elif terminal.steps[-1] in ("paste", "Enter") and b"REFUSED" not in output:
            if terminal.steps[-1] == "paste":
                buffers.clear()
            await terminal.step(f"{terminal.steps[-1]} answer")
        return code, output

    def deliver(names=("held", "acquire", "live", "live", "release")):
        order = iter(names)

        @asynccontextmanager
        async def sessions():
            await terminal.step(next(order, "later"))
            async with chat.env.sessions() as db:
                yield db

        async def recheck():
            await terminal.step("recheck")
            return ended.reason

        monkeypatch.setattr(chat.hub, "_session_factory", sessions)
        return asyncio.create_task(chat.hub.deliver_chat(
            provider="claude-code", holder_ref="chat-1", reserve=lambda: terminal.step("reserve"), recheck=recheck,
            progress=chat.progress))

    monkeypatch.setattr(terminal, "run", run)
    yield SimpleNamespace(**vars(chat), buffers=buffers, ended=ended, start=deliver)


async def lose(stage, event):
    if event in REASONS:
        stage.ended.reason = REASONS[event]
    elif event == "pane":
        stage.terminal.at_step(None, pane_pid=999)
        stage.terminal.at[None]()
    else:  # Although the delivery stands still. The limit only ends a hang.
        await asyncio.wait_for(take(stage.env, "emergency", kind="emergency", at=datetime.utcnow()), 10)


@pytest.mark.parametrize("event", [*REASONS, "pane", "emergency", "cancel"])
@pytest.mark.parametrize(("steps", "stop"), [(OWN, stop) for stop in OWN] + [(BORROWED, stop) for stop in BORROWED],
                         ids=[f"own-{stop}" for stop in OWN] + [f"borrowed-{stop}" for stop in BORROWED])
async def test_interrupted_at_every_step(stage, monkeypatch, steps, stop, event):
    operation_limit(monkeypatch)  # A delivery that stands still must not end by itself.
    borrowed, barrier = steps is BORROWED, Barrier()
    owner = await stage.owner() if borrowed else None
    name, count = stop.rsplit(" ", 1)
    stage.terminal.at.setdefault((name, int(count)), None)
    before = stage.terminal.at[name, int(count)]

    async def wait():
        await barrier()
        return before and before()

    stage.terminal.at[name, int(count)] = wait
    delivery = stage.start(("held", "live", "live") if borrowed else ("held", "acquire", "live", "live", "release"))
    await asyncio.wait_for(barrier.reached.wait(), 5)
    if event == "cancel":
        delivery.cancel()
    else:
        await lose(stage, event)
    if event == "emergency":
        assert not delivery.done()  # The takeover did not wait for it.
    barrier.go.set()
    if event == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(delivery, 5)
        result = stopped(stage.progress, "cancelled")
    else:
        result = await asyncio.wait_for(delivery, 5)

    end = expected_end(event, stop, steps)
    assert row_end(result.outcome, event) == end
    # A cancelled paste, or one into another pane, does not take effect later either.
    if end in ("waiting", "failed") or event in ("cancel", "pane") and OWN.index(stop) <= OWN.index("paste 1"):
        assert "paste answer" not in stage.terminal.steps  # No byte reached the pane.
    pressed = end == "delivered" or OWN.index(stop) > OWN.index("Enter 1")
    assert stage.terminal.steps.count("Enter answer") == pressed
    assert stage.buffers == set() and not stage.hub._lock.locked()
    left = await rows(stage.env)
    assert not left.pop("chat-1", (False,))[0]
    taken_over, gone = event == "emergency", event == "pane" and end != "delivered"
    assert left.pop("emergency", None) == ((True, None) if taken_over else None)
    owner_now = (False, "break_glass") if taken_over else (False, "session_ended") if gone else (True, None)
    assert left == ({"owner": owner_now} if borrowed else {})
    if borrowed:
        async with stage.env.sessions() as db:
            assert (await db.get(Reservation, owner.id)).heartbeat_at == owner.heartbeat_at


@pytest.mark.parametrize("where", ["before the commit", "after the commit"])
async def test_cancelled_while_acquiring_leaves_no_reservation(stage, monkeypatch, where):
    """The clean-up waits for the reservation that is being taken. Its row can appear after the cancellation."""
    barrier, order, acquire, release = Barrier(), [], writer.acquire, writer.release_ref

    async def slow_acquire(db, **values):
        commit = db.commit

        async def slow_commit():
            if where == "before the commit":
                await barrier()
            await commit()
            order.append("taken")

        db.commit = slow_commit
        taken = await acquire(db, **values)
        if where == "after the commit":
            await barrier()
        return taken

    async def noted_release(*args, **values):
        order.append("released")
        await release(*args, **values)

    monkeypatch.setattr(writer, "acquire", slow_acquire)
    monkeypatch.setattr(writer, "release_ref", noted_release)
    delivery = stage.start()
    await asyncio.wait_for(barrier.reached.wait(), 5)
    delivery.cancel()
    await asyncio.wait({delivery}, timeout=0.05)
    assert not delivery.done() and "released" not in order
    barrier.go.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(delivery, 5)
    assert order == ["taken", "released"] and await rows(stage.env) == {"chat-1": (False, "done")}
    assert stopped(stage.progress, "cancelled").outcome == "wait"


@pytest.mark.parametrize(("step", "outcome"), [(("read", 2), "not_written"), (("read", 3), "unclear")])
async def test_prompt_answer_releases_the_reservation(stage, step, outcome):
    stage.terminal.at_step(step, show=PERMISSION)
    result = await stage.start()
    assert (result.outcome, result.reason) == (outcome, "prompt_permission")
    assert await rows(stage.env) == {"chat-1": (False, "done")}


@pytest.mark.parametrize("ends", ["delivered", "cancelled"])
async def test_borrowed_reservation_is_not_released(stage, monkeypatch, ends):
    released, barrier = [], Barrier()
    await stage.owner()
    monkeypatch.setattr(writer, "release_ref", lambda *args, **values: released.append(values))
    if ends == "cancelled":
        stage.terminal.at["read", 3] = barrier
    delivery = stage.start(("held", "live", "live"))
    if ends == "cancelled":
        await asyncio.wait_for(barrier.reached.wait(), 5)
        delivery.cancel()
    await asyncio.wait({delivery}, timeout=5)
    assert delivery.done() and released == [] and await rows(stage.env) == {"owner": (True, None)}


async def test_tmux_timeout_during_paste_is_unclear(stage, monkeypatch):
    """tmux does not answer. Its process is stopped, but the pane may have received the text."""
    stage.terminal.at["paste answer", 1] = operation_limit(monkeypatch).block
    result = await asyncio.wait_for(stage.start(), 5)
    assert (result.outcome, result.reason) == ("unclear", "timeout") and "Enter" not in stage.terminal.steps
    assert stage.terminal.calls[-1][0][0] == "delete-buffer"
    assert await rows(stage.env) == {"chat-1": (False, "done")}


@pytest.mark.parametrize("ends", ["delivered", "cancelled", "cancelled again"])
async def test_clean_up_ends_after_two_seconds(stage, monkeypatch, caplog, ends):
    """The database hangs. The work stops at the limit, and the reservation ends by its own time."""
    barrier, halted = Barrier(), []
    clean_up_limit(monkeypatch, 0.2, barrier.reached)

    async def hang():
        try:
            await barrier()
        finally:
            halted.append(True)

    stage.terminal.at["release", 1] = hang
    stop = Barrier()
    if ends != "delivered":
        stage.terminal.at["read", 6] = stop
    delivery = stage.start()
    if ends != "delivered":
        await asyncio.wait_for(stop.reached.wait(), 5)
        delivery.cancel()
    await asyncio.wait_for(barrier.reached.wait(), 5)
    if ends == "cancelled again":
        delivery.cancel()
        await asyncio.wait({delivery}, timeout=0.05)
        assert not delivery.done() and halted == []
    ended, _ = await asyncio.wait({delivery}, timeout=5)
    barrier.go.set()  # Without the limit, the test then fails and does not hang.
    assert ended
    assert (delivery.result() == DELIVERED) if ends == "delivered" else delivery.cancelled()
    await asyncio.sleep(0)
    assert halted == [True] and not stage.hub._lock.locked() and "release" in caplog.text
    assert await rows(stage.env) == {"chat-1": (True, None)}
    await take(stage.env, "owner", at=datetime.utcnow() + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 1))
    assert await rows(stage.env) == {"chat-1": (False, "timeout"), "owner": (True, None)}



async def test_failed_clean_up_keeps_a_proven_delivery(stage, monkeypatch, caplog):
    async def fail(*args, **values):
        raise RuntimeError("private words")

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(writer, "release_ref", fail)
    assert await stage.start() == DELIVERED
    assert "RuntimeError" in caplog.text and "private words" not in caplog.text


@pytest.mark.parametrize("stopped_by", ["cancellation", "limit"])
@pytest.mark.parametrize("paste", ["refused", "timed out"])
async def test_deletion_of_the_buffer_is_not_cut_off(stage, monkeypatch, paste, stopped_by):
    """The paste has already failed and deletes its buffer when the delivery is stopped."""
    async def no_answer():
        raise TimeoutError

    deleting, cleaning = Barrier(), Barrier()
    stage.terminal.at_step(("paste", 1), pane_in_mode=1)
    if paste == "timed out":
        stage.terminal.at["paste", 1] = no_answer
    stage.terminal.at.update({("delete", 1): deleting, ("release", 1): cleaning})
    limit = operation_limit(monkeypatch)
    delivery = stage.start(("held", "acquire", "live", "release"))
    await asyncio.wait_for(deleting.reached.wait(), 5)
    if stopped_by == "cancellation":
        delivery.cancel()
    else:
        limit.end()
    await asyncio.wait_for(cleaning.reached.wait(), 5)
    deleting.go.set()
    cleaning.go.set()
    await asyncio.wait({delivery}, timeout=5)
    assert delivery.done() and stage.buffers == set() and stage.progress.paste_started
    assert "Enter" not in stage.terminal.steps and await rows(stage.env) == {"chat-1": (False, "done")}


async def test_hanging_paste_does_not_hold_up_the_release(stage, monkeypatch):
    """The two parts of the clean-up run side by side. Here tmux never answers, also not to the deletion."""
    run, silence = stage.terminal.run, Barrier()

    async def silent(*args, stdin=None):
        if args[0] == "delete-buffer":
            await silence()
        return await run(*args, stdin=stdin)

    released, release_ref = asyncio.Event(), writer.release_ref

    async def release(*args, **values):
        await release_ref(*args, **values)
        released.set()

    monkeypatch.setattr(writer, "release_ref", release)
    clean_up_limit(monkeypatch, 0.5, released)  # it ends the deletion only after the release
    monkeypatch.setattr(stage.terminal, "run", silent)
    stage.terminal.at["paste", 1] = operation_limit(monkeypatch).block
    delivery = stage.start()
    ended, _ = await asyncio.wait({delivery}, timeout=10)
    silence.go.set()
    assert ended and (delivery.result().outcome, delivery.result().reason) == ("unclear", "timeout")
    assert await rows(stage.env) == {"chat-1": (False, "done")}


async def test_emergency_takeover_does_not_wait_for_a_delivery(stage, monkeypatch):
    """The reservation is taken over at once. The keystrokes wait for the lock and come after the delivery."""
    operation_limit(monkeypatch)
    barrier = Barrier()
    stage.terminal.at["paste", 1] = barrier
    delivery = stage.start()
    await asyncio.wait_for(barrier.reached.wait(), 5)
    taken = await asyncio.wait_for(take(stage.env, "emergency", kind="emergency", at=datetime.utcnow()), 10)
    assert taken.displaced == ("chat-1",) and not delivery.done()
    typed = asyncio.create_task(stage.hub.write(taken.reservation, [("key", "Up")], still_typing=None))
    while not stage.hub._lock._waiters:
        await asyncio.sleep(0)
    assert "Up" not in stage.terminal.steps
    barrier.go.set()
    result = await asyncio.wait_for(delivery, 5)
    await asyncio.wait_for(typed, 5)
    assert (result.outcome, result.detail) == ("unclear", "writer_lost")
    assert "Enter" not in stage.terminal.steps and stage.terminal.steps[-1] == "Up"
    assert await rows(stage.env) == {"chat-1": (False, "break_glass"), "emergency": (True, None)}
