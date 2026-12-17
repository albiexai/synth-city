"""Supervisor pane credentials against the mounted app and isolated data."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request, Response, WebSocketException, routing
from httpx import ASGITransport, AsyncClient
from sqlalchemy import literal
from starlette.requests import HTTPConnection

from app import database
from app.api.v1 import agent_teams, deps
from app.api.v1.route_authority import iter_route_contexts
from app.config import settings
from app.main import app
from app.models.database import AgentTeamPreset, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector
from app.models.schemas import UnansweredRequestView
from app.services import factory_audit_service as audit
from app.services import supervisor_caller as caller
from app.services.agent_mail_service import agent_mail_service
from app.services.github_team_idle_service import github_team_idle_service
from app.services.mail_request_stall_service import mail_request_stall_service
from app.services.principal import Principal, current_principal
from app.utils.peer_process import PeerPane, PeerPaneResolution
from tests.factory.test_factory_context_keys import add_team
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import refusal, user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
API = settings.api_v1_prefix
MAIL = API + "/external/agent-mail"
HEADERS = {"X-Synth-City-Supervisor-Session": "101"}
NOW = datetime.now(timezone.utc)
PANE = PeerPane(pane_pid=210, pane_proc_start="220", tmux_target="fixture:0.0", peer_pid=230)


@pytest_asyncio.fixture
async def supervisor(user_store, signin_config, monkeypatch):
    await add_team(user_store, 11, "Acting", scope=(21, "fixture", "repo"))
    async with user_store.begin() as db:
        db.add(FactoryUser(id=31, display_name="Owner", role="admin"))
        await db.flush()
        db.add_all([
            MailExternalActor(id=41, actor_key="fixture", display_name="Supervisor",
                              token_hash="fixture-not-a-credential", owner_user_id=31, was_bound_as_supervisor=True),
            TeamDirector(preset_id=11, user_id=31),
        ])
        await db.flush()
        (await db.get(AgentTeamPreset, 11)).supervisor_actor_id = 41
        db.add(SupervisorSession(id=101, actor_id=41, owner_user_id=31, preset_id=11, scope_id=21,
                                 provider="codex-cli", state="running", pane_pid=210,
                                 pane_proc_start="220", boot_id="fixture-boot"))
    native = SimpleNamespace(pane=PANE, boot_id="fixture-boot", calls=0)

    def fake_resolver(request, *, max_parent_walk, supervisor_server):
        assert max_parent_walk == 16 and supervisor_server
        native.calls += 1
        return PeerPaneResolution(native.pane, (), "fixture", max_parent_walk)

    monkeypatch.setattr(deps, "resolve_request_pane_detailed", fake_resolver)
    monkeypatch.setattr(caller, "_boot_id", lambda: native.boot_id)
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", AsyncMock())
    monkeypatch.setattr(github_team_idle_service, "projection", AsyncMock(return_value=[]))
    monkeypatch.setattr(mail_request_stall_service, "projection", AsyncMock(
        return_value=UnansweredRequestView(items=[], complete=True),
    ))
    return native


@pytest_asyncio.fixture
async def client(supervisor):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        yield client


def request(headers=None, *, host="127.0.0.1"):
    values = {"host": "127.0.0.1:8000", **HEADERS} if headers is None else headers
    return Request({"type": "http", "method": "GET", "server": ("127.0.0.1", 8000), "client": (host, 12345),
                    "headers": [(key.lower().encode(), value.encode()) for key, value in values.items()]})


async def test_identity_is_cached_per_request_and_checked_fresh(supervisor, user_store):
    incoming = request()
    async with user_store() as db:
        binding = await caller.resolve_supervisor_caller(incoming, db)
        assert binding == caller.SupervisorCaller(101, 41, 31, frozenset({11}))
        assert await caller.resolve_supervisor_caller(incoming, db) is binding
        assert supervisor.calls == 1
        assert await caller.resolve_supervisor_caller(request({}), db) is None
        supervisor.pane = None
        with pytest.raises(HTTPException, match="pane_unresolved"):
            await caller.resolve_supervisor_caller(incoming, db, fresh=True)


@pytest.mark.parametrize(("model", "key", "field", "value"), [
    (SupervisorSession, 101, "pane_pid", 211),
    (SupervisorSession, 101, "pane_proc_start", "221"),
    (SupervisorSession, 101, "boot_id", "past-boot"),
    (SupervisorSession, 101, "state", "stopping"),
    (SupervisorSession, 101, "ended_at", NOW.replace(tzinfo=None)),
    (FactoryUser, 31, "removed_at", NOW.replace(tzinfo=None)),
    (MailExternalActor, 41, "revoked_at", NOW.replace(tzinfo=None)),
    (MailExternalActor, 41, "owner_user_id", None),
])
async def test_live_binding_required(client, user_store, model, key, field, value):
    async with user_store.begin() as db:
        setattr(await db.get(model, key), field, value)
    assert refusal(await client.get(MAIL + "/actors/me", headers=HEADERS)) == (403, "supervisor_pane_not_bound")


@pytest.mark.parametrize("header", [
    "Origin", "Referer", "Cookie", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Forwarded", "X-Forwarded-For", "Via",
])
async def test_direct_request_requires_absence_of_browser_and_proxy_headers(client, supervisor, header):
    response = await client.get(MAIL + "/actors/me", headers={**HEADERS, header: ""})
    assert refusal(response) == (403, "supervisor_request_not_direct")
    assert supervisor.calls == 0


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8001", "127.0.0.1", "example.invalid:8000"])
async def test_host_must_be_loopback_literal_on_server_port(client, host):
    response = await client.get(MAIL + "/actors/me", headers={**HEADERS, "Host": host})
    assert refusal(response) == (403, "supervisor_request_not_direct")


@pytest.mark.parametrize("header", [
    "Authorization", "X-Synth-City-Operator-Token", "X-Synth-City-User-Session", "X-Synth-City-Session-Token",
])
async def test_pane_credential_cannot_be_combined(client, supervisor, header):
    for path in (MAIL + "/actors/me", API + "/agent-teams/presets"):
        assert refusal(await client.get(path, headers={**HEADERS, header: "fixture"})) == (
            400, "supervisor_mixed_credentials",
        )
    assert supervisor.calls == 0


async def test_remote_and_signin_disabled(client, supervisor, signin_config, user_store):
    async with user_store() as db:
        with pytest.raises(HTTPException, match="loopback_required"):
            await caller.resolve_supervisor_caller(request(host="192.0.2.1"), db)
    signin_config.github_oauth_client_id = ""
    assert refusal(await client.get(MAIL + "/actors/me", headers=HEADERS)) == (
        409, "supervisor_identity_signin_required",
    )
    assert supervisor.calls == 0


async def test_gate_covers_every_mounted_api_route_and_docs(monkeypatch):
    from app.api.v1.read_authority import _AGENT_BRIDGE_TICKET_PATH, _EXTERNAL_ACTOR_READS, _MOUNTED_SHIM_TARGETS

    from app.api.v1 import read_authority

    monkeypatch.setattr(caller, "SUPERVISOR_WRITES", frozenset())
    monkeypatch.setattr(read_authority, "SUPERVISOR_READS", {})
    for route in iter_route_contexts(app.routes):
        path = getattr(route, "path_format", None)
        for method in getattr(route, "methods", None) or ():
            incoming = request()
            incoming.scope.update(method=method, route=route)
            allowed = (method, path) in caller._MAIL_ROUTES or (
                method in {"GET", "HEAD"} and (
                    path in _EXTERNAL_ACTOR_READS or path in _MOUNTED_SHIM_TARGETS and path != _AGENT_BRIDGE_TICKET_PATH
                )
            )
            if allowed:
                await caller.supervisor_header_gate(incoming)
            else:
                with pytest.raises(HTTPException, match="supervisor_route_not_allowed"):
                    await caller.supervisor_header_gate(incoming)


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/health", "/", API + "/mcp/auth/callback",
                                  API + "/agent-bridge/token", API + "/providers"])
async def test_mounted_gate_precedes_other_dependencies(client, supervisor, path):
    assert refusal(await client.get(path, headers=HEADERS)) == (403, "supervisor_route_not_allowed")
    assert supervisor.calls == 0


async def test_checkin_uses_pane_identity_and_records_provenance(client, user_store):
    response = await client.post(MAIL + "/supervisor-checkin", headers=HEADERS, json={
        "preset_id": 11, "next_check_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    })
    assert response.status_code == 200, response.text
    async with user_store() as db:
        assert (await db.get(AgentTeamPreset, 11)).supervisor_checkin_via == "pane"


@pytest.mark.parametrize("path", ["/actors/me", "/members", "/supervisor-inbox"])
async def test_mail_reads_authenticate_with_header_alone(client, path):
    response = await client.get(MAIL + path, headers=HEADERS)
    assert response.status_code == 200, response.text


async def test_audit_records_user_and_external_actor(user_store):
    token = current_principal.set(Principal(31, "admin", "supervisor_pane", "supervisor_pane",
                                            supervisor_actor_id=41))
    try:
        actor = audit.derive_actor(actor_kind="operator", via="api")
    finally:
        current_principal.reset(token)
    async with user_store.begin() as db:
        db.add(FactoryUser(id=31, display_name="Owner", role="admin"))
        await db.flush()
        event = await audit.record_event(db, event_kind="policy_change", source="fixture", occurred_at=NOW,
                                         actor=actor, context_snapshot={"external_actor_id": 99})
        assert (event.actor_user_id, event.actor_credential, event.via) == (31, "supervisor_pane", "supervisor_pane")
        assert event.context_snapshot["external_actor_id"] == 41


@pytest.mark.parametrize("value", ["", "-1", "9223372036854775808", "1" * 50])
async def test_invalid_session_id_fails_closed(client, value):
    assert refusal(await client.get(MAIL + "/actors/me", headers={caller.SESSION_HEADER: value})) == (
        403, "supervisor_pane_not_bound",
    )


async def test_loopback_ipv6_and_single_host_required(supervisor, user_store):
    headers = {"host": "[::1]:8000", **HEADERS}
    async with user_store() as db:
        assert (await caller.resolve_supervisor_caller(request(headers, host="::1"), db)).actor_id == 41
        incoming = request(headers)
        incoming.scope["headers"].append((b"host", b"127.0.0.1:8000"))
        with pytest.raises(HTTPException, match="supervisor_request_not_direct"):
            await caller.resolve_supervisor_caller(incoming, db)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The recorded binding must prove pane, state and owner.")
@pytest.mark.parametrize(("field", "valid", "invalid"), [
    ("pane_pid", 210, 999),
    ("state", "running", "stopping"),
    ("removed_at", None, NOW.replace(tzinfo=None)),
])
async def test_live_binding_guard_removal(client, user_store, monkeypatch, field, valid, invalid):
    owner_guard = field == "removed_at"
    model, key = (FactoryUser, 31) if owner_guard else (SupervisorSession, 101)
    async with user_store.begin() as db:
        setattr(await db.get(model, key), field, invalid)

    fields = ("id", "removed_at") if owner_guard else (
        "id", "actor_id", "owner_user_id", "state", "ended_at", "pane_pid", "pane_proc_start", "boot_id",
    )
    columns = {name: getattr(model, name) for name in fields}
    columns[field] = literal(valid)
    monkeypatch.setattr(caller, model.__name__, SimpleNamespace(
        __clause_element__=lambda: model.__table__, **columns,
    ))
    response = await client.get(MAIL + "/actors/me", headers=HEADERS)
    if response.status_code != 200:
        pytest.fail("The isolated query did not bypass the selected predicate.")
    assert response.status_code == 403


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The peer must be a loopback client.")
async def test_loopback_guard_removal(supervisor, user_store, monkeypatch):
    monkeypatch.setattr(agent_teams, "_is_loopback_request", lambda _request: True)
    async with user_store() as db:
        try:
            binding = await caller.resolve_supervisor_caller(request(host="192.0.2.1"), db)
        except HTTPException as error:
            pytest.fail(f"The isolated peer did not reach binding resolution ({error.detail}).")
        assert binding is None


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The request must be direct.")
async def test_direct_request_guard_removal(client, monkeypatch):
    monkeypatch.setattr(caller, "_is_direct", lambda _request: True)
    response = await client.get(MAIL + "/actors/me", headers={**HEADERS, "Host": "fixture.invalid:8000"})
    if response.status_code != 200:
        pytest.fail("The isolated request did not reach its read handler.")
    assert response.status_code == 403


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Every mounted route must apply the pane header gate.")
async def test_mounted_header_gate_removal(client, monkeypatch):
    async def inert_endpoint(**_kwargs):
        return Response(status_code=204)

    async def pass_gate():
        pass

    monkeypatch.setattr(routing, "run_endpoint_function", inert_endpoint)
    monkeypatch.setitem(app.dependency_overrides, caller.supervisor_header_gate, pass_gate)
    response = await client.get("/health", headers=HEADERS)
    if response.status_code != 204:
        pytest.fail("The inert endpoint did not run.")
    assert response.status_code == 403


async def test_websockets_refuse_the_supervisor_header():
    connection = HTTPConnection({"type": "websocket", "headers": request().scope["headers"]})
    with pytest.raises(WebSocketException, match="supervisor_route_not_allowed"):
        await caller.supervisor_header_gate(connection)
