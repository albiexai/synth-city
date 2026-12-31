"""After a gap, the owner is told which messages did not arrive (v4.8, #3558). Slack is a fake, every id invented."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage
from app.services.conversation import intake, limits, missed
from app.services.conversation.slack.adapter import SlackChannel
from tests.conversation.conftest import NOW
from tests.conversation.slack.conftest import Chats
from tests.conversation.test_worker import desk as desk, layout as layout

pytestmark = pytest.mark.asyncio
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
RUN = missed.MissedSearch.run
BACK = NOW + 2 * HOUR  # when the factory is connected again. The links are from NOW.


def moment(at) -> str:
    return f"<!date^{int(at.replace(tzinfo=UTC).timestamp())}^{{date_short}} {{time}}|{at:%Y-%m-%d %H:%M} UTC>"


class Office:
    def __init__(self, desk, slack, monkeypatch):  # noqa: F811
        self.desk, self.slack, self.chats = desk, slack, Chats(slack, lambda: desk.now, D3="B1")
        self.waits: list[float] = []
        desk.now = BACK

        async def pause(seconds):
            self.waits.append(seconds)
            desk.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)

        async def idle(search):
            await asyncio.Event().wait()  # the channel's own search, so that the test makes the steps

        monkeypatch.setattr(missed, "_pause", pause)
        monkeypatch.setattr(missed.MissedSearch, "run", idle)
        self.monkeypatch = monkeypatch

    def after_group(self, number: int, then):
        """Run ``then`` once, between the commit of this group and the next transaction."""
        pause, left = missed._pause, [number]

        async def and_then(seconds):
            await pause(seconds)
            if seconds == limits.MISSED_GROUP_PAUSE.total_seconds():
                left[0] -= 1
                if not left[0]:
                    await then()

        self.monkeypatch.setattr(missed, "_pause", and_then)

    @asynccontextmanager
    async def connected(self):
        self.channel = SlackChannel(self.slack.client(), clock=lambda: self.desk.now, connect=self.slack.connect,
                                    sleep=lambda _: asyncio.sleep(0))
        async with asyncio.timeout(30), self.channel.running(self.desk.sessions):
            await self.opened()
            yield

    async def opened(self, before=None):
        self.connection = await self.slack.opened.get()
        while self.channel.socket.connected_since in (None, before):
            await asyncio.sleep(0)

    async def reconnects(self):
        before = self.channel.socket.connected_since
        await self.connection.close()
        await self.opened(before)

    def searcher(self) -> missed.MissedSearch:
        return missed.MissedSearch(self.desk.sessions, self.channel, clock=lambda: self.desk.now)

    async def searches(self) -> missed.MissedSearch:
        """A controller sees the connection, waits, and searches."""
        search = self.searcher()
        await search.step()
        self.desk.now += limits.MISSED_SEARCH_AFTER
        await search.step()
        return search

    async def rows(self, *where):
        async with self.desk.sessions() as db:
            return list(await db.scalars(select(ConversationMessage).where(*where).order_by(ConversationMessage.id)))

    async def told(self, link=1) -> list[str]:
        return [row.body for row in await self.rows(
            ConversationMessage.kind == "notice", ConversationMessage.link_id == link)]

    async def named(self, link=1) -> list[str]:
        return [row.external_message_id for row in await self.rows(
            ConversationMessage.direction == "in", ConversationMessage.link_id == link)]

    def reads(self, chat=None) -> int:
        return sum(method.startswith("conversations.") and form.get("limit") == "100"
                   and chat in (None, form["channel"]) for method, _, form in self.slack.calls)


@pytest_asyncio.fixture
async def office(desk, slack, monkeypatch):  # noqa: F811
    return Office(desk, slack, monkeypatch)


def event(message_id: str, at, chat="D1") -> intake.InboundEvent:
    return intake.InboundEvent(
        channel="slack", account_key="T1:A1", chat_key=chat, sender_key="U1", sender_alt_key=None,
        external_message_id=message_id, sent_at=at, content_kind="text", entry_method="typed",
        text="synthetic private words")


async def test_the_running_channel_searches_by_itself(office, monkeypatch):
    monkeypatch.setattr(missed.MissedSearch, "run", RUN)
    office.chats.write("D1", NOW + HOUR)
    async with office.connected():
        while not await office.told():
            await asyncio.sleep(0)

    assert office.desk.now >= BACK + limits.MISSED_SEARCH_AFTER  # not before Slack's repeats are over


@pytest.mark.parametrize("count", [0, 1, 3], ids=["none", "one", "many"])
async def test_the_owner_is_told_once_how_many_messages_never_arrived(office, caplog, count):
    caplog.set_level(logging.INFO)
    desk, chats = office.desk, office.chats
    times = [NOW + HOUR + number * MINUTE for number in range(count)]
    lost = [chats.write("D1", at) for at in times]
    arrived = chats.write("D1", NOW + 30 * MINUTE)
    async with desk.sessions() as db:
        await intake.receive(db, event(arrived, NOW + 30 * MINUTE), now=NOW + 30 * MINUTE)
    chats.write("D1", NOW + HOUR, user="U2")  # not the person of the link
    chats.write("D1", NOW + HOUR + MINUTE / 2, bot_id="B1")  # an answer
    chats.write("D1", BACK - limits.MISSED_LOOK_BACK - MINUTE)
    chats.write("D1", BACK + limits.CLOCK_AHEAD_ACCEPTED + MINUTE)  # after the gap, so it arrives by itself
    async with office.connected():
        search = await office.searches()
        await search.step()
        await office.searches()  # a restart after the search

    notices = await office.told()
    if count == 1:
        assert notices == [f"Synth City: 1 message from you did not arrive, sent {moment(times[0])}. The factory does "
                           "not deliver it later. Send it again if you still need it."]
    elif count:
        assert notices == [f"Synth City: 3 messages from you did not arrive, sent from {moment(times[0])} to "
                           f"{moment(times[-1])}. The factory does not deliver them later. Send them again if you "
                           "still need them."]
    else:
        assert notices == []
    rows = await office.rows(ConversationMessage.external_message_id.in_(lost))
    assert [(row.external_message_id, row.state, row.state_reason, row.body) for row in rows] == [
        (message_id, "failed", "not_connected", None) for message_id in lost]
    for message_id, at in zip(lost, times):  # Slack's repeat comes after all
        async with desk.sessions() as db:
            assert await intake.receive(db, event(message_id, at), now=desk.now) == "repeated"
    assert await office.named() == [arrived, *lost]
    assert "private words" not in caplog.text


async def test_each_message_is_named_once_after_a_second_gap_and_a_restart_during_the_search(office):
    desk, chats = office.desk, office.chats
    first = chats.write("D1", NOW + HOUR)
    async with office.connected():
        answer, asked = office.slack.answers["conversations.history"], asyncio.Event()
        office.slack.answers["conversations.history"] = lambda form: (
            answer(form) if form["limit"] == "1" else asked.set())  # no answer, as at a stop of the controller
        search = office.searcher()
        await search.step()
        desk.now += limits.MISSED_SEARCH_AFTER
        stopped = asyncio.create_task(search.step())
        await asked.wait()
        stopped.cancel()
        await asyncio.wait([stopped])
        assert await office.named() == []
        office.slack.answers["conversations.history"] = answer

        search = office.searcher()  # the next controller, with a gap before it and one 5 minutes later
        desk.now = BACK + HOUR
        await office.reconnects()
        await search.step()
        second = chats.write("D1", desk.now + 4 * MINUTE)
        desk.now += 5 * MINUTE
        await office.reconnects()
        await search.step()
        desk.now += 5 * MINUTE  # 10 minutes after the first one: its search is not moved, and ends at its own time
        await search.step()
        assert await office.named() == [first]
        desk.now += 5 * MINUTE
        await search.step()

    assert await office.named() == [first, second]
    assert [body.split(",")[0] for body in await office.told()] == ["Synth City: 1 message from you did not arrive"] * 2


@pytest.mark.parametrize("why", ["removed", "removed while Slack is read", "not proved while Slack is read", "no team"])
async def test_only_a_link_that_is_live_and_proved_is_told(office, monkeypatch, why):
    desk, chats = office.desk, office.chats
    chat = "D3" if why == "no team" else "D1"
    number = int(chat[1])
    chats.write(chat, NOW + HOUR)
    other = chats.write("D2", NOW + HOUR)
    read = missed.MissedSearch._read_chat

    async def then_change(this, link_id, *window):
        found = await read(this, link_id, *window)
        if link_id == number and why == "removed while Slack is read":
            async with desk.sessions.begin() as db:
                (await db.get_one(ConversationLink, link_id)).removed_at = desk.now
        if why == "not proved while Slack is read":
            monkeypatch.setattr(office.channel, "is_proved", lambda link: link.id != number)
        return found

    monkeypatch.setattr(missed.MissedSearch, "_read_chat", then_change)
    if why == "removed":
        async with desk.sessions.begin() as db:
            (await db.get_one(ConversationLink, number)).removed_at = desk.now
    async with office.connected():
        await office.searches()

    assert await office.named(number) == [] and await office.told(number) == []
    assert await office.named(2) == [other]
    assert bool(office.reads(chat)) == why.endswith("read")


@pytest.mark.parametrize(("answers", "told", "waits"), [
    ([{"ok": False, "error": "missing_scope"}], [0, 1], []),
    ([(429, "Retry-After: 30\r\n", {})], [1, 1], [30]),
    ([(429, "", {})] * 5, [0, 1], [5, 30, 120, 420]),
    ([(429, "Retry-After: 3601\r\n", {})], [0, 0], []),
], ids=["refused", "a limit", "a limit that stays", "a wait of more than an hour"])
async def test_slack_refuses_or_limits_the_search(office, answers, told, waits):
    """The limit is one for all chats, so the next read of any chat waits too."""
    office.chats.write("D1", NOW + HOUR)
    office.chats.write("D2", NOW + HOUR)
    history, left = office.slack.answers["conversations.history"], list(answers)
    office.slack.answers["conversations.history"] = lambda form: (
        left.pop(0) if left and form["limit"] == "100" else history(form))
    async with office.connected():
        await office.searches()

    assert [len(await office.told(link)) for link in (1, 2)] == told
    assert [round(seconds) for seconds in office.waits if seconds > 2] == waits
    if told == [1, 1]:
        # Between two reads without a limit: the rest of the pause, after the pause that follows the storage.
        assert (limits.MISSED_READ_PAUSE - limits.MISSED_GROUP_PAUSE).total_seconds() in office.waits


@pytest.mark.parametrize(("pages", "threads", "count", "at_least"), [
    (5, 20, 4, False), (1, 20, 2, True), (5, 0, 3, True),
], ids=["all pages and threads", "more pages than are read", "more threads than are read"])
async def test_answers_in_threads_and_later_pages_count(office, monkeypatch, pages, threads, count, at_least):
    desk, chats = office.desk, office.chats
    chats.page = 2
    monkeypatch.setattr(limits, "MISSED_HISTORY_PAGES", pages)
    monkeypatch.setattr(limits, "MISSED_THREADS", threads)
    parent = chats.write("D1", NOW + 30 * MINUTE, user="UBOT", bot_id="B1", reply_count=1)
    chats.write("D1", NOW + 31 * MINUTE, thread_ts=parent)
    for number in range(3):
        chats.write("D1", NOW + HOUR + number * MINUTE)
    async with office.connected():
        await office.searches()

    [notice] = await office.told()
    assert notice.startswith(f"Synth City: {'At least ' if at_least else ''}{count} messages from you")


@pytest.mark.parametrize(("method", "answers", "count", "others"), [
    ("conversations.history", [{"ok": False, "error": "missing_scope"}], 2, 1),
    ("conversations.replies", [{"ok": False, "error": "thread_not_found"}], 3, 1),
    ("conversations.history", [(429, "", {})] * 5, 2, 1),
    ("conversations.history", [(429, "Retry-After: 3601\r\n", {})], 2, 0),
], ids=["a later page", "a thread", "the fifth try", "a wait of more than an hour"])
async def test_a_chat_that_is_read_in_part_is_told_with_at_least(office, method, answers, count, others):
    chats = office.chats
    chats.page = 2
    chats.write("D1", NOW + 30 * MINUTE, user="UBOT", bot_id="B1", reply_count=1)
    lost = [chats.write("D1", NOW + HOUR + number * MINUTE) for number in range(3)]
    chats.write("D2", NOW + HOUR)
    answer, left = office.slack.answers[method], list(answers)
    later = method == "conversations.replies"  # the first page of the history is read
    office.slack.answers[method] = lambda form: (
        left.pop(0) if left and form["channel"] == "D1" and (later or form.get("cursor")) else answer(form))
    async with office.connected():
        await office.searches()

    [notice] = await office.told()
    assert notice.startswith(f"Synth City: At least {count} messages from you")
    assert len(await office.told(2)) == others  # a long wait still ends the search of the other chats
    async with office.desk.sessions() as db:
        assert await intake.receive(db, event(lost[-1], NOW + HOUR + 2 * MINUTE), now=office.desk.now) == "repeated"


@pytest.mark.parametrize(("group", "pages", "too_late", "told"), [
    (1, 5, False, "5 messages"),
    (3, 5, False, "5 messages"),
    (3, 1, False, "At least 5 messages"),
    (1, 5, True, "At least 2 messages"),
], ids=["after the first group", "before the notice", "the first search read a part", "too late for the rest"])
async def test_after_a_stop_one_notice_counts_what_was_stored(office, monkeypatch, group, pages, too_late, told):
    desk, chats = office.desk, office.chats
    chats.page = 5
    monkeypatch.setattr(limits, "MISSED_GROUP", 2)
    monkeypatch.setattr(limits, "MISSED_HISTORY_PAGES", pages)
    chats.write("D1", NOW + 30 * MINUTE, user="UBOT", bot_id="B1")  # on the second page
    lost = [chats.write("D1", NOW + HOUR + number * MINUTE) for number in range(5)]

    async def stop():
        raise asyncio.CancelledError

    office.after_group(group, stop)
    async with office.connected():
        with pytest.raises(asyncio.CancelledError):
            await office.searches()
        assert await office.named() == lost[:2 * group] and await office.told() == []
        async with desk.sessions() as db:  # stored and not yet told: Slack's repeat is not delivered
            assert await intake.receive(db, event(lost[0], NOW + HOUR), now=desk.now) == "repeated"
        monkeypatch.setattr(limits, "MISSED_HISTORY_PAGES", 5)
        if too_late:
            desk.now = BACK + 30 * HOUR
            await office.reconnects()
        await office.searches()  # the next controller
        await office.searches()

    [notice] = await office.told()
    assert notice.startswith(f"Synth City: {told} from you")
    rows = await office.rows(ConversationMessage.direction == "in")
    assert {row.state_reason for row in rows} == {"not_connected"}


@pytest.mark.parametrize("group", [1, 3], ids=["between two groups", "before the notice"])
async def test_a_link_that_is_removed_during_the_storage_is_not_told(office, monkeypatch, group):
    monkeypatch.setattr(limits, "MISSED_GROUP", 1)
    lost = [office.chats.write("D1", NOW + HOUR + number * MINUTE) for number in range(3)]
    office.chats.write("D2", NOW + HOUR)

    async def remove():
        async with office.desk.sessions.begin() as db:
            (await db.get_one(ConversationLink, 1)).removed_at = office.desk.now

    office.after_group(group, remove)
    async with office.connected():
        await office.searches()

    assert await office.named() == lost[:group] and await office.told() == []
    assert len(await office.told(2)) == 1


async def test_a_message_that_arrives_between_two_groups_is_not_counted(office, monkeypatch):
    monkeypatch.setattr(limits, "MISSED_GROUP", 1)
    lost = [office.chats.write("D1", NOW + HOUR + number * MINUTE) for number in range(3)]

    async def arrives():  # Slack's repeat, after the ids without a row were read
        async with office.desk.sessions() as db:
            await intake.receive(db, event(lost[1], NOW + HOUR + MINUTE), now=office.desk.now)

    office.after_group(1, arrives)
    async with office.connected():
        await office.searches()

    assert any(body.startswith("Synth City: 2 messages from you") for body in await office.told())


async def test_a_message_from_before_the_link_is_not_named(office):
    chats = office.chats
    async with office.desk.sessions.begin() as db:  # the code that made the link, with Slack's time
        db.add(ConversationMessage(
            link_id=1, actor_id=7, conversation_id=(await db.get_one(ConversationLink, 1)).conversation_id, seq=1,
            direction="in", speaker="owner", kind="link_code", channel="slack", account_key="T1:A1", chat_key="D1",
            external_message_id="code", reference="abcdef", state="failed", state_changed_at=NOW, created_at=NOW,
            received_at=NOW, sent_at=NOW))
    chats.write("D1", NOW - MINUTE)
    after = chats.write("D1", NOW + MINUTE)
    async with office.connected():
        await office.searches()

    assert await office.named() == ["code", after]


async def test_a_missed_message_takes_a_yes_back_and_the_notice_shows_local_times(office):
    desk, chats = office.desk, office.chats
    asked = NOW + HOUR
    async with desk.sessions() as db:
        await intake.receive(db, event("1.000001", asked - MINUTE), now=asked - MINUTE)
        await intake.receive(db, event("1.000002", asked + 3 * MINUTE), now=asked + 3 * MINUTE)
    async with desk.sessions.begin() as db:
        request, yes = await db.scalars(select(ConversationMessage).order_by(ConversationMessage.id))
        db.add(ConversationConfirmation(message_id=request.id, answer_message_id=yes.id, state="confirmed",
                                        action="a", target="t", created_at=NOW, fully_sent_at=asked))
    chats.write("D1", asked + MINUTE)  # sent between the request and the yes
    async with office.connected():
        await office.searches()
        [notice] = await office.told()
        async with desk.sessions() as db:
            link = await db.get_one(ConversationLink, 1)
        await office.channel._client.post_message(link.chat_key, notice, part_key="1", notice=True)

    async with desk.sessions() as db:
        [confirmation] = await db.scalars(select(ConversationConfirmation))
    assert (confirmation.state, confirmation.cancel_reason) == ("cancelled", "late_message")
    assert chats.posts[-1]["text"] == notice.replace("&", "&amp;")  # the date stays a date for Slack
