"""The Socket Mode connection: when it acknowledges, when it starts again, and whose events it takes."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import count

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers

from app.services.conversation import channels
from app.services.conversation.slack import socket as slack_socket
from tests.conversation.slack.conftest import ADDRESS, APP_TOKEN, BOT_TOKEN

pytestmark = pytest.mark.asyncio
OURS = {"team_id": "T1", "user_id": "UBOT", "is_bot": True}
SECRET = "words of the owner"
GROWING = (1, 2, 5, 10, 30, 60, 60)


def event(number: int, *entries, **payload) -> str:
    return json.dumps({"type": "events_api", "envelope_id": f"e{number}", "payload": {
        "team_id": "T1", "api_app_id": "A1", "event_id": number, "event": {"text": SECRET},
        "authorizations": list(entries), **payload}})


class Running:
    """A socket that runs against the fake. Its waits return at once, and its connections are old enough to end."""

    def __init__(self, slack, *, age=100):
        self.slack, self.handled, self.waits, self.fail, self.connected_to = slack, [], [], 0, []
        self.at_failure = []  # connected_since when each failure begins
        self.seven_waits, minutes = asyncio.Event(), count()
        self.socket = slack_socket.SlackSocket(
            slack.client(), connect=self._connect, sleep=self._sleep, clock=count(step=age).__next__,
            now=lambda: datetime(2026, 12, 25) + timedelta(minutes=next(minutes)))

    async def _connect(self, address):
        self.connected_to.append(address)
        return await slack_socket.connect(self.slack.socket_url)

    async def _sleep(self, seconds):
        self.waits.append(seconds)
        if len(self.waits) == 7:
            self.seven_waits.set()
            await asyncio.Event().wait()

    async def handle(self, payload, sent_again):
        if self.fail:
            self.fail -= 1
            self.at_failure.append(self.socket.connected_since)
            raise OSError(SECRET)
        self.handled.append(payload["event_id"])

    async def next(self):
        return await asyncio.wait_for(self.slack.opened.get(), 5)

    async def send(self, server, *frames) -> str:
        """The first acknowledgement after these frames."""
        for frame in frames:
            await server.send(frame)
        return await asyncio.wait_for(server.acks.get(), 5)

    @property
    def shown(self):
        return self.socket.status.state, self.socket.status.last_error_code


@asynccontextmanager
async def run(slack, handle=None, **options):
    running = Running(slack, **options)
    running.task = asyncio.create_task(running.socket.run(handle or running.handle))
    try:
        yield running
    finally:
        running.task.cancel()
        await asyncio.gather(running.task, return_exceptions=True)


DISCONNECT = json.dumps({"type": "disconnect", "reason": "refresh_requested"})


async def test_ack_after_commit(slack):
    entered, commit = asyncio.Event(), asyncio.Event()

    async def handle(payload, sent_again):
        entered.set()
        await commit.wait()

    async with run(slack, handle) as running:
        server = await running.next()
        await server.send(event(1, OURS))
        await asyncio.wait_for(entered.wait(), 5)
        await (await server.ping())  # an earlier acknowledgement would arrive before this answer
        await asyncio.sleep(0)
        assert server.acks.empty()
        commit.set()
        assert await asyncio.wait_for(server.acks.get(), 5) == "e1"
        assert running.connected_to == [ADDRESS]
    assert channels.status("slack").state == "off"


async def test_no_ack_when_the_store_fails(slack):
    async with run(slack) as running:
        server = await running.next()
        await running.send(server, event(0, OURS))
        since, running.fail = running.socket.connected_since, 4
        # Slack sends the event and three repeats. The first acknowledgement is for the next event.
        assert await running.send(server, *[event(1, OURS)] * 4, event(2, OURS)) == "e2"
        lost_at = running.socket.connected_since
        seen = [*running.at_failure, lost_at]
        assert seen[0] == since and len(seen) == 5 and seen == sorted(set(seen))  # each failure is a new gap
        assert await running.send(server, event(1, OURS)) == "e1"
        assert running.handled == [0, 2, 1] and running.shown == ("connected", None)
        assert running.socket.connected_since == lost_at


async def test_reconnects_on_disconnect(slack):
    async with run(slack) as running:
        for number in range(3):
            old = await running.next()
            assert await running.send(old, event(number, OURS)) == f"e{number}"
            await old.send(DISCONNECT)
        await running.next()
        await asyncio.wait_for(old.wait_closed(), 5)
        assert slack.open_before == [0, 1, 1, 1] and running.waits == []


@pytest.mark.parametrize("code", ["invalid_auth", "account_inactive", "token_revoked", "not_allowed_token_type"])
@pytest.mark.parametrize("method", ["auth.test", "apps.connections.open"])
async def test_revoked_token_stops(slack, method, code):
    slack.answers[method] = {"ok": False, "error": code}
    async with run(slack) as running:
        await asyncio.wait_for(running.task, 5)
        assert running.shown == ("refused", code) and running.waits == []
        assert channels.status("slack") == running.socket.status and running.socket.connected_since is None


async def test_foreign_team_is_dropped(slack):
    async with run(slack) as running:
        server = await running.next()
        await running.send(server, event(1, OURS))
        assert await running.send(server, event(2, OURS, team_id="T2")) == "e2"
        assert running.handled == [1]


async def test_event_of_another_app_is_dropped(slack):
    async with run(slack) as running:
        server = await running.next()
        assert await running.send(server, event(1, OURS, api_app_id="A2")) == "e1"
        assert running.handled == [] and running.shown == ("connected", "app_not_confirmed")
        await running.send(server, event(2, OURS))
        await running.send(server, event(3, OURS, api_app_id="A2"))
        assert running.handled == [2]


@pytest.mark.parametrize("entries", [
    [], [{"team_id": "T1", "is_bot": True}], [{**OURS, "is_bot": False}], [{**OURS, "team_id": "T2"}],
    [{**OURS, "is_enterprise_install": True}], [{**OURS, "user_id": "U2", "is_bot": False}],
], ids=["none", "no-user", "user", "other-team", "enterprise", "another-user"])
async def test_event_that_proves_nothing_waits_for_the_proof(slack, entries):
    async with run(slack) as running:
        server = await running.next()
        await running.send(server, event(0, OURS, api_app_id="A2"))
        since = running.socket.connected_since
        assert await running.send(server, event(1, *entries)) == "e1"
        assert running.handled == [] and running.shown == ("connected", "app_not_confirmed")
        lost_at = running.socket.connected_since
        assert lost_at > since  # nobody sees this event again
        await running.send(server, event(2, OURS))
        assert running.socket.connected_since == lost_at
        assert running.shown == ("connected", None) and running.socket.account_key == "T1:A1"
        assert await running.send(server, event(3, *entries)) == "e3"
        assert running.handled == [2, 3]


def reaction(user, item=None) -> dict:
    return {"event": {"type": "reaction_added", "user": user, "item": item}}


async def test_our_own_reaction_is_no_act_of_a_person(slack):
    """It is known by the bot that the token named. The event's own list may leave the bot out."""
    async with run(slack) as running:
        server = await running.next()
        await running.send(server, event(0, OURS, api_app_id="A2"))
        since = running.socket.connected_since
        assert await running.send(server, event(1, **reaction("UBOT"))) == "e1"
        assert running.socket.connected_since == since and running.shown == ("connected", "app_not_confirmed")
        await running.send(server, event(2, OURS, **reaction("U1")))
        running.fail = 1  # A failure to store something would be a gap.
        for number, entries in ((3, []), (4, [OURS])):
            assert await running.send(server, event(number, *entries, **reaction("UBOT"))) == f"e{number}"
        assert running.socket.connected_since == since and running.at_failure == []
        running.fail = 0
        others = reaction("U1"), {"event": {"type": "message", "user": "UBOT"}}, {"event": 1}
        for number, payload in enumerate(others, 5):
            await running.send(server, event(number, **payload))
        assert running.handled == [2, 5, 6, 7]


async def test_our_own_reaction_does_not_hide_two_apps(slack):
    async with run(slack) as running:
        server = await running.next()
        await server.send(event(1, {**OURS, "user_id": "UBOT2"}, **reaction("UBOT")))
        await asyncio.wait_for(running.task, 5)
        assert running.shown == ("refused", "tokens_of_two_apps") and running.handled == []


@pytest.mark.parametrize("before", [[], [event(1, OURS)]], ids=["first", "after-the-proof"])
async def test_tokens_of_two_apps_stop(slack, before):
    async with run(slack) as running:
        server = await running.next()
        for frame in before:
            await running.send(server, frame)
        await server.send(event(2, OURS, {**OURS, "user_id": "UBOT2"}))
        await asyncio.wait_for(running.task, 5)
        assert running.shown == ("refused", "tokens_of_two_apps")
        assert 2 not in running.handled and server.acks.empty()


async def test_another_app_starts_the_proof_again(slack):
    async with run(slack) as running:
        first = await running.next()
        await running.send(first, event(1, OURS))
        since = running.socket.connected_since
        slack.app_id = "A2"
        await first.send(DISCONNECT)
        second = await running.next()
        await running.send(second, event(2, api_app_id="A2"))
        assert running.handled == [1] and running.shown == ("connected", "app_not_confirmed")
        assert running.socket.account_key == "T1:A2" and running.socket.connected_since > since
        await running.send(second, event(3, OURS, api_app_id="A2"))
        assert running.handled == [1, 3]


@pytest.mark.parametrize("age", [5, 100], ids=["early", "late"])
async def test_planned_reconnect_is_no_gap(slack, age):
    async with run(slack, age=age) as running:
        first = await running.next()
        await running.send(first, event(1, OURS))
        since = running.socket.connected_since
        await first.send(DISCONNECT)
        await running.send(await running.next(), event(2))
        assert running.handled == [1, 2] and running.socket.connected_since == since is not None
        assert slack.open_before == [0, 1] and running.waits == []


async def test_repeated_early_refreshes_wait_with_the_connection_open(slack):
    async with run(slack, age=0) as running:
        server = await running.next()
        await running.send(server, event(1, OURS))
        since = running.socket.connected_since
        for _ in range(7):
            await server.send(DISCONNECT)
            server = await running.next()
        await server.send(DISCONNECT)
        await asyncio.wait_for(running.seven_waits.wait(), 5)
        assert all(low <= wait <= low * 1.25 for low, wait in zip(GROWING, running.waits, strict=True))
        assert slack.open_before == [0] + [1] * 7 and running.socket.connected_since == since
        await server.close()  # Slack does not wait for us: now it is a loss
        await running.send(await running.next(), event(2))
        assert running.handled == [1, 2] and running.socket.connected_since > since
        assert len(running.waits) == 8  # a loss has its own wait


@pytest.mark.parametrize("planned", [False, True], ids=["lost", "closed-before-the-new-one"])
async def test_lost_connection_is_a_gap(slack, planned):
    async with run(slack) as running:
        first = await running.next()
        await running.send(first, event(1, OURS))
        since, open_connection = running.socket.connected_since, running.socket._client.open_connection

        async def late():
            await first.close()
            return await open_connection()

        if planned:
            running.socket._client.open_connection = late
            await first.send(DISCONNECT)
        else:
            await first.close()
        await running.send(await running.next(), event(2))
        assert running.handled == [1, 2] and running.socket.connected_since > since


@pytest.mark.parametrize("app_id, answer, code, least", [
    ("A1", (500, "", {}), "no_clear_answer", GROWING),
    ("A1", (429, "Retry-After: 40\r\n", {}), "ratelimited", (40, 40, 40, 40, 40, 60, 60)),
    (None, None, "hello_without_app", GROWING),
    ("A1", None, "connection_lost", GROWING),
], ids=["no-connection", "slack-names-a-time", "no-app", "ends-at-once"])
async def test_waits_grow_between_attempts(slack, app_id, answer, code, least):
    slack.app_id = app_id
    if answer:
        slack.answers["apps.connections.open"] = answer
    async with run(slack, age=0) as running:
        for _ in range(7 if code == "connection_lost" else 0):
            await (await running.next()).close()
        await asyncio.wait_for(running.seven_waits.wait(), 5)
        assert all(low <= wait <= low * 1.25 for low, wait in zip(least, running.waits, strict=True))
        assert running.shown == ("connecting", code) and running.handled == []


async def test_redirect_is_refused(slack):
    def redirect(connection, request):
        return Response(302, "Found", Headers({"Location": slack.socket_url}))

    async with serve(slack._socket, "127.0.0.1", 0, process_request=redirect) as other:
        with pytest.raises(InvalidStatus):
            await slack_socket.connect(f"ws://127.0.0.1:{other.sockets[0].getsockname()[1]}/")
    assert slack.opened.empty()


async def test_no_secret_in_logs(slack, caplog):
    caplog.set_level(logging.DEBUG)
    slack.answers["chat.postMessage"] = {"ok": True, "ts": "1766577600.000200"}
    async with run(slack) as running:
        server = await running.next()
        await running.send(server, event(1, OURS))
        await running.socket._client.post_message("D1", SECRET, part_key="7:1")
        running.fail = 1
        await server.send(event(2, OURS))
        await server.send(json.dumps({"type": SECRET}))
        await server.send(SECRET)  # not JSON: the connection starts again
        await running.next()
    ours = [line for line in caplog.messages if "Slack" in line]
    assert any("events_api" in line for line in ours) and any("OSError" in line for line in ours)
    assert not {record.name.split(".")[0] for record in caplog.records} & {"websockets", "httpx", "httpcore"}
    for private in (SECRET, BOT_TOKEN, APP_TOKEN, "invented-ticket", slack.socket_url, "UBOT"):
        assert private not in caplog.text
