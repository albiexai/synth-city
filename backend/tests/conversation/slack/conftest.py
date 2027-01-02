"""A Slack on this machine: the Web API over HTTP, and the socket. Every token and id is invented."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

import httpx
import pytest_asyncio
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from app.services.conversation import seen_sign, sender
from app.services.conversation.slack import socket as slack_socket
from app.services.conversation.slack.client import SlackClient

BOT_TOKEN, APP_TOKEN = "xoxb-invented-bot", "xapp-invented-app"
ADDRESS = "wss://wss-primary.slack.com/link/?ticket=invented-ticket"


class FakeSlack:
    def __init__(self):
        self.app_id = "A1"
        self.answers = {
            "auth.test": {"ok": True, "team_id": "T1", "user_id": "UBOT", "bot_id": "B1"},
            "apps.connections.open": {"ok": True, "url": ADDRESS},
        }  # a body, or (status, headers, body), or a list of them in order, or None: never an
        # answer. A function makes one of these from the form.
        self.calls: list[tuple[str, str, dict]] = []
        self.opened: asyncio.Queue = asyncio.Queue()
        self.open_before: list[int] = []  # at each new connection, the number of older ones still open
        self._connections: list = []

    async def _api(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            headers = dict(line.lower().split(": ", 1) for line in head.split("\r\n")[1:] if line)
            form = dict(parse_qsl((await reader.readexactly(int(headers["content-length"]))).decode()))
            method = head.split(" ")[1].removeprefix("/api/")
            self.calls.append((method, headers["authorization"], form))
            answer = self.answers[method]
            answer = answer.pop(0) if isinstance(answer, list) else answer
            answer = answer(form) if callable(answer) else answer
            if answer is None:
                await reader.read()  # until the client gives up
                return
            status, extra, body = answer if isinstance(answer, tuple) else (200, "", answer)
            data = json.dumps(body).encode()
            writer.write(f"HTTP/1.1 {status} X\r\n{extra}Connection: close\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # The connection ended first: the client gave up, or the fake ends.
        finally:
            writer.close()

    async def _socket(self, connection):
        self.open_before.append(sum(other.state is State.OPEN for other in self._connections))
        self._connections.append(connection)
        connection.acks = asyncio.Queue()
        try:
            await connection.send(json.dumps({"type": "hello", "connection_info": {"app_id": self.app_id}}))
            self.opened.put_nowait(connection)
            async for frame in connection:
                connection.acks.put_nowait(json.loads(frame)["envelope_id"])
        except ConnectionClosedError:
            pass  # The connection ended without a close frame, as when the fake ends.

    @asynccontextmanager
    async def running(self):
        requests: list[asyncio.StreamWriter] = []

        def accept(reader, writer):  # Runs when the connection is made, so that none is missed at the end.
            requests.append(writer)
            return self._api(reader, writer)

        async with await asyncio.start_server(accept, "127.0.0.1", 0) as api, serve(self._socket, "127.0.0.1", 0) as socket:
            self.api_url = f"http://127.0.0.1:{api.sockets[0].getsockname()[1]}/api"
            self.socket_url = f"ws://127.0.0.1:{socket.sockets[0].getsockname()[1]}/link"
            try:
                yield self
            finally:
                # Since Python 3.12 a server that closes waits for all its connections, also for a silent one.
                api.close()
                socket.server.close()
                await asyncio.sleep(0)  # A connection that was just accepted is registered now.
                for connection in [*requests, *socket.handlers]:
                    connection.transport.abort()

    def client(self, file_transport: httpx.AsyncBaseTransport | None = None) -> SlackClient:
        return SlackClient(BOT_TOKEN, APP_TOKEN, api_url=self.api_url, file_transport=file_transport)

    async def connect(self, _):
        return await slack_socket.connect(self.socket_url)


def ts(at: datetime) -> str:
    return f"{(at - datetime(1970, 1, 1)) // timedelta(seconds=1)}.{at.microsecond:06}"


def served_links(monkeypatch) -> asyncio.Queue:
    """It gets the number of each link for which the sender has nothing left."""
    served, serve = asyncio.Queue(), sender.ConversationSender._serve

    async def serve_and_tell(this, link_id):
        await serve(this, link_id)
        served.put_nowait(link_id)

    monkeypatch.setattr(sender.ConversationSender, "_serve", serve_and_tell)
    return served


def shown_signs(monkeypatch) -> asyncio.Queue:
    """It gets the number of each message whose sign needs nothing more."""
    shown, serve = asyncio.Queue(), seen_sign.SeenSigns._serve

    async def serve_and_tell(this, message_id):
        await serve(this, message_id)
        shown.put_nowait(message_id)

    monkeypatch.setattr(seen_sign.SeenSigns, "_serve", serve_and_tell)
    return shown


class Chats:
    """The direct messages of the workspace. Slack lets a bot only into its own ones."""

    def __init__(self, slack: FakeSlack, now, **bots: str):
        self.slack, self.now, self.bots, self.posts = slack, now, {"D1": "B1", "D2": "B1", **bots}, []
        self.lose_answers, self.posted = False, asyncio.Queue()
        self.updated: asyncio.Queue = asyncio.Queue()  # each message that got new blocks
        self.eyes: set[tuple[str, str]] = set()  # the chats and messages that have them now
        self.page = None  # fewer messages in a page of the history than a caller asks for
        slack.answers |= {"chat.postMessage": self._post, "chat.update": self._update,
                          "conversations.history": self._history,
                          "conversations.replies": self._replies, "reactions.add": self.add,
                          "reactions.remove": self.remove}

    def write(self, channel: str, at: datetime, user: str = "U1", **extra) -> str:
        """A message in the chat that did not come as an event."""
        self.posts.append({"channel": channel, "user": user, "text": "synthetic private words", "ts": ts(at), **extra})
        return ts(at)

    def _is_in(self, form):
        return self.bots.get(form["channel"]) == self.slack.answers["auth.test"]["bot_id"]

    def _post(self, form):
        if not self._is_in(form):
            return {"ok": False, "error": "channel_not_found"}
        blocks = {"blocks": json.loads(form["blocks"])} if "blocks" in form else {}
        self.posts.append({"channel": form["channel"], "text": form["text"], "metadata": json.loads(form["metadata"]),
                           **blocks,
                           "bot_id": self.bots[form["channel"]],
                           "ts": ts(self.now() + timedelta(microseconds=len(self.posts) + 1))})
        self.posted.put_nowait(form["channel"])
        return None if self.lose_answers else {"ok": True, "ts": self.posts[-1]["ts"]}

    def _update(self, form):
        [post] = [post for post in self.posts if post["channel"] == form["channel"] and post["ts"] == form["ts"]]
        post |= {"text": form["text"], "blocks": json.loads(form["blocks"])}
        self.updated.put_nowait(post)
        return {"ok": True}

    def add(self, form):
        return self._react(form, "already_reacted", self.eyes.add, (form["channel"], form["timestamp"]) in self.eyes)

    def remove(self, form):
        return self._react(form, "no_reaction", self.eyes.discard,
                           (form["channel"], form["timestamp"]) not in self.eyes)

    def _react(self, form, done, change, is_done):
        assert form["name"] == "eyes"
        if not self._is_in(form):
            return {"ok": False, "error": "channel_not_found"}
        change((form["channel"], form["timestamp"]))
        return {"ok": False, "error": done} if is_done else {"ok": True}

    def _page(self, form, keep):
        """The newest first, as Slack. The times are compared as text: all have the same length."""
        if not self._is_in(form):
            return {"ok": False, "error": "channel_not_found"}
        found = sorted((post for post in self.posts if post["channel"] == form["channel"] and keep(post)
                        and form.get("oldest", "") <= post["ts"] <= form.get("latest", "9")),
                       key=lambda post: post["ts"], reverse=True)
        start = int(form.get("cursor") or 0)
        end = start + min(int(form.get("limit", 100)), self.page or 100)
        return {"ok": True, "messages": found[start:end],
                "response_metadata": {"next_cursor": str(end) if end < len(found) else ""}}

    def _history(self, form):
        return self._page(form, lambda post: post.get("thread_ts") in (None, post["ts"]))

    def _replies(self, form):
        return self._page(form, lambda post: form["ts"] in (post["ts"], post.get("thread_ts")))

    @property
    def signs(self) -> list[tuple[str, str]]:
        """Each call for a sign, and the message."""
        return [(method.removeprefix("reactions."), form["timestamp"]) for method, _, form in self.slack.calls
                if method.startswith("reactions.")]

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [(method, form["channel"]) for method, _, form in self.slack.calls if "channel" in form]


@pytest_asyncio.fixture
async def slack():
    async with FakeSlack().running() as fake:
        yield fake
