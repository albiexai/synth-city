"""From the owner's direct message in Slack to the Supervisor's terminal, and back (v4.7, #3373).

Everything of the factory is real. Slack and the terminal are fakes. Every id is invented.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.database import ConversationLink, ConversationMessage, SupervisorSession
from app.services.conversation import claims, links, replies, sender, signals, worker
from app.services.conversation.slack.adapter import SlackChannel
from tests.conversation.conftest import ACTOR
from tests.conversation.slack.conftest import Chats, served_links, ts
from tests.conversation.test_confirmation_delivery import CALLER, CONFIRMED, chat as chat, notes, texts
from tests.conversation.test_worker import WORDS, desk as desk, layout as layout

pytestmark = pytest.mark.asyncio
ANSWER = "synthetic answer of the Supervisor"


class Office:
    """The owner's Slack, the controller and the Supervisor's terminal."""

    def __init__(self, desk, slack, monkeypatch):  # noqa: F811
        self.desk, self.slack, self.idle = desk, slack, served_links(monkeypatch)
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

    async def owner_writes(self, text, *, chat="D1", user="U1", app="A1", at=None) -> str:  # noqa: F811
        """One minute later. Returns when the factory has stored it. ``at`` repeats an earlier event."""
        self.desk.now += timedelta(minutes=1)
        sent = at or ts(self.desk.now)
        await self.connection.send(json.dumps({"type": "events_api", "envelope_id": sent, "payload": {
            "team_id": "T1", "api_app_id": app,
            "authorizations": [{"team_id": "T1", "user_id": "UBOT", "is_bot": True}],
            "event": {"type": "message", "channel": chat, "channel_type": "im", "user": user, "text": text,
                      "ts": sent}}}))
        assert await self.connection.acks.get() == sent
        return sent

    async def supervisor_answers(self, reference, kind="final", **asks) -> str:
        """One minute later. Returns when Slack has it and its end is stored."""
        self.desk.now += timedelta(minutes=1)
        reply = replies.Reply(kind, f"synthetic-key-{kind}", ANSWER, reference=reference, **asks)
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
        await office.owner_writes(WORDS)
        await desk.finish()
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
