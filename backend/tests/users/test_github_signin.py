"""Exercise the GitHub sign-in APIs with synthetic accounts and transports."""

import asyncio
import logging
import sqlite3
from base64 import urlsafe_b64encode
from itertools import count
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import time as real_time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select, update

from app.api.v1 import auth_github, auth_github_device
from app.config import Settings, settings
from app.main import app
from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, FactoryUser, SigninAttempt, TeamDirector, UserSession,
)
from app.services import github_device_signin, github_signin
from app.services.github_client import github_client
from app.services.github_offline import github_signin_http_client, warn_ignored_github_api_base
from app.services.user_sessions import create_session
from tests.auth_clients import anonymous, gated_app, member
from tests.users.test_users_api import OPERATOR, refusal, seed_directed_team, seed_user
from tests.users.test_users_api import admin_client as admin_client, user_store as user_store

pytestmark = pytest.mark.invariant
VERIFIER = "v" * 43
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
START = "/api/v1/auth/github/web/start"
COMPLETE = "/api/v1/auth/github/web/complete"
DEVICE_START = "/api/v1/auth/github/device/start"
DEVICE_POLL = "/api/v1/auth/github/device/poll"
USERS = "/api/v1/users"
CLAIM = f"{USERS}/bootstrap/claim"
AUTH_ME = "/api/v1/auth/me"
USER_SESSION = "X-Synth-City-User-Session"
START_BODY = {"nonce": "synthetic-browser-nonce", "code_challenge": CHALLENGE}
FAKE_ACCESS = "synthetic-provider-access"
FAKE_CODE = "synthetic-provider-code"
FAKE_SECRET = "synthetic-oauth-secret"
FAKE_DEVICE_CODE = "synthetic-provider-device-code"


def profile(user_id=51, login="fixture-member", name="Fixture Member"):
    return {
        "id": user_id, "login": login, "name": name,
        "avatar_url": "https://avatars.test/fixture", "created_at": "2024-01-02T03:04:05Z",
    }


class FakeGithub:
    def __init__(self):
        self.signed_in_user = profile()
        self.logins = {"fixture-member": profile()}
        self.exchange_status = 200
        self.exchange_body = {"access_token": FAKE_ACCESS}
        self.device_start_status = 200
        self.device_start_body = {
            "device_code": FAKE_DEVICE_CODE, "user_code": "TEST-CODE",
            "verification_uri": "https://oauth.test/login/device", "interval": 5, "expires_in": 900,
        }
        self.pause_start = False
        self.pause_poll = False
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.calls = []
        self.hosts = []
        self.forms = []
        self.used_codes = set()

    async def handle(self, request):
        path = request.url.path
        self.calls.append((request.method, path))
        self.hosts.append(request.url.netloc.decode())
        if path == "/login/device/code":
            self.forms.append(parse_qs(request.content.decode(), keep_blank_values=True))
            if self.pause_start:
                self.pause_start = False
                self.entered.set()
                await self.resume.wait()
            return httpx.Response(self.device_start_status, json=self.device_start_body)
        if path == "/login/oauth/access_token":
            form = parse_qs(request.content.decode())
            self.forms.append(form)
            if "device_code" in form:
                if self.pause_poll:
                    self.pause_poll = False
                    self.entered.set()
                    await self.resume.wait()
                if self.exchange_status is None:
                    raise httpx.ConnectError("synthetic provider failure", request=request)
                if self.exchange_body is None:
                    return httpx.Response(self.exchange_status, content=b"synthetic provider page")
                return httpx.Response(self.exchange_status, json=self.exchange_body)
            code = form["code"][0]
            if code in self.used_codes:
                return httpx.Response(200, json={"error": "bad_verification_code"})
            self.used_codes.add(code)
            return httpx.Response(self.exchange_status, json=self.exchange_body)
        assert request.method == "GET"
        if path == "/user":
            assert request.headers["Authorization"] == f"Bearer {FAKE_ACCESS}"
            return httpx.Response(200, json=self.signed_in_user)
        assert path.startswith("/users/")
        user = self.logins.get(path.rsplit("/", 1)[-1].lower())
        return httpx.Response(200, json=user) if user else httpx.Response(404)


@pytest_asyncio.fixture
async def web(user_store, monkeypatch):
    monkeypatch.setattr(auth_github, "_start_limiter", github_device_signin.SigninStartLimiter())
    monkeypatch.setattr(auth_github, "_complete_limiter", github_device_signin.SigninStartLimiter())
    for name, val in {
        "github_oauth_client_id": "fixture-client", "github_oauth_client_secret": FAKE_SECRET,
        "github_oauth_base_url": "https://oauth.test", "synth_city_public_url": "https://factory.test",
        "mail_capability_tokens_required": True, "operator_token": next(iter(OPERATOR.values())),
    }.items():
        monkeypatch.setattr(settings, name, val)

    provider = FakeGithub()
    transport = httpx.MockTransport(provider.handle)
    for oauth in (github_signin, github_device_signin):
        monkeypatch.setattr(
            oauth, "github_http_client",
            lambda base_url, _: httpx.AsyncClient(transport=transport, base_url=base_url),
        )
    with gated_app(user_store) as app:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://api.github.test") as github,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            monkeypatch.setattr(github_client, "_http", github)
            yield client, provider


async def listed_logins(user_store, admin_client):
    """The user list for a member, without that member and the admin."""
    async with user_store() as db, member(app, db) as reader:
        own_ids = [(await caller.get(AUTH_ME)).json()["user_id"] for caller in (reader, admin_client)]
        return [row["github_login"] for row in (await reader.get(USERS)).json() if row["id"] not in own_ids]


async def seed_pinned(user_store, *, login="fixture-member", user_id=51, role="member"):
    async with user_store.begin() as db:
        user = await seed_user(db, login, role)
        user.github_user_id = user_id
    return user.id


_nonces = count()


async def start(client, **options):
    # A browser sends a fresh nonce for each start, so each state is distinct and single-use (#2280).
    result = await client.post(START, json=START_BODY | {"nonce": f"synthetic-browser-nonce-{next(_nonces)}"} | options)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    return result.json()


async def complete(client, state, *, code=FAKE_CODE, verifier=VERIFIER):
    return await client.post(COMPLETE, json={"code": code, "state": state, "code_verifier": verifier})


async def sign_in(client, **options):
    return await complete(client, (await start(client))["state"], **options)


@pytest_asyncio.fixture
async def device(web, monkeypatch):
    monkeypatch.setattr(settings, "github_device_flow_enabled", True)
    monkeypatch.setattr(github_device_signin, "_start_limiter", github_device_signin.SigninStartLimiter())
    monkeypatch.setattr(auth_github_device, "_poll_limiter", github_device_signin.SigninStartLimiter(30, 600))
    return web


async def device_start(client):
    response = await client.post(DEVICE_START)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def device_poll(client, handle):
    return await client.post(DEVICE_POLL, json={"handle": handle})


async def advance_device_poll(user_store, seconds=5):
    async with user_store.begin() as db:
        await db.execute(update(SigninAttempt).values(
            last_polled_at=github_device_signin._utc_now() - timedelta(seconds=seconds),
        ))


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["web", "device"])
@pytest.mark.parametrize("test_instance", [False, True])
async def test_signin_api_base_is_only_used_on_test_instances(device, user_store, monkeypatch, flow, test_instance):
    client, provider = device
    await seed_pinned(user_store)
    monkeypatch.setattr(settings, "test_instance", test_instance)
    monkeypatch.setattr(settings, "github_oauth_base_url", "http://127.0.0.1:3101")
    monkeypatch.setattr(settings, "github_api_base_url", "http://127.0.0.1:3102")
    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(provider.handle),
    ) as factory:
        monkeypatch.setattr(github_client, "_http", factory)
        result = await sign_in(client) if flow == "web" else await device_poll(client, (await device_start(client))["handle"])
    assert result.status_code == 200
    assert provider.hosts[:-1] == ["127.0.0.1:3101"] * (1 if flow == "web" else 2)
    assert provider.hosts[-1] == ("127.0.0.1:3102" if test_instance else "api.github.com")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_url", [
    "https://github.com",
    "http://127.0.0.1.example.test",
    "http://fixture@127.0.0.1",
    "ftp://127.0.0.1",
    "http://127.0.0.1?fixture=wrong",
    "http://127.0.0.1#fixture",
])
async def test_test_instance_stays_offline_outside_the_fake(web, monkeypatch, provider_url):
    client, _ = web
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(settings, "github_oauth_base_url", provider_url)

    async def no_socket(*_):
        pytest.fail("The test sign-in client attempted a network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_socket)
    assert refusal(await client.post(START, json=START_BODY)) == (503, "signin_misconfigured")
    async with github_signin_http_client(provider_url, settings) as offline:
        with pytest.raises(httpx.ConnectError, match="disabled on a test instance"):
            await offline.get("/user")


def test_ignored_production_api_override_warning_redacts_value(caplog):
    base_url = "http://127.0.0.1:3102/fake-private-path"
    warn_ignored_github_api_base(Settings(github_api_base_url=base_url))
    warn_ignored_github_api_base(Settings(github_api_base_url=base_url, test_instance=True))
    warn_ignored_github_api_base(Settings())
    assert caplog.messages == ["GITHUB_API_BASE_URL is ignored unless TEST_INSTANCE is enabled"]
    assert base_url not in caplog.text


@pytest.mark.asyncio
async def test_loopback_github_signin_ignores_environment_proxy(monkeypatch):
    async def endpoint(status):
        async def respond(reader, writer):
            try:
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
                writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        return await asyncio.start_server(respond, "127.0.0.1", 0)

    async with await endpoint("200 OK") as origin, await endpoint("502 Bad Gateway") as proxy:
        base_url = f"http://127.0.0.1:{origin.sockets[0].getsockname()[1]}"
        proxy_url = f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
        monkeypatch.setenv("http_proxy", proxy_url)
        monkeypatch.setenv("no_proxy", "")

        async with github_signin_http_client(base_url, Settings(test_instance=True)) as client:
            response = await client.get("/user")

    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("test_instance", "port", "status"), [
    (True, 3101, 200),
    (False, 3101, 502),
    (True, 3102, 502),
])
async def test_device_http_verification_is_only_for_configured_test_fake(device, monkeypatch, test_instance, port, status):
    client, provider = device
    monkeypatch.setattr(settings, "test_instance", test_instance)
    monkeypatch.setattr(settings, "github_oauth_base_url", "http://127.0.0.1:3101")
    provider.device_start_body["verification_uri"] = f"http://127.0.0.1:{port}/login/device"
    assert (await client.post(DEVICE_START)).status_code == status


@pytest.mark.asyncio
async def test_device_flow_pending_then_success(device, user_store, tmp_path, caplog, monkeypatch):
    client, provider = device
    monkeypatch.setattr(settings, "user_session_max_hours", 168)
    user_id = await seed_pinned(user_store)
    async with user_store.begin() as db:
        team = await seed_directed_team(db, "device director team", user_id)
    result = await device_start(client)
    assert set(result) == {"user_code", "verification_uri", "handle", "interval", "expires_in"}
    assert result["interval"] == 5
    assert FAKE_DEVICE_CODE not in str(result)
    handle = result["handle"]
    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.handle_sha256 == sha256(handle.encode()).hexdigest()
        assert attempt.device_code == FAKE_DEVICE_CODE
        assert attempt.last_polled_at is None

    provider.exchange_status = 400
    provider.exchange_body = {"error": "authorization_pending"}
    pending = await device_poll(client, handle)
    assert pending.status_code == 202
    assert pending.json() == {"status": "pending"}
    assert pending.headers["cache-control"] == "no-store"
    assert provider.forms == [
        {"client_id": ["fixture-client"], "scope": [""]},
        {
            "client_id": ["fixture-client"], "device_code": [FAKE_DEVICE_CODE],
            "grant_type": ["urn:ietf:params:oauth:grant-type:device_code"],
        },
    ]

    provider.exchange_status, provider.exchange_body = 200, {"access_token": FAKE_ACCESS}
    await advance_device_poll(user_store)
    with caplog.at_level(logging.INFO):
        response = await device_poll(client, handle)
    assert response.status_code == 200
    session = response.json()
    assert session["user"]["user_id"] == user_id
    assert session["user"]["directed_preset_ids"] == [team]
    assert response.headers["cache-control"] == "no-store"
    assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")
    with sqlite3.connect(tmp_path / "users.db") as db:
        dump = "\n".join(db.iterdump())
    for value in (FAKE_ACCESS, FAKE_DEVICE_CODE, FAKE_SECRET, handle, session["session_token"]):
        assert value not in dump and value not in caplog.text
    assert FAKE_ACCESS not in response.text and FAKE_DEVICE_CODE not in response.text
    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.consumed_at is not None and attempt.device_code is None
        stored = await db.scalar(select(UserSession))
        assert stored.client == "device"
        assert stored.token_sha256 == sha256(session["session_token"].encode()).hexdigest()
        assert stored.expires_at - stored.created_at == timedelta(hours=24)
        event = await db.scalar(select(FactoryAuditEvent))
        assert (event.actor_kind, event.actor_user_id, event.sanitized_reason) == ("user", user_id, "client=device")
        assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 1
    sessions = await client.get("/api/v1/auth/sessions", headers={USER_SESSION: session["session_token"]})
    assert sessions.status_code == 200
    assert [entry["client"] for entry in sessions.json()] == ["device"]


@pytest.mark.asyncio
async def test_mobile_device_start_fixes_the_session_client(device, user_store):
    client, provider = device
    await seed_pinned(user_store)

    start = await client.post(DEVICE_START, json={"client": "mobile"})
    assert start.status_code == 200 and start.headers["cache-control"] == "no-store"
    handle = start.json()["handle"]
    provider.exchange_status, provider.exchange_body = 200, {"access_token": FAKE_ACCESS}
    completed = await client.post(DEVICE_POLL, json={"handle": handle, "client": "device"})
    assert completed.status_code == 200 and completed.headers["cache-control"] == "no-store"

    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.consumed_at is not None and attempt.device_code is None
        stored = await db.scalar(select(UserSession))
        assert stored.client == "mobile"
        assert stored.expires_at - stored.created_at == timedelta(days=30)
        assert stored.token_sha256 == sha256(completed.json()["session_token"].encode()).hexdigest()
    sessions = await client.get("/api/v1/auth/sessions", headers={USER_SESSION: completed.json()["session_token"]})
    assert sessions.status_code == 200
    assert [entry["client"] for entry in sessions.json()] == ["mobile"]


async def phone_sign_in(device, body, poll=None):
    """Sign a phone in with this start body. Return what /auth/me says about control."""
    client, provider = device
    started = await client.post(DEVICE_START, json=body)
    assert started.status_code == 200
    provider.exchange_status, provider.exchange_body = 200, {"access_token": FAKE_ACCESS}
    completed = await client.post(DEVICE_POLL, json={"handle": started.json()["handle"], **(poll or {})})
    assert completed.status_code == 200
    me = await client.get(AUTH_ME, headers={USER_SESSION: completed.json()["session_token"]})
    return me.json()["supervisor_control"]


@pytest.mark.asyncio
async def test_control_goes_from_start_to_poll_to_auth_me(device, user_store):
    await seed_pinned(user_store)
    assert await phone_sign_in(device, {"client": "mobile", "supervisor_control": True}) is True
    async with user_store() as db:
        assert await db.scalar(select(SigninAttempt.supervisor_control)) is True
        assert await db.scalar(select(UserSession.supervisor_control)) is True


@pytest.mark.asyncio
async def test_poll_cannot_add_control(device, user_store):
    await seed_pinned(user_store)
    for body in ({"client": "mobile"}, {"client": "mobile", "supervisor_control": False}):
        assert await phone_sign_in(device, body, {"client": "mobile", "supervisor_control": True}) is False


@pytest.mark.asyncio
async def test_old_app_body_still_signs_in(device, user_store):
    await seed_pinned(user_store)
    assert await phone_sign_in(device, {"client": "mobile"}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "answer"), [
    ({"client": "browser", "supervisor_control": True}, (422, "supervisor_control_mobile_only")),
    ({"client": "device", "supervisor_control": True}, (422, "supervisor_control_mobile_only")),
    ({"client": "device", "supervisor_control": False}, (422, "supervisor_control_mobile_only")),
    ({"supervisor_control": True}, (422, "supervisor_control_mobile_only")),
    ({"client": "mobile", "supervisor_control": "true"}, (400, "github_state_invalid")),
    ({"client": "mobile", "supervisor_control": 1}, (400, "github_state_invalid")),
    ({"client": "mobile", "supervisor_control": None}, (400, "github_state_invalid")),
])
async def test_browser_client_cannot_ask_for_control(device, user_store, body, answer):
    client, provider = device
    response = await client.post(DEVICE_START, json=body)
    assert refusal(response) == answer and response.headers["cache-control"] == "no-store"
    assert provider.calls == []
    user_id = await seed_pinned(user_store)
    async with user_store() as db:
        for kind in ("browser", "device"):
            with pytest.raises(ValueError, match="Only a mobile session"):
                await create_session(db, user_id, kind, None, supervisor_control=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b'{"client":"synthetic-invalid-client"}', b'synthetic-invalid-json'])
async def test_device_start_rejects_invalid_input_without_echoing_it(device, body):
    client, provider = device
    response = await client.post(DEVICE_START, content=body)
    assert refusal(response) == (400, "github_state_invalid")
    assert response.headers["cache-control"] == "no-store"
    assert "synthetic-invalid" not in response.text
    assert provider.calls == []


@pytest.mark.asyncio
async def test_device_start_applies_the_rate_limit_before_reading(monkeypatch):
    limiter = github_device_signin.SigninStartLimiter(per_minute=0, per_hour=0)
    monkeypatch.setattr(github_device_signin, "_start_limiter", limiter)

    async def receive():
        pytest.fail("The rate-limited request must not read the body")

    request = Request({"type": "http", "client": ("192.0.2.1", 123)}, receive)
    with pytest.raises(HTTPException) as raised:
        await auth_github_device.start(request, None)
    assert raised.value.status_code == 429
    assert raised.value.detail == "too_many_signin_attempts"
    assert raised.value.headers == {"Cache-Control": "no-store"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra_bytes", "status"), [(0, 200), (1, 413)])
async def test_device_start_caps_streamed_body(device, user_store, monkeypatch, extra_bytes, status):
    client, provider = device
    assert auth_github_device._DEVICE_START_MAX_BYTES == 1024
    limit = 32
    monkeypatch.setattr(auth_github_device, "_DEVICE_START_MAX_BYTES", limit)
    payload = b'{"client":"mobile"}'

    async def chunks():
        yield payload
        yield b" " * (limit - len(payload) + extra_bytes)
        if extra_bytes:
            pytest.fail("The handler must stop receiving at the body limit")

    response = await client.post(DEVICE_START, content=chunks())
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    async with user_store() as db:
        stored_client = await db.scalar(select(SigninAttempt.flow))
    if extra_bytes:
        assert refusal(response) == (413, "github_state_invalid")
        assert provider.calls == [] and stored_client is None
    else:
        assert provider.calls == [("POST", "/login/device/code")]
        assert stored_client == "mobile"


@pytest.mark.asyncio
async def test_device_poll_too_fast_is_slow_down(device, user_store):
    client, provider = device
    handle = (await device_start(client))["handle"]
    provider.exchange_body = {"error": "authorization_pending"}
    assert (await device_poll(client, handle)).status_code == 202
    assert refusal(await device_poll(client, handle)) == (429, "slow_down")
    assert [path for _, path in provider.calls] == ["/login/device/code", "/login/oauth/access_token"]
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_device_handle_cannot_complete_web_flow(device):
    client, provider = device
    handle = (await device_start(client))["handle"]
    state = (await start(client))["state"]
    assert refusal(await complete(client, handle)) == (400, "github_state_invalid")
    assert refusal(await device_poll(client, state)) == (400, "github_state_invalid")
    assert provider.calls == [("POST", "/login/device/code")]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,raised", [(15, 15), (None, 10), (5, 10), (3, 10)])
async def test_github_device_slow_down_raises_the_interval(device, user_store, interval, raised):
    client, provider = device
    handle = (await device_start(client))["handle"]
    provider.exchange_status = 400
    provider.exchange_body = {"error": "slow_down"}
    if interval is not None:
        provider.exchange_body["interval"] = interval
    response = await device_poll(client, handle)
    assert response.status_code == 202
    assert response.json() == {"status": "slow_down", "interval_seconds": raised}
    await advance_device_poll(user_store, raised - 1)
    assert refusal(await device_poll(client, handle)) == (429, "slow_down")
    assert len(provider.calls) == 2
    await advance_device_poll(user_store, raised)
    provider.exchange_body = {"error": "authorization_pending"}
    assert (await device_poll(client, handle)).json() == {"status": "pending"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status", "code"), [
    ("expired_token", 410, "expired_token"),
    ("access_denied", 403, "access_denied"),
    ("device_flow_disabled", 503, "signin_misconfigured"),
    ("incorrect_client_credentials", 503, "signin_misconfigured"),
    ("unsupported_grant_type", 503, "signin_misconfigured"),
    ("bad_verification_code", 400, "github_code_invalid"),
])
@pytest.mark.parametrize("github_status", [200, 400])
async def test_github_device_terminal_reply_consumes_attempt(device, user_store, error, status, code, github_status):
    client, provider = device
    handle = (await device_start(client))["handle"]
    provider.exchange_status = github_status
    provider.exchange_body = {"error": error, "error_description": FAKE_DEVICE_CODE}
    response = await device_poll(client, handle)
    assert refusal(response) == (status, code)
    assert FAKE_DEVICE_CODE not in response.text
    if error != code:
        assert error not in response.text
    assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")
    assert len(provider.calls) == 2
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        assert event.sanitized_reason == (f"client=device {code}" if code == error else f"client=device {code}: {error}")
        assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 1
        assert await db.scalar(select(UserSession.id)) is None
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.consumed_at is not None and attempt.device_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [
    (None, None), (200, None), (400, {"error": FAKE_ACCESS}), (503, {"error": FAKE_ACCESS}),
])
async def test_github_device_unavailable_is_sanitized_and_can_retry(device, user_store, status, body, caplog):
    client, provider = device
    handle = (await device_start(client))["handle"]
    provider.exchange_status, provider.exchange_body = status, body
    with caplog.at_level(logging.INFO):
        response = await device_poll(client, handle)
    assert refusal(response) == (502, "github_unavailable")
    assert FAKE_ACCESS not in response.text and FAKE_ACCESS not in caplog.text
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        assert event.sanitized_reason == "client=device github_unavailable"
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.consumed_at is None and attempt.device_code == FAKE_DEVICE_CODE
    await advance_device_poll(user_store)
    provider.exchange_status, provider.exchange_body = 200, {"error": "authorization_pending"}
    assert (await device_poll(client, handle)).json() == {"status": "pending"}


@pytest.mark.asyncio
@pytest.mark.parametrize("github_status", [200, 400])
async def test_github_device_start_disabled_is_audited_without_retaining_reservation(device, user_store, github_status):
    client, provider = device
    provider.device_start_status = github_status
    provider.device_start_body = {"error": "device_flow_disabled", "error_description": FAKE_DEVICE_CODE}
    response = await client.post(DEVICE_START)
    assert refusal(response) == (503, "signin_misconfigured")
    assert "device_flow_disabled" not in response.text
    assert FAKE_DEVICE_CODE not in response.text
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        assert event.sanitized_reason == "client=device signin_misconfigured: device_flow_disabled"
        assert await db.scalar(select(SigninAttempt.id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", [
    "http://oauth.test/login/device",
    "https://synthetic-user@oauth.test/login/device",
    "https:///login/device",
    "https://[::1/login/device",
])
async def test_device_start_refuses_unsafe_verification_uri(device, user_store, uri):
    client, provider = device
    provider.device_start_body["verification_uri"] = uri
    response = await client.post(DEVICE_START)
    assert refusal(response) == (502, "github_unavailable")
    assert uri not in response.text and FAKE_DEVICE_CODE not in response.text
    async with user_store() as db:
        assert await db.scalar(select(SigninAttempt.id)) is None
        event = await db.scalar(select(FactoryAuditEvent))
        assert event.sanitized_reason == "client=device github_unavailable"


@pytest.mark.asyncio
async def test_device_invalid_local_handles_are_not_exchanged_or_audited(device, user_store):
    client, provider = device
    handle = (await device_start(client))["handle"]
    now = github_device_signin._utc_now()
    async with user_store.begin() as db:
        await db.execute(update(SigninAttempt).values(expires_at=now - timedelta(seconds=1)))
        db.add(SigninAttempt(
            handle_sha256=sha256(("w" * 43).encode()).hexdigest(), flow="web",
            interval_seconds=5, device_code=FAKE_DEVICE_CODE, created_at=now,
            expires_at=now + timedelta(minutes=15),
        ))
    for invalid in (handle, "x" * 43, "w" * 43, {"secret": FAKE_DEVICE_CODE}):
        result = await device_poll(client, invalid)
        assert refusal(result) == (400, "github_state_invalid")
        assert FAKE_DEVICE_CODE not in result.text
    assert provider.calls == [("POST", "/login/device/code")]
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_device_rejects_malformed_handles_before_lookup(device, monkeypatch):
    client, provider = device

    async def unexpected_lookup(*_args):
        pytest.fail("Malformed device handle reached storage")

    monkeypatch.setattr(github_device_signin, "_claim_poll", unexpected_lookup)
    response = await client.post(DEVICE_POLL, content=b'{"handle": "not-closed')
    assert refusal(response) == (400, "github_state_invalid")
    for malformed in ("abc..xyz", "é" * 43, {"secret": FAKE_DEVICE_CODE}):
        response = await device_poll(client, malformed)
        assert refusal(response) == (400, "github_state_invalid")
        assert FAKE_DEVICE_CODE not in response.text
    assert provider.calls == []


@pytest.mark.asyncio
async def test_device_requires_opt_in_and_signin_settings(web, user_store, monkeypatch):
    client, provider = web
    status_path = "/api/v1/auth/status"
    status = (await client.get(status_path)).json()
    instance_id = status["instance_id"]
    expected = {"signin_enabled": True, "device_flow_enabled": False, "instance_id": instance_id,
                "github_signin_available": True, "remembered_sessions": True, "local_signin_available": False}
    assert status == expected
    assert refusal(await client.post(DEVICE_START)) == (404, "signin_not_configured")
    assert refusal(await device_poll(client, "x" * 43)) == (404, "signin_not_configured")
    monkeypatch.setattr(settings, "github_device_flow_enabled", True)
    assert (await client.get(status_path)).json() == expected | {"device_flow_enabled": True}
    monkeypatch.setattr(settings, "github_oauth_client_secret", "")
    assert (await client.get(status_path)).json() == expected | {"github_signin_available": False}
    assert refusal(await client.post(DEVICE_START)) == (404, "signin_not_configured")
    assert refusal(await device_poll(client, "x" * 43)) == (404, "signin_not_configured")
    assert provider.calls == []
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_device_start_limits_minute_and_hour_per_address(device, user_store, monkeypatch):
    client, provider = device
    tick = 60.0
    monkeypatch.setattr(github_device_signin, "monotonic", lambda: tick)
    for _ in range(6):
        for _ in range(5):
            await device_start(client)
        assert refusal(await client.post(DEVICE_START)) == (429, "too_many_signin_attempts")
        tick += 60
    for _ in range(3):
        await device_start(client)
    assert refusal(await client.post(DEVICE_START)) == (429, "too_many_signin_attempts")
    assert len(provider.calls) == 33
    second_transport = httpx.ASGITransport(app=client._transport.app, client=("192.0.2.1", 1))
    async with httpx.AsyncClient(transport=second_transport, base_url="http://test") as second:
        await device_start(second)
    assert len(provider.calls) == 34
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_device_poll_limit_allows_normal_polling_and_refuses_a_burst(device, user_store, monkeypatch):  # noqa: F811
    # #2280: polling at GitHub's 5-second interval for 10 minutes stays under the per-address limit;
    # a burst does not.
    client, provider = device
    provider.exchange_body = {"error": "authorization_pending"}
    tick = 60.0
    monkeypatch.setattr(github_device_signin, "monotonic", lambda: tick)
    handle = (await device_start(client))["handle"]
    for _ in range(120):
        tick += 5
        await advance_device_poll(user_store)
        assert (await device_poll(client, handle)).status_code == 202
    unknown = "u" * 43
    tick += 60  # a quiet minute refills the burst allowance
    for _ in range(30):
        assert refusal(await device_poll(client, unknown)) == (400, "github_state_invalid")
    assert refusal(await device_poll(client, unknown)) == (429, "too_many_signin_attempts")
    assert provider.calls.count(("POST", "/login/oauth/access_token")) == 120


@pytest.mark.asyncio
async def test_device_poll_refuses_an_unknown_handle_before_the_write_lock(device, user_store, monkeypatch):  # noqa: F811
    # #2280: an unknown, used or expired handle never takes the factory write lock.
    client, provider = device
    handle = (await device_start(client))["handle"]
    async with user_store.begin() as db:
        await db.execute(update(SigninAttempt).values(expires_at=github_device_signin._utc_now() - timedelta(seconds=1)))

    async def unexpected_lock(*_args):
        pytest.fail("A device poll took the write lock before its handle was valid")

    monkeypatch.setattr(github_device_signin, "serialize_policy_write", unexpected_lock)
    for invalid in (handle, "u" * 43):
        assert refusal(await device_poll(client, invalid)) == (400, "github_state_invalid")
    assert provider.calls == [("POST", "/login/device/code")]


@pytest.mark.asyncio
async def test_device_poll_settles_the_attempt_after_an_unexpected_error(device, user_store, monkeypatch):  # noqa: F811
    # #2280: an error that is not a sign-in refusal still settles the claim, so the next poll proceeds.
    client, provider = device
    provider.exchange_body = {"error": "authorization_pending"}
    handle = (await device_start(client))["handle"]
    real_poll = github_device_signin._poll_github

    async def failing_poll(*_args):
        raise RuntimeError("synthetic unexpected failure")

    monkeypatch.setattr(github_device_signin, "_poll_github", failing_poll)
    with pytest.raises(RuntimeError):
        await device_poll(client, handle)
    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert (attempt.device_code, attempt.consumed_at) == (FAKE_DEVICE_CODE, None)
    monkeypatch.setattr(github_device_signin, "_poll_github", real_poll)
    await advance_device_poll(user_store)
    assert (await device_poll(client, handle)).status_code == 202
    assert ("POST", "/login/oauth/access_token") in provider.calls


async def assert_cancelled_attempt_settled(client, store, handle):
    async with store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.device_code is None and attempt.consumed_at is not None
    await advance_device_poll(store)
    assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")


@pytest.mark.asyncio
async def test_device_poll_cancelled_at_github_ends_the_attempt_and_frees_capacity(device, user_store):  # noqa: F811
    # #2280: GitHub may have granted the code, so a cancelled poll ends the attempt and stops counting toward the cap.
    client, provider = device
    provider.exchange_body = {"error": "authorization_pending"}
    handle = (await device_start(client))["handle"]
    now = github_device_signin._utc_now()
    async with user_store.begin() as db:
        for index in range(github_device_signin._MAX_ATTEMPTS - 1):
            db.add(SigninAttempt(
                handle_sha256=sha256(f"live-{index}".encode()).hexdigest(), flow="device",
                created_at=now, expires_at=now + timedelta(minutes=15),
            ))
    provider.pause_poll = True
    async with user_store() as db:
        poll = asyncio.create_task(github_device_signin.poll_device_signin(db, handle, None))
        await asyncio.wait_for(provider.entered.wait(), 5)
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt).where(
            SigninAttempt.handle_sha256 == sha256(handle.encode()).hexdigest(),
        ))
        assert attempt.device_code is None and attempt.consumed_at is not None
    assert (await client.post(DEVICE_START)).status_code == 200
    await advance_device_poll(user_store)
    assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")
    assert provider.calls.count(("POST", "/login/oauth/access_token")) == 1


@pytest.mark.asyncio
async def test_device_poll_cancelled_after_the_token_ends_the_attempt(device, user_store, monkeypatch):  # noqa: F811
    client, provider = device
    handle = (await device_start(client))["handle"]
    admitting = asyncio.Event()

    async def stalled_admission(*_args, **_options):
        admitting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(github_device_signin, "complete_signin", stalled_admission)
    async with user_store() as db:
        poll = asyncio.create_task(github_device_signin.poll_device_signin(db, handle, None))
        await asyncio.wait_for(admitting.wait(), 5)
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
    await assert_cancelled_attempt_settled(client, user_store, handle)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "unexpected"])
async def test_device_poll_error_settlement_finishes_when_cancelled(device, user_store, monkeypatch, failure):  # noqa: F811
    # #2297: a cancellation during a failed poll's settlement still settles it, keeping the retry
    # code (and the refusal audit), and the cancellation propagates.
    client, provider = device
    handle = (await device_start(client))["handle"]
    real_poll, real_settle = github_device_signin._poll_github, github_device_signin._settle_poll
    if failure == "refused":
        provider.exchange_status, provider.exchange_body = 503, None
    else:
        async def failing_poll(*_args):
            raise RuntimeError("synthetic unexpected failure")
        monkeypatch.setattr(github_device_signin, "_poll_github", failing_poll)
    settling, release = asyncio.Event(), asyncio.Event()

    async def slow_settle(*args):
        settling.set()
        await release.wait()
        return await real_settle(*args)

    monkeypatch.setattr(github_device_signin, "_settle_poll", slow_settle)
    async with user_store() as db:
        poll = asyncio.create_task(github_device_signin.poll_device_signin(db, handle, None))
        await asyncio.wait_for(settling.wait(), 5)
        poll.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(poll, 5)
    async with user_store() as db:
        attempt = await db.scalar(select(SigninAttempt))
        assert (attempt.device_code, attempt.consumed_at) == (FAKE_DEVICE_CODE, None)
        event = await db.scalar(select(FactoryAuditEvent))
        assert (event.sanitized_reason if event else None) == (
            "client=device github_unavailable" if failure == "refused" else None
        )
    monkeypatch.setattr(github_device_signin, "_poll_github", real_poll)
    monkeypatch.setattr(github_device_signin, "_settle_poll", real_settle)
    await advance_device_poll(user_store)
    provider.exchange_status, provider.exchange_body = 200, {"error": "authorization_pending"}
    assert (await device_poll(client, handle)).json() == {"status": "pending"}


@pytest.mark.asyncio
async def test_device_poll_settlement_survives_a_second_cancellation(device, user_store, monkeypatch):  # noqa: F811
    client, provider = device
    provider.exchange_body = {"error": "authorization_pending"}
    handle = (await device_start(client))["handle"]
    settling, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_settle = github_device_signin._settle_poll

    async def slow_settle(*args):
        settling.set()
        await release.wait()
        result = await real_settle(*args)
        settled.set()
        return result

    monkeypatch.setattr(github_device_signin, "_settle_poll", slow_settle)
    provider.pause_poll = True
    async with user_store() as db:
        poll = asyncio.create_task(github_device_signin.poll_device_signin(db, handle, None))
        await asyncio.wait_for(provider.entered.wait(), 5)
        poll.cancel()
        await asyncio.wait_for(settling.wait(), 5)
        poll.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(poll, 5)
        await asyncio.wait_for(settled.wait(), 5)
    monkeypatch.setattr(github_device_signin, "_settle_poll", real_settle)
    await assert_cancelled_attempt_settled(client, user_store, handle)


@pytest.mark.asyncio
async def test_device_factory_limit_counts_reservations_and_sweeps_expiry(device, user_store):
    client, provider = device
    now = github_device_signin._utc_now()
    async with user_store.begin() as db:
        for index in range(201):
            db.add(SigninAttempt(
                handle_sha256=sha256(str(index).encode()).hexdigest(), flow="device",
                created_at=now - timedelta(minutes=10),
                expires_at=now + timedelta(minutes=-1 if index == 199 else 15),
                consumed_at=now if index == 200 else None,
            ))
    provider.pause_start = True
    start_in_flight = asyncio.create_task(device_start(client))
    try:
        await asyncio.wait_for(provider.entered.wait(), 5)
        second = await asyncio.wait_for(client.post(DEVICE_START), 5)
        assert refusal(second) == (429, "too_many_signin_attempts")
        assert provider.calls == [("POST", "/login/device/code")]
    finally:
        provider.resume.set()
        await start_in_flight
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None
        assert await db.scalar(select(SigninAttempt.id).where(SigninAttempt.expires_at <= now)) is None


@pytest.mark.asyncio
async def test_only_one_device_poll_can_exchange_the_code(device, user_store):
    client, provider = device
    await seed_pinned(user_store)
    handle = (await device_start(client))["handle"]
    provider.pause_poll = True
    first = asyncio.create_task(device_poll(client, handle))
    try:
        await asyncio.wait_for(provider.entered.wait(), 5)
        await advance_device_poll(user_store)
        second = await asyncio.wait_for(device_poll(client, handle), 5)
        assert refusal(second) == (429, "slow_down")
        assert len(provider.calls) == 2
    finally:
        provider.resume.set()
        response = await first
    assert response.status_code == 200
    assert provider.calls.count(("GET", "/user")) == 1
    async with user_store() as db:
        assert await db.scalar(select(func.count()).select_from(UserSession)) == 1


@pytest.mark.asyncio
async def test_device_expiry_during_provider_poll_cannot_issue_session(device, user_store):
    client, provider = device
    await seed_pinned(user_store)
    handle = (await device_start(client))["handle"]
    provider.pause_poll = True
    poll = asyncio.create_task(device_poll(client, handle))
    try:
        await asyncio.wait_for(provider.entered.wait(), 5)
        async with user_store.begin() as db:
            await db.execute(update(SigninAttempt).values(expires_at=github_device_signin._utc_now()))
    finally:
        provider.resume.set()
        response = await poll
    assert refusal(response) == (400, "github_state_invalid")
    async with user_store() as db:
        assert await db.scalar(select(UserSession.id)) is None
        event = await db.scalar(select(FactoryAuditEvent))
        assert event.action_outcome == "rejected"


@pytest.mark.asyncio
async def test_device_admission_requires_pinned_identity_and_consumes_attempt(device, user_store):
    client, provider = device
    await seed_pinned(user_store, user_id=52)
    handle = (await device_start(client))["handle"]
    result = await device_poll(client, handle)
    assert refusal(result) == (403, "not_admitted")
    assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")
    assert provider.calls.count(("GET", "/user")) == 1
    async with user_store() as db:
        assert await db.scalar(select(UserSession.id)) is None
        user = await db.scalar(select(FactoryUser))
        assert user.github_user_id == 52 and user.last_signed_in_at is None
        attempt = await db.scalar(select(SigninAttempt))
        assert attempt.consumed_at is not None and attempt.device_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("old_switch", [None, "", "true", FAKE_SECRET])
async def test_startup_warns_only_about_a_retired_setting(monkeypatch, caplog, old_switch):
    from app import main

    class StopStartup(Exception):
        pass

    async def stop_before_database_access():
        raise StopStartup

    # GitHub sign-in that is not finished is not a reason for a warning: local sign-in works.
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", FAKE_SECRET)
    monkeypatch.setattr(settings, "signin_required", old_switch)
    monkeypatch.setattr(main, "init_db", stop_before_database_access)

    with caplog.at_level(logging.DEBUG), pytest.raises(StopStartup):
        async with main.lifespan(main.app):
            pytest.fail("The startup fixture must stop before database access")

    warnings = [record.getMessage() for record in caplog.records
                if record.name == main.__name__ and record.levelno >= logging.WARNING]
    named = ["SIGNIN_REQUIRED is no longer used. Remove it from the settings."]
    assert warnings == (named if old_switch is not None else [])
    shown = FAKE_SECRET in caplog.text
    assert not shown


@pytest.mark.asyncio
async def test_web_routes_404_without_github_settings(user_store):
    with gated_app(user_store) as app:
        async with anonymous(app) as client:
            for path in (START, COMPLETE):
                assert refusal(await client.post(path, json={})) == (404, "signin_not_configured")
            assert refusal(await client.get(f"{USERS}/github/fixture-member")) == (401, "signin_required")


@pytest.mark.asyncio
async def test_pkce_verifier_sent_on_exchange(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    async with user_store.begin() as db:
        team = await seed_directed_team(db, "browser director team", user_id)
    payload = await start(client, select_account=True)
    query = parse_qs(urlsplit(payload["authorize_url"]).query, keep_blank_values=True)
    assert query == {
        "client_id": ["fixture-client"], "redirect_uri": ["https://factory.test/auth/callback"],
        "scope": [""], "state": [payload["state"]], "code_challenge": [CHALLENGE],
        "code_challenge_method": ["S256"], "prompt": ["select_account"],
    }
    response = await complete(client, payload["state"])
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["user"]["user_id"] == user_id
    assert response.json()["user"]["directed_preset_ids"] == [team]
    assert provider.forms[0]["code_verifier"] == [VERIFIER]
    assert provider.calls == [("POST", "/login/oauth/access_token"), ("GET", "/user")]


@pytest.mark.asyncio
async def test_state_single_use(web, user_store):
    # #2280: a used state is refused before any GitHub exchange, and of two concurrent completions only one runs.
    client, provider = web
    await seed_pinned(user_store)
    state = (await start(client))["state"]
    assert (await complete(client, state)).status_code == 200
    assert refusal(await complete(client, state, code="synthetic-replayed-code")) == (400, "github_state_invalid")
    racing = (await start(client))["state"]
    first, second = await asyncio.gather(
        complete(client, racing, code="synthetic-race-a"), complete(client, racing, code="synthetic-race-b"),
    )
    assert sorted(response.status_code for response in (first, second)) == [200, 400]
    assert provider.calls.count(("POST", "/login/oauth/access_token")) == 2
    assert provider.calls.count(("GET", "/user")) == 2
    async with user_store() as db:
        assert len((await db.scalars(select(UserSession.id))).all()) == 2
        assert await db.scalar(select(FactoryAuditEvent.id).where(FactoryAuditEvent.action_outcome == "rejected")) is None


@pytest.mark.asyncio
async def test_state_cannot_be_consumed_after_expiry_even_if_verified_before(web, user_store, monkeypatch):  # noqa: F811
    # #2280: a state verified just before expiry but consumed after it is refused, including a replay whose
    # recorded use another request's cleanup removed while it waited for the lock, so one state exchanges once.
    client, provider = web
    await seed_pinned(user_store)
    clock = [float(int(real_time()))]

    class FakeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock[0], tz)

    monkeypatch.setattr(github_signin, "time", lambda: clock[0])
    monkeypatch.setattr(github_signin, "datetime", FakeClock)
    real_lock = github_signin.serialize_policy_write
    expiry_during_lock = []

    async def lock_after_expiry(db):
        # Another request's cleanup commits after expiry while this consumption waits for the lock.
        if expiry_during_lock:
            clock[0] = expiry_during_lock.pop()
            async with user_store.begin() as other:
                await other.execute(delete(SigninAttempt).where(
                    SigninAttempt.expires_at <= datetime.fromtimestamp(clock[0], UTC).replace(tzinfo=None),
                ))
        await real_lock(db)

    monkeypatch.setattr(github_signin, "serialize_policy_write", lock_after_expiry)
    used, fresh = (await start(client))["state"], (await start(client))["state"]
    expires = clock[0] + github_signin._STATE_TTL_SECONDS
    assert (await complete(client, used)).status_code == 200
    exchanges = provider.calls.count(("POST", "/login/oauth/access_token"))
    for state in (used, fresh):
        clock[0] = expires - 1
        expiry_during_lock.append(expires + 1)
        assert refusal(await complete(client, state, code="synthetic-late-code")) == (400, "github_state_invalid")
        assert not expiry_during_lock
    assert provider.calls.count(("POST", "/login/oauth/access_token")) == exchanges


@pytest.mark.asyncio
async def test_state_expired(web, monkeypatch):
    client, provider = web
    monkeypatch.setattr(github_signin, "time", lambda: 1000)
    state = (await start(client))["state"]
    monkeypatch.setattr(github_signin, "time", lambda: 1600)
    assert refusal(await complete(client, state)) == (400, "github_state_invalid")
    assert not provider.calls


@pytest.mark.asyncio
async def test_state_and_verifier_are_validated_before_exchange(web, user_store):  # noqa: F811
    client, provider = web
    state = (await start(client))["state"]
    prefix, signature = state.split(".")
    invalid = prefix + "." + ("x" if signature[0] != "x" else "y") + signature[1:]
    assert refusal(await complete(client, invalid)) == (400, "github_state_invalid")
    assert refusal(await complete(client, state, verifier="w" * 43)) == (400, "github_state_invalid")
    assert not provider.calls
    # #2280: a forged or mismatched state writes no audit row.
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_web_complete_is_rate_limited_per_address_before_any_work(web, user_store, monkeypatch):  # noqa: F811
    # #2280: the anonymous completion endpoint shares the start limiter's budget per address.
    client, provider = web
    tick = 60.0
    monkeypatch.setattr(github_device_signin, "monotonic", lambda: tick)
    for _ in range(5):
        assert refusal(await complete(client, "forged.state")) == (400, "github_state_invalid")
    assert refusal(await complete(client, "forged.state")) == (429, "too_many_signin_attempts")
    assert refusal(await client.post(COMPLETE, content=b"not json")) == (429, "too_many_signin_attempts")
    second_transport = httpx.ASGITransport(app=client._transport.app, client=("192.0.2.1", 1))
    async with httpx.AsyncClient(transport=second_transport, base_url="http://test") as second:
        assert refusal(await complete(second, "forged.state")) == (400, "github_state_invalid")
    assert not provider.calls
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_malformed_code_is_refused_without_echo_or_provider_call(web, user_store, caplog):
    client, provider = web
    response = await client.post(COMPLETE, json={"code": [FAKE_CODE]})
    assert refusal(response) == (400, "github_code_invalid")
    assert FAKE_CODE not in response.text and FAKE_CODE not in caplog.text
    assert not provider.calls
    # #2280: a request refused before its state validates writes no audit row.
    async with user_store() as db:
        assert await db.scalar(select(FactoryAuditEvent.id)) is None


@pytest.mark.asyncio
async def test_unknown_login_not_admitted_and_nothing_stored(web, user_store):
    client, _ = web
    assert refusal(await sign_in(client)) == (403, "not_admitted")
    async with user_store() as db:
        assert await db.scalar(select(FactoryUser.id)) is None
        assert await db.scalar(select(UserSession.id)) is None
        event = await db.scalar(select(FactoryAuditEvent))
        assert (event.actor_kind, event.actor_user_id, event.sanitized_reason) == ("anonymous", None, "not_admitted")


@pytest.mark.asyncio
async def test_login_renamed_and_taken_over_not_admitted(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    provider.signed_in_user = profile(52)
    assert refusal(await sign_in(client)) == (403, "not_admitted")
    async with user_store() as db:
        assert (await db.get(FactoryUser, user_id)).github_user_id == 51
        assert await db.scalar(select(UserSession.id)) is None


@pytest.mark.asyncio
async def test_signin_refreshes_login(web, admin_client, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    provider.signed_in_user = profile(51, "renamed-member")
    result = await sign_in(client)
    assert result.json()["user"]["github_login"] == "renamed-member"
    async with user_store() as db:
        assert (await db.get(FactoryUser, user_id)).github_login == "renamed-member"
    provider.logins["fixture-member"] = profile(52)
    response = await admin_client.post(USERS, json={
        "github_login": "fixture-member", "github_user_id": 52, "role": "member",
    })
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_signin_with_login_held_by_another_user_keeps_aliases(web, user_store):
    client, provider = web
    pinned_id = await seed_pinned(user_store, login="old-member", user_id=51)
    holder_id = await seed_pinned(user_store, login="Held-Member", user_id=52)
    provider.signed_in_user = profile(51, "held-member")

    result = await sign_in(client)
    assert result.status_code == 200
    assert result.json()["user"]["user_id"] == pinned_id
    assert result.json()["user"]["github_login"] == "old-member"

    async with user_store() as db:
        pinned = await db.get(FactoryUser, pinned_id)
        holder = await db.get(FactoryUser, holder_id)
        assert (pinned.github_login, pinned.github_user_id) == ("old-member", 51)
        assert (holder.github_login, holder.github_user_id) == ("Held-Member", 52)
        assert pinned.last_signed_in_at is not None and holder.last_signed_in_at is None
        conflict = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "github_login_conflict",
        ))).one()
        assert conflict.actor_user_id == pinned_id
        assert f"user {holder_id}" in conflict.sanitized_reason
        assert "held-member" in conflict.sanitized_reason


@pytest.mark.asyncio
async def test_web_flow_binds_existing_legacy_login_once(web, user_store):
    client, _ = web
    async with user_store.begin() as db:  # An upgraded database can hold a user without a GitHub ID.
        legacy = await seed_user(db, "Fixture-Member")
    assert legacy.github_user_id is None
    result = await sign_in(client)
    assert result.json()["user"]["user_id"] == legacy.id
    async with user_store() as db:
        assert (await db.get(FactoryUser, legacy.id)).github_user_id == 51


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upstream", "body", "expected"),
    [
        (200, {"error": "bad_verification_code"}, (400, "github_code_invalid")),
        (200, {"error": "incorrect_client_credentials"}, (503, "signin_misconfigured")),
        (200, {"error": "redirect_uri_mismatch"}, (503, "signin_misconfigured")),
        (200, {"error": "unsupported_grant_type"}, (503, "signin_misconfigured")),
        (503, {"error": "synthetic-upstream-detail"}, (502, "github_unavailable")),
        (400, {"error": "invalid_grant"}, (400, "github_code_invalid")),  # #2185: a PKCE mismatch
        (400, {"error": "synthetic-upstream-detail"}, (502, "github_unavailable")),
    ],
)
async def test_github_error_is_502_without_detail(web, user_store, upstream, body, expected):
    client, provider = web
    provider.exchange_status, provider.exchange_body = upstream, body
    result = await sign_in(client)
    assert refusal(result) == expected
    assert body["error"] not in result.text
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        if expected[1] != "github_unavailable":
            assert body["error"] in event.sanitized_reason
        else:
            assert event.sanitized_reason == "github_unavailable"
        assert await db.scalar(select(UserSession.id)) is None
    assert provider.calls == [("POST", "/login/oauth/access_token")]


@pytest.mark.asyncio
async def test_access_token_never_stored_or_logged(web, user_store, tmp_path, caplog):
    client, _ = web
    user_id = await seed_pinned(user_store)
    with caplog.at_level(logging.INFO):
        response = await sign_in(client)
    token = response.json()["session_token"]
    with sqlite3.connect(tmp_path / "users.db") as db:
        dump = "\n".join(db.iterdump())
    for private in (FAKE_ACCESS, FAKE_CODE, FAKE_SECRET, VERIFIER):
        assert private not in response.text
        assert private not in caplog.text
        assert private not in dump
    assert token not in dump and token not in caplog.text
    async with user_store() as db:
        session = await db.scalar(select(UserSession))
        event = await db.scalar(select(FactoryAuditEvent))
        assert session.token_sha256 == sha256(token.encode()).hexdigest()
        assert (event.actor_kind, event.actor_user_id) == ("user", user_id)


def test_callback_query_not_logged(caplog):
    from app.main import CallbackAccessLogFilter

    logger = logging.getLogger("uvicorn.access")
    log_filter = CallbackAccessLogFilter()
    logger.addFilter(log_filter)
    try:
        with caplog.at_level(logging.INFO, logger.name):
            logger.info('%s - "%s %s HTTP/%s" %d', "fixture", "GET", f"/auth/callback?code={FAKE_CODE}", "1.1", 200)
            logger.info('%s - "%s %s HTTP/%s" %d', "fixture", "GET", "/other?visible=1", "1.1", 200)
    finally:
        logger.removeFilter(log_filter)
    assert "GET /auth/callback HTTP" in caplog.text and FAKE_CODE not in caplog.text
    assert "/other?visible=1" in caplog.text


@pytest.mark.asyncio
async def test_add_user_pins_numeric_id(web, admin_client, user_store):
    preview = await admin_client.get(f"{USERS}/github/fixture-member")
    assert preview.json() == {
        "github_user_id": 51, "login": "fixture-member", "name": "Fixture Member",
        "avatar_url": "https://avatars.test/fixture", "created_at": "2024-01-02T03:04:05Z",
    }
    assert await listed_logins(user_store, admin_client) == []
    added = await admin_client.post(USERS, json={
        "github_login": "Fixture-Member", "github_user_id": 51, "role": "member",
    })
    assert added.status_code == 201
    assert (added.json()["github_user_id"], added.json()["display_name"]) == (51, "Fixture Member")
    assert added.json()["github_avatar_url"] == preview.json()["avatar_url"]


@pytest.mark.asyncio
async def test_add_user_refuses_changed_identity(web, admin_client, user_store):
    _, provider = web
    provider.logins["fixture-member"] = profile(52)
    payload = {"github_login": "fixture-member", "github_user_id": 51, "role": "member"}
    assert refusal(await admin_client.post(USERS, json=payload)) == (409, "github_identity_changed")
    assert refusal(await admin_client.post(USERS, json=payload | {"github_login": "missing"})) == (
        404, "github_login_not_found",
    )
    assert await listed_logins(user_store, admin_client) == []


@pytest.mark.asyncio
async def test_user_and_bootstrap_writes_require_preview_id_before_lookup(web, admin_client):
    client, provider = web
    payload = {"github_login": "fixture-member"}
    for result in (await admin_client.post(USERS, json=payload | {"role": "member"}),
                   await client.post(CLAIM, headers=OPERATOR, json=payload)):
        assert refusal(result) == (422, "github_user_id_required")
    assert not provider.calls


@pytest.mark.asyncio
async def test_readd_removed_user_revives_row(web, admin_client, user_store):
    client, _ = web
    user_id = await seed_pinned(user_store)
    token = (await sign_in(client)).json()["session_token"]
    assert (await admin_client.delete(f"{USERS}/{user_id}")).status_code == 204
    assert refusal(await sign_in(client, code="synthetic-removed-user-code")) == (403, "not_admitted")
    result = await admin_client.post(USERS, json={
        "github_login": "fixture-member", "github_user_id": 51, "role": "admin",
    })
    assert result.status_code == 201
    assert (result.json()["id"], result.json()["removed_at"], result.json()["role"]) == (user_id, None, "admin")
    assert refusal(await client.get(AUTH_ME, headers={USER_SESSION: token})) == (401, "user_session_invalid")


@pytest.mark.asyncio
async def test_login_case_insensitive_unique(web, admin_client):
    _, provider = web
    payload = {"github_login": "fixture-member", "github_user_id": 51, "role": "member"}
    assert (await admin_client.post(USERS, json=payload)).status_code == 201
    provider.logins["fixture-member"] = profile(52, "Fixture-Member")
    conflict = payload | {"github_login": "Fixture-Member", "github_user_id": 52}
    assert refusal(await admin_client.post(USERS, json=conflict)) == (409, "user_exists")


@pytest.mark.asyncio
async def test_bootstrap_claim_then_signin_binds_bootstrap_admin(web, user_store):
    client, _ = web
    async with user_store.begin() as db:
        db.add_all((AgentTeamPreset(name="Fixture one"), AgentTeamPreset(name="Fixture two")))
    bootstrap_id = (await client.get(AUTH_ME, headers=OPERATOR)).json()["user_id"]
    result = await client.post(CLAIM, headers=OPERATOR, json={"github_login": "fixture-member", "github_user_id": 51})
    assert result.json() == {"github_login": "fixture-member", "github_user_id": 51, "avatar_url": profile()["avatar_url"]}
    user = (await sign_in(client)).json()["user"]
    assert (user["user_id"], user["role"]) == (bootstrap_id, "admin")
    async with user_store() as db:
        assert (await db.scalars(select(TeamDirector.user_id))).all() == [bootstrap_id, bootstrap_id]


@pytest.mark.asyncio
async def test_second_bootstrap_claim_preserves_admin_and_session(web, user_store):
    client, provider = web
    first_claim = await client.post(
        CLAIM, headers=OPERATOR, json={"github_login": "fixture-member", "github_user_id": 51},
    )
    assert first_claim.status_code == 200
    signed_in = await sign_in(client)
    assert signed_in.status_code == 200
    bootstrap_id = signed_in.json()["user"]["user_id"]
    session_headers = {USER_SESSION: signed_in.json()["session_token"]}

    admin_row = select(FactoryUser.__table__).where(FactoryUser.id == bootstrap_id)
    session_row = select(UserSession.__table__).where(UserSession.user_id == bootstrap_id)
    async with user_store() as db:
        original_admin = (await db.execute(admin_row)).mappings().one()
        original_session = (await db.execute(session_row)).mappings().one()
    assert (original_admin["is_bootstrap"], original_admin["role"], original_admin["github_user_id"]) == (
        True, "admin", 51,
    )

    provider.logins["other-fixture-member"] = profile(52, "other-fixture-member") | {
        "avatar_url": "https://avatars.test/other-fixture",
    }
    second_claim = await client.post(
        CLAIM, headers=OPERATOR, json={"github_login": "other-fixture-member", "github_user_id": 52},
    )
    assert refusal(second_claim) == (409, "bootstrap_already_claimed")
    async with user_store() as db:
        assert (await db.execute(admin_row)).mappings().one() == original_admin
        assert (await db.execute(session_row)).mappings().one() == original_session

    current_user = await client.get(AUTH_ME, headers=session_headers)
    assert current_user.status_code == 200
    assert (current_user.json()["user_id"], current_user.json()["role"]) == (bootstrap_id, "admin")


@pytest.mark.asyncio
async def test_legacy_bootstrap_claim_is_bound_at_signin(web, user_store):
    client, _ = web
    async with user_store.begin() as db:  # An upgraded database can hold a claim without a GitHub ID.
        assert (await seed_user(db, "Fixture-Member", "admin", bootstrap=True)).github_user_id is None

    signed_in = await sign_in(client)
    assert signed_in.status_code == 200
    async with user_store() as db:
        bootstrap = await db.scalar(select(FactoryUser).where(FactoryUser.is_bootstrap.is_(True)))
        assert bootstrap.github_user_id == 51
        assert signed_in.json()["user"]["user_id"] == bootstrap.id


@pytest.mark.asyncio
async def test_claim_refuses_changed_identity(web):
    client, _ = web
    result = await client.post(CLAIM, headers=OPERATOR, json={"github_login": "fixture-member", "github_user_id": 12})
    assert refusal(result) == (409, "github_identity_changed")


@pytest.mark.asyncio
async def test_bootstrap_claim_requires_emergency_key(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store, role="admin")
    async with user_store.begin() as db:
        session = await create_session(db, user_id, "browser", None)
    headers = {USER_SESSION: session}
    result = await client.post(CLAIM, headers=headers, json={"github_login": "fixture-member", "github_user_id": 51})
    assert refusal(result) == (403, "emergency_key_required")
    assert refusal(await client.delete(CLAIM, headers=headers)) == (403, "emergency_key_required")
    assert not provider.calls


@pytest.mark.asyncio
async def test_bootstrap_unclaim_revokes_sessions(web, user_store):
    client, _ = web
    await client.post(CLAIM, headers=OPERATOR, json={"github_login": "fixture-member", "github_user_id": 51})
    token = (await sign_in(client)).json()["session_token"]
    assert (await client.delete(CLAIM, headers=OPERATOR)).status_code == 204
    assert refusal(await client.get(AUTH_ME, headers={USER_SESSION: token})) == (401, "user_session_invalid")
    async with user_store() as db:
        bootstrap = await db.scalar(select(FactoryUser).where(FactoryUser.is_bootstrap.is_(True)))
        assert (bootstrap.github_login, bootstrap.github_user_id, bootstrap.github_avatar_url) == (None, None, None)


@pytest.mark.asyncio
async def test_last_signin_hidden_from_members(web, admin_client, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    token = (await sign_in(client)).json()["session_token"]
    headers = {USER_SESSION: token}
    observed = await client.get(USERS, headers=headers)
    assert next(row for row in observed.json() if row["id"] == user_id)["last_signed_in_at"] is None
    count = len(provider.calls)
    assert refusal(await client.get(f"{USERS}/github/fixture-member", headers=headers)) == (403, "admin_required")
    assert len(provider.calls) == count
    admin_response = await admin_client.get(USERS)
    assert admin_response.headers["cache-control"] == "no-store"
    admin_rows = admin_response.json()
    assert next(row for row in admin_rows if row["id"] == user_id)["last_signed_in_at"] is not None


@pytest.mark.asyncio
async def test_key_use_does_not_set_last_signin(web):
    client, _ = web
    assert (await client.get(AUTH_ME, headers=OPERATOR)).status_code == 200
    result = await client.get(USERS, headers=OPERATOR)
    assert result.json()[0]["last_signed_in_at"] is None
