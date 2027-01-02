"""A "yes" confirms an action only when every condition holds (v4.7, #2753). Each test breaks one of them."""
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import channels, sender
from app.services.conversation.confirmations import RequestRefused, cancel_open, create_request, evaluate
from app.services.conversation.notices import notify
from app.services.conversation.outbound import enqueue
from app.services.conversation.store import MessageExists, add_message
from tests.conversation.conftest import NOW

pytestmark = pytest.mark.asyncio

ASK = {"body": "The checks passed.", "action": "publish the release", "target": "v1.2.3 at abc1234",
       "idempotency_key": None, "request_sha256": None, "in_reply_to": None}
ASKED = 10.3  # the seconds after NOW at which the last part of the request arrives
STATES = ("sending", "open", "reserved", "confirmed", "claimed")


def at(seconds: float):
    return NOW + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def connection(monkeypatch):
    """Both channels have been connected since the second before the request."""
    since = {"slack": at(-0.1), "whatsapp": at(-0.1)}
    monkeypatch.setattr(channels, "_connected_since", {name: lambda name=name: since[name] for name in since})
    return since


async def ask(db, link_id=1, *, sent=(ASKED,), now=NOW, **columns) -> ConversationMessage:
    """Send a request. The parts of its text arrive at these times, and the last part with the latest one."""
    message = await create_request(db, await db.get_one(ConversationLink, link_id), **{**ASK, **columns}, now=now)
    await arrive(db, message, *sent, max(sent), now=now)
    return message


async def arrive(db, message, *sent, now=NOW) -> list[str]:
    """The channel accepts the parts at these times. Returns their ids there."""
    parts = (await db.scalars(select(ConversationPart.id).where(
        ConversationPart.message_id == message.id).order_by(ConversationPart.part_no))).all()
    for part, seconds in zip(parts, sent, strict=True):
        await db.execute(update(ConversationPart).where(ConversationPart.id == part).values(state="sending"))
        assert await sender.record_sent(db, part, channels.Sent(f"part-{part}", at(seconds)), now=now)
    return [f"part-{part}" for part in parts]


async def say(db, seconds: float = 60, body: str | None = "yes", link_id=1, **columns) -> ConversationMessage:
    """A message of the owner, by the channel's time."""
    return await add_message(db, await db.get_one(ConversationLink, link_id), **{
        "direction": "in", "speaker": "owner", "kind": "text", "state": "waiting", "body": body, "content_kind": "text",
        "entry_method": "typed", "sent_at": at(seconds), "now": at(seconds), **columns})


async def state(db, message_id: int) -> tuple[str, str | None]:
    row = ConversationConfirmation
    return tuple((await db.execute(select(row.state, row.cancel_reason).where(row.message_id == message_id))).one())


async def check(db, request, yes, expected=None, *, now=at(700)):
    """The request itself when nothing is expected. ``evaluate`` changes nothing."""
    before = await state(db, request.id)
    answer = await evaluate(db, yes, now=now)
    assert answer == expected if expected else answer.message_id == request.id
    assert not db.dirty and await state(db, request.id) == before


@pytest.mark.parametrize("text", ["yes please", "yes, no", "no", "yes!!", "y", "", None])
async def test_yes_please_is_text(sessions, text):
    async with sessions.begin() as db:
        await ask(db)
        assert await evaluate(db, await say(db, body=text), now=at(61)) is None


@pytest.mark.parametrize("text", ["yes", " YES.\n", "Yes!"])
@pytest.mark.parametrize("seconds, late", [(11, False), (610.9, False), (611, True)])
async def test_yes_counts_for_ten_minutes(sessions, text, seconds, late):
    """Also with the messages of the second before and after, and with those of another chat."""
    async with sessions.begin() as db:
        await enqueue(db, await db.get_one(ConversationLink, 1), kind="final", body="before", now=NOW)
        await say(db, 9.9)
        request = await ask(db)
        await ask(db, 2)
        await enqueue(db, await db.get_one(ConversationLink, 2), kind="final", body="other chat", now=NOW)
        yes = await say(db, seconds, text)
        await say(db, seconds + 1)
        await say(db, seconds, link_id=2)
        await check(db, request, yes, "too_late" if late else None)


async def broken_yes(sessions, expected, **columns):
    async with sessions.begin() as db:
        request = await ask(db)
        await check(db, request, await say(db, **columns), expected)


@pytest.mark.parametrize("kind", ["file", "image"])  # "image": stored by a trial version
async def test_image_with_yes(sessions, kind):
    await broken_yes(sessions, "not_text", content_kind=kind)


@pytest.mark.parametrize("method", ["voice", "unknown"])
async def test_spoken_yes(sessions, method):
    await broken_yes(sessions, "not_typed", entry_method=method)


async def test_forwarded_yes(sessions):
    await broken_yes(sessions, "forwarded", forwarded=True)


async def test_edited_yes(sessions):
    await broken_yes(sessions, "edited", edited=True)


async def test_yes_after_eleven_minutes(sessions):
    await broken_yes(sessions, "too_late", seconds=ASKED + 660)


@pytest.mark.parametrize("current", ["reserved", "confirmed", "claimed", "cancelled"])
async def test_no_open_request(sessions, current):
    async with sessions.begin() as db:
        request = await ask(db)
        await db.execute(update(ConversationConfirmation).values(state=current))
        await ask(db, 2)
        await check(db, request, await say(db), "no_open_request")


@pytest.mark.parametrize("channel", ["slack", "whatsapp"])
@pytest.mark.parametrize("asked, seconds", [(10.1, 10.9), (10.9, 10.1)])
async def test_yes_in_the_same_second_with_other_microseconds(sessions, channel, asked, seconds):
    async with sessions.begin() as db:
        await db.execute(update(ConversationLink).values(channel=channel))
        request = await ask(db, sent=(asked,))
        await check(db, request, await say(db, seconds), "too_early")


async def test_yes_before_the_last_part(sessions):
    """The worker looks at it only after the last part has arrived."""
    async with sessions.begin() as db:
        yes = await say(db, 5)
        request = await ask(db, body="synthetic words\n" * 500, sent=(1, 2, 9))
        await check(db, request, yes, "too_early")


@pytest.mark.parametrize("columns", [
    {"body": "wait"}, {"body": None, "state": "failed", "content_kind": "file"}, {"state": "expired", "body": None},
    {"kind": "link_code", "state": "failed", "body": None}], ids=["text", "image", "expired", "link code"])
async def test_yes_after_another_message(sessions, columns):
    async with sessions.begin() as db:
        request = await ask(db)
        await say(db, 30, **columns)
        await check(db, request, await say(db), "other_message")


@pytest.mark.parametrize("seconds", [10.1, 60.9], ids=["of the request", "of the yes"])
async def test_other_message_in_the_same_second(sessions, seconds):
    async with sessions.begin() as db:
        request, yes = await ask(db), await say(db)
        await say(db, seconds, "wait")
        await check(db, request, yes, "other_message")


async def test_yes_after_a_later_reply(sessions):
    async with sessions.begin() as db:
        request = await ask(db)
        await enqueue(db, await db.get_one(ConversationLink, 1), kind="progress", body="more", now=NOW)
        await check(db, request, await say(db), "later_reply")


@pytest.mark.parametrize("parent", ["reply", "notice", "own message", "older request", "other chat", "unknown", ""])
async def test_yes_in_the_thread_of_another_message(sessions, parent):
    """Everything else is right. Outside the thread, the same "yes" counts."""
    async with sessions.begin() as db:
        chat = await db.get_one(ConversationLink, 1)
        own = await say(db, 1, "words", external_message_id="own")
        await notify(db, own, "rate", now=NOW)
        notice = await db.scalar(select(ConversationMessage).where(ConversationMessage.kind == "notice"))
        found = {"own message": "own", "reply": (await arrive(db, await enqueue(
            db, chat, kind="final", body="A question.", now=NOW), 2))[0], "notice": (await arrive(db, notice, 3))[0]}
        for name, number in (("older request", 1), ("other chat", 2)):
            asked = await ask(db, number, sent=(4,))
            found[name] = await db.scalar(select(ConversationPart.external_message_id).where(
                ConversationPart.message_id == asked.id))
        request = await ask(db)
        yes = await say(db, thread_id=found.get(parent, parent))
        await check(db, request, yes, "other_thread")
        yes.thread_id = None
        await db.flush()
        await check(db, request, yes)


@pytest.mark.parametrize("number", [0, 1, 2], ids=["text", "more text", "action and target"])
async def test_yes_in_the_thread_of_the_request(sessions, number):
    """Each part of the request is right, when it was sent."""
    async with sessions.begin() as db:
        request = await ask(db, body="synthetic words\n" * 400, sent=(1, ASKED))
        part = (await db.scalars(select(ConversationPart).order_by(ConversationPart.part_no))).all()[number]
        yes = await say(db, thread_id=part.external_message_id)
        await check(db, request, yes)
        part.state = "failed"
        await db.flush()
        await check(db, request, yes, "other_thread")


async def test_factory_notice_does_not_cancel(sessions):
    async with sessions.begin() as db:
        request, yes = await ask(db), await say(db)
        await notify(db, yes, "ended", now=at(80))
        await check(db, request, yes)


@pytest.mark.parametrize("stored, since, now", [
    (0.9, 0.1, 700), (0, 5, 700), (0, 30, 700), (0, 800, 700), (0, -0.1, -1)],
    ids=["same second", "between storing and sending", "after sending", "in the future", "clock set back"])
async def test_yes_after_a_connection_gap(sessions, connection, stored, since, now):
    """The start of the connection and the request are on the factory's clock. Only an earlier second proves it."""
    async with sessions.begin() as db:
        request = await ask(db, now=at(stored))
        connection["slack"] = at(since)
        await check(db, request, await say(db), "connection_gap", now=at(now))


async def test_yes_after_a_controller_restart(sessions, connection, monkeypatch):
    async with sessions.begin() as db:
        request, yes = await ask(db), await say(db)
        connection["slack"] = None
        await check(db, request, yes, "connection_gap")
        monkeypatch.setattr(channels, "_connected_since", {})
        await check(db, request, yes, "connection_gap")


async def test_second_request_cancels_the_first(sessions):
    """Only a claimed one stays. Another reply also leaves a confirmed one."""
    async with sessions.begin() as db:
        requests = {}
        for chat in (1, 2):
            for current in STATES:  # each new one would cancel the ones before it, so the states come after
                requests[chat, current] = (await ask(db, chat)).id
        for (_, current), request in requests.items():
            await db.execute(update(ConversationConfirmation).where(
                ConversationConfirmation.message_id == request).values(state=current, cancel_reason=None))
        newest = await ask(db)
        await cancel_open(db, 2, reason="later_reply", now=NOW)
        assert [await state(db, requests[1, current]) for current in STATES] == [
            ("cancelled", "newer_request")] * 4 + [("claimed", None)]
        assert [await state(db, requests[2, current]) for current in STATES] == [
            ("cancelled", "later_reply")] * 3 + [("confirmed", None), ("claimed", None)]
        await check(db, newest, await say(db))


async def test_repeated_key_cancels_nothing(sessions):
    async with sessions.begin() as db:
        request = await ask(db, idempotency_key="synthetic-key", request_sha256="0" * 64)
        with pytest.raises(MessageExists):
            await ask(db, idempotency_key="synthetic-key")
        await check(db, request, await say(db))
    async with sessions() as db:
        stored = await db.scalar(select(ConversationConfirmation))
        message = await db.get_one(ConversationMessage, stored.message_id)
    assert (stored.action, stored.target, message.kind) == (ASK["action"], ASK["target"], "confirmation_request")
    assert message.request_sha256 == "0" * 64 and message.body == "The checks passed."


@pytest.mark.parametrize("columns, code", [
    ({"body": " \n"}, "conversation_body_empty"), ({"body": "b" * 20_001}, "conversation_body_too_long"),
    ({"action": " "}, "conversation_action_invalid"), ({"action": "a" * 201}, "conversation_action_invalid"),
    ({"target": ""}, "conversation_target_invalid"), ({"target": "t" * 301}, "conversation_target_invalid"),
    ({"action": "one\ntwo"}, "conversation_action_invalid"), ({"target": "\u202eabc"}, "conversation_target_invalid"),
    ({"target": "a\ud83d"}, "conversation_target_invalid")])
async def test_refused_request_stores_nothing(sessions, columns, code):
    async with sessions.begin() as db:
        request = await ask(db, action="a" * 200, target="t" * 300)
        with pytest.raises(RequestRefused, match=f"^{code}$"):
            await ask(db, **columns)
        await check(db, request, await say(db))
