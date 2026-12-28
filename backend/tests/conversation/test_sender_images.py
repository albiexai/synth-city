"""An image is uploaded before it is shared, and it is shared once (v4.7, #3402)."""
import asyncio
import logging
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import ConversationImage, ConversationLink, ConversationPart, MailExternalActor
from app.services.conversation import images, links, outbound, sender
from app.services.conversation.channels import Prepared, Refused, Retry, Unclear
from app.services.conversation.slack.adapter import SlackChannel
from tests.conversation.conftest import NOW
from tests.conversation.test_images import PNG, layout as layout, pieces
from tests.conversation.test_sender import LONG, SECRET, SENT, STALE, Channel, World

# One mode of installation is enough here: ``test_images`` has both.
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("layout", ["quick_start"], indirect=True)]

BOTH = ("sent", ["sent", "sent"], set())  # a text and its image


class Images(Channel):
    """Its log has each step in order. The upload with number n gets the file id "Fn"."""

    def __init__(self, sessions):
        super().__init__(sessions)
        self.log, self.files, self.contents, self.open_sessions, self.uploads = [], [], [], [], []
        self.uploaded, self.during_prepare = 0, None

    async def prepare(self, link, part, file):
        self.open_sessions.append(self.sessions.kw["bind"].pool.checkedout())
        async with self.sessions.begin() as db:  # nothing holds the writer lock
            await db.execute(update(MailExternalActor).values(display_name="written"))
        assert await self._stored(part) == ("waiting", part.image.external_file_id)
        self.uploaded += 1
        number = self.uploaded
        self.log.append(f"prepare {number}")
        self.files.append(file)
        self.contents.append(file.read())
        if self.during_prepare:
            await self.during_prepare()
        answer = self.uploads.pop(0) if self.uploads else Prepared(f"F{number}")
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def send(self, link, part):
        if part.image:
            assert await self._stored(part) == ("sending", part.image.external_file_id)
        self.log.append(f"share {part.image.external_file_id}" if part.image else part.text[:5])
        return await super().send(link, part)

    async def find_sent(self, link, part):
        self.log.append(f"look {part.image.external_file_id}")
        return await super().find_sent(link, part)

    async def _stored(self, part):
        async with self.sessions() as db:
            return (await db.execute(select(ConversationPart.state, ConversationImage.external_file_id).join(
                ConversationImage, ConversationImage.part_id == ConversationPart.id).where(
                ConversationPart.id == part.part_id))).one()


@pytest_asyncio.fixture
async def world(sessions, monkeypatch, layout):  # noqa: F811
    world, find = World(sessions, monkeypatch), images.image_folder
    monkeypatch.setattr(images, "image_folder", lambda address: find(address, layout))
    world.folder = images.image_folder(sessions.kw["bind"].url)
    world.channel = Images(sessions)
    world.start()
    return world


async def write(world, body="words", count=1, link_id=1) -> int:
    files = [await images.write_image(world.folder, pieces(PNG + bytes([number]), 4096), position=number)
             for number in range(1, count + 1)]
    async with world.sessions.begin() as db:
        link = await db.get_one(ConversationLink, link_id)
        return (await outbound.enqueue(db, link, kind="final", body=body, images=files, now=NOW)).id


async def attempts(world, part=2) -> int:
    async with world.sessions() as db:
        return (await db.get_one(ConversationPart, part)).attempts


async def change(world, statement):
    async with world.sessions.begin() as db:
        await db.execute(statement)


async def stop_at(world, monkeypatch, step, fails=False):
    """Stop the sender in the middle of one step. A number is the turn in which it takes the policy lock."""
    reached, go, locks, lock, opened = asyncio.Event(), asyncio.Event(), [], sender.lock_transaction, images.open_image

    async def here():
        reached.set()
        await go.wait()
        if fails:
            raise RuntimeError(SECRET)

    async def locked(db):
        locks.append(db)
        if len(locks) == step:
            await here()
        return await lock(db)

    async def open_later(*args):
        await here()
        return await opened(*args)

    async with asyncio.timeout(30):
        with monkeypatch.context() as patch:
            patch.setattr(sender, "lock_transaction", locked)
            if step == "open":
                patch.setattr(images, "open_image", open_later)
            if step == "prepare":
                world.channel.during_prepare = here
            if step == "share":
                world.channel.during_send = here
                await change(world, update(ConversationPart).where(ConversationPart.id == 1).values(state="sent"))
            task = asyncio.create_task(world.sender.run())
            await reached.wait()
            task.cancel()
            await asyncio.sleep(0)
            go.set()
            await asyncio.wait({task})
    world.channel.during_prepare = world.channel.during_send = None
    world.start()


async def test_images_follow_the_text_and_only_text_is_counted(world):
    message = await write(world, LONG, count=2)
    after = await world.write("after")
    await world.run(1)
    assert world.channel.log == [
        "(1/3)", "(2/3)", "(3/3)", "prepare 1", "share F1", "prepare 2", "share F2", "after"]
    assert world.channel.contents == [PNG + b"\x01", PNG + b"\x02"] and world.channel.open_sessions == [0, 0]
    assert all(file.closed for file in world.channel.files)
    assert await world.state(message) == ("sent", ["sent"] * 5, set()) and await world.state(after) == SENT
    assert await attempts(world, 4) == 1  # both steps together


FRESH = ["prepare 1", "share F1", "prepare 2", "share F2"]


@pytest.mark.parametrize("uploads, answers, found, log, end", [
    ([Retry(60)], [], [], ["prepare 1", "prepare 2", "share F2"], BOTH),
    ([OSError(SECRET)], [], [], ["prepare 1", "prepare 2", "share F2"], BOTH),
    ([None], [], [], ["prepare 1", "prepare 2", "share F2"], BOTH),
    ([Refused("synthetic_code")], [], [], ["prepare 1"], "synthetic_code"),
    ([], [Retry(60)], [], FRESH, BOTH),
    ([], [Unclear()], [0], ["prepare 1", "share F1", "look F1"], BOTH),
    ([], [Unclear()], [None], ["prepare 1", "share F1", "look F1"], "send_unclear"),
    ([], [OSError(SECRET)], [None], ["prepare 1", "share F1", "look F1"], "send_unclear"),
    ([], [None], [OSError(SECRET)], ["prepare 1", "share F1", "look F1"], "send_unclear"),
    ([], [Refused("synthetic_code")], [], ["prepare 1", "share F1"], "synthetic_code"),
], ids=["upload retry", "upload error", "upload no result", "upload refused", "share retry", "share found",
        "share not found", "share error", "share no result", "share refused"])
async def test_only_a_clear_no_leads_to_another_upload(world, caplog, uploads, answers, found, log, end):
    caplog.set_level(logging.DEBUG)
    message, after = await write(world), await world.write("after")
    waits = ([60] if Retry(60) in [*uploads, *answers] else [5]) if "prepare 2" in log else []
    world.channel.uploads, world.channel.answers, world.channel.found = [*uploads], [0, *answers], [*found]
    await world.run(1)
    assert world.channel.log == ["words", *log, "after"] and await world.state(after) == SENT
    assert await world.state(message) == (end if end is BOTH else ("failed", ["sent", "failed"], {end}))
    assert world.waits == waits and await attempts(world) == 1 + len(waits)
    assert SECRET not in caplog.text and ".png" not in caplog.text


@pytest.mark.parametrize("step, log, end", [
    ("prepare", ["prepare 1", "prepare 2", "share F2"], BOTH),
    ("share", ["prepare 1", "share F1", "look F1"], ("failed", ["sent", "failed"], {"send_unclear"}))])
async def test_each_step_has_a_limit_of_its_own(world, monkeypatch, step, log, end):
    message = await write(world)
    await change(world, update(ConversationPart).where(ConversationPart.id == 1).values(state="sent"))
    limit, world.channel.found = sender._CALL_LIMIT, [None]
    entered = []

    async def hang():
        entered.append(step)
        if len(entered) == 1:
            await asyncio.Event().wait()

    async def ask(call, link, part, ask=sender._ask):
        """Only the call under test is over at once."""
        ours = part.image and getattr(call, "func", call).__name__ == {"prepare": "prepare", "share": "send"}[step]
        monkeypatch.setattr(sender, "_CALL_LIMIT", timedelta(seconds=0.5) if ours and not entered else limit)
        return await ask(call, link, part)

    monkeypatch.setattr(sender, "_ask", ask)
    monkeypatch.setattr(world.channel, "during_prepare" if step == "prepare" else "during_send", hang)
    await world.run(1)
    assert world.channel.log == log and await world.state(message) == end


# The text takes the lock for the first three times. A stop waits for the work with the database.
@pytest.mark.parametrize("step, fails, log, count", [
    (4, True, ["prepare 1", "share F1"], 1),  # the attempt is not counted
    (4, False, ["prepare 1", "share F1"], 2),
    ("open", False, ["prepare 1", "share F1"], 2),
    ("prepare", False, ["prepare 1", "prepare 2", "share F2"], 2),
    (5, True, ["prepare 1", "prepare 2", "share F2"], 2),  # the file id is not stored
    (5, False, ["prepare 1", "look F1"], 1),  # stored: it could have been shared
    ("share", False, ["prepare 1", "share F1", "look F1"], 1),
    (6, True, ["prepare 1", "share F1", "look F1"], 1),  # the answer is not stored
    (6, False, ["prepare 1", "share F1"], 1),
], ids=["before the count", "after the count", "open", "upload", "before the file id", "after the file id", "share",
        "before the answer", "after the answer"])
@pytest.mark.parametrize("found", [0, None], ids=["found", "not found"])
async def test_stop_at_each_step_shares_at_most_once(world, monkeypatch, step, fails, log, count, found):
    message = await write(world)
    await stop_at(world, monkeypatch, step, fails)
    world.channel.found = [found]
    await world.sender.recover()
    if (await world.state(message))[0] == "queued":
        await world.run(1)
    assert [line for line in world.channel.log if line != "words"] == log and await attempts(world) == count
    unclear = found is None and "look F1" in log
    assert await world.state(message) == (("failed", ["sent", "failed"], {"send_unclear"}) if unclear else BOTH)


async def test_no_sixth_attempt_after_stops(world, monkeypatch):
    message = await write(world)
    for number in range(1, 6):
        await stop_at(world, monkeypatch, "prepare")
        assert await attempts(world) == number
    await world.run(1)
    assert world.channel.uploaded == 5 and await attempts(world) == 5
    assert await world.state(message) == ("failed", ["sent", "failed"], {"attempts_used_up"})


async def test_five_attempts_count_both_steps(world):
    message, no, yes = await write(world), Retry(None), Prepared("F")
    world.channel.uploads, world.channel.answers = [no, yes, no, yes, yes], [0, no, no, no, 0]
    await world.run(1)
    assert (world.channel.uploaded, world.channel.log.count("share F")) == (5, 3)
    assert world.waits == [5, 30, 120, 420]
    assert await world.state(message) == ("failed", ["sent", "failed"], {"attempts_used_up"})


@pytest.mark.parametrize("answer", [Prepared("F1"), Retry(None), Refused("synthetic_code")],
                         ids=["uploaded", "retry", "refused"])
@pytest.mark.parametrize("what, reason", [
    ("removed", "link_removed"), ("only the row", "link_removed"), ("late", "stale")])
async def test_nothing_is_shared_when_it_ends_during_the_upload(world, answer, what, reason):
    message, other = await write(world), await world.write("other", 2)

    async def end():
        if what == "removed":
            async with world.sessions.begin() as db:
                await links.remove_link(db, 1, reason="owner", now=NOW, recording_actor={"actor_kind": "system"})
        elif what == "only the row":  # so the sender's own check is under test
            await change(world, update(ConversationLink).where(ConversationLink.id == 1).values(removed_at=NOW))
        else:
            world.now += timedelta(minutes=30)

    world.channel.during_prepare, world.channel.uploads = end, [answer]
    await world.run(1, 2)
    assert "share F1" not in world.channel.log and world.channel.uploaded == 1
    expected = "synthetic_code" if isinstance(answer, Refused) and what != "removed" else reason
    assert await world.state(message) == ("failed", ["sent", "failed"], {expected})
    assert await world.state(other) in (SENT, STALE)


@pytest.mark.parametrize("answer", [Prepared("F1"), Retry(600), Refused("synthetic_code")],
                         ids=["uploaded", "retry", "refused"])
async def test_result_of_an_older_attempt_is_not_used(world, answer):
    message = await write(world)

    async def newer():
        world.channel.during_prepare = None
        await change(world, update(ConversationPart).where(ConversationPart.id == 2).values(attempts=3))

    world.channel.during_prepare, world.channel.uploads = newer, [answer]
    await world.run(1)
    assert world.channel.log == ["words", "prepare 1", "prepare 2", "share F2"]
    assert await world.state(message) == BOTH and await attempts(world) == 4 and world.waits == []


@pytest.mark.parametrize("answer", [Prepared("F1"), Refused("synthetic_code")], ids=["uploaded", "refused"])
async def test_result_is_not_used_when_the_part_is_already_on_its_way(world, answer):
    message = await write(world)

    async def on_its_way():
        await change(world, update(ConversationPart).where(ConversationPart.id == 2).values(state="sending"))

    world.channel.during_prepare, world.channel.uploads, world.channel.found = on_its_way, [answer], [None]
    await world.run(1)
    assert world.channel.log == ["words", "prepare 1", "look None"]
    assert await world.state(message) == ("failed", ["sent", "failed"], {"send_unclear"})


async def test_upload_is_not_used_for_the_next_image(world):
    """The first message ends during its upload. The next image is first now, with the same number of attempts."""
    first, second = await write(world), await write(world)

    async def end():
        world.channel.during_prepare = None
        async with world.sessions.begin() as db:
            assert await sender.record_failed(db, 2, "synthetic_code", now=NOW)
            await db.execute(update(ConversationPart).where(ConversationPart.id == 3).values(state="sent"))
            await db.execute(update(ConversationPart).where(ConversationPart.id == 4).values(attempts=1))

    world.channel.during_prepare = end
    await world.run(1)
    assert world.channel.log == ["words", "prepare 1", "prepare 2", "share F2"]
    assert (await world.state(first))[2] == {"synthetic_code"} and await world.state(second) == BOTH


@pytest.mark.parametrize("what", ["changed", "missing", "no place"])
async def test_only_the_stored_file_is_uploaded(world, monkeypatch, caplog, what):
    message, after = await write(world), await world.write("after")
    [name] = os.listdir(world.folder.path)
    if what == "changed":  # the same size
        (world.folder.path / name).write_bytes(PNG + b"\x07")
    elif what == "missing":
        (world.folder.path / name).unlink()
    else:
        monkeypatch.setattr(images, "image_folder", lambda address: None)
    await world.run(1)
    assert world.channel.log == ["words", "after"] and await world.state(after) == SENT
    assert await world.state(message) == ("failed", ["sent", "failed"], {"image_unavailable"})
    assert name not in caplog.text


async def test_folder_that_does_not_work_now_is_tried_again(world, monkeypatch):
    message, find = await write(world), images.image_folder

    failures = [images.ImageStorageFailed()] * 2

    def fails_twice(address):
        if failures:
            raise failures.pop()
        return find(address)

    monkeypatch.setattr(images, "image_folder", fails_twice)
    await world.run(1)
    assert world.channel.log == ["words", "prepare 1", "share F1"] and world.waits == [5, 30]
    assert await world.state(message) == BOTH and await attempts(world) == 3


async def test_slack_takes_no_image_yet(world):
    message = await write(world)
    await change(world, update(ConversationPart).where(ConversationPart.id == 1).values(state="sent"))
    world.sender = sender.ConversationSender(world.sessions, {"slack": SlackChannel(None)}, clock=lambda: world.now)
    await world.run(1)
    assert await world.state(message) == ("failed", ["sent", "failed"], {"image_unavailable"})
