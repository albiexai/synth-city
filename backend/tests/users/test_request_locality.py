"""A session from local sign-in works only on the factory's own computer (v4.7 SI-A3)."""

from datetime import datetime, timedelta
from functools import partial

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from starlette.requests import HTTPConnection

from app.config import settings
from app.models.database import MailExternalActor, SupervisorSession, UserSession
from app.services.agent_mail_service import agent_mail_service
from app.services.request_locality import is_local_request
from app.services.supervisor_sessions import service as supervisor_sessions
from tests import auth_clients as callers
from tests.signin_required import required_signin as required_signin
from tests.supervisor_sessions.test_launch import env as env
from tests.test_auth_clients import SLOT_ID, TEAM_ID, TEAMS
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = pytest.mark.invariant

API = settings.api_v1_prefix
REFUSED = (401, {"detail": "local_session_requires_local_request"})
ELSEWHERE = "203.0.113.9"
PAGE = "http://localhost:5173"
LOCAL = {
    "host": "localhost:5173", "origin": PAGE, "referer": f"{PAGE}/teams?tab=1#top", "sec-fetch-site": "same-origin",
}


def _connection(*added, client="127.0.0.1", kind="http", **changed):
    """A browser's request on this computer, with some headers changed, left out (None) or added."""
    headers = {**LOCAL, **{name.replace("_", "-"): value for name, value in changed.items()}}
    pairs = [(name, value) for name, value in headers.items() if value is not None] + list(added)
    return HTTPConnection({
        "type": kind, "client": client and (client, 50000),
        "headers": [(name.encode(), value.encode()) for name, value in pairs],
    })


@pytest.mark.parametrize("connection", [
    pytest.param(_connection(), id="a browser through Vite"),
    pytest.param(_connection(kind="websocket", referer=None, sec_fetch_site=None), id="a browser's WebSocket"),
    pytest.param(_connection(origin=None, referer=None, sec_fetch_site=None), id="no page"),
    pytest.param(_connection(sec_fetch_site="none"), id="typed address"),
    pytest.param(_connection(client="127.0.0.2"), id="client 127.0.0.2"),
    pytest.param(_connection(client="::1"), id="client ::1"),
    pytest.param(_connection(client="::ffff:127.0.0.1"), id="mapped client"),
    *(pytest.param(_connection(host=name + port, origin=f"http://{name}{port}", referer=f"https://{name}{port}/"),
                   id=f"{name}{port}")
      for name in ("localhost", "LOCALHOST", "127.0.0.1", "127.0.0.2", "[::1]") for port in ("", ":8000", ":61234")),
])
def test_a_request_on_this_computer_is_local(connection):
    assert is_local_request(connection)


NOT_LOOPBACK = (
    "factory.example", "factory.example:8000", "203.0.113.9", "0.0.0.0:8000", "[2001:db8::1]:8000",
    "localhost.factory.example", "127.0.0.1.factory.example",
    "localhost@factory.example", "factory.example@localhost", "localhost:port", "127.1",
    "::1", "[127.0.0.1]", "[::1", "",
)


@pytest.mark.parametrize("connection", [
    *(pytest.param(_connection(client=client), id=f"client {client}")
      for client in (ELSEWHERE, "::ffff:203.0.113.9", "2001:db8::1", "0.0.0.0", "testclient", "localhost", None)),
    *(pytest.param(_connection(host=host), id=f"Host {host}") for host in NOT_LOOPBACK),
    pytest.param(_connection(host=None), id="no Host"),
    pytest.param(_connection(("host", "localhost:5173")), id="two Host"),
    *(pytest.param(_connection(origin=f"http://{host}"), id=f"Origin {host}") for host in NOT_LOOPBACK),
    *(pytest.param(_connection(origin=origin), id=f"Origin {origin}")
      for origin in ("null", "", "capacitor://localhost", f"{PAGE}/page", "http://factory.example\\@localhost")),
    pytest.param(_connection(("origin", PAGE)), id="two Origin"),
    *(pytest.param(_connection(referer=f"http://{host}/page"), id=f"Referer {host}") for host in NOT_LOOPBACK),
    *(pytest.param(_connection(referer=referer), id=f"Referer {referer}")
      for referer in ("", "about:blank", "http://factory.example\\@localhost/", "http://factory.example?@localhost/")),
    pytest.param(_connection(("referer", f"{PAGE}/")), id="two Referer"),
    pytest.param(_connection(sec_fetch_site="cross-site"), id="Sec-Fetch-Site"),
    pytest.param(_connection(("sec-fetch-site", "cross-site")), id="second Sec-Fetch-Site"),
    *(pytest.param(_connection((name, "127.0.0.1")), id=name) for name in (
        "forwarded", "via", "x-real-ip", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
        "x-forwarded-server", "cf-connecting-ip", "true-client-ip", "x-synth-city-remote-peer")),
    pytest.param(_connection(kind="websocket", origin="http://factory.example"), id="another page's WebSocket"),
])
def test_one_sign_of_another_computer_is_enough(connection):
    assert not is_local_request(connection)


ROUTES = {
    "read": ("GET", f"{API}/users", None),
    "write": ("PATCH", f"{TEAMS}/{TEAM_ID}", {"description": "changed"}),
    "API docs": ("GET", "/docs", None),
    "/auth/me": ("GET", f"{API}/auth/me", None),
    "sign-out": ("POST", f"{API}/auth/sign-out", None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_local_session_is_refused_from_elsewhere(route, session_maker):  # noqa: F811
    method, path, body = ROUTES[route]
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.local_person(app, db, "member", directs=TEAM_ID) as person:
            # The same token on another computer, and through a proxy on this one.
            transport = ASGITransport(app=app, client=(ELSEWHERE, 50000))
            async with AsyncClient(transport=transport, base_url=person.base_url, headers=person.headers) as thief:
                refused = await thief.request(method, path, json=body)
            proxied = await person.request(method, path, json=body, headers={"X-Forwarded-For": ELSEWHERE})
            for response in (refused, proxied):
                assert (response.status_code, response.json()) == REFUSED
            assert (await person.request(method, path, json=body)).is_success


@pytest.mark.asyncio
async def test_dns_rebinding_host_is_refused(session_maker):  # noqa: F811
    """The page's own name points at this computer, so the client address and the page's own origin look fine."""
    host = "rebound.example:8000"
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.local_person(app, db, "admin") as person:
            response = await person.get(f"{API}/users", headers={"Host": host, "Sec-Fetch-Site": "same-origin"})
    assert (response.status_code, response.json()) == REFUSED


@pytest.mark.asyncio
async def test_github_session_ignores_locality(session_maker):  # noqa: F811
    signs = {"Host": "factory.example", "Origin": "https://factory.example", "X-Forwarded-For": ELSEWHERE}
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.director(app, db, TEAM_ID) as person:
            for method, path, body in ROUTES.values():
                assert (await person.request(method, path, json=body, headers=signs)).is_success


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["wake", "Mail token"])
async def test_refused_request_does_not_keep_a_local_session_alive(refusal, session_maker):  # noqa: F811
    """These two refusals are recorded. The record commits what the request did before."""
    async def last_use():
        async with session_maker() as db:
            return await db.scalar(select(UserSession.last_used_at))

    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.local_person(app, db, "member", directs=TEAM_ID) as person:
            async with callers.agent(app, db, slot_id=SLOT_ID) as mate:
                member = await agent_mail_service.get_or_create_slot_member(
                    db, await db.get_one(callers.AgentTeamSlot, SLOT_ID))
                before = datetime.utcnow() - timedelta(hours=1)
                await db.execute(update(UserSession).values(last_used_at=before))
                await db.commit()
                proxied = {"X-Forwarded-For": ELSEWHERE}
                if refusal == "wake":
                    path = f"{API}/agent-mail/members/{member.id}/queue-inbox-check"
                    response = await person.post(path, headers=proxied)
                    assert (response.status_code, response.json()) == REFUSED
                else:
                    token = {"X-Synth-City-Session-Token": mate.headers["X-Synth-City-Session-Token"]}
                    _, path, body = ROUTES["write"]
                    response = await person.patch(path, json=body, headers={**proxied, **token})
                    assert response.json()["detail"]["code"] == "director_action_not_via_mail"
                assert await last_use() == before
                assert (await person.get(f"{API}/auth/me")).is_success
                assert await last_use() > before


@pytest.mark.asyncio
@pytest.mark.usefixtures("required_signin")
async def test_local_session_can_launch_a_supervisor_and_provision_mail(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(supervisor_sessions, "launch", partial(supervisor_sessions.launch, spawner=env.spawner))
    with callers.gated_app(env.sessions) as app:
        async with env.sessions() as db, callers.local_person(app, db, "member", directs=1) as person:
            launched = await person.post(f"{API}/supervisor-sessions", json=env.payload.model_dump())
            assert launched.status_code == 201, launched.text
            tab = await person.post(f"{API}/external/agent-mail/actors", json={
                "actor_key": "local-tab", "display_name": "Browser tab"})
            assert tab.status_code == 200, tab.text
            user_id = await db.scalar(select(UserSession.user_id))
            assert await db.scalar(select(SupervisorSession.owner_user_id)) == user_id
            assert await db.scalar(select(MailExternalActor.browser_user_id).where(
                MailExternalActor.id == tab.json()["actor"]["id"])) == user_id
