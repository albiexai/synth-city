"""A Slack on this machine: the Web API over HTTP. Every token and id is invented."""
import asyncio
import json
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import pytest_asyncio

from app.services.conversation.slack.client import SlackClient

BOT_TOKEN, APP_TOKEN = "xoxb-invented-bot", "xapp-invented-app"
ADDRESS = "wss://wss-primary.slack.com/link/?ticket=invented-ticket"


class FakeSlack:
    def __init__(self):
        self.answers = {
            "auth.test": {"ok": True, "team_id": "T1", "user_id": "UBOT", "bot_id": "B1"},
            "apps.connections.open": {"ok": True, "url": ADDRESS},
        }  # a body, or (status, headers, body), or a list of them in order, or None: never an answer
        self.calls: list[tuple[str, str, dict]] = []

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

    @asynccontextmanager
    async def running(self):
        async with await asyncio.start_server(self._api, "127.0.0.1", 0) as api:
            self.api_url = f"http://127.0.0.1:{api.sockets[0].getsockname()[1]}/api"
            yield self

    def client(self) -> SlackClient:
        return SlackClient(BOT_TOKEN, APP_TOKEN, api_url=self.api_url)


@pytest_asyncio.fixture
async def slack():
    async with FakeSlack().running() as fake:
        yield fake
