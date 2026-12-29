"""An image of the Supervisor on its way to the owner's chat in Slack (v4.7, #3403).

The sender, the adapter and the client are real. Slack is a fake on this machine, and every id is invented.
"""
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import images, outbound
from app.services.conversation.file_types import EVERY_KIND
from app.services.conversation.slack import client as slack_client
from tests.conversation.slack.conftest import APP_TOKEN, BOT_TOKEN
from tests.conversation.slack.test_adapter import OURS, WORDS, event, factory as factory
from tests.conversation.test_images import PNG, TYPES, layout as layout, pieces
from tests.conversation.test_sender_images import NO_PERMISSION, NOT_SENT, UNCLEAR

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("layout", ["quick_start"], indirect=True)]
JPG = TYPES["jpg"][1]
LIMITED = (429, "Retry-After: 60\r\n", {})
NO_ANSWER = (503, "", {})


class Files:
    """Slack's calls for files, and its host for the bytes. ``steps`` has what it was asked, in order."""

    def __init__(self, factory):  # noqa: F811
        self.factory, self.steps, self.contents, self.shares = factory, [], [], {}
        self.uploads, self.on_share = 0, []
        self.at = {}  # by step, something to do before the answer
        self.address = "https://files.slack.com/upload/invented-secret/{}"
        client = factory.slack.client
        factory.slack.client = lambda: client(httpx.MockTransport(self._host))
        factory.slack.answers |= {
            "files.getUploadURLExternal": self._place, "files.completeUploadExternal": self._share,
            "files.info": self._look}

    def _step(self, name, words):
        self.steps.append(f"{name} {words}")
        self.at.get(name, lambda: None)()

    def _place(self, form):
        self.uploads += 1
        self._step("place", f"{form['filename']} {form['length']}")
        return {"ok": True, "file_id": f"F{self.uploads}", "upload_url": self.address.format(f"F{self.uploads}")}

    async def _host(self, request):
        assert "authorization" not in request.headers
        self.contents.append(request.content)
        self._step("bytes", request.url.path.rpartition("/")[2])
        return httpx.Response(200)

    def _share(self, form):
        """``on_share`` has for each request the chat that gets the file, and the answer. Without it, a clear yes."""
        [file] = json.loads(form["files"])
        self._step("share", f"{file['id']} {form['channel_id']}")
        chat, answer = self.on_share.pop(0) if self.on_share else (form["channel_id"], {"ok": True, "files": [file]})
        if chat:
            self.shares[file["id"]] = {chat: [{"ts": "1766577600.000200"}]}
        return answer

    def _look(self, form):
        if f"look {form['file']}" not in self.steps:
            self._step("look", form["file"])
        if form["file"] not in self.shares:
            return {"ok": False, "error": "file_deleted"}
        return {"ok": True, "file": {"id": form["file"], "shares": {"private": self.shares[form["file"]]}}}

    async def write(self, *contents) -> int:
        folder = images.image_folder(self.factory.sessions.kw["bind"].url)
        typed = [content if isinstance(content, tuple) else (content, None) for content in contents]
        stored = [await images.write_image(folder, pieces(content, 4096), position=number, allowed=EVERY_KIND,
                                           content_type=content_type)
                  for number, (content, content_type) in enumerate(typed, 1)]
        self.names = [image.file_name for image in stored]
        async with self.factory.sessions.begin() as db:
            link = await db.get_one(ConversationLink, 1)
            return (await outbound.enqueue(
                db, link, kind="final", body=WORDS, images=stored, now=self.factory.now)).id

    async def run(self, *waits) -> None:
        """From the start of a controller until the sender has nothing left. ``waits`` are its pauses."""
        async with self.factory.controller():
            assert await self.factory.waits.get() == 5
            await self.factory.hello(event(OURS))
            before = 5
            for seconds in waits:
                assert await self.factory.look_again(timedelta(seconds=before)) == seconds
                before = seconds
            await self.factory.finish(timedelta(seconds=before))

    async def parts(self, message) -> list[tuple]:
        row = ConversationPart
        async with self.factory.sessions() as db:
            found = await db.execute(select(row.state, row.failure_code, row.external_message_id).where(
                row.message_id == message).order_by(row.part_no))
            return [tuple(part) for part in found][1:]  # without the text

    @property
    def posts(self) -> list[str]:
        return [post["text"] for post in self.factory.chats.posts]


@pytest_asyncio.fixture
async def files(factory, layout, monkeypatch):  # noqa: F811
    find = images.image_folder
    monkeypatch.setattr(images, "image_folder", lambda address: find(address, layout))
    monkeypatch.setattr(slack_client, "SEEN_PAUSE", timedelta(seconds=0.02))
    return Files(factory)


UP = [f"place image-1.png {len(PNG)}", "bytes F1"]
SHARED = [*UP, "share F1 D1"]


async def test_an_image_is_sent(files):
    """The owner sees the name, so it has only the position and the type. After a clear yes nobody looks."""
    message = await files.write(PNG, JPG)
    await files.run()
    assert files.steps == [*SHARED, f"place image-2.jpg {len(JPG)}", "bytes F2", "share F2 D1"]
    assert files.contents == [PNG, JPG] and files.posts == [WORDS]
    assert await files.parts(message) == [("sent", None, "F1"), ("sent", None, "F2")]
    async with files.factory.sessions() as db:
        times = (await db.scalars(select(ConversationPart.sent_at).where(ConversationPart.part_no > 1))).all()
        assert (await db.get_one(ConversationMessage, message)).state == "sent"
    now = datetime.now(UTC).replace(tzinfo=None)
    assert len(times) == 2 and all(timedelta(0) <= now - at < timedelta(minutes=1) for at in times)


async def test_a_file_that_is_no_image_is_called_file(files):
    """The position counts images and files together."""
    pdf, table = b"%PDF-1.7 synthetic", b"a;1\n"
    message = await files.write((pdf, "application/pdf"), PNG, (table, "text/csv"), (table, "text/markdown"))
    await files.run()
    assert [step.split()[1] for step in files.steps if step.startswith("place")] == [
        "file-1.pdf", "image-2.png", "file-3.csv", "file-4.md"]
    assert files.contents == [pdf, PNG, table, table]
    assert await files.parts(message) == [("sent", None, f"F{number}") for number in range(1, 5)]


@pytest.mark.parametrize("answer", [NO_ANSWER, {"error": "missing_scope"}], ids=["no answer", "no yes and no no"])
@pytest.mark.parametrize("chat, end", [
    ("D1", ("sent", None, "F1")), ("D2", ("failed", "send_unclear", None)), (None, ("failed", "send_unclear", None))],
    ids=["proof", "another chat", "no proof"])
async def test_an_unknown_answer(files, monkeypatch, chat, end, answer):
    """The file is looked up and never shared again. Only a share in this chat is proof."""
    monkeypatch.setattr(slack_client, "SEEN_LIMIT", timedelta(seconds=10 if chat == "D1" else 0.3))
    message = await files.write(PNG)
    files.on_share = [(chat, answer)]
    await files.run()
    assert files.steps == [*SHARED, "look F1"] and await files.parts(message) == [end]
    assert files.posts == ([WORDS] if chat == "D1" else [WORDS, UNCLEAR])


@pytest.mark.parametrize("arrived", [True, False], ids=["arrived", "did not arrive"])
async def test_a_restart_only_looks(files, monkeypatch, arrived):
    """The controller stops while it waits for the answer of the share."""
    monkeypatch.setattr(slack_client, "SEEN_LIMIT", timedelta(seconds=10 if arrived else 0.3))
    message, factory = await files.write(PNG), files.factory
    files.on_share = [("D1" if arrived else None, None)]
    asked = factory.chats.posted  # any queue of this test
    files.at["share"] = lambda: asked.put_nowait("share")
    async with factory.controller():
        await factory.waits.get()
        await factory.hello(event(OURS))
        factory.go.put_nowait(timedelta(seconds=5))
        while await asked.get() != "share":
            pass
    assert await files.parts(message) == [("sending", None, None)]
    await files.run()
    assert files.steps == [*SHARED, "look F1"]
    assert await files.parts(message) == [("sent", None, "F1") if arrived else ("failed", "send_unclear", None)]
    assert files.posts == ([WORDS] if arrived else [WORDS, UNCLEAR])


async def test_a_rate_limit_needs_a_new_upload(files):
    message = await files.write(PNG)
    files.on_share = [(None, LIMITED)]
    await files.run(60)
    assert files.steps == [*SHARED, UP[0], "bytes F2", "share F2 D1"]
    assert await files.parts(message) == [("sent", None, "F2")] and files.posts == [WORDS]


@pytest.mark.parametrize("before, steps, code", [
    ("place", [], "link_of_another_app"), ("share", UP, "link_of_another_app"), ("look", SHARED, "send_unclear")])
async def test_another_app_gets_nothing(files, before, steps, code):
    """The tokens change to those of another app right before one of the three calls."""
    message, factory = await files.write(PNG), files.factory

    def change():
        socket = factory.channel.socket
        socket._account = (socket.account[0], "A2")

    if before == "place":  # during the post of the text
        post = factory.slack.answers["chat.postMessage"]
        factory.slack.answers["chat.postMessage"] = lambda form: (change(), post(form))[1]
    else:
        files.at["bytes" if before == "share" else "share"] = change
        files.on_share = [("D1", NO_ANSWER)]
    await files.run()
    assert files.steps == steps and await files.parts(message) == [("failed", code, None)]
    assert files.posts == [WORDS]  # the notice does not go there either


async def test_a_missing_permission_is_named(files):
    message = await files.write(PNG, JPG)
    files.factory.slack.answers["files.getUploadURLExternal"] = {"ok": False, "error": "missing_scope"}
    await files.run()
    assert files.steps == [] and files.posts == [WORDS, NO_PERMISSION]
    assert await files.parts(message) == [("failed", "missing_scope", None)] * 2


class BadDisk:
    def read(self, _):
        raise OSError("invented-secret")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


@pytest.mark.parametrize("what", ["address", "disk"])
async def test_an_error_before_the_share_ends_after_five_attempts(files, monkeypatch, caplog, what):
    """An error that the client does not know gets all its attempts. An address that cannot be encoded is refused at
    once. Nothing was shared, so nobody looks."""
    caplog.set_level(logging.DEBUG)
    message = await files.write(PNG)
    if what == "address":
        files.address = "https://files.slack.com/invented-secret/\ud800{}"
    else:
        async def opened(*_):
            return BadDisk()

        monkeypatch.setattr(images, "open_image", opened)
    async with files.factory.sessions.begin() as db:  # the text has its own attempts
        await db.execute(update(ConversationPart).where(ConversationPart.part_no == 1).values(state="sent"))
    refused, retried = ((), 1, "foreign_file_address"), ((30, 120, 420), 4, "attempts_used_up")
    waits, tries, code = refused if what == "address" else retried
    await files.run(*waits)
    assert files.steps == [UP[0]] * tries and await files.parts(message) == [("failed", code, None)]
    assert files.posts == [NOT_SENT] and "invented-secret" not in caplog.text


async def test_nothing_private_is_stored_or_logged(files, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(slack_client, "SEEN_LIMIT", timedelta(seconds=0.3))
    first, second = await files.write(PNG), await files.write(PNG)
    names = files.names
    files.on_share = [(None, NO_ANSWER), (None, {"ok": False, "error": "words of <somebody>"})]
    await files.run()
    assert await files.parts(first) == [("failed", "send_unclear", None)]
    assert await files.parts(second) == [("failed", "slack_error", None)]
    async with files.factory.sessions() as db:
        rows = [str({key: value for key, value in vars(row).items() if key != "body"})
                for table in (ConversationMessage, ConversationPart) for row in await db.scalars(select(table))]
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    for private in ("invented-secret", "image-1", "somebody", BOT_TOKEN, APP_TOKEN, *names):
        assert private not in logged + "".join(rows)
    assert files.posts == [WORDS, WORDS, UNCLEAR, NOT_SENT] and WORDS not in logged
