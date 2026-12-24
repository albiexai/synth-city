"""Sign out everywhere ends all of one person's access, and nothing else (v4.7 SI-A6)."""
# ruff: noqa: F811  (`factory` is the shared pytest fixture imported from the local sign-in tests)

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app import database
from app.config import settings
from app.models.database import (
    FactoryAuditEvent, FactoryUser, MailExternalActor, SigninAttempt, SupervisorSession, UserSession,
)
from app.models.schemas import MailExternalActorCreate
from app.services import access_revocation, team_directors_service, user_sessions
from app.services.bridge_terminal_tokens import TicketPrincipal
from app.services.external_agent_mail_service import (
    ExternalAgentMailCredentialError, external_agent_mail_service as external_mail,
)
from app.services.factory_audit_service import derive_actor
from app.services.principal import Principal
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests import auth_clients as callers
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_local_signin import INVALID, LockQueue, answer, factory as factory, issue, redeem, refused

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

EVERYWHERE = f"{settings.api_v1_prefix}/auth/sign-out-everywhere"
ME = f"{settings.api_v1_prefix}/auth/me"
ENDED = (401, {"detail": "user_session_invalid"})
DIRECTOR = derive_actor(actor_kind="operator")


async def first_admin(maker):
    async with maker.begin() as db:
        return await bootstrap_user_id(db)


async def other_admin(maker):
    async with maker() as db:
        return await db.scalar(select(FactoryUser.id).where(FactoryUser.github_login == "other"))


async def sign_in(maker, user_id, client="browser", method="github"):
    """A new session: its number and its token."""
    async with maker.begin() as db:
        token = await create_session(db, user_id, client, None, method=method)
        return await db.scalar(select(UserSession.id).order_by(UserSession.id.desc()).limit(1)), token


async def live_sessions(maker):
    async with maker() as db:
        return set(await db.scalars(select(UserSession.id).where(UserSession.revoked_at.is_(None))))


async def end_all(maker, user_id, **options):
    async with maker.begin() as db:
        return await team_directors_service.end_all_access(db, user_id, reason="fixture", **options)


async def open_tab(maker, user_id, session_id):
    async with maker() as db:
        return await external_mail.provision_browser_actor(
            db, MailExternalActorCreate(actor_key="fixture-tab", display_name="Tab"), user_id, session_id, DIRECTOR)


def person(app, token, **headers):
    return callers._caller(app, {USER_SESSION_HEADER: token, **headers})


async def test_admission_number_keeps_old_browser_mail_out(factory):
    user_id = await first_admin(factory)
    kept, _ = await sign_in(factory, user_id)
    old = await open_tab(factory, user_id, kept)
    async with factory() as db:
        before = await db.scalar(select(FactoryUser.browser_actor_admission).where(FactoryUser.id == user_id))
    await end_all(factory, user_id, keep_session_id=kept)
    async with factory() as db:
        assert await db.scalar(
            select(FactoryUser.browser_actor_admission).where(FactoryUser.id == user_id)) == before + 1
        assert (await db.get_one(MailExternalActor, old.actor.id)).revoked_at is not None
        # The number alone refuses this: the row has the old one, and its session is still live.
        with pytest.raises(ExternalAgentMailCredentialError, match="external_actor_state_conflict"):
            await external_mail.change_actor_credential(db, old.actor.id, "restore", DIRECTOR)
    # The kept session's tab gets a new actor.
    assert (await open_tab(factory, user_id, kept)).actor.id != old.actor.id


@pytest.mark.parametrize("keeps", [False, True])
async def test_every_session_of_this_person_ends(factory, keeps):
    user_id, other = await first_admin(factory), await other_admin(factory)
    mine = [(await sign_in(factory, user_id, client, method))[0] for client, method in (
        ("browser", "github"), ("device", "github"), ("mobile", "github"), ("browser", "local"), ("device", "local"))]
    theirs, _ = await sign_in(factory, other)
    kept = {mine[3]} if keeps else set()
    assert await end_all(factory, user_id, keep_session_id=mine[3] if keeps else None) == 5 - len(kept)
    assert await live_sessions(factory) == {theirs} | kept


async def test_live_terminals_close_right_after_the_commit(factory, monkeypatch):
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    user_id, other = await first_admin(factory), await other_admin(factory)
    (ended, _), (kept, _), (theirs, _) = [await sign_in(factory, owner) for owner in (user_id, user_id, other)]
    close = {}
    for owner, session_id in ((user_id, ended), (user_id, kept), (other, theirs)):
        close[session_id] = AsyncMock()
        access_revocation.register(access_revocation.LiveConnection(
            f"everywhere-{session_id}", TicketPrincipal(owner, session_id, False), "fixture:0.0", 12, "34", True,
            close[session_id]))
    try:
        await access_revocation.drain()
        # No sweep runs in this test. Only the recheck after the commit can close a terminal.
        async with factory() as db:
            await team_directors_service.end_all_access(db, user_id, reason="fixture", keep_session_id=kept)
            await access_revocation.drain()
            close[ended].assert_not_awaited()
            await db.commit()
        await access_revocation.drain()
        close[ended].assert_awaited_once_with("access_ended")
        close[kept].assert_not_awaited()
        close[theirs].assert_not_awaited()
    finally:
        for session_id in close:
            access_revocation.unregister(f"everywhere-{session_id}")


async def test_unused_local_code_stops_working(factory, monkeypatch):
    user_id, other = await first_admin(factory), await other_admin(factory)
    code = await issue(factory)
    await end_all(factory, other)
    async with factory() as db:
        assert await db.scalar(select(SigninAttempt.id)) is not None
    # The redemption has seen the live code and waits for the lock.
    results, _ = await LockQueue(monkeypatch).run(refused(redeem(factory, code)), meanwhile=end_all(factory, user_id))
    assert results == [INVALID]
    assert await refused(redeem(factory, code)) == INVALID
    assert await live_sessions(factory) == set()


async def test_managed_supervisor_keeps_running(factory):
    user_id = await first_admin(factory)
    async with factory.begin() as db:
        actor = MailExternalActor(actor_key="managed", display_name="Managed", kind="supervisor", token_hash="0" * 64,
                                  owner_user_id=user_id)
        db.add(actor)
        await db.flush()
        db.add(SupervisorSession(actor_id=actor.id, owner_user_id=user_id, preset_id=1, scope_id=1,
                                 provider="claude-code", state="running", pane_id="%1"))
    await end_all(factory, user_id)
    async with factory() as db:
        session = await db.scalar(select(SupervisorSession))
        assert (session.state, session.pane_id, session.ended_at) == ("running", "%1", None)
        assert (await db.get_one(MailExternalActor, session.actor_id)).revoked_at is None


async def test_route_ends_the_callers_own_access(factory):
    user_id, other = await first_admin(factory), await other_admin(factory)
    (_, first), (_, second), (theirs, their_token) = [await sign_in(factory, owner) for owner in (user_id, user_id, other)]
    with callers.gated_app(factory) as app:
        async with person(app, first) as me, person(app, second) as phone, person(app, their_token) as them:
            assert answer(await me.post(EVERYWHERE)) == (200, {"ended_sessions": 2})
            for caller in (me, phone):
                refusal = await caller.get(ME)
                assert (refusal.status_code, refusal.json()) == ENDED
            assert (await them.get(ME)).status_code == 200
        # The emergency key acts on the first admin.
        await sign_in(factory, user_id)
        async with callers.emergency_key(app) as key:
            assert answer(await key.post(EVERYWHERE)) == (200, {"ended_sessions": 1})
        async with callers.anonymous(app) as nobody:
            assert (await nobody.post(EVERYWHERE)).status_code == 401
    assert await live_sessions(factory) == {theirs}
    async with factory() as db:
        events = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "user_signed_out_everywhere").order_by(FactoryAuditEvent.id))).all()
        assert [(e.actor_user_id, e.actor_credential, e.sanitized_reason) for e in events] == [
            (user_id, "session", "ended_sessions=2"), (user_id, "emergency_key", "ended_sessions=1")]


async def test_route_refuses_a_phone_and_the_switch_off(factory, monkeypatch):
    user_id = await first_admin(factory)
    session, token = await sign_in(factory, user_id)
    phone, phone_token = await sign_in(factory, user_id, "mobile")
    with callers.gated_app(factory) as app:
        async with callers.emergency_key(app) as key, person(app, phone_token) as mobile:
            for refusal in (await mobile.post(EVERYWHERE),
                            await key.post(EVERYWHERE, headers={USER_SESSION_HEADER: phone_token})):
                assert (refusal.status_code, refusal.json()) == (403, {"detail": "read_only_session"})
        for name, value in {
            "signin_required": False, "github_oauth_client_id": "synthetic-client",
            "github_oauth_client_secret": "synthetic-secret", "operator_token": "synthetic-key",
            "synth_city_public_url": "https://factory.invalid", "mail_capability_tokens_required": True,
        }.items():
            monkeypatch.setattr(settings, name, value)
        async with person(app, token) as caller, callers.anonymous(app) as nobody:
            for off in (await caller.post(EVERYWHERE), await nobody.post(EVERYWHERE)):
                assert answer(off) == (404, {"detail": "signin_not_configured"})
    assert await live_sessions(factory) == {session, phone}


async def test_late_request_of_an_ended_session_ends_nothing(factory, monkeypatch):
    user_id = await first_admin(factory)
    stolen, token = await sign_in(factory, user_id)
    async with factory.begin() as db:
        # Old enough that the request also writes its last use, which takes the writer lock.
        await db.execute(update(UserSession).values(last_used_at=user_sessions._utc_now() - timedelta(minutes=6)))
    take_lock, new = team_directors_service.serialize_policy_write, []

    async def after_a_new_sign_in(db):
        if not new:
            async with factory.begin() as other:
                await user_sessions.revoke_session(other, stolen, owner_id=user_id)
            new.append((await sign_in(factory, user_id))[0])
        await take_lock(db)

    monkeypatch.setattr(team_directors_service, "serialize_policy_write", after_a_new_sign_in)
    with callers.gated_app(factory) as app:
        async with person(app, token) as caller:
            late = await caller.post(EVERYWHERE)
    assert (late.status_code, late.json()) == ENDED
    assert await live_sessions(factory) == set(new)


async def test_recheck_locks_the_person_and_then_the_session(factory):
    """SQLite has one writer. On PostgreSQL these locks keep a sign-out and a new sign-in out until the commit."""
    user_id = await first_admin(factory)
    session_id, _ = await sign_in(factory, user_id)
    locks = []

    def record(execution):
        sql = " ".join(str(execution.statement.compile(dialect=postgresql.dialect())).split())
        if execution.is_select and " FOR " in sql:
            locks.append((sql.split(" FROM ")[1].split()[0], sql.split(" FOR ")[1]))

    event.listen(Session, "do_orm_execute", record)
    try:
        async with factory() as db:
            await team_directors_service.sign_out_everywhere(
                db, Principal(user_id, "admin", "session", "api", session_id=session_id))
    finally:
        event.remove(Session, "do_orm_execute", record)
    assert locks == [("factory_users", "NO KEY UPDATE"), ("user_sessions", "NO KEY UPDATE")]


async def test_removed_person_is_refused(factory):
    other = await other_admin(factory)
    async with factory.begin() as db:
        await db.execute(update(FactoryUser).where(FactoryUser.id == other).values(removed_at=user_sessions._utc_now()))
    with pytest.raises(team_directors_service.UserPolicyError) as refusal:
        await end_all(factory, other)
    assert refusal.value.status == 404


async def test_success_is_answered_after_the_commit(factory):
    user_id = await first_admin(factory)
    _, token = await sign_in(factory, user_id)
    seen = []
    with callers.gated_app(factory) as app:
        async def watched(scope, receive, send):
            async def on_send(message):
                if message["type"] == "http.response.start":
                    seen.append((message["status"], await live_sessions(factory)))
                await send(message)
            await app(scope, receive, on_send)

        async with person(watched, token) as caller:
            await caller.post(EVERYWHERE)
    assert seen == [(200, set())]


async def test_undoing_the_claim_ends_all_access(factory):
    user_id = await first_admin(factory)
    async with factory.begin() as db:
        await db.execute(update(FactoryUser).where(FactoryUser.id == user_id).values(
            github_login="claimed", github_user_id=7, browser_actor_admission=4))
    await sign_in(factory, user_id)
    code = await issue(factory)
    async with factory.begin() as db:
        await team_directors_service.unclaim_bootstrap(db, Principal(user_id, "admin", "emergency_key", "api"))
    async with factory() as db:
        user = await db.get_one(FactoryUser, user_id)
        assert (user.github_login, user.github_user_id, user.browser_actor_admission) == (None, None, 5)
    assert await live_sessions(factory) == set()
    assert await refused(redeem(factory, code)) == INVALID
