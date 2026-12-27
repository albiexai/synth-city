"""Whose chats the factory reads and writes in Slack, also after a restart (v4.7, #3373). Every id is invented."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import ConversationLink, ConversationPart
from app.services.conversation import channels, outbound, sender
from app.services.conversation.slack.adapter import SlackChannel
from tests.conversation.conftest import NOW
from tests.conversation.slack.conftest import APP_TOKEN, BOT_TOKEN, Chats, served_links, ts

pytestmark = pytest.mark.asyncio
OURS = {"team_id": "T1", "user_id": "UBOT", "is_bot": True}
WORDS = "synthetic words for the owner"
SENT, UNCLEAR, WAITS = ("sent", None), ("failed", "send_unclear"), ("sending", None)


def event(*entries, app="A1", team="T1") -> str:
    """Something that nobody has to store, in a chat without a link."""
    fields = {"type": "message", "channel": "D9", "channel_type": "im", "user": "U9", "text": "hello", "ts": ts(NOW)}
    return json.dumps({"type": "events_api", "envelope_id": fields["ts"], "payload": {
        "team_id": team, "api_app_id": app, "event": fields, "authorizations": list(entries)}})


class Factory:
    """A controller's sender and its Slack, on one database. A restart makes both again."""

    def __init__(self, sessions, slack, monkeypatch):
        self.sessions, self.slack, self.now = sessions, slack, NOW
        self.chats = Chats(slack, lambda: self.now)
        self.waits, self.go, self.idle = asyncio.Queue(), asyncio.Queue(), served_links(monkeypatch)

        async def pause(woken, time):
            self.waits.put_nowait(time.total_seconds())
            self.now += await self.go.get()

        monkeypatch.setattr(sender, "_pause", pause)
        monkeypatch.setattr(channels, "_connected_since", {})
        monkeypatch.setattr(channels, "_status", {})

    @asynccontextmanager
    async def controller(self):
        """Adapters, ``recover``, then the socket, as the application starts them."""
        async def no_second_try(_):
            await asyncio.Event().wait()

        self.channel = SlackChannel(
            self.slack.client(), clock=lambda: self.now, connect=self.slack.connect, sleep=no_second_try)
        self.sender = sender.ConversationSender(self.sessions, {"slack": self.channel}, clock=lambda: self.now)
        async with asyncio.timeout(20):
            await self.sender.recover()
            async with self.channel.running(self.sessions):
                task = asyncio.create_task(self.sender.run())
                try:
                    yield self
                finally:
                    task.cancel()
                    await asyncio.wait({task})

    async def write(self, link_id=1, body=WORDS) -> int:
        async with self.sessions.begin() as db:
            link = await db.get_one(ConversationLink, link_id)
            return (await outbound.enqueue(db, link, kind="unprompted", body=body, now=self.now)).id

    async def part(self, message_id) -> tuple:
        async with self.sessions() as db:
            part = await db.scalar(select(ConversationPart).where(ConversationPart.message_id == message_id))
            return part.state, part.failure_code

    async def hello(self, *frames):
        """The connection, after Slack got an acknowledgement for each frame."""
        connection = await self.slack.opened.get()
        for frame in frames:
            await connection.send(frame)
            await connection.acks.get()
        return connection

    async def look_again(self, after=timedelta(seconds=5)):
        """Let the sender go on, and wait until it pauses the next time."""
        self.go.put_nowait(after)
        return await self.waits.get()

    async def finish(self, after=timedelta(seconds=5)) -> int:
        """Let the sender go on until it has nothing left. The number of the link."""
        self.go.put_nowait(after)
        return await self.idle.get()

    async def cut_off(self) -> int:
        """Slack accepts a message, and the controller stops before the answer."""
        message = await self.write()
        self.chats.lose_answers = True
        async with self.controller():
            await self.waits.get()
            await self.hello(event(OURS))
            self.go.put_nowait(timedelta(seconds=5))
            await self.chats.posted.get()
        self.chats.lose_answers = False
        self.slack.calls.clear()
        assert await self.part(message) == WAITS and len(self.chats.posts) == 1
        return message


@pytest_asyncio.fixture
async def factory(sessions, slack, monkeypatch):
    return Factory(sessions, slack, monkeypatch)


async def test_posts_only_to_the_chat_of_the_link(factory, caplog):
    """Nothing before an event proves the tokens. No conversation is opened, and the time is the one of Slack."""
    caplog.set_level(logging.DEBUG)
    message = await factory.write(2)
    async with factory.controller():
        connection = await factory.hello(event())  # it proves nothing
        assert await factory.waits.get() == 5.0 and factory.chats.calls == []
        assert channels.status("slack").last_error_code == "app_not_confirmed"
        await connection.send(event(OURS))
        await connection.acks.get()
        assert await factory.finish() == 2
        assert channels.is_set_up("slack") and channels.connected_since("slack") == NOW
    assert not channels.is_set_up("slack") and channels.status("slack").state == "off"
    [post] = factory.chats.posts
    assert (post["channel"], post["text"], factory.chats.calls) == ("D2", WORDS, [("chat.postMessage", "D2")])
    assert {method for method, *_ in factory.slack.calls} == {"auth.test", "apps.connections.open", "chat.postMessage"}
    async with factory.sessions() as db:
        part = await db.scalar(select(ConversationPart).where(ConversationPart.message_id == message))
        assert (part.state, part.external_message_id, ts(part.sent_at)) == ("sent", post["ts"], post["ts"])
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    assert not any(value in logged for value in (WORDS, BOT_TOKEN, APP_TOKEN, "D2", "D9", "hello", "invented-ticket"))


@pytest.mark.parametrize(("found", "end"), [("yes", SENT), ("no", UNCLEAR), ("error", UNCLEAR)])
async def test_restart_looks_up_only_after_the_proof(factory, found, end):
    """No call in ``recover``, after ``hello``, or after an event without a proof. It is never sent again."""
    message = await factory.cut_off()
    if found == "no":
        factory.chats.posts[0]["bot_id"] = "B2"  # a copy by another bot
    elif found == "error":
        factory.slack.answers["conversations.history"] = {"ok": False, "error": "missing_scope"}
    async with factory.controller():
        assert await factory.waits.get() == 5.0
        connection = await factory.hello(event())
        assert await factory.look_again() == 5.0
        assert factory.chats.calls == [] and await factory.part(message) == WAITS
        await connection.send(event(OURS))
        await connection.acks.get()
        await factory.finish()
    assert await factory.part(message) == end
    assert factory.chats.calls == [("conversations.history", "D1")] and len(factory.chats.posts) == 1


@pytest.mark.parametrize("connects", [True, False], ids=["no proof", "no hello"])
async def test_restart_without_a_proof_ends_after_30_minutes(factory, connects):
    message = await factory.cut_off()
    if not connects:
        factory.slack.answers["apps.connections.open"] = {"ok": False, "error": "internal_error"}
    async with factory.controller():
        await factory.waits.get()
        if connects:
            await factory.hello()
        assert await factory.look_again(timedelta(minutes=29)) == 5.0 and await factory.part(message) == WAITS
        await factory.finish(timedelta(minutes=1))
    assert await factory.part(message) == UNCLEAR
    assert factory.chats.calls == [] and len(factory.chats.posts) == 1


@pytest.mark.parametrize("another", ["app", "workspace"])
async def test_no_call_for_a_link_of_another_account(factory, another):
    """The tokens were replaced while the controller was off. The link stays with the old account."""
    message, after = await factory.cut_off(), await factory.write()
    if another == "app":
        factory.slack.app_id = "A2"
    else:
        factory.slack.answers["auth.test"]["team_id"] = "T2"
    async with factory.controller():
        await factory.hello(event(OURS, app="A2") if another == "app" else event({**OURS, "team_id": "T2"}, team="T2"))
        await factory.finish()
        assert factory.channel.socket.status.last_error_code is None  # the new pair is proved
    assert await factory.part(message) == UNCLEAR and await factory.part(after) == ("failed", "link_of_another_app")
    assert factory.chats.calls == [] and len(factory.chats.posts) == 1


async def test_tokens_of_two_apps_send_nothing(factory):
    """The workspace and the app of `hello` match the link, but the bot is one of another app."""
    message, after = await factory.cut_off(), await factory.write()
    factory.slack.answers["auth.test"] |= {"user_id": "UBOT", "bot_id": "B2"}
    async with factory.controller():
        await factory.waits.get()
        connection = await factory.hello()
        await connection.send(event({**OURS, "user_id": "UBOT2"}))
        await connection.wait_closed()
        assert (channels.status("slack").state, channels.status("slack").last_error_code) == (
            "refused", "tokens_of_two_apps")
        await factory.finish()
        assert not channels.is_set_up("slack")  # nobody can make a link code any more
    assert await factory.part(message) == UNCLEAR and await factory.part(after) == ("failed", "tokens_of_two_apps")
    assert factory.chats.calls == [] and len(factory.chats.posts) == 1
