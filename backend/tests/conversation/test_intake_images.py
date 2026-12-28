"""A message with images waits as one message, or it is refused as a whole (v4.7, #3400)."""
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.base import configure_sqlite_connection
from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationLink, ConversationLinkCode, ConversationMessage,
    FactoryUser, MailExternalActor,
)
from app.services.conversation import channels, intake, limits, store
from app.services.conversation.confirmations import evaluate
from tests.conversation.conftest import ACTOR, NOW, link
from tests.conversation.test_confirmations import ask, at
from tests.conversation.test_intake import (
    MINUTE, SECOND, TAKEN_BACK, WHATSAPP, WORDS, edit, inbound, message, set_state, states, take, told,
)
from tests.conversation.test_intake import chats as chats
from tests.conversation.test_intake import woken as woken
from tests.conversation.test_links import IDLE_ACTOR, change, live, new_code, rows
from tests.conversation.test_links import factory as factory

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def switched_on(monkeypatch):
    monkeypatch.setattr(intake, "IMAGES_ON", True)


def picture(number=1, text=WORDS, count=1, **columns) -> intake.InboundEvent:
    return message(number, text, **{
        "content_kind": "image", "images": tuple(f"F{number}X{each}" for each in range(1, count + 1)), **columns})


async def images(sessions) -> list[tuple]:
    return [(row.message_id, row.position, row.state, row.external_file_id)
            for row in await rows(sessions, ConversationImage)]


@pytest.mark.parametrize("text, body", [(WORDS, WORDS), ("", ""), (None, "")])
@pytest.mark.parametrize("count", [1, 5])
async def test_one_waiting_message_with_its_images(chats, woken, text, body, count):
    sent = picture(text=text, count=count)
    assert await take(chats, sent, sent) == ["stored", "repeated"]
    [row] = await inbound(chats)
    assert (row.state, row.content_kind, row.body) == ("waiting", "image", body)
    assert await images(chats) == [(row.id, each, "waiting", f"F1X{each}") for each in range(1, count + 1)]
    [first, *_] = await rows(chats, ConversationImage)
    assert (first.created_at, first.part_id, first.file_name) == (NOW, None, None)
    assert await told(chats) == [] and woken == [ACTOR] and "F1X1" not in repr(sent)


@pytest.mark.parametrize("columns, reason, notice", [
    ({"count": 6}, "too_many_images", "Your message ha"), ({"images": ()}, "not_text", "Only typed text"),
    ({"content_kind": "other"}, "not_text", "Only typed text"), ({"forwarded": True}, "forwarded", "Only typed text"),
    ({"text": "x" * 4_001}, "too_long", "Your message is"),
])
async def test_refused_as_a_whole(chats, columns, reason, notice):
    assert await take(chats, picture(**columns)) == ["stored"]
    [row] = await inbound(chats)
    assert (row.state, row.state_reason, row.body) == ("failed", reason, None)
    assert await images(chats) == [] and await told(chats) == [notice]


async def test_too_old_keeps_no_image(chats):
    await take(chats, picture(sent_at=NOW - limits.MESSAGE_EXPIRY))
    assert await states(chats) == [("expired", None)] and await images(chats) == []


async def test_switched_off_is_the_notice_of_today(chats, monkeypatch):
    monkeypatch.undo()
    assert intake.IMAGES_ON is False  # IM-6 switches it on, when the worker can wait for the images
    await take(chats, picture())
    assert await states(chats) == [("failed", "not_text")] and await images(chats) == []
    assert await told(chats) == ["Only typed text"]


async def test_a_database_without_a_fixed_place_takes_no_images():
    """A database in memory. Text goes through, and no image row is stored that nobody could load."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, hide_parameters=True)
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with sessions.begin() as db:
            db.add_all([FactoryUser(id=1, display_name="Owner", role="admin"),
                        MailExternalActor(id=ACTOR, actor_key="chat", display_name="Supervisor", token_hash="x")])
            await db.flush()
            db.add(link(1))
        await take(sessions, picture(), message(2))
        assert await states(sessions) == [("failed", "images_unavailable"), ("waiting", None)]
        assert await images(sessions) == [] and await told(sessions) == ["This factory ca"]
    finally:
        await engine.dispose()


async def test_message_and_images_are_stored_together(chats, woken):
    """The database refuses the second image. Slack sends the event again, and then it is no repeat."""
    async with chats() as db:
        with pytest.raises(store.MessageNotStored) as error:
            await intake.receive(db, picture(images=("F1X1", object())), now=NOW)
        await db.commit()
    assert "F1X1" not in str(error.value) and error.value.__context__ is None
    assert await rows(chats, ConversationMessage) == [] == await images(chats) and woken == []
    assert await take(chats, picture()) == ["stored"] and len(await images(chats)) == 1


@pytest.mark.parametrize("limit, window", [(10, MINUTE), (60, timedelta(hours=1))])
async def test_messages_without_words_count_for_the_rate(chats, limit, window):
    step = window / (limit + 5)
    for number in range(limit):
        await take(chats, picture(number, "", sent_at=NOW + number * step), now=NOW + number * step)
        await set_state(chats, state="delivered")
    last = NOW + window - SECOND
    await take(chats, picture(100, "", sent_at=last), message(101, sent_at=last), now=last)
    assert (await states(chats))[-2:] == [("failed", "rate")] * 2


@pytest.mark.parametrize("before, count, age, taken", [
    (95, 5, timedelta(), True), (96, 5, timedelta(), False), (100, 1, timedelta(days=1) - SECOND, False),
    (100, 1, timedelta(days=1), True)])
async def test_images_of_a_day(chats, before, count, age, taken):
    """Over all chats and both directions of one Supervisor. A message without images still goes through."""
    async with chats.begin() as db:
        db.add(link(103, chat_key="D3", actor_id=IDLE_ACTOR))
        await db.flush()
        for link_id, direction, many in ((101, "in", before - 40), (102, "out", 40), (103, "in", 50)):
            old = await store.add_message(
                db, await db.get_one(ConversationLink, link_id), direction=direction, speaker="owner", kind="text",
                state="delivered", now=NOW - age)
            db.add_all([ConversationImage(message_id=old.id, position=each, state="failed", created_at=NOW - age)
                        for each in range(many)])
    await take(chats, picture(count=count), message(2))
    [*_, first, second] = await states(chats)
    assert (first, second) == (("waiting", None) if taken else ("failed", "too_many_images_today"), ("waiting", None))
    assert await told(chats) == ([] if taken else ["Your Supervisor"])


@pytest.mark.parametrize("how", ["edited", "deleted"])
async def test_a_change_takes_the_message_back(chats, how):
    await take(chats, picture(count=2), picture(2))
    await edit(chats, message(), how)
    assert await states(chats) == [("failed", how), ("waiting", None)]
    assert await told(chats) == [TAKEN_BACK[how]]


@pytest.mark.parametrize("how", ["edited", "deleted"])
async def test_a_change_before_the_original(chats, how):
    await edit(chats, message(), how)
    assert await take(chats, picture()) == ["repeated"]
    assert await states(chats) == [("failed", how)] and await images(chats) == []


async def test_code_with_an_image(chats):
    """It never links, and in a linked chat it is cancelled. All ways to the code take an event with images."""
    before = await live(chats)
    assert await take(chats, picture(1, await new_code(chats), chat_key="D9")) == ["ignored"]
    assert await take(chats, picture(2, await new_code(chats))) == ["stored"]
    await edit(chats, picture(3, await new_code(chats)))
    late = picture(4, await new_code(chats))
    await edit(chats, late, "deleted")
    assert await take(chats, late) == ["repeated"]
    assert [row.used_at for row in await rows(chats, ConversationLinkCode)] == [None] * 4
    assert [row.cancelled_at for row in await rows(chats, ConversationLinkCode)][1:] == [NOW] * 3
    assert await live(chats) == before and await images(chats) == []


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: at(-1)})


async def answer(sessions, body="yes"):
    async with sessions() as db:
        yes = await db.scalar(select(ConversationMessage).where(ConversationMessage.body == body))
        found = await evaluate(db, yes, now=at(130))
        return found if isinstance(found, str) else "counts"


async def test_yes_with_an_image_never_counts(sessions, connected):
    async with sessions.begin() as db:
        await ask(db)
    await take(sessions, picture(1, "yes", sent_at=at(60)), now=at(61))
    assert await answer(sessions) == "not_text"


@pytest.mark.parametrize("between, state", [
    (picture(text="", sent_at=at(30)), "waiting"), (picture(text="", sent_at=at(30)), "failed"),
    (picture(count=6, sent_at=at(30)), "failed"), (picture(images=(), sent_at=at(30)), "failed")],
    ids=["waiting", "failed later", "too many", "refused"])
async def test_an_image_between_request_and_yes_stops_it(sessions, connected, between, state):
    async with sessions.begin() as db:
        await ask(db)
    await take(sessions, between, now=at(31))
    if between.images and len(between.images) == 1:
        await change(sessions, update(ConversationMessage).where(ConversationMessage.body == "").values(state=state))
    await take(sessions, message(2, "yes", sent_at=at(60)), now=at(61))
    assert await states(sessions) == [(state, (await inbound(sessions))[0].state_reason), ("waiting", None)]
    assert await answer(sessions) == "other_message"
    await change(sessions, delete(ConversationMessage).where(ConversationMessage.external_message_id == "1.1"))
    assert await answer(sessions) == "counts"  # nothing else stopped it


async def test_an_image_that_arrives_late_takes_the_yes_back(chats):
    async with chats.begin() as db:
        chat = await db.get(ConversationLink, 101)
        request = await store.add_message(db, chat, direction="out", speaker="supervisor", kind="confirmation_request",
                                          state="sent", now=NOW)
        yes = await store.add_message(db, chat, direction="in", speaker="owner", kind="text", state="delivered",
                                      body="yes", now=NOW, sent_at=NOW + MINUTE)
        db.add(ConversationConfirmation(message_id=request.id, answer_message_id=yes.id, state="confirmed", action="a",
                                        target="t", created_at=NOW, fully_sent_at=NOW))
    await take(chats, replace(picture(9, "", **WHATSAPP), sent_at=NOW + SECOND), now=NOW + 2 * MINUTE)
    assert (await rows(chats, ConversationConfirmation))[0].state == "confirmed"  # another chat
    await take(chats, picture(8, "", sent_at=NOW + SECOND), now=NOW + 2 * MINUTE)
    assert (await rows(chats, ConversationConfirmation))[0].state == "cancelled"
