"""What the factory tells the owner about their message, and how often (v4.7, #2741)."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.database import ConversationLink, ConversationMessage
from app.services.conversation import notices, outbound, store
from app.services.conversation.limits import MESSAGE_EXPIRY
from tests.conversation.conftest import NOW

pytestmark = pytest.mark.asyncio

WORDS = "synthetic words of the owner"
LATER = NOW + timedelta(seconds=15)
SLACK_TIME = "<!date^1798114800^{time}|12:20 UTC>"
TYPING = f"Someone is typing in the terminal. Your message waits until {SLACK_TIME}."


async def receive(sessions, **columns):
    async with sessions.begin() as db:
        return await store.add_message(db, await db.get(ConversationLink, 1), now=NOW, **{
            "direction": "in", "speaker": "owner", "kind": "text", "state": "waiting", "body": WORDS,
            "expires_at": NOW + MESSAGE_EXPIRY, **columns})


async def tell(sessions, message, *reasons, now=LATER, detail=None):
    for reason in reasons:
        async with sessions.begin() as db:
            await notices.notify(db, message, reason, now=now, detail=detail)


async def told(sessions, message) -> list[str]:
    async with sessions() as db:
        rows = (await db.scalars(select(ConversationMessage).where(
            ConversationMessage.in_reply_to_id == message.id).order_by(ConversationMessage.id))).all()
    assert all((row.kind, row.speaker, row.body[:12]) == ("notice", "factory", "Synth City: ") for row in rows)
    return [row.body[12:] for row in rows]


async def test_one_notice_per_reason(sessions):
    """The caller's object is from before the first notice. Every kind of prompt has the same text."""
    message = await receive(sessions)
    await tell(sessions, message, "typing", "typing", "prompt_permission", "prompt_menu", "expired", "expired")
    assert [text[:12] for text in await told(sessions, message)] == ["Someone is t", "Your Supervi", "Your message"]
    assert message.notified_reasons == []


async def test_two_notifiers_tell_once(sessions, monkeypatch):
    """The second one arrives while the first has read the reasons and not yet written its own."""
    message = await receive(sessions)
    first_has_read, second_is_there, go = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock, enqueue = outbound.serialize_policy_write, notices.enqueue

    async def asks_for_the_lock(db):
        if first_has_read.is_set():
            second_is_there.set()
        await lock(db)

    async def after_the_read(*args, **kwargs):
        (second_is_there if first_has_read.is_set() else first_has_read).set()
        await go.wait()
        return await enqueue(*args, **kwargs)

    monkeypatch.setattr(outbound, "serialize_policy_write", asks_for_the_lock)
    monkeypatch.setattr(notices, "enqueue", after_the_read)
    async with asyncio.timeout(20):
        notifiers = [asyncio.create_task(tell(sessions, message, "typing"))]
        await first_has_read.wait()
        notifiers.append(asyncio.create_task(tell(sessions, message, "typing")))
        await second_is_there.wait()
        go.set()
        await asyncio.gather(*notifiers)
    assert await told(sessions, message) == [TYPING]


async def test_reason_a_b_a_is_told_once_each(sessions):
    message = await receive(sessions)
    await tell(sessions, message, "typing", "ended", "typing")
    assert [text[:12] for text in await told(sessions, message)] == ["Someone is t", "Your Supervi"]


async def test_alternating_reasons_stop_at_three(sessions):
    """Only waiting notices count. The end of the message is always told."""
    message = await receive(sessions)
    await tell(sessions, message, "typing", "ended", "unsent_text", "other_wait", "prompt_plan", "typing", "expired")
    texts = await told(sessions, message)
    assert len(texts) == 4 and texts[-1].startswith("Your message was not delivered in 20 minutes.")
    async with sessions() as db:
        assert (await db.get_one(ConversationMessage, message.id)).waiting_notices == 3


@pytest.mark.parametrize("reason, seconds, state, count", [
    ("typing", 14.9, "waiting", 0), ("typing", 15, "waiting", 1), ("expired", 0, "expired", 1),
    ("typing", 15, "delivering", 0), ("typing", 15, "failed", 0)])
async def test_no_waiting_notice_before_fifteen_seconds(sessions, reason, seconds, state, count):
    """And none for a message that does not wait any more."""
    message = await receive(sessions)
    async with sessions.begin() as db:
        (await db.get_one(ConversationMessage, message.id)).state = state
    await tell(sessions, message, reason, now=NOW + timedelta(seconds=seconds))
    assert len(await told(sessions, message)) == count


async def test_notice_has_no_message_text(sessions):
    """No text quotes the message or a detail that does not look like one."""
    texts = []
    for reason in notices._TEXTS:
        message = await receive(sessions)
        await tell(sessions, message, reason, detail=WORDS)
        texts += await told(sessions, message)
    assert len(texts) == len(notices._TEXTS)
    assert not [text for text in texts if WORDS in text or "{" in text.replace(SLACK_TIME, "") or "  " in text]


@pytest.mark.parametrize("reason, detail, words", [
    ("typing", None, TYPING),
    ("narrow_terminal", "79", f"It has 79 columns and needs 80. Make it wider. Your message waits until {SLACK_TIME}."),
    ("no_bracketed_paste", "tmux 3.4", f"this terminal runs in tmux 3.4. Your message waits until {SLACK_TIME}."),
    ("no_bracketed_paste", "tmux ", "this terminal runs in an unknown version of tmux. "),
    ("too_long", None, "longer than 4,000 characters"),
    ("too_many_files", None, "more than 5 files"),
    ("too_many_files_today", None, "100 files in 24 hours"),
    ("queue_full", None, "20 messages already wait"),
    ("rate", None, "10 messages a minute and 60 an hour"),
    ("confirmation_expired", None, "in 30 minutes"),
    ("confirmation_restarted", None, "Your Supervisor may have acted on it before."),
    ("reply_file_permission_missing", None, "the permission files:write"),
])
async def test_notice_names_the_time_and_the_numbers(sessions, reason, detail, words):
    message = await receive(sessions)
    await tell(sessions, message, reason, detail=detail)
    assert words in (await told(sessions, message))[0]


async def test_wait_notice_keeps_utc_in_whatsapp(sessions):
    async with sessions.begin() as db:
        (await db.get_one(ConversationLink, 1)).channel = "whatsapp"
    message = await receive(sessions)
    await tell(sessions, message, "typing")
    assert await told(sessions, message) == ["Someone is typing in the terminal. Your message waits until 12:20 UTC."]


async def test_unknown_reason_is_an_error_without_its_value(sessions):
    message = await receive(sessions)
    with pytest.raises(ValueError) as refused:
        await tell(sessions, message, WORDS)
    assert str(refused.value) == "conversation_notice_unknown" and await told(sessions, message) == []
