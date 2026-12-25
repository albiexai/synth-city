"""One-time codes tie a chat to its user's own Supervisor (v4.7, #2740)."""
import asyncio
import hashlib
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.sql.dml import Update

from app.models.database import (
    AgentTeamPreset, ConversationLink, ConversationLinkCode, ConversationMessage, FactoryAuditEvent, FactoryUser,
    MailExternalActor, TeamDirector,
)
from app.services.conversation import limits, links
from tests.conversation.conftest import ACTOR, NOW, link

pytestmark = pytest.mark.asyncio

OTHER_ACTOR = 8  # of user 2
IDLE_ACTOR = 9  # of user 1, serves no team
ADMIN = {"actor_kind": "user", "actor_user_id": 2}


@pytest_asyncio.fixture
async def factory(sessions):
    """Two users. Each directs one team that their own Supervisor serves. No chat is linked."""
    links._attempts.clear()
    async with sessions.begin() as db:
        await db.execute(delete(ConversationLink))
        await db.execute(update(MailExternalActor).values(owner_user_id=1))
        db.add(FactoryUser(id=2, display_name="Second", role="admin"))
        await db.flush()
        db.add_all([MailExternalActor(id=number, actor_key=f"chat{number}", display_name="Supervisor",
                                      token_hash=f"x{number}", owner_user_id=user)
                    for number, user in ((OTHER_ACTOR, 2), (IDLE_ACTOR, 1))])
        await db.flush()
        db.add_all([AgentTeamPreset(id=user, name=f"Team {user}", supervisor_actor_id=actor)
                    for user, actor in ((1, ACTOR), (2, OTHER_ACTOR))])
        await db.flush()
        db.add_all([TeamDirector(preset_id=user, user_id=user) for user in (1, 2)])
    yield sessions
    links._attempts.clear()


async def new_code(sessions, user_id=1, actor_id=ACTOR, channel="slack", now=NOW) -> str:
    async with sessions.begin() as db:
        return (await links.create_code(db, user_id=user_id, channel=channel, actor_id=actor_id, now=now))[0]


async def send(sessions, text, chat="D1", event="1.1", now=NOW, sender="U1", roll_back=False,
               **columns) -> int | None:
    """The chat sends one message. The answer is the id of the new link."""
    async with sessions.begin() as db:
        made = await links.redeem_code(db, text=text, now=now, **{
            "channel": "slack", "account_key": "T1:A1", "chat_key": chat, "sender_key": sender,
            "sender_alt_key": None, "external_message_id": event, "sent_at": now, "content_kind": "text",
            "entry_method": "typed", "forwarded": False, "edited": False, **columns})
        if roll_back:
            await db.rollback()
        return made and made.id


async def rows(sessions, model):
    async with sessions() as db:
        return (await db.scalars(select(model).order_by(model.id))).all()


async def live(sessions):
    return [(row.chat_key, row.actor_id) for row in await rows(sessions, ConversationLink) if row.removed_at is None]


async def change(sessions, statement):
    async with sessions.begin() as db:
        await db.execute(statement)


async def test_code_works_once(factory):
    code = await new_code(factory)
    assert await send(factory, code.lower(), sender_alt_key="L1")
    assert await send(factory, code, chat="D2", event="1.2") is None
    [made] = await rows(factory, ConversationLink)
    assert (made.channel, made.account_key, made.chat_key, made.sender_key, made.sender_alt_key) == (
        "slack", "T1:A1", "D1", "U1", "L1")
    assert (made.actor_id, made.owner_user_id, made.linked_at, made.receives_unprompted) == (ACTOR, 1, NOW, True)
    [stored] = await rows(factory, ConversationLinkCode)
    assert stored.code_sha256 == hashlib.sha256(code.upper().encode()).hexdigest()
    assert (stored.used_at, stored.cancelled_at) == (NOW, None)


async def test_two_redeemers_one_wins(factory, monkeypatch):
    """The second one arrives while the first stands directly before its UPDATE."""
    code = await new_code(factory)
    first_is_there, second_is_there, go = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock = links.serialize_policy_write

    async def asks_for_the_lock(db):
        if first_is_there.is_set():
            second_is_there.set()
        await lock(db)
        execute = db.execute

        async def before_the_update(statement, *args, **kwargs):
            if isinstance(statement, Update) and statement.table.name == "conversation_link_codes":
                first_is_there.set()
                await go.wait()
            return await execute(statement, *args, **kwargs)

        db.execute = before_the_update

    monkeypatch.setattr(links, "serialize_policy_write", asks_for_the_lock)
    async with asyncio.timeout(20):
        redeemers = [asyncio.create_task(send(factory, code))]
        await first_is_there.wait()
        redeemers.append(asyncio.create_task(send(factory, code, chat="D2", event="1.2")))
        await second_is_there.wait()
        go.set()
        first, second = await asyncio.gather(*redeemers)
    assert first and second is None
    assert await live(factory) == [("D1", ACTOR)]


async def test_expired_and_cancelled_codes_fail(factory):
    """A new code cancels only the older one of the same user and channel."""
    old = await new_code(factory)
    others = [await new_code(factory, 2, OTHER_ACTOR), await new_code(factory, channel="whatsapp")]
    code = await new_code(factory)
    assert await send(factory, old) is None
    assert await send(factory, code, now=NOW + limits.LINK_CODE_EXPIRY) is None
    assert await send(factory, code, channel="whatsapp") is None
    assert await live(factory) == []
    assert await send(factory, code, now=NOW + limits.LINK_CODE_EXPIRY - timedelta(seconds=1))
    assert await send(factory, others[0], chat="D2", event="1.2")
    assert await send(factory, others[1], channel="whatsapp")


@pytest.mark.parametrize("columns", [
    {"forwarded": True}, {"edited": True}, {"content_kind": "image"}, {"entry_method": "voice"},
    {"entry_method": "unknown"},
])
async def test_forwarded_or_edited_code_fails(factory, columns):
    code = await new_code(factory)
    for _ in range(limits.LINK_ATTEMPTS_PER_SENDER):  # it is not an attempt
        assert await send(factory, code, **columns) is None
    assert await send(factory, code)


@pytest.mark.parametrize("text, expected", [
    ("link-ABCDEFGH", True), ("LINK-abcd2345", True), ("tomorrow", False), ("link-tomorrow1", False),
    ("link-seven77", False), ("link-ABCDEFGH\n", False), (" link-ABCDEFGH", False), ("link ABCDEFGH", False),
    ("lin\u212a-ABCDEFGH", False), ("link-ABCDEFG\u017f", False), ("", False),
])
async def test_ordinary_word_of_eight_letters_is_not_a_code(text, expected):
    """The last two look like K and s to a pattern that ignores case."""
    assert links.is_code_text(text) is expected


async def test_sixth_attempt_fails_even_when_right(factory):
    code = await new_code(factory)
    for number in range(limits.LINK_ATTEMPTS_PER_SENDER):
        assert await send(factory, "link-22222222", event=f"2.{number}") is None
    assert await send(factory, code) is None
    assert await send(factory, code, sender="U9", sender_alt_key="U1") is None
    assert await send(factory, code, account_key="T2:A1")  # another account's U1 is another person
    later = NOW + limits.LINK_ATTEMPT_WINDOW
    assert await send(factory, await new_code(factory, now=later), now=later)


async def test_the_factory_has_a_limit_too(factory):
    """What one sender tries beyond their own limit does not lock out the others."""
    code = await new_code(factory)
    for number in range(limits.LINK_ATTEMPTS_PER_FACTORY):
        await send(factory, "link-22222222")
    for number in range(limits.LINK_ATTEMPTS_PER_FACTORY - limits.LINK_ATTEMPTS_PER_SENDER - 1):
        await send(factory, "link-22222222", sender=f"S{number}")
    assert await send(factory, code, sender="U2")
    code = await new_code(factory)
    assert await send(factory, code, chat="D2", event="1.2", sender="U3") is None


async def test_unlinked_text_is_not_stored(factory):
    code = await new_code(factory)
    for text in ("synthetic words", "tomorrow", f"{code} please"):
        for _ in range(limits.LINK_ATTEMPTS_PER_SENDER):
            assert await send(factory, text) is None
    assert await send(factory, "link-22222222") is None
    assert await rows(factory, ConversationMessage) == []
    assert await send(factory, code)


@pytest.mark.parametrize("statement", [
    update(FactoryUser).where(FactoryUser.id == 1).values(removed_at=NOW),
    update(MailExternalActor).where(MailExternalActor.id == ACTOR).values(revoked_at=NOW),
    update(MailExternalActor).where(MailExternalActor.id == ACTOR).values(owner_user_id=2),
    delete(TeamDirector).where(TeamDirector.user_id == 1),
], ids=["user", "actor", "owner", "team"])
async def test_code_of_a_removed_user_fails(factory, statement):
    """The same holds when the Supervisor was revoked, changed its owner or lost its last team."""
    code = await new_code(factory)
    await change(factory, statement)
    assert await send(factory, code) is None
    assert await live(factory) == [] == await rows(factory, ConversationMessage)


async def test_actor_without_a_team_is_not_offered(factory):
    async with factory() as db:
        assert await links.users_supervisors(db, 1) == [ACTOR]
    for actor in (IDLE_ACTOR, OTHER_ACTOR):
        with pytest.raises(links.LinkError, match="^conversation_no_supervisor$"):
            await new_code(factory, actor_id=actor)
    assert await rows(factory, ConversationLinkCode) == []


async def test_dead_link_is_replaced_by_its_owner_only(factory):
    async with factory.begin() as db:
        db.add(link(100, chat_key="D1", actor_id=IDLE_ACTOR, receives_unprompted=True))
    foreign, own = await new_code(factory, 2, OTHER_ACTOR), await new_code(factory)
    assert await send(factory, foreign) is None
    assert await live(factory) == [("D1", IDLE_ACTOR)]
    assert await send(factory, own)
    assert await live(factory) == [("D1", ACTOR)]
    [old] = [row for row in await rows(factory, ConversationLink) if row.removed_at is not None]
    assert (old.removed_at, old.removed_reason) == (NOW, "replaced")
    assert await send(factory, foreign, chat="D2", event="1.2")  # it still works in its own chat


@pytest.mark.parametrize("columns, attempts_of", [
    ({}, []), ({}, ["U1"] * limits.LINK_ATTEMPTS_PER_SENDER),
    ({}, [f"S{number}" for number in range(limits.LINK_ATTEMPTS_PER_FACTORY)]),
    ({"forwarded": True}, []), ({"edited": True}, []), ({"entry_method": "unknown"}, []),
    ({"content_kind": "image"}, []),
], ids=["plain", "sender limit", "factory limit", "forwarded", "edited", "not typed", "not text"])
async def test_code_in_a_linked_chat_is_cancelled(factory, columns, attempts_of):
    """It was shown in the wrong place. The chat keeps its link, and nothing there counts as an attempt."""
    used = await new_code(factory)
    assert await send(factory, used)
    links._attempts.clear()
    for number, sender in enumerate(attempts_of):
        await send(factory, "link-22222222", chat="D3", event=f"3.{number}", sender=sender)
    before = list(links._attempts)
    assert len(before) == len(attempts_of)
    for number, (user, actor) in enumerate(((1, ACTOR), (2, OTHER_ACTOR))):
        code = await new_code(factory, user, actor)
        for text in ("link-22222222", used, code):
            assert await send(factory, text, event=f"2.{number}", **columns) is None
        first, *_, last = await rows(factory, ConversationLinkCode)
        assert (first.used_at, first.cancelled_at, last.used_at, last.cancelled_at) == (NOW, None, None, NOW)
    assert list(links._attempts) == before
    assert await live(factory) == [("D1", ACTOR)]


async def test_code_in_an_edit_of_a_known_message_is_cancelled(factory):
    """An edit has the id of its original. The same id without an edit is a repeat and changes nothing."""
    assert await send(factory, await new_code(factory))
    code, attempts = await new_code(factory), len(links._attempts)
    for edited, cancelled_at in ((False, None), (True, NOW)):
        assert await send(factory, code, edited=edited) is None
        assert (await rows(factory, ConversationLinkCode))[-1].cancelled_at == cancelled_at
    assert len(links._attempts) == attempts and len(await rows(factory, ConversationMessage)) == 1
    assert await live(factory) == [("D1", ACTOR)]


async def test_cancelling_belongs_to_the_callers_transaction(factory):
    assert await send(factory, await new_code(factory))
    code = await new_code(factory)
    assert await send(factory, code, event="1.2", roll_back=True) is None
    assert (await rows(factory, ConversationLinkCode))[-1].cancelled_at is None
    assert await send(factory, code, event="1.2") is None
    assert (await rows(factory, ConversationLinkCode))[-1].cancelled_at == NOW


async def test_replacing_a_link_and_marking_the_code_is_one_transaction(factory, monkeypatch):
    async with factory.begin() as db:
        db.add(link(100, chat_key="D1", actor_id=IDLE_ACTOR))
    code = await new_code(factory)

    async def fails(*args, **kwargs):
        raise RuntimeError("synthetic")

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="^synthetic$"):
        patch.setattr(links, "add_message", fails)
        await send(factory, code)
    assert await live(factory) == [("D1", IDLE_ACTOR)]
    assert await send(factory, code)


async def test_repeated_code_event_changes_nothing(factory):
    code = await new_code(factory)
    made = await send(factory, code)
    [message] = await rows(factory, ConversationMessage)
    assert (message.link_id, message.kind, message.external_message_id, message.body) == (
        made, "link_code", "1.1", None)
    assert (message.direction, message.speaker, message.state, message.state_reason) == (
        "in", "owner", "failed", "link_code")
    for _ in range(limits.LINK_ATTEMPTS_PER_SENDER):  # a repeat is not an attempt
        assert await send(factory, code) is None
    assert len(await rows(factory, ConversationMessage)) == 1
    async with factory.begin() as db:
        await links.remove_link(db, made, reason="owner", now=NOW, recording_actor=ADMIN)
    later = await new_code(factory)
    assert await send(factory, later) is None  # the event of the first code again
    assert await send(factory, later, event="1.2")


async def test_last_link_receives_unprompted_messages(factory):
    made = [await send(factory, await new_code(factory), chat=f"D{number}", event=f"1.{number}")
            for number in range(3)]

    async def receivers():
        return [row.id for row in await rows(factory, ConversationLink)
                if row.receives_unprompted and row.removed_at is None]

    assert await receivers() == made[:1]
    for number, expected in ((0, []), (1, made[2:]), (1, made[2:])):
        async with factory.begin() as db:
            await links.remove_link(db, made[number], reason="owner", now=NOW, recording_actor=ADMIN)
        assert await receivers() == expected


async def test_audit_names_no_chat_and_no_code(factory):
    code = await new_code(factory)
    made = await send(factory, code)
    for _ in range(2):  # the second removal changes nothing
        async with factory.begin() as db:
            await links.remove_link(db, made, reason="owner", now=NOW, recording_actor=ADMIN)
    events = await rows(factory, FactoryAuditEvent)
    assert [(event.event_kind, event.actor_user_id, event.sanitized_reason) for event in events] == [
        ("conversation_link.code_created", 1, None), ("conversation_link.linked", 1, None),
        ("conversation_link.removed", 2, "owner")]
    for event in events:
        assert event.after_values == {"channel": "slack", "supervisor_actor_id": ACTOR}
        stored = str({column.name: getattr(event, column.name) for column in event.__table__.columns})
        assert not [value for value in (code, code[5:], "T1:A1", "D1", "U1") if value in stored]
