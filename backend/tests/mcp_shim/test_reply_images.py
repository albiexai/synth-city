"""The Mail server reads the files of a reply as its own user and sends them once (v4.7, #3405, #3483)."""
import asyncio
import json
import logging
import os
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from app.services.agent_bridge.attachments import image_type
from app.services.conversation import limits
from app.utils import safe_paths
from mcp_shim import agent_mail_server as shim
from tests.conversation.test_images import TYPES

pytestmark = pytest.mark.invariant

KEY, SECRET = "synthetic-key", "synthetic-secret"
WRONG_TYPE, NOT_ALLOWED = "conversation_file_wrong_type", "conversation_file_not_allowed"
UNREADABLE, TOO_LARGE = "conversation_file_unreadable", "conversation_files_too_large"
STATE = {"reply_reference": "ABCDEF", "state": "queued", "parts_sent": 0, "parts_total": 2, "failure": None}
AGAIN = "Repeat this call with the same idempotency_key, text and files. It never sends twice."
UNKNOWN = {"ok": False, "error": {"code": "synth_city_unreachable"}, "outcome": "unknown", "suggestion": AGAIN}


@pytest.fixture
def calls(monkeypatch):
    """Each request to the factory. ``calls.answers`` has what it says: a status and a detail, or an error."""
    class Calls(list):
        answers = []

    calls = Calls()
    calls.answers = []

    def request(method, url, budget, timeout, kwargs):
        assert (method, url.endswith("/api/v1/conversation/replies")) == ("POST", True)
        assert kwargs.pop("headers") == {"X-Synth-City-Supervisor-Session": "17"}
        calls.append(kwargs | {"limits": (round(budget), round(timeout.read), round(timeout.write))})
        answer = calls.answers.pop(0) if calls.answers else (200, STATE)
        if isinstance(answer, Exception):
            raise answer
        status, content = answer
        content = {"content": content} if isinstance(content, bytes) else {
            "json": content if status == 200 else {"detail": content}}
        return httpx.Response(status, **content, request=httpx.Request(method, url))

    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", "17")
    monkeypatch.setattr(shim, "_state", {**shim._state, "offline_until": 0.0, "closing": False})
    monkeypatch.setattr(shim, "_run_bounded_http_request", request)
    return calls


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / f"{SECRET}.png"
    path.write_bytes(b"one")
    return str(path)


def reply(*images, kind="unprompted", **fields):
    return shim.synth_city_reply_to_owner("Dóne.", kind, KEY, files=list(images), **fields)


def test_text_and_images_go_in_one_request(calls, picture, tmp_path):
    """The names of the files stay here. A folder on the way may be a link."""
    (tmp_path / "folder").symlink_to(tmp_path)
    other = tmp_path / "other.jpg"
    other.write_bytes(b"two")
    assert reply(picture, str(tmp_path / "folder" / "other.jpg"), kind="final", reference="K7M2QX") == {
        "ok": True, "data": STATE}
    [sent] = calls
    assert sent["data"]["reply"].isascii() and json.loads(sent["data"]["reply"]) == {
        "body": "Dóne.", "kind": "final", "idempotency_key": KEY, "reference": "K7M2QX", "action": None, "target": None,
        "files": 2}
    assert sent["files"] == [("file", ("file-1", b"one", "application/octet-stream")),
                             ("file", ("file-2", b"two", "application/octet-stream"))]
    assert sent["limits"] == (90, 90, 90) and SECRET not in repr(sent)
    assert shim.REPLY_IMAGES_MAX_BYTES == limits.REPLY_IMAGES_MAX_BYTES
    assert shim.IMAGES_PER_REPLY == limits.IMAGES_PER_MESSAGE


def test_each_image_goes_with_the_type_of_its_bytes(calls, tmp_path):
    """Not the one of its name. The factory looks at the bytes, too, and refuses a file that is no image."""
    contents = [content for _, content in TYPES.values()]
    contents += [b"GIF87a", b"", b"%PDF-1.7", b"RIFF\x10\0\0\0WAVEfmt ", *(content[1:] for content in contents)]
    for number, content in enumerate(contents):
        path = tmp_path / f"{number}.jpg"
        path.write_bytes(content)
        assert reply(str(path))["ok"]
        [(_, (_, sent, content_type))] = calls[-1]["files"]
        assert (sent, content_type) == (content, (image_type(content) or ("application/octet-stream",))[0])


def test_each_ending_is_sent_with_its_type(calls, tmp_path):
    """A text has its type from its ending, and the factory compares it with the bytes. ``.hidden`` is only a link."""
    (tmp_path / ".hidden").symlink_to(tmp_path)
    for name, content_type in {
            "1.pdf": "application/pdf", "2.txt": "text/plain", "3.md": "text/markdown", "4.csv": "text/csv",
            "5.json": "application/json", "6.log": "text/plain", "7.LOG": "text/plain",
            ".hidden/8.old.txt": "text/plain",
            **{f"9.{ending}": "image/png" for ending in ("png", "jpg", "jpeg", "gif", "webp", "PNG")}}.items():
        (tmp_path / name).write_bytes(TYPES["png"][1])
        assert reply(str(tmp_path / name))["ok"]
        assert calls[-1]["files"] == [("file", ("file-1", TYPES["png"][1], content_type))]


REFUSED = {
    **dict.fromkeys(["notes", ".env", "app.env", "key.pem", "id_rsa", "page.html", "app.log.1", "a.txt/", "a.pdf\0"],
                    WRONG_TYPE),
    **dict.fromkeys(["auth.json", "Auth.JSON", "credentials.json", "id_rsa.txt", ".env.json", ".notes.md",
                     ".hidden/a.txt", ".hidden/deep/a.pdf", "folder/a.txt", "folder/../a.csv", "to_env.txt",
                     "to_auth.json", "zero\0.txt"], NOT_ALLOWED),
}


@pytest.mark.parametrize("name, code", [*REFUSED.items(), ("/dev/zero", WRONG_TYPE)])
def test_a_path_that_must_not_be_sent_is_never_opened(calls, picture, tmp_path, monkeypatch, caplog, name, code):
    """Also after a good image. ``folder`` and ``to_*`` are links. Nothing is asked, and no name is in the answer."""
    caplog.set_level(logging.DEBUG)
    (tmp_path / ".hidden" / "deep").mkdir(parents=True)
    (tmp_path / "folder").symlink_to(tmp_path / ".hidden" / "deep")
    path = os.path.join(tmp_path, name)
    if name.startswith("to_"):
        (tmp_path / "to_env.txt").symlink_to(tmp_path / ".env")
        (tmp_path / "to_auth.json").symlink_to(tmp_path / "auth.json")
    if "\0" not in name and not name.endswith("/") and name != "/dev/zero":
        with open(path, "wb") as file:
            file.write(b"synthetic")
    with monkeypatch.context() as patch:
        patch.setattr(shim.os, "open", lambda *_args, **_options: pytest.fail("opened"))
        answer = reply(picture, path)
    assert answer == {"ok": False, "error": {"code": code}}
    assert calls == [] and SECRET not in caplog.text and str(tmp_path) not in caplog.text


def test_the_list_of_credential_files_is_the_one_of_the_factory():
    assert (shim._SECRET_NAMES, shim._SECRET_PREFIXES) == (safe_paths.SECRET_NAMES, safe_paths.SECRET_PREFIXES)
    # The other two lists have no copy, because the rules for endings and hidden folders refuse all of it.
    assert not [ending for ending in shim._FILE_TYPES if ending.endswith(safe_paths.SECRET_SUFFIXES)]
    assert all(folder.startswith(".") for folder in safe_paths.SECRET_DIRS)


@pytest.mark.parametrize("state", [(200, STATE), (503, "conversation_files_busy"), httpx.ReadError(SECRET)])
def test_a_log_that_grew_after_a_lost_answer_shows_the_first_call(calls, tmp_path, monkeypatch, state):
    """It stays an error, because this call sent nothing. Each request takes 60 seconds, and both have one limit."""
    log = tmp_path / "app.log"
    log.write_bytes(b"one\n")
    calls.answers = [httpx.ReadError(SECRET), (409, "conversation_key_reused"), state]
    assert reply(str(log)) == UNKNOWN
    monkeypatch.setitem(shim._state, "offline_until", 0.0)
    log.write_bytes(b"one\ntwo\n")
    monkeypatch.setattr(shim, "time", SimpleNamespace(monotonic=lambda: 1000 + 60 * len(calls)))
    answer = reply(str(log))
    assert answer.pop("error") == {"code": "conversation_key_reused", "status_code": 409}
    assert answer == {"ok": False} | (
        {"data": STATE, "suggestion": shim._OTHER_CALL} if state == (200, STATE) else {})
    assert [sent["limits"][0] for sent in calls] == [90, 90, 30]
    assert calls[-1] == {"json": {"idempotency_key": KEY}, "limits": (30, 30, 30)}


@pytest.mark.parametrize("images", [None, []])
def test_a_reply_without_images_is_the_one_of_before(calls, monkeypatch, images):
    sent = []
    monkeypatch.setattr(shim.httpx, "request", lambda method, url, **options: sent.append(options) or httpx.Response(
        200, json=STATE, request=httpx.Request(method, url)))
    assert shim.synth_city_reply_to_owner("Done.", "unprompted", KEY, files=images)["ok"]
    assert sent[0]["json"] == {"body": "Done.", "kind": "unprompted", "idempotency_key": KEY, "reference": None,
                               "action": None, "target": None}
    assert sent[0]["timeout"] == shim.DECK_HTTP_TIMEOUT and calls == []


def a_link(path):
    """To the good image of the test, which can be read through the link."""
    os.symlink(f"{os.path.dirname(path)}/{SECRET}.png", path)
    with open(path, "rb") as file:
        assert file.read() == b"one"


def a_socket(path):
    socket.socket(socket.AF_UNIX).bind(path)


def not_readable(path):
    with open(path, "wb"):
        os.chmod(path, 0)


BAD = {"link": a_link, "folder": os.mkdir, "pipe": os.mkfifo, "socket": a_socket, "no permission": not_readable,
       "missing": lambda path: None}


@pytest.mark.parametrize("kind", [*BAD, "relative", "home", "zero character", "half a character"])
@pytest.mark.parametrize("known", [False, True])
def test_a_file_that_cannot_be_read_only_asks_for_the_state(calls, picture, tmp_path, monkeypatch, caplog, kind, known):
    """Also when the other image is good. Nothing waits, and no name is in the answer or in a log."""
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    path = {"relative": f"{SECRET}.png", "home": f"~/{SECRET}.png",
            "zero character": f"{tmp_path}/\0.png", "half a character": f"{tmp_path}/\ud800.png"}.get(
                kind, str(tmp_path / "s.png"))
    if kind in BAD:
        BAD[kind](path)
    if kind == "no permission" and os.access(path, os.R_OK):
        pytest.skip("this user can read every file")
    calls.answers = [(200, STATE) if known else (404, UNREADABLE)]
    before = set(os.listdir("/proc/self/fd"))
    waiting = threading.Thread(target=lambda: calls.append(reply(picture, path)), daemon=True)
    waiting.start()
    waiting.join(10)
    asked, answer = calls  # a pipe would hold up the call here
    assert asked == {"json": {"idempotency_key": KEY}, "limits": (90, 90, 90)}
    assert answer == ({"ok": True, "data": STATE} if known else {"ok": False, "error": {"code": UNREADABLE}})
    assert set(os.listdir("/proc/self/fd")) <= before and SECRET not in caplog.text


@pytest.mark.parametrize("known", [False, True])
def test_a_file_that_grows_is_read_to_the_limit(calls, picture, monkeypatch, known):
    """The limit counts what was read, and not the size that the file had. It is one for all images."""
    monkeypatch.setattr(shim, "REPLY_IMAGES_MAX_BYTES", 6)
    assert reply(picture, picture)["ok"] and len(calls) == 1
    read, taken = os.read, []

    def grows(opened, most):
        with open(picture, "ab") as file:
            file.write(b"x")
        taken.append(read(opened, min(most, 2)))
        return taken[-1]

    monkeypatch.setattr(shim.os, "read", grows)
    calls.answers = [(200, STATE) if known else (404, UNREADABLE)]
    assert reply(picture) == ({"ok": True, "data": STATE} if known else {"ok": False, "error": {"code": TOO_LARGE}})
    assert len(b"".join(taken)) == 7 and calls[-1]["json"] == {"idempotency_key": KEY}


def test_nothing_is_opened_for_a_call_that_is_refused(calls, picture, monkeypatch):
    def opened(*_args, **_options):
        raise AssertionError("opened")

    monkeypatch.setattr(shim.os, "open", opened)
    refused = [reply(picture, kind="confirmation_request", action="publish", target="v1"), reply(*[picture] * 6)]
    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", None)
    refused.append(reply(picture))
    assert [answer["error"] for answer in refused] == [
        {"code": "conversation_files_not_allowed"}, {"code": "conversation_request_invalid"},
        {"code": "supervisor_session_required"}]
    assert calls == []


@pytest.mark.parametrize("lost", [
    httpx.ReadError(SECRET), httpx.WriteTimeout(SECRET), TimeoutError(SECRET), (200, SECRET.encode())],
    ids=["read", "write", "limit", "no JSON"])
def test_after_an_unknown_result_the_same_call_is_the_repeat(calls, picture, monkeypatch, lost):
    """In the two seconds after a lost connection nothing is asked. The first call can have arrived all the same."""
    calls.answers = [lost]
    assert reply(picture) == UNKNOWN
    if isinstance(lost, Exception):
        assert reply(picture) == UNKNOWN and len(calls) == 1
        os.rename(picture, f"{picture}.moved")
        assert reply(picture) == UNKNOWN and len(calls) == 1
        os.rename(f"{picture}.moved", picture)
    monkeypatch.setitem(shim._state, "offline_until", 0.0)
    assert reply(picture) == {"ok": True, "data": STATE}
    assert calls[0] == calls[1] and len(calls) == 2


@pytest.mark.parametrize("answer, error, more", [
    ((503, "conversation_files_busy"), {"code": "conversation_files_busy", "status_code": 503}, {"suggestion": AGAIN}),
    ((409, "conversation_key_reused"), {"code": "conversation_key_reused", "status_code": 409}, {}),
    ((422, "conversation_file_not_utf8"), {"code": "conversation_file_not_utf8", "status_code": 422}, {}),
    ((429, {"code": "conversation_files_limit", "retry_after_seconds": 90}),
     {"code": "conversation_files_limit", "status_code": 429, "retry_after_seconds": 90}, {}),
    ((403, "supervisor_pane_not_bound"), {"code": "supervisor_pane_not_bound", "status_code": 403}, {}),
    ((400, f"{SECRET} in /a/path"), {"code": "synth_city_http_error", "status_code": 400}, {}),
    ((400, SECRET.replace("-", "_")), {"code": "synth_city_http_error", "status_code": 400}, {}),
    ((422, [{"input": SECRET}]), {"code": "synth_city_http_error", "status_code": 422}, {}),
    ((500, ["conversation_files_busy"]), {"code": "synth_city_http_error", "status_code": 500},
     {"outcome": "unknown", "suggestion": AGAIN}),
    ((502, SECRET.encode()), {"code": "synth_city_http_error", "status_code": 502},
     {"outcome": "unknown", "suggestion": AGAIN}),
])
def test_an_error_is_a_fixed_code(calls, picture, answer, error, more):
    calls.answers = [answer] * 3
    assert reply(picture) == {"ok": False, "error": error, **more}
    os.unlink(picture)
    assert reply(picture) == {"ok": False, "error": error, **more}


@pytest.fixture
def factory(monkeypatch):
    """The web server of the factory. The route waits for its turn and then reads the body, or refuses without it."""
    seen = SimpleNamespace(read=True, got=0)

    async def route(scope, receive, send):
        await asyncio.sleep(0.6)
        more = seen.read
        while more:
            message = await receive()
            seen.got, more = seen.got + len(message.get("body", b"")), message.get("more_body")
        body = json.dumps(STATE if seen.read else {"detail": "conversation_files_off"}).encode()
        await send({"type": "http.response.start", "status": 200 if seen.read else 409,
                    "headers": [(b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    server = uvicorn.Server(uvicorn.Config(route, lifespan="off", log_config=None))
    listening = socket.create_server(("127.0.0.1", 0))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listening]}, daemon=True)
    thread.start()
    monkeypatch.setattr(shim, "_SUPERVISOR_SESSION", "17")
    monkeypatch.setattr(shim, "_state", {**shim._state, "offline_until": 0.0, "closing": False})
    monkeypatch.setattr(shim, "DECK_API", f"http://127.0.0.1:{listening.getsockname()[1]}/api/v1")
    monkeypatch.setattr(shim, "DECK_HTTP_TIMEOUT", httpx.Timeout(0.2))
    yield seen
    server.should_exit = server.force_exit = True
    thread.join(10)
    listening.close()


def test_an_upload_waits_for_the_turn_of_the_route(factory, picture):
    """Longer than the limits of a text, for writing and for reading. The question for the state waits too."""
    with open(picture, "wb") as file:
        file.write(b"x" * 8 * 1024 * 1024)
    assert reply(picture) == {"ok": True, "data": STATE} and factory.got > 8 * 1024 * 1024
    os.unlink(picture)
    assert reply(picture) == {"ok": True, "data": STATE}
    assert reply()["outcome"] == "unknown"  # a text keeps its limits


def test_a_refusal_during_the_upload_is_no_unknown_result(factory, picture):
    with open(picture, "wb") as file:
        file.write(b"x" * 8 * 1024 * 1024)
    factory.read = False
    assert reply(picture) == {"ok": False, "error": {"code": "conversation_files_off", "status_code": 409}}


def test_the_whole_call_has_one_limit(factory, picture, monkeypatch):
    monkeypatch.setattr(shim, "IMAGE_REPLY_SECONDS", 0.3)
    started = time.monotonic()
    assert reply(picture) == UNKNOWN and time.monotonic() - started < 5
