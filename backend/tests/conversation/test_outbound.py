"""A message to the owner and its parts are one write, and the sender hears of it after the commit (v4.7, #2741)."""
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import outbound, signals, store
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
        async with db.begin_nested():
            await enqueue(db, link_id=2)
        assert woken == []
    assert sorted(woken) == [1, 2]
    async with sessions() as db:
        assert (first.speaker, first.kind, first.state, second.in_reply_to_id) == (
            "supervisor", "final", "queued", first.id)
        rows = (await db.scalars(select(ConversationPart).order_by(ConversationPart.id))).all()
        assert [(row.message_id - first.id, row.part_no, row.state) for row in rows] == [
            (0, 1, "waiting"), (0, 2, "waiting"), (0, 3, "waiting"), (1, 1, "waiting"),
            (2, 1, "waiting"), (2, 2, "waiting"), (2, 3, "waiting")]
        parts = [await store.outbound_part(db, row) for row in rows[:4]]
    assert [part.text[:6] for part in parts] == ["(1/3)\n", "(2/3)\n", "(3/3)\n", "short "]
    assert "".join(part.text[6:] for part in parts[:3]) == BODY


@pytest.mark.parametrize("savepoint", [False, True])
async def test_rolled_back_enqueue_sends_nothing(sessions, woken, savepoint):
    """Also when the call is the first write of its transaction. The session goes on and commits."""
    async with sessions() as db:
        part = await db.begin_nested() if savepoint else db
        await enqueue(db)
        await part.rollback()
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
