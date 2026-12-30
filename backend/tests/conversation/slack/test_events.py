"""What each event of Slack becomes, and what the factory stores of it (v4.7, #2764). Every id is invented."""
import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.models.database import ConversationConfirmation, ConversationImage, ConversationLink, ConversationMessage
from app.services.conversation import channels, intake
from app.services.conversation.confirmations import evaluate
from app.services.conversation.slack import events
from tests.conversation.conftest import NOW
from tests.conversation.test_confirmations import ask, at

WORDS = "synthetic words of the owner"
ID = "1766577600.000200"
LATER = "1766577660.000300"
GONE = {"type": "message", "user": "U1", "text": WORDS, "ts": ID}


def ts(seconds: float) -> str:
    return f"{(at(seconds) - datetime(1970, 1, 1)) // timedelta(seconds=1)}.{at(seconds).microsecond:06}"


def payload(**event) -> dict:
    """A message in the owner's direct message. A field with None is left out."""
    event = {"type": "message", "channel": "D1", "channel_type": "im", "user": "U1", "text": WORDS, "ts": ID, **event}
    return {"team_id": "T1", "api_app_id": "A1", "event": {k: v for k, v in event.items() if v is not None}}


def later(subtype, **event) -> dict:
    """Slack's report about an older message. Its own id and time are not those of that message."""
    return payload(subtype=subtype, user=None, text=None, hidden=True, ts=LATER, event_ts=LATER, **event)


def edited(new=WORDS, old=WORDS, **message) -> dict:
    message = {**GONE, "text": new, "edited": {"user": "U1", "ts": LATER}, **message}
    return later("message_changed", message={k: v for k, v in message.items() if v is not None},
                 previous_message=None if old is None else {**GONE, "text": old})


def reaction(channel="D1", at=LATER, item="message", **event) -> dict:
    return payload(type="reaction_added", reaction="thumbsup", item={"type": item, "channel": channel, "ts": ID},
                   event_ts=at, **{"channel": None, "channel_type": None, "text": None, "ts": None, **event})


def test_text_message():
    event, change = events.read(payload())
    assert change is None and event == intake.InboundEvent(
        channel="slack", account_key="T1:A1", chat_key="D1", sender_key="U1", sender_alt_key=None,
        external_message_id=ID, sent_at=datetime(2025, 12, 24, 12, 0, 0, 200), content_kind="text",
        entry_method="typed", text=WORDS)


def test_message_time_keeps_order_within_a_second():
    times = [events.read(payload(ts=f"1766577600.{micros:06}"))[0].sent_at for micros in (1, 2, 999_999)]
    assert [time.microsecond for time in times] == [1, 2, 999_999] and times == sorted(times)


@pytest.mark.parametrize("sent, shown", [
    ("a &lt;b&gt; &amp;amp; c", "a <b> &amp; c"),
    ("&lt;@U2&gt;", "<@U2>"),
    ("<@U2> <@U2|sam> <#C2|general> <#C2|> <#C2>", "@U2 @sam #general #C2 #C2"),
    ("<!here> <!subteam^S2|@builders> <!subteam^S2> <!date^1^{date}|1 January>", "@here @builders @S2 1 January"),
    ("<https://a.example/?x=1&amp;y=2>", "https://a.example/?x=1&y=2"),
    ("<http://a.example|a.example> <mailto:sam@a.example|sam@a.example>", "a.example sam@a.example"),
    ("<https://b.example|a.example>", "a.example (https://b.example)"),
])
def test_text_is_what_the_owner_sees(sent, shown):
    assert events.read(payload(text=sent))[0].text == shown


@pytest.mark.parametrize("thread_ts, thread_id", [(None, None), (ID, None), (LATER, LATER), ("", ""), (5, ""), ([], "")])
def test_thread_of_a_message(thread_ts, thread_id):
    """The first message of a thread names itself. A thread that cannot be read is still a thread, of no message."""
    assert events.read(payload(thread_ts=thread_ts))[0].thread_id == thread_id


@pytest.mark.parametrize("mark", ["is_share", "is_msg_unfurl"])
def test_forwarded_message(mark):
    assert events.read(payload(attachments=[{"text": "other"}, {mark: True}]))[0].forwarded
    assert not events.read(payload(attachments=[{"text": "other"}]))[0].forwarded


@pytest.mark.parametrize("subtype", ["file_share", None])
@pytest.mark.parametrize("files, kind", [
    ([{"id": "F1", "mimetype": "image/png"}], "file"), ([{"mimetype": "audio/mp4"}], "voice"),
    ([{"mimetype": "video/mp4", "subtype": "slack_audio"}], "voice"), ([{"mimetype": "application/zip"}], "other"),
    ([{"mimetype": "image/png"}, {"mimetype": "audio/mp4"}], "other"), ([{}], "other"),
])
def test_file_is_not_text(subtype, files, kind):
    assert events.read(payload(subtype=subtype, files=files))[0].content_kind == kind


PNG = {"id": "F1", "mimetype": "image/png", "name": "private.png", "mode": "hosted"}
JPG = {"id": "F2", "mimetype": "image/jpeg", "mode": "hosted"}
GIF = {"id": "F3", "mimetype": "image/gif", "mode": "hosted"}
REMOVED = {"id": "F2", "mode": "tombstone"}
# The types and modes of Slack for .txt, .md, .csv, .json, .log and .pdf, as measured for the design.
TYPES = ["text/plain", "text/plain", "text/csv", "text/plain", "text/plain", "application/pdf"]
SIX = [{"id": f"F1{number}", "mimetype": mime_type, "name": "private.png",
        "mode": "snippet" if mime_type.startswith("text/") else "hosted"} for number, mime_type in enumerate(TYPES)]
PDF = SIX[5]
OTHER_TYPES = ["text/html", "TEXT/HTML; charset=utf-8", "image/svg+xml", "application/zip", "application/pdfx", "text",
               "application/octet-stream", "application/xhtml+xml", "", None, 5]


@pytest.mark.parametrize("files, images", [
    ([PNG], ("F1",)), ([JPG, PNG], ("F2", "F1")), (SIX, ("F10", "F11", "F12", "F13", "F14", "F15")),
    ([PDF, PNG, SIX[0]], ("F15", "F1", "F10")), ([{**PDF, "mimetype": "application/json"}], ("F15",)),
    *[([PNG, {**PDF, "mimetype": mime_type}, SIX[0]], ()) for mime_type in OTHER_TYPES],
    ([PNG, {"mimetype": "image/png"}], ()), ([PDF, {"id": "F3", "mimetype": "audio/mp4"}], ()), ([PDF, REMOVED], ()),
    ([{**PNG, "id": 5}], ()), ([{**PNG, "id": "F1/../x"}], ()), ([PNG, "F2"], ()), (None, ()),
    ([{**PNG, "id": each} for each in "ABCDEF"], tuple("ABCDEF")),
    ([{**PNG, "mimetype": "image/gif"}, {**JPG, "mimetype": "image/webp"}], ("F1", "F2"))])
def test_files_of_a_message(files, images):
    """All files or none: then nothing of the message is taken."""
    event, _ = events.read(payload(subtype=files and "file_share", files=files))
    assert event.images == images and "private.png" not in repr(event.__dict__)
    assert event.content_kind == ("file" if images else "other" if files else "text")


UNREADABLE = [None, {}, {"0": PNG}, "F1", "", 0, False]  # JSON can have each of them where a list belongs


@pytest.mark.parametrize("files", UNREADABLE)
def test_a_list_of_files_that_cannot_be_read_is_no_text(files):
    sent = payload()
    sent["event"]["files"] = files
    event, _ = events.read(sent)
    assert (event.content_kind, event.images) == ("other", ())


@pytest.mark.parametrize("fields", [{"subtype": "a_subtype_of_next_year", "event_ts": ID}, {"channel_type": None}])
def test_images_of_an_unclear_message_are_not_taken(fields):
    assert events.read(payload(files=[PNG], **fields))[0].images == ()


# The first row is what Slack sends for a removed image, as measured in #3394: both versions are the same. The others
# are synthetic: lists that differ, and a preview.
@pytest.mark.parametrize("before, after, changed", [
    ([PNG, REMOVED, GIF], [PNG, REMOVED, GIF], True), ([PNG, JPG, GIF], [PNG, REMOVED, GIF], True),
    ([PNG, JPG], [PNG], True), ([PNG], None, True), ([PNG], [JPG], True),
    ([PNG], [{**PNG, "thumb_64": "synthetic"}], False), (None, None, False)])
def test_other_images_are_an_edit(before, after, changed):
    """Also with the same text and without Slack's mark of an edit."""
    report = later("message_changed", message={**GONE, "files": after}, previous_message={**GONE, "files": before})
    found = events.read(report)
    assert (found is not None) == changed
    if changed:
        assert (found[1], found[0].external_message_id, found[0].images) == ("edited", ID, ())


def test_images_without_the_old_message():
    """Only a removed image is an edit then."""
    assert events.read(later("message_changed", message={**GONE, "files": [PNG, JPG]})) is None
    event, change = events.read(later("message_changed", message={**GONE, "files": [PNG, REMOVED]}))
    assert (change, event.external_message_id) == ("edited", ID)


@pytest.mark.parametrize("old", ["synthetic words", None])  # Slack does not promise the old text
def test_edit_names_the_original(old):
    event, change = events.read(edited("a &amp; b", old))
    assert (change, event.external_message_id, event.sender_key, event.text) == ("edited", ID, "U1", "a & b")
    assert event.sent_at == events.read(payload())[0].sent_at


@pytest.mark.parametrize("report", [
    edited(attachments=[{"title": "A page"}]),  # it was edited before, and now Slack adds the preview
    edited("other words", edited=None),
])
def test_preview_is_not_an_edit(report):
    assert events.read(report) is None


@pytest.mark.parametrize("report, sender", [
    (later("message_deleted", deleted_ts=ID, previous_message=GONE), "U1"),
    (later("message_deleted", deleted_ts=ID, previous_message=GONE, channel_type=None), "U1"),
    (later("message_deleted", deleted_ts=ID), ""),  # Slack does not promise to say whose it was
    (later("message_changed", message={"subtype": "tombstone", "user": "USLACKBOT", "ts": ID}, previous_message=GONE),
     "U1"),  # it has answers in a thread
])
def test_deletion_names_the_original(report, sender):
    event, change = events.read(report)
    assert (change, event.external_message_id, event.sender_key) == ("deleted", ID, sender)


@pytest.mark.parametrize("subtype", ["me_message", "thread_broadcast", "a_subtype_of_next_year"])
def test_unknown_subtype_is_other(subtype):
    event, change = events.read(payload(subtype=subtype, event_ts=ID))
    assert (change, event.content_kind, event.external_message_id) == (None, "other", ID)
    # A report about an older message has a time of its own, and must not count as a repeat of that message.
    event, _ = events.read(payload(subtype=subtype, event_ts=LATER))
    assert (event.external_message_id, event.sent_at) == (f"other:{LATER}", datetime(2025, 12, 24, 12, 1, 0, 300))


@pytest.mark.parametrize("fields", [
    {"bot_id": "B2"}, {"bot_id": "B1", "user": "UBOT"}, {"subtype": "bot_message", "bot_id": "B2", "user": None},
    {"subtype": "a_subtype_of_next_year", "user": None}, {"subtype": "me_message", "bot_id": "B2"}, {"user": None},
    {"type": "app_home_opened"},
    {"type": "reaction_added", "user": None, "item": {"type": "message", "channel": "D1", "ts": ID}, "event_ts": LATER},
])
def test_message_without_a_person_is_dropped(fields):
    assert events.read(payload(**fields)) is None


@pytest.mark.parametrize("report", [
    edited("other words", bot_id="B1"),
    later("message_deleted", deleted_ts=ID, previous_message={**GONE, "bot_id": "B1"}),
])
def test_change_of_our_own_message_is_dropped(report):
    assert events.read(report) is None


@pytest.mark.parametrize("kind", ["channel", "group", "mpim", "app_home"])
def test_group_message_is_ignored(kind):
    assert events.read(payload(channel_type=kind)) is None
    assert events.read(payload(channel_type=kind, subtype="me_message")) is None
    assert events.read(later("message_deleted", deleted_ts=ID, previous_message=GONE, channel_type=kind)) is None


def test_message_without_a_chat_type_is_never_text():
    """It can come from a group. So it cannot link a chat or be a "yes", and it is not silent."""
    event, change = events.read(payload(channel_type=None))
    assert (change, event.content_kind, event.external_message_id) == (None, "other", ID)


def test_message_can_arrive_edited():
    assert events.read(payload(edited={"user": "U1", "ts": LATER}))[0].edited


def test_slack_connect_user_is_ignored():
    assert events.read(payload(user_team="T1"))
    assert events.read(payload(user_team="T2")) is None
    assert events.read(payload(user_team="T2", subtype="me_message")) is None
    assert events.read(edited("other words", user_team="T2")) is None


@pytest.mark.parametrize("broken", [
    payload(ts="1766577600.0002"), payload(ts=None), payload(channel=None), payload(subtype="me_message", ts=None),
    later("message_deleted"), later("message_changed"), reaction(at=None),
])
def test_unreadable_event_is_an_error(broken):
    """The socket then sees a gap, so a later "yes" does not count. The error has no text of the event."""
    with pytest.raises(ValueError, match="^slack_event_unreadable$"):
        events.read(broken)


async def store(sessions, *payloads) -> list[tuple]:
    """What is stored after these events: the state, its reason, the kind and whether the text is kept."""
    for number, each in enumerate(payloads):
        await events.store(sessions, each, clock=lambda number=number: NOW + timedelta(minutes=2, seconds=number))
    row = ConversationMessage
    async with sessions() as db:
        return [tuple(found) for found in await db.execute(select(
            row.state, row.state_reason, row.content_kind, row.body).where(row.direction == "in").order_by(row.id))]


@pytest.mark.asyncio
async def test_events_reach_the_queue(sessions):
    sent = payload(ts=ts(60))
    assert await store(sessions, sent, sent) == [("waiting", None, "text", WORDS)]
    gone = later("message_deleted", deleted_ts=ts(60))
    assert await store(sessions, gone) == [("failed", "deleted", "text", WORDS)]


@pytest.mark.asyncio
async def test_event_with_images_reaches_the_queue(sessions, monkeypatch):
    monkeypatch.setattr(intake, "IMAGES_ON", True)
    sent = payload(subtype="file_share", text="", ts=ts(60), files=[PNG, JPG])
    assert await store(sessions, sent, sent) == [("waiting", None, "file", "")]
    row = ConversationImage
    async with sessions() as db:
        found = (await db.execute(select(row.position, row.external_file_id).order_by(row.position))).all()
    assert [tuple(each) for each in found] == [(1, "F1"), (2, "F2")]


@pytest.mark.asyncio
@pytest.mark.parametrize("files, stored, taken", [
    ([PDF], ("waiting", None, "file", "yes"), 1), ([PNG, PDF, SIX[2]], ("waiting", None, "file", "yes"), 3),
    (SIX, ("failed", "too_many_files", "file", None), 0),
    ([PDF, {**PNG, "mimetype": "text/html"}], ("failed", "not_text", "other", None), 0),
    *[(files, ("failed", "not_text", "other", None), 0) for files in UNREADABLE]])
async def test_a_yes_with_files_never_confirms(sessions, monkeypatch, files, stored, taken):
    """A refused message keeps no words, and its kind alone would stop it, too. A deletion takes back what waits."""
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: at(-1)})
    async with sessions.begin() as db:
        await ask(db)
    sent = payload(subtype="file_share", text="yes", ts=ts(60))
    sent["event"]["files"] = files
    assert await store(sessions, sent) == [stored]
    async with sessions() as db:
        yes = await db.scalar(select(ConversationMessage).filter_by(external_message_id=ts(60)))
        assert await evaluate(db, yes, now=at(130)) == ("not_text" if taken else None)
        yes.body = "yes"
        assert await evaluate(db, yes, now=at(130)) == "not_text"
        yes.content_kind = "text"  # the same words without a file
        assert isinstance(await evaluate(db, yes, now=at(130)), ConversationConfirmation)
        assert len((await db.scalars(select(ConversationImage))).all()) == taken
    deleted = ("failed", "deleted", "file", "yes") if taken else stored
    assert await store(sessions, later("message_deleted", deleted_ts=ts(60))) == [deleted]


@pytest.mark.asyncio
async def test_a_log_with_colours_is_refused_and_the_notice_names_the_cause(sessions):
    """Slack gives such a file this type, so nobody looks at its bytes."""
    log = {**SIX[4], "mimetype": "application/octet-stream", "mode": "hosted"}
    sent = payload(subtype="file_share", text="What failed here?", files=[log])
    assert await store(sessions, sent) == [("failed", "not_text", "other", None)]
    row = ConversationMessage
    async with sessions() as db:
        assert (await db.scalars(select(row.body).where(row.kind == "notice"))).all() == [
            "Synth City: Only typed text, images (PNG, JPEG, GIF or WebP), PDF and plain text files work in this "
            "version. A text file with colours or control characters does not count as plain text. "
            "Nothing was delivered."]
        assert (await db.scalars(select(ConversationImage))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state, after, reason, notices", [
    ("waiting", "failed", "edited", 1), ("delivered", "delivered", None, 0)])
async def test_removed_image_takes_a_waiting_message_back_once(sessions, monkeypatch, state, after, reason, notices):
    """The report comes again, and then once more with a preview. Before that, a preview alone changes nothing."""
    monkeypatch.setattr(intake, "IMAGES_ON", True)

    def report(*files, **fields):
        version = {**GONE, "ts": ts(60), "text": "", "files": [*files]}
        return later("message_changed", message={**version, **fields}, previous_message=version)

    preview = {"attachments": [{"title": "A page"}]}
    await store(sessions, payload(subtype="file_share", text="", ts=ts(60), files=[PNG, JPG, GIF]))
    assert await store(sessions, report(PNG, JPG, GIF, **preview)) == [("waiting", None, "file", "")]
    row = ConversationMessage
    async with sessions.begin() as db:
        await db.execute(update(row).values(state=state))
    removed = report(PNG, REMOVED, GIF)
    for each in (removed, removed, report(PNG, REMOVED, GIF, **preview)):
        assert await store(sessions, each) == [(after, reason, "file", "")]
        async with sessions() as db:
            told = (await db.scalars(select(row.body).where(row.kind == "notice"))).all()
        assert len(told) == notices and all("You changed the message" in text for text in told)


@pytest.mark.asyncio
@pytest.mark.parametrize("between", [
    lambda time: reaction(at=time), lambda time: payload(subtype="me_message", ts=time, event_ts=time),
    lambda time: payload(subtype="me_message", ts=time, channel_type=None),
    lambda time: payload(text="no, wait", ts=time, channel_type=None),
    lambda time: payload(subtype="thread_broadcast", ts=time, event_ts=time),
    lambda time: payload(subtype="a_subtype_of_next_year", ts=ts(5), event_ts=time),
], ids=["reaction", "me", "me without a type", "text without a type", "broadcast", "unknown"])
async def test_reaction_between_request_and_yes(sessions, monkeypatch, between):
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: at(-1)})
    async with sessions.begin() as db:
        await ask(db)
    stored = await store(sessions, between(ts(30)), payload(text="yes", ts=ts(60)))
    assert stored == [("failed", "not_text", "other", None), ("waiting", None, "text", "yes")]
    async with sessions() as db:
        row = ConversationMessage
        yes = await db.scalar(select(row).where(row.body == "yes"))
        assert await evaluate(db, yes, now=at(130)) == "other_message"
        assert "Only typed text, images (PNG, " in await db.scalar(select(row.body).where(row.kind == "notice"))


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    reaction("C1", ts(30)), reaction(at=ts(30), user="U2"), reaction(at=ts(30), item="file"),
    payload(channel="D9", ts=ts(30)), payload(user="U2", subtype="me_message", ts=ts(30)),
], ids=["channel", "other person", "file", "no link", "other sender"])
async def test_reaction_in_a_channel_is_dropped(sessions, event):
    assert await store(sessions, event) == []


@pytest.mark.asyncio
async def test_stop_waits_for_the_commit(sessions, monkeypatch):
    """The socket stops in the middle of the work. The message is stored, and no lock stays."""
    entered, go, receive = asyncio.Event(), asyncio.Event(), intake.receive

    async def slow(*args, **kwargs):
        entered.set()
        await go.wait()
        return await receive(*args, **kwargs)

    monkeypatch.setattr(intake, "receive", slow)
    task = asyncio.create_task(events.store(sessions, payload(ts=ts(60)), clock=lambda: at(120)))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    async with sessions.begin() as db:
        assert await db.scalar(select(ConversationMessage.state)) == "waiting"
        (await db.get_one(ConversationLink, 1)).receives_unprompted = True
