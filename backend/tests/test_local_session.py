"""The local command sends credentials only to a proved controller on this computer."""
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.cli import local_session as local
from app.config import settings
from app.services.installation import layout as installation_layout

pytestmark = pytest.mark.invariant
INSTANCE = UUID("d93ab7d2-59e4-4d15-bbbf-3b74ec90cbae")
CODE = "c" * 32
TOKEN = "t" * 43


@pytest.fixture
def listener(monkeypatch):
    calls = []
    state = {"instance_id": str(INSTANCE), "complete_status": 200, "close_status": False, "malformed": False,
             "mode": "quick_start", "request_status": 204}
    layout = installation_layout._derived_layout()
    monkeypatch.setattr(installation_layout, "load_layout", lambda: installation_layout.LayoutResult(
        layout.model_copy(update={"mode": state["mode"]}), "derived", None, []))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get(local._SESSION_HEADER), None))
            self.answer(200, {"instance_id": state["instance_id"], "local_signin_available": True},
                        close=state["close_status"])

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.path, self.headers.get(local._SESSION_HEADER), json.loads(body) if body else None))
            if self.path.endswith("/complete"):
                value = {"session_token": TOKEN, "detail": CODE}
                self.answer(state["complete_status"], value, malformed=state["malformed"])
            elif self.path.endswith("/example") and state["request_status"] != 204:
                self.answer(state["request_status"], {"detail": state.get("request_detail", TOKEN), "code": CODE})
            else:
                self.answer(204, None)

        def answer(self, status, value, *, close=False, malformed=False):
            payload = json.dumps(value).encode() if value is not None else b""
            if malformed:
                payload = payload[:-1]
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            if status == 302:
                self.send_header("Location", "/steal")
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(settings, "port", server.server_port)
        monkeypatch.setattr(local, "_local_instance", AsyncMock(return_value=INSTANCE))
        issuer = AsyncMock(return_value=CODE)
        monkeypatch.setattr(local, "issue_code", issuer)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield calls, state, issuer
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("cause", ["another listener", "instance mismatch", "closed connection", "dedicated",
                                    "changed during issuance"])
def test_an_unproved_listener_gets_no_code(listener, monkeypatch, cause):
    calls, state, issuer = listener
    if cause != "another listener":
        monkeypatch.setattr(local, "_controller_process", lambda pid: pid == os.getpid())
    if cause == "instance mismatch":
        state["instance_id"] = str(UUID(int=1))
    elif cause == "closed connection":
        state["close_status"] = True
    elif cause == "dedicated":
        state["mode"] = "dedicated"
    elif cause == "changed during issuance":
        from app.cli.sign_in import _Refused

        async def changed(_settings, *, expected_instance_id):
            assert expected_instance_id == INSTANCE
            raise _Refused("The issuing database has changed.")

        issuer.side_effect = changed
    with pytest.raises(local.LocalSessionError) as error:
        with local.local_session():
            pytest.fail("The client accepted an unproved connection")
    if cause == "changed during issuance":
        issuer.assert_awaited_once_with(settings, expected_instance_id=INSTANCE)
    else:
        issuer.assert_not_awaited()
    assert all(call[2] is None for call in calls)
    if cause in ("another listener", "dedicated"):
        assert calls == []
    if cause == "dedicated":
        assert "Dedicated mode" in str(error.value) and "Add a repository" in str(error.value)


_EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


@pytest.mark.parametrize(("error", "cleanup_signal"), [
    (None, signal.SIGTERM), (None, signal.SIGHUP), (None, signal.SIGINT),
    (RuntimeError, signal.SIGTERM), (KeyboardInterrupt, signal.SIGINT),
    *((first, second) for first in _EXIT_SIGNALS for second in _EXIT_SIGNALS),
])
def test_sign_out_after_each_exit(listener, monkeypatch, error, cleanup_signal):
    calls, _, issuer = listener
    monkeypatch.setattr(local, "_controller_process", lambda pid: pid == os.getpid())

    def previous_handler(_signum, _frame):
        pytest.fail("The old handler ran before local sign-out")

    ignored = next(signum for signum in _EXIT_SIGNALS if signum not in (error, cleanup_signal))
    original_handlers = {signum: signal.getsignal(signum) for signum in _EXIT_SIGNALS}
    expected_handlers = dict.fromkeys(_EXIT_SIGNALS, previous_handler)
    expected_handlers[signal.SIGINT] = signal.default_int_handler
    expected_handlers[ignored] = signal.SIG_IGN
    for signum, handler in expected_handlers.items():
        signal.signal(signum, handler)
    exchange = local._exchange

    def exchange_with_signal(connection, method, path, **options):
        if path.endswith("/auth/sign-out"):
            signal.raise_signal(cleanup_signal)
        return exchange(connection, method, path, **options)

    monkeypatch.setattr(local, "_exchange", exchange_with_signal)
    try:
        def command():
            with local.local_session() as session:
                assert TOKEN not in repr(session)
                session.request("POST", "/example", json={"value": 1})
                assert signal.getsignal(ignored) == signal.SIG_IGN
                signal.raise_signal(ignored)
                if isinstance(error, signal.Signals):
                    signal.raise_signal(error)
                elif error is not None:
                    raise error("fixture")

        try:
            if error is None:
                command()
            elif error == signal.SIGINT:
                with pytest.raises(KeyboardInterrupt):
                    command()
            elif isinstance(error, signal.Signals):
                with pytest.raises(SystemExit) as stopped:
                    command()
                assert stopped.value.code == 128 + error
            else:
                with pytest.raises(error):
                    command()
        except KeyboardInterrupt:
            pytest.fail("Unexpected Ctrl-C interrupted sign-out")
        assert {signum: signal.getsignal(signum) for signum in _EXIT_SIGNALS} == expected_handlers
    finally:
        for signum, handler in original_handlers.items():
            signal.signal(signum, handler)
    issuer.assert_awaited_once_with(settings, expected_instance_id=INSTANCE)
    assert [path.removeprefix(settings.api_v1_prefix) for path, _, _ in calls] == [
        "/auth/status", "/auth/local/complete", "/auth/status", "/example", "/auth/status", "/auth/sign-out",
    ]
    assert calls[1][2] == {"code": CODE, "client": "device", "remember": False}
    assert calls[1][1] is None
    assert calls[3][1] == calls[5][1] == TOKEN


@pytest.mark.parametrize("status", [302, 500, 200, "active"])
def test_no_secret_in_output_failure_args_or_environment(listener, monkeypatch, capsys, status):
    calls, state, _ = listener
    monkeypatch.setattr(local, "_controller_process", lambda pid: pid == os.getpid())
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    args, environment = sys.argv[:], dict(os.environ)

    def no_disclosure():
        captured = capsys.readouterr()
        assert captured.out == captured.err == ""
        same = sys.argv == args and dict(os.environ) == environment
        assert same

    def safe_error(error):
        assert all(secret not in str(error) and secret not in repr(error) for secret in (CODE, TOKEN))
        assert error.code is None
        assert error.__context__ is None

    if status == "active":
        state["request_status"] = 500
        with local.local_session() as session:
            no_disclosure()
            assert TOKEN not in repr(session)
            with pytest.raises(local.LocalSessionError) as error:
                session.request("POST", "/example")
            safe_error(error.value)
            no_disclosure()
        assert calls[-1][0].endswith("/auth/sign-out")
        assert calls[-1][1] == TOKEN
    else:
        state["complete_status"] = status
        state["malformed"] = status == 200
        with pytest.raises(local.LocalSessionError) as error:
            with local.local_session():
                pytest.fail("Redemption succeeded")
        safe_error(error.value)
        assert len(calls) == 2  # no second redemption, and no redirect
    no_disclosure()


@pytest.mark.parametrize(("detail", "code", "non_write"), [
    ("setup_plan_changed", "setup_plan_changed", False),
    ({"code": "setup_plan_changed", "message": TOKEN}, "setup_plan_changed", False),
    ({"code": "plan_conflict", "proven_non_write": True, "message": TOKEN}, "plan_conflict", True),
    ({"code": "plan_conflict", "proven_non_write": False}, "plan_conflict", False),
])
def test_safe_refusal_code_and_long_request_limit(listener, monkeypatch, detail, code, non_write):
    calls, state, _ = listener
    state.update(request_status=409, request_detail=detail)
    monkeypatch.setattr(local, "_controller_process", lambda pid: pid == os.getpid())
    timeouts = []
    exchange = local._exchange

    def observe(connection, method, path, **options):
        timeouts.append((path, connection.sock.gettimeout()))
        return exchange(connection, method, path, **options)

    monkeypatch.setattr(local, "_exchange", observe)
    with local.local_session() as session, pytest.raises(local.LocalSessionError) as error:
        session.request("POST", "/example", json={}, timeout=120)
    assert error.value.code == code and error.value.status == 409
    assert error.value.proven_non_write is non_write
    assert TOKEN not in str(error.value) and CODE not in str(error.value)
    assert [timeout for _, timeout in timeouts] == [10, 10, 10, 120, 10, 10]
    assert calls[-1][0].endswith("/auth/sign-out")


@pytest.mark.parametrize("cause", ["another listener", "instance mismatch", "database changed"])
def test_reconnect_checks_proof_before_sending_session(listener, monkeypatch, cause):
    calls, state, _ = listener
    trusted = True
    monkeypatch.setattr(local, "_controller_process", lambda pid: trusted and pid == os.getpid())
    with local.local_session() as session:
        if cause == "another listener":
            trusted = False
        elif cause == "instance mismatch":
            state["instance_id"] = str(UUID(int=1))
        else:
            local._local_instance.return_value = UUID(int=1)
        try:
            with pytest.raises(local.LocalSessionError):
                session.request("GET", "/example")
            assert len(calls) == (3 if cause == "instance mismatch" else 2)
            if cause == "instance mismatch":
                assert calls[-1][1:] == (None, None)
        finally:
            trusted = True
            state["instance_id"] = str(INSTANCE)
            local._local_instance.return_value = INSTANCE
    assert calls[-1][0].endswith("/auth/sign-out")
