"""A reply with images or files is stored as a whole and once (v4.7, #3404, #3482).

Every call goes through the real app and gates.
"""
import asyncio
import errno
import json
import os
from datetime import datetime
from tempfile import SpooledTemporaryFile

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import conversation_agent
from app.config import settings
from app.models.database import (
    AgentTeamPreset, ConversationImage, ConversationLink, ConversationPart, SupervisorSession,
)
from app.services.agent_bridge.attachments import image_type
from app.services.conversation import images, limits, replies
from mcp_shim import agent_mail_server as shim
from tests import auth_clients as callers
from tests.conversation.test_images import PNG, TYPES, layout as layout
from tests.conversation.test_replies import (
    ASK, MARK, NOT_BOUND, OTHER_SESSION, REPLIES, SESSION, app as app, body_of, call, change, choose, heard,
    pane as pane, said, sent,
)

# One mode of installation is enough here: ``test_images`` has both.
pytestmark = [
    pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.parametrize("layout", ["quick_start"], indirect=True)]

ONE, TWO = PNG + b"1", b"\xff\xd8\xff" + b"2" * 900
PDF, TABLE = b"%PDF-1.7\n\xe2 synthetic", "año;1\n".encode()
INVALID = (400, "conversation_request_invalid")
BUSY = (503, "conversation_files_busy")
UNREADABLE = (404, "conversation_file_unreadable")
WRONG = (422, "conversation_file_wrong_type")


@pytest.fixture(autouse=True)
def folder(sessions, monkeypatch, layout):  # noqa: F811
    find = images.image_folder
    monkeypatch.setattr(images, "image_folder", lambda address: find(address, layout))
    monkeypatch.setattr(conversation_agent, "_one_at_a_time", asyncio.Lock())  # each test has its own loop
    return images.image_folder(sessions.kw["bind"].url).path


def files(folder) -> list[str]:
    return sorted(os.listdir(folder)) if folder.is_dir() else []


def form(reference, *pictures, number=None, **fields) -> dict:
    """Each one is the bytes, or the bytes and their type. Without a type it is the one of an image."""
    typed = [picture if isinstance(picture, tuple) else (picture, (image_type(picture) or ("image/png",))[0])
             for picture in pictures]
    reply = call(reference, **fields) | {"files": len(pictures) if number is None else number}
    return {"data": {"reply": json.dumps(reply)},
            "files": [("file", (f"{MARK}.png", *picture)) for picture in typed]}


async def raw(caller, fields) -> tuple[bytes, dict]:
    request = caller.build_request("POST", REPLIES, **fields)
    return await request.aread(), {"Content-Type": request.headers["Content-Type"]}


async def post(caller, fields, during=None):
    """Send the form. ``during`` runs when the route has read the first half of it."""
    if during is None:
        return await caller.post(REPLIES, **fields)
    body, headers = await raw(caller, fields)

    async def content():
        yield body[:len(body) // 2]
        await during()
        yield body[len(body) // 2:]

    return await caller.post(REPLIES, content=content(), headers=headers)


class Stop:
    """Holds one call in the middle of its body."""

    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.go.wait()


async def test_a_reply_with_images_is_stored_as_a_whole(pane, sessions, folder):
    answer = await post(pane, form(await heard(sessions), ONE, TWO))
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store", answer.text
    assert (answer.json()["state"], answer.json()["parts_total"]) == ("queued", 3)
    assert await sent(sessions) == [(2, "final")]
    async with sessions() as db:
        rows = (await db.scalars(select(ConversationImage).order_by(ConversationImage.position))).all()
        parts = (await db.scalars(select(ConversationPart.id).order_by(ConversationPart.part_no))).all()
    assert [(row.position, row.part_id, row.state, row.mime_type) for row in rows] == [
        (1, parts[1], "ready", "image/png"), (2, parts[2], "ready", "image/jpeg")]
    assert [(folder / row.file_name).read_bytes() for row in rows] == [ONE, TWO]
    assert files(folder) == sorted(row.file_name for row in rows)
    await choose(sessions, 1)
    assert (await post(pane, form(None, ONE, idempotency_key="synthetic-key-2"))).status_code == 200
    assert await sent(sessions) == [(2, "final"), (1, "unprompted")]


@pytest.mark.parametrize("sending", [
    {extension: TYPES[extension][::-1] for extension in TYPES},
    {"pdf": (PDF, "application/pdf"), "txt": (TABLE, "text/plain"), "md": (b"# A report", "text/markdown"),
     "csv": (TABLE, "text/csv"), "json": (b"{}", "application/json")},
], ids=["images", "files"])
async def test_each_type_is_stored_with_its_own_ending(pane, sessions, folder, sending):
    answer = await post(pane, form(await heard(sessions), *sending.values()))
    assert (answer.status_code, answer.json()["parts_total"]) == (200, 1 + len(sending)), answer.text
    async with sessions() as db:
        rows = (await db.scalars(select(ConversationImage).order_by(ConversationImage.position))).all()
    assert [((folder / row.file_name).read_bytes(), row.mime_type) for row in rows] == [*sending.values()]
    assert [row.file_name.rpartition(".")[2] for row in rows] == [*sending] and len(files(folder)) == len(rows)


async def test_two_equal_calls_at_once_store_one_reply(pane, sessions, folder):
    """The second one waits for its turn, and does not read its body before."""
    fields, first, second = form(await heard(sessions), ONE, TWO), Stop(), Stop()
    second.go.set()
    async with asyncio.timeout(20):
        slow = asyncio.create_task(post(pane, fields, first))
        await first.reached.wait()
        fast = asyncio.create_task(post(pane, fields, second))
        while not conversation_agent._one_at_a_time._waiters:
            await asyncio.sleep(0)
        assert not second.reached.is_set()
        first.go.set()
        answers = [await slow, await fast]
    assert [answer.status_code for answer in answers] == [200, 200] and answers[0].json() == answers[1].json()
    assert await sent(sessions) == [(2, "final")] and len(files(folder)) == 2 and second.reached.is_set()


async def test_the_same_key_with_other_images_is_refused(pane, sessions, folder):
    reference = await heard(sessions)
    assert (await post(pane, form(reference, ONE, TWO))).status_code == 200
    stored = files(folder)
    for pictures in ((ONE, ONE), (TWO, ONE), (ONE,)):
        assert said(await post(pane, form(reference, *pictures))) == (409, "conversation_key_reused")
    assert said(await pane.post(REPLIES, json=call(reference))) == (409, "conversation_key_reused")
    assert files(folder) == stored and await sent(sessions) == [(2, "final")]


async def test_the_same_key_with_another_type_is_refused(pane, sessions, folder):
    """The bytes are the same, so only the type tells the two calls apart."""
    reference = await heard(sessions)
    first, repeat = [await post(pane, form(reference, ONE, (TABLE, "text/csv"))) for _ in range(2)]
    assert first.status_code == 200 and first.json() == repeat.json()
    for other in ("text/plain", "text/markdown", "application/json"):
        assert said(await post(pane, form(reference, ONE, (TABLE, other)))) == (409, "conversation_key_reused")
    assert await sent(sessions) == [(2, "final")] and len(files(folder)) == 2


async def test_the_daily_limit_does_not_count_a_repeat(pane, sessions, folder, monkeypatch):
    monkeypatch.setattr(limits, "IMAGES_PER_SUPERVISOR_PER_DAY", 3)
    reference = await heard(sessions)
    first, repeat = [await post(pane, form(reference, ONE, TWO)) for _ in range(2)]
    assert first.status_code == 200 and first.json() == repeat.json()
    more = form(reference, ONE, TWO, idempotency_key="synthetic-key-2")
    assert said(await post(pane, more)) == (429, "conversation_files_limit") and len(files(folder)) == 2
    assert (await post(pane, form(reference, ONE, idempotency_key="synthetic-key-2"))).status_code == 200
    assert (await pane.post(REPLIES, json=call(reference, idempotency_key="synthetic-key-3"))).status_code == 200


@pytest.mark.parametrize("model, key, values, refusal", [
    (SupervisorSession, SESSION, {"state": "stopping"}, NOT_BOUND),
    (SupervisorSession, SESSION, {"state": "stopped", "ended_at": datetime(2026, 12, 27)}, NOT_BOUND),
    (ConversationLink, 2, {"removed_at": datetime(2026, 12, 27)}, (409, "conversation_link_removed")),
    (AgentTeamPreset, 1, {"supervisor_actor_id": None}, (409, "conversation_link_removed")),
])
async def test_what_ends_during_the_upload_is_refused(pane, sessions, folder, model, key, values, refusal):
    async def end():
        await change(sessions, model, key, **values)

    assert said(await post(pane, form(await heard(sessions), ONE), end)) == refusal
    assert files(folder) == [] and await sent(sessions) == []


async def test_no_database_session_is_open_during_the_upload_and_the_deletion(pane, sessions, folder, monkeypatch):
    pool, reference, delete = sessions.kw["bind"].pool, await heard(sessions), images.delete_files
    before, seen = pool.checkedout(), []

    async def look(*_):
        seen.append(pool.checkedout())

    async def look_and_delete(*args):
        await look()
        await delete(*args)

    async with sessions() as db:
        await db.scalar(select(1))
        await look()
    monkeypatch.setattr(images, "delete_files", look_and_delete)
    assert (await post(pane, form(reference, ONE), look)).status_code == 200 and seen == [before + 1, before]
    assert (await post(pane, form(reference, TWO))).status_code == 409 and seen[2:] == [before]  # refused
    assert (await post(pane, form(reference, ONE))).status_code == 200 and seen[3:] == [before]  # a repeat
    assert len(files(folder)) == 1


async def test_the_wait_for_the_turn_and_a_slow_upload_end(pane, sessions, folder, monkeypatch):
    reference = await heard(sessions)

    async def others():
        monkeypatch.setattr(limits, "REPLY_IMAGES_TIME", limits.PASTE_READ_INTERVAL)
        assert said(await post(pane, form(reference, ONE, idempotency_key="synthetic-key-2"))) == BUSY
        assert said(await pane.post(REPLIES, json={"idempotency_key": "synthetic-key"})) == BUSY

    async with asyncio.timeout(20):
        assert (await post(pane, form(reference, ONE), others)).status_code == 200
        stored = files(folder)
        assert said(await post(pane, form(reference, ONE, idempotency_key="synthetic-key-2"), Stop())) == BUSY
        monkeypatch.undo()
    assert files(folder) == stored and not conversation_agent._one_at_a_time.locked()


async def test_the_state_of_a_key_alone(app, pane, sessions):  # noqa: F811
    """During the upload the answer waits. "Unknown" would make the Supervisor send the reply again."""
    fields, stop, question = form(await heard(sessions), ONE), Stop(), {"idempotency_key": "synthetic-key"}
    assert said(await pane.post(REPLIES, json=question)) == UNREADABLE
    async with asyncio.timeout(20):
        upload = asyncio.create_task(post(pane, fields, stop))
        await stop.reached.wait()
        state = asyncio.create_task(pane.post(REPLIES, json=question))
        while not conversation_agent._one_at_a_time._waiters:
            await asyncio.sleep(0)
        stop.go.set()
        assert (await upload).json() == (await state).json() and upload.result().status_code == 200
    assert said(await pane.post(REPLIES, json={"idempotency_key": f"{MARK}!"})) == (422, "conversation_key_invalid")
    async with sessions() as db, callers.supervisor(app, db, session_id=OTHER_SESSION) as other:
        assert said(await other.post(REPLIES, json=question)) == UNREADABLE


@pytest.mark.parametrize("pictures, fields, expected", [
    ([ONE, MARK.encode() * 9], {}, WRONG),
    ([ONE, f"%PDF-1.7 {MARK}".encode()], {}, WRONG),
    ([ONE, (ONE, "image/jpeg")], {}, WRONG),
    ([ONE, (ONE, "application/pdf")], {}, WRONG),
    ([ONE, (ONE, "text/plain")], {}, WRONG),
    ([ONE, (PDF, "text/plain")], {}, WRONG),
    ([ONE, (MARK.encode(), "application/pdf")], {}, WRONG),
    ([ONE, (f"<!doctype html>{MARK}".encode(), "text/markdown")], {}, WRONG),
    ([ONE, (f"{MARK} \x1b[31m".encode(), "text/plain")], {}, (422, "conversation_file_unsafe_characters")),
    ([ONE, (MARK.encode() + b"\xf1", "text/csv")], {}, (422, "conversation_file_not_utf8")),
    ([ONE, (b"", "application/octet-stream")], {}, (422, "conversation_file_empty")),
    ([(TABLE, "text/csv")], ASK, (422, "conversation_files_not_allowed")),
    ([ONE, b""], {}, (422, "conversation_file_empty")),
    ([ONE, TWO + b"2" * 100], {}, (422, "conversation_file_too_large")),
    ([TWO, TWO, TWO], {}, (413, "conversation_files_too_large")),
    ([ONE] * 6, {}, INVALID),
    ([], {"number": 1}, INVALID),
    ([ONE], {"number": 2}, INVALID),
    ([ONE], {"number": None, "files": MARK}, INVALID),
    ([ONE], {"number": True}, INVALID),  # JSON true is an int for Python, and equals 1
    ([ONE], {"kind": MARK}, INVALID),
    ([ONE], {"body": None}, INVALID),
    ([ONE], {MARK: MARK}, INVALID),
    ([ONE], {"body": " \n"}, (422, "conversation_body_empty")),
    ([ONE], ASK, (422, "conversation_files_not_allowed")),
    ([ONE, ONE], {"body": body_of(19)}, (422, "conversation_body_too_long")),
])
async def test_a_refusal_leaves_no_file_and_repeats_no_input(
        pane, sessions, folder, monkeypatch, caplog, pictures, fields, expected):
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", 1_000)
    monkeypatch.setattr(limits, "REPLY_IMAGES_MAX_BYTES", 2_500)
    sending = form(await heard(sessions), *pictures, **{name: fields[name] for name in fields if name != "files"})
    if "files" in fields:
        sending["data"]["reply"] = sending["data"]["reply"].replace('"files": 1', f'"files": "{MARK}"')
    if not pictures:
        sending["files"] = [("other", (MARK, ONE))]
    answer = await post(pane, sending)
    assert said(answer) == expected
    assert MARK not in answer.text + caplog.text and files(folder) == [] and await sent(sessions) == []


@pytest.mark.parametrize("header", [
    "", "Content-Type: \r\n", *(f"Content-Type: {name}\r\n" for name in (
        MARK, "application/octet-stream", "image/svg+xml", "text/html", f"image/png; name={MARK}", "image/png, text/csv"))])
async def test_a_type_that_is_not_in_the_list_is_refused(pane, sessions, folder, caplog, header):
    """Also when the bytes are an image. Nothing is written then."""
    body, headers = await raw(pane, form(await heard(sessions), ONE))
    line = b"Content-Type: image/png\r\n"
    assert body.count(line) == 1
    answer = await pane.post(REPLIES, content=body.replace(line, header.encode()), headers=headers)
    assert said(answer) == WRONG and MARK not in answer.text + caplog.text
    assert not folder.exists() and await sent(sessions) == []


async def test_a_broken_form_is_refused(pane, sessions, folder, caplog):
    body, headers = await raw(pane, form(await heard(sessions), ONE, TWO))
    assert body.isascii() is False and b'"body": "Done."' in body
    for content in (body[:-500], b"", MARK.encode(), body.replace(b"Done.", b"D\xffne."),
                    body.replace(b'name="file"', b'name="reply"')):
        answer = await pane.post(REPLIES, content=content, headers=headers)
        assert said(answer) == INVALID and MARK not in answer.text + caplog.text
    assert files(folder) == [] and await sent(sessions) == []


async def test_a_body_without_an_end_is_not_read_to_the_end(pane, sessions, monkeypatch):
    monkeypatch.setattr(limits, "REPLY_IMAGES_MAX_BYTES", 2_500)
    body, headers = await raw(pane, form(await heard(sessions), TWO))
    read = []

    async def content():
        yield body[:-100]
        for number in range(1_000):
            read.append(number)
            yield b"2" * 10_000

    answer = await pane.post(REPLIES, content=content(), headers=headers)
    assert said(answer) == (413, "conversation_files_too_large") and len(read) < 100


async def test_twenty_parts_with_the_images_are_accepted(pane, sessions):
    answer = await post(pane, form(await heard(sessions), ONE, body=body_of(19)))
    assert (answer.status_code, answer.json()["parts_total"]) == (200, 20)


async def test_without_a_place_for_images_nothing_is_stored(pane, sessions, folder, monkeypatch):
    fields, write = form(await heard(sessions), ONE, TWO), images.write_image

    async def second_fails(*args, position, **options):
        if position == 2:
            raise images.ImageStorageFailed
        return await write(*args, position=position, **options)

    with monkeypatch.context() as patch:
        patch.setattr(images, "write_image", second_fails)
        assert said(await post(pane, fields)) == (503, "conversation_file_storage_failed")
    with monkeypatch.context() as patch:
        patch.setattr(images, "images_available", lambda address: False)
        assert said(await post(pane, fields)) == (409, "conversation_files_unavailable")
    assert files(folder) == [] and await sent(sessions) == []


@pytest.mark.parametrize("step, number", [("rollover", 1), ("write", 2), ("read", 1), ("read", 2), (None, 0)],
                         ids=["start", "middle", "first read", "second read", "only the close"])
async def test_a_full_disk_for_temporary_files(pane, sessions, folder, monkeypatch, caplog, step, number):
    """Nothing is stored, and the same call works later. Each close fails too, and that alone changes no answer."""
    fields, made = form(await heard(sessions), ONE, TWO), []

    class Full(SpooledTemporaryFile):
        def __init__(self, *args, **options):
            super().__init__(*args, **options)
            made.append(self)

        def fails(self, now):
            if (now, made.index(self) + 1) == (step, number):
                raise OSError(errno.ENOSPC, f"No space in /{MARK}")

        def rollover(self):
            self.fails("rollover")
            super().rollover()

        def write(self, data):
            self.fails("write")
            return super().write(data)

        def read(self, *size):
            self.fails("read")
            return super().read(*size)

        def close(self):
            super().close()
            raise OSError(errno.ENOSPC, f"No space in /{MARK}")

    with monkeypatch.context() as patch:
        patch.setattr("starlette.formparsers.SpooledTemporaryFile", Full)
        patch.setattr(conversation_agent.MultiPartParser, "spool_max_size", 100)  # so that both are on the disk
        answer = await post(pane, fields)
    assert len(made) == (1 if step == "rollover" else 2) and all(file.closed for file in made)
    if step:
        assert said(answer) == (503, "conversation_file_storage_failed")
        assert "ENOSPC" in caplog.text and MARK not in answer.text + caplog.text
        assert files(folder) == [] and await sent(sessions) == []
        answer = await post(pane, fields)
    assert (answer.status_code, answer.json()["parts_total"]) == (200, 3), answer.text
    assert len(files(folder)) == 2 and await sent(sessions) == [(2, "final")]


async def test_a_stopped_call_leaves_no_file(pane, sessions, folder, monkeypatch):
    fields, stop, seen = form(await heard(sessions), ONE), Stop(), []

    async def never(db):
        seen.extend(files(folder))
        await stop()

    monkeypatch.setattr(replies, "lock_transaction", never)
    async with asyncio.timeout(20):
        task = asyncio.create_task(post(pane, fields))
        await stop.reached.wait()
        task.cancel()
        await asyncio.wait({task})
    assert len(seen) == 1 and files(folder) == [] and await sent(sessions) == []


async def test_after_a_commit_without_an_answer_the_files_stay(pane, sessions, folder, monkeypatch):
    """Nobody knows if the reply is stored. The hourly clean-up finds out."""
    fields, commit = form(await heard(sessions), ONE), AsyncSession.commit

    async def committed(db):
        await commit(db)
        raise ConnectionError("synthetic")

    monkeypatch.setattr(AsyncSession, "commit", committed)
    with pytest.raises(ConnectionError):
        await post(pane, fields)
    monkeypatch.undo()
    async with sessions() as db:
        assert files(folder) == [await db.scalar(select(ConversationImage.file_name))]


async def test_the_tool_and_the_route_understand_each_other(pane, sessions, folder, tmp_path, monkeypatch):
    """The Mail server of the harness sends its real form. A repeat, with or without the files, sends nothing again."""
    loop, picture = asyncio.get_running_loop(), tmp_path / f"{MARK}.png"

    def request(method, url, budget, timeout, kwargs):
        kwargs.pop("headers")  # the pane has its own
        return asyncio.run_coroutine_threadsafe(
            pane.request(method, httpx.URL(url).path, **kwargs), loop).result(20)

    async def tool(key, *paths):
        return await asyncio.to_thread(
            shim.synth_city_reply_to_owner, "Dóne.", "final", key, reference, files=[str(path) for path in paths])

    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", str(SESSION))
    monkeypatch.setattr(shim, "_state", {**shim._state, "offline_until": 0.0, "closing": False})
    monkeypatch.setattr(shim, "_run_bounded_http_request", request)
    reference = await heard(sessions)
    picture.write_bytes(ONE)
    first = await tool("synthetic-key-1", picture, picture)
    assert first["ok"] and first["data"]["parts_total"] == 3 and len(files(folder)) == 2
    assert await tool("synthetic-key-1", picture, picture) == first
    picture.unlink()
    assert await tool("synthetic-key-1", picture, picture) == first
    assert await tool("synthetic-key-2", picture) == {"ok": False, "error": {"code": UNREADABLE[1]}}
    assert await sent(sessions) == [(2, "final")] and len(files(folder)) == 2
    table, log = tmp_path / f"{MARK}.csv", tmp_path / f"{MARK}.log"
    table.write_bytes(TABLE)
    log.write_bytes(b"one\n")
    other = await tool("synthetic-key-3", table, log)
    async with sessions() as db:
        assert (await db.scalars(select(ConversationImage.mime_type).order_by(ConversationImage.id))).all()[2:] == [
            "text/csv", "text/plain"]
    log.write_bytes(b"one\ntwo\n")
    again = await tool("synthetic-key-3", table, log)
    assert (again["ok"], again["error"]["code"], again["data"]) == (False, "conversation_key_reused", other["data"])
    assert len(await sent(sessions)) == 2 and len(files(folder)) == 4


async def test_while_images_are_off_nothing_changes(pane, sessions, folder, monkeypatch):
    monkeypatch.setattr(replies, "IMAGES_ON", False)
    reference, stop = await heard(sessions), Stop()
    body, headers = await raw(pane, form(reference, ONE))

    async def content():
        stop.reached.set()
        yield body

    assert said(await pane.post(REPLIES, content=content(), headers=headers)) == (409, "conversation_files_off")
    assert not stop.reached.is_set() and files(folder) == []
    assert said(await pane.post(REPLIES, json={"idempotency_key": "synthetic-key"})) == INVALID
    assert (await pane.post(REPLIES, json=call(reference))).json()["parts_total"] == 1
