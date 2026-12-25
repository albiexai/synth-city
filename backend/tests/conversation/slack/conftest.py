"""A Slack on this machine: the Web API over HTTP, and the socket. Every token and id is invented."""
import asyncio
import json
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import pytest_asyncio
from websockets.asyncio.server import serve
from websockets.protocol import State

from app.services.conversation.slack.client import SlackClient

BOT_TOKEN, APP_TOKEN = "xoxb-invented-bot", "xapp-invented-app"
ADDRESS = "wss://wss-primary.slack.com/link/?ticket=invented-ticket"


class FakeSlack:
    def __init__(self):
        self.app_id = "A1"
        self.answers = {
            "auth.test": {"ok": True, "team_id": "T1", "user_id": "UBOT", "bot_id": "B1"},
            "apps.connections.open": {"ok": True, "url": ADDRESS},
        }  # a body, or (status, headers, body), or a list of them in order, or None: never an answer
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
            if answer is None:
                await reader.read()  # until the client gives up
                return
            status, extra, body = answer if isinstance(answer, tuple) else (200, "", answer)
            data = json.dumps(body).encode()
            writer.write(f"HTTP/1.1 {status} X\r\n{extra}Connection: close\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
            await writer.drain()
        finally:
            writer.close()

    async def _socket(self, connection):
        self.open_before.append(sum(other.state is State.OPEN for other in self._connections))
        self._connections.append(connection)
        connection.acks = asyncio.Queue()
        await connection.send(json.dumps({"type": "hello", "connection_info": {"app_id": self.app_id}}))
        self.opened.put_nowait(connection)
        async for frame in connection:
            connection.acks.put_nowait(json.loads(frame)["envelope_id"])

    @asynccontextmanager
    async def running(self):
        async with await asyncio.start_server(self._api, "127.0.0.1", 0) as api, serve(self._socket, "127.0.0.1", 0) as socket:
            self.api_url = f"http://127.0.0.1:{api.sockets[0].getsockname()[1]}/api"
            self.socket_url = f"ws://127.0.0.1:{socket.sockets[0].getsockname()[1]}/link"
            yield self

    def client(self) -> SlackClient:
        return SlackClient(BOT_TOKEN, APP_TOKEN, api_url=self.api_url)


@pytest_asyncio.fixture
async def slack():
    async with FakeSlack().running() as fake:
        yield fake
