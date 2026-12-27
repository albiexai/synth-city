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
from app.services.user_sessions import github_signin_available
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
    ("POST", f"{API}/agent-bridge/sessions/{{target}}/attachments"),
    ("DELETE", f"{API}/agent-bridge/sessions/{{target}}/attachments/{{attachment_id}}"),
    *(("WEBSOCKET", f"{API}/{path}/terminal") for path in (
        "agent-bridge/sessions/{target}", "cc-bridge/sessions/{target}", "supervisor-sessions/{session_id}")),
    *(("POST", f"{API}/external/agent-mail/{path}") for path in (
        "broadcasts", "campaign-summaries/{request_id}", "context-requests", "handoffs", "messages",
        "supervisor-checkin", "requests/{message_id}/ack", "requests/{message_id}/actor-ack", "threads/{message_id}/replies")),
    ("PUT", f"{API}/external/agent-mail/work-items/{{work_item_id}}/difficulty"),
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
