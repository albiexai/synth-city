"""What the conversation tables hold, and in which order (v4.7, #2739)."""
import asyncio
import logging
import traceback

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.database import (
    ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart, MailExternalActor)
from app.services.conversation import channels, outbound, signals, store
from tests.conversation.conftest import ACTOR, NOW, link

pytestmark = pytest.mark.asyncio

WORDS = "synthetic words of the owner"


async def receive(db, link_id=1, **columns):
    """One stored message of the owner, in the caller's transaction."""
    return await store.add_message(db, await db.get(ConversationLink, link_id), now=NOW, **{
        "direction": "in", "speaker": "owner", "kind": "text", "state": "waiting", "body": WORDS, **columns})


def assert_no_words_logged(caplog):
    for record in caplog.records:
        error = traceback.format_exception(record.exc_info[1]) if record.exc_info else []
        assert WORDS not in " ".join([record.getMessage(), repr(record.args), *error])


@pytest.mark.parametrize("second, allowed", [
    ({"chat_key": "D1"}, False),
    ({"chat_key": "D1", "account_key": "T2:A1"}, True),
    ({"chat_key": "D1", "channel": "whatsapp"}, True),
    ({"receives_unprompted": True}, False),
])
async def test_one_live_link_per_chat(sessions, second, allowed):
    """A chat has one live link, and a Supervisor has one live chat for unprompted messages."""
    async with sessions.begin() as db:
        (await db.get(ConversationLink, 1)).receives_unprompted = True
    async with sessions() as db:
        db.add(link(3, **second))
        if allowed:
            await db.commit()
        else:
            with pytest.raises(IntegrityError):
                await db.commit()


async def test_removed_link_frees_the_chat(sessions):
    async with sessions.begin() as db:
        old = await db.get(ConversationLink, 1)
        old.receives_unprompted, old.removed_at, old.removed_reason = True, NOW, "owner"
    async with sessions.begin() as db:
        db.add(link(3, chat_key="D1", receives_unprompted=True))
    async with sessions() as db:
        assert (await db.scalars(select(ConversationLink.id).where(ConversationLink.chat_key == "D1").order_by(
            ConversationLink.id))).all() == [1, 3]


@pytest.mark.parametrize("column", ["external_message_id", "idempotency_key"])
async def test_same_external_id_is_stored_once(sessions, column):
    """The same holds for the key of a reply. Rows without the value do not collide."""
    async with sessions.begin() as db:
        for columns in ({column: "synthetic-1"}, {}, {}):
            await receive(db, **columns)
    async with sessions.begin() as db:
        with pytest.raises(store.MessageExists):
            await receive(db, **{column: "synthetic-1"})
        assert (await receive(db, **{column: "synthetic-2"})).seq == 4


async def test_same_id_in_another_chat_is_another_message(sessions):
    async with sessions.begin() as db:
        db.add(MailExternalActor(id=8, actor_key="chat-2", display_name="Second", token_hash="y"))
        await db.flush()
        db.add(link(3, actor_id=8))
        for number in (1, 2):
            await receive(db, number, external_message_id="1.1")
        await db.flush()
        for number in (1, 3):  # a reply key belongs to one Supervisor
            await receive(db, number, idempotency_key="key")


async def test_receipt_order_across_two_conversations(sessions):
    """``seq`` counts inside one conversation. A Supervisor's messages go in the order of ``id``."""
    async with sessions.begin() as db:
        rows = [await receive(db, number) for number in (1, 1, 2, 1)]
        assert [row.seq for row in rows] == [1, 2, 1, 3]
        await receive(db, direction="out", speaker="factory", kind="notice", state="queued")
    seen = []
    async with sessions() as db:
        while message := await store.next_waiting(db, ACTOR):
            seen.append(message.id)
            message.state = "delivering"
            await db.flush()
    assert seen == [row.id for row in rows]


async def test_reply_outlives_its_message(sessions):
    """The clean-up after 30 days deletes the older one first."""
    async with sessions.begin() as db:
        message = await receive(db)
        reply = await receive(db, direction="out", kind="final", state="queued", in_reply_to_id=message.id)
        await db.delete(message)
    async with sessions() as db:
        assert (await db.get_one(ConversationMessage, reply.id)).in_reply_to_id is None


async def test_seq_is_unique_under_two_writers(sessions, monkeypatch):
    """The second writer arrives while the first has read the last ``seq`` and not yet written its row."""
    first_has_read, second_is_there, go = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock, reference = store.serialize_policy_write, store._free_reference

    async def asks_for_the_lock(db):
        if first_has_read.is_set():
            second_is_there.set()
        await lock(db)

    async def after_the_read(db):
        (second_is_there if first_has_read.is_set() else first_has_read).set()
        await go.wait()
        return await reference(db)

    async def write():
        async with sessions.begin() as db:
            return (await receive(db)).seq

    monkeypatch.setattr(store, "serialize_policy_write", asks_for_the_lock)
    monkeypatch.setattr(store, "_free_reference", after_the_read)
    async with asyncio.timeout(20):
        writers = [asyncio.create_task(write())]
        await first_has_read.wait()
        writers.append(asyncio.create_task(write()))
        await second_is_there.wait()
        go.set()
        assert await asyncio.gather(*writers) == [1, 2]


@pytest.mark.parametrize("body, cut, expected", [
    ("one two", 4, ["(1/2)\none ", "(2/2)\ntwo"]),
    ("Run:\n```sh\nls\npwd\n```\nDone", 14, ["(1/2)\nRun:\n```sh\nls\n```", "(2/2)\n```sh\npwd\n```\nDone"]),
    ("~~~\na\n```\nb\n~~~", 10, ["(1/2)\n~~~\na\n```\n~~~", "(2/2)\n~~~\nb\n~~~"]),
    ("```\na\n```\nb", 10, ["(1/2)\n```\na\n```\n", "(2/2)\nb"]),
    ("whole", 5, ["whole"]),
])
async def test_part_text_is_the_same_after_a_restart(sessions, body, cut, expected):
    async with sessions.begin() as db:
        message = await receive(db, direction="out", speaker="supervisor", kind="final", state="queued", body=body)
        for number, start in enumerate(range(0, len(body), cut), 1):
            db.add(ConversationPart(
                message_id=message.id, part_no=number, start=start, end=start + cut, state="waiting", created_at=NOW))

    async def read():
        async with sessions() as db:
            parts = (await db.scalars(select(ConversationPart).order_by(ConversationPart.part_no))).all()
            return [await store.outbound_part(db, part) for part in parts]

    before = await read()
    assert [part.text for part in before] == expected
    assert await read() == before


async def test_model_repr_has_no_body(sessions):
    async with sessions.begin() as db:
        message = await receive(db, external_message_id="1.1")
        part = ConversationPart(message_id=message.id, part_no=1, start=0, end=99, state="waiting", created_at=NOW)
        db.add(part)
        await db.flush()
        outbound = await store.outbound_part(db, part)
    request = ConversationConfirmation(message_id=message.id, state="open", action=WORDS, target=WORDS)
    assert outbound.text == WORDS
    assert not [row for row in (message, part, outbound, request) if WORDS in repr(row)]


async def test_no_text_in_driver_logs(sessions, caplog):
    caplog.set_level(logging.DEBUG)
    async with sessions.begin() as db:
        await receive(db, external_message_id="1.1")
    async with sessions() as db:
        assert (await store.next_waiting(db, ACTOR)).body == WORDS
        with pytest.raises(store.MessageExists) as refused:
            await receive(db, external_message_id="1.1")
    assert WORDS not in "".join(traceback.format_exception(refused.value))
    assert_no_words_logged(caplog)


@pytest.mark.parametrize("columns, reaches_the_database", [
    ({"kind": None}, False), ({"state": None}, False), ({"body": [WORDS]}, False), ({"body": WORDS.encode()}, False),
    ({"body": b""}, False),
    ({"content_kind": None}, True),  # PostgreSQL prints the whole row
    ({}, True),  # the driver's error is made here, because hosted CI has no PostgreSQL
], ids=["kind", "state", "list", "bytes", "empty", "database", "driver"])
async def test_refused_write_has_no_text(sessions, caplog, monkeypatch, columns, reaches_the_database):
    caplog.set_level(logging.DEBUG)
    scalar, inserts = AsyncConnection.scalar, []

    async def watched(connection, statement, *args, **kwargs):
        if statement.is_insert:
            inserts.append(statement)
            if not columns:
                raise DBAPIError("INSERT", {}, Exception(f"invalid input for query argument $9: '{WORDS}'"))
        return await scalar(connection, statement, *args, **kwargs)

    async with sessions.begin() as db:
        linked = await db.get(ConversationLink, 1)  # stays loaded, so only add_message can cause a flush
        first = await receive(db)
        # Text that the caller has not written yet. The database cannot store it, so a flush would quote it.
        pending = ConversationConfirmation(
            message_id=first.id, state="open", action=[WORDS], target=WORDS, created_at=NOW)
        db.add(pending)
        db.sync_session.autoflush = True
        with monkeypatch.context() as patch:
            patch.setattr(AsyncConnection, "scalar", watched)
            with pytest.raises(store.MessageNotStored) as refused:
                await receive(db, **columns)
        assert bool(inserts) is reaches_the_database
        # Not even hidden behind the error, where a logger can find it.
        assert refused.value.__context__ is None and refused.value.__cause__ is None
        assert WORDS not in "".join(traceback.format_exception(refused.value)) + repr(refused.value)
        assert (await receive(db)).seq == 2  # the transaction goes on
        assert pending in db.new and linked in db
        db.expunge(pending)
    async with sessions() as db:
        assert (await db.scalars(select(ConversationMessage.seq).order_by(ConversationMessage.id))).all() == [1, 2]
    assert_no_words_logged(caplog)


async def test_characters_that_the_database_cannot_store_are_replaced(sessions):
    """Half an emoji and NUL. One for one, so that the positions of the parts stay right."""
    async with sessions.begin() as db:
        stored = (await receive(db, body="a\ud83d\ud83d b\0 c\ude00 \U0001f600\n")).id
    async with sessions() as db:
        assert (await db.get_one(ConversationMessage, stored)).body == "a\ufffd\ufffd b\ufffd c\ufffd \U0001f600\n"


async def test_nothing_is_set_up_until_it_registers(monkeypatch):
    monkeypatch.setattr(channels, "_connected_since", {})
    monkeypatch.setattr(signals, "_wake", {})
    woken = []
    assert channels.is_set_up("slack") is False and channels.connected_since("slack") is None
    signals.wake_worker(ACTOR), signals.wake_sender(1), signals.wake_signs(1)
    channels.register("slack", lambda: NOW)
    signals.register(worker=lambda number: woken.append(("worker", number)),
                     sender=lambda number: woken.append(("sender", number)))
    assert channels.is_set_up("slack") is True and channels.connected_since("slack") == NOW
    signals.wake_worker(ACTOR), signals.wake_sender(1)
    assert woken == [("worker", ACTOR), ("sender", 1)]


@pytest.mark.parametrize("level", ["session", "connection"])
@pytest.mark.parametrize("wrote_before", [False, True])
async def test_savepoint_of_the_caller_is_refused_before_a_write(sessions, monkeypatch, level, wrote_before):
    """On SQLite the end of the first savepoint is a commit, and then the caller's rollback undoes nothing."""
    async with sessions() as db:
        if wrote_before:
            await store.serialize_policy_write(db)
        with monkeypatch.context() as patch:
            patch.setattr(store, "serialize_policy_write", None)  # the first write of the call
            async with (db if level == "session" else await db.connection()).begin_nested():
                with pytest.raises(RuntimeError, match="^conversation_savepoint_refused$"):
                    await receive(db)
        await db.rollback()
        assert (await db.scalars(select(ConversationMessage.id))).all() == []


@pytest.mark.parametrize("savepoint", ["none", "ended before", "after the lock"])
async def test_rollback_of_the_caller_leaves_no_message(sessions, savepoint):
    async with sessions() as db:
        if savepoint == "after the lock":
            await outbound.lock_transaction(db)
            async with db.begin_nested():
                await receive(db)
        else:
            if savepoint == "ended before":
                async with db.begin_nested():
                    await db.get(ConversationLink, 2)
            await receive(db)
        await db.rollback()
        assert (await db.scalars(select(ConversationMessage.id))).all() == []


@pytest.mark.parametrize("ends", ["the session", "the connection"])
async def test_lock_of_an_ended_transaction_does_not_count(sessions, ends):
    async with sessions() as db:
        await outbound.lock_transaction(db)
        connection = await db.connection()
        if ends == "the session":
            await db.commit()
        else:
            await connection.get_transaction().commit()  # behind the back of the session
            await connection.begin()
        async with (db if ends == "the session" else connection).begin_nested():
            with pytest.raises(RuntimeError, match="^conversation_savepoint_refused$"):
                await receive(db)
