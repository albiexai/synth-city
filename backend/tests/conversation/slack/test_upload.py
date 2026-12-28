"""An image to the owner: upload, share, and the proof that it was shared (v4.7, #3398).

No request leaves this machine. The transport gets each request for the bytes, with its real address.
"""
import asyncio
import json
import logging
import socket
from datetime import datetime, timedelta, timezone
from io import BytesIO

import httpx
import pytest

from app.services.conversation.channels import Prepared, Refused, Retry, Sent, Unclear
from app.services.conversation.slack import client as slack_client
from tests.conversation.slack.conftest import APP_TOKEN, BOT_TOKEN
from tests.conversation.slack.test_client import NO_YES_AND_NO_NO

pytestmark = pytest.mark.asyncio

ADDRESS = "https://files.slack.com/upload/v1/invented-secret"
CONTENT = b"synthetic picture " * 9_000  # more than two pieces
PLACE = {"ok": True, "file_id": "F1", "upload_url": ADDRESS}
LIMITED = (429, "Retry-After: 30\r\n", {"ok": False, "error": "ratelimited"})
GONE = {"ok": False, "error": "file_deleted"}  # also the answer for a file that is not shared yet


class Host:
    """The host for the bytes. A status is None: it never answers. Or an error: the connection breaks."""

    def __init__(self, status=200, **headers):
        self.status, self.headers, self.requests = status, headers, []

    async def __call__(self, request):
        self.requests.append(request)
        if self.status is None:
            await asyncio.Event().wait()
        if isinstance(self.status, Exception):
            raise self.status
        return httpx.Response(self.status, headers=self.headers, text="OK - private words")


async def upload(slack, host, content=CONTENT):
    client = slack.client(httpx.MockTransport(host))
    return await client.upload_file(BytesIO(content), name="image-1.png", size=len(content))


def seen(**shares) -> dict:
    """What Slack says about the file "F1" after the share."""
    return {"ok": True, "file": {"id": "F1", "ims": ["D1"], "shares": shares}}


BROKEN = [None, False, "1766577600.000200", {}, {"ts": None}, {"ts": 1766577600.0002}, {"ts": "words"}]  # no share
SHARED = seen(private={"D1": [{"ts": "1766577600.000200"}]})


def is_now(sent: Sent) -> bool:
    age = datetime.now(timezone.utc).replace(tzinfo=None) - sent.sent_at
    return sent.external_message_id == "F1" and timedelta(0) <= age < timedelta(seconds=30)


async def test_the_bytes_go_without_the_token(slack):
    slack.answers["files.getUploadURLExternal"] = PLACE
    host = Host()
    assert await upload(slack, host) == Prepared("F1")
    assert slack.calls == [("files.getUploadURLExternal", f"bearer {BOT_TOKEN}",
                            {"filename": "image-1.png", "length": str(len(CONTENT))})]
    [request] = host.requests
    assert (request.method, str(request.url), request.content) == ("POST", ADDRESS, CONTENT)
    assert request.headers["content-length"] == str(len(CONTENT)) and "transfer-encoding" not in request.headers
    assert "authorization" not in request.headers and "cookie" not in request.headers
    assert BOT_TOKEN not in str(request.headers) + str(request.url)


@pytest.mark.parametrize("address", [
    "http://files.slack.com/F1", "https://files.slack.com.example.org/F1", "https://notfiles.slack.com/F1",
    "https://slack.com/F1", "https://files.slack.com:444/F1", "https://somebody@files.slack.com/F1",
    "https://files.slack.com@example.org/F1", "https://files.slack.com\\@example.org/F1", "https://files.slack.com",
    "https://files.slack.com/F1\n", "https://files.slack.com/invented-secret\ud800"])
async def test_no_bytes_to_another_address(slack, address, caplog):
    caplog.set_level(logging.DEBUG)
    slack.answers["files.getUploadURLExternal"] = PLACE | {"upload_url": address}
    host = Host()
    shown = await upload(slack, host)
    assert shown == Refused("foreign_file_address") and host.requests == []
    assert "files.slack" not in caplog.text + repr(shown) and "invented-secret" not in caplog.text + repr(shown)


async def test_a_redirect_is_not_followed(slack):
    slack.answers["files.getUploadURLExternal"] = PLACE
    host = Host(307, location="https://files.slack.com/another")
    assert await upload(slack, host) == Retry(None)
    assert [str(request.url) for request in host.requests] == [ADDRESS]


@pytest.mark.parametrize("answer, result", [
    ({"ok": False, "error": "missing_scope"}, Refused("missing_scope")),
    ({"ok": False, "error": "words of <somebody>"}, Refused("slack_error")),
    ({"ok": False, "error": "internal_error"}, Retry(None)), (LIMITED, Retry(30)), ((503, "", {}), Retry(None)),
    ("no object", Retry(None)), ({"ok": True}, Retry(None)), (PLACE | {"file_id": None}, Retry(None)),
    ({"error": "missing_scope"}, Retry(None)),
    (PLACE | {"file_id": "words of <somebody>"}, Retry(None)), (PLACE | {"upload_url": 7}, Retry(None)),
    (None, Retry(None)),
])
async def test_a_failed_first_step(slack, monkeypatch, answer, result):
    """Nobody can see anything yet, so an answer that is not clear can be tried again."""
    monkeypatch.setattr(slack_client, "CALL_LIMIT", timedelta(seconds=0.3 if answer is None else 15))
    slack.answers["files.getUploadURLExternal"] = answer
    host = Host()
    assert await upload(slack, host) == result and host.requests == []


@pytest.mark.parametrize("host, result", [
    (Host(429, **{"retry-after": "30"}), Retry(30)), (Host(429), Retry(None)), (Host(201), Retry(None)),
    (Host(403), Retry(None)), (Host(500), Retry(None)), (Host(None), Retry(None)),
    (Host(httpx.ConnectError("private")), Retry(None)), (Host(httpx.WriteError("private")), Retry(None)),
], ids=["limited", "limited without a time", "not 200", "refused", "server", "hangs", "no connection", "breaks"])
async def test_failed_bytes_are_tried_again(slack, monkeypatch, host, result):
    monkeypatch.setattr(slack_client, "UPLOAD_LIMIT", timedelta(seconds=1 if host.status is None else 40))
    slack.answers["files.getUploadURLExternal"] = PLACE
    async with asyncio.timeout(10):
        assert await upload(slack, host) == result
    assert len(host.requests) == 1


@pytest.mark.parametrize("missing, result", [(0, Prepared("F1")), (1, Retry(None)), (-1, Retry(None))])
async def test_the_bytes_over_a_real_connection(slack, missing, result):
    """The length that Slack was told is the length that is sent, or the upload fails."""
    got = []

    async def host(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        try:
            got.append((head, await reader.readexactly(len(CONTENT) + missing)))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except asyncio.IncompleteReadError:
            pass
        writer.close()

    class ToThisMachine(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            assert str(request.url) == ADDRESS
            request.url = httpx.URL(f"http://127.0.0.1:{port}/upload")
            return await super().handle_async_request(request)

    slack.answers["files.getUploadURLExternal"] = PLACE
    async with await asyncio.start_server(host, "127.0.0.1", 0) as server, asyncio.timeout(20):
        port = server.sockets[0].getsockname()[1]
        assert await slack.client(ToThisMachine()).upload_file(
            BytesIO(CONTENT), name="image-1.png", size=len(CONTENT) + missing) == result
    if not missing:
        assert got[0][1] == CONTENT and b"authorization" not in got[0][0].lower()


async def test_the_share_is_asked_once(slack):
    """A yes that names the file is enough. It has no share yet, and that needs no look."""
    slack.answers["files.completeUploadExternal"] = {"ok": True, "files": [{"id": "F1", "name": "private"}]}
    assert is_now(await slack.client().share_file("D1", "F1"))
    [(method, token, form)] = slack.calls
    assert (method, token) == ("files.completeUploadExternal", f"bearer {BOT_TOKEN}")
    assert json.loads(form.pop("files")) == [{"id": "F1"}] and form == {"channel_id": "D1"}


@pytest.mark.parametrize("answer, result", [
    (LIMITED, Retry(30)), ({"ok": False, "error": "rate_limited"}, Retry(None)),
    ({"ok": False, "error": "missing_scope"}, Refused("missing_scope")),
    ({"ok": False, "error": "file_not_found"}, Refused("file_not_found")),
    ({"ok": False, "error": "words of <somebody>"}, Refused("slack_error")),
    ({"ok": False, "error": "fatal_error"}, Unclear()), ({"ok": False, "error": "file_update_failed"}, Unclear()),
    ((503, "", {"ok": False, "error": "file_not_found"}), Unclear()), ((302, "Location: /\r\n", ""), Unclear()),
    *((answer, Unclear()) for answer in NO_YES_AND_NO_NO), ({"ok": False}, Refused("slack_error")),
    ("no object", Unclear()), ({"ok": True}, Unclear()), ({"ok": True, "files": "F1"}, Unclear()),
    ({"ok": True, "files": [None, "F1", {"id": "F2"}]}, Unclear()), (None, Unclear()),
])
async def test_the_answers_of_the_share(slack, monkeypatch, answer, result):
    """Only a clear "not accepted" is a retry. In every case there is one request."""
    monkeypatch.setattr(slack_client, "SHARE_LIMIT", timedelta(seconds=0.3 if answer is None else 40))
    slack.answers["files.completeUploadExternal"] = answer
    assert await slack.client().share_file("D1", "F1") == result
    assert len(slack.calls) == 1


async def test_the_share_has_more_time_than_other_calls(slack, monkeypatch):
    """Slack answers after it has processed the file."""
    monkeypatch.setattr(slack_client, "CALL_LIMIT", timedelta(0))
    slack.answers["files.completeUploadExternal"] = {"ok": True, "files": [{"id": "F1"}]}
    assert is_now(await slack.client().share_file("D1", "F1"))
    # The sender stops each call after 60 seconds. ``upload_file`` has two steps.
    assert timedelta(seconds=15) + slack_client.UPLOAD_LIMIT < timedelta(seconds=60) > slack_client.SHARE_LIMIT


async def test_no_connection_for_the_share_is_not_accepted(slack):
    with socket.socket() as nobody_listens:
        nobody_listens.bind(("127.0.0.1", 0))
        slack.api_url = f"http://127.0.0.1:{nobody_listens.getsockname()[1]}/api"
        assert await slack.client().share_file("D1", "F1") == Retry(None)


@pytest.fixture
def short(monkeypatch):
    monkeypatch.setattr(slack_client, "SEEN_LIMIT", timedelta(seconds=0.4))
    monkeypatch.setattr(slack_client, "SEEN_PAUSE", timedelta(seconds=0.05))


@pytest.mark.parametrize("answer", [
    seen(), seen(private={}), seen(private={"D1": []}), seen(private={"D1": None}), seen(private=["D1"]),
    seen(private={"D2": [{"ts": "1766577600.000200"}]}), seen(public={"D1": [{"ts": "1766577600.000200"}]}),
    {"ok": True, "file": SHARED["file"] | {"id": "F2"}}, {"ok": True, "file": SHARED["file"] | {"shares": "D1"}},
    {"ok": True, "file": None}, {"ok": True}, "no object",
    *(seen(private={"D1": [entry]}) for entry in BROKEN),
], ids=["no share", "no chat", "empty", "nothing", "a list", "another chat", "public", "another file", "no shares",
        "no file", "no answer", "no object", *(f"entry {entry}" for entry in BROKEN)])
async def test_only_this_file_in_this_chat_is_proof(slack, short, monkeypatch, answer):
    slack.answers["files.info"] = answer
    assert await slack.client().find_file("D1", "F1") is None
    monkeypatch.setattr(slack_client, "SEEN_LIMIT", timedelta(seconds=10))
    slack.answers["files.info"] = SHARED
    assert is_now(await slack.client().find_file("D1", "F1"))
    assert slack.calls[-1] == ("files.info", f"bearer {BOT_TOKEN}", {"file": "F1"})


async def test_the_search_goes_on_after_not_found(slack, monkeypatch):
    monkeypatch.setattr(slack_client, "SEEN_PAUSE", timedelta(seconds=0.01))
    before = [GONE, {"ok": False, "error": "file_not_found"}, (503, "", {}), "no object", seen(),
              seen(private={"D1": BROKEN}), GONE]
    slack.answers["files.info"] = [*before, seen(private={"D1": [*BROKEN, {"ts": "1766577600.000200"}]})]
    assert is_now(await slack.client().find_file("D1", "F1"))
    assert [method for method, *_ in slack.calls] == ["files.info"] * 8  # it only looks


@pytest.mark.parametrize("answer", [GONE, None], ids=["not found", "hangs"])
async def test_the_search_ends(slack, short, answer):
    slack.answers["files.info"] = answer
    async with asyncio.timeout(5):
        assert await slack.client().find_file("D1", "F1") is None
    assert len(slack.calls) <= (1 if answer is None else 8)


async def test_the_search_waits_as_long_as_slack_says(slack, monkeypatch):
    waits, sleep = [], asyncio.sleep

    async def at_once(seconds):
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(slack_client.asyncio, "sleep", at_once)
    slack.answers["files.info"] = [(429, "Retry-After: 4\r\n", {}), GONE, SHARED]
    assert is_now(await slack.client().find_file("D1", "F1"))
    assert waits == [4, 1]
    slack.answers["files.info"], before = [LIMITED, SHARED], len(slack.calls)
    async with asyncio.timeout(5):
        assert await slack.client().find_file("D1", "F1") is None  # 30 seconds are more than the search has
    assert len(slack.calls) == before + 1 and waits == [4, 1]


async def test_nothing_private_in_logs_or_errors(slack, short, caplog):
    caplog.set_level(logging.DEBUG)
    words = {"ok": False, "error": "words of the owner"}
    slack.answers |= {"files.getUploadURLExternal": PLACE, "files.completeUploadExternal": words, "files.info": words}
    shown = [await upload(slack, host) for host in (
        Host(), Host(500), Host(302, location=ADDRESS), Host(httpx.ReadError(ADDRESS)))]
    slack.answers["files.getUploadURLExternal"] = PLACE | {"upload_url": "https://example.org/invented-secret"}
    shown += [await upload(slack, Host()), await slack.client().share_file("D1", "F1"),
              await slack.client().find_file("D1", "F1")]
    assert shown == [Prepared("F1"), Retry(None), Retry(None), Retry(None), Refused("foreign_file_address"),
                     Refused("slack_error"), None]
    assert not {record.name.split(".")[0] for record in caplog.records} & {"httpx", "httpcore"}
    for private in ("invented-secret", "image-1", "private words", "words of the owner", BOT_TOKEN, APP_TOKEN):
        assert private not in caplog.text + repr(shown)
