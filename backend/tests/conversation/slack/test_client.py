"""The calls to Slack's Web API, and what their answers mean for a part of a message."""
import asyncio
import json
import logging
import socket
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest

from app.services.conversation.channels import NotShown, Refused, Retry, Sent, Unclear
from app.services.conversation.slack import client as slack_client
from app.services.conversation.slack.client import SlackError, SlackIdentity
from tests.conversation.slack.conftest import ADDRESS, APP_TOKEN, BOT_TOKEN, FakeSlack

pytestmark = pytest.mark.asyncio
SENT = Sent("1766577600.000200", datetime(2025, 12, 24, 12, 0, 0, 200))


def stored(part_key: str, bot_id: str = "B1", ts: str = SENT.external_message_id) -> dict:
    return {"ts": ts, "bot_id": bot_id,
            "metadata": {"event_type": "synth_city_part", "event_payload": {"part_key": part_key}}}


async def test_post_is_plain_text_with_its_key(slack):
    slack.answers["chat.postMessage"] = {"ok": True, "ts": SENT.external_message_id}
    text = "*a* <!channel> & <!date^1766577600^{time}|12:00 UTC>"
    assert await slack.client().post_message("D1", text, part_key="7:1") == SENT
    method, token, form = slack.calls[0]
    assert (method, token) == ("chat.postMessage", f"bearer {BOT_TOKEN}")
    assert json.loads(form.pop("metadata")) == stored("7:1")["metadata"]
    assert form == {"channel": "D1", "text": "*a* &lt;!channel&gt; &amp; &lt;!date^1766577600^{time}|12:00 UTC&gt;",
                    "mrkdwn": "false", "unfurl_links": "false", "unfurl_media": "false"}


async def test_post_renders_only_the_notice_date(slack):
    slack.answers["chat.postMessage"] = {"ok": True, "ts": SENT.external_message_id}
    date = "<!date^1766577600^{time}|12:00 UTC>"
    assert await slack.client().post_message("D1", f"Wait until {date} & <!channel>.",
                                            part_key="7:1", notice=True) == SENT
    form = slack.calls[0][2]
    assert form["text"] == f"Wait until {date} &amp; &lt;!channel&gt;."
    assert (form["mrkdwn"], form["unfurl_links"], form["unfurl_media"]) == ("true", "false", "false")


@pytest.mark.parametrize("answer, result", [
    ((429, "Retry-After: 30\r\n", {"ok": False, "error": "ratelimited"}), Retry(30)),
    ((429, "Retry-After: soon\r\n", {}), Retry(None)),
], ids=["seconds", "unreadable"])
async def test_rate_limit_uses_retry_after(slack, answer, result):
    slack.answers["chat.postMessage"] = answer
    assert await slack.client().post_message("D1", "text", part_key="7:1") == result


# With status 200, and with an error that would be a clear "no" after ``ok: false``.
NO_YES_AND_NO_NO = [
    {"error": "missing_scope"}, *({"ok": ok, "error": "missing_scope"} for ok in (None, 0, 1, "false", [])), {}]


@pytest.mark.parametrize("answer, result", [
    *((answer, Unclear()) for answer in NO_YES_AND_NO_NO), ({"ok": False}, Refused("slack_error")),
    ({"ok": False, "error": "channel_not_found"}, Refused("channel_not_found")),
    ({"ok": False, "error": "words of <somebody>"}, Refused("slack_error")),
    ({"ok": False, "error": "fatal_error"}, Unclear()),
    ({"ok": False, "error": "rate_limited"}, Retry(None)),
    ({"ok": False, "error": "service_unavailable"}, Unclear()),
    ((503, "", {"ok": False, "error": "channel_not_found"}), Unclear()),
    ({"ok": True}, Unclear()),
    ((302, "Location: http://127.0.0.1:1/\r\n", ""), Unclear()),
])
async def test_other_answers_to_a_post(slack, answer, result):
    slack.answers["chat.postMessage"] = answer
    assert await slack.client().post_message("D1", "text", part_key="7:1") == result


async def test_timeout_is_unclear(slack, monkeypatch):
    monkeypatch.setattr(slack_client, "CALL_LIMIT", timedelta(seconds=0.2))
    slack.answers["chat.postMessage"] = None
    assert await slack.client().post_message("D1", "text", part_key="7:1") == Unclear()
    with socket.socket() as nobody_listens:  # clearly not accepted
        nobody_listens.bind(("127.0.0.1", 0))
        slack.api_url = f"http://127.0.0.1:{nobody_listens.getsockname()[1]}/api"
        assert await slack.client().post_message("D1", "text", part_key="7:1") == Retry(None)


@pytest.mark.parametrize("answer, added, removed", [
    ({"ok": True}, None, None),
    ({"ok": False, "error": "already_reacted"}, None, NotShown("already_reacted")),
    ({"ok": False, "error": "no_reaction"}, NotShown("no_reaction"), None),
    *((answer, problem, problem) for answer, problem in (
        ({"ok": False, "error": "missing_scope"}, NotShown("missing_scope")),
        ({"ok": False, "error": "words of <somebody>"}, NotShown("slack_error")),
        ((429, "Retry-After: 30\r\n", {}), NotShown("ratelimited", True, 30)),
        ({"ok": False, "error": "fatal_error"}, NotShown("fatal_error", True)))),
])
async def test_eyes_and_their_end(slack, answer, added, removed):
    slack.answers |= {"reactions.add": answer, "reactions.remove": answer}
    client, ts = slack.client(), SENT.external_message_id
    assert [await client.react("D1", ts, on=on) for on in (True, False)] == [added, removed]
    form = {"channel": "D1", "timestamp": ts, "name": "eyes"}
    assert slack.calls == [(f"reactions.{what}", f"bearer {BOT_TOKEN}", form) for what in ("add", "remove")]


async def test_find_part(slack):
    slack.answers["conversations.history"] = {"ok": True, "messages": [stored("7:2", ts="1766577601.000100"), stored("7:1")]}
    client, since = slack.client(), datetime(2025, 12, 24, 12)
    assert await client.find_part("D1", "7:1", since=since) == SENT
    assert await client.find_part("D1", "7:3", since=since) is None
    form = slack.calls[-1][2]
    assert (form["channel"], form["include_all_metadata"], form["oldest"]) == ("D1", "true", "1766577600.000000")
    slack.answers["conversations.history"] = {"ok": False, "error": "missing_scope"}
    assert await client.find_part("D1", "7:1", since=since) is None


async def test_find_part_reads_more_pages_up_to_a_limit(slack):
    more = {"ok": True, "messages": [stored("7:2")], "response_metadata": {"next_cursor": "c2"}}
    client, since = slack.client(), datetime(2025, 12, 24, 12)
    slack.answers["conversations.history"] = [more, {"ok": True, "messages": [stored("7:1")]}]
    assert await client.find_part("D1", "7:1", since=since) == SENT
    assert slack.calls[-1][2]["cursor"] == "c2"
    slack.answers["conversations.history"], before = more, len(slack.calls)
    assert await client.find_part("D1", "7:1", since=since) is None
    assert len(slack.calls) - before == slack_client.HISTORY_PAGES


async def test_token_of_a_person_is_refused(slack):
    assert await slack.client().auth_test() == SlackIdentity("T1", "UBOT", "B1")
    del slack.answers["auth.test"]["bot_id"]
    with pytest.raises(SlackError, match="^not_allowed_token_type$"):
        await slack.client().auth_test()


async def test_find_part_ignores_other_senders(slack):
    slack.answers["conversations.history"] = {"ok": True, "messages": [
        stored("7:1", bot_id="B2"), {**stored("7:1"), "bot_id": None, "user": "U1"}]}
    assert await slack.client().find_part("D1", "7:1", since=datetime(2025, 12, 24, 12)) is None


@pytest.mark.parametrize("address", [
    "ws://wss.slack.com/link", "wss://slack.com.example.org/link", "wss://notslack.com/link",
    "wss://wss.slack.com@example.org/link", "wss://example.org/?slack.com", "wss://[", None,
])
async def test_foreign_socket_host_is_refused(slack, address):
    assert await slack.client().open_connection() == ADDRESS
    assert slack.calls[-1][1] == f"bearer {APP_TOKEN}"
    slack.answers["apps.connections.open"] = {"ok": True, "url": address}
    with pytest.raises(SlackError, match="^foreign_socket_address$"):
        await slack.client().open_connection()


async def test_no_secret_in_logs(slack, caplog):
    caplog.set_level(logging.DEBUG)
    slack.answers["chat.postMessage"] = {"ok": False, "error": "words of the owner"}
    client = slack.client()
    await client.auth_test()
    await client.open_connection()
    await client.post_message("D1", "words of the owner", part_key="7:1")
    assert not {record.name.split(".")[0] for record in caplog.records} & {"httpx", "httpcore"}
    for private in ("words of the owner", BOT_TOKEN, APP_TOKEN, "invented-ticket", slack.api_url):
        assert private not in caplog.text


@pytest.mark.parametrize("listener", ["api_url", "socket_url"])
async def test_the_fake_ends_although_a_connection_is_silent(listener):
    """A client that gives up while it connects can leave this. The fixture must not wait for it (#3435)."""
    async with asyncio.timeout(5):  # The test can fail here, and it never hangs.
        async with FakeSlack().running() as fake:
            address = urlsplit(getattr(fake, listener))
            _reader, writer = await asyncio.open_connection(address.hostname, address.port)
            await asyncio.sleep(0.05)  # The fake accepts the connection.
    writer.close()
