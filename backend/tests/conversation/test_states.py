"""Which state follows which in a conversation, and how a delivery ends (v4.7, #2934)."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.sql.dml import Update

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import states, store
from tests.conversation.conftest import NOW

pytestmark = pytest.mark.asyncio

LATER, SENT = NOW + timedelta(minutes=2), NOW - timedelta(minutes=1)
YES, REQUEST, OTHER_REQUEST = 1, 2, 3  # message ids

# The delivery rules of the plan, written out again. Only ``end_delivery`` makes the moves of ENDS.
MOVES = {
    ConversationMessage: {
        "waiting": {"delivering", "failed", "expired"}, "delivering": set(), "delivered": {"answered"},
        "may_not_have_arrived": {"answered"}, "answered": set(), "failed": set(), "expired": set(),
        "queued": {"sent", "failed"}, "sent": set()},
    ConversationConfirmation: {
        "sending": {"open", "cancelled"}, "open": {"reserved", "cancelled"}, "reserved": {"cancelled"},
        "confirmed": {"claimed", "cancelled"}, "claimed": set(), "cancelled": set()},
    ConversationPart: {
        "waiting": {"sending", "failed"}, "sending": {"sent", "waiting", "failed"}, "sent": set(), "failed": set()},
}
# (delivered, paste started, cancel requested): the message, its confirmation, and why that one was cancelled
ENDS = {
    (False, False, False): ("waiting", "open", None),
    (False, False, True): ("failed", "cancelled", "edited"),
    (False, True, False): ("may_not_have_arrived", "cancelled", "may_not_have_arrived"),
    (False, True, True): ("may_not_have_arrived", "cancelled", "edited"),
    (True, True, False): ("delivered", "confirmed", None),
    (True, True, True): ("delivered", "cancelled", "edited"),
}


async def seed(sessions, *, message="delivering", confirmation="reserved", cancelled=False):
    """A "yes", the request that it answers, and a request of the other chat that another "yes" answers."""
    async with sessions.begin() as db:
        links = [await db.get(ConversationLink, number) for number in (1, 2)]
        yes = {"direction": "in", "speaker": "owner", "kind": "text", "now": NOW, "sent_at": SENT}
        ask = {"direction": "out", "speaker": "supervisor", "kind": "confirmation_request", "state": "sent", "now": NOW}
        await store.add_message(db, links[0], state=message, **yes, **(
            {"cancel_requested_at": NOW, "cancel_reason": "edited"} if cancelled else {}))
        await store.add_message(db, links[0], **ask)
        await store.add_message(db, links[1], **ask)
        other = await store.add_message(db, links[1], state="delivering", **yes)
        db.add_all([
            ConversationConfirmation(id=1, message_id=REQUEST, state=confirmation, action="a", target="t",
                                     created_at=NOW, answer_message_id=YES),
            ConversationConfirmation(id=2, message_id=OTHER_REQUEST, state="reserved", action="a", target="t",
                                     created_at=NOW, answer_message_id=other.id),
            ConversationPart(id=1, message_id=REQUEST, part_no=1, start=0, end=1, state="waiting", created_at=NOW)])


async def pair(sessions):
    """The states of the "yes" and of its confirmation, as another session sees them."""
    async with sessions() as db:
        return (await db.scalar(select(ConversationMessage.state).where(ConversationMessage.id == YES)),
                await db.scalar(select(ConversationConfirmation.state).where(ConversationConfirmation.id == 1)))


@pytest.mark.parametrize("kind", MOVES, ids=lambda kind: kind.__name__)
async def test_each_row_of_the_rules_table(sessions, kind):
    """Every pair of states: a move of the table is made and noted, and any other one raises and changes nothing."""
    await seed(sessions)
    async with sessions() as db:
        for from_ in MOVES[kind]:
            for to in MOVES[kind]:
                await db.rollback()
                await db.execute(update(kind).where(kind.id == 1).values(state=from_))
                if to not in MOVES[kind][from_]:
                    with pytest.raises(states.IllegalMove):
                        await states.move(db, kind, 1, from_=from_, to=to, now=LATER)
                    assert await db.scalar(select(kind.state).where(kind.id == 1)) == from_
                    continue
                assert await states.move(db, kind, 1, from_=from_, to=to, reason="why", now=LATER), (from_, to)
                row = await db.get_one(kind, 1, populate_existing=True)
                assert row.state == to
                if kind is ConversationMessage:
                    assert (row.state_reason, row.state_changed_at) == ("why", LATER)
                elif kind is ConversationPart:
                    assert row.failure_code == ("why" if to == "failed" else None)
                else:
                    assert (row.cancelled_at, row.cancel_reason) == (
                        (LATER, "why") if to == "cancelled" else (None, None))
                    assert row.claimed_at == (LATER if to == "claimed" else None)


@pytest.mark.parametrize("kind, from_, to", [
    (ConversationMessage, "delivering", "waiting"),
    (ConversationMessage, "delivering", "delivered"),
    (ConversationConfirmation, "reserved", "confirmed"),
    (ConversationConfirmation, "reserved", "open"),
    (ConversationMessage, "no such state", "failed"),
])
async def test_illegal_moves_raise(kind, from_, to):
    """Before any use of the database. What only ``end_delivery`` may do is refused here too."""
    with pytest.raises(states.IllegalMove):
        await states.move(None, kind, 1, from_=from_, to=to, now=LATER)


async def test_move_loses_when_the_state_changed(sessions):
    """An edit commits directly before the write that would start the delivery."""
    await seed(sessions, message="waiting")
    ready, go = asyncio.Event(), asyncio.Event()
    async with asyncio.timeout(20), sessions() as worker:
        # The worker knows the row from before. A lost move must not change what it holds.
        known = await worker.get_one(ConversationMessage, YES)
        await worker.commit()
        execute = worker.execute

        async def held(statement, *args, **options):
            if isinstance(statement, Update):
                ready.set()
                await go.wait()
            return await execute(statement, *args, **options)

        worker.execute = held
        start = asyncio.create_task(
            states.move(worker, ConversationMessage, YES, from_="waiting", to="delivering", now=LATER))
        await ready.wait()
        async with sessions.begin() as db:
            assert await states.move(
                db, ConversationMessage, YES, from_="waiting", to="failed", reason="edited", now=NOW)
        go.set()
        assert await start is False
        assert known.state == "waiting"
        await worker.commit()
    async with sessions() as db:
        row = await db.get_one(ConversationMessage, YES)
        assert (row.state, row.state_reason, row.state_changed_at) == ("failed", "edited", NOW)


@pytest.mark.parametrize("delivered, paste_started, cancelled", ENDS)
async def test_each_end_of_a_delivery(sessions, delivered, paste_started, cancelled):
    """The message and its own confirmation move together. Nobody sees one without the other."""
    await seed(sessions, cancelled=cancelled)
    message, confirmation, why = ENDS[delivered, paste_started, cancelled]
    async with sessions() as db:
        for finish in (db.rollback, db.commit):
            assert await states.end_delivery(
                db, YES, delivered=delivered, paste_started=paste_started, now=LATER) == message
            assert await pair(sessions) == ("delivering", "reserved")
            await finish()
    assert await pair(sessions) == (message, confirmation)
    async with sessions() as db:
        row = await db.get_one(ConversationMessage, YES)
        assert (row.state_reason, row.state_changed_at) == ("edited" if message == "failed" else None, LATER)
        own, other = await db.get_one(ConversationConfirmation, 1), await db.get_one(ConversationConfirmation, 2)
        assert (own.cancel_reason, own.cancelled_at) == (why, LATER if why else None)
        assert own.confirmed_at == (SENT if confirmation == "confirmed" else None)  # the time of the "yes"
        assert own.answer_message_id == (None if confirmation == "open" else YES)
        assert other.state == "reserved"


async def end_after(sessions, monkeypatch, first, **report):
    """End the delivery of the "yes", but let ``first`` commit directly before the lock is taken."""
    ready, go, lock = asyncio.Event(), asyncio.Event(), states.serialize_policy_write
    async with asyncio.timeout(20), sessions() as worker:
        async def held(db):
            if db is worker:
                ready.set()
                await go.wait()
            await lock(db)

        monkeypatch.setattr(states, "serialize_policy_write", held)
        end = asyncio.create_task(states.end_delivery(worker, YES, now=LATER, **report))
        await ready.wait()
        async with sessions.begin() as db:
            await first(db)
        go.set()
        state = await end
        await worker.commit()
    return state


async def test_cancelled_delivery_never_waits_again(sessions, monkeypatch):
    """The owner edits the message in the last moment before its delivery ends."""
    await seed(sessions)

    async def cancel(db):
        await db.execute(update(ConversationMessage).where(ConversationMessage.id == YES).values(
            cancel_requested_at=NOW, cancel_reason="edited"))

    assert await end_after(sessions, monkeypatch, cancel, delivered=False, paste_started=False) == "failed"
    assert await pair(sessions) == ("failed", "cancelled")


async def test_started_paste_never_waits_again(sessions, monkeypatch):
    """The sweep was first. A worker that reports late, and that knows of no paste, changes nothing."""
    await seed(sessions)

    async def sweep(db):
        assert await states.end_delivery(
            db, YES, delivered=False, paste_started=True, now=NOW) == "may_not_have_arrived"

    assert await end_after(
        sessions, monkeypatch, sweep, delivered=False, paste_started=False) == "may_not_have_arrived"
    assert await pair(sessions) == ("may_not_have_arrived", "cancelled")
    async with sessions() as db:
        assert (await db.get_one(ConversationMessage, YES)).state_changed_at == NOW


async def test_cancelled_confirmation_is_not_confirmed(sessions):
    """A newer request cancelled this one during the delivery. The "yes" arrives as an ordinary text."""
    await seed(sessions, confirmation="cancelled")
    async with sessions.begin() as db:
        assert await states.end_delivery(db, YES, delivered=True, paste_started=True, now=LATER) == "delivered"
    assert await pair(sessions) == ("delivered", "cancelled")


async def test_delivered_without_a_paste_writes_nothing(sessions):
    await seed(sessions)
    async with sessions.begin() as db:
        with pytest.raises(ValueError):
            await states.end_delivery(db, YES, delivered=True, paste_started=False, now=LATER)
    assert await pair(sessions) == ("delivering", "reserved")
