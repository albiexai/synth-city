"""Messages to the owner arrive in order, and never twice on a guess (v4.7, #2748)."""
import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.models.database import (
    ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart, MailExternalActor,
)
from app.services.conversation import links, outbound, sender, signals
from app.services.conversation.channels import Refused, Retry, Sent, Unclear
from tests.conversation.conftest import NOW

pytestmark = pytest.mark.asyncio

LONG = "synthetic words\n" * 500  # three parts
SECRET = "synthetic-secret"
REAL_PAUSE = sender._pause


class Channel:
    """A chat channel. In chat 1 it answers what the test gave it. Everything else it accepts."""

    def __init__(self, sessions):
        self.sessions, self.during_send = sessions, None
        self.answers, self.found = [], []
        self.sent, self.looked_up = defaultdict(list), []

    async def send(self, link, part):
        if self.answers[:1] == ["hang"]:
            self.sent[link.id].append(part.text[:5])
            await asyncio.Event().wait()
        async with self.sessions.begin() as db:  # another session sees the state, and nothing holds the writer lock
            await db.execute(update(MailExternalActor).values(display_name="written"))
            assert (await db.get_one(ConversationPart, part.part_id)).state == "sending"
        self.sent[link.id].append(part.text[:5])
        if link.id == 1 and self.during_send:
            await self.during_send()
        return self._answer(self.answers.pop(0) if link.id == 1 and self.answers else 0, part)

    async def find_sent(self, link, part):
        self.looked_up.append(part.text[:5])
        return self._answer(self.found.pop(0), part)

    def _answer(self, answer, part):
        if isinstance(answer, Exception):
            raise answer
        return Sent(f"id-{part.part_id}", NOW + timedelta(seconds=answer)) if isinstance(answer, int) else answer


class World:
    def __init__(self, sessions, monkeypatch):
        self.sessions, self.now, self.waits = sessions, NOW, []
        self.channel, self.idle = Channel(sessions), asyncio.Queue()
        serve = sender.ConversationSender._serve

        async def serve_and_tell(this, link_id):
            await serve(this, link_id)
            self.idle.put_nowait(link_id)

        async def pause(woken, time):
            self.waits.append(time.total_seconds())
            self.now += time
            await asyncio.sleep(0)

        monkeypatch.setattr(sender.ConversationSender, "_serve", serve_and_tell)
        monkeypatch.setattr(sender, "_pause", pause)
        self.start()

    def start(self):
        self.sender = sender.ConversationSender(self.sessions, {"slack": self.channel}, clock=lambda: self.now)

    @asynccontextmanager
    async def running(self):
        async with asyncio.timeout(30):
            task = asyncio.create_task(self.sender.run())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.wait({task})
        assert task.cancelled()

    async def run(self, *link_ids):
        """Until each of these links has nothing left to send."""
        async with self.running():
            assert {await self.idle.get() for _ in link_ids} == set(link_ids)

    async def write(self, body, link_id=1, kind="final"):
        async with self.sessions.begin() as db:
            link = await db.get_one(ConversationLink, link_id)
            message = await outbound.enqueue(db, link, kind=kind, body=body, now=NOW)
            if kind == "confirmation_request":
                db.add(ConversationConfirmation(
                    message_id=message.id, state="sending", action="a", target="t", created_at=NOW))
            return message.id

    async def state(self, message_id):
        """The message, its parts and the reasons, as another session sees them."""
        async with self.sessions() as db:
            message = await db.get_one(ConversationMessage, message_id)
            parts = (await db.scalars(select(ConversationPart).where(
                ConversationPart.message_id == message_id).order_by(ConversationPart.part_no))).all()
        return message.state, [part.state for part in parts], {part.failure_code for part in parts} - {None}

    async def request(self, message_id):
        row = ConversationConfirmation
        async with self.sessions() as db:
            return (await db.execute(select(row.state, row.fully_sent_at, row.cancel_reason).where(
                row.message_id == message_id))).one()


@pytest.fixture
def world(sessions, monkeypatch):
    return World(sessions, monkeypatch)


SENT, UNCLEAR = ("sent", ["sent"], set()), ("failed", ["failed"], {"send_unclear"})
STALE = ("failed", ["failed"], {"stale"})


async def test_order_is_kept_across_messages(world):
    """Also when a part has to wait and when a message fails."""
    ids = [await world.write(body, link_id) for body, link_id in ((LONG, 1), ("other", 2), ("after", 1))]
    await world.run(1, 2)
    assert world.channel.sent == {1: ["(1/3)", "(2/3)", "(3/3)", "after"], 2: ["other"]}
    assert [await world.state(number) for number in ids] == [("sent", ["sent"] * 3, set()), SENT, SENT]
    ids = [await world.write(body) for body in (LONG, "after")]
    world.channel.answers = [0, Retry(None), Refused("synthetic_code")]
    world.channel.sent.clear()
    await world.run(1)
    assert world.channel.sent[1] == ["(1/3)", "(2/3)", "(2/3)", "after"]
    assert [await world.state(number) for number in ids] == [
        ("failed", ["sent", "failed", "failed"], {"synthetic_code"}), SENT]


async def test_queued_reply_is_sent_after_a_restart_without_new_activity(world, monkeypatch):
    monkeypatch.setattr(signals, "_wake", {})
    first = await world.write("first")
    async with world.running():
        assert await world.idle.get() == 1
        assert await world.state(first) == SENT
        signals.register(worker=lambda actor_id: None, sender=world.sender.wake)
        second = await world.write("later")  # its commit wakes the sender
        assert await world.idle.get() == 1
        assert await world.state(second) == SENT
    await world.write("third")  # a sender that has stopped does not disturb the commit
    assert world.channel.sent[1] == ["first", "later"]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("at, before, after", [
    ("links", "waiting", "waiting"), ("take", "waiting", "sending"), ("store", "sending", "sent")])
async def test_stopped_sender_ends_its_database_work_first(world, monkeypatch, at, before, after, fails):
    """The driver can answer a cancelled statement with an error of its own. That must not keep the sender alive."""
    message = await world.write("words")
    reached, go, locks = asyncio.Event(), asyncio.Event(), []
    lock, links_with_parts = sender.lock_transaction, world.sender._links_with_parts

    async def stop_here():
        reached.set()
        await go.wait()
        if fails:
            raise RuntimeError(SECRET)

    async def locked(db):
        locks.append(db)
        if len(locks) == {"take": 1, "store": 2}.get(at):
            await stop_here()
        return await lock(db)

    async def links(*states):
        if at == "links":
            await stop_here()
        return await links_with_parts(*states)

    monkeypatch.setattr(sender, "lock_transaction", locked)
    monkeypatch.setattr(world.sender, "_links_with_parts", links)
    others = asyncio.all_tasks()
    task = asyncio.create_task(world.sender.run())
    async with asyncio.timeout(30):
        await reached.wait()
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
        go.set()
        await asyncio.wait({task})
    assert task.cancelled() and asyncio.all_tasks() == others and world.waits == []
    assert (await world.state(message))[1] == [before if fails else after]


@pytest.mark.parametrize("found, end", [(0, SENT), (None, UNCLEAR), (OSError(SECRET), UNCLEAR)],
                         ids=["found", "not found", "no answer"])
@pytest.mark.parametrize("answer", [Unclear(), OSError(SECRET), None, "hang"],
                         ids=["unclear", "error", "no result", "hangs"])
async def test_unclear_send_is_looked_up_not_repeated(world, monkeypatch, answer, found, end):
    message = await world.write("words")
    if answer == "hang":
        monkeypatch.setattr(sender, "_CALL_LIMIT", timedelta(0))  # the look-up answers without a wait
    world.channel.answers, world.channel.found = [answer], [found]
    await world.run(1)
    assert (world.channel.sent[1], world.channel.looked_up) == (["words"], ["words"])
    assert await world.state(message) == end


async def stop_during_send(world):
    """The controller stops while the channel has the first part."""
    reached = asyncio.Event()

    async def hang():
        reached.set()
        await asyncio.Event().wait()

    world.channel.during_send = hang
    async with world.running():
        await reached.wait()
    world.channel.during_send = None
    world.start()


@pytest.mark.parametrize("found, end, sent", [
    (0, ("sent", ["sent"] * 3, set()), ["(1/3)", "(2/3)", "(3/3)", "after"]),
    (None, ("failed", ["failed"] * 3, {"send_unclear"}), ["(1/3)", "after"])], ids=["found", "not found"])
@pytest.mark.parametrize("recover", [True, False], ids=["recover", "run only"])
async def test_restart_with_a_sending_part(world, recover, found, end, sent):
    message = await world.write(LONG)
    await world.write("after")
    await stop_during_send(world)
    world.channel.found = [found]
    if recover:
        await world.sender.recover()
        assert (await world.state(message))[1][0] == end[1][0] and world.channel.sent[1] == ["(1/3)"]
    await world.run(1)
    assert await world.state(message) == end
    assert (world.channel.sent[1], world.channel.looked_up) == (sent, ["(1/3)"])


@pytest.mark.parametrize("looks, found, end", [(3, 0, SENT), (3, None, UNCLEAR), (360, Retry(None), UNCLEAR)],
                         ids=["found", "not found", "too late"])
async def test_part_waits_while_the_channel_cannot_look_yet(world, looks, found, end):
    """It stays ``sending`` and is not sent again. After 30 minutes nobody looks any more."""
    message, after = await world.write("words"), await world.write("after")
    await stop_during_send(world)
    world.channel.found = [Retry(None)] * looks + [found]
    await world.sender.recover()
    assert await world.state(message) == ("queued", ["sending"], set()) and world.waits == []
    world.channel.found = [Retry(None)] * looks + [found]
    await world.run(1)
    assert world.waits == [5.0] * looks and await world.state(message) == end
    late = looks == 360
    assert world.channel.sent[1] == ["words"] + ["after"] * (not late)
    assert await world.state(after) == (STALE if late else SENT)


@pytest.mark.parametrize("answers, found", [([7, 5, 3], []), ([7, 5, Unclear()], [3])], ids=["answer", "look-up"])
async def test_found_last_part_opens_the_request(world, answers, found):
    """Its time is the latest one of the channel, also when that is not the last part."""
    message = await world.write(LONG, kind="confirmation_request")
    world.channel.answers, world.channel.found = answers, found

    async def not_open_yet():
        assert (await world.request(message))[:2] == ("sending", None)

    world.channel.during_send = not_open_yet
    await world.run(1)
    assert await world.request(message) == ("open", NOW + timedelta(seconds=7), None)
    async with world.sessions() as db:
        assert (await db.execute(select(ConversationPart.external_message_id, ConversationPart.sent_at).order_by(
            ConversationPart.id))).all() == [
                (f"id-{number}", NOW + timedelta(seconds=seconds)) for number, seconds in ((1, 7), (2, 5), (3, 3))]
    async with world.sessions.begin() as db:  # a second result changes nothing
        assert not await sender.record_sent(db, 3, Sent("other", NOW + timedelta(hours=1)), now=NOW)
        assert not await sender.record_failed(db, 3, "synthetic_code", now=NOW)
    assert await world.request(message) == ("open", NOW + timedelta(seconds=7), None)
    assert await world.state(message) == ("sent", ["sent"] * 3, set())


async def test_failed_part_cancels_the_request(world):
    message = await world.write(LONG, kind="confirmation_request")
    world.channel.answers = [0, Refused("synthetic_code")]
    await world.run(1)
    assert await world.request(message) == ("cancelled", None, "synthetic_code")


async def test_unclear_part_cancels_the_request(world):
    message = await world.write("words", kind="confirmation_request")
    world.channel.answers, world.channel.found = [Unclear()], [None]
    await world.run(1)
    assert await world.request(message) == ("cancelled", None, "send_unclear")


@pytest.mark.parametrize("answer", [0, Retry(None), Refused("synthetic_code"), "before"],
                         ids=["sent", "retry", "refused", "removed before"])
async def test_removed_link_sends_nothing_more(world, answer):
    """During a send, the removal ends the message, and the later answer of the channel changes nothing."""
    message, other = await world.write(LONG, kind="confirmation_request"), await world.write("other", 2)

    async def remove():
        world.channel.during_send = None
        async with world.sessions.begin() as db:
            await links.remove_link(db, 1, reason="owner", now=NOW, recording_actor={"actor_kind": "system"})

    if answer == "before":  # only the link, so the sender's own check is under test
        async with world.sessions.begin() as db:
            await db.execute(update(ConversationLink).where(ConversationLink.id == 1).values(removed_at=NOW))
    else:
        world.channel.during_send, world.channel.answers = remove, [answer, 0]
    await world.run(1, 2)
    assert world.channel.sent == {2: ["other"], **({} if answer == "before" else {1: ["(1/3)"]})}
    assert await world.state(message) == ("failed", ["failed"] * 3, {"link_removed"})
    assert await world.request(message) == ("cancelled", None, "link_removed") and await world.state(other) == SENT


async def test_five_failures_then_failed(world):
    message = await world.write("words")
    world.channel.answers = [Retry(None)] * 9
    await world.run(1)
    assert len(world.channel.sent[1]) == 5 and world.waits == [5, 30, 120, 420]
    assert await world.state(message) == ("failed", ["failed"], {"attempts_used_up"})


@pytest.mark.parametrize("after, waits, end", [
    (60, [60], SENT), (1, [5], SENT), (-1, [5], SENT),
    (float("nan"), [5], SENT), (float("inf"), [1800], STALE)])
async def test_retry_after_is_respected(world, after, waits, end):
    """The longer time counts, but no part waits past its 30 minutes."""
    message = await world.write("words")
    world.channel.answers = [Retry(after)]
    await world.run(1)
    assert world.waits == waits and await world.state(message) == end


@pytest.mark.parametrize("age, end", [(1799, SENT), (1800, STALE)])
@pytest.mark.parametrize("recover", [True, False], ids=["recover", "run only"])
async def test_stale_part_is_not_sent_after_a_long_stop(world, recover, age, end):
    message = await world.write("words")
    world.now += timedelta(seconds=age)
    if recover:
        await world.sender.recover()
        assert (await world.state(message))[0] == ("queued" if end is SENT else "failed")
    if not recover or end is SENT:
        await world.run(1)
    assert await world.state(message) == end and bool(world.channel.sent) == (end is SENT)


async def test_part_of_a_connector_is_left_alone(world):
    """It can still arrive. Only a part that nobody took goes stale."""
    async with world.sessions.begin() as db:
        await db.execute(update(ConversationLink).values(channel="whatsapp"))
    taken, waiting = await world.write(LONG), await world.write("words", 2)
    async with world.sessions.begin() as db:
        await db.execute(update(ConversationPart).where(ConversationPart.id == 1).values(state="sending"))
    world.now += timedelta(days=1)
    await world.sender.recover()
    world.sender.wake(1)
    await world.run(1)
    assert await world.state(taken) == ("queued", ["sending", "waiting", "waiting"], set())
    assert await world.state(waiting) == STALE and world.channel.sent == {}


async def test_adapter_error_is_logged_without_text(world, caplog):
    caplog.set_level(logging.DEBUG)
    await world.write(SECRET)
    world.channel.answers, world.channel.found = [OSError(SECRET)], [ValueError(SECRET)]
    await world.run(1)
    assert "(OSError)" in caplog.text and "(ValueError)" in caplog.text
    assert SECRET not in caplog.text and not [record for record in caplog.records if record.exc_info]


async def test_waiting_chat_does_not_hold_up_another(world, monkeypatch):
    waiting = asyncio.Event()

    async def pause(woken, time):
        waiting.set()
        await REAL_PAUSE(woken, time)

    monkeypatch.setattr(sender, "_pause", pause)
    first, world.channel.answers = await world.write("first"), [Retry(None)]
    async with world.running():
        await waiting.wait()
        second = await world.write("other", 2)
        world.sender.wake(2)
        await world.idle.get()
    assert await world.state(second) == SENT and (await world.state(first))[1] == ["waiting"]
    await REAL_PAUSE(asyncio.Event(), timedelta(0))  # it ends without a wake


async def test_message_during_the_last_look_is_sent(world, monkeypatch):
    look, written = sender.ConversationSender._send_next, []

    async def look_and_write(this, link_id):
        wait = await look(this, link_id)
        if wait is None and not written:
            written.append(await world.write("later"))
            this.wake(link_id)
            await asyncio.sleep(0)  # the sender hears of it before this task ends
        return wait

    monkeypatch.setattr(sender.ConversationSender, "_send_next", look_and_write)
    await world.write("first")
    await world.run(1)
    assert await world.state(written[0]) == SENT


async def test_link_cannot_go_between_the_check_and_the_send(world, monkeypatch):
    """Removing a chat waits for the policy lock, so it comes before the check or finds the part in ``sending``."""
    read, refused = sender.outbound_part, []

    async def read_and_remove(db, part):
        async with world.sessions() as other:
            sqlite = other.get_bind().dialect.name == "sqlite"
            await other.execute(text("PRAGMA busy_timeout = 1" if sqlite else "SET LOCAL lock_timeout = '1ms'"))
            with pytest.raises(DBAPIError):
                await links.remove_link(other, 1, reason="owner", now=NOW, recording_actor={"actor_kind": "system"})
            refused.append(True)
        return await read(db, part)

    await world.write("words")
    monkeypatch.setattr(sender, "outbound_part", read_and_remove)
    await world.run(1)
    assert refused == [True]


async def test_result_that_was_not_stored_is_looked_up(world, monkeypatch):
    message = await world.write("words")
    record, world.channel.found = sender.record_sent, [0]

    async def fails_once(*args, **kwargs):
        monkeypatch.setattr(sender, "record_sent", record)
        raise OSError(SECRET)

    monkeypatch.setattr(sender, "record_sent", fails_once)
    await world.run(1)
    assert (world.channel.sent[1], world.channel.looked_up, world.waits) == (["words"], ["words"], [5])
    assert await world.state(message) == SENT
