"""A browser tab's Mail token ends with the session that made it (v4.7 SI-A5b)."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text, update
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.database import _run_sqlite_compat_migrations
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryUser, MailExternalActor, MailMessage, MailReceipt, UserSession,
)
from app.models.schemas import MailMessageCreate
from app.services import external_agent_mail_service as external_mail
from app.services import user_sessions
from app.services.agent_mail_service import ActorCredential, agent_mail_service
from app.services.team_directors_service import BROWSER_ACTOR_CAPACITY_RETIREMENT
from app.services.user_sessions import USER_SESSION_HEADER, create_session, revoke_session
from tests import auth_clients as callers
from tests.test_auth_clients import SLOT_ID, TEAM_ID
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_supervisor_caller import HEADERS as PANE_HEADERS
from tests.users.test_supervisor_caller import client as pane_client  # noqa: F401
from tests.users.test_supervisor_caller import supervisor as supervisor
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
MAIL = f"{API}/external/agent-mail"
ME = f"{MAIL}/actors/me"
METHODS = ["local", "github"]
INVALID = (401, {"detail": "Invalid bearer token"})
service = external_mail.external_agent_mail_service


@pytest.fixture(autouse=True)
def quiet_mail(monkeypatch):
    service._send_windows.clear()
    monkeypatch.setattr("app.services.agent_mail_service.discover_agent_sessions", lambda: [])


class Tab:
    """One browser tab: the person's own calls, and Mail calls that carry only the tab's token."""

    def __init__(self, app, sessions, person):
        self.app, self.sessions, self.person = app, sessions, person

    async def provision(self, key="fixture-tab"):
        response = await self.person.post(f"{MAIL}/actors", json={"actor_key": key, "display_name": "Fixture tab"})
        if response.is_success:
            self.token, self.id = response.json()["token"], response.json()["actor"]["id"]
        return response

    async def mail(self, method="GET", path=ME, *, token=None, address="127.0.0.1", headers=None, **options):
        transport = ASGITransport(app=self.app, client=(address, 50000))
        bearer = {"Authorization": f"Bearer {token or self.token}", **(headers or {})}
        async with AsyncClient(transport=transport, base_url="http://localhost:8000", headers=bearer) as http:
            return await http.request(method, path, **options)

    async def works(self, **options):
        response = await self.mail(**options)
        assert response.status_code == 200 or (response.status_code, response.json()) == INVALID
        return response.status_code == 200

    async def session(self, **values):
        """Change this tab's session on a connection of its own."""
        async with self.sessions.begin() as db:
            session_id = await db.scalar(select(MailExternalActor.browser_session_id).where(MailExternalActor.id == self.id))
            if not values:
                assert await revoke_session(db, session_id, owner_id=None)
            else:
                await db.execute(update(UserSession).where(UserSession.id == session_id).values(**values))

    async def sign_in_again(self):
        """The same person and the same tab, with a new session."""
        user_id = (await self.actor()).browser_user_id
        async with self.sessions.begin() as db:
            token = await create_session(db, user_id, "browser", None, method="local")
        self.person.headers[USER_SESSION_HEADER] = token
        assert (await self.provision()).status_code == 200

    async def ask(self):
        async with self.sessions.begin() as db:
            member = await agent_mail_service.get_or_create_slot_member(db, await db.get_one(AgentTeamSlot, SLOT_ID))
            self.recipient = member.id
        return await self.mail("POST", f"{MAIL}/context-requests", json={
            "recipient_member_id": self.recipient, "subject": "Question", "body_markdown": "Please answer."})

    async def actor(self, **values):
        async with self.sessions.begin() as db:
            if values:
                await db.execute(update(MailExternalActor).where(MailExternalActor.id == self.id).values(**values))
            return await db.get_one(MailExternalActor, self.id)


@asynccontextmanager
async def open_tab(sessions, method="local"):
    with callers.gated_app(sessions) as app:
        person = partial(callers._person, method=method, base_url="http://localhost:8000")
        async with sessions() as db, person(app, db, "admin") as caller:
            tab = Tab(app, sessions, caller)
            assert (await tab.provision()).status_code == 200
            yield tab


async def sign_out(tab):
    assert (await tab.person.post(f"{API}/auth/sign-out")).is_success


async def one_session_revoked(tab):
    """The same person has another session. Its end leaves this tab alone, and this tab's end leaves it alone."""
    user_id = (await tab.actor()).browser_user_id
    async with tab.sessions.begin() as db:
        other = await create_session(db, user_id, "browser", None, method="local")
        other_id = await db.scalar(select(func.max(UserSession.id)))
    async with AsyncClient(transport=ASGITransport(app=tab.app), base_url="http://localhost:8000",
                           headers={USER_SESSION_HEADER: other}) as person:
        second = Tab(tab.app, tab.sessions, person)
        assert (await second.provision("second-tab")).status_code == 200
        await tab.session()
        assert await second.works() and (await second.actor()).browser_session_id == other_id


async def expired(tab):
    await tab.session(expires_at=datetime.utcnow() - timedelta(seconds=1))


async def idle(tab):
    await tab.session(last_used_at=datetime.utcnow() - timedelta(hours=12, minutes=1))


@pytest.mark.parametrize("end", [sign_out, one_session_revoked, expired, idle])
async def test_browser_mail_ends_with_its_session(end, session_maker):  # noqa: F811
    for method in METHODS:
        async with open_tab(session_maker, method) as tab:
            assert await tab.works()
            await end(tab)
            assert not await tab.works(), method


async def test_browser_mail_of_a_remembered_session_survives_13_idle_hours(session_maker):  # noqa: F811
    for method in METHODS:
        async with open_tab(session_maker, method) as tab:
            await tab.session(remembered=True, last_used_at=datetime.utcnow() - timedelta(hours=13))
            assert await tab.works(), method
            await tab.session(remembered=False)
            assert not await tab.works(), method


async def test_local_browser_mail_is_refused_from_elsewhere(session_maker):  # noqa: F811
    elsewhere = [{"address": "203.0.113.9"}, {"headers": {"X-Forwarded-For": "203.0.113.9"}},
                 {"headers": {"Host": "rebound.example:8000"}}]
    async with open_tab(session_maker) as tab:
        for sign in elsewhere:
            assert not await tab.works(**sign)
        assert await tab.works()
    async with open_tab(session_maker, "github") as tab:
        for sign in elsewhere:
            assert await tab.works(**sign)


@pytest.mark.parametrize("method", METHODS)
async def test_v46_lookup_never_finds_a_browser_token(method, session_maker):  # noqa: F811
    async def admin_change(action):
        response = await tab.person.post(f"{MAIL}/actors/{tab.id}/{action}")
        assert response.status_code == 200
        tab.token = response.json().get("token")

    async def unreachable():
        assert await tab.works()
        stored = (await tab.actor()).token_hash
        assert stored == "browser:" + sha256(tab.token.encode()).hexdigest()
        # v4.6 looks for the plain digest of whatever the caller sends.
        for sent in (tab.token, f"browser:{tab.token}", stored):
            assert sha256(sent.encode()).hexdigest() != stored
        assert not await tab.works(token=f"browser:{tab.token}") and not await tab.works(token=stored)

    async with open_tab(session_maker, method) as tab:
        await unreachable()
        await tab.provision()
        await unreachable()
        await tab.actor(revoked_at=datetime.utcnow(), revoked_by=BROWSER_ACTOR_CAPACITY_RETIREMENT)
        await tab.provision()
        await unreachable()
        await admin_change("rotate")
        await unreachable()
        await admin_change("revoke")
        await admin_change("restore")
        await unreachable()
        await tab.session()
        assert not await tab.works()


async def test_an_old_tab_keeps_its_actor_and_threads(session_maker):  # noqa: F811
    async def as_v46_left_it():
        """v4.6 stores the plain digest and does not know the session."""
        await tab.actor(token_hash=sha256(tab.token.encode()).hexdigest())

    async def upgrade():
        async with session_maker.kw["bind"].connect() as connection:
            await _run_sqlite_compat_migrations(connection)
            await connection.commit()

    async with open_tab(session_maker) as tab:
        actor_id, thread = tab.id, (await tab.ask()).json()["message"]["id"]
        await as_v46_left_it()
        async with session_maker.begin() as db:
            await db.execute(text("ALTER TABLE mail_external_actors DROP COLUMN browser_session_id"))
        for _ in range(2):  # an upgrade, then a way back and another upgrade
            await upgrade()
            assert not await tab.works()
            assert (await tab.provision()).status_code == 200
            assert tab.id == actor_id
            assert (await tab.mail(path=f"{MAIL}/threads/{thread}")).status_code == 200
            await as_v46_left_it()


async def test_an_actor_revoked_by_an_admin_stays_revoked(session_maker):  # noqa: F811
    async with open_tab(session_maker) as tab:
        assert (await tab.person.post(f"{MAIL}/actors/{tab.id}/revoke")).status_code == 200
        assert not await tab.works()
        again = await tab.provision()
        assert (again.status_code, again.json()) == (409, {"detail": "external_actor_state_conflict"})
        assert not await tab.works()


@pytest.mark.parametrize("answered_at", [1, 2], ids=["first read", "later read"])
async def test_sign_out_during_a_wait_returns_no_message(answered_at, session_maker, monkeypatch):  # noqa: F811
    async with open_tab(session_maker) as tab:
        question = (await tab.ask()).json()["message"]["id"]
        read, reads = service.request_status, []

        async def answered_then_signed_out(db, actor, message_id):
            if len(reads) + 1 == answered_at:
                async with session_maker() as other:
                    await agent_mail_service.send_message(other, MailMessageCreate(
                        kind="answer", sender_member_id=tab.recipient, thread_root_id=question, body_markdown="Secret."))
            reads.append(await read(db, actor, message_id))
            if len(reads) == answered_at:
                await tab.session()
            return reads[-1]

        monkeypatch.setattr(service, "request_status", answered_then_signed_out)
        monkeypatch.setattr(external_mail, "EXTERNAL_WAIT_POLL_SECONDS", 0)
        response = await tab.mail(path=f"{MAIL}/requests/{question}/wait?timeout_seconds=5")
    assert [status.answered for status in reads] == [False, True][-answered_at:]
    assert (response.status_code, response.json()) == (403, {"detail": "external_actor_credential_changed"})


@pytest.mark.parametrize("change", [
    "signed out", "signed out and in again", "in again", "expired in the lock wait", "revoked by an admin"])
async def test_sign_out_before_a_send_stores_nothing(change, session_maker, monkeypatch):  # noqa: F811
    async def stored():
        async with session_maker() as db:
            return [await db.scalar(select(func.count()).select_from(table)) for table in (MailMessage, MailReceipt)]

    async with open_tab(session_maker) as tab:
        root = (await tab.ask()).json()["message"]["id"]
        before, lock = await stored(), agent_mail_service.lock_actor_send_scope
        message = {"body_markdown": "Too late"}
        sends = [("messages", {"recipient_member_id": tab.recipient}), (f"threads/{root}/replies", {}),
                 ("broadcasts", {"audience_type": "team_preset", "audience_id": str(TEAM_ID)})]
        for path, target in sends:
            with monkeypatch.context() as patch:
                async def changed_after_the_entry_check(*args):
                    if change == "expired in the lock wait":
                        scope = await lock(*args)
                        patch.setattr(user_sessions, "_utc_now", lambda: datetime.utcnow() + timedelta(days=8))
                        return scope
                    if change == "revoked by an admin":
                        assert (await tab.person.post(f"{MAIL}/actors/{tab.id}/revoke")).status_code == 200
                        return await lock(*args)
                    if change != "in again":
                        await tab.session()
                    if change != "signed out":
                        await tab.sign_in_again()
                    return await lock(*args)

                patch.setattr(agent_mail_service, "lock_actor_send_scope", changed_after_the_entry_check)
                refused = await tab.mail("POST", f"{MAIL}/{path}", json={**message, **target})
            assert (refused.status_code, refused.json()) == (403, {"detail": "external_actor_send_forbidden"}), path
            assert await stored() == before
            if change == "revoked by an admin":
                assert (await tab.person.post(f"{MAIL}/actors/{tab.id}/restore")).status_code == 200
            await tab.sign_in_again()
            assert (await tab.mail("POST", f"{MAIL}/{path}", json={**message, **target})).status_code == 200, path
            before = await stored()


@pytest.mark.parametrize("required", [True, False], ids=["sign-in required", "sign-in not required"])
@pytest.mark.parametrize("sender", ["tab", "tool"])
async def test_a_send_after_a_revoke_is_refused_only_with_required_sign_in(
    sender, required, session_maker, monkeypatch,  # noqa: F811
):
    for name, value in {  # with the switch off, v4.6 signs in with these
        "github_oauth_client_id": "synthetic-client", "github_oauth_client_secret": "synthetic-secret",
        "operator_token": "synthetic-key", "synth_city_public_url": "https://factory.invalid",
        "mail_capability_tokens_required": True, "signin_required": required,
    }.items():
        monkeypatch.setattr(settings, name, value)
    async with open_tab(session_maker, "github") as tab:
        assert (await tab.ask()).status_code == 200
        if sender == "tool":
            async with session_maker() as db:
                created = await service.create_actor(db, external_mail.MailExternalActorCreate(
                    actor_key="fixture-supervisor", display_name="Fixture Supervisor"))
            tab.token, tab.id = created.token, created.actor.id
            async with session_maker.begin() as db:
                (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_actor_id = tab.id
        lock = agent_mail_service.lock_actor_send_scope

        async def send():
            sent = await tab.mail("POST", f"{MAIL}/messages", json={
                "recipient_member_id": tab.recipient, "body_markdown": "Hello"})
            async with session_maker() as db:
                return sent, await db.scalar(select(func.count()).where(MailMessage.kind == "message"))

        async def revoked_after_the_entry_check(*args):
            await tab.actor(revoked_at=datetime.utcnow())
            return await lock(*args)

        sent, messages = await send()
        assert (sent.status_code, messages) == (200, 1)
        monkeypatch.setattr(agent_mail_service, "lock_actor_send_scope", revoked_after_the_entry_check)
        sent, messages = await send()
        if required:
            assert (sent.status_code, sent.json(), messages) == (403, {"detail": "external_actor_send_forbidden"}, 1)
        else:
            assert (sent.status_code, messages) == (200, 2)  # as in v4.6
        assert not await tab.works()


@pytest.mark.parametrize("other_call", ["new tab", "own rotate"])
async def test_a_send_cannot_deadlock_with(other_call, session_maker):  # noqa: F811
    """PostgreSQL shows the deadlocks, SQLite does not. So this reads the statements that PostgreSQL would get."""
    statements = []

    def record(_connection, statement, *_):
        statements.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    def first(*starts, end=""):
        return next(i for i, sql in enumerate(statements) if sql.startswith(starts) and sql.endswith(end))

    async with session_maker.begin() as db:  # the policy lock takes the oldest user, and that is not this tab's
        db.add(FactoryUser(display_name="Oldest", role="admin"))
    async with open_tab(session_maker) as tab:
        engine = session_maker.kw["bind"].sync_engine
        event.listen(engine, "before_execute", record)
        try:
            # The other call locks a row that a send needs too. Then its insert checks the user row (a foreign key).
            if other_call == "new tab":
                assert (await tab.provision("new-tab")).status_code == 200
                assert first("SELECT", end="FOR UPDATE OF user_sessions") < first("INSERT INTO mail_external_actors")
            else:
                assert (await tab.person.post(f"{MAIL}/actors/{tab.id}/rotate")).status_code == 200
                assert first("UPDATE mail_external_actors") < first("INSERT INTO factory_audit_events")
            statements.clear()
            async with session_maker() as db:
                await agent_mail_service.lock_actor_send_scope(db, tab.id, ActorCredential.of(await tab.actor()))
        finally:
            event.remove(engine, "before_execute", record)
    # The send locks the user row first, for the policy lock, and lets that check pass.
    assert first("SELECT factory_users") < first("UPDATE user_sessions") < first("UPDATE mail_external_actors")
    of_the_user = [sql for sql in statements if sql.startswith("SELECT factory_users")]
    assert len(of_the_user) == 2 and all(sql.endswith("FOR NO KEY UPDATE") for sql in of_the_user)


async def test_a_session_of_another_user_opens_nothing(session_maker):  # noqa: F811
    async with open_tab(session_maker) as tab, session_maker() as db, callers.admin(tab.app, db):
        own = (await tab.actor()).browser_session_id
        await tab.actor(browser_session_id=await db.scalar(select(UserSession.id).where(UserSession.id != own)))
        assert not await tab.works()


async def test_other_tokens_are_unchanged(session_maker, signin_config, pane_client):  # noqa: F811
    """An external Supervisor's token has no session. A managed Supervisor has no token at all."""
    signin_config.signin_required = True
    async with session_maker() as db:
        created = await service.create_actor(db, external_mail.MailExternalActorCreate(
            actor_key="fixture-supervisor", display_name="Fixture Supervisor"))
    async with open_tab(session_maker) as tab:
        plain = sha256(created.token.encode()).hexdigest()
        await sign_out(tab)
        async with session_maker() as db:
            actor = await db.get_one(MailExternalActor, created.actor.id)
            assert (actor.token_hash, actor.browser_session_id) == (plain, None)
        assert await tab.works(token=created.token, address="203.0.113.9")
        async with session_maker() as db, callers.admin(tab.app, db) as admin:
            rotated = (await admin.post(f"{MAIL}/actors/{created.actor.id}/rotate")).json()["token"]
        assert await tab.works(token=rotated) and not await tab.works(token=created.token)
        async with session_maker.begin() as db:  # the browser form opens only a browser's row
            await db.execute(update(MailExternalActor).where(MailExternalActor.id == created.actor.id).values(
                token_hash="browser:" + sha256(rotated.encode()).hexdigest()))
        assert not await tab.works(token=rotated)
    managed = await pane_client.get(ME, headers=PANE_HEADERS)
    assert (managed.status_code, managed.json()["id"]) == (200, 41)
