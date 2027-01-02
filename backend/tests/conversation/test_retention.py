"""Conversations are kept for 30 days (CV-R10, #2756). Synthetic rows on a real database with foreign keys on."""
import asyncio
from contextlib import suppress
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationLink, ConversationLinkCode, ConversationMessage,
    ConversationPart,
)
from app.services.conversation import images, retention, worker
from tests.conversation.conftest import ACTOR, NOW, link

pytestmark = pytest.mark.asyncio

_TABLES = {"messages": ConversationMessage, "parts": ConversationPart, "confirmations": ConversationConfirmation,
           "links": ConversationLink, "codes": ConversationLinkCode, "images": ConversationImage}


def ago(days=0, **more):
    return NOW - timedelta(days=days, **more)


def message(number, *, days, **columns) -> ConversationMessage:
    return ConversationMessage(**{
        "id": number, "link_id": 1, "actor_id": ACTOR, "conversation_id": uuid4(), "seq": number, "direction": "in",
        "speaker": "owner", "kind": "text", "channel": "slack", "account_key": "T1:A1", "chat_key": "D1",
        "reference": f"R{number:05d}", "body": "synthetic", "state": "delivered", "created_at": ago(days),
        "state_changed_at": ago(days), **columns,
    })


def part(number, message_id, *, days) -> ConversationPart:
    return ConversationPart(id=number, message_id=message_id, part_no=number, start=0, end=1, state="sent",
                            created_at=ago(days))


def confirmation(number, message_id, *, days, **columns) -> ConversationConfirmation:
    return ConversationConfirmation(id=number, message_id=message_id, state="open", action="act", target="it",
                                    created_at=ago(days), **columns)


def image(number, message_id, **columns) -> ConversationImage:
    return ConversationImage(**{"id": number, "message_id": message_id, "position": number, "state": "waiting",
                                "created_at": ago(29), **columns})


async def store(sessions, *rows):
    async with sessions.begin() as db:
        for table in (ConversationLink, ConversationMessage, ConversationPart, ConversationConfirmation,
                      ConversationLinkCode, ConversationImage):
            db.add_all([row for row in rows if type(row) is table])
            await db.flush()


async def kept(sessions, *names) -> list[list[int]]:
    async with sessions() as db:
        return [list(await db.scalars(select(_TABLES[name].id).order_by(_TABLES[name].id))) for name in names]


async def clean(sessions, now=NOW):
    await retention.delete_old(sessions, now=now)


async def test_day_29_stays_day_31_goes(sessions):
    await store(sessions,
                message(1, days=29), part(1, 1, days=29), confirmation(1, 1, days=29),
                message(2, days=31), part(2, 2, days=31), confirmation(2, 2, days=31),
                message(3, days=29, state="waiting"), message(4, days=31, state="waiting"),
                message(5, days=29), confirmation(5, 5, days=29))
    await clean(sessions)
    assert await kept(sessions, "messages", "parts", "confirmations") == [[1, 3, 5], [1], [1, 5]]


async def test_images_go_with_their_message_or_part(sessions):
    """The row of an image never holds an old message, whatever its own age is (#3395)."""
    await store(sessions, message(1, days=31), image(1, 1), message(2, days=29), image(2, 2),
                message(3, days=29), part(3, 3, days=31), part(4, 3, days=29), image(3, 3, part_id=3),
                image(4, 3, part_id=4))
    await clean(sessions)
    assert await kept(sessions, "messages", "parts", "images") == [[2, 3], [4], [2, 4]]


async def test_an_old_message_waits_for_its_newer_rows(sessions):
    """Each row goes by its own age. Nothing newer is deleted to reach an old message."""
    await store(sessions,
                message(1, days=31), part(1, 1, days=29),
                message(2, days=31), confirmation(2, 2, days=29),
                message(3, days=31), message(4, days=29), confirmation(4, 4, days=29, answer_message_id=3),
                message(5, days=29), part(5, 5, days=31), confirmation(5, 5, days=31))
    await clean(sessions)
    assert await kept(sessions, "messages", "parts", "confirmations") == [[1, 2, 3, 4, 5], [1], [2, 4]]
    await clean(sessions, NOW + timedelta(days=2))  # now every row is older than 30 days
    assert await kept(sessions, "messages", "parts", "confirmations") == [[], [], []]


async def test_a_newer_reply_stays_and_loses_only_its_reference(sessions):
    await store(sessions, message(1, days=31), message(2, days=29, direction="out", in_reply_to_id=1))
    await clean(sessions)
    async with sessions() as db:
        assert [(row.id, row.in_reply_to_id) for row in await db.scalars(select(ConversationMessage))] == [(2, None)]


async def test_removed_links_messages_also_go(sessions):
    """A removed link stays until its last message is gone. A live link stays without any."""
    removed = {"removed_at": ago(31), "removed_reason": "owner"}
    await store(sessions, link(3, **removed), link(4, **removed), link(5, **removed),
                message(1, days=31, link_id=3), message(2, days=29, link_id=4))
    await clean(sessions)
    assert await kept(sessions, "messages", "links") == [[2], [1, 2, 4]]


async def test_codes_go_one_day_after_use_or_expiry(sessions):
    def code(number, *, expires, used=None):
        return ConversationLinkCode(id=number, code_sha256=f"{number:064d}", channel="slack", actor_id=ACTOR,
                                    user_id=1, created_at=ago(2), expires_at=expires, used_at=used)

    later = NOW + timedelta(minutes=5)
    await store(sessions,
                code(1, expires=later, used=ago(hours=25)), code(2, expires=later, used=ago(hours=23)),
                code(3, expires=ago(hours=25)), code(4, expires=ago(hours=23)), code(5, expires=later))
    await clean(sessions)
    assert await kept(sessions, "codes") == [[2, 4, 5]]


async def test_more_than_one_batch_goes_in_one_run(sessions, monkeypatch):
    monkeypatch.setattr(retention, "BATCH", 2)
    await store(sessions, *[message(number, days=31) for number in range(1, 6)],
                *[part(number, number, days=31) for number in range(1, 6)])
    await clean(sessions)
    assert await kept(sessions, "messages", "parts") == [[], []]


@pytest.mark.parametrize("broken", [None, "messages", "images"])
async def test_the_worker_deletes_at_start_and_then_once_an_hour(sessions, monkeypatch, caplog, broken):
    """Also the images of the database whose rows it reads. A failure of one does not stop the other."""
    looked, address = [], str(sessions.kw["bind"].url)
    monkeypatch.setattr(images, "image_folder", lambda url: str(url))

    async def delete_unneeded(folder, given, *, now):
        looked.append((folder, given is sessions, now))
        if broken == "images":
            raise OSError("private name")

    async def fails(*_, **__):
        raise OSError("private name")

    monkeypatch.setattr(images, "delete_unneeded", delete_unneeded)
    if broken == "messages":
        monkeypatch.setattr(retention, "delete_old", fails)
    now, paused, go = [NOW], asyncio.Queue(), asyncio.Queue()

    async def pause(_seconds):
        paused.put_nowait(None)
        await go.get()

    async def turn(minutes=0):
        now[0] += timedelta(minutes=minutes)
        go.put_nowait(None)
        await asyncio.wait_for(paused.get(), 10)
        return (await kept(sessions, "messages"))[0]

    monkeypatch.setattr(worker, "_pause", pause)
    await store(sessions, message(1, days=31))
    running = asyncio.create_task(worker.ConversationWorker(sessions, clock=lambda: now[0]).run())
    try:
        await asyncio.wait_for(paused.get(), 10)
        gone = broken != "messages"
        assert await kept(sessions, "messages") == [[] if gone else [1]]
        await store(sessions, message(2, days=31))
        assert await turn(minutes=59) == ([2] if gone else [1, 2])
        assert await turn(minutes=2) == ([] if gone else [1, 2])
        assert looked == [(address, True, NOW), (address, True, NOW + timedelta(minutes=61))]
        assert ("were not deleted (OSError)" in caplog.text, "private name" in caplog.text) == (broken is not None, False)
    finally:
        running.cancel()
        with suppress(asyncio.CancelledError):
            await running


async def test_text_only_is_said_once(sessions, monkeypatch, caplog):
    """A database without a fixed place has no folder for images."""
    monkeypatch.setattr(images, "image_folder", lambda _: None)
    now = [NOW]
    running = worker.ConversationWorker(sessions, clock=lambda: now[0])
    for _ in range(2):
        await running._delete_old()
        now[0] += timedelta(hours=2)
    assert caplog.text.count("Chat takes text only") == 1
