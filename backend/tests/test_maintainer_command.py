"""`synth-city maintainer wait` and `send` against simulated factories (#3231). No test reaches a real one."""
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, TextIOWrapper
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app.api.v1.maintainer_messages import MAINTAINER, MessageSend, UnreadMessages
from app.config import settings
from app.services.maintainer_caller import MAINTAINER_TOKEN_HEADER

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/supervisor"))
import maintainer as command  # noqa: E402

ROUTE = settings.api_v1_prefix + MAINTAINER
REAL_PAUSE = command.PAUSE_SECONDS
TOKENS = {"north": "north-secret-4f9a1c", "south": "south-secret-77b2de"}
pytestmark = pytest.mark.invariant


class Factory:
    """The routes of #3229: it checks each request with the real models. ``answer`` replaces the answer to a method."""

    def __init__(self, name):
        self.name, self.unread, self.answer, self.open = name, {}, {}, threading.Event()
        self.seen, self.sent = [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self):
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.seen.append((self.command, url.path))
                if self.headers.get_all(MAINTAINER_TOKEN_HEADER) != [TOKENS[name]]:
                    return self.reply(401, {"detail": "maintainer_token_invalid"})
                kind = "mark" if url.path.endswith("/read") else self.command
                if kind == "POST":
                    fake.sent.append(MessageSend.model_validate_json(body))
                if kind in fake.answer:
                    return fake.answer[kind](self)
                if kind == "mark":
                    del fake.unread[int(url.path.removeprefix(ROUTE + "/").removesuffix("/read"))]
                    return self.reply(204)
                assert url.path == ROUTE
                if kind == "POST":
                    return self.reply(201, {"id": len(fake.sent[-1].text)})
                seconds = int(parse_qs(url.query)["wait_seconds"][0])
                assert 0 <= seconds <= 30
                until = time.monotonic() + seconds
                while not fake.unread and time.monotonic() < until and not fake.open.wait(0.01):
                    pass
                page = UnreadMessages(messages=list(fake.unread.values())[:50])
                self.reply(200, page.model_dump(mode="json"))

            do_GET = do_POST = handle_one

            def reply(self, status, body="", **headers):
                data = b"" if body == "" else json.dumps(body).encode()
                self.send_response(status)
                for key, value in {"Content-Length": len(data), **headers}.items():
                    self.send_header(key, str(value))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def write(self, *ids, text="Please look at the disk."):
        for number in ids:
            self.unread[number] = {"id": number, "team_id": 3, "team_name": f"Team {self.name}", "text": text,
                                   "created_at": "2026-12-31T02:00:00"}

    def silent(self, _):
        self.open.wait(20)

    def marked(self):
        return [path for method, path in self.seen if path.endswith("/read")]


def shell(redirect, factory, folder, *action):
    """The command in its own process, with one of its outputs closed or full."""
    return subprocess.run(["sh", "-c", f'exec "$@" {redirect}', "sh", sys.executable, "-IB", command.__file__, *action,
                           "--factory", factory.name, factory.url, folder / factory.name], input=b"Hello", capture_output=True, timeout=50)


def refuse(status, code):
    return lambda handler: handler.reply(status, {"detail": code})


@contextmanager
def running(*names):
    factories = [Factory(name) for name in names]
    for factory in factories:
        threading.Thread(target=factory.server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield factories
    finally:
        for factory in factories:
            factory.open.set()
            factory.server.shutdown()
            factory.server.server_close()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(command, "PAUSE_SECONDS", 0.05)
    monkeypatch.setattr(command, "RETRY_SECONDS", 0.05)
    monkeypatch.setattr(command, "GRACE_SECONDS", 5)  # longer than real: a slow machine answers late (#3712)
    for name, token in TOKENS.items():
        (tmp_path / name).write_text(token + "\n")
        (tmp_path / name).chmod(0o600)
    with running(*TOKENS) as factories:
        yield factories


@pytest.fixture
def run(pair, tmp_path, capsys, monkeypatch):
    def call(action, *more, text=None, urls=None, only=None):
        listed = [(f.name, (urls or {}).get(f.name, f.url), str(tmp_path / f.name)) for f in pair if only in (None, f.name)]
        if text is not None:
            monkeypatch.setattr(sys, "stdin", TextIOWrapper(BytesIO(text if isinstance(text, bytes) else text.encode())))
        code = command.main([action, *(word for one in listed for word in ("--factory", *one)), *more])
        out, err = capsys.readouterr()
        assert not [token for token in TOKENS.values() if token in out + err]
        return code, out, err
    return call


@pytest.mark.parametrize(("south", "problem"), [
    (lambda f: f.silent, "no answer"),
    (lambda f: refuse(401, "maintainer_token_expired"), "the token has expired"),
    (lambda f: refuse(503, "restarting"), "HTTP 503"),
    (lambda f: lambda handler: handler.reply(200, {"messages": [{"id": "1/../2"}]}), "unexpected shape"),
    (lambda f: lambda handler: handler.reply(204), "not JSON")])
def test_a_bad_factory_is_named_and_stops_nobody(pair, run, south, problem):
    north, bad = pair
    bad.answer["GET"] = south(bad)
    code, out, err = run("wait", "--timeout", "1", "--json")
    assert code == 1 and json.loads(out)["result"] == "nothing"
    assert [(row["factory"], problem in row["problem"]) for row in json.loads(out)["problems"]] == [("south", True)]
    assert err.count("south") == 1 and "north" not in err and json.loads(out)["pending"] == []

    threading.Timer(0.3, north.write, (5,)).start()
    started = time.monotonic()
    code, out, err = run("wait", "--timeout", "15")
    assert code == 0 and time.monotonic() - started < 5
    assert "factory north, team Team north (3), message 5" in out and north.marked() == [f"{ROUTE}/5/read"]
    if problem == "no answer":  # it can be healthy and hold the question open, so this is no problem
        assert "factory south: no answer yet" in err
        north.write(6)
        answer = json.loads(run("wait", "--json")[1])
        assert answer["pending"] == ["south"] and answer["problems"] == []


@pytest.mark.parametrize(("timeout", "written"), [(1, 0.25), (2, 1.25)])
def test_a_message_in_the_last_second_is_found(pair, run, monkeypatch, timeout, written):
    monkeypatch.setattr(command, "PAUSE_SECONDS", REAL_PAUSE)
    threading.Timer(written, pair[0].write, (1,)).start()
    code, out, _ = run("wait", "--timeout", str(timeout), only="north")
    assert code == 0 and "message 1" in out
    assert len(pair[0].seen) - len(pair[0].marked()) <= timeout + 1  # no fast repeats


def test_the_last_question_without_an_answer_is_told(pair, run):
    north = pair[0]
    north.answer["GET"] = lambda h: h.reply(200, {"messages": []}) if len(north.seen) == 1 else north.silent(h)
    code, _, err = run("wait", "--timeout", "1", only="north")
    assert code == 1 and "factory north: no answer" in err


def test_an_answer_after_the_time_limit_is_still_waited_for(pair, run):
    north = pair[0]

    def late_once(handler):
        if len(north.seen) == 1:
            time.sleep(3)  # 2 seconds after the time limit
        handler.reply(200, {"messages": []})

    north.answer["GET"] = late_once
    code, out, _ = run("wait", "--timeout", "1", only="north")
    assert code == 1 and "no message" in out


def test_messages_from_both_at_once_are_each_printed_once(pair, run):
    pair[0].write(*range(1, 61))  # more than one page
    pair[1].write(*range(1, 4))
    printed = []
    while (answer := run("wait", "--timeout", "1", "--json"))[0] == 0:
        printed += [(row["factory"], row["id"]) for row in json.loads(answer[1])["messages"]]
    assert answer[0] == 1
    assert sorted(printed) == [("north", n) for n in range(1, 61)] + [("south", n) for n in range(1, 4)]


def test_only_a_printed_message_is_marked_and_a_failed_mark_is_told(pair, run, tmp_path):
    north = pair[0]
    north.write(1, 2)

    assert shell(">/dev/full", north, tmp_path, "wait").returncode == 3
    assert shell(">/dev/full", north, tmp_path, "send", "--team", "3").returncode == 0  # it was sent, so nobody repeats it
    assert len(north.sent) == 1 and north.marked() == [] and len(north.unread) == 2

    unknown = "message 1 may come again, it is not known if it is marked as read"
    for answer, said in ((refuse(401, "maintainer_token_expired"), "message 1 will come again, it is not marked as read"),
                         (refuse(401, "x"), unknown), (refuse(500, "x"), unknown), (lambda h: h.reply(200, {}), unknown),
                         (lambda h: h.reply(202, None), unknown),
                         (lambda _: north.unread.pop(1), unknown)):
        north.answer["mark"] = answer
        code, out, err = run("wait", only="north")
        assert code == 0 and "message 1" in out and "message 2" in out
        assert said in err and "1 later messages are not marked and will come again" in err
    assert list(north.unread) == [2] and north.marked() == [f"{ROUTE}/1/read"] * 6  # it stops at an unknown result

    north.write(3)
    north.answer["mark"] = refuse(404, "maintainer_message_not_found")
    assert run("wait", only="north")[2] == ""
    assert north.marked()[-2:] == [f"{ROUTE}/2/read", f"{ROUTE}/3/read"]  # gone, so the next one is marked too
    del north.answer["mark"]
    assert "message 2" in run("wait", only="north")[1] and north.unread == {}


@pytest.mark.parametrize("redirect", ["2>&-", "2>/dev/full"])
def test_without_an_error_output_the_result_stays_clean(pair, tmp_path, redirect):
    pair[0].answer["GET"], pair[0].answer["POST"] = refuse(401, "maintainer_token_expired"), refuse(502, "x")
    for action, result in (("wait",), "no_answer"), (("send", "--team", "3"), "unknown"):
        done = shell(redirect, pair[0], tmp_path, *action, "--json")
        assert done.returncode == 2 and json.loads(done.stdout)["result"] == result


def test_no_factory_answers(pair, run):
    pair[0].answer["GET"], pair[1].answer["GET"] = refuse(401, "maintainer_token_invalid"), refuse(403, "x")
    started = time.monotonic()
    code, out, _ = run("wait", "--timeout", "60", "--json")  # nobody is left to ask, so it does not wait
    assert code == 2 and json.loads(out)["result"] == "no_answer" and time.monotonic() - started < 10
    assert [len(factory.seen) for factory in pair] == [1, 1]


def test_a_text_cannot_look_like_a_line_of_the_command_or_show_a_token(pair, run):
    text = f"one\x1b[2J\nfactory south, team x (1), message 9\u202e {TOKENS['south']}"
    pair[0].write(1, text=text)
    _, out, _ = run("wait")
    assert "\x1b" not in out and "\u202e" not in out and "[token removed]" in out
    assert [line for line in out.splitlines() if line.startswith("factory")] == [out.splitlines()[0]]


@pytest.mark.parametrize("damage", ["0640", "0400", "0700", "link", "folder", "pipe", "two lines", "http", "login", "name"])
def test_an_unsafe_file_or_address_sends_nothing(pair, run, tmp_path, damage):
    file, urls = tmp_path / "south", {}
    if damage.isdigit():
        file.chmod(int(damage, 8))
    elif damage in ("link", "folder", "pipe"):
        file.rename(tmp_path / "moved")
        {"link": lambda: file.symlink_to(tmp_path / "moved"), "folder": file.mkdir,
         "pipe": lambda: os.mkfifo(file, 0o600)}[damage]()
    elif damage == "two lines":
        file.write_text(f"{TOKENS['south']}\nX-Other: 1")
    elif damage == "name":
        pair[1].name = "north"
    else:
        urls["south"] = {"http": "http://factory.example", "login": "https://me:login-5150@factory.example"}[damage]
    for action in (("wait",), ("send", "--to", "north", "--team", "3")):
        code, out, err = run(*action, text="Hello", urls=urls)
        assert code == 3 and out == "" and err and "5150" not in err
    assert pair[0].seen == pair[1].seen == []


def test_the_token_does_not_follow_a_redirect(pair, run):
    pair[0].answer["GET"] = pair[0].answer["POST"] = lambda h: h.reply(307, Location=pair[1].url + ROUTE)
    assert run("wait", "--timeout", "1", only="north")[0] == 2
    assert run("send", "--team", "3", text="Hello", only="north")[0] == 1
    assert pair[1].seen == []


def test_send_names_its_target_and_its_result(pair, run):
    to_south = ("send", "--to", "south", "--team", "3")
    assert run("send", "--team", "3", text="Hello")[0] == 3 and run(*to_south, text=b"\xff")[0] == 3
    assert pair[0].seen == pair[1].seen == []
    code, out, _ = run(*to_south, "--json", text="Hello\n")
    assert code == 0 and json.loads(out)["id"] == 5 and pair[0].seen == []  # the last line end is not part of the text

    pair[1].answer["POST"] = refuse(409, "team_without_supervisor")
    code, _, err = run(*to_south, text="Hello")
    assert code == 1 and "no Supervisor" in err and "--key" not in err


@pytest.mark.parametrize("answer", [
    refuse(502, "x"), lambda handler: handler.reply(201, {}), lambda handler: handler.reply(200, {"id": 5}),
    lambda handler: None, "interrupted"])
def test_an_unknown_result_gives_the_key_for_a_safe_repeat(pair, run, answer, monkeypatch):
    client = command.common.Client
    post = client.post

    def interrupted(*args):
        post(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if answer == "interrupted":
            patch.setattr(client, "post", interrupted)
        else:
            pair[0].answer["POST"] = answer
        code, _, err = run("send", "--team", "3", text="Hello", only="north")
    assert code == 2 and "may have been sent" in err
    key = err.split("--key ")[1].split()[0]

    pair[0].answer.clear()
    assert run("send", "--team", "3", "--key", key, text="Hello", only="north")[0] == 0
    first, second = pair[0].sent
    assert first == second and second.idempotency_key == key


def test_the_real_script_takes_a_relative_path(pair, tmp_path):
    pair[0].write(7)
    (tmp_path / "json.py").write_text("raise SystemExit('a file of the current folder was imported')")
    shell = (ROOT / "scripts/synth-city").read_text().replace("$ROOT/backend/venv/bin/python", sys.executable)
    script = tmp_path / "scripts/synth-city"
    script.parent.mkdir()
    script.write_text(shell)
    (script.parent / "supervisor").symlink_to(ROOT / "scripts/supervisor")
    done = subprocess.run(["bash", str(script), "maintainer", "wait", "--factory", "north", pair[0].url, "north", "--json"],
                          cwd=tmp_path, capture_output=True, text=True, timeout=50)
    assert done.returncode == 0 and json.loads(done.stdout)["messages"][0]["id"] == 7 and pair[0].unread == {}
    assert "synth-city maintainer wait" in subprocess.run(
        ["bash", str(script), "--help"], capture_output=True, text=True, timeout=50).stdout
