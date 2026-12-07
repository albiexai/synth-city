"""Exercise the web sign-in API with synthetic accounts and transports."""

import logging
import sqlite3
from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from app.api.v1.router import router
from app.config import settings
from app.database import get_db
from app.models.database import AgentTeamPreset, FactoryAuditEvent, FactoryUser, TeamDirector, UserSession
from app.services import github_signin
from app.services.github_client import github_client
from app.services.user_sessions import create_session, signin_enabled
from tests.users.test_users_api import OPERATOR, refusal, seed_user, user_store as user_store

pytestmark = pytest.mark.invariant
VERIFIER = "v" * 43
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
START = "/api/v1/auth/github/web/start"
COMPLETE = "/api/v1/auth/github/web/complete"
USERS = "/api/v1/users"
CLAIM = f"{USERS}/bootstrap/claim"
AUTH_ME = "/api/v1/auth/me"
USER_SESSION = "X-Synth-City-User-Session"
START_BODY = {"nonce": "synthetic-browser-nonce", "code_challenge": CHALLENGE}
FAKE_ACCESS = "synthetic-provider-access"
FAKE_CODE = "synthetic-provider-code"
FAKE_SECRET = "synthetic-oauth-secret"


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
        self.calls = []
        self.forms = []
        self.used_codes = set()

    def handle(self, request):
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/login/oauth/access_token":
            form = parse_qs(request.content.decode())
            self.forms.append(form)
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
    for name, val in {
        "github_oauth_client_id": "fixture-client", "github_oauth_client_secret": FAKE_SECRET,
        "github_oauth_base_url": "https://oauth.test", "synth_city_public_url": "https://factory.test",
        "mail_capability_tokens_required": True, "operator_token": next(iter(OPERATOR.values())),
    }.items():
        monkeypatch.setattr(settings, name, val)

    async def isolated_db():
        async with user_store() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    provider = FakeGithub()
    transport = httpx.MockTransport(provider.handle)
    monkeypatch.setattr(
        github_signin, "github_http_client",
        lambda base_url, _: httpx.AsyncClient(transport=transport, base_url=base_url),
    )
    app = FastAPI()
    app.dependency_overrides[get_db] = isolated_db
    app.include_router(router, prefix="/api/v1")
    async with (
        httpx.AsyncClient(transport=transport, base_url="https://api.github.test") as github,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        monkeypatch.setattr(github_client, "_http", github)
        yield client, provider


async def seed_pinned(user_store, *, login="fixture-member", user_id=51, role="member"):
    async with user_store.begin() as db:
        user = await seed_user(db, login, role)
        user.github_user_id = user_id
    return user.id


async def start(client, **options):
    result = await client.post(START, json=START_BODY | options)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    return result.json()


async def complete(client, state, *, code=FAKE_CODE, verifier=VERIFIER):
    return await client.post(COMPLETE, json={"code": code, "state": state, "code_verifier": verifier})


async def sign_in(client, **options):
    return await complete(client, (await start(client))["state"], **options)


def test_signin_settings_without_operator_key_stay_off(monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "fixture-client")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "fixture-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "https://factory.test")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(settings, "operator_token", "")
    assert not signin_enabled()
    monkeypatch.setattr(settings, "operator_token", "fixture-key")
    assert signin_enabled()


@pytest.mark.asyncio
async def test_startup_warns_once_with_missing_setting_names(monkeypatch, caplog):
    from app import main

    class StopStartup(Exception):
        pass

    async def stop_before_database_access():
        raise StopStartup

    monkeypatch.setattr(settings, "github_oauth_client_id", "fixture-client")
    monkeypatch.setattr(settings, "github_oauth_client_secret", FAKE_SECRET)
    monkeypatch.setattr(settings, "synth_city_public_url", "")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", False)
    monkeypatch.setattr(settings, "operator_token", "fixture-key")
    monkeypatch.setattr(main, "init_db", stop_before_database_access)

    with caplog.at_level(logging.WARNING, logger=main.__name__), pytest.raises(StopStartup):
        async with main.lifespan(main.app):
            pytest.fail("The startup fixture must stop before database access")

    warnings = [record.getMessage() for record in caplog.records if record.name == main.__name__]
    assert len(warnings) == 1
    assert "synth_city_public_url" in warnings[0] and "mail_capability_tokens_required" in warnings[0]
    assert all(value not in warnings[0] for value in ("fixture-client", "fixture-key", FAKE_SECRET))


@pytest.mark.asyncio
async def test_routes_404_when_signin_off(monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "")
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        for method, path in (("POST", START), ("POST", COMPLETE), ("GET", f"{USERS}/github/fixture-member")):
            response = await client.request(method, path, json={})
            assert refusal(response) == (404, "signin_not_configured")


@pytest.mark.asyncio
async def test_pkce_verifier_sent_on_exchange(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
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
    assert provider.forms[0]["code_verifier"] == [VERIFIER]
    assert provider.calls == [("POST", "/login/oauth/access_token"), ("GET", "/user")]


@pytest.mark.asyncio
async def test_state_single_use(web, user_store):
    client, provider = web
    await seed_pinned(user_store)
    state = (await start(client))["state"]
    assert (await complete(client, state)).status_code == 200
    assert refusal(await complete(client, state)) == (400, "github_code_invalid")
    assert provider.calls.count(("GET", "/user")) == 1
    async with user_store() as db:
        assert len((await db.scalars(select(UserSession.id))).all()) == 1


@pytest.mark.asyncio
async def test_state_expired(web, monkeypatch):
    client, provider = web
    monkeypatch.setattr(github_signin, "time", lambda: 1000)
    state = (await start(client))["state"]
    monkeypatch.setattr(github_signin, "time", lambda: 1600)
    assert refusal(await complete(client, state)) == (400, "github_state_invalid")
    assert not provider.calls


@pytest.mark.asyncio
async def test_state_and_verifier_are_validated_before_exchange(web):
    client, provider = web
    state = (await start(client))["state"]
    prefix, signature = state.split(".")
    invalid = prefix + "." + ("x" if signature[0] != "x" else "y") + signature[1:]
    assert refusal(await complete(client, invalid)) == (400, "github_state_invalid")
    assert refusal(await complete(client, state, verifier="w" * 43)) == (400, "github_state_invalid")
    assert not provider.calls


@pytest.mark.asyncio
async def test_malformed_code_is_refused_without_echo_or_provider_call(web, user_store, caplog):
    client, provider = web
    response = await client.post(COMPLETE, json={"code": [FAKE_CODE]})
    assert refusal(response) == (400, "github_code_invalid")
    assert FAKE_CODE not in response.text and FAKE_CODE not in caplog.text
    assert not provider.calls
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent))
        assert (event.actor_kind, event.sanitized_reason) == ("anonymous", "github_code_invalid")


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
async def test_signin_refreshes_login(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    provider.signed_in_user = profile(51, "renamed-member")
    result = await sign_in(client)
    assert result.json()["user"]["github_login"] == "renamed-member"
    async with user_store() as db:
        assert (await db.get(FactoryUser, user_id)).github_login == "renamed-member"
    provider.logins["fixture-member"] = profile(52)
    response = await client.post(USERS, headers=OPERATOR, json={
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
async def test_web_flow_binds_existing_legacy_login_once(web, user_store, monkeypatch):
    client, provider = web
    with monkeypatch.context() as setting:
        setting.setattr(settings, "github_oauth_client_id", "")
        created = await client.post(USERS, headers=OPERATOR, json={
            "github_login": "Fixture-Member", "display_name": "Legacy member", "role": "member",
        })
    assert created.status_code == 201
    assert created.json()["github_user_id"] is None
    assert not provider.calls
    result = await sign_in(client)
    assert result.json()["user"]["user_id"] == created.json()["id"]
    async with user_store() as db:
        assert (await db.get(FactoryUser, created.json()["id"])).github_user_id == 51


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
async def test_add_user_pins_numeric_id(web):
    client, _ = web
    preview = await client.get(f"{USERS}/github/fixture-member", headers=OPERATOR)
    assert preview.json() == {
        "github_user_id": 51, "login": "fixture-member", "name": "Fixture Member",
        "avatar_url": "https://avatars.test/fixture", "created_at": "2024-01-02T03:04:05Z",
    }
    assert len((await client.get(USERS)).json()) == 1
    added = await client.post(USERS, headers=OPERATOR, json={
        "github_login": "Fixture-Member", "github_user_id": 51, "role": "member",
    })
    assert added.status_code == 201
    assert (added.json()["github_user_id"], added.json()["display_name"]) == (51, "Fixture Member")
    assert added.json()["github_avatar_url"] == preview.json()["avatar_url"]


@pytest.mark.asyncio
async def test_add_user_refuses_changed_identity(web):
    client, provider = web
    provider.logins["fixture-member"] = profile(52)
    payload = {"github_login": "fixture-member", "github_user_id": 51, "role": "member"}
    assert refusal(await client.post(USERS, headers=OPERATOR, json=payload)) == (409, "github_identity_changed")
    assert refusal(await client.post(USERS, headers=OPERATOR, json=payload | {"github_login": "missing"})) == (
        404, "github_login_not_found",
    )
    assert (await client.get(USERS)).json() == []


@pytest.mark.asyncio
async def test_user_and_bootstrap_writes_require_preview_id_before_lookup(web):
    client, provider = web
    payload = {"github_login": "fixture-member"}
    for path, body in ((USERS, payload | {"role": "member"}), (CLAIM, payload)):
        result = await client.post(path, headers=OPERATOR, json=body)
        assert refusal(result) == (422, "github_user_id_required")
    assert not provider.calls


@pytest.mark.asyncio
async def test_readd_removed_user_revives_row(web, user_store):
    client, _ = web
    user_id = await seed_pinned(user_store)
    token = (await sign_in(client)).json()["session_token"]
    assert (await client.delete(f"{USERS}/{user_id}", headers=OPERATOR)).status_code == 204
    assert refusal(await sign_in(client, code="synthetic-removed-user-code")) == (403, "not_admitted")
    result = await client.post(USERS, headers=OPERATOR, json={
        "github_login": "fixture-member", "github_user_id": 51, "role": "admin",
    })
    assert result.status_code == 201
    assert (result.json()["id"], result.json()["removed_at"], result.json()["role"]) == (user_id, None, "admin")
    assert refusal(await client.get(AUTH_ME, headers={USER_SESSION: token})) == (401, "user_session_invalid")


@pytest.mark.asyncio
async def test_login_case_insensitive_unique(web):
    client, provider = web
    payload = {"github_login": "fixture-member", "github_user_id": 51, "role": "member"}
    assert (await client.post(USERS, headers=OPERATOR, json=payload)).status_code == 201
    provider.logins["fixture-member"] = profile(52, "Fixture-Member")
    conflict = payload | {"github_login": "Fixture-Member", "github_user_id": 52}
    assert refusal(await client.post(USERS, headers=OPERATOR, json=conflict)) == (409, "user_exists")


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
async def test_legacy_bootstrap_claim_defers_lookup_until_signin(web, user_store, monkeypatch):
    client, provider = web
    with monkeypatch.context() as setting:
        setting.setattr(settings, "github_oauth_client_id", "")
        result = await client.post(CLAIM, headers=OPERATOR, json={"github_login": "Fixture-Member"})
    assert result.status_code == 200
    assert result.json()["github_user_id"] is None
    assert not provider.calls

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
async def test_last_signin_hidden_from_members(web, user_store):
    client, provider = web
    user_id = await seed_pinned(user_store)
    token = (await sign_in(client)).json()["session_token"]
    headers = {USER_SESSION: token}
    observed = await client.get(USERS, headers=headers)
    assert observed.json()[0]["last_signed_in_at"] is None
    count = len(provider.calls)
    assert refusal(await client.get(f"{USERS}/github/fixture-member", headers=headers)) == (403, "admin_required")
    assert len(provider.calls) == count
    admin_response = await client.get(USERS, headers=OPERATOR)
    assert admin_response.headers["cache-control"] == "no-store"
    admin_rows = admin_response.json()
    assert next(row for row in admin_rows if row["id"] == user_id)["last_signed_in_at"] is not None


@pytest.mark.asyncio
async def test_key_use_does_not_set_last_signin(web):
    client, _ = web
    assert (await client.get(AUTH_ME, headers=OPERATOR)).status_code == 200
    result = await client.get(USERS, headers=OPERATOR)
    assert result.json()[0]["last_signed_in_at"] is None
