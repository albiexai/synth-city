"""A browser tab's Mail token ends with the session that made it (v4.7 SI-A5b)."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import _run_sqlite_compat_migrations
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactoryUser, GithubWorkItem, MailExternalActor, MailMessage,
    MailReceipt, TeamGithubScope, UserSession,
)
from app.models.schemas import MailMessageCreate
from app.services import external_agent_mail_service as external_mail
from app.services import github_issue_difficulty_service as difficulty
from app.services import operations_health_service, user_sessions
from app.services.agent_mail_service import ActorCredential, agent_mail_service
from app.services.github_client import github_client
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

    async def sign_in_again(self, method="local"):
        """The same person and the same tab, with a new session."""
        user_id = (await self.actor()).browser_user_id
        async with self.sessions.begin() as db:
            token = await create_session(db, user_id, "browser", None, method=method)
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


SEND_REFUSED = (403, {"detail": "external_actor_send_forbidden"})
CHANGED = {"detail": "external_actor_credential_changed"}
REFUSALS = {"message": SEND_REFUSED, "reply": SEND_REFUSED, "broadcast": SEND_REFUSED, "ack": (400, CHANGED),
            "actor-ack": (403, CHANGED), "check-in": (403, {"detail": "supervisor_actor_not_bound"})}


async def write(tab, name):
    """One write of an actor that supervises the team. The request ``tab.root`` is its own."""
    body = {"body_markdown": "Hello"}
    path, body = {
        "message": ("messages", {"recipient_member_id": tab.recipient, **body}),
        "reply": (f"threads/{tab.root}/replies", body),
        "broadcast": ("broadcasts", {"audience_type": "team_preset", "audience_id": str(TEAM_ID), **body}),
        "ack": (f"requests/{tab.root}/ack", None),
        "actor-ack": (f"requests/{tab.root}/actor-ack", None),
        "check-in": ("supervisor-checkin", {
            "preset_id": TEAM_ID, "next_check_at": f"{datetime.utcnow() + timedelta(minutes=5)}Z"}),
    }[name]
    return await tab.mail("POST", f"{MAIL}/{path}", json=body)


async def supervise(tab, *, tool=False):
    """Bind this tab, or an outside tool in its place, and let it ask one question."""
    if tool:
        async with tab.sessions() as db:
            created = await service.create_actor(db, external_mail.MailExternalActorCreate(
                actor_key="fixture-supervisor", display_name="Fixture Supervisor"))
        tab.token, tab.id = created.token, created.actor.id
    async with tab.sessions.begin() as db:
        (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_actor_id = tab.id
    tab.root = (await tab.ask()).json()["message"]["id"]


async def written(tab, *, answered=False):
    """What a write of this actor could change. ``answered`` first makes the question ready for an acknowledgement."""
    async with tab.sessions.begin() as db:
        if answered:
            (await db.get_one(MailMessage, tab.root)).request_status = "answered"
        return [(await db.get_one(MailMessage, tab.root)).request_status,
                (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_checked_at,
                *[await db.scalar(select(func.count()).select_from(table)) for table in (MailMessage, MailReceipt)]]


@pytest.mark.parametrize("required", [True, False], ids=["sign-in required", "sign-in not required"])
@pytest.mark.parametrize("sender, change", [
    ("tab", "revoke"), ("tab", "rotate"), ("tab", "session"), ("tool", "revoke"), ("tool", "rotate")])
async def test_a_credential_that_ends_in_flight_writes_only_without_required_sign_in(
    sender, change, required, session_maker, monkeypatch,  # noqa: F811
):
    for name, value in {  # with the switch off, v4.6 signs in with these
        "github_oauth_client_id": "synthetic-client", "github_oauth_client_secret": "synthetic-secret",
        "operator_token": "synthetic-key", "synth_city_public_url": "https://factory.invalid",
        "mail_capability_tokens_required": True, "signin_required": required,
    }.items():
        monkeypatch.setattr(settings, name, value)
    async with open_tab(session_maker, "github") as tab:
        await supervise(tab, tool=sender == "tool")

        async def admin(action):
            response = await tab.person.post(f"{MAIL}/actors/{tab.id}/{action}")
            assert response.status_code == 200
            tab.token = response.json().get("token", tab.token)

        for name, refusal in REFUSALS.items():
            before, old, let_in = await written(tab, answered=True), tab.token, service.authenticate_actor

            async def ended_after_the_entry_check(*args, **options):
                actor = await let_in(*args, **options)
                await (tab.session() if change == "session" else admin(change))
                return actor

            with monkeypatch.context() as patch:
                patch.setattr(service, "authenticate_actor", ended_after_the_entry_check)
                response = await write(tab, name)
            if required:
                if change == "session" and refusal == SEND_REFUSED:  # the check before the first write
                    refusal = REFUSALS["check-in"]
                assert (response.status_code, response.json()) == refusal, name
                assert await written(tab) == before, name
            else:
                assert response.status_code == 200, name  # as in v4.6
                assert await written(tab) != before, name
            assert await tab.works(token=old) is (change == "session" and not required), name
            if change == "revoke":
                await admin("restore")
            elif change == "session":
                await tab.sign_in_again("github")
            before = await written(tab, answered=True)
            assert (await write(tab, name)).status_code == 200, name
            assert await written(tab) != before, name


@pytest.mark.parametrize("name, wait", [
    ("ack", "actor"), ("ack", "request"), ("actor-ack", "actor"), ("actor-ack", "request"), ("check-in", "actor"),
    ("check-in", "last")])
async def test_a_session_that_expires_in_a_lock_wait_writes_nothing(
    name, wait, session_maker, monkeypatch,  # noqa: F811
):
    lock_actor, get, flush = agent_mail_service._lock_actor, AsyncSession.get, AsyncSession.flush
    resolve = operations_health_service.resolve_uncovered_notices

    def expire():
        monkeypatch.setattr(user_sessions, "_utc_now", lambda: datetime.utcnow() + timedelta(days=8))

    async def waited_for_the_actor(*args):
        actor = await lock_actor(*args)
        expire()
        return actor

    async def waited_for_the_request(db, table, key, **options):
        row = await get(db, table, key, **options)
        if table is MailMessage and options.get("with_for_update"):
            expire()
        return row

    async def waited_for_the_last_write(db, *args):
        await flush(db, *args)
        expire()

    async def after_the_team_row(*args, **options):
        await resolve(*args, **options)
        monkeypatch.setattr(AsyncSession, "flush", waited_for_the_last_write)

    async with open_tab(session_maker) as tab:
        await supervise(tab)
        before = await written(tab, answered=True)
        if wait == "actor":
            monkeypatch.setattr(agent_mail_service, "_lock_actor", waited_for_the_actor)
        elif wait == "last":
            monkeypatch.setattr(operations_health_service, "resolve_uncovered_notices", after_the_team_row)
        else:
            monkeypatch.setattr(AsyncSession, "get", waited_for_the_request)
        response = await write(tab, name)
        assert (response.status_code, response.json()) == REFUSALS[name]
        assert await written(tab) == before


async def triage(tab, monkeypatch):
    """An issue of the tab's team in triage, on a GitHub that runs ``remote.during[step]`` in the step's request."""
    async with tab.sessions.begin() as db:
        (await db.get_one(AgentTeamPreset, TEAM_ID)).autonomy_enabled = True
        scope = TeamGithubScope(preset_id=TEAM_ID, repo_owner="o", repo_name="r", repo_path="/fixture",
                                github_auth_mode="ambient")
        db.add(scope)
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=5, issue_title="Fixture", dispatch_status="dispatched",
                              issue_url="https://github.com/o/r/issues/5", github_updated_at=datetime.utcnow())
        db.add(item)
    remote = SimpleNamespace(labels={"difficulty:low"}, during={}, item_id=item.id)

    async def get_issue(*_, **__):
        await remote.during.pop("read", AsyncMock())()
        return {"state": "open", "labels": [{"name": label} for label in remote.labels]}

    async def set_labels(*_, previous, requested, **__):
        remote.labels = remote.labels - previous | {requested}
        await remote.during.pop("write", AsyncMock())()

    monkeypatch.setattr(github_client, "get_issue", get_issue)
    monkeypatch.setattr(github_client, "update_issue_difficulty_labels", set_labels)
    return remote


@pytest.mark.parametrize("change, step, required", [
    *(("session", step, required) for step in ("entry", "read", "write") for required in (True, False)),
    ("expiry", "entry", True), ("expiry", "read", True), ("expiry", "write", True),
    ("revoke", "write", True), ("rotate", "entry", True), ("rotate", "write", True)])
async def test_a_difficulty_change_stops_when_its_credential_ends(
    change, step, required, session_maker, monkeypatch,  # noqa: F811
):
    """GitHub keeps a label that it already has, so an end during that request makes the result uncertain."""
    for name, value in {
        "github_oauth_client_id": "synthetic-client", "github_oauth_client_secret": "synthetic-secret",
        "operator_token": "synthetic-key", "synth_city_public_url": "https://factory.invalid",
        "mail_capability_tokens_required": True, "signin_required": required,
    }.items():
        monkeypatch.setattr(settings, name, value)
    let_in, lock_actor, lock_repository = (
        service.authenticate_actor, agent_mail_service.lock_actor_credential, difficulty._lock_repository)
    locks = []

    async def expired_in_the_last_wait(*args):
        locks.append("repository")
        locked = await lock_repository(*args)
        if change == "expiry" and len(locks) == {"entry": 2, "read": 4, "write": 6}[step]:
            monkeypatch.setattr(user_sessions, "_utc_now", lambda: datetime.utcnow() + timedelta(days=8))
        return locked

    async def lock_the_actor(*args):
        locks.append("actor")
        await lock_actor(*args)

    async with open_tab(session_maker, "github") as tab:
        await supervise(tab)
        remote = await triage(tab, monkeypatch)

        async def end():  # On its own connection, so the request holds no write lock here.
            if change == "session":
                await tab.session()
            elif change != "expiry":
                assert (await tab.person.post(f"{MAIL}/actors/{tab.id}/{change}")).status_code == 200

        async def ended_after_the_entry_check(*args, **options):
            actor = await let_in(*args, **options)
            await end()
            return actor

        if step == "entry":
            monkeypatch.setattr(service, "authenticate_actor", ended_after_the_entry_check)
        else:
            remote.during[step] = end
        monkeypatch.setattr(difficulty, "_lock_repository", expired_in_the_last_wait)
        monkeypatch.setattr(agent_mail_service, "lock_actor_credential", lock_the_actor)
        response = await tab.mail(
            "PUT", f"{MAIL}/work-items/{remote.item_id}/difficulty", json={"difficulty": "high"})
        async with session_maker() as db:
            proof = (await db.get_one(GithubWorkItem, remote.item_id)).issue_difficulty_provenance
            outcomes = (await db.scalars(select(FactoryAuditEvent.action_outcome).where(
                FactoryAuditEvent.event_kind == "issue_difficulty_changed"))).all()
    if not required:  # as in v4.6
        assert (response.status_code, remote.labels, outcomes) == (200, {"difficulty:high"}, ["applied"])
        assert proof["source"] == "supervisor" and "actor" not in locks
        return
    if step == "write":
        assert (response.status_code, response.json()) == (502, {"detail": "difficulty_write_uncertain"})
        assert (remote.labels, proof, outcomes) == ({"difficulty:high"}, None, ["uncertain"])
    else:
        assert (response.status_code, response.json()) == (403, {"detail": "supervisor_actor_not_bound"})
        assert (remote.labels, proof, outcomes) == ({"difficulty:low"}, None, [])
    # A send locks its actor before the issue's scope, so the other order could deadlock on PostgreSQL.
    assert locks[0] == "actor"
    if step == "write":  # The refusal rolls back, so the record takes the repository again.
        assert locks == ["actor", "repository"] * 3 + ["repository"] * (change == "expiry")


async def test_a_rotation_refuses_one_running_request_of_a_pane(
    user_store, signin_config, pane_client, monkeypatch,  # noqa: F811
):
    """A pane does not use the token, so its next request works."""
    signin_config.signin_required = True
    monkeypatch.setattr(settings, "signin_required", True)
    lock = agent_mail_service._lock_actor

    async def rotated_before_the_lock(*args):
        monkeypatch.setattr(agent_mail_service, "_lock_actor", lock)
        async with user_store() as db:
            await service.change_actor_credential(
                db, 41, "rotate", {"actor_kind": "operator", "actor_reference": "fixture"})
        return await lock(*args)

    monkeypatch.setattr(agent_mail_service, "_lock_actor", rotated_before_the_lock)
    answers = [await pane_client.post(f"{MAIL}/supervisor-checkin", headers=PANE_HEADERS, json={
        "preset_id": 11, "next_check_at": f"{datetime.utcnow() + timedelta(minutes=5)}Z"}) for _ in range(2)]
    assert [answer.status_code for answer in answers] == [403, 200]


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
            credential = ActorCredential.of(await tab.actor())
            for lock, user_reads in ((agent_mail_service.lock_actor_send_scope, 2),
                                     (agent_mail_service.lock_actor_credential, 1)):
                statements.clear()
                async with session_maker() as db:
                    await lock(db, tab.id, credential)
                # A send, or another write, locks the user row first, for the policy lock, and lets that check pass.
                assert (first("SELECT factory_users") < first("UPDATE user_sessions")
                        < first("UPDATE mail_external_actors"))
                of_the_user = [sql for sql in statements if sql.startswith("SELECT factory_users")]
                assert len(of_the_user) == user_reads
                assert all(sql.endswith("FOR NO KEY UPDATE") for sql in of_the_user)
        finally:
            event.remove(engine, "before_execute", record)
        for ended in (None, credential):  # A refused write holds no lock: another connection can write.
            async with session_maker() as db:
                with pytest.raises(PermissionError, match="external_actor_credential_changed"):
                    await agent_mail_service.lock_actor_credential(db, tab.id, ended)
                await tab.session(expires_at=datetime.utcnow() - timedelta(seconds=1))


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
