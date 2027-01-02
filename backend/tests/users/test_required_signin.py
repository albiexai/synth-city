"""Sign-in is always required (v4.7 SI-D1). A new route without a credential check fails here until it is named."""

import re

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import func, select
from starlette.routing import Mount

from app import main
from app.api.v1.deps import factory_read_visibility
from app.api.v1.read_authority import READ_AUTHORITY
from app.api.v1.route_authority import ROUTE_AUTHORITY, iter_route_contexts
from app.config import settings
from app.models.base import Base
from app.models.database import UserSession
from app.services.supervisor_caller import SESSION_HEADER
from app.services.user_sessions import USER_SESSION_HEADER, create_session, github_signin_available
from tests import auth_clients as callers
from tests.test_auth_clients import session_maker as session_maker
from tests.users.external_effects import record_external_effects

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
MAIL = f"{API}/agent-mail"
READS = {"GET", "HEAD"}
# These lists are written out here, so a change of the gate tables alone cannot open a route.
PUBLIC = {
    ("GET", "/health"),
    ("GET", "/"),  # Only without a web build. The build takes its place.
    ("GET", f"{API}/mcp/auth/callback"),
}
SIGN_IN = {
    ("GET", f"{API}/auth/status"),
    *(("POST", f"{API}/auth/{name}") for name in (
        "github/web/start", "github/web/complete", "github/device/start", "github/device/poll", "local/complete")),
}
CHECKS_THE_PANE = {  # Or the agent's own token.
    ("POST", f"{MAIL}/agent/register"),
    *(("POST", f"{MAIL}/hooks/{name}") for name in (
        "session-start", "user-prompt-submit", "session-end", "input-wait", "pre-tool-use", "post-tool-use")),
}
OPEN = PUBLIC | SIGN_IN | CHECKS_THE_PANE
# Not open: the handler checks the caller, and also answers 401 without a credential.
TICKET_READS = {
    ("GET", f"{API}/agent-bridge/sessions/{{target}}/attachments"),
    ("GET", f"{API}/supervisor-sessions/{{session_id}}/terminal-ticket"),
}
CHECKED_IN_THE_HANDLER = {
    ("GET", f"{API}/cc-bridge/token"),
    ("POST", f"{API}/conversation/replies"),
    ("POST", f"{API}/factory/setup-proposals"),
    ("POST", f"{API}/conversation/confirmations/{{reference}}/claim"),
    ("POST", f"{API}/agent-bridge/sessions/{{target}}/attachments"),
    ("DELETE", f"{API}/agent-bridge/sessions/{{target}}/attachments/{{attachment_id}}"),
    *(("WEBSOCKET", f"{API}/{path}/terminal") for path in (
        "agent-bridge/sessions/{target}", "cc-bridge/sessions/{target}", "supervisor-sessions/{session_id}")),
    *(("POST", f"{API}/external/agent-mail/{path}") for path in (
        "broadcasts", "campaign-summaries/{request_id}", "context-requests", "handoffs", "maintainer-messages",
        "maintainer-messages/{message_id}/read", "messages",
        "supervisor-checkin", "requests/{message_id}/ack", "requests/{message_id}/actor-ack", "threads/{message_id}/replies")),
    ("PUT", f"{API}/external/agent-mail/work-items/{{work_item_id}}/difficulty"),
    ("GET", f"{API}/maintainer/messages"), ("POST", f"{API}/maintainer/messages"),
    ("POST", f"{API}/maintainer/messages/{{message_id}}/read"),
}
# The body of this write holds its credential: the lease token of a workspace.
GIT_CREDENTIAL = ("POST", f"{API}/agent-teams/git-credential")
BODIES = {
    GIT_CREDENTIAL: {"json": {"workspace_token": "synthetic-never-issued", "protocol": "https", "host": "github.com",
                              "path": "fixture/repository"}},
    ("POST", f"{API}/agent-bridge/sessions/{{target}}/attachments"): {"files": {"file": b"synthetic"}},
}


def mounted():
    """(method, path) of every HTTP route of the real app."""
    for route in iter_route_contexts(main.app.routes):
        for method in getattr(route, "methods", None) or ():
            yield method, route.path_format


def is_start_page(route):
    return getattr(route, "name", None) == "frontend" or getattr(route, "path", None) == "/"


async def refusals(maker, keys):
    """Send each request without a credential to a factory with no key and no GitHub setting. Nothing may happen."""
    async def rows():
        async with maker() as db:
            return {table.name: await db.scalar(select(func.count()).select_from(table))
                    for table in Base.metadata.tables.values()}

    assert not settings.operator_token and not github_signin_available()
    before, effects, answers = await rows(), [], {}
    with callers.gated_app(maker) as app, record_external_effects(effects):
        async with callers.anonymous(app) as nobody:
            for method, path in sorted(keys):
                body = BODIES.get((method, path), {} if method in READS else {"json": {}})
                answer = await nobody.request(method, re.sub(r"{[^}]+}", "0", path), params={"target": "0"}, **body)
                answers[method, path] = answer.status_code, method != "HEAD" and answer.json()["detail"]
    assert effects == [] and await rows() == before
    return answers


async def test_the_open_routes_are_exactly_these():
    def reads(kind):
        return {key for key, authority in READ_AUTHORITY.items() if authority == kind}

    assert reads("public") | {key for key, authority in ROUTE_AUTHORITY.items() if authority.holder == "open"} == OPEN
    assert reads("ticket") == TICKET_READS
    assert {key for key, authority in ROUTE_AUTHORITY.items() if authority.inline} == CHECKED_IN_THE_HANDLER
    assert set(mounted()) - READ_AUTHORITY.keys() - ROUTE_AUTHORITY.keys() == set()
    assert {route.name for route in main.app.routes if isinstance(route, Mount)} <= {"frontend"}


async def test_every_other_read_is_401_without_a_credential(session_maker):  # noqa: F811
    reads = {key for key in mounted() if key[0] in READS} - OPEN
    answers = await refusals(session_maker, reads)
    assert len(reads) > 150 and {key: answer for key, answer in answers.items() if answer[0] != 401} == {}


async def test_every_other_write_is_401_without_a_credential(session_maker):  # noqa: F811
    writes = {key for key in mounted() if key[0] not in READS} - OPEN
    answers = await refusals(session_maker, writes)
    assert len(writes) > 200 and {key: answer for key, answer in answers.items() if answer[0] != 401} == {
        GIT_CREDENTIAL: (403, "workspace_lease_not_current")}


async def test_every_supervisor_session_route_is_401_without_a_credential(session_maker):  # noqa: F811
    """The router has no refusal of its own any more, so the gates of the app must stop each of these."""
    sessions, one = f"{API}/supervisor-sessions", f"{API}/supervisor-sessions/{{session_id}}"
    routes = {
        ("GET", sessions), ("POST", sessions), ("GET", f"{sessions}/launch-options"), ("GET", one),
        ("GET", f"{sessions}/teams"),
        ("POST", f"{one}/stop"), ("POST", f"{one}/restart"), ("GET", f"{one}/terminal-ticket"),
        ("GET", f"{one}/attachments"), ("POST", f"{one}/attachments"),
        ("DELETE", f"{one}/attachments/{{attachment_id}}"), ("POST", f"{one}/attachments/{{attachment_id}}/paste"),
    }
    assert {key for key in mounted() if key[1].startswith(sessions)} == routes
    assert await refusals(session_maker, routes) == dict.fromkeys(routes, (401, "signin_required"))


async def test_every_auth_answer_has_no_store(session_maker):  # noqa: F811
    """What the routes answer. The successes of the anonymous sign-in calls are in the tests of each flow."""
    auth, session = f"{API}/auth", f"{API}/auth/sessions/{{id}}"
    statuses = {  # Nobody, then a signed-in person on the factory's own computer. GitHub sign-in is not set up.
        ("GET", f"{auth}/status"): (200, 200),
        ("GET", f"{auth}/me"): (401, 200),
        ("GET", f"{auth}/sessions"): (401, 200),
        ("DELETE", session): (401, 403),
        ("POST", f"{auth}/github/web/start"): (404, 404),
        ("POST", f"{auth}/github/web/complete"): (404, 404),
        ("POST", f"{auth}/github/device/start"): (404, 404),
        ("POST", f"{auth}/github/device/poll"): (404, 404),
        ("POST", f"{auth}/local/complete"): (403, 400),
        ("POST", f"{auth}/sign-out"): (401, 204),
        ("POST", f"{auth}/sign-out-everywhere"): (401, 200),
    }
    assert {key for key in mounted() if key[1].startswith(f"{auth}/")} == statuses.keys()
    answers = {}
    with callers.gated_app(session_maker) as app:
        for method, path in statuses:
            body = {"json": {}} if method == "POST" else {}
            async with session_maker() as db, callers.anonymous(app) as nobody:
                async with callers.local_person(app, db, "member") as person:
                    answers[method, path] = [
                        await caller.request(method, path.replace("{id}", "999"), **body) for caller in (nobody, person)]
    assert {key: tuple(answer.status_code for answer in pair) for key, pair in answers.items()} == statuses
    headers = {key: {answer.headers.get("cache-control") for answer in pair} for key, pair in answers.items()}
    assert headers == dict.fromkeys(statuses, {"no-store"})


async def test_an_auth_refusal_before_the_route_has_no_store(session_maker, monkeypatch):  # noqa: F811
    for name, value in (("github_oauth_client_id", "fixture"), ("github_oauth_client_secret", "fixture"),
                        ("synth_city_public_url", "https://factory.example"), ("operator_token", callers.EMERGENCY_KEY)):
        monkeypatch.setattr(settings, name, value)
    auth, wrong_key = f"{API}/auth", {"X-Synth-City-Operator-Token": "synthetic-wrong-key"}
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.anonymous(app) as nobody, callers.member(app, db) as person:
            user_id = await db.scalar(select(UserSession.user_id))
            mobile = {USER_SESSION_HEADER: await create_session(db, user_id, "mobile", None)}
            await db.commit()
            fields = [
                await nobody.post(f"{auth}/github/web/start", json={}),
                await nobody.post(f"{auth}/github/web/start", content=b"{"),
                await person.delete(f"{auth}/sessions/0"),
            ]
            gates = [
                await nobody.get(f"{auth}/me", headers=wrong_key),
                await nobody.get(f"{auth}/me", headers={SESSION_HEADER: "1"}),
                await nobody.post(f"{auth}/sign-out-everywhere", headers=mobile),
                await nobody.put(f"{auth}/me"),
                await nobody.get(f"{auth}/unknown"),
            ]
            elsewhere = await nobody.get(f"{API}/health")
    assert [answer.status_code for answer in fields] == [422] * 3
    assert [(answer.status_code, answer.json()["detail"]) for answer in gates] == [
        (401, "operator_token_invalid"), (403, "supervisor_route_not_allowed"), (403, "read_only_session"),
        (405, "Method Not Allowed"), (404, "Not Found"),
    ]
    assert [answer.headers.get("cache-control") for answer in fields + gates] == ["no-store"] * 8
    assert elsewhere.status_code == 401 and "cache-control" not in elsewhere.headers


@pytest.mark.parametrize("built", [True, False])
async def test_the_start_page_tells_no_version(built, session_maker, tmp_path, monkeypatch):  # noqa: F811
    if built:
        (tmp_path / "index.html").write_text("<title>shell</title>", encoding="utf-8")
    with callers.gated_app(session_maker) as app, monkeypatch.context() as patch:
        # The real app has the start page of this checkout, with or without a build. Give it the one of this case.
        patch.setattr(app.router, "routes", [route for route in app.router.routes if not is_start_page(route)])
        patch.setattr(app, "exception_handlers", dict(app.exception_handlers))
        patch.setattr(app, "middleware_stack", None)
        main.serve_start_page(app, str(tmp_path if built else tmp_path / "absent"))
        async with callers.anonymous(app) as nobody:
            answer = await nobody.get("/")
    assert answer.status_code == 200 and settings.app_version not in answer.text
    assert ("shell" in answer.text) is built


async def test_a_shared_read_without_an_identity_is_refused():
    """Called directly: over HTTP the read gate answers first."""
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [
        (b"x-synth-city-operator-token", b""), (b"x-synth-city-session-token", b"synthetic-never-issued")]})
    with pytest.raises(HTTPException) as refused:
        await factory_read_visibility(request)
    assert (refused.value.status_code, refused.value.detail) == (401, "signin_required")
