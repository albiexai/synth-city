"""A local session links and unlinks the first admin's GitHub login, and a claim keeps a checked id (v4.7 SI-A7)."""
# ruff: noqa: F811  (`factory` is the shared pytest fixture imported from the local sign-in tests)

from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.config import settings
from app.models.database import FactoryAuditEvent, FactoryUser, UserSession
from app.services import team_directors_service, user_sessions
from app.services.github_client import GithubUserProfile, github_client
from app.services.github_signin import SigninError, complete_signin
from app.services.principal import Principal
from app.services.user_sessions import USER_SESSION_HEADER
from tests import auth_clients as callers
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_local_signin import factory as factory
from tests.users.test_sign_out_everywhere import first_admin, live_sessions, other_admin, sign_in
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

USERS = f"{settings.api_v1_prefix}/users"
CLAIM = f"{USERS}/bootstrap/claim"
OCTO = {"github_login": "octo", "github_user_id": 91}
UNREACHABLE = "GitHub could not be reached, so the account could not be checked."
ENDED = (401, "user_session_invalid")
KEY_REQUIRED = (403, "emergency_key_required")


def account(number, login="octo"):
    return GithubUserProfile(number, login, "Octo", f"https://avatars.invalid/{number}", None)


class GitHub:
    """GitHub's public account read: ``answer`` is an account, None, or an error. ``during`` runs inside the read."""

    def __init__(self):
        self.answer, self.during, self.reads = account(91), None, 0

    async def get_user_profile(self, *, login=None, access_token=None):
        self.reads += 1
        if self.during is not None:
            await self.during()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def github(monkeypatch):
    fake = GitHub()
    monkeypatch.setattr(github_client, "get_user_profile", fake.get_user_profile)
    return fake


@pytest_asyncio.fixture
async def local(factory):
    """The first admin's local session: its number and a function that opens its browser."""
    assert not user_sessions.github_signin_available()
    session_id, token = await sign_in(factory, await first_admin(factory), method="local")
    return session_id, lambda app: browser(app, token)


def browser(app, token):
    return callers._caller(app, {USER_SESSION_HEADER: token}, base_url="http://localhost:8000")


def set_up_github(monkeypatch):
    for name, value in {"github_oauth_client_id": "synthetic-client", "github_oauth_client_secret": "synthetic-secret",
                        "synth_city_public_url": "https://factory.invalid"}.items():
        monkeypatch.setattr(settings, name, value)


async def people(maker):
    """Every column of every person, and the number of audit events."""
    async with maker() as db:
        rows = (await db.execute(select(FactoryUser.__table__).order_by(FactoryUser.id))).mappings().all()
        return [dict(row) for row in rows], await db.scalar(select(func.count(FactoryAuditEvent.id)))


async def linked(maker):
    async with maker() as db:
        user = await db.get_one(FactoryUser, await first_admin(maker))
        return user.github_login, user.github_user_id


async def link(maker):
    async with maker.begin() as db:
        await db.execute(update(FactoryUser).where(FactoryUser.is_bootstrap.is_(True)).values(
            github_login="octo", github_user_id=91))


@pytest.mark.parametrize("caller", ["local session", "emergency key"])
async def test_claim_without_github_sign_in_records_the_id(factory, github, local, caller):
    with callers.gated_app(factory) as app:
        async with local[1](app) if caller == "local session" else callers.emergency_key(app) as admin:
            preview = await admin.get(f"{USERS}/github/octo")
            assert (preview.status_code, preview.json()["github_user_id"]) == (200, 91)
            before = await people(factory)
            assert refusal(await admin.post(CLAIM, json={"github_login": "octo"})) == (422, "github_user_id_required")
            assert await people(factory) == before
            claimed = await admin.post(CLAIM, json=OCTO)
    assert (claimed.status_code, claimed.json()) == (200, {**OCTO, "avatar_url": "https://avatars.invalid/91"})
    assert await linked(factory) == ("octo", 91)


@pytest.mark.parametrize("found, expected", [
    (httpx.ConnectError("synthetic"), (502, {"code": "github_unavailable", "message": UNREACHABLE})),
    (None, (404, "github_login_not_found")),
    (account(92), (409, "github_identity_changed")),
], ids=["unreachable", "no such name", "another account"])
async def test_claim_is_refused_when_github_cannot_confirm(factory, github, local, found, expected):
    github.answer = found
    before = await people(factory)
    with callers.gated_app(factory) as app:
        async with local[1](app) as admin:
            refused = await admin.post(CLAIM, json=OCTO)
    assert (refused.status_code, refused.json()["detail"]) == expected
    assert await people(factory) == before


async def test_a_new_owner_of_the_name_is_not_admitted(factory, github, local):
    with callers.gated_app(factory) as app:
        async with local[1](app) as admin:
            assert (await admin.post(CLAIM, json=OCTO)).status_code == 200
    github.answer = account(92)
    async with factory() as db:
        with pytest.raises(SigninError, match="not_admitted"):
            await complete_signin(db, "synthetic-access", "browser", None)
    assert await linked(factory) == ("octo", 91)
    github.answer = account(91)
    async with factory.begin() as db:
        _, user = await complete_signin(db, "synthetic-access", "browser", None)
    assert user.id == await first_admin(factory)


@pytest.mark.parametrize("person", ["new", "removed"])
async def test_no_new_people_without_github_sign_in(factory, github, local, monkeypatch, person):
    if person == "removed":
        async with factory.begin() as db:
            db.add(FactoryUser(display_name="Octo", role="member", github_login="octo", github_user_id=91,
                               removed_at=user_sessions._utc_now()))
    before = await people(factory)
    with callers.gated_app(factory) as app:
        async with local[1](app) as admin, callers.emergency_key(app) as key:
            for caller in (admin, key):
                refused = await caller.post(USERS, json={**OCTO, "role": "member"})
                assert refusal(refused) == (409, "github_signin_required")
            assert (await people(factory), github.reads) == (before, 0)
            set_up_github(monkeypatch)
            caller = admin if person == "new" else key
            assert (await caller.post(USERS, json={**OCTO, "role": "member"})).status_code == 201


@pytest.mark.parametrize("loss, expected", [
    ("signed out", ENDED), ("demoted", (403, "admin_required")), ("removed", ENDED),
])
async def test_an_admin_who_loses_the_right_during_the_github_read_adds_nobody(
    factory, github, monkeypatch, loss, expected,
):
    set_up_github(monkeypatch)
    user_id, first = await other_admin(factory), await first_admin(factory)
    session_id, token = await sign_in(factory, user_id)
    async with factory.begin() as db:
        # Old enough that the request also writes its last use, which takes the writer lock.
        await db.execute(update(UserSession).values(last_used_at=user_sessions._utc_now() - timedelta(minutes=6)))
    after_the_loss = []

    async def lose_the_right():
        key = Principal(first, "admin", "emergency_key", "api")
        async with factory.begin() as db:
            if loss == "signed out":
                await user_sessions.revoke_session(db, session_id, owner_id=None)
            elif loss == "demoted":
                await team_directors_service.update_user(db, key, user_id, role="member", display_name=None)
            else:
                await team_directors_service.remove_user(db, key, user_id)
        after_the_loss.append(await people(factory))

    github.during = lose_the_right
    with callers.gated_app(factory) as app:
        async with browser(app, token) as admin:
            assert refusal(await admin.post(USERS, json={**OCTO, "role": "admin"})) == expected
    assert after_the_loss == [await people(factory)]


async def test_a_local_session_unlinks_and_stays_signed_in(factory, github, local):
    session_id, open_browser = local
    user_id = await first_admin(factory)
    for client, method in (("browser", "github"), ("mobile", "github"), ("browser", "local")):
        await sign_in(factory, user_id, client, method)
    theirs, _ = await sign_in(factory, await other_admin(factory))
    with callers.gated_app(factory) as app:
        async with open_browser(app) as admin:
            assert (await admin.post(CLAIM, json=OCTO)).status_code == 200
            assert len(await live_sessions(factory)) == 5
            assert (await admin.delete(CLAIM)).status_code == 204
            assert await linked(factory) == (None, None)
            assert await live_sessions(factory) == {session_id, theirs}
            # The same tab goes on, and can link again.
            assert (await admin.post(CLAIM, json=OCTO)).status_code == 200


async def test_no_other_session_may_link_or_unlink(factory, github):
    await link(factory)
    _, own_github = await sign_in(factory, await first_admin(factory))
    _, other_local = await sign_in(factory, await other_admin(factory), method="local")
    before, sessions = await people(factory), await live_sessions(factory)
    with callers.gated_app(factory) as app:
        async with browser(app, own_github) as same_admin, browser(app, other_local) as other:
            for answer in (await same_admin.post(CLAIM, json=OCTO), await same_admin.delete(CLAIM)):
                assert refusal(answer) == KEY_REQUIRED
            assert github.reads == 0
            for answer in (await other.post(CLAIM, json=OCTO), await other.delete(CLAIM)):
                assert refusal(answer) == KEY_REQUIRED
    assert (await people(factory), await live_sessions(factory)) == (before, sessions)


async def test_the_service_checks_the_method_of_the_session_itself(factory):
    await link(factory)
    user_id = await first_admin(factory)
    session_id, _ = await sign_in(factory, user_id)
    # A caller that says "local" for a session that GitHub made.
    caller = Principal(user_id, "admin", "session", "api", session_id=session_id, sign_in_method="local")
    for change in (lambda db: team_directors_service.claim_bootstrap(db, caller, "octo", account(91)),
                   lambda db: team_directors_service.unclaim_bootstrap(db, caller)):
        async with factory() as db:
            with pytest.raises(team_directors_service.UserPolicyError) as refused:
                await change(db)
            assert (refused.value.status, refused.value.detail) == KEY_REQUIRED
    assert await linked(factory) == ("octo", 91)


async def test_a_session_that_ends_during_the_github_read_links_nothing(factory, github, local):
    session_id, open_browser = local
    async with factory.begin() as db:
        # Old enough that the request also writes its last use, which takes the writer lock.
        await db.execute(update(UserSession).values(last_used_at=user_sessions._utc_now() - timedelta(minutes=6)))

    async def sign_out():
        # This needs the writer lock too, so the request must not hold it now.
        async with factory.begin() as db:
            assert await user_sessions.revoke_session(db, session_id, owner_id=None)

    github.during = sign_out
    before = await people(factory)
    with callers.gated_app(factory) as app:
        async with open_browser(app) as admin:
            assert refusal(await admin.post(CLAIM, json=OCTO)) == ENDED
    assert await people(factory) == before


async def test_the_database_is_free_while_github_is_asked(session_maker, github):  # noqa: F811
    # The first admin does not exist yet, so the check of the emergency key creates it. That takes the writer lock.
    # A session would not show a missing release: the route's guard already commits the last use of a session.
    names = select(FactoryUser.display_name).order_by(FactoryUser.id)
    seen = []

    async def write():
        # Another connection. It sees only what is committed, and it needs the writer lock too.
        async with session_maker.begin() as db:
            seen.extend(await db.scalars(names))
            db.add(FactoryUser(display_name="Second writer", role="member", github_login="second"))

    github.during = write
    async with session_maker() as db:
        assert (await db.scalars(names)).all() == []
    with callers.gated_app(session_maker) as app:
        async with callers.emergency_key(app) as key:
            answer = await key.get(f"{USERS}/github/octo")
    assert (answer.status_code, seen, github.reads) == (200, ["Director"], 1)
    async with session_maker() as db:
        assert (await db.scalars(names)).all() == ["Director", "Second writer"]


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_a_session_that_expires_while_it_waits_for_a_lock_changes_nothing(
    factory, github, local, monkeypatch, method,
):
    class Clock(datetime):
        late = timedelta()

        @classmethod
        def utcnow(cls):
            return datetime.utcnow() + cls.late

    def eight_days_pass(execution):
        # The last lock that the request waits for is the one of its session row.
        sql = str(execution.statement.compile(dialect=postgresql.dialect()))
        if execution.is_select and "FROM user_sessions" in sql and " FOR " in sql:
            Clock.late = timedelta(days=8)

    if method == "DELETE":
        await link(factory)
    before = await people(factory)
    monkeypatch.setattr(team_directors_service, "datetime", Clock)
    event.listen(Session, "do_orm_execute", eight_days_pass)
    try:
        with callers.gated_app(factory) as app:
            async with local[1](app) as admin:
                answer = await admin.request(method, CLAIM, json=OCTO if method == "POST" else None)
    finally:
        event.remove(Session, "do_orm_execute", eight_days_pass)
    assert Clock.late and refusal(answer) == ENDED
    assert await people(factory) == before
    assert await live_sessions(factory) == {local[0]}
