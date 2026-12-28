"""A message to the owner and its parts are one write, and the sender hears of it after the commit (v4.7, #2741)."""
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.database import ConversationImage, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import notices, outbound, signals, store
from app.services.conversation.images import StoredImage
from tests.conversation.conftest import NOW

pytestmark = pytest.mark.asyncio

BODY = "synthetic words\n" * 500


@pytest.fixture
def woken(monkeypatch):
    links = []
    monkeypatch.setattr(signals, "_wake", {"sender": links.append})
    return links


async def enqueue(db, body=BODY, link_id=1, **columns):
    link = await db.get(ConversationLink, link_id)
    return await outbound.enqueue(db, link, kind="final", body=body, now=NOW, **columns)


async def test_parts_are_stored_with_their_message(sessions, woken):
    async with sessions.begin() as db:
        first = await enqueue(db, idempotency_key="synthetic-key")
        second = await enqueue(db, "short \ud83d", in_reply_to=first)
        with pytest.raises(store.MessageExists):
            await enqueue(db, idempotency_key="synthetic-key")
        async with db.begin_nested():  # a later savepoint of the caller is not the commit
            await db.get(ConversationLink, 2)
        assert woken == []
    assert woken == [1]
    async with sessions() as db:
        assert (first.speaker, first.kind, first.state, second.in_reply_to_id) == (
            "supervisor", "final", "queued", first.id)
        rows = (await db.scalars(select(ConversationPart).order_by(ConversationPart.id))).all()
        assert [(row.message_id - first.id, row.part_no, row.state) for row in rows] == [
            (0, 1, "waiting"), (0, 2, "waiting"), (0, 3, "waiting"), (1, 1, "waiting")]
        parts = [await store.outbound_part(db, row) for row in rows]
    assert [part.text[:6] for part in parts] == ["(1/3)\n", "(2/3)\n", "(3/3)\n", "short "]
    assert "".join(part.text[6:] for part in parts[:3]) == BODY


async def test_rolled_back_enqueue_sends_nothing(sessions, woken):
    """Also when the call is the first write of its transaction. The session goes on and commits."""
    async with sessions() as db:
        await enqueue(db)
        await db.rollback()
        await db.get(ConversationLink, 1)
        await db.commit()
        assert woken == [] and (await db.scalars(select(ConversationPart.id))).all() == []


async def test_message_without_its_parts_is_not_stored(sessions, woken, monkeypatch):
    execute = AsyncConnection.execute

    async def refuses_parts(connection, statement, *args, **kwargs):
        if statement.is_insert and statement.table.name == "conversation_parts":
            raise OSError("synthetic")
        return await execute(connection, statement, *args, **kwargs)

    async with sessions.begin() as db:
        with monkeypatch.context() as patch, pytest.raises(store.MessageNotStored):
            patch.setattr(AsyncConnection, "execute", refuses_parts)
            await enqueue(db)
    async with sessions() as db:
        assert (await db.scalars(select(ConversationMessage.id))).all() == [] and woken == []


@pytest.mark.parametrize("count, stored", [(17, True), (18, False)])
async def test_twenty_parts_count_text_and_images(sessions, woken, count, stored):
    """BODY has three parts. A refused message leaves nothing, and the transaction goes on."""
    files = [StoredImage(f"{number:032x}-1.png", "image/png", number, f"{number:064x}")
             for number in range(1, count + 1)]
    async with sessions.begin() as db:
        if stored:
            message = await enqueue(db, images=files)
        else:
            with pytest.raises(outbound.TooManyParts, match="^conversation_too_many_parts$"):
                await enqueue(db, images=files)
    async with sessions() as db:
        parts = (await db.scalars(select(ConversationPart).order_by(ConversationPart.part_no))).all()
        rows = (await db.scalars(select(ConversationImage).order_by(ConversationImage.position))).all()
        messages = (await db.scalars(select(ConversationMessage.id))).all()
        assert (len(messages), len(parts), len(rows), woken) == ((1, 20, 17, [1]) if stored else (0, 0, 0, []))
        if stored:
            assert [part.part_no for part in parts] == list(range(1, 21)) and {row.state for row in rows} == {"ready"}
            assert {(part.start, part.end) for part in parts[3:]} == {(0, 0)}
            assert [(row.part_id, row.message_id, row.file_name) for row in rows] == [
                (part.id, message.id, file.file_name) for part, file in zip(parts[3:], files, strict=True)]
            shown = [await store.outbound_part(db, part) for part in parts]
            assert [part.text[:7] for part in shown[:3]] == ["(1/3)\ns", "(2/3)\ns", "(3/3)\ns"]
            assert [(part.text, part.image) for part in shown[3:]] == [("", row) for row in rows]


@pytest.mark.parametrize("wrote_before", [False, True])
async def test_savepoint_of_the_caller_is_refused_before_a_write(sessions, woken, monkeypatch, wrote_before):
    """On SQLite its end can be a commit, and then the caller's rollback undoes nothing."""
    async with sessions.begin() as db:
        message = await enqueue(db, "synthetic")
    woken.clear()
    monkeypatch.setattr(outbound, "serialize_policy_write", None)  # the lock is a write on SQLite
    async with sessions() as db:
        if wrote_before:
            await store.serialize_policy_write(db)
        async with db.begin_nested():
            with pytest.raises(RuntimeError, match="^conversation_savepoint_refused$"):
                await enqueue(db)
            with pytest.raises(RuntimeError, match="^conversation_savepoint_refused$"):
                await notices.notify(db, message, "expired", now=NOW)
        await db.rollback()
        assert (await db.scalars(select(ConversationMessage.id))).all() == [message.id] and woken == []
