"""An admin registers an outside tool from a session, without the emergency key (v4.7 SI-A5c)."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException, Request, Response
from sqlalchemy import event as sql_event
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.api.v1 import external_agent_mail as external_routes
from app.config import settings
from app.models.database import FactoryAuditEvent, FactoryUser, MailExternalActor, UserSession
from app.models.schemas import MailExternalActorCreate
from app.services import external_agent_mail_service as external_mail
from app.services import user_sessions
from tests import auth_clients as callers
from tests.test_auth_clients import TEAM_ID
from tests.test_auth_clients import session_maker as session_maker

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
ACTORS = f"{API}/external/agent-mail/actors"
BODY = {"actor_key": "outside-supervisor", "display_name": "Outside", "kind": "supervisor", "register_external": True}
HERE = {"base_url": "http://localhost:8000"}


def person(app, db, role="admin", method="github", **options):
    """Signed in, in a browser on the factory's own computer unless ``options`` say otherwise."""
    return callers._person(app, db, role, method=method, **{**HERE, **options})


def answer(response):
    assert not response.is_success or response.headers["cache-control"] == "no-store"
    return response.status_code, response.json()


async def rows(maker, statement):
    async with maker() as db:
        return (await db.scalars(statement)).all()


async def actors(maker):
    return await rows(maker, select(MailExternalActor).order_by(MailExternalActor.id))


async def works(app, token):
    async with callers._caller(app, {"Authorization": f"Bearer {token}"}, **HERE) as tool:
        return (await tool.get(f"{ACTORS}/me")).status_code == 200


@pytest.mark.parametrize("method", ["local", "github"])
async def test_admin_registers_a_tool_that_can_supervise(session_maker, method):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db, method=method, directs=TEAM_ID) as admin:
            status, body = answer(await admin.post(ACTORS, json=BODY))
            assert status == 200
            [actor], [owner] = await actors(session_maker), await rows(session_maker, select(FactoryUser.id))
            assert (actor.actor_key, actor.kind, actor.owner_user_id) == ("outside-supervisor", "supervisor", owner)
            assert (actor.browser_user_id, actor.browser_admission, actor.browser_session_id) == (None, None, None)
            bound = await admin.put(f"{API}/agent-teams/presets/{TEAM_ID}/supervisor", json={"actor_id": actor.id})
            assert bound.status_code == 200, bound.text
        # The tool has its own credential, also after the admin has signed out.
        async with session_maker.begin() as db:
            await db.execute(update(UserSession).values(revoked_at=user_sessions._utc_now()))
        async with callers._caller(app, {"Authorization": f"Bearer {body['token']}"}, **HERE) as tool:
            checkin = await tool.post(f"{API}/external/agent-mail/supervisor-checkin", json={
                "preset_id": TEAM_ID, "next_check_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat()})
            assert checkin.status_code == 200, checkin.text


@pytest.mark.parametrize("role,elsewhere,refusal", [
    ("member", {}, "admin_required"),
    ("admin", {"address": "203.0.113.9"}, "local_request_required"),
    ("admin", {"base_url": "https://factory.invalid"}, "local_request_required"),
])
async def test_only_an_admin_on_this_computer(session_maker, role, elsewhere, refusal):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db, role, directs=TEAM_ID, **elsewhere) as caller:
            assert answer(await caller.post(ACTORS, json=BODY)) == (403, {"detail": refusal})
    assert await actors(session_maker) == []


@pytest.mark.parametrize("change,refusal", [
    (update(UserSession).values(revoked_at=datetime(2026, 1, 1)), (401, {"detail": "user_session_invalid"})),
    (update(FactoryUser).values(role="member"), (403, {"detail": "admin_required"})),
])
async def test_access_that_ends_while_the_request_waits(session_maker, monkeypatch, change, refusal):  # noqa: F811
    take_lock = external_mail.serialize_policy_write

    async def after_the_change(db):
        async with session_maker.begin() as other:
            await other.execute(change)
        await take_lock(db)

    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db) as admin:
            monkeypatch.setattr(external_mail, "serialize_policy_write", after_the_change)
            assert answer(await admin.post(ACTORS, json=BODY)) == refusal
    assert await actors(session_maker) == []


@pytest.mark.parametrize("method", ["local", "github"])
async def test_session_that_expires_while_its_row_is_locked(session_maker, monkeypatch, method):  # noqa: F811
    """PostgreSQL can wait for the session's row after the policy lock. The time must be read after that wait."""
    waited = []

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return user_sessions._utc_now() + timedelta(days=400 * len(waited))

    def wait_for_the_row(execution):
        locks = getattr(execution.statement, "_for_update_arg", None)
        if locks is not None and [table.name for table in locks.of or []] == ["user_sessions"]:
            waited.append(execution)

    monkeypatch.setattr(external_mail, "datetime", Clock)
    sql_event.listen(Session, "do_orm_execute", wait_for_the_row)
    try:
        with callers.gated_app(session_maker) as app:
            async with session_maker() as db, person(app, db, method=method) as admin:
                assert answer(await admin.post(ACTORS, json=BODY)) == (401, {"detail": "user_session_invalid"})
    finally:
        sql_event.remove(Session, "do_orm_execute", wait_for_the_row)
    assert len(waited) == 1 and await actors(session_maker) == []
    assert await rows(session_maker, select(FactoryAuditEvent.id).where(
        FactoryAuditEvent.event_kind == "external_actor_registered")) == []


async def test_existing_key_is_refused_and_keeps_its_token(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db) as admin:
            token = (await admin.post(ACTORS, json=BODY)).json()["token"]
            again = await admin.post(ACTORS, json={**BODY, "display_name": "Someone else"})
            assert answer(again) == (409, {"detail": "external_actor_key_exists"})
        assert await works(app, token)
    assert [actor.display_name for actor in await actors(session_maker)] == ["Outside"]
    assert len(await rows(session_maker, select(FactoryAuditEvent.id).where(
        FactoryAuditEvent.event_kind == "external_actor_registered"))) == 1


async def test_registration_is_audited_without_the_token(session_maker, monkeypatch):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db) as admin:
            token = (await admin.post(ACTORS, json=BODY)).json()["token"]
            [actor], [owner] = await actors(session_maker), await rows(session_maker, select(FactoryUser.id))
            [event] = await rows(session_maker, select(FactoryAuditEvent).where(
                FactoryAuditEvent.event_kind == "external_actor_registered"))
            assert (event.actor_user_id, event.actor_credential, event.action_outcome) == (owner, "session", "applied")
            assert event.context_snapshot["external_actor_id"] == actor.id
            assert event.after_values == {"kind": "supervisor"}
            stored = json.dumps({column.key: getattr(event, column.key) for column in event.__table__.columns}, default=str)
            assert token not in stored and actor.token_hash not in stored

            # Without its record there is no actor.
            async def broken(*_args, **_kwargs):
                raise external_mail.audit.AuditWriteError("fixture")

            monkeypatch.setattr(external_mail.audit, "record_event", broken)
            lost = await admin.post(ACTORS, json={**BODY, "actor_key": "second-tool"})
            assert answer(lost) == (503, {"detail": "external_actor_audit_unavailable"})
    assert [row.actor_key for row in await actors(session_maker)] == ["outside-supervisor"]


@pytest.mark.parametrize("value", ["yes", 1, None])
async def test_session_must_send_a_boolean(session_maker, value):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db) as admin:
            refusal = await admin.post(ACTORS, json={**BODY, "register_external": value})
            assert (refusal.status_code, refusal.json()) == (422, {"detail": "register_external_must_be_boolean"})
    assert await actors(session_maker) == []


@pytest.mark.parametrize("sent", [{}, {"register_external": False}])
async def test_session_without_the_field_gets_its_tab(session_maker, sent):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db, "member") as member:
            assert (await member.post(ACTORS, json={"actor_key": "tab", "display_name": "Tab", **sent})).status_code == 200
    [actor] = await actors(session_maker)
    assert actor.actor_key.startswith("browser-") and actor.browser_user_id and actor.owner_user_id is None


@pytest.mark.parametrize("value", [True, "yes"])
async def test_field_changes_nothing_for_the_key(session_maker, value):  # noqa: F811
    body = {**BODY, "register_external": value}
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, person(app, db) as admin, callers.emergency_key(app) as key:
            old = await key.post(ACTORS, json=body)
            assert old.status_code == 200
            # The key rotates an existing key, as before. Together with a session it is still the key.
            both = await admin.post(ACTORS, json=body, headers={"X-Synth-City-Operator-Token": callers.EMERGENCY_KEY})
            assert both.status_code == 200 and both.json()["actor"]["id"] == old.json()["actor"]["id"]
            assert await works(app, both.json()["token"]) and not await works(app, old.json()["token"])
            [actor] = await actors(session_maker)
            assert (actor.owner_user_id, actor.browser_user_id) == (None, None)
    assert [row.browser_user_id is not None for row in await actors(session_maker)] == [False]
    assert await rows(session_maker, select(func.count()).select_from(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "external_actor_registered")) == [0]


async def test_a_new_tool_needs_a_person_or_the_key(session_maker, monkeypatch):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with callers.anonymous(app) as nobody:
            assert answer(await nobody.post(ACTORS, json=BODY)) == (401, {"detail": "signin_required"})

    # The handler asks for the key itself when no person was let in.
    async def register(key):
        request = Request({"type": "http", "method": "POST", "headers": [], "client": ("127.0.0.1", 50000)})
        context = {"via": "api", "session_id": None, "member_id": None}
        async with session_maker() as db:
            return await external_routes.create_external_actor(
                request, MailExternalActorCreate(**BODY), Response(), x_synth_city_operator_token=key, db=db,
                write_context=context)

    monkeypatch.setattr(settings, "operator_token", callers.EMERGENCY_KEY)
    for key, refusal in ((None, "operator_token_required"), ("wrong", "operator_token_invalid")):
        with pytest.raises(HTTPException) as refused:
            await register(key)
        assert (refused.value.status_code, refused.value.detail) == (401, refusal)
    assert await actors(session_maker) == []
    assert (await register(callers.EMERGENCY_KEY)).actor.actor_key == BODY["actor_key"]
    assert [actor.actor_key for actor in await actors(session_maker)] == [BODY["actor_key"]]
