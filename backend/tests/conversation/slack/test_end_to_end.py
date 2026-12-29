"""From the owner's direct message in Slack to the Supervisor's terminal, and back (v4.7, #3373).

Everything of the factory is real. Slack and the terminal are fakes. Every id is invented.
"""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.database import ConversationLink, ConversationMessage, SupervisorSession
from app.services.conversation import channels, claims, links, replies, seen_sign, sender, signals, worker
from app.services.conversation.slack.adapter import SlackChannel
from app.services.conversation.slack.client import SlackClient
from tests.conversation.conftest import ACTOR
from tests.conversation.slack.conftest import Chats, served_links, shown_signs, ts
from tests.conversation.test_confirmation_delivery import CALLER, CONFIRMED, NOT_CONFIRMED, chat as chat, notes, texts
from tests.conversation.test_worker import MAYBE, WORDS, desk as desk, layout as layout

pytestmark = pytest.mark.asyncio
ANSWER = "synthetic answer of the Supervisor"


class Office:
    """The owner's Slack, the controller and the Supervisor's terminal."""

    def __init__(self, desk, slack, monkeypatch):  # noqa: F811
        self.desk, self.slack, self.idle = desk, slack, served_links(monkeypatch)
        self.shown = shown_signs(monkeypatch)
        self.chats = Chats(slack, lambda: desk.now, D3="B1", D9="B1")
        monkeypatch.setattr(signals, "_wake", {})
        monkeypatch.setattr(worker, "ConversationWorker", lambda sessions: self.desk.worker)
        monkeypatch.setattr(worker, "ConversationSender", partial(sender.ConversationSender, clock=lambda: desk.now))

    @asynccontextmanager
    async def controller(self):
        """In the order of the application's lifespan. A new one has nothing of the old one's memory."""
        self.desk.worker = type(self.desk.worker)(self.desk.sessions, hub=self.desk.hub, clock=lambda: self.desk.now)
        slack = SlackChannel(self.slack.client(), clock=lambda: self.desk.now, connect=self.slack.connect)
        async with asyncio.timeout(30), worker.conversation_lifespan(self.desk.sessions, {"slack": slack}):
            async with slack.running(self.desk.sessions):
                self.connection = await self.slack.opened.get()
                yield

    async def owner_writes(self, text, *, chat="D1", user="U1", app="A1", at=None, **event) -> str:  # noqa: F811
        """One minute later. Returns when the factory has stored it. ``at`` repeats an earlier event."""
        self.desk.now += timedelta(minutes=1)
        sent = at or ts(self.desk.now)
        await self.slack_reports({"type": "message", "channel": chat, "channel_type": "im", "user": user, "text": text,
                                  "ts": sent, **event}, sent, app=app)
        return sent

    async def slack_reports(self, event, envelope_id, *, app="A1", bots=("UBOT",)):
        """Returns when the factory has acknowledged the event."""
        await self.connection.send(json.dumps({"type": "events_api", "envelope_id": envelope_id, "payload": {
            "team_id": "T1", "api_app_id": app,
            "authorizations": [{"team_id": "T1", "user_id": bot, "is_bot": True} for bot in bots], "event": event}}))
        assert await self.connection.acks.get() == envelope_id

    async def delivers(self, text=WORDS, **event) -> str:
        """The owner writes, and the Supervisor has it. Returns when its sign needs nothing more."""
        sent = await self.owner_writes(text, **event)
        await self.desk.finish()
        await self.shown.get()
        return sent

    async def supervisor_answers(self, reference, kind="final", *, key="", **asks) -> str:
        """One minute later. Returns when Slack has it and its end is stored."""
        self.desk.now += timedelta(minutes=1)
        reply = replies.Reply(kind, f"synthetic-key-{kind}{key}", ANSWER, reference=reference, **asks)
        async with self.desk.sessions.begin() as db:
            sent = await replies.send_reply(db, CALLER, reply, now=self.desk.now)
            link_id = await db.scalar(select(ConversationMessage.link_id).where(
                ConversationMessage.reference == sent.reply_reference))
        signals.wake_sender(link_id)
        assert await self.idle.get() == link_id
        return sent.reply_reference

    async def messages(self) -> list[tuple]:
        """Direction, kind and state of each message, in order."""
        row = ConversationMessage
        async with self.desk.sessions() as db:
            found = await db.execute(select(row.direction, row.kind, row.state).order_by(row.id))
            return [tuple(message) for message in found]


@pytest_asyncio.fixture
async def office(desk, slack, monkeypatch):  # noqa: F811
    return Office(desk, slack, monkeypatch)


async def test_code_links_then_message_then_reply(office):
    desk = office.desk
    async with office.controller():
        async with desk.sessions.begin() as db:
            code, _ = await links.create_code(db, user_id=1, channel="slack", actor_id=ACTOR, now=desk.now)
        await office.owner_writes(code, chat="D3")
        await office.owner_writes(WORDS, chat="D3")
        await desk.finish()
        [text] = texts(desk)
        assert text.rstrip().endswith(f"The owner's words:\n{WORDS}") and code not in text
        await office.supervisor_answers(desk.terminal.pasted[0])
    async with desk.sessions() as db:
        link = await db.scalar(select(ConversationLink).order_by(ConversationLink.id.desc()).limit(1))
    assert (link.account_key, link.chat_key, link.sender_key, link.owner_user_id) == ("T1:A1", "D3", "U1", 1)
    assert [(post["channel"], post["text"]) for post in office.chats.posts] == [("D3", ANSWER)]
    assert await office.messages() == [
        ("in", "link_code", "failed"), ("in", "text", "answered"), ("out", "final", "sent")]


@pytest.mark.parametrize("text", [WORDS, "link-ABCD2345"], ids=["text", "wrong code"])
@pytest.mark.parametrize("chat_key", ["D9", "D1"], ids=["own chat", "chat of the owner"])
async def test_unlinked_user_gets_no_answer(office, text, chat_key):
    async with office.controller():
        await office.owner_writes(text, chat=chat_key, user="U9")
    assert await office.messages() == [] and texts(office.desk) == [] and office.chats.calls == []


async def test_confirm_and_claim(office):
    desk, asks = office.desk, {"action": "publish the release", "target": "v1.2.3 at abc1234"}
    async with office.controller():
        await office.owner_writes(WORDS)
        await desk.finish()
        reference = await office.supervisor_answers(desk.terminal.pasted[0], "confirmation_request", **asks)
        assert 'Reply "yes" within' in office.chats.posts[0]["text"]
        await office.owner_writes("yes")
        await desk.finish()
        assert notes(desk) == [None, CONFIRMED.format(reference)]
        async with desk.sessions.begin() as db:
            claim = await claims.claim(db, CALLER, reference, clock=lambda: desk.now)
        assert (claim.action, claim.target) == tuple(asks.values())


async def test_controller_restart_between_store_and_delivery(office):
    """Slack can repeat an event whose acknowledgement it did not get. The Supervisor gets it once."""
    desk = office.desk
    await desk.change(SupervisorSession, state="stopping")
    async with office.controller():
        sent = await office.owner_writes(WORDS)
    assert texts(desk) == [] and await office.messages() == [("in", "text", "waiting")]
    await desk.change(SupervisorSession, state="running")
    entered = asyncio.Event()
    desk.terminal.at["Enter", 1] = entered.set
    async with office.controller():
        await office.owner_writes(WORDS, at=sent)
        await entered.wait()
        await desk.finish()
    assert len(texts(desk)) == 1 and await office.messages() == [("in", "text", "delivered")]


async def test_link_does_not_pass_to_another_app(office):
    """The tokens are now those of another app in the same workspace. Its chats need links of their own."""
    desk = office.desk
    async with office.controller():
        await office.delivers()
    office.slack.calls.clear()
    office.slack.app_id = "A2"
    async with office.controller():
        await office.owner_writes("for the new app", app="A2")
        await office.supervisor_answers(desk.terminal.pasted[0])
        assert len(texts(desk)) == 1 and office.chats.calls == []
        assert await office.messages() == [("in", "text", "answered"), ("out", "final", "failed")]
        async with desk.sessions.begin() as db:
            code, _ = await links.create_code(db, user_id=1, channel="slack", actor_id=ACTOR, now=desk.now)
        await office.owner_writes(code, app="A2")
        async with desk.sessions() as db:
            assert await db.scalar(select(func.count()).select_from(ConversationLink).where(
                ConversationLink.account_key == "T1:A2", ConversationLink.chat_key == "D1")) == 1


LIMITED = (429, "Retry-After: 60\r\n", {})
NO_SCOPE = {"ok": False, "error": "missing_scope"}


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The pauses between the tries for a sign. They end at once."""
    found = []

    async def pause(seconds):
        found.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(seen_sign, "_pause", pause)
    return found


async def test_eyes_from_the_delivery_to_the_first_answer(office):
    """Each message has its own. A later answer, a "yes" and a message in a thread change nothing about that."""
    desk, asks = office.desk, {"action": "publish the release", "target": "v1.2.3 at abc1234"}
    async with office.controller():
        first = await office.delivers()
        second = await office.delivers(thread_ts=first)
        assert office.chats.eyes == {("D1", first), ("D1", second)}
        await office.supervisor_answers(desk.terminal.pasted[0], "progress")
        assert await office.shown.get() == 1 and office.chats.eyes == {("D1", second)}
        await office.supervisor_answers(desk.terminal.pasted[0])
        await office.supervisor_answers(desk.terminal.pasted[1], "confirmation_request", **asks)
        assert await office.shown.get() == 2 and office.chats.eyes == set()
        yes = await office.delivers("yes")
        assert notes(desk)[-1].startswith("The owner confirmed request")
        await office.supervisor_answers(desk.terminal.pasted[2], key="-yes")
        await office.shown.get()
    assert office.chats.signs == [
        ("add", first), ("add", second), ("remove", first), ("remove", second), ("add", yes), ("remove", yes)]


@pytest.mark.parametrize("end", ["failed", "expired", "may_not_have_arrived", "not_text"])
async def test_no_eyes_without_a_certain_delivery(office, end):
    """The next message is delivered and gets them. So the factory could show them, and did not."""
    desk = office.desk
    if end == "failed":
        await desk.change(SupervisorSession, chat_revision=None)
    if end == "may_not_have_arrived":
        desk.terminal.at["read", 3] = lambda: 1 / 0
    async with office.controller():
        early = ts(desk.now - timedelta(minutes=30)) if end == "expired" else None
        await office.owner_writes(WORDS, at=early, subtype="me_message" if end == "not_text" else None)
        await desk.finish()
        [first, notice] = await office.messages()
        assert first == ("in", "text", "failed" if end == "not_text" else end) and notice[:2] == ("out", "notice")
        await office.idle.get()  # the notice was sent, and it is no answer
        assert "Synth City: " in office.chats.posts[0]["text"]
        assert (MAYBE in office.chats.posts[0]["text"]) == (end == "may_not_have_arrived")
        await desk.change(SupervisorSession, chat_revision=worker.CHAT_REVISION)
        desk.terminal.at.pop(("read", 3), None)
        desk.terminal.show("idle-120x40")
        delivered = await office.delivers()
    assert office.chats.signs == [("add", delivered)]


@pytest.mark.parametrize(("failure", "code"), [
    (NO_SCOPE, "missing_scope"), (None, "TimeoutError"), (LIMITED, "ratelimited"), ("closed", "no_clear_answer"),
    ({"ok": False, "error": "message_not_found"}, "message_not_found"),
], ids=["no permission", "time limit", "429", "closed", "deleted message"])
@pytest.mark.parametrize("at", ["add", "remove"])
async def test_failed_sign_changes_nothing_else(office, waits, monkeypatch, caplog, at, failure, code):
    """The delivery, the answer and the notices are the ones of a healthy Slack. At most three tries, then silence."""
    def close(form):
        raise ConnectionError

    def limit(step):  # A short one only for the calls that get no answer: the others may be slow.
        if code == "TimeoutError":
            monkeypatch.setattr(seen_sign, "_CALL_LIMIT", timedelta(seconds=0.2 if step == at else 30))

    office.slack.answers[f"reactions.{at}"] = close if failure == "closed" else failure
    async with office.controller():
        limit("add")
        sent = await office.delivers()
        limit("remove")
        await office.supervisor_answers(office.desk.terminal.pasted[0])
        await office.shown.get()
    assert await office.messages() == [("in", "text", "answered"), ("out", "final", "sent")]
    assert [post["text"] for post in office.chats.posts] == [ANSWER] and len(texts(office.desk)) == 1
    tries = 1 if code in ("missing_scope", "message_not_found") else 3
    removes = [("remove", sent)] * (tries if at == "remove" else code != "missing_scope")
    assert office.chats.signs == [("add", sent)] * (tries if at == "add" else 1) + removes
    assert waits == ([] if tries == 1 else [60, 60] if failure is LIMITED else [5, 30])
    logged = [record.getMessage() for record in caplog.records if "sign" in record.getMessage()]
    assert len(logged) == tries and all(f"({code})" in line for line in logged)
    assert not [line for line in logged for private in (WORDS, ANSWER, sent, "D1", "U1") if private in line]


async def test_missing_permission_turns_the_eyes_off_until_the_next_start(office, caplog):
    """For every chat of this app. Each start finds out again."""
    office.slack.answers["reactions.add"] = [NO_SCOPE, NO_SCOPE, office.chats.add]
    async with office.controller():
        first = await office.delivers()
        await office.delivers(chat="D2")
        await office.supervisor_answers(office.desk.terminal.pasted[0])
        await office.shown.get()
        assert office.chats.signs == [("add", first)] and caplog.text.count("missing_scope") == 1
    async with office.controller():
        second = await office.delivers()
        assert office.chats.signs == [("add", first), ("add", second)] and caplog.text.count("missing_scope") == 2


async def test_sign_gives_up_when_slack_names_a_long_time(office, waits):
    office.slack.answers["reactions.add"] = (429, "Retry-After: 301\r\n", {})
    async with office.controller():
        sent = await office.delivers()
    assert office.chats.signs == [("add", sent)] and waits == []


async def test_answer_does_not_wait_for_the_eyes_and_ends_them(office, monkeypatch):
    """Slack is slow with the eyes. The answer arrives meanwhile, and the eyes go when they are there."""
    entered, go, react = asyncio.Event(), asyncio.Event(), SlackClient.react

    async def slow(*args, **options):
        entered.set()
        await go.wait()
        return await react(*args, **options)

    monkeypatch.setattr(SlackClient, "react", slow)
    async with office.controller():
        sent = await office.owner_writes(WORDS)
        await office.desk.finish()
        await entered.wait()
        await office.supervisor_answers(office.desk.terminal.pasted[0])
        assert len(office.chats.posts) == 1 and office.chats.signs == []
        go.set()
        await office.shown.get()
    assert office.chats.signs == [("add", sent), ("remove", sent)] and office.chats.eyes == set()


@pytest.mark.parametrize("answer", [{"ok": False, "error": "restricted_action"}, None], ids=["failed", "unclear"])
async def test_answer_that_did_not_arrive_leaves_the_eyes(office, monkeypatch, answer):
    """The next one arrives and takes them away."""
    post = office.slack.answers["chat.postMessage"]
    office.slack.answers["chat.postMessage"] = [answer, post]
    async with office.controller():
        sent = await office.delivers()
        with monkeypatch.context() as patch:
            if answer is None:
                patch.setattr(sender, "_CALL_LIMIT", timedelta(seconds=0.5))
            await office.supervisor_answers(office.desk.terminal.pasted[0], "progress")
        assert (await office.messages())[-1] == ("out", "progress", "failed")
        await office.supervisor_answers(office.desk.terminal.pasted[0])
        await office.shown.get()
    assert office.chats.signs == [("add", sent), ("remove", sent)] and len(office.chats.posts) == 1


async def test_restart_between_delivery_and_answer(office):
    async with office.controller():
        sent = await office.delivers()
    assert office.chats.eyes == {("D1", sent)}
    async with office.controller():
        await office.supervisor_answers(office.desk.terminal.pasted[0])
        await office.shown.get()
    assert office.chats.signs == [("add", sent), ("remove", sent)] and office.chats.eyes == set()


async def test_removed_chat_gets_no_call(office):
    async with office.controller():
        sent = await office.delivers()
        await office.desk.change(ConversationLink, removed_at=office.desk.now)
        signals.wake_signs(1)
        await office.shown.get()
    assert office.chats.signs == [("add", sent)]


@pytest.mark.parametrize("user", ["UBOT", "U1"], ids=["our own", "the owner"])
async def test_reaction_during_an_open_request(office, monkeypatch, user):
    """Slack reports our own eyes too, and may leave our bot out of the event's list. Only a person's act counts."""
    desk, asks = office.desk, {"action": "publish the release", "target": "v1.2.3 at abc1234"}
    async with office.controller():
        sent = await office.delivers()
        reference = await office.supervisor_answers(desk.terminal.pasted[0], "confirmation_request", **asks)
        await office.shown.get()
        since, before = channels.connected_since("slack"), await office.messages()
        desk.now += timedelta(minutes=1)
        await office.slack_reports({
            "type": "reaction_added", "user": user, "reaction": "eyes", "event_ts": ts(desk.now),
            "item": {"type": "message", "channel": "D1", "ts": sent}}, "reaction", bots=())
        assert channels.connected_since("slack") == since
        if user == "U1":
            await office.idle.get()
        added = [("in", "text", "failed"), ("out", "notice", "sent")] if user == "U1" else []
        assert await office.messages() == before + added
        await office.delivers("yes")
    confirmed = CONFIRMED.format(reference)
    assert (notes(desk)[-1] == confirmed) == (user == "UBOT")
    assert user == "UBOT" or notes(desk)[-1].startswith(NOT_CONFIRMED.split("{")[0])
