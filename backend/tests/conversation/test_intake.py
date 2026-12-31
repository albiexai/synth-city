"""What a channel hands over is stored once, in order, and never becomes an instruction by mistake (v4.7, #2749)."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from functools import partial

import pytest
import pytest_asyncio
from sqlalchemy import update

from app.models.database import (
    ConversationConfirmation, ConversationLink, ConversationLinkCode, ConversationMessage,
)
from app.services.conversation import intake, limits, links, signals, store
from app.services.conversation.intake import InboundEvent
from tests.conversation.conftest import ACTOR, NOW, link
from tests.conversation.test_links import IDLE_ACTOR, change, live, new_code, rows
from tests.conversation.test_links import factory as factory

pytestmark = pytest.mark.asyncio

WORDS = "synthetic words of the owner"
SECOND, MINUTE = timedelta(seconds=1), timedelta(minutes=1)
WHATSAPP = {"channel": "whatsapp", "account_key": "W1", "chat_key": "C1", "sender_key": "P1", "sender_alt_key": "L1"}


@pytest_asyncio.fixture
async def chats(factory):  # noqa: F811
    """Slack chat D1 and WhatsApp chat C1 are linked to the same working Supervisor."""
    async with factory.begin() as db:
        db.add_all([link(101, chat_key="D1"), link(102, **WHATSAPP)])
    return factory


@pytest.fixture
def woken(monkeypatch):
    actors = []
    monkeypatch.setitem(signals._wake, "worker", actors.append)
    return actors


def message(number=1, text=WORDS, **columns) -> InboundEvent:
    return InboundEvent(**{
        "channel": "slack", "account_key": "T1:A1", "chat_key": "D1", "sender_key": "U1", "sender_alt_key": None,
        "external_message_id": f"1.{number}", "sent_at": NOW, "content_kind": "text", "entry_method": "typed",
        "text": text, **columns})


async def take(sessions, *events, now=NOW) -> list[str]:
    results = []
    for event in events:
        async with sessions() as db:  # it ends without a commit of its own
            results.append(await intake.receive(db, event, now=now))
    return results


async def edit(sessions, event, change="edited", now=NOW):
    async with sessions() as db:
        await intake.changed(db, event, change=change, now=now)


async def inbound(sessions):
    return [row for row in await rows(sessions, ConversationMessage) if row.direction == "in"]


async def states(sessions):
    return [(row.state, row.state_reason) for row in await inbound(sessions)]


async def told(sessions) -> list[str]:
    """The first words of each notice."""
    return [row.body[12:27] for row in await rows(sessions, ConversationMessage) if row.kind == "notice"]


# The first words of the notice for each way that the owner takes a waiting message back.
TAKEN_BACK = {"edited": "You changed the", "deleted": "You deleted the"}


async def set_state(sessions, **values):
    await change(sessions, update(ConversationMessage).where(ConversationMessage.direction == "in").values(**values))


async def test_stored_before_it_returns(chats, woken):
    assert await take(chats, message(sender_alt_key="L9")) == ["stored"]
    [row] = await inbound(chats)
    assert (row.link_id, row.actor_id, row.speaker, row.kind, row.state, row.body) == (
        101, ACTOR, "owner", "text", "waiting", WORDS)
    assert (row.sent_at, row.received_at, row.expires_at) == (NOW, NOW, NOW + limits.MESSAGE_EXPIRY)
    assert (row.content_kind, row.entry_method, row.forwarded, row.edited) == ("text", "typed", False, False)
    assert await told(chats) == [] and woken == [ACTOR]
    assert WORDS not in repr(message())


async def test_repeat_is_one_row_and_no_notice(chats, woken):
    picture = message(2, content_kind="file")
    assert await take(chats, message(), message(), picture, picture) == ["stored", "repeated"] * 2
    assert len(await inbound(chats)) == 2 and len(await told(chats)) == 1 and woken == [ACTOR] * 2


@pytest.mark.parametrize("columns", [{"sender_key": "U2"}, {"sender_key": "U2", "sender_alt_key": "U3"}])
async def test_other_sender_in_a_linked_chat_is_ignored(chats, woken, columns):
    assert await take(chats, message(**columns), message(2, await new_code(chats), **columns)) == ["ignored"] * 2
    later = NOW + SECOND
    await edit(chats, message(3, await new_code(chats, now=later), **columns), now=later)
    assert await rows(chats, ConversationMessage) == [] == woken and not links._attempts
    assert [code.cancelled_at for code in await rows(chats, ConversationLinkCode)] == [NOW, later]
    assert len(await live(chats)) == 2
    both = {**WHATSAPP, "sender_key": "L1", "sender_alt_key": "P1"}
    assert await take(chats, message(**both), message(2, **{**both, "sender_alt_key": None})) == ["stored"] * 2


async def test_unlinked_sender_gets_nothing(chats, woken):
    """An answer would tell a stranger that the factory is there."""
    stranger = message(chat_key="D9")
    assert await take(chats, stranger, replace(stranger, text="link-22222222")) == ["ignored"] * 2
    for change_ in ("edited", "deleted"):
        await edit(chats, stranger, change_)
    await change(chats, update(ConversationLink).where(ConversationLink.id == 101).values(removed_at=NOW))
    assert await take(chats, message()) == ["ignored"]
    assert await rows(chats, ConversationMessage) == [] == woken


@pytest.mark.parametrize("columns, reason, notice", [
    ({"content_kind": "file"}, "not_text", "Only typed text"), ({"text": None}, "not_text", "Only typed text"),
    ({"text": " \n"}, "not_text", "Only typed text"),
    ({"text": "x" * 4_001}, "too_long", "Your message is"), ({"text": "x" * 4_000}, None, None),
])
async def test_media_row_has_no_body(chats, columns, reason, notice):
    assert await take(chats, message(**columns)) == ["stored"]
    [row] = await inbound(chats)
    assert (row.state, row.state_reason, row.body is None) == (
        ("failed", reason, True) if reason else ("waiting", None, False))
    assert await told(chats) == [notice] * bool(notice)


@pytest.mark.parametrize("columns", [{}, {"content_kind": "file", "text": None}])
async def test_forwarded_is_not_queued(chats, columns):
    assert await take(chats, message(forwarded=True, **columns)) == ["stored"]
    [row] = await inbound(chats)
    assert (row.state, row.state_reason, row.body, row.forwarded) == ("failed", "forwarded", None, True)
    [notice] = [row for row in await rows(chats, ConversationMessage) if row.kind == "notice"]
    assert notice.body == "Synth City: Forwarded messages are not delivered. Send the message as new text instead."


async def test_twenty_first_message_is_refused_and_older_ones_stay(chats):
    """The queue is the Supervisor's, over all its chats. A message that has expired does not wait any more."""
    await take(chats, message(0, sent_at=NOW - timedelta(minutes=19)))
    for number in range(1, 21):
        await take(chats, message(number, **(WHATSAPP if number % 2 else {})), now=NOW + MINUTE)
    assert await take(chats, message(21), now=NOW + 2 * MINUTE) == ["stored"]
    assert await states(chats) == [("waiting", None)] * 21 + [("failed", "queue_full")]
    assert (await inbound(chats))[-1].body is None and await told(chats) == ["20 messages alr"]


@pytest.mark.parametrize("limit, window", [(10, MINUTE), (60, timedelta(hours=1))])
async def test_rate_limit(chats, limit, window):
    """Only accepted messages of this chat count, by the time of receipt."""
    step = window / (limit + 5)
    for number in range(limit):
        await take(chats, message(number, sent_at=NOW + number * step), now=NOW + number * step)
        await set_state(chats, state="delivered")
    last = NOW + window - SECOND
    late = [message(100 + number, sent_at=last) for number in range(3)]
    await take(chats, *late, now=last)
    assert (await states(chats))[-3:] == [("failed", "rate")] * 3
    assert await told(chats) == ["This chat takes"] * 3 and (await inbound(chats))[-1].body is None
    await take(chats, message(200, sent_at=last, **WHATSAPP), now=last)
    await take(chats, message(201, sent_at=last + SECOND), now=last + SECOND)
    assert (await states(chats))[-2:] == [("waiting", None)] * 2


@pytest.mark.parametrize("age, state", [
    (limits.MESSAGE_EXPIRY, "expired"), (limits.MESSAGE_EXPIRY - SECOND, "waiting")])
async def test_old_message_is_expired_at_once(chats, age, state):
    assert await take(chats, message(sent_at=NOW - age)) == ["stored"]
    [row] = await inbound(chats)
    assert (row.state, row.body) == (state, None if state == "expired" else WORDS)
    assert await told(chats) == ["Your message wa"] * (state == "expired")


@pytest.mark.parametrize("ahead, corrected", [(2 * MINUTE, False), (2 * MINUTE + SECOND, True)])
async def test_future_time_is_corrected(chats, ahead, corrected):
    await take(chats, message(sent_at=NOW + ahead))
    [row] = await inbound(chats)
    sent_at = NOW if corrected else NOW + ahead
    assert (row.sent_at, row.expires_at) == (sent_at, sent_at + limits.MESSAGE_EXPIRY)


@pytest.mark.parametrize("how", ["edited", "deleted"])
async def test_edit_before_delivery_cancels(chats, woken, how):
    await take(chats, message(), message(2))
    for _ in range(2):
        await edit(chats, message(text="other words"), how)
    assert await states(chats) == [("failed", how), ("waiting", None)]
    assert await told(chats) == [TAKEN_BACK[how]] and woken == [ACTOR] * 3


async def test_edit_during_delivery_asks_to_cancel(chats, woken):
    """The first request stays. The worker ends the delivery and tells the owner."""
    await take(chats, message())
    await set_state(chats, state="delivering")
    await edit(chats, message(), "edited")
    await edit(chats, message(), "deleted", now=NOW + SECOND)
    [row] = await inbound(chats)
    assert (row.state, row.cancel_requested_at, row.cancel_reason) == ("delivering", NOW, "edited")
    assert await told(chats) == [] and woken == [ACTOR] * 2


@pytest.mark.parametrize("state", ["delivered", "may_not_have_arrived", "answered", "expired", "failed"])
async def test_edit_after_delivery_is_ignored(chats, woken, state):
    await take(chats, message())
    await set_state(chats, state=state)
    for how in ("edited", "deleted"):
        await edit(chats, message(), how)
    [row] = await inbound(chats)
    assert (row.state, row.state_reason, row.cancel_requested_at) == (state, None, None)
    assert await told(chats) == [] and woken == [ACTOR]


async def comes_before_the_original(chats, how, age):
    original = message(sent_at=NOW - age)
    await edit(chats, replace(original, text="other words"), how)
    assert await take(chats, original) == ["repeated"]
    [row] = await inbound(chats)
    assert (row.state, row.state_reason, row.body, row.sent_at) == ("failed", how, None, original.sent_at)
    # For an old message it is not true that the change cancelled it.
    assert await told(chats) == [TAKEN_BACK[how]] * (age < limits.MESSAGE_EXPIRY)


@pytest.mark.parametrize("age", [MINUTE, limits.MESSAGE_EXPIRY])
async def test_edit_before_the_original(chats, age):
    await comes_before_the_original(chats, "edited", age)


@pytest.mark.parametrize("age", [MINUTE, limits.MESSAGE_EXPIRY])
async def test_deletion_before_the_original(chats, age):
    await comes_before_the_original(chats, "deleted", age)


@pytest.mark.parametrize("how", ["edited", "deleted"])
@pytest.mark.parametrize("works", [True, False], ids=["working-link", "dead-link"])
async def test_code_that_arrives_after_its_change(chats, how, works):
    """In a chat with a working link the code is dead. It never links, and the owner is not told a second time."""
    original = message(text=await new_code(chats))
    await edit(chats, replace(original, text="other words"), how)
    if not works:
        await change(chats, update(ConversationLink).where(ConversationLink.id == 101).values(actor_id=IDLE_ACTOR))
    before = await live(chats)
    assert await take(chats, original, original) == ["repeated"] * 2
    [code] = await rows(chats, ConversationLinkCode)
    assert (code.used_at, code.cancelled_at) == (None, NOW if works else None)
    [row] = await inbound(chats)
    assert (row.kind, row.state, row.state_reason, row.body) == ("text", "failed", how, None)
    assert await told(chats) == [TAKEN_BACK[how]] and await live(chats) == before and not links._attempts


@pytest.mark.parametrize("columns, how", [({}, "edited"), ({}, "deleted"), ({"content_kind": "file"}, None)])
async def test_repeat_of_a_handled_message_cancels_no_code(chats, columns, how):
    """Also when the channel repeats it with the text that it has now."""
    await take(chats, message(**columns))
    if how:
        await edit(chats, message(), how)
    before, notices = await states(chats), await told(chats)
    assert await take(chats, message(text=await new_code(chats), **columns)) == ["repeated"]
    assert (await rows(chats, ConversationLinkCode))[0].cancelled_at is None
    assert await states(chats) == before and await told(chats) == notices


@pytest.mark.parametrize("columns", [{}, {"forwarded": True}, {"content_kind": "file"}])
async def test_code_in_a_linked_chat_is_never_an_instruction(chats, columns):
    code = await new_code(chats)
    assert await take(chats, message(text=code.lower(), **columns)) == ["stored"]
    [row] = await inbound(chats)
    assert (row.kind, row.state, row.state_reason, row.body) == ("link_code", "failed", "link_code", None)
    assert await told(chats) == ["That was a link"]
    assert await take(chats, message(2, code, chat_key="D9")) == ["ignored"]


@pytest.mark.parametrize("state", [None, "waiting", "delivering", "delivered"])
async def test_message_edited_into_a_code(chats, state):
    """The original can be stored already. The code is dead, and the owner reads that once."""
    if state:
        await take(chats, message())
        await set_state(chats, state=state)
    code = await new_code(chats)
    for _ in range(2):
        await edit(chats, message(text=code))
    [stored] = await rows(chats, ConversationLinkCode)
    assert (stored.used_at, stored.cancelled_at) == (None, NOW) and not links._attempts
    [row] = await inbound(chats)
    assert row.state == ({"waiting": "failed"}.get(state, state) or "failed") and row.body != code
    assert (await told(chats)).count("That was a link") == 1
    assert await take(chats, message(2, code, chat_key="D9")) == ["ignored"]


@pytest.mark.parametrize("linked_again", [True, False])
async def test_notice_for_a_code_goes_to_the_live_link(chats, linked_again):
    """The message belongs to an older link of the chat. Nothing is sent on that one."""
    await take(chats, message())
    await set_state(chats, state="delivered")
    async with chats.begin() as db:
        await links.remove_link(db, 101, reason="user_removed", now=NOW, recording_actor={"actor_kind": "system"})
        if linked_again:
            db.add(link(103, chat_key="D1"))
    await edit(chats, message(text=await new_code(chats)))
    notices = [row for row in await rows(chats, ConversationMessage) if row.kind == "notice"]
    assert [(row.link_id, row.body[12:27]) for row in notices] == [(103, "That was a link")] * linked_again
    assert [code.cancelled_at for code in await rows(chats, ConversationLinkCode)] == [NOW if linked_again else None]


async def test_code_in_a_thread(chats):
    """It links a new chat. In a linked chat it is cancelled, also when it comes by an edit or after its deletion."""
    code = partial(message, thread_id="1.0")
    assert await take(chats, code(1, await new_code(chats), chat_key="D9")) == ["linked"]
    assert await take(chats, code(2, await new_code(chats))) == ["stored"]
    await edit(chats, code(3, await new_code(chats)))
    late = code(4, await new_code(chats))
    await edit(chats, late, "deleted")
    assert await take(chats, late) == ["repeated"]
    assert [(row.used_at, row.cancelled_at) for row in await rows(chats, ConversationLinkCode)] == [
        (NOW, None), *[(None, NOW)] * 3]


async def test_repeated_code_event_after_linking(chats):
    first = message(text=await new_code(chats), chat_key="D9")
    assert await take(chats, first, first) == ["linked", "repeated"]
    assert await take(chats, message(2, chat_key="D9")) == ["stored"]
    assert [(row.kind, row.state) for row in await inbound(chats)] == [("link_code", "failed"), ("text", "waiting")]
    [notice] = [row for row in await rows(chats, ConversationMessage) if row.kind == "notice"]
    assert (notice.chat_key, notice.state, notice.body) == (
        "D9", "queued", "Synth City: This chat is linked to your Supervisor.")


async def test_code_replaces_a_dead_link_from_its_chat(chats):
    await change(chats, update(ConversationLink).where(ConversationLink.id == 101).values(actor_id=IDLE_ACTOR))
    assert await take(chats, message(text="link-22222222"), message(2, await new_code(chats))) == ["ignored", "linked"]
    assert sorted(await live(chats)) == [("C1", ACTOR), ("D1", ACTOR)]
    assert await told(chats) == ["This chat is li"]


async def test_two_channels_keep_the_order_of_receipt(chats):
    await take(chats, message(1), message(2, sent_at=NOW - MINUTE, **WHATSAPP), message(3))
    order = []
    async with chats.begin() as db:
        while row := await store.next_waiting(db, ACTOR):
            order.append(row.external_message_id)
            row.state = "expired"
            await db.flush()
    assert order == ["1.1", "1.2", "1.3"]


@pytest.mark.parametrize("second, results, count", [
    (message(2, **WHATSAPP), ["stored", "stored"], 2), (message(1), ["stored", "repeated"], 1)])
async def test_two_intakes_at_once_keep_one_order(chats, monkeypatch, second, results, count):
    """The second one asks for the lock while the first stands directly before its INSERT."""
    first_is_there, second_is_there, go = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock, add = intake.lock_transaction, intake.add_message

    async def asks_for_the_lock(db):
        if first_is_there.is_set():
            second_is_there.set()
        await lock(db)

    async def before_the_insert(*args, **kwargs):
        if not first_is_there.is_set():
            first_is_there.set()
            await go.wait()
        return await add(*args, **kwargs)

    monkeypatch.setattr(intake, "lock_transaction", asks_for_the_lock)
    monkeypatch.setattr(intake, "add_message", before_the_insert)
    async with asyncio.timeout(20):
        takers = [asyncio.create_task(take(chats, message(1)))]
        await first_is_there.wait()
        takers.append(asyncio.create_task(take(chats, second)))
        await second_is_there.wait()
        go.set()
        assert [result for [result] in await asyncio.gather(*takers)] == results
    assert [row.external_message_id for row in await inbound(chats)] == ["1.1", "1.2"][:count]


@pytest.mark.parametrize("state, offset, cancelled", [
    ("confirmed", 0, True), ("confirmed", -0.4, True), ("confirmed", -1, False), ("confirmed", 60.4, True),
    ("confirmed", 61, False), ("reserved", 30, True), ("claimed", 30, False)])
@pytest.mark.parametrize("arrives", ["text", "edit"])
async def test_late_earlier_message_cancels_a_confirmed_request(chats, state, offset, cancelled, arrives):
    """Whole seconds count, both ends included. Another chat's message does not matter."""
    asked = NOW + timedelta(milliseconds=500)
    async with chats.begin() as db:
        chat = await db.get(ConversationLink, 101)
        request = await store.add_message(db, chat, direction="out", speaker="supervisor", kind="confirmation_request",
                                          state="sent", now=NOW)
        yes = await store.add_message(db, chat, direction="in", speaker="owner", kind="text", state="delivered",
                                      body="yes", now=NOW, sent_at=asked + MINUTE)
        db.add(ConversationConfirmation(message_id=request.id, answer_message_id=yes.id, state=state, action="a",
                                        target="t", created_at=NOW, fully_sent_at=asked))
    later = NOW + 2 * MINUTE
    await take(chats, message(1, sent_at=NOW + SECOND, **WHATSAPP), now=later)
    late = message(9, content_kind="file", sent_at=asked + timedelta(seconds=offset))
    await (take(chats, late, now=later) if arrives == "text" else edit(chats, late, now=later))
    [row] = await rows(chats, ConversationConfirmation)
    assert (row.state, row.cancel_reason, row.cancelled_at) == (
        ("cancelled", "late_message", later) if cancelled else (state, None, None))


@pytest.mark.parametrize("step", ["add_message", "notify", "commit"])
async def test_restart_after_each_commit(chats, woken, monkeypatch, step):
    """Before the commit nothing is kept, also when the caller commits. After it, a repeat changes nothing."""
    events = [message(content_kind="file"), message(2, await new_code(chats))]

    async def fails(*args, **kwargs):
        raise RuntimeError("synthetic")

    for act in (*(lambda db, event=event: intake.receive(db, event, now=NOW) for event in events),
                lambda db: intake.changed(db, events[0], change="edited", now=NOW)):
        async with chats() as db:
            with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="^synthetic$"):
                patch.setattr(db if step == "commit" else intake, step, fails)
                await act(db)
            await db.commit()
    assert await rows(chats, ConversationMessage) == [] == woken
    assert (await rows(chats, ConversationLinkCode))[0].cancelled_at is None
    assert await take(chats, *events, *events) == ["stored"] * 2 + ["repeated"] * 2 and woken == [ACTOR] * 2


@pytest.mark.parametrize("storage", ["link_code", "notice"])
async def test_refused_row_leaves_no_link(chats, monkeypatch, storage):
    """The link and its messages commit together, so Slack can retry a failed write."""
    first = message(text=await new_code(chats), chat_key="D9")

    async def refused(*args, **kwargs):
        raise store.MessageNotStored("synthetic")

    async with chats() as db:
        with monkeypatch.context() as patch, pytest.raises(store.MessageNotStored):
            if storage == "link_code":
                patch.setattr(links, "add_message", refused)
            else:
                patch.setattr(intake, "enqueue", refused)
            await intake.receive(db, first, now=NOW)
        await db.commit()
    assert len(await live(chats)) == 2
    assert await take(chats, first, first) == ["linked", "repeated"]
    assert await told(chats) == ["This chat is li"]


async def test_savepoint_of_the_caller_is_refused(chats):
    async with chats() as db:
        with pytest.raises(RuntimeError, match="^conversation_savepoint_refused$"):
            async with db.begin_nested():
                await intake.receive(db, message(), now=NOW)
    assert await inbound(chats) == []
