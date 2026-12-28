"""An image is uploaded before it is shared, and it is shared once (v4.7, #3402)."""
import asyncio
import logging
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from app.models.database import (
    ConversationImage, ConversationLink, ConversationMessage, ConversationPart, MailExternalActor,
)
from app.services.conversation import images, links, outbound, replies, sender
from app.services.conversation.channels import Prepared, Refused, Retry, Unclear
from tests.conversation.conftest import NOW
from tests.conversation.test_images import PNG, dedicated, layout as layout, pieces
from tests.conversation.test_sender import LONG, SECRET, SENT, STALE, Channel, World

# One mode of installation is enough here: ``test_images`` has both.
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("layout", ["quick_start"], indirect=True)]

BOTH = ("sent", ["sent", "sent"], set())  # a text and its image
NOT_SENT = "Synth City: An image of this answer could not be sent."
UNCLEAR = "Synth City: An image of this answer may not have arrived. Any images after it were not sent."
NO_PERMISSION = (
    "Synth City: An image of this answer could not be sent, because the Slack app may not send files. "
    "Install the app again with the permission files:write. Text works as before.")


class Images(Channel):
    """Its log has each step in order, without the notices. The upload with number n gets the file id "Fn"."""

    def __init__(self, sessions):
        super().__init__(sessions)
        self.log, self.files, self.contents, self.open_sessions, self.uploads = [], [], [], [], []
        self.uploaded, self.during_prepare, self.notices = 0, None, []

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
        if part.text.startswith("Synth City: "):
            self.notices.append(part.text)
            return await Channel(self.sessions).send(link, part)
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


async def told(world) -> list[tuple]:
    """Each notice: the message that it is about, its state and its text. They are in the database, sent or not."""
    row = ConversationMessage
    async with world.sessions() as db:
        found = await db.execute(select(row.in_reply_to_id, row.state, row.body).where(row.kind == "notice"))
        return [tuple(notice) for notice in found]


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
    # Without the link there is no notice, also when Slack's refusal and not the link ended the reply.
    assert await told(world) == ([(message, "sent", NOT_SENT)] if what == "late" else [])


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


@pytest.mark.parametrize("users, waits, end", [
    (1, [], ("failed", ["sent", "failed"], {"image_unavailable"})), (2, [5, 30], BOTH)])
async def test_a_reply_waits_while_the_work_root_is_away(world, layout, monkeypatch, tmp_path, users, waits, end):  # noqa: F811
    """It is back for the third attempt. With one user there is no work root, so the file is lost."""
    if users == 2:
        world.folder = dedicated(layout, tmp_path / "work")
    message, root, looks = await write(world), world.folder.path.parent, []
    away = root.rename(root.with_name("away"))

    def find(address):
        looks.append(address)
        if len(looks) == 3:
            away.rename(root)
        return world.folder

    monkeypatch.setattr(images, "image_folder", find)
    await world.run(1)
    assert await world.state(message) == end and world.waits == waits
    assert world.channel.log == ["words", "prepare 1", "share F1"][:3 if users == 2 else 1]


@pytest.mark.parametrize("uploads, answers, code, notice", [
    ([Refused("missing_scope")], [], "missing_scope", NO_PERMISSION),
    ([Refused("synthetic_code")], [], "synthetic_code", NOT_SENT),
    ([Retry(None)] * 5, [], "attempts_used_up", NOT_SENT),
    ([], [Refused("missing_scope")], "missing_scope", NO_PERMISSION),
    ([], [Unclear()], "send_unclear", UNCLEAR),
], ids=["permission", "upload refused", "attempts", "permission to share", "unclear"])
async def test_the_notice_for_each_reason(world, uploads, answers, code, notice):
    """The second of three images fails. The notice comes once, after what was written before the failure."""
    message, after = await write(world, count=3), await world.write("after")
    world.channel.uploads, world.channel.answers = [Prepared("F1"), *uploads], [0, 0, *answers]
    world.channel.found = [None]
    await world.run(1)
    assert await world.state(message) == ("failed", ["sent", "sent", "failed", "failed"], {code})
    assert await world.state(after) == SENT and world.channel.sent[1][-1] == "after"
    assert await told(world) == [(message, "sent", notice)] and world.channel.notices == [notice]
    async with world.sessions() as db:  # what the Supervisor reads
        state = await replies._state(db, await db.get_one(ConversationMessage, message))
    assert (state.state, state.parts_sent, state.parts_total, state.failure) == ("failed", 2, 4, code)


@pytest.mark.parametrize("answers", [[Refused("missing_scope")], [0, Unclear()], [0, 0, Refused("synthetic_code")]],
                         ids=["first part", "second part unclear", "last part"])
async def test_no_notice_when_the_text_did_not_arrive(world, answers):
    message = await write(world, LONG)
    world.channel.answers, world.channel.found = answers, [None]
    await world.run(1)
    assert (await world.state(message))[0] == "failed" and world.channel.uploaded == 0
    assert await told(world) == []


async def test_a_notice_that_fails_makes_no_other_one(world):
    message = await write(world)
    world.channel.uploads = [Refused("synthetic_code")]

    async def refuse(self, link, part):
        if part.text.startswith("Synth City: "):
            return Refused("synthetic_code")
        return await Images.send(self, link, part)

    world.channel.send = refuse.__get__(world.channel)
    await world.run(1)
    assert await told(world) == [(message, "failed", NOT_SENT)]


@pytest.mark.parametrize("fails", [True, False], ids=["not stored", "stored"])
async def test_the_notice_comes_once_after_a_restart(world, monkeypatch, fails):
    """The controller stops when it stores the refusal. Both are stored, or none of them."""
    message = await write(world)
    world.channel.uploads = [Refused("synthetic_code")] * 2
    await stop_at(world, monkeypatch, 5, fails)
    assert (await world.state(message))[0] == ("queued" if fails else "failed")
    assert len(await told(world)) == (0 if fails else 1)
    await world.sender.recover()
    await world.run(1)
    assert await told(world) == [(message, "sent", NOT_SENT)] and world.channel.notices == [NOT_SENT]


@pytest.mark.parametrize("notice_works", [True, False], ids=["with the notice", "without it"])
@pytest.mark.parametrize("where", ["refused", "too old", "too old at the start", "not found at the start"])
async def test_a_failure_is_stored_without_its_notice(world, monkeypatch, caplog, where, notice_works):
    """When the notice cannot be stored, the failure is. Otherwise the messages after it would wait for ever."""
    message = await write(world)
    if where != "refused":
        state = "sending" if where == "not found at the start" else "waiting"
        await change(world, update(ConversationPart).where(ConversationPart.id == 1).values(state="sent"))
        await change(world, update(ConversationPart).where(ConversationPart.id == 2).values(state=state))
        world.now += timedelta(minutes=30)
    world.channel.uploads, world.channel.found = [Refused("synthetic_code")], [None]
    if not notice_works:
        async def broken(db, *_, **__):
            await db.execute(text(f"SELECT 1 FROM {SECRET.replace('-', '_')}"))

        monkeypatch.setattr(sender, "notify", broken)
    if where.endswith("at the start"):
        await world.sender.recover()
        assert (await world.state(message))[0] == "failed"
    async with world.sessions.begin() as db:
        after = (await outbound.enqueue(db, await db.get_one(ConversationLink, 1), kind="final", body="after",
                                        now=world.now)).id
    await world.run(1)
    code = {"refused": "synthetic_code", "not found at the start": "send_unclear"}.get(where, "stale")
    assert await world.state(message) == ("failed", ["sent", "failed"], {code}) and await world.state(after) == SENT
    notice = UNCLEAR if code == "send_unclear" else NOT_SENT
    assert await told(world) == ([(message, "sent", notice)] if notice_works else [])
    assert SECRET not in caplog.text and SECRET.replace("-", "_") not in caplog.text


async def test_a_notice_that_cannot_be_stored_costs_only_its_own_reply(world, monkeypatch):
    """Three replies got too old while the controller was off. Only the notice of the second one fails."""
    old, notify = [await write(world, body) for body in ("one", "two", "three")], sender.notify
    await change(world, update(ConversationPart).where(ConversationPart.part_no == 1).values(state="sent"))
    world.now += timedelta(minutes=30)

    async def second_fails(db, reply, *args, **options):
        if reply.id == old[1]:
            await db.execute(text("SELECT 1 FROM no_such_table"))
        await notify(db, reply, *args, **options)

    monkeypatch.setattr(sender, "notify", second_fails)
    await world.sender.recover()
    assert [await world.state(reply) for reply in old] == [("failed", ["sent", "failed"], {"stale"})] * 3
    assert await told(world) == [(old[0], "queued", NOT_SENT), (old[2], "queued", NOT_SENT)]
    await world.run(1)
    assert world.channel.notices == [NOT_SENT] * 2 and world.channel.uploaded == 0
