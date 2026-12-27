"""The routes for chat links and link codes, on the real app with its real gates (v4.7, #2743)."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.config import settings
from app.models.database import (
    AgentTeamPreset, ConversationLink, ConversationLinkCode, FactoryAuditEvent, FactoryUser, MailExternalActor,
    TeamDirector, UserSession,
)
from app.services import team_directors_service
from app.services.conversation import channels, links
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests import auth_clients as callers
from tests.conversation.conftest import link

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

LINKS = f"{settings.api_v1_prefix}/conversation/links"
CODES = f"{settings.api_v1_prefix}/conversation/link-codes"
SLACK = {"channel": "slack"}
MISSING = (404, "conversation_link_missing")
NO_SUPERVISOR = (409, "conversation_no_supervisor")
INVALID = (400, "conversation_request_invalid")


@pytest_asyncio.fixture
async def app(sessions, monkeypatch):
    """Slack is on. The fixture's links 1 and 2 belong to user 1, and their Supervisor serves no team."""
    monkeypatch.setitem(channels._connected_since, "slack", lambda: None)
    with callers.gated_app(sessions) as gated:
        yield gated


@asynccontextmanager
async def person(app, sessions, kind=callers.member, *, actors=(), chats=()):
    """A signed-in person with these Supervisors, one team for each, and these chats linked to the first one."""
    async with sessions() as db, kind(app, db) as caller:
        user_id = await db.scalar(select(func.max(FactoryUser.id)))
        db.add_all([MailExternalActor(id=actor, actor_key=f"chat{actor}", display_name="Supervisor",
                                      token_hash=f"x{actor}", owner_user_id=user_id) for actor in actors])
        await db.flush()
        db.add_all([AgentTeamPreset(id=actor, name=f"Team {actor}", supervisor_actor_id=actor) for actor in actors])
        await db.flush()
        db.add_all([TeamDirector(preset_id=actor, user_id=user_id) for actor in actors])
        db.add_all([link(chat, actor_id=actors[0], owner_user_id=user_id, receives_unprompted=chat == chats[0])
                    for chat in chats])
        await db.commit()
        caller.user_id = user_id
        yield caller


def said(response) -> tuple[int, str]:
    detail = response.json()["detail"]
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


async def state(sessions):
    """Each link with its removal and its choice, and the number of codes. A refusal changes none of it."""
    async with sessions() as db:
        rows = (await db.execute(select(ConversationLink.id, ConversationLink.removed_reason,
                                        ConversationLink.receives_unprompted).order_by(ConversationLink.id))).all()
        return [tuple(row) for row in rows], await db.scalar(select(func.count(ConversationLinkCode.id)))


async def test_admin_removes_but_cannot_create_for_another(app, sessions):
    async with person(app, sessions, actors=(20,), chats=(20,)) as owner, person(app, sessions, callers.admin) as admin:
        before = await state(sessions)
        assert said(await admin.post(CODES, json={**SLACK, "actor_id": 20})) == NO_SUPERVISOR
        assert said(await admin.post(CODES, json=SLACK)) == NO_SUPERVISOR
        assert said(await admin.put(f"{LINKS}/20/unprompted")) == MISSING
        assert await state(sessions) == before

        made = await owner.post(CODES, json={**SLACK, "actor_id": 20})
        assert made.status_code == 201 and links.is_code_text(made.json()["code"])
        assert set(made.json()) == {"code", "expires_at"} and made.headers["cache-control"] == "no-store"
        assert (await admin.delete(f"{LINKS}/20")).status_code == 204
        assert (await state(sessions))[0][-1] == (20, "admin", True)
        assert said(await admin.delete(f"{LINKS}/20")) == MISSING
    async with sessions() as db:
        removed = await db.scalar(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "conversation_link.removed"))
        assert removed.actor_user_id == admin.user_id
        assert removed.after_values == {"channel": "slack", "supervisor_actor_id": 20}


async def test_admin_list_has_no_chat_ids(app, sessions):
    """Also not for the admin's own chat. A member sees only their own links, with the chat id."""
    async with (person(app, sessions, actors=(20,), chats=(20,)) as owner,
                person(app, sessions, callers.admin, actors=(30,), chats=(30,)) as admin):
        listed = await admin.get(LINKS)
        assert [(row["id"], row["owner_user_id"], row["serves_team"]) for row in listed.json()] == [
            (1, 1, False), (2, 1, False), (20, owner.user_id, True), (30, admin.user_id, True)]
        for private in ("chat_id", "D20", "D30", "sender", "U1", "account", "T1:A1"):
            assert private not in listed.text

        [own] = (await owner.get(LINKS)).json()
        assert own == {"id": 20, "channel": "slack", "actor_id": 20, "owner_user_id": owner.user_id,
                       "linked_at": "2026-12-24T12:00:00Z", "receives_unprompted": True, "serves_team": True,
                       "chat_id": "D20"}


async def test_phone_session_cannot_create_a_code(app, sessions):
    async with person(app, sessions, actors=(20,), chats=(20, 21)) as owner:
        async with sessions.begin() as db:
            token = await create_session(db, owner.user_id, "mobile", None)
        before = await state(sessions)
        async with callers._caller(app, {USER_SESSION_HEADER: token}) as phone:
            for refused in (await phone.post(CODES, json=SLACK), await phone.put(f"{LINKS}/21/unprompted"),
                            await phone.delete(f"{LINKS}/20")):
                assert said(refused) == (403, "read_only_session")
            assert [row["id"] for row in (await phone.get(LINKS)).json()] == [20, 21]
        assert await state(sessions) == before
        assert (await owner.post(CODES, json=SLACK)).status_code == 201


async def test_sign_out_everywhere_keeps_the_link(app, sessions):
    async with person(app, sessions, actors=(20,), chats=(20,)) as owner:
        before = await state(sessions)
        assert (await owner.post(f"{settings.api_v1_prefix}/auth/sign-out-everywhere")).status_code == 200
        assert said(await owner.get(LINKS)) == (401, "user_session_invalid")
        assert await state(sessions) == before
        async with sessions.begin() as db:
            token = await create_session(db, owner.user_id, "browser", None)
        async with callers._caller(app, {USER_SESSION_HEADER: token}) as again:
            assert [(row["id"], row["serves_team"]) for row in (await again.get(LINKS)).json()] == [(20, True)]


async def test_channel_that_is_off_gives_no_code(app, sessions):
    async with person(app, sessions, actors=(20,)) as owner:
        assert said(await owner.post(CODES, json={"channel": "whatsapp"})) == (409, "conversation_channel_off")
        assert (await state(sessions))[1] == 0
        assert (await owner.post(CODES, json=SLACK)).status_code == 201


async def test_another_users_link_is_missing(app, sessions):
    """The answer is the same as for a link that does not exist."""
    async with (person(app, sessions, actors=(20,), chats=(20, 21)) as owner,
                person(app, sessions, actors=(30,), chats=(30,)) as other):
        before = await state(sessions)
        for number in ("21", "999"):
            assert said(await other.put(f"{LINKS}/{number}/unprompted")) == MISSING
            assert said(await other.delete(f"{LINKS}/{number}")) == MISSING
        assert await state(sessions) == before
        assert [row["id"] for row in (await other.get(LINKS)).json()] == [30]

        assert (await owner.delete(f"{LINKS}/21")).status_code == 204
        assert (21, "owner", False) in (await state(sessions))[0]
        assert said(await owner.put(f"{LINKS}/21/unprompted")) == MISSING


async def test_the_owner_moves_the_unprompted_messages_to_one_chat(app, sessions):
    async with person(app, sessions, actors=(20,), chats=(20, 21)) as owner:
        chosen = await owner.put(f"{LINKS}/21/unprompted")
        assert (chosen.status_code, chosen.json()["id"], chosen.json()["receives_unprompted"]) == (200, 21, True)
        assert [(row["id"], row["receives_unprompted"]) for row in (await owner.get(LINKS)).json()] == [
            (20, False), (21, True)]


async def test_a_person_with_two_supervisors_must_choose(app, sessions):
    async with person(app, sessions, actors=(20, 21)) as owner, person(app, sessions, actors=(30,)):
        asked = await owner.post(CODES, json=SLACK)
        assert (asked.status_code, asked.json()["detail"]) == (409, {
            "code": "conversation_choose_supervisor",
            "supervisors": [{"actor_id": actor, "teams": [{"id": actor, "name": f"Team {actor}"}]}
                            for actor in (20, 21)]})
        assert said(await owner.post(CODES, json={**SLACK, "actor_id": 30})) == NO_SUPERVISOR
        assert (await state(sessions))[1] == 0
        assert (await owner.post(CODES, json={**SLACK, "actor_id": 21})).status_code == 201


async def test_the_eleventh_code_in_an_hour_is_refused(app, sessions):
    """Each user has their own ten."""
    async with person(app, sessions, actors=(20,)) as owner, person(app, sessions, actors=(30,)) as other:
        for _ in range(10):
            assert (await owner.post(CODES, json=SLACK)).status_code == 201
        assert said(await owner.post(CODES, json=SLACK)) == (429, "conversation_code_limit")
        assert (await state(sessions))[1] == 10
        assert (await other.post(CODES, json=SLACK)).status_code == 201
        async with sessions.begin() as db:
            oldest = select(func.min(ConversationLinkCode.id)).scalar_subquery()
            await db.execute(update(ConversationLinkCode).where(ConversationLinkCode.id == oldest).values(
                created_at=datetime.utcnow() - timedelta(hours=1, seconds=1)))
        assert (await owner.post(CODES, json=SLACK)).status_code == 201


async def test_the_emergency_key_only_lists_and_removes(app, sessions):
    async with person(app, sessions, actors=(20,), chats=(20, 21)), callers.emergency_key(app) as key:
        async with sessions.begin() as db:  # the key acts as this user, who has a Supervisor and links here
            await db.execute(update(FactoryUser).values(is_bootstrap=False))
            await db.execute(update(FactoryUser).where(FactoryUser.id == select(
                MailExternalActor.owner_user_id).where(MailExternalActor.id == 20).scalar_subquery()).values(
                    is_bootstrap=True, role="admin"))
        before = await state(sessions)
        assert said(await key.post(CODES, json=SLACK)) == (403, "signin_required")
        assert said(await key.put(f"{LINKS}/21/unprompted")) == (403, "signin_required")
        assert await state(sessions) == before
        listed = await key.get(LINKS)
        assert [row["id"] for row in listed.json()] == [1, 2, 20, 21] and "chat_id" not in listed.text
        assert (await key.delete(f"{LINKS}/1")).status_code == 204


@pytest.mark.parametrize(("method", "path", "loss", "answer"), [
    ("POST", CODES, update(UserSession).values(revoked_at=datetime(2026, 12, 24)), (401, "user_session_invalid")),
    ("DELETE", f"{LINKS}/1", update(FactoryUser).values(role="member"), MISSING),
    ("DELETE", f"{LINKS}/1", update(FactoryUser).values(display_name="Renamed"), None),
], ids=["session", "admin role", "nothing lost"])
async def test_a_right_that_ends_during_the_wait_is_gone(app, sessions, monkeypatch, method, path, loss, answer):
    waits, go = asyncio.Event(), asyncio.Event()
    lock = team_directors_service.serialize_policy_write

    async def before_the_lock(db):
        waits.set()
        await go.wait()
        await lock(db)

    monkeypatch.setattr(team_directors_service, "serialize_policy_write", before_the_lock)
    async with asyncio.timeout(20), person(app, sessions, callers.admin, actors=(20,)) as admin:
        before = await state(sessions)
        request = asyncio.create_task(admin.request(method, path, json=SLACK))
        await waits.wait()
        async with sessions.begin() as db:
            await db.execute(loss)
        go.set()
        response = await request
        if answer is None:
            assert response.status_code == 204
        else:
            assert said(response) == answer
            assert await state(sessions) == before


SECRET = "link-SECRET42"


@pytest.mark.parametrize(("body", "answer"), [
    (f'{{"channel": "{SECRET}"}}', INVALID),
    (f'{{"channel": ["{SECRET}"]}}', INVALID),
    (f'{{"channel": "slack", "actor_id": "{SECRET}"}}', INVALID),
    ('{"channel": "slack", "actor_id": true}', INVALID),
    ('{"channel": "slack", "actor_id": 0}', INVALID),
    (f'{{"channel": "slack", "{SECRET}": 1}}', INVALID),
    (f'["{SECRET}"]', INVALID),
    (f'{{"channel": "{SECRET}', INVALID),
    (b'{"channel": "\xff' + SECRET.encode(), INVALID),
    ("[" * 1000, INVALID),
    ("", INVALID),
    (SECRET * 100, (413, "conversation_request_invalid")),
])
async def test_malformed_input_is_not_repeated(app, sessions, caplog, body, answer):
    caplog.set_level(logging.DEBUG, logger="app")
    async with person(app, sessions, actors=(20,), chats=(20,)) as owner:
        before = await state(sessions)
        refused = await owner.post(CODES, content=body, headers={"Content-Type": "application/json"})
        assert said(refused) == answer and refused.headers["cache-control"] == "no-store"
        for number in (SECRET, "-1", "2147483648", "²"):
            missing = await owner.delete(f"{LINKS}/{number}")
            assert said(missing) == said(await owner.put(f"{LINKS}/{number}/unprompted")) == MISSING
            assert SECRET not in missing.text
        assert SECRET not in refused.text + caplog.text
        assert await state(sessions) == before
        assert (await owner.post(CODES, content='{"channel": "slack", "actor_id": null}')).status_code == 201
