"""Whose chats the factory reads and writes in Slack, also after a restart (v4.7, #3373). Every id is invented."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import ConversationLink, ConversationPart
from app.services.conversation import channels, outbound, sender
from app.services.conversation.channels import NotShown, Refused, Retry
from app.services.conversation.slack.adapter import SlackChannel
from tests.conversation.conftest import NOW
from tests.conversation.slack.conftest import APP_TOKEN, BOT_TOKEN, Chats, served_links, ts
from tests.conversation.slack.test_files import Host, info
from tests.conversation.test_images import PNG

pytestmark = pytest.mark.asyncio
OURS = {"team_id": "T1", "user_id": "UBOT", "is_bot": True}
WORDS = "synthetic words for the owner"
READ, POST = ("conversations.history", "D1"), ("chat.postMessage", "D1")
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
        """Adapters, ``recover``, then the socket, as the application starts them. ``hello`` lets it connect."""
        self.online = asyncio.Event()

        async def connect(address):
            await self.online.wait()
            return await self.slack.connect(address)

        self.channel = SlackChannel(
            self.slack.client(), clock=lambda: self.now, connect=connect, sleep=lambda _: asyncio.sleep(0))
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
        self.online.set()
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
        assert self.chats.calls == [POST]  # after the proof by an event, no other one is made
        self.slack.calls.clear()
        assert await self.part(message) == WAITS and len(self.chats.posts) == 1
        return message


@pytest_asyncio.fixture
async def factory(sessions, slack, monkeypatch):
    return Factory(sessions, slack, monkeypatch)


async def test_posts_only_to_the_chat_of_the_link(factory, caplog):
    """The Supervisor can write first: one read proves that the bot is in that chat. What it read goes nowhere.

    No conversation is opened, and the time is the one of Slack.
    """
    caplog.set_level(logging.DEBUG)
    factory.chats.posts.append({"channel": "D2", "text": "older words", "ts": ts(NOW)})
    message = await factory.write(2)
    async with factory.controller():
        assert await factory.waits.get() == 5.0 and factory.chats.calls == []
        await factory.hello(event())  # it proves nothing
        assert await factory.finish() == 2
        assert channels.status("slack").last_error_code == "app_not_confirmed"
        assert channels.is_set_up("slack") and channels.connected_since("slack") == NOW
    assert not channels.is_set_up("slack") and channels.status("slack").state == "off"
    [_, post] = factory.chats.posts
    assert (post["channel"], post["text"]) == ("D2", WORDS)
    assert [method for method, *_ in factory.slack.calls] == [
        "auth.test", "apps.connections.open", "conversations.history", "chat.postMessage"]
    assert factory.slack.calls[2][2] == {"channel": "D2", "limit": "1"}
    async with factory.sessions() as db:
        part = await db.scalar(select(ConversationPart).where(ConversationPart.message_id == message))
        assert (part.state, part.external_message_id, ts(part.sent_at)) == ("sent", post["ts"], post["ts"])
    logged = "\n".join(caplog.handler.format(record) + repr(record.args) for record in caplog.records)
    secret = (WORDS, "older words", BOT_TOKEN, APP_TOKEN, "D2", "D9", "hello", "invented-ticket")
    assert not any(value in logged for value in secret)


async def test_eyes_never_ask_for_the_proof(factory):
    """A limit or a refusal of that question would hold back the next answer."""
    async with factory.sessions() as db:
        own = await db.get_one(ConversationLink, 1)
        other = ConversationLink(channel="slack", account_key="T1:A2", chat_key="D1")
    async with factory.controller():
        assert await factory.channel.show_seen(own, "1.000001", on=True) == NotShown("account_not_proved", True)
        await factory.hello(event())  # it proves nothing
        assert await factory.channel.show_seen(own, "1.000001", on=True) == NotShown("account_not_proved", True)
        assert await factory.channel.show_seen(other, "1.000001", on=True) == NotShown("account_not_proved", False)
        assert factory.chats.calls == []


@pytest.mark.parametrize(("proof", "found", "end"), [
    ("read", "yes", SENT), ("read", "no", UNCLEAR), ("read", "error", UNCLEAR), ("event", "yes", SENT)])
async def test_restart_looks_up_only_after_a_proof(factory, proof, found, end):
    """No call in ``recover`` or before ``hello``. It is never sent again."""
    message = await factory.cut_off()
    if found == "no":
        factory.chats.posts[0]["bot_id"] = "B2"  # a copy by another bot
    elif found == "error":
        factory.slack.answers["conversations.history"] = [{"ok": True}, {"ok": False, "error": "missing_scope"}]
    async with factory.controller():
        assert await factory.waits.get() == 5.0
        assert factory.chats.calls == [] and await factory.part(message) == WAITS
        await factory.hello(event(OURS) if proof == "event" else event())
        await factory.finish()
    assert await factory.part(message) == end and len(factory.chats.posts) == 1
    assert factory.chats.calls == ([READ] if proof == "event" else [READ, READ])


@pytest.mark.parametrize(("answer", "reads"), [
    ("another bot", [1, 1, 1]), ({"ok": False, "error": "internal_error"}, [1, 2, 3]),
    ((429, "Retry-After: 60\r\n", {}), [1, 1, 2]), ("no hello", [0, 0, 0]),
], ids=["another bot", "failed", "rate limit", "no hello"])
async def test_without_a_proof_nothing_is_posted_or_looked_up(factory, answer, reads):
    """The bot of another app cannot read the chat. After 30 minutes nobody tries any more."""
    message, after = await factory.cut_off(), await factory.write()
    if answer == "another bot":
        factory.slack.answers["auth.test"]["bot_id"] = "B2"
    elif answer != "no hello":
        factory.slack.answers["conversations.history"] = answer
    async with factory.controller():
        await factory.waits.get()
        if answer != "no hello":
            await factory.hello(event())
        for seconds, number in zip((5, 5, 60), reads):
            assert await factory.look_again(timedelta(seconds=seconds)) == 5.0
            assert factory.chats.calls == [READ] * number and await factory.part(message) == WAITS
        await factory.finish(timedelta(minutes=30))
    assert await factory.part(message) == UNCLEAR and await factory.part(after) == ("failed", "stale")
    assert set(factory.chats.calls) <= {READ} and len(factory.chats.posts) == 1
    assert all(form["limit"] == "1" for method, _, form in factory.slack.calls if method == READ[0])


@pytest.mark.parametrize(("answer", "waits", "end"), [
    ({"ok": False, "error": "channel_not_found"}, [30, 120, 420], ("failed", "attempts_used_up")),
    ([(429, "Retry-After: 60\r\n", {}), {"ok": True}], [60], SENT),
], ids=["refused", "rate limit"])
async def test_unsent_message_keeps_its_attempts(factory, answer, waits, end):
    message = await factory.write()
    factory.slack.answers["conversations.history"] = answer
    async with factory.controller():
        assert await factory.waits.get() == 5.0
        await factory.hello(event())
        before = 5
        for seconds in waits:
            assert await factory.look_again(timedelta(seconds=before)) == seconds
            before = seconds
        await factory.finish(timedelta(seconds=before))
    assert await factory.part(message) == end
    assert factory.chats.calls == ([READ, READ, POST] if end == SENT else [READ])


async def test_another_app_ends_the_proof(factory):
    """Also when the first app comes back. A change during the read makes its answer worthless."""
    ends = [await factory.write()]
    async with factory.controller():
        await factory.waits.get()
        connection = await factory.hello(event())
        await factory.finish()
        for app in ("A2", "A1"):
            factory.slack.app_id = app
            await connection.send(json.dumps({"type": "disconnect"}))
            connection = await factory.hello(event(app=app))
            ends.append(await factory.write())
            factory.sender.wake(1)
            await factory.idle.get()
        assert factory.chats.calls == [READ, POST] * 2
        socket, read = factory.channel.socket, factory.slack.answers["conversations.history"]
        identity, _ = socket.account
        socket._account = (identity, "A1")  # another object, so without a proof

        def change(form):
            socket._account = (identity, "A2")
            return read(form)

        factory.slack.answers["conversations.history"] = change
        ends.append(await factory.write())
        factory.sender.wake(1)
        await factory.idle.get()
    assert [await factory.part(message) for message in ends] == [SENT, ("failed", "link_of_another_app")] * 2
    assert factory.chats.calls == [READ, POST] * 2 + [READ]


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


class Loading:
    """The adapter with a host for the files, and what it gave to ``write``."""

    def __init__(self, factory, *pieces, **host):
        self.factory, self.host, self.written, self.kind = factory, Host(*pieces, **host), b"", None
        client = factory.slack.client
        factory.slack.client = lambda: client(httpx.MockTransport(self.host))

    async def write(self, pieces, kind):
        self.kind, self.written = kind, b"".join([piece async for piece in pieces])

    async def load(self, link_id=1):
        async with self.factory.sessions() as db:
            self.link = await db.get_one(ConversationLink, link_id)
        return await self.factory.channel.load(self.link, "F1", self.write)

    @property
    def asked(self) -> list[str]:
        return [method for method, *_ in self.factory.slack.calls if method in ("conversations.history", "files.info")]


@pytest.mark.parametrize("proof", ["event", "read"])
async def test_an_image_is_loaded_after_the_proof(factory, proof):
    """Before the connection nobody is asked. The proof is an event, or one read of the chat of the link."""
    loading = Loading(factory, PNG)
    factory.slack.answers["files.info"] = info()
    async with factory.controller():
        assert await loading.load() == Retry(None) and not factory.channel.is_proved(loading.link)
        assert loading.asked == [] and loading.host.requests == []
        await factory.hello(event(OURS) if proof == "event" else event())
        assert factory.channel.is_proved(loading.link) == (proof == "event")
        assert await loading.load() is None and (loading.written, loading.kind) == (PNG, "image")
        assert factory.channel.is_proved(loading.link) and len(loading.host.requests) == 1
        assert loading.asked == ["conversations.history", "files.info"][proof == "event":]
        socket = factory.channel.socket
        identity, _ = socket.account
        for app in ("A2", "A1"):  # another app, and then the first one again, without a proof
            socket._account = (identity, app)
            assert not factory.channel.is_proved(loading.link)


@pytest.mark.parametrize("why", ["another app", "another bot", "tokens refused"])
async def test_an_account_without_a_proof_is_not_asked_for_a_file(factory, why):
    """It does not end the image either: with the right tokens it can still be loaded."""
    loading = Loading(factory, PNG)
    if why == "another app":
        factory.slack.app_id = "A2"
    elif why == "another bot":
        factory.slack.answers["auth.test"]["bot_id"] = "B2"
    async with factory.controller():
        if why == "tokens refused":
            await factory.hello(event(OURS))
            factory.channel.socket._report("refused", "invalid_auth")
        else:
            await factory.hello(event(OURS, app="A2") if why == "another app" else event())
        assert await loading.load() == Retry(None) and not factory.channel.is_proved(loading.link)
    assert "files.info" not in loading.asked and loading.host.requests == [] and loading.written == b""


@pytest.mark.parametrize(("answer", "status", "end"), [
    ((429, "Retry-After: 60\r\n", {}), 200, Retry(60)), ({"ok": False, "error": "internal_error"}, 200, Retry(None)),
    ({"ok": False, "error": "missing_scope"}, 200, Refused("missing_scope")),
    (info(user="U9"), 200, Refused("file_of_another_user")), (info(mode="external"), 200, Refused("file_not_at_slack")),
    (info(mimetype="text/html"), 200, Refused("file_wrong_type")),
    *[({"ok": False, "error": code}, 200, Retry(None)) for code in ("token_revoked", "token_expired", "not_authed")],
    (info(), 503, Retry(None)), (info(), 302, Refused("file_refused")), (info(size=len(PNG) + 1), 200, Retry(None)),
], ids=["rate limit", "no clear answer", "permission", "another user", "another place", "another type", "token revoked",
        "token expired", "no token", "host fails", "sign-in page", "not complete"])
async def test_what_slack_answers_ends_the_try_or_the_image(factory, answer, status, end):
    loading = Loading(factory, PNG, status=status)
    factory.slack.answers["files.info"] = answer
    async with factory.controller():
        await factory.hello(event(OURS))
        assert await loading.load() == end
        assert factory.channel.is_proved(loading.link)
