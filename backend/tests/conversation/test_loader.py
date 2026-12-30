"""The images of a waiting message are loaded, and a result that comes too late changes nothing (v4.7, #3399)."""
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import ConversationImage, ConversationMessage, MailExternalActor
from app.services.conversation import images, intake, links, loader, signals, worker
from app.services.conversation.channels import Refused, Retry
from app.services.conversation.limits import MESSAGE_EXPIRY
from tests.conversation.conftest import NOW, link
from tests.conversation.test_images import PNG, layout as layout, pieces
from tests.conversation.test_intake import edit, message, take

# One mode of installation is enough here: ``test_images`` has both.
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("layout", ["quick_start"], indirect=True)]

SECRET = "synthetic-secret"
FILES = {"image": PNG, "pdf": b"%PDF-1.7\nsynthetic", "text": b"A synthetic report"}
READY = ("waiting", None, ["ready"])


class Channel:
    """It gives every image, except where ``answers`` has something for the next load.

    A pair is the kind that the channel says and the bytes. ``during`` is a step in it.
    """

    def __init__(self, world):
        self.world, self.proved_from, self.answers, self.during = world, NOW, [], {}
        self.calls, self.open_sessions, self.running, self.most = [], [], 0, 0

    def is_proved(self, link):
        return self.world.now >= self.proved_from

    async def load(self, link, file_id, write):
        if not self.is_proved(link):
            return Retry(None)
        self.open_sessions.append(self.world.open_sessions())
        self.calls.append((file_id, (self.world.now - NOW).total_seconds()))
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if step := self.during.get(file_id):
                await step()
            answer = self.answers.pop(0) if self.answers else None
            if isinstance(answer, tuple):
                return await write(pieces(answer[1], 4096), answer[0])
            if answer in (None, "after the file"):
                await write(pieces(PNG, 4096), "image")
            if answer == "after the file":
                raise RuntimeError(SECRET)
            if isinstance(answer, Exception):
                raise answer
            return answer
        finally:
            self.running -= 1


class World:
    def __init__(self, sessions, monkeypatch):
        self.sessions, self.now, self.idle, self.channel = sessions, NOW, asyncio.Event(), Channel(self)

        async def pause(woken, wait):
            """The clock goes on only while an image waits for its next try."""
            if self.loader._tries and not self.loader._busy:
                self.now += wait
                return await asyncio.sleep(0)
            if not self.loader._busy and not woken.is_set():
                self.idle.set()
            await woken.wait()

        monkeypatch.setattr(loader, "_pause", pause)
        monkeypatch.setattr(signals, "_wake", {"loader": lambda: self.loader.wake()})
        monkeypatch.setattr(intake, "IMAGES_ON", True)
        self.start()

    def start(self):
        self.loader = loader.ImageLoader(self.sessions, {"slack": self.channel}, clock=lambda: self.now)

    @asynccontextmanager
    async def running(self):
        self.idle.clear()
        async with asyncio.timeout(30):
            task = asyncio.create_task(self.loader.run())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.wait({task})
        assert task.cancelled()

    async def run(self):
        """Until no image can be loaded any more."""
        async with self.running():
            await self.idle.wait()

    async def write(self, number=1, count=1, chat=1):
        """The images of message 1 are F1X1, F1X2 and so on."""
        event = message(number, chat_key=f"D{chat}", content_kind="file",
                        images=tuple(f"F{number}X{each}" for each in range(1, count + 1)))
        assert await take(self.sessions, event, now=self.now) == ["stored"]
        return event

    async def state(self, number=1) -> tuple:
        """The message, its reason and its images."""
        async with self.sessions() as db:
            row = await db.scalar(select(ConversationMessage).filter_by(external_message_id=f"1.{number}"))
            found = await db.scalars(select(ConversationImage.state).filter_by(message_id=row.id).order_by(
                ConversationImage.position))
            return row.state, row.state_reason, list(found)

    async def notices(self) -> list[str]:
        async with self.sessions() as db:
            found = await db.scalars(select(ConversationMessage.body).filter_by(kind="notice"))
            return [text.removeprefix("Synth City: ") for text in found]

    def open_sessions(self) -> int:
        return self.sessions.kw["bind"].pool.checkedout()

    def files(self) -> list[str]:
        return sorted(os.listdir(self.folder.path)) if self.folder.path.is_dir() else []


async def until(ready):
    while not ready():
        await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def world(sessions, monkeypatch, layout):  # noqa: F811
    find = images.image_folder
    monkeypatch.setattr(images, "image_folder", lambda address: find(address, layout))
    world = World(sessions, monkeypatch)
    world.folder = images.image_folder(sessions.kw["bind"].url)
    async with sessions.begin() as db:
        db.add_all([link(3), link(4)])
    return world


async def test_images_become_ready_in_order_and_only_when_switched_on(world, monkeypatch):
    await world.write(count=3)
    with monkeypatch.context() as patch:
        patch.setattr(intake, "IMAGES_ON", False)
        await world.write(2)
    await world.run()
    assert await world.state() == ("waiting", None, ["ready"] * 3)
    assert world.channel.calls == [("F1X1", 0), ("F1X2", 0), ("F1X3", 0)]
    assert world.channel.open_sessions == [0, 0, 0]
    async with world.sessions() as db:
        rows = (await db.scalars(select(ConversationImage))).all()
    assert sorted(row.file_name for row in rows) == world.files()
    for row in rows:
        with await images.open_image(world.folder, row) as file:
            assert file.read() == PNG


async def test_each_kind_is_stored_with_its_own_type(world):
    await world.write(count=3)
    world.channel.answers = list(FILES.items())
    await world.run()
    assert await world.state() == ("waiting", None, ["ready"] * 3)
    async with world.sessions() as db:
        rows = (await db.scalars(select(ConversationImage).order_by(ConversationImage.position))).all()
    assert [(row.mime_type, row.file_name.partition("-")[2]) for row in rows] == [
        ("image/png", "1.png"), ("application/pdf", "2.pdf"), ("text/plain", "3.txt")]


@pytest.mark.parametrize("answer", [None, Refused("file_refused"), images.ImageRefused("file_wrong_type")],
                         ids=["loaded", "refused", "no image"])
@pytest.mark.parametrize("change, state, notice", [
    ("edited", ("failed", "edited"), ["You changed"]), ("deleted", ("failed", "deleted"), ["You deleted"]),
    ("link", ("failed", "link_removed"), []), ("account", ("waiting", None), []),
    ("expiry", ("waiting", None), []),  # the worker ends an expired message
])
async def test_what_changed_during_a_download_decides(world, change, state, notice, answer):
    """The result is thrown away. The message keeps the reason that it has, and no notice is about the image."""
    event = await world.write(count=2)

    async def meanwhile():
        if change == "link":
            async with world.sessions.begin() as db:
                await links.remove_link(db, 1, reason="owner", now=NOW, recording_actor={"actor_kind": "system"})
        elif change == "account":
            world.channel.proved_from = datetime.max
        elif change == "expiry":
            world.now = NOW + MESSAGE_EXPIRY
        else:
            await edit(world.sessions, event, change)

    world.channel.during, world.channel.answers = {"F1X1": meanwhile}, [answer]
    await world.run()
    assert await world.state() == (*state, ["waiting", "waiting"]) and world.files() == []
    assert world.channel.calls == [("F1X1", 0)] and [text[:11] for text in await world.notices()] == notice


async def test_a_slow_download_holds_up_nobody(world):
    """Neither the receipt, nor another chat, nor who needs the policy lock."""
    world.channel.during = {"F1X1": asyncio.Event().wait}
    await world.write(1, count=2)
    async with world.running():
        await until(lambda: world.channel.running)
        assert world.open_sessions() == 0
        async with asyncio.timeout(10):
            await world.write(2, chat=2)
            while await world.state(2) != READY:
                await asyncio.sleep(0.01)
            async with world.sessions.begin() as db:
                await loader.lock_transaction(db)
                await db.execute(update(MailExternalActor).values(display_name="written"))
        assert [file_id for file_id, _ in world.channel.calls] == ["F1X1", "F2X1"]


async def test_three_at_once_and_one_for_each_chat(world):
    go = asyncio.Event()
    world.channel.during = {f"F{number}X1": go.wait for number in range(1, 5)}
    for number in range(1, 5):
        await world.write(number, count=2, chat=number)
    async with world.running():
        await until(lambda: world.channel.running == 3)
        world.loader.wake()
        await asyncio.sleep(0.2)
        assert {file_id for file_id, _ in world.channel.calls} == {"F1X1", "F2X1", "F3X1"}
        go.set()
        await world.idle.wait()
    assert world.channel.most == 3 and len(world.channel.calls) == len(world.files()) == 8


async def test_a_load_that_ends_while_the_list_is_read_is_not_repeated(world, monkeypatch):
    """The list still has the image, but its chat has no load any more."""
    read, end, reads = world.loader._waiting, asyncio.Event(), []

    async def first_load():
        world.loader.wake()  # the second look
        await end.wait()

    async def waiting():
        rows = await read()
        reads.append([image.external_file_id for image, _ in rows])
        if len(reads) == 2:
            end.set()
            await world.loader._woken.wait()  # the end of the load
        return rows

    monkeypatch.setattr(world.loader, "_waiting", waiting)
    world.channel.during = {"F1X1": first_load}
    await world.write(count=2)
    await world.run()
    assert reads[:3] == [["F1X1", "F1X2"], ["F1X1", "F1X2"], ["F1X2"]]
    assert world.channel.calls == [("F1X1", 0), ("F1X2", 0)]
    assert await world.state() == ("waiting", None, ["ready"] * 2) and len(world.files()) == 2


@pytest.mark.parametrize("answers, proved_after, times", [
    ([Retry(None)] * 9, 0, [0, 5, 35, 155, 575, 995]),  # the message expires after 1200
    ([Retry(60)] * 2, 0, [0, 60, 120]), ([Retry(999_999)], 0, [0]), ([images.ImageStorageFailed()], 0, [0, 5]),
    ([], 30, [35]),
], ids=["always", "a longer time of the channel", "too long", "disk", "no proof yet"])
async def test_temporary_errors_have_pauses_until_the_message_expires(world, answers, proved_after, times):
    """The time of the message does not start again, and the image after it keeps its place."""
    await world.write(1)
    await world.write(2)
    world.channel.answers, world.channel.proved_from = [*answers], NOW + timedelta(seconds=proved_after)
    await world.run()
    loaded = len(times) > len(answers)
    assert world.channel.calls == [("F1X1", seconds) for seconds in times] + [("F2X1", times[-1])] * loaded
    assert await world.state(1) == (READY if loaded else ("waiting", None, ["waiting"]))
    assert await world.notices() == [] and len(world.files()) == 2 * loaded


async def test_the_limit_includes_the_disk(world, monkeypatch):
    await world.write()
    monkeypatch.setattr(loader, "IMAGE_LOAD_LIMIT", timedelta(seconds=0.3))
    finish, slow = images._Upload.finish, [0.6]

    def slowly(upload, position):
        monkeypatch.setattr(loader, "IMAGE_LOAD_LIMIT", timedelta(minutes=1))  # for the second try
        time.sleep(slow.pop() if slow else 0)
        return finish(upload, position)

    monkeypatch.setattr(images._Upload, "finish", slowly)
    await world.run()
    assert world.channel.calls == [("F1X1", 0), ("F1X1", 5)] and await world.state() == READY


@pytest.mark.parametrize("answer, reason, notice", [
    (Refused("file_refused"), "file_not_loaded", "A file of your message could not be loaded"),
    *[((kind, content), "file_wrong_type", "This file is not what its type says.")
      for kind in FILES for other, content in FILES.items() if other != kind],
    (("text", "año".encode("latin-1")), "file_not_utf8", "This text file is not in UTF-8. Save it as UTF-8"),
    (("text", b"\x1b[31mred"), "file_unsafe_characters", "This text file has control or hidden characters, so it was "),
    (images.ImageRefused("file_too_large"), "file_too_large", "A file of your message is too large"),
    (Refused("missing_scope"), "file_permission_missing", "The Slack app may not read files"),
    (RuntimeError(SECRET), "file_not_loaded", "A file of your message could not be loaded"),
    ("after the file", "file_not_loaded", "A file of your message could not be loaded"),
], ids=["refused", *[f"{other} as {kind}" for kind in FILES for other in FILES if other != kind], "no UTF-8", "unsafe",
        "too large", "permission", "error", "error after the file"])
async def test_one_refused_image_ends_the_message(world, caplog, answer, reason, notice):
    """The message after it goes on. Nothing of the error is in a log."""
    caplog.set_level(logging.DEBUG)
    await world.write(1, count=3)
    await world.write(2)
    world.channel.answers = [None, answer]
    await world.run()
    assert await world.state(1) == ("failed", reason, ["ready", "failed", "waiting"])
    assert await world.state(2) == READY and len(world.files()) == 2
    [text] = await world.notices()
    assert text.startswith(notice)
    logged = caplog.text + "".join(repr(record.args) for record in caplog.records)
    assert not any(value in logged for value in (SECRET, "F1X2", "D1", *world.files()))


@pytest.mark.parametrize("step", ["download", "store"])
async def test_after_a_stop_the_next_start_loads_what_waits(world, monkeypatch, step):
    """A stop waits for the work with the database."""
    await world.write()
    reached, go, lock = asyncio.Event(), asyncio.Event(), loader.lock_transaction

    async def here(*args):
        reached.set()
        await go.wait()
        if args:
            await lock(*args)

    with monkeypatch.context() as patch:
        if step == "download":
            world.channel.during = {"F1X1": here}
        else:
            patch.setattr(loader, "lock_transaction", here)
        async with world.running():
            await reached.wait()
            asyncio.get_running_loop().call_later(0.1, go.set)
    assert await world.state() == (READY if step == "store" else ("waiting", None, ["waiting"]))
    world.start()
    await world.run()
    assert await world.state() == READY and len(world.files()) == 1
    assert len(world.channel.calls) == (1 if step == "store" else 2)


@pytest.mark.parametrize("step, files", [("_waiting", 1), ("_store", 2)])
async def test_an_error_of_the_database_ends_nothing(world, monkeypatch, caplog, step, files):
    """Nobody knows whether a commit that failed was stored, so its file stays for the clean-up."""
    await world.write()
    work, fails = getattr(world.loader, step), [RuntimeError(SECRET)]

    async def once(*args):
        if fails:
            world.loader.wake()
            raise fails.pop()
        return await work(*args)

    monkeypatch.setattr(world.loader, step, once)
    await world.run()
    assert await world.state() == READY and len(world.files()) == files
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


async def test_it_runs_with_the_chat_and_a_new_message_wakes_it(world, monkeypatch):
    async def no_delivery(self, actor_id):
        pass

    monkeypatch.setattr(worker.ConversationWorker, "tick", no_delivery)
    monkeypatch.setattr(worker, "ImageLoader", lambda *_: world.loader)
    await world.write(1)
    async with asyncio.timeout(30), worker.conversation_lifespan(world.sessions, {"slack": world.channel}):
        await world.idle.wait()
        world.channel.during = {"F2X1": asyncio.Event().wait}
        await world.write(2)
        await until(lambda: world.channel.running)
    assert world.channel.calls == [("F1X1", 0), ("F2X1", 0)] and world.channel.running == 0
