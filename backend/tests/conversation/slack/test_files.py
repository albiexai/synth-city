"""An image of the owner: what Slack says about it, and its bytes (v4.7, #3397).

No request leaves this machine. The transport gets each request that the client would send, with its real address.
"""
import asyncio
import gzip
import logging
import traceback
from datetime import timedelta

import httpx
import pytest

from app.config import settings
from app.services.conversation import images
from app.services.conversation.slack import client as slack_client
from app.services.conversation.slack.client import SlackError, SlackFile
from tests.conversation.slack.conftest import APP_TOKEN, BOT_TOKEN
from tests.conversation.test_images import PNG, files, folder_of, layout as layout

pytestmark = pytest.mark.asyncio

ADDRESS = "https://files.slack.com/files-pri/T1-F1/invented-name.png"
IMAGE = SlackFile("F1", len(PNG), "image", ADDRESS)
FOREIGN = {
    "http": "http://files.slack.com/F1", "longer": "https://files.slack.com.example.org/F1",
    "similar": "https://notfiles.slack.com/F1", "parent": "https://slack.com/F1",
    "port": "https://files.slack.com:444/F1", "user": "https://somebody@files.slack.com/F1",
    "host as user": "https://files.slack.com@example.org/F1", "backslash": "https://files.slack.com\\@example.org/F1",
    "no slash": "https://files.slack.com",
}
UNREADABLE = "https://files.slack.com/F1\n"
UNENCODABLE = "https://files.slack.com/invented-name\ud800"  # JSON can carry half of a surrogate pair


class Body(httpx.AsyncByteStream):
    """The pieces in order. A number is a wait, None one without an end, and an error is a connection that breaks."""

    def __init__(self, *pieces):
        self.pieces, self.read, self.closed = pieces, 0, False

    async def __aiter__(self):
        for piece in self.pieces:
            if piece is None:
                await asyncio.Event().wait()
            if isinstance(piece, Exception):
                raise piece
            if isinstance(piece, float):
                await asyncio.sleep(piece)
                continue
            self.read += 1
            yield piece

    async def aclose(self):
        self.closed = True


class Host:
    """The host of the files. It answers each request in the same way and keeps the request."""

    def __init__(self, *pieces, status=200, **headers):
        self.body, self.status, self.requests = Body(*pieces), status, []
        self.headers = {name.replace("_", "-"): value for name, value in headers.items()}

    async def __call__(self, request):
        self.requests.append(request)
        if self.status is None:
            await asyncio.Event().wait()
        if isinstance(self.status, Exception):
            raise self.status
        return httpx.Response(self.status, headers=self.headers, stream=self.body)


async def load(slack, host, file=IMAGE) -> bytes:
    async with slack.client(httpx.MockTransport(host)).download(file) as pieces:
        return b"".join([piece async for piece in pieces])


async def refused(slack, host, file=IMAGE) -> SlackError:
    with pytest.raises(SlackError) as error:
        await load(slack, host, file)
    return error.value


def info(**changes) -> dict:
    return {"ok": True, "file": {
        "id": "F1", "user": "U1", "size": len(PNG), "mode": "hosted", "url_private": ADDRESS, "mimetype": "image/png",
        "name": "invented-name.png", **changes}}


async def test_file_of_the_owner_is_found(slack):
    slack.answers["files.info"] = info()
    assert await slack.client().file_info("F1", owner="U1") == IMAGE
    assert slack.calls == [("files.info", f"bearer {BOT_TOKEN}", {"file": "F1"})]


@pytest.mark.parametrize("mode, mime_type, kind", [
    ("snippet", "text/plain", "text"), ("snippet", "text/csv", "text"), ("hosted", "application/pdf", "pdf"),
    ("hosted", "application/json", "text"), ("hosted", "image/webp", "image")])
async def test_the_declared_type_goes_with_the_file(slack, mode, mime_type, kind):
    slack.answers["files.info"] = info(mode=mode, mimetype=mime_type)
    assert (await slack.client().file_info("F1", owner="U1")).kind == kind


@pytest.mark.parametrize("change, code", [
    ({"id": "F2"}, "no_clear_answer"), ({"mode": None}, "no_clear_answer"), ({"user": None}, "no_clear_answer"),
    ({"size": "9"}, "no_clear_answer"), ({"size": True}, "no_clear_answer"), ({"size": -1}, "no_clear_answer"),
    ({"mode": "external"}, "file_not_at_slack"), ({"mode": "canvas"}, "file_not_at_slack"),
    ({"mimetype": None}, "no_clear_answer"), ({"mimetype": "text/html"}, "file_wrong_type"),
    ({"mode": "snippet", "mimetype": "text/html"}, "file_wrong_type"), ({"mimetype": "audio/mp4"}, "file_wrong_type"),
    ({"mode": "tombstone", "user": None, "size": None}, "file_not_at_slack"),
    ({"user": "U2"}, "file_of_another_user"), ({"size": 0}, "file_empty"),
    ({"size": settings.bridge_attachment_max_bytes + 1}, "file_too_large"),
    ({"url_private": None}, "foreign_file_address"),
    *(({"url_private": address}, "foreign_file_address") for address in FOREIGN.values()),
])
async def test_file_that_is_not_loaded(slack, change, code):
    slack.answers["files.info"] = info(**change)
    with pytest.raises(SlackError, match=f"^{code}$"):
        await slack.client().file_info("F1", owner="U1")


async def test_largest_file_is_accepted(slack):
    slack.answers["files.info"] = info(size=settings.bridge_attachment_max_bytes)
    assert (await slack.client().file_info("F1", owner="U1")).size == settings.bridge_attachment_max_bytes


@pytest.mark.parametrize("answer, code, seconds", [
    ({"ok": False, "error": "missing_scope"}, "missing_scope", None),
    ({"ok": False, "error": "file_not_found"}, "file_not_found", None),
    ({"ok": False, "error": "file_deleted"}, "file_deleted", None),
    ({"ok": False, "error": "words of <somebody>"}, "slack_error", None),
    ((429, "Retry-After: 30\r\n", {}), "ratelimited", 30), ("no object", "no_clear_answer", None),
    ({"ok": True}, "no_clear_answer", None), ({"ok": True, "file": ["F1"]}, "no_clear_answer", None),
])
async def test_failed_look_up_has_a_fixed_code(slack, answer, code, seconds):
    slack.answers["files.info"] = answer
    with pytest.raises(SlackError, match=f"^{code}$") as error:
        await slack.client().file_info("F1", owner="U1")
    assert error.value.after_seconds == seconds


async def test_download_gives_the_bytes_and_ends_its_connection(slack):
    host = Host(PNG[:5], PNG[5:])
    assert await load(slack, host) == PNG and host.body.closed
    [request] = host.requests
    assert (request.method, str(request.url)) == ("GET", ADDRESS)
    assert (request.headers["authorization"], request.headers["accept-encoding"]) == (f"Bearer {BOT_TOKEN}", "identity")
    assert slack.calls == []


@pytest.mark.parametrize(
    "address", [*FOREIGN.values(), UNREADABLE, UNENCODABLE], ids=[*FOREIGN, "unreadable", "unencodable"])
async def test_no_request_to_another_address(slack, address, caplog):
    """Also when the object was not made by ``file_info``."""
    caplog.set_level(logging.DEBUG)
    host = Host(PNG)
    error = await refused(slack, host, SlackFile("F1", len(PNG), "image", address))
    assert error.code == "foreign_file_address" and host.requests == []
    shown = caplog.text + "".join(traceback.format_exception(error))  # as a log would show it
    assert "files.slack" not in shown and "invented-name" not in shown and BOT_TOKEN not in shown


@pytest.mark.parametrize("status, headers, code, seconds", [
    (302, {"location": "https://files.slack.com/another"}, "file_refused", None), (401, {}, "file_refused", None),
    (403, {}, "file_refused", None), (404, {}, "file_refused", None),
    (429, {"retry_after": "30"}, "ratelimited", 30), (429, {"retry_after": "soon"}, "ratelimited", None),
    (500, {}, "no_clear_answer", None), (206, {}, "no_clear_answer", None),
    (httpx.ConnectError("private"), {}, "no_connection", None),
    (httpx.ReadError("private"), {}, "no_clear_answer", None),
])
async def test_another_answer_gives_no_bytes(slack, status, headers, code, seconds):
    host = Host(PNG, status=status, **headers)
    error = await refused(slack, host)
    assert (error.code, error.after_seconds, len(host.requests), host.body.read) == (code, seconds, 1, 0)


@pytest.mark.parametrize("content", [PNG[:-1], PNG + b"x", b""], ids=["smaller", "larger", "nothing"])
async def test_size_that_is_not_true(slack, content):
    assert (await refused(slack, Host(content))).code == "no_clear_answer"


async def test_reading_stops_at_the_limit(slack, monkeypatch):
    """Whatever size Slack named, and before the rest arrives."""
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", 2 * slack_client.FILE_PIECE)
    piece = b"x" * slack_client.FILE_PIECE
    host = Host(*[piece] * 9)
    assert (await refused(slack, host)).code == "file_too_large"
    assert host.body.read == 3 and host.body.closed
    assert await load(slack, Host(piece, piece), SlackFile("F1", 2 * len(piece), "image", ADDRESS)) == piece * 2


async def test_compressed_answer_is_not_unpacked(slack):
    packed = gzip.compress(b"x" * 100_000)
    host = Host(packed, content_encoding="gzip")
    assert await load(slack, host, SlackFile("F1", len(packed), "image", ADDRESS)) == packed


@pytest.mark.parametrize("host", [
    Host(PNG, status=None), Host(None), Host(PNG[:5], None), Host(PNG[:5], httpx.ReadError("private"))],
    ids=["no answer", "no bytes", "in the middle", "connection breaks"])
async def test_slow_or_broken_answer(slack, monkeypatch, host):
    monkeypatch.setattr(slack_client, "DOWNLOAD_LIMIT", timedelta(seconds=0.2))
    async with asyncio.timeout(10):
        assert (await refused(slack, host)).code == "no_clear_answer"
    assert host.body.closed == (host.status is not None)


async def test_limit_counts_all_waits_together(slack, monkeypatch):
    monkeypatch.setattr(slack_client, "DOWNLOAD_LIMIT", timedelta(seconds=0.5))
    piece = b"x" * slack_client.FILE_PIECE
    host = Host(*[0.2, piece] * 8)
    assert (await refused(slack, host, SlackFile("F1", 8 * len(piece), "image", ADDRESS))).code == "no_clear_answer"
    assert host.body.read < 4


async def test_limit_does_not_count_or_stop_the_caller(slack, monkeypatch):
    monkeypatch.setattr(slack_client, "DOWNLOAD_LIMIT", timedelta(seconds=3))  # room for a busy runner
    pieces = [b"x" * slack_client.FILE_PIECE] * 3
    file, got = SlackFile("F1", 3 * slack_client.FILE_PIECE, "image", ADDRESS), []
    host = Host(pieces[0], 0.05, pieces[1], 0.05, pieces[2])
    async with slack.client(httpx.MockTransport(host)).download(file) as arriving:
        async for piece in arriving:
            await asyncio.sleep(1.7)
            got.append(piece)
    assert got == pieces


async def test_caller_that_stops_early_ends_the_connection(slack):
    host = Host(b"x" * slack_client.FILE_PIECE, None)
    with pytest.raises(ZeroDivisionError):
        async with slack.client(httpx.MockTransport(host)).download(IMAGE) as pieces:
            await anext(pieces)
            raise ZeroDivisionError
    assert host.body.closed


@pytest.mark.parametrize("layout", ["quick_start"], indirect=True)
@pytest.mark.parametrize("allowed", ["image", "pdf", "text"])
@pytest.mark.parametrize("content_type", ["image/png", "application/force-download"])
async def test_a_sign_in_page_never_becomes_a_file(slack, layout, allowed, content_type):  # noqa: F811
    """Without the permission, Slack can answer with a web page. That is no temporary error, whatever its size is."""
    host = Host(b" <!-- a --><!DOCTYPE html><title>Sign in</title>", content_type=content_type)
    async with slack.client(httpx.MockTransport(host)).download(IMAGE) as pieces:
        with pytest.raises(images.ImageRefused, match="^file_wrong_type$"):
            await images.write_image(folder_of(layout), pieces, position=1, allowed=frozenset({allowed}))
    assert files(layout) == []


@pytest.mark.parametrize("content_type", ["text/html", "Text/HTML; charset=utf-8", "text/html ;charset=utf-8"])
async def test_a_web_page_is_refused_before_it_is_read(slack, content_type):
    host = Host(PNG, content_type=content_type)
    assert (await refused(slack, host)).code == "file_refused"
    assert host.body.read == 0 and host.body.closed


@pytest.mark.parametrize("layout", ["quick_start"], indirect=True)
async def test_an_image_becomes_a_file(slack, layout):  # noqa: F811
    host = Host(PNG, content_type="image/png")
    async with slack.client(httpx.MockTransport(host)).download(IMAGE) as pieces:
        stored = await images.write_image(folder_of(layout), pieces, position=1)
    assert files(layout) == [stored.file_name]


async def test_nothing_private_in_logs_or_errors(slack, caplog):
    caplog.set_level(logging.DEBUG)
    slack.answers["files.info"] = info()
    file = await slack.client().file_info("F1", owner="U1")
    shown = [repr(file)]
    for host in (Host(PNG), Host(PNG, status=302, location=ADDRESS), Host(httpx.ReadError(ADDRESS)),
                 Host(status=httpx.ConnectError(ADDRESS))):
        try:
            await load(slack, host, file)
        except SlackError as error:
            shown.append("".join(traceback.format_exception(error)))  # as a log would show it
    assert len(shown) == 4
    for private in ("invented-name", "files.slack.com", BOT_TOKEN, APP_TOKEN):
        assert private not in caplog.text + "".join(shown)
