"""The factory's maintainer: one at a time, by an admin only, with a token that opens only its message routes (#3228, #3229)."""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest
from fastapi import HTTPException
from fastapi.routing import APIWebSocketRoute
from sqlalchemy import select, update
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main
from app.api.v1.route_authority import iter_route_contexts
from app.config import settings
from app.models.database import FactoryAuditEvent, FactoryMaintainer, FactoryUser
from app.services import factory_maintainer
from app.services.maintainer_caller import MAINTAINER_ROUTES, MAINTAINER_TOKEN_HEADER
from app.services.team_directors_service import UserPolicyError
from app.services.user_sessions import USER_SESSION_HEADER
from tests import auth_clients as callers
from tests.test_auth_clients import SLOT_ID, TEAM_ID
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
MAINTAINER = f"{API}/factory/maintainer"
REFUSED, NOT_ADMIN, NOBODY = (403, "maintainer_route_not_allowed"), (403, "admin_required"), (401, "signin_required")


async def _register(client, name="Fixture maintainer"):
    return await client.post(MAINTAINER, json={"display_name": name})


async def _registered(app, maker):
    async with maker() as db, callers.admin(app, db) as admin:
        return (await _register(admin)).json()


async def _rows(maker, table=FactoryMaintainer):
    async with maker() as db:
        return list(await db.scalars(select(table).order_by(table.id)))


async def _stored(maker):
    async with maker() as db:
        return (await db.execute(FactoryMaintainer.__table__.select())).all()


async def _accepts(maker, token):
    """The name that this token belongs to, or the code of the refusal."""
    async with maker() as db:
        try:
            return (await factory_maintainer.authenticate_maintainer(db, token)).display_name
        except UserPolicyError as refused:
            assert refused.status == 401
            return refused.detail


def _websocket_close(app, path, headers):
    with pytest.raises(WebSocketDisconnect) as closed, TestClient(app).websocket_connect(path, headers=headers):
        pass
    return closed.value.code, closed.value.reason


async def test_the_token_opens_no_other_route_of_the_running_app(session_maker, tmp_path):  # noqa: F811
    """Public and open routes refuse the token too."""
    answers, sockets, opened = {}, {}, set()
    with callers.gated_app(session_maker) as app:
        headers = {MAINTAINER_TOKEN_HEADER: (await _registered(app, session_maker))["token"]}
        async with callers.anonymous(app) as nobody:
            for route in iter_route_contexts(app.routes):
                path = re.sub(r"{[^}]+}", "0", getattr(route, "path_format", None) or "")
                for method in getattr(route, "methods", None) or ():
                    if path.startswith(f"{API}/maintainer/messages"):
                        opened.add((method, route.path_format))
                        continue
                    body = {} if method in {"GET", "HEAD"} else {"json": {}}
                    answer = await nobody.request(method, path, params={"target": "0"}, headers=headers, **body)
                    answers[method, path] = (answer.status_code, None) if method == "HEAD" else refusal(answer)
                if isinstance(getattr(route, "original_route", route), APIWebSocketRoute):
                    sockets[path] = _websocket_close(app, path, headers)
        async with session_maker() as db, callers.admin(app, db) as admin:
            assert refusal(await admin.get(MAINTAINER, headers=headers)) == REFUSED
    assert len(answers) > 350 and len(sockets) == 3
    assert opened == MAINTAINER_ROUTES and len(opened) == 3
    assert {key: answer for key, answer in answers.items()
            if answer != (REFUSED if key[0] != "HEAD" else (403, None))} == {}
    assert set(sockets.values()) == {(1008, REFUSED[1])}
    # An installed web build is a mount, not a route.
    (tmp_path / "index.html").write_text("fixture")
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(MAINTAINER_TOKEN_HEADER.lower().encode(), b"")]}
    with pytest.raises(HTTPException, match=REFUSED[1]):
        await main.FrontendFiles(directory=tmp_path).get_response("index.html", scope)
    assert (await _rows(session_maker))[0].last_used_at is None


async def test_the_token_is_no_other_credential(session_maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "operator_token", callers.EMERGENCY_KEY)
    with callers.gated_app(session_maker) as app:
        token = (await _registered(app, session_maker))["token"]
        async with callers.anonymous(app) as nobody:
            for header, value in {
                "Authorization": f"Bearer {token}", "X-Synth-City-Operator-Token": token, USER_SESSION_HEADER: token,
                "X-Synth-City-Session-Token": token, "X-Synth-City-Proposed-Session-Token": token,
            }.items():
                for path in ("/users", "/factory/maintainer", "/agent-mail/agent/inbox",
                             "/external/agent-mail/actors/me"):
                    assert (await nobody.get(API + path, headers={header: value})).status_code == 401, (header, path)


async def test_a_token_works_until_it_is_replaced_expired_or_ended(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.admin(app, db) as admin:
            first = (await _register(admin)).json()
            assert await _accepts(session_maker, first["token"]) == "Fixture maintainer"
            seen = (await admin.get(MAINTAINER)).json()["maintainer"]["last_used_at"]
            assert datetime.now(timezone.utc) - datetime.fromisoformat(seen) < timedelta(minutes=1)

            second = (await admin.post(f"{MAINTAINER}/{first['id']}/renew")).json()
            assert await _accepts(session_maker, first["token"]) == "maintainer_token_invalid"
            assert await _accepts(session_maker, second["token"]) == "Fixture maintainer"

            async with session_maker.begin() as other:
                await other.execute(update(FactoryMaintainer).values(expires_at=datetime.utcnow()))
            assert await _accepts(session_maker, second["token"]) == "maintainer_token_expired"
            # An expired token does not end the maintainer: it keeps its place, and a renewal helps.
            assert refusal(await _register(admin)) == (409, "maintainer_already_registered")
            third = (await admin.post(f"{MAINTAINER}/{first['id']}/renew")).json()
            assert await _accepts(session_maker, third["token"]) == "Fixture maintainer"

            assert (await admin.post(f"{MAINTAINER}/{first['id']}/end")).status_code == 204
            assert await _accepts(session_maker, third["token"]) == "maintainer_token_invalid"
    assert await _accepts(session_maker, "") == "maintainer_token_invalid"


async def test_an_admin_registers_renews_and_ends_one_maintainer(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.admin(app, db) as admin:
            assert (await admin.get(MAINTAINER)).json() == {"maintainer": None}
            assert (await _register(admin, "  ")).status_code == 422
            registered = await _register(admin)
            assert (registered.status_code, registered.headers["cache-control"]) == (201, "no-store")
            first = registered.json()
            life = datetime.fromisoformat(first["expires_at"]) - datetime.fromisoformat(first["token_issued_at"])
            assert life == timedelta(days=90)
            shown = (await admin.get(MAINTAINER)).json()["maintainer"]
            assert shown == {key: value for key, value in first.items() if key != "token"}

            renewed = await admin.post(f"{MAINTAINER}/{first['id']}/renew")
            assert (renewed.status_code, renewed.headers["cache-control"]) == (200, "no-store")
            assert (await admin.post(f"{MAINTAINER}/{first['id']}/end")).status_code == 204
            assert (await admin.get(MAINTAINER)).json() == {"maintainer": None}
            for action in ("renew", "end"):
                assert refusal(await admin.post(f"{MAINTAINER}/{first['id']}/{action}")) == (409, "maintainer_ended")
                assert refusal(await admin.post(f"{MAINTAINER}/999/{action}")) == (404, "maintainer_not_found")
            second = (await _register(admin, "Second maintainer")).json()

    rows = await _rows(session_maker)
    assert [(row.display_name, row.ended_at is None) for row in rows] == [
        ("Fixture maintainer", False), ("Second maintainer", True)]
    assert rows[1].token_sha256 == sha256(second["token"].encode()).hexdigest()
    events = [event for event in await _rows(session_maker, FactoryAuditEvent)
              if event.source == "factory_maintainer"]
    user_id = rows[0].created_by_user_id
    assert [(event.event_kind, event.sanitized_reason, event.actor_user_id) for event in events] == [
        ("policy_change", f"{action} maintainer {row.id}.", user_id)
        for action, row in (("register", rows[0]), ("renew", rows[0]), ("end", rows[0]), ("register", rows[1]))]
    recorded = " ".join(repr(vars(event)) for event in events)
    for private in (first["token"], renewed.json()["token"], second["token"], rows[0].token_sha256,
                    rows[1].token_sha256, "Fixture maintainer", "Second maintainer"):
        assert private not in recorded


@pytest.mark.parametrize("who, read, write", [
    (lambda app, db: callers.director(app, db, TEAM_ID), NOT_ADMIN, NOT_ADMIN),
    (callers.member, NOT_ADMIN, NOT_ADMIN),
    (lambda app, db: callers.agent(app, db, slot_id=SLOT_ID), NOBODY, (403, "director_action_not_via_mail")),
    (lambda app, db: callers.anonymous(app), NOBODY, NOBODY),
], ids=["director", "member", "agent", "nobody"])
async def test_only_an_admin_manages_the_maintainer(session_maker, who, read, write):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        existing = await _registered(app, session_maker)
        before = await _stored(session_maker)
        async with session_maker() as db, who(app, db) as caller:
            answers = [await caller.get(MAINTAINER), await _register(caller),
                       *[await caller.post(f"{MAINTAINER}/{existing['id']}/{action}") for action in ("renew", "end")]]
    assert [refusal(answer) for answer in answers] == [read, write, write, write]
    assert await _stored(session_maker) == before


async def _together(monkeypatch, *requests, meanwhile=None):
    """Hold every request between the route's own check and the lock, so that they reach the lock together."""
    barrier, lock = asyncio.Barrier(len(requests)), factory_maintainer.serialize_for_admin

    async def held(db, principal):
        async with asyncio.timeout(10):
            await barrier.wait()
        if meanwhile is not None:
            await meanwhile()
        await lock(db, principal)

    monkeypatch.setattr(factory_maintainer, "serialize_for_admin", held)
    return await asyncio.gather(*requests)


async def test_two_registrations_at_once_give_one_maintainer(session_maker, monkeypatch):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.admin(app, db) as one, callers.admin(app, db) as two:
            answers = await _together(monkeypatch, _register(one, "One"), _register(two, "Two"))
    assert sorted(refusal(answer) for answer in answers) == [(201, None), (409, "maintainer_already_registered")]
    winner = next(answer.json() for answer in answers if answer.is_success)
    assert [(row.id, row.display_name) for row in await _rows(session_maker)] == [(winner["id"], winner["display_name"])]


async def test_an_admin_who_lost_the_role_while_waiting_is_refused(session_maker, monkeypatch):  # noqa: F811
    async def demote():
        async with session_maker.begin() as db:
            await db.execute(update(FactoryUser).values(role="member"))

    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.admin(app, db) as admin:
            answers = await _together(monkeypatch, _register(admin), meanwhile=demote)
    assert refusal(answers[0]) == (403, "admin_required")
    assert await _rows(session_maker) == []
