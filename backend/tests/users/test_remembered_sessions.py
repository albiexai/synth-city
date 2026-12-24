"""Remembered sessions, their limits, and the sign-in method of a session (v4.7 SI-A2)."""

import re
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import select, update

from app.config import Settings, settings
from app.models.database import FactoryUser, UserSession
from app.models.schemas import MailExternalActorCreate
from app.services import access_revocation, user_sessions
from app.services.bridge_terminal_tokens import TicketPrincipal
from app.services.external_agent_mail_service import ExternalAgentMailCredentialError, external_agent_mail_service
from tests.users.test_github_signin import (
    COMPLETE, DEVICE_POLL, DEVICE_START, FAKE_CODE, VERIFIER, seed_pinned, start,
)
from tests.users.test_github_signin import device as device
from tests.users.test_github_signin import web as web
from tests.users.test_user_sessions import AUTH, USER_SESSION
from tests.users.test_users_api import refusal, seed_user
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
START = datetime(2026, 12, 1, 12)
SECOND = timedelta(seconds=1)


@pytest.fixture
def configure(monkeypatch):
    def apply(**values):
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    apply(signin_required=True)
    return apply


@pytest.fixture
def issue(user_store, monkeypatch):  # noqa: F811
    """Create a session at a chosen time. Return its token and its row id."""
    async def create(at=START, *, client="browser", role="member", **options):
        async with user_store.begin() as db:
            user = await db.scalar(select(FactoryUser)) or await seed_user(db, "fixture", role)
            with monkeypatch.context() as clock:
                clock.setattr(user_sessions, "_utc_now", lambda: at)
                token = await user_sessions.create_session(db, user.id, client, None, **options)
            return token, await db.scalar(select(UserSession.id).order_by(UserSession.id.desc()))

    return create


@pytest.fixture
def works(user_store):  # noqa: F811
    async def resolve(token, at):
        async with user_store() as db:
            return await user_sessions.resolve_session_identity(db, token, at, touch=False) is not None

    return resolve


async def assert_ends_after(works, token, age):  # noqa: F811
    assert (await works(token, START + age - SECOND), await works(token, START + age + SECOND)) == (True, False)


async def test_remembered_local_session_lasts_30_days_without_use(configure, issue, works):
    token, _ = await issue(method="local", remember=True)
    await assert_ends_after(works, token, timedelta(days=30))


async def test_remembered_github_session_lasts_7_days_without_use(configure, issue, works):
    token, _ = await issue(remember=True)
    await assert_ends_after(works, token, timedelta(days=7))


@pytest.mark.parametrize("method", ["github", "local"])
async def test_unticked_session_still_ends_when_idle(configure, issue, works, method):
    token, _ = await issue(method=method)
    await assert_ends_after(works, token, timedelta(hours=12))


async def test_the_default_limit_does_not_shorten_a_local_session(configure, issue, user_store):  # noqa: F811
    defaults = Settings(_env_file=None)
    assert (defaults.user_session_max_hours, defaults.user_session_idle_minutes) == (None, None)
    for remember, days in ((True, 30), (False, 7)):
        _, session_id = await issue(method="local", remember=remember)
        async with user_store() as db:
            row = await db.get(UserSession, session_id)
            assert (row.sign_in_method, row.remembered) == ("local", remember)
            assert row.expires_at - row.created_at == timedelta(days=days)


@pytest.mark.parametrize("method", ["github", "local"])
@pytest.mark.parametrize(("limits", "age"), [
    ({"user_session_max_hours": 100}, timedelta(hours=100)),
    ({"user_session_idle_minutes": 60}, timedelta(minutes=60)),
], ids=["maximum", "idle"])
async def test_a_configured_limit_shortens_a_remembered_session(configure, issue, works, method, limits, age):
    configure(**limits)
    token, _ = await issue(method=method, remember=True)
    await assert_ends_after(works, token, age)


async def test_a_configured_limit_never_lengthens_a_remembered_session(configure, issue, works):
    configure(user_session_max_hours=10_000)
    token, _ = await issue(remember=True)
    await assert_ends_after(works, token, timedelta(days=7))


async def test_remember_is_ignored_with_the_switch_off(configure, issue, works, user_store, device):  # noqa: F811
    ticked, _ = await issue(remember=True)
    local, _ = await issue(method="local", remember=True)
    configure(signin_required=False)
    # A row that was remembered while the switch was on follows the old rule again. A local one is not accepted.
    await assert_ends_after(works, ticked, timedelta(hours=12))
    assert not await works(local, START)
    for client, age in (("browser", timedelta(hours=12)), ("device", timedelta(hours=12)), ("mobile", timedelta(days=7))):
        token, session_id = await issue(client=client, remember=True)
        await assert_ends_after(works, token, age)
        async with user_store() as db:
            assert not (await db.get(UserSession, session_id)).remembered

    http, _ = device
    await seed_pinned(user_store)
    assert (await http.post(DEVICE_START, json={"client": "device", "remember": True})).status_code == 200
    poll = await http.post(DEVICE_POLL, json={"handle": "synthetic-unknown-handle", "remember": True})
    assert refusal(poll) == (400, "github_state_invalid")
    signed_in = await http.post(COMPLETE, json={
        "code": FAKE_CODE, "state": (await start(http))["state"], "code_verifier": VERIFIER, "remember": True,
    })
    sessions = await http.get(f"{AUTH}/sessions", headers={USER_SESSION: signed_in.json()["session_token"]})
    assert set(sessions.json()[0]) == {
        "id", "client", "created_at", "last_used_at", "expires_at", "revoked_at", "user_agent",
    }


@pytest.mark.parametrize(("sent", "remembered"), [(True, True), (False, False), ("true", False), (1, False), (None, False)])
async def test_web_sign_in_remembers_only_a_ticked_box(configure, web, user_store, sent, remembered):  # noqa: F811
    http, _ = web
    await seed_pinned(user_store)
    signed_in = await http.post(COMPLETE, json={
        "code": FAKE_CODE, "state": (await start(http))["state"], "code_verifier": VERIFIER, "remember": sent,
    })
    assert signed_in.status_code == 200
    sessions = await http.get(f"{AUTH}/sessions", headers={USER_SESSION: signed_in.json()["session_token"]})
    [entry] = sessions.json()
    assert (entry["sign_in_method"], entry["remembered"], entry["revoked_at"]) == ("github", remembered, None)


async def test_only_a_browser_session_can_be_remembered(configure, issue, device):  # noqa: F811
    for client in ("device", "mobile"):
        with pytest.raises(ValueError, match="browser"):
            await issue(client=client, remember=True)
    http, provider = device
    for value in (True, False, None):
        for path, body in ((DEVICE_START, {"client": "mobile"}), (DEVICE_POLL, {"handle": "synthetic-handle"})):
            response = await http.post(path, json=body | {"remember": value})
            assert refusal(response) == (422, "remember_browser_only")
            assert response.headers["cache-control"] == "no-store"
    assert provider.calls == []


async def test_v46_lookup_never_finds_a_local_session(configure, issue, works, user_store):  # noqa: F811
    token, session_id = await issue(method="local", remember=True)
    assert await works(token, START)
    now = START + SECOND

    async def v46_lookup(db, header):
        # The query of v4.6.1, services/user_sessions.py:71-81.
        statement = (
            select(FactoryUser, UserSession.id, UserSession.last_used_at, UserSession.client)
            .join(UserSession, UserSession.user_id == FactoryUser.id)
            .where(
                UserSession.token_sha256 == sha256(header.encode()).hexdigest(),
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
                FactoryUser.removed_at.is_(None),
            )
        )
        return (await db.execute(statement)).one_or_none()

    github, _ = await issue()
    async with user_store() as db:
        stored = await db.scalar(select(UserSession.token_sha256).where(UserSession.id == session_id))
        assert len(stored) == 64 and not re.fullmatch(r"[0-9a-f]{64}", stored)
        assert await v46_lookup(db, github) is not None
        for header in (token, f"local:{token}", stored, stored.removeprefix("local:")):
            assert await v46_lookup(db, header) is None


@pytest.mark.parametrize(("issued", "row_says"), [("local", "github"), ("github", "local")])
async def test_a_local_digest_with_a_github_row_is_refused(configure, issue, works, user_store, issued, row_says):  # noqa: F811
    token, session_id = await issue(method=issued)
    assert await works(token, START)
    async with user_store.begin() as db:
        await db.execute(update(UserSession).where(UserSession.id == session_id).values(sign_in_method=row_says))
    assert not await works(token, START)


@pytest.mark.parametrize("method", ["github", "local"])
@pytest.mark.parametrize(("remember", "age", "valid"), [
    (True, timedelta(hours=13), True), (False, timedelta(hours=13), False),
    (False, timedelta(hours=11), True), (True, timedelta(days=31), False),
], ids=["remembered-13h", "unticked-13h", "unticked-11h", "remembered-31d"])
async def test_live_terminal_and_browser_mail_use_the_same_end_rule(
    configure, issue, works, user_store, method, remember, age, valid,  # noqa: F811
):
    now = user_sessions._utc_now()
    token, session_id = await issue(now - age, method=method, remember=remember, role="admin")
    async with user_store() as db:
        user_id = await db.scalar(select(FactoryUser.id))
        terminal = await access_revocation.still_allowed(
            db, TicketPrincipal(user_id, session_id, False), target="fixture:0.0", pane_pid=None,
            pane_proc_start=None, interactive=True,
        )
    async with user_store() as db:
        try:
            await external_agent_mail_service.provision_browser_actor(
                db, MailExternalActorCreate(actor_key="fixture-tab", display_name="Fixture tab"),
                user_id, session_id, {"actor_kind": "user", "actor_user_id": user_id},
            )
            browser_mail = True
        except ExternalAgentMailCredentialError as error:
            assert (str(error), error.status_code) == ("user_session_invalid", 401)
            browser_mail = False
    answers = {"request": await works(token, now), "terminal": terminal, "browser mail": browser_mail}
    assert answers == dict.fromkeys(answers, valid)
