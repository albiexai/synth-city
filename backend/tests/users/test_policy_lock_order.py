"""One lock order for policy writes: the session's own write first and alone, then the policy lock (v4.7, #2885).

SQLite has one writer, so it shows the transactions but no deadlock. The races at the end need PostgreSQL. They and the
PostgreSQL half of the other cases are opt-in: set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database
(postgresql+asyncpg://...). Hosted CI has no PostgreSQL server, so it skips them; the PR records the local run.
"""
# ruff: noqa: F811  (shared pytest fixtures are imported)

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.database import (
    AgentTeamPreset, Base, FactoryAuditEvent, FactoryUser, GithubWorkItem, MailExternalActor, MailMessage,
    MailTeamMember, TeamDirector, TeamGithubScope, UserSession,
)
from app.models.schemas import MailExternalActorCreate, UnansweredRequestView
from app.services import github_issue_difficulty_service as difficulty
from app.services import team_directors_service as policy
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_team_service import agent_team_service
from app.services.external_agent_mail_service import external_agent_mail_service as external_mail
from app.services.factory_audit_service import derive_actor
from app.services.github_client import github_client
from app.services.github_team_idle_service import github_team_idle_service
from app.services.mail_request_stall_service import mail_request_stall_service
from app.services.principal import Principal
from app.services.user_sessions import USER_SESSION_HEADER, _utc_now, create_session, revoke_user_sessions
from tests import auth_clients as callers
from tests.test_auth_clients import TEAM_ID, session_maker as session_maker
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

POSTGRES = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
API = settings.api_v1_prefix
USERS, TEAMS = f"{API}/users", f"{API}/agent-teams/presets"
OLDEST, CALLER, TARGET = 1, 2, 3
WRITES = {
    "update a user": ("PATCH", f"{USERS}/{TARGET}", {"role": "admin"}, 200),
    "remove a user": ("DELETE", f"{USERS}/{TARGET}", None, 204),
    "add a Director": ("POST", f"{TEAMS}/{TEAM_ID}/directors", {"user_id": TARGET}, 201),
    "remove a Director": ("DELETE", f"{TEAMS}/{TEAM_ID}/directors/{OLDEST}", None, 204),
    "create a team": ("POST", TEAMS, {"name": "Late team", "slots": []}, 200),
}
needs_postgres = pytest.mark.skipif(
    not POSTGRES, reason="Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")
ENDED = (401, {"detail": "user_session_invalid"})


@pytest.fixture(params=[True, False], ids=["required", "switch-off"])
def required(request, signin_config, monkeypatch):
    """Sign-in is on in both cases. ``False`` is a v4.6 factory with GitHub sign-in."""
    signin_config.signin_required = request.param
    monkeypatch.setattr(settings, "signin_required", request.param)
    return request.param


def mode_id(value):
    """The id of a ``required`` value that is in one table with other names."""
    return ("required" if value else "switch-off") if isinstance(value, bool) else None


async def seed(maker):
    """Three invented people. The first two are admins and direct the team."""
    async with maker.begin() as db:
        db.add_all([
            FactoryUser(id=OLDEST, display_name="Oldest", github_login="oldest", github_user_id=4242, role="admin",
                        is_bootstrap=True),
            FactoryUser(id=CALLER, display_name="Caller", github_login="caller", role="admin"),
            FactoryUser(id=TARGET, display_name="Target", github_login="target", role="member"),
        ])
        await db.flush()
        db.add_all([TeamDirector(preset_id=TEAM_ID, user_id=user) for user in (OLDEST, CALLER)])


@asynccontextmanager
async def on_postgres():
    pytest.importorskip("asyncpg")
    schema = f"t2885_{uuid4().hex}"
    server = create_async_engine(POSTGRES)
    async with server.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(POSTGRES, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker.begin() as db:
            db.add(AgentTeamPreset(id=TEAM_ID, name="Fixture team", created_by="fixture", autonomy_enabled=False))
            for table in ("factory_users", "agent_team_presets"):  # A new row must not get an id of the fixture.
                await db.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), 100)"))
        yield maker
    finally:
        await engine.dispose()
        async with server.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await server.dispose()


@pytest_asyncio.fixture
async def postgres():
    async with on_postgres() as maker:
        await seed(maker)
        yield maker


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgresql", marks=needs_postgres)])
async def store(request, session_maker):
    if request.param == "postgresql":
        async with on_postgres() as maker:
            await seed(maker)
            yield maker
    else:
        await seed(session_maker)
        yield session_maker


async def sign_in(maker, user_id, *, renews=False):
    """A new session. With ``renews`` its next request writes the last use."""
    async with maker.begin() as db:
        token = await create_session(db, user_id, "browser", None)
        if renews:
            await db.execute(update(UserSession).where(UserSession.user_id == user_id)
                             .values(last_used_at=_utc_now() - timedelta(minutes=10)))
    return token


async def last_use(maker):
    async with maker() as db:
        return await db.scalar(select(UserSession.last_used_at))


async def policy_state(maker):
    """Everything that a policy write could change."""
    async with maker() as db:
        return [
            (await db.execute(select(FactoryUser.id, FactoryUser.role, FactoryUser.removed_at)
                              .order_by(FactoryUser.id))).all(),
            (await db.execute(select(TeamDirector.preset_id, TeamDirector.user_id)
                              .order_by(TeamDirector.preset_id, TeamDirector.user_id))).all(),
            (await db.scalars(select(AgentTeamPreset.name))).all(),
            await db.scalar(select(func.count()).select_from(FactoryAuditEvent)),
        ]


def before_the_lock(monkeypatch, write, action):
    """Run ``action`` once, after the route admitted the caller and before the write has the policy lock.

    A new team is in its transaction before the lock, so there it runs just before that insert. A module that the
    request imports for the first time keeps ``interrupted`` as its lock. A later call must only take the real lock:
    the request then writes, and a second ``action`` would wait for that write (#3065).
    """
    owner, name = ((agent_team_service, "_ensure_preset_name_is_unique") if write == "create a team"
                   else (policy, "serialize_policy_write"))
    original = getattr(owner, name)
    pending = [action]

    async def interrupted(*args, **options):
        if pending:
            monkeypatch.setattr(owner, name, original)
            await pending.pop()()
        return await original(*args, **options)

    monkeypatch.setattr(owner, name, interrupted)


async def call(app, token, write):
    method, path, body, _ = WRITES[write]
    async with callers._caller(app, {USER_SESSION_HEADER: token}) as caller:
        return await caller.request(method, path, json=body)


async def test_policy_lock_lets_a_foreign_key_check_pass():
    """FOR UPDATE would stop an insert that names the oldest user. Two policy writes still exclude each other."""
    db = AsyncMock()
    db.get_bind = lambda: SimpleNamespace(dialect=postgresql.dialect())
    await policy.serialize_policy_write(db)
    sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert " ".join(sql.split()).endswith("FOR NO KEY UPDATE")


# What the caller loses, and the answer with required sign-in. None: this write needs only what is left.
LOSSES = [
    *((write, "session", ENDED) for write in WRITES),
    *((write, "role and team", (403, {"detail": {"code": "admin_required"}}))
      for write in ("update a user", "remove a user")),
    *((write, "role and team", (403, {"detail": {"code": "not_team_director"}}))
      for write in ("add a Director", "remove a Director")),
    ("add a Director", "team", None),  # An admin may add a Director to every team.
    ("remove a Director", "team", (403, {"detail": {"code": "not_team_director"}})),
]


# With no refusal the answer is the same in both modes, so that case runs once, with required sign-in.
@pytest.mark.parametrize("required, write, loss, refusal", [
    (mode, *case) for case in LOSSES for mode in (True, False) if mode or case[2]
], indirect=["required"], ids=mode_id)
async def test_a_caller_who_lost_access_during_the_wait(write, loss, refusal, required, store, monkeypatch):
    token = await sign_in(store, CALLER)

    async def lose():
        async with store.begin() as db:
            if loss == "session":
                await revoke_user_sessions(db, CALLER, reason="fixture")
            else:
                if loss == "role and team":
                    await db.execute(update(FactoryUser).where(FactoryUser.id == CALLER).values(role="member"))
                await db.delete(await db.get_one(TeamDirector, (TEAM_ID, CALLER)))
                if write == "remove a Director":  # So the rule on the last Director does not refuse first.
                    db.add(TeamDirector(preset_id=TEAM_ID, user_id=TARGET))
        seen.append(await policy_state(store))

    seen = [await policy_state(store)]
    before_the_lock(monkeypatch, write, lose)
    with callers.gated_app(store) as app:
        response = await call(app, token, write)
    assert len(seen) == 2  # The caller lost the access during the request.
    if refusal is None or not required:  # Without required sign-in the answer is the one of v4.6.1.
        assert response.status_code == WRITES[write][3], response.json()
        return
    assert (response.status_code, response.json()) == refusal
    assert await policy_state(store) == seen[-1]


@pytest.mark.parametrize("required", [True], indirect=True, ids=mode_id)
async def test_only_the_last_use_is_saved_before_the_handler_works(required, store, monkeypatch):
    """The session's own write is over before the handler starts, and a late failure takes back only the handler's."""
    token = await sign_in(store, CALLER, renews=True)
    before, state = await last_use(store), await policy_state(store)
    seen = []

    async def look():
        seen.append((await last_use(store), await policy_state(store)))
        async with store.begin() as db:  # The request holds no lock: another connection can write.
            await db.execute(update(FactoryUser).where(FactoryUser.id == TARGET).values(display_name="Changed"))

    before_the_lock(monkeypatch, "create a team", look)
    # The team, its Director and their audit events are written when this fails.
    failure = AsyncMock(side_effect=ValueError("late failure"))
    monkeypatch.setattr("app.services.factory_audit_service.context_key_for", failure)
    with callers.gated_app(store) as app:
        response = await call(app, token, "create a team")
    assert (response.status_code, response.json()) == (400, {"detail": "late failure"})
    [(saved, untouched)] = seen
    assert saved > before and untouched == state
    assert await last_use(store) == saved
    assert await policy_state(store) == state


@needs_postgres
@pytest.mark.parametrize("renews", [True, False], ids=["renewed", "fresh"])
# A tab's rotate and revoke have the same assertions in both modes, so they run once, with required sign-in.
@pytest.mark.parametrize("required, request_name", [
    (True, "rotate"), (True, "revoke"), *((mode, write) for write in WRITES for mode in (True, False)),
], indirect=["required"], ids=mode_id)
@pytest.mark.parametrize("ending, user_id", [
    ("all access", OLDEST), ("all access", CALLER), ("undo claim", OLDEST), ("removal", CALLER),
])
async def test_ending_access_never_deadlocks_with_a_request_of_that_person(
    ending, user_id, request_name, renews, required, postgres, monkeypatch,
):
    """The end of access has the policy lock when the request arrives. Both finish, and no access is left."""
    if request_name == "remove a Director" and user_id == OLDEST:
        monkeypatch.setitem(WRITES, request_name, ("DELETE", f"{TEAMS}/{TEAM_ID}/directors/{CALLER}", None, 204))
    token = await sign_in(postgres, user_id, renews=renews)
    async with postgres() as db:
        session_id = await db.scalar(select(UserSession.id))
        tab = await external_mail.provision_browser_actor(
            db, MailExternalActorCreate(actor_key="fixture-tab", display_name="Tab"), user_id, session_id,
            derive_actor(actor_kind="operator"))
    has_lock, take_lock = asyncio.Event(), policy.serialize_policy_write

    async def hold(db):
        await take_lock(db)
        if not has_lock.is_set():
            has_lock.set()
            await asyncio.sleep(0.15)  # The request comes in now and takes what it can.

    async def end():
        key = Principal(OLDEST, "admin", "emergency_key", "api")
        async with postgres.begin() as db:
            if ending == "all access":
                await policy.end_all_access(db, user_id, reason="fixture")
            elif ending == "undo claim":
                await policy.unclaim_bootstrap(db, key)
            else:
                await policy.remove_user(db, key, user_id)

    async def request(app):
        await asyncio.wait_for(has_lock.wait(), 5)
        if request_name in WRITES:
            return await call(app, token, request_name)
        async with callers._caller(app, {USER_SESSION_HEADER: token}) as caller:
            return await caller.post(f"{API}/external/agent-mail/actors/{tab.actor.id}/{request_name}")

    monkeypatch.setattr(policy, "serialize_policy_write", hold)
    with callers.gated_app(postgres) as app:  # A deadlock is an exception here, in one or the other.
        _, response = await asyncio.wait_for(asyncio.gather(end(), request(app)), 20)
    if request_name in WRITES and required:
        assert (response.status_code, response.json()) == ENDED
    elif response.status_code == 400:  # As in v4.6.1: the creator of a team was removed first.
        assert (request_name, ending, response.json()) == ("create a team", "removal", {"detail": "User not found"})
    else:  # The request finished first, or it found the credential already ended.
        assert response.status_code in {200, 201, 204, 404, 409}, response.json()
    async with postgres() as db:
        assert not (await db.scalars(select(UserSession.id).where(UserSession.revoked_at.is_(None)))).all()
        assert not (await db.scalars(select(MailExternalActor.id).where(MailExternalActor.revoked_at.is_(None)))).all()


async def issue_in_triage(db, monkeypatch):
    """An issue of the team, on a GitHub that keeps its labels in the returned set."""
    team = await db.get_one(AgentTeamPreset, TEAM_ID)
    team.autonomy_enabled = True
    scope = TeamGithubScope(preset_id=TEAM_ID, repo_owner="o", repo_name="r", repo_path="/fixture",
                            github_auth_mode="ambient")
    db.add(scope)
    await db.flush()
    item = GithubWorkItem(scope_id=scope.id, issue_number=5, issue_title="Fixture", dispatch_status="dispatched",
                          issue_url="https://github.com/o/r/issues/5", github_updated_at=_utc_now())
    db.add(item)
    await db.flush()
    labels = set()

    async def get_issue(*_, **__):
        return {"state": "open", "labels": [{"name": label} for label in labels]}

    async def set_labels(*_, requested, **__):
        labels.add(requested)

    monkeypatch.setattr(github_client, "get_issue", get_issue)
    monkeypatch.setattr(github_client, "update_issue_difficulty_labels", set_labels)
    return item.id, labels


@pytest.mark.parametrize("first", ["the change", "the write"])
@pytest.mark.parametrize("change", ["revoke", "rotate"])
@pytest.mark.parametrize("write, refusal", [
    ("actor-ack", (403, "external_actor_credential_changed")), ("check-in", (403, "supervisor_actor_not_bound")),
    ("difficulty", (403, "supervisor_actor_not_bound"))])
async def test_a_mail_write_and_the_end_of_its_credential_take_turns(
    write, refusal, change, first, store, signin_config, monkeypatch,
):
    """The first one has the actor's row, and the other waits for its commit. Only a write that came first is stored."""
    signin_config.signin_required = True
    monkeypatch.setattr(settings, "signin_required", True)
    # A check-in reads these after its commit. They are not part of this case.
    monkeypatch.setattr(github_team_idle_service, "projection", AsyncMock(return_value=[]))
    monkeypatch.setattr(mail_request_stall_service, "projection", AsyncMock(
        return_value=UnansweredRequestView(items=[], complete=True)))
    mail = external_mail
    async with store() as db:
        tool = await mail.create_actor(db, MailExternalActorCreate(actor_key="fixture-tool", display_name="Tool"))
    async with store.begin() as db:
        member = MailTeamMember(identity_key="fixture", display_name="Recipient", repo_id="fixture",
                                repo_path="/fixture", repo_name="fixture", team_preset_id=TEAM_ID)
        db.add(member)
        await db.flush()
        question = MailMessage(kind="context_request", sender_actor_id=tool.actor.id, sender_type="external_actor",
                               recipient_member_id=member.id, audience_type="member", audience_id=str(member.id),
                               body_markdown="Fixture question", request_status="answered")
        db.add(question)
        (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_actor_id = tool.actor.id
        item_id, labels = await issue_in_triage(db, monkeypatch)
    method, path, body = {
        "actor-ack": ("POST", f"requests/{question.id}/actor-ack", None),
        "check-in": ("POST", "supervisor-checkin", {
            "preset_id": TEAM_ID, "next_check_at": f"{_utc_now() + timedelta(minutes=5)}Z"}),
        "difficulty": ("PUT", f"work-items/{item_id}/difficulty", {"difficulty": "high"})}[write]
    locks_left = 3 if (write, first) == ("difficulty", "the write") else 1  # It has three transactions. Hold the last.
    owner, name = (mail, "_audit_credential_change") if first == "the change" else (agent_mail_service, "_lock_actor")
    has_row, original = asyncio.Event(), getattr(owner, name)

    async def hold(*args):
        nonlocal locks_left
        result = await original(*args)
        locks_left -= 1
        if locks_left == 0:
            has_row.set()
            done, _ = await asyncio.wait({later}, timeout=0.3)
            assert not done  # It waits for this commit.
        return result

    async def end():
        async with store() as db:
            await mail.change_actor_credential(db, tool.actor.id, change, derive_actor(actor_kind="operator"))

    async def request():
        async with callers._caller(app, {"Authorization": f"Bearer {tool.token}"}) as caller:
            return await caller.request(method, f"{API}/external/agent-mail/{path}", json=body)

    async def after(event, call):
        await asyncio.wait_for(event.wait(), 5)
        return await call()

    async def let_in_first(*args, **options):
        """The request is let in before the change has the row, and it writes after that."""
        actor = await authenticate(*args, **options)
        let_in.set()
        await asyncio.wait_for(has_row.wait(), 5)
        return actor

    let_in, authenticate = asyncio.Event(), mail.authenticate_actor
    monkeypatch.setattr(owner, name, hold)
    with callers.gated_app(store) as app:
        if first == "the change":
            monkeypatch.setattr(mail, "authenticate_actor", let_in_first)
            later = asyncio.create_task(request())
            await asyncio.wait_for(after(let_in, end), 20)
            response = await asyncio.wait_for(later, 20)
        else:
            later = asyncio.create_task(after(has_row, end))
            response = await asyncio.wait_for(request(), 20)
            await asyncio.wait_for(later, 20)
    async with store() as db:
        status = (await db.get_one(MailMessage, question.id)).request_status
        checked = (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_checked_at
        proof = (await db.get_one(GithubWorkItem, item_id)).issue_difficulty_provenance
    stored = {"actor-ack": status == "acknowledged", "check-in": checked is not None,
              "difficulty": proof is not None and labels == {"difficulty:high"}}
    if first == "the write":
        assert response.status_code == 200, response.json()
        assert [name for name, done in stored.items() if done] == [write]
    else:
        assert (response.status_code, response.json()["detail"]) == refusal
        assert not any(stored.values()) and not labels


@needs_postgres
async def test_a_difficulty_change_never_deadlocks_with_a_send_about_the_same_issue(
    postgres, signin_config, monkeypatch,
):
    """A send locks its actor and then the issue's scope. A deadlock is an exception here, in one or the other."""
    signin_config.signin_required = True
    monkeypatch.setattr(settings, "signin_required", True)
    async with postgres() as db:
        tool = await external_mail.create_actor(
            db, MailExternalActorCreate(actor_key="fixture-tool", display_name="Tool"))
    async with postgres.begin() as db:
        (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_actor_id = tool.actor.id
        item_id, labels = await issue_in_triage(db, monkeypatch)
    has_repository, lock_repository = asyncio.Event(), difficulty._lock_repository

    async def hold(*args):
        locked = await lock_repository(*args)
        if not has_repository.is_set():
            has_repository.set()
            await asyncio.sleep(0.3)  # The send comes in now and takes what it can.
        return locked

    async def send(caller):
        await asyncio.wait_for(has_repository.wait(), 5)
        return await caller.post(f"{API}/external/agent-mail/broadcasts", json={
            "audience_type": "work_item", "audience_id": str(item_id), "body_markdown": "Fixture"})

    monkeypatch.setattr(difficulty, "_lock_repository", hold)
    with callers.gated_app(postgres) as app:
        async with callers._caller(app, {"Authorization": f"Bearer {tool.token}"}) as caller:
            change, sent = await asyncio.wait_for(asyncio.gather(caller.put(
                f"{API}/external/agent-mail/work-items/{item_id}/difficulty", json={"difficulty": "high"},
            ), send(caller)), 20)
    assert (change.status_code, labels) == (200, {"difficulty:high"}), change.json()
    assert sent.status_code == 200, sent.json()
