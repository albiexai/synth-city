"""Check the mounted read policy with synthetic credentials and isolated data."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import pytest_asyncio
from fastapi import Response, routing
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, MockTransport
from jsonschema import Draft202012Validator
from starlette.routing import Route

from app import database
from app.api.v1 import agent_mail, agent_teams, auth_github, factory, read_authority
from app.api.v1.agent_bridge import router as agent_bridge
from app.api.v1.config import config_service
from app.api.v1.mcp import oauth_service
from app.api.v1.read_authority import API_DOCUMENTATION_PATHS, READ_AUTHORITY
from app.api.v1.route_authority import ROUTE_AUTHORITY, iter_route_contexts
from app.config import settings
from app.main import app
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, FactoryAuditEvent, FactoryUser, GithubApprovalRequest, GithubWorkItem, GithubWorkspace, MailAgentSession,
    MailExternalActor, MailMessage, MailTeamMember, SigninAttempt, TeamDirector,
)
from app.services import agent_mail_install_service, github_device_signin, github_signin
from app.services.backup_service import BackupService
from app.services.bridge_terminal_tokens import ActorTicketPrincipal, MailTicketPrincipal, TerminalTokenStore
from app.services.codex_config_service import CodexConfigService
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.github_client import GithubUserProfile, github_client
from app.services.github_coordination_service import github_coordination_service
from app.services.providers import launch_options
from app.services.user_sessions import create_session
from sqlalchemy import delete, select
from tests.agent_teams.test_github_coordination import _make_team
from tests.agent_teams.test_terminal_revision_reconciliation import seed
from tests.auth_clients import agent
from tests.factory.test_factory_context_keys import add_team, record
from tests.signin_required import required_signin as required_signin
from tests.test_bridge_terminal_authority import discovered as discovered
from tests.test_bridge_terminal_authority import watch as watch
from tests.users.external_effects import record_external_effects
from tests.users.test_github_signin import CHALLENGE, DEVICE_START, START, START_BODY, FakeGithub
from tests.users.test_github_signin import complete as complete_web_signin
from tests.users.test_github_signin import device_poll, device_start
from tests.users.test_user_sessions import issue_session
from tests.users.test_user_sessions import previewed_user as previewed_user
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, refusal, seed_slot, seed_user
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]

API = settings.api_v1_prefix
WRONG_KEY = {"X-Synth-City-Operator-Token": "synthetic-wrong-key"}
SYNTHETIC_SETTINGS = {"fixture": "synthetic-setting-value"}
HARNESS_MODULES = {
    "agents", "backup", "cli", "codex_config", "commands", "config", "context",
    "harness_scope", "hooks", "mcp", "memory", "output_styles", "permissions",
    "plans", "plugins", "projects", "providers", "sessions", "statusline", "usage",
}
PROVIDER_MEMBER_READS = {f"{API}/providers", f"{API}/providers/{{provider_id}}/operations"}
MCP_CALLBACK = f"{API}/mcp/auth/callback"


def _mounted_harness_reads():
    for route in iter_route_contexts(app.routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, APIRoute) and "GET" in route.methods:
            module = original.endpoint.__module__.removeprefix("app.api.v1.")
            if module in HARNESS_MODULES:
                yield module, route.path_format, original


def _stub_harness_endpoint(monkeypatch, route):
    # Keep FastAPI routing, request validation, and all dependencies active.
    # Replace the handler body to avoid reading installations or making network calls.
    async def respond(*, dependant, values, is_coroutine):
        assert dependant.call is route.endpoint
        return Response(status_code=204)

    monkeypatch.setattr(routing, "run_endpoint_function", respond)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "route"),
    [
        pytest.param(path, route, id=f"{module}:{path.removeprefix(API)}")
        for module, path, route in _mounted_harness_reads()
        if path not in PROVIDER_MEMBER_READS and path != MCP_CALLBACK
    ],
)
async def test_harness_reads_require_admin_with_signin_on(
    path, route, read_client, user_store, monkeypatch,
):
    _stub_harness_endpoint(monkeypatch, route)
    url = path.format_map({
        field.name: "1" if field.field_info.annotation is int else "fixture"
        for field in route.dependant.path_params
    })
    params = {
        field.alias: "fixture"
        for field in route.dependant.query_params
        if field.field_info.is_required()
    }
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")

    assert refusal(await read_client.get(url, params=params, headers=member)) == (403, "admin_required")
    for headers in (admin, OPERATOR):
        assert (await read_client.get(url, params=params, headers=headers)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(PROVIDER_MEMBER_READS))
async def test_provider_descriptors_remain_member_reads(path, read_client, user_store, monkeypatch):
    route, = [route for _, mounted_path, route in _mounted_harness_reads() if mounted_path == path]
    _stub_harness_endpoint(monkeypatch, route)
    _, _, member = await issue_session(user_store, "fixture-member")
    url = path.format(provider_id="codex-cli")

    assert refusal(await read_client.get(url)) == (401, "signin_required")
    assert (await read_client.get(url, headers=member)).status_code == 204


@pytest.mark.asyncio
async def test_codex_launch_options_include_settings_values(read_client, user_store, monkeypatch, tmp_path):
    (tmp_path / "config.toml").write_text('model = "fixture-model"\n', encoding="utf-8")
    monkeypatch.setattr(launch_options, "CodexConfigService", lambda: CodexConfigService(tmp_path))
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    url = f"{API}/providers/codex-cli/launch-options"

    assert refusal(await read_client.get(url, headers=member)) == (403, "admin_required")
    response = await read_client.get(url, headers=admin)
    assert response.status_code == 200
    assert response.json()["default_model"] == "fixture-model"


@pytest.mark.asyncio
async def test_mcp_callback_reaches_oauth_service_without_app_session(read_client, monkeypatch):
    async def handle_callback(code, state):
        assert (code, state) == ("fixture-code", "fixture-state")
        return {"server_name": "fixture-server"}

    monkeypatch.setattr(oauth_service, "handle_callback", handle_callback)
    params = {"code": "fixture-code", "state": "fixture-state"}
    response = await read_client.get(MCP_CALLBACK, params=params)
    assert response.status_code == 200
    assert "fixture-server" in response.text


@pytest.mark.asyncio
async def test_github_user_preview_is_an_admin_read(read_client, user_store, monkeypatch):
    async def lookup(*, login):
        assert login == "fixture-preview"
        return GithubUserProfile(91, login, "Fixture Preview", None, None)

    monkeypatch.setattr(github_client, "get_user_profile", lookup)
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    url = f"{API}/users/github/fixture-preview"

    assert refusal(await read_client.get(url, headers=member)) == (403, "admin_required")
    assert (await read_client.get(f"{API}/users", headers=member)).status_code == 200
    for headers in (admin, OPERATOR):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["github_user_id"] == 91


def test_every_read_route_classified():
    reads = []
    for route in iter_route_contexts(app.routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, (APIRoute, Route)):
            reads.extend((method, route.path_format) for method in route.methods & {"GET", "HEAD"})
    assert len(reads) == len(set(reads))
    assert set(reads) - ROUTE_AUTHORITY.keys() - READ_AUTHORITY.keys() == set()
    # The SPA mount replaces the root API route when the bundle is installed.
    assert READ_AUTHORITY.keys() - set(reads) <= {("GET", "/")}


def test_read_and_existing_authority_tables_do_not_overlap():
    assert READ_AUTHORITY.keys() & ROUTE_AUTHORITY.keys() == set()


@pytest_asyncio.fixture
async def read_client(user_store, signin_config, monkeypatch):
    from app.services.agent_bridge import terminal_access

    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda target: "deck")
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest_asyncio.fixture
async def mail_headers(user_store):
    """The token of an agent of team 98."""
    await add_team(user_store, 98, "Mail fixture")
    async with user_store() as db, agent(app, db, slot_id=await seed_slot(db, 98)) as caller:
        await db.execute(delete(FactoryAuditEvent))  # The row about the agent itself.
        await db.commit()
        yield {"X-Synth-City-Session-Token": caller.headers["X-Synth-City-Session-Token"]}


@pytest.mark.asyncio
async def test_user_history_requires_admin_and_does_not_initialize_bootstrap(read_client, user_store, mail_headers):
    path = f"{API}/users/history"
    assert refusal(await read_client.get(path)) == (401, "signin_required")
    assert refusal(await read_client.get(path, headers=mail_headers)) == (401, "signin_required")
    assert refusal(await read_client.get(path, headers={"X-Synth-City-Supervisor-Session": "synthetic-ticket"})) == (
        403, "supervisor_route_not_allowed",
    )
    _, _, member = await issue_session(user_store, "history-member")
    _, _, admin = await issue_session(user_store, "history-admin", role="admin")
    assert refusal(await read_client.get(path, headers=member)) == (403, "admin_required")
    for headers in (admin, OPERATOR):
        response = await read_client.get(path, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json() == {"removed": [], "next_page": None, "bootstrap_claim": None}

    async with user_store() as db:
        assert (await db.scalars(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))).all() == []
        assert (await db.scalars(select(FactoryAuditEvent.id))).all() == []


@pytest.mark.asyncio
async def test_removed_user_history_bounds_pages_and_uses_only_current_unambiguous_audit(read_client, user_store):
    admin_id, _, admin = await issue_session(user_store, "recorded-remover", role="admin")
    removal = datetime(2026, 12, 4, 12)
    async with user_store.begin() as db:
        older = await seed_user(db, "older")
        ambiguous = await seed_user(db, "ambiguous")
        recorded = await seed_user(db, "recorded", role="admin")
        active = await seed_user(db, "still-active")
        older.removed_at = removal - timedelta(days=1)
        ambiguous.removed_at = recorded.removed_at = removal
        for user, when, source, credential, reference in [
            (recorded, removal - timedelta(days=1), "user_management", "emergency_key", "shared-operator-credential"),
            (recorded, removal + timedelta(seconds=1), "user_management", "session", f"user:{admin_id}"),
            (recorded, removal + timedelta(seconds=2), "different_source", "emergency_key", "shared-operator-credential"),
            (ambiguous, removal + timedelta(seconds=1), "user_management", "session", f"user:{admin_id}"),
            (ambiguous, removal + timedelta(seconds=2), "user_management", "emergency_key", "shared-operator-credential"),
        ]:
            db.add(FactoryAuditEvent(
                occurred_at=when, event_kind="policy_change", source=source, action_outcome="applied",
                actor_kind="operator", actor_user_id=admin_id, actor_credential=credential, actor_reference=reference,
                sanitized_reason=f"Removed user {user.id}.",
            ))
        reader = {"X-Synth-City-User-Session": await create_session(db, active.id, "browser", None)}

    path = f"{API}/users/history"
    first = await read_client.get(path, params={"limit": 1}, headers=admin)
    assert first.status_code == 200
    row, = first.json()["removed"]
    assert row == {"id": recorded.id, "github_login": "recorded", "display_name": "recorded", "role": "admin",
                   "removed_at": "2026-12-04T12:00:00Z", "removed_by": "recorded-remover"}
    cursor = first.json()["next_page"]
    older_page = await read_client.get(path, params={
        "limit": 2, "before_id": cursor["id"], "before_removed_at": cursor["removed_at"],
    }, headers=admin)
    assert older_page.status_code == 200 and older_page.json()["next_page"] is None
    assert [(entry["id"], entry["removed_by"]) for entry in older_page.json()["removed"]] == [
        (ambiguous.id, None), (older.id, None),
    ]
    assert refusal(await read_client.get(path, params={"before_id": recorded.id}, headers=admin)) == (
        422, "invalid_history_cursor",
    )
    assert (await read_client.get(path, params={"limit": 101}, headers=admin)).status_code == 422
    directory = (await read_client.get(f"{API}/users", headers=reader)).json()
    assert {entry["id"] for entry in directory} == {admin_id, active.id}


@pytest.mark.asyncio
async def test_user_history_reports_real_removal_and_current_bootstrap_claim(read_client, user_store, previewed_user):
    async with user_store.begin() as db:
        member = await seed_user(db, "remove-me")
        await seed_user(db, "legacy-claim", "admin", bootstrap=True)
    _, _, admin = await issue_session(user_store, "history-admin", role="admin")
    path = f"{API}/users/history"
    claim_path = f"{API}/users/bootstrap/claim"
    history = await read_client.get(path, headers=admin)
    assert history.json()["bootstrap_claim"] == {
        "github_login": "legacy-claim", "github_user_id": None, "claimed_at": None,
    }
    assert (await read_client.delete(f"{API}/users/{member.id}", headers=OPERATOR)).status_code == 204
    assert (await read_client.delete(claim_path, headers=OPERATOR)).status_code == 204
    unclaimed = (await read_client.get(path, headers=admin)).json()
    assert unclaimed["bootstrap_claim"] is None
    assert unclaimed["removed"][0]["removed_by"] == "Emergency key"
    claim = {name: previewed_user[name] for name in ("github_login", "github_user_id")}
    assert (await read_client.post(claim_path, headers=OPERATOR, json=claim)).status_code == 200
    current = (await read_client.get(path, headers=admin)).json()["bootstrap_claim"]
    assert (current["github_login"], current["github_user_id"]) == ("other", 91)
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.sanitized_reason.like("Claimed bootstrap user %.")))
    assert datetime.fromisoformat(current["claimed_at"]) == event.occurred_at.replace(tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_member_audit_requires_team_filter(read_client, user_store):
    await add_team(user_store, 1, "First team")
    await add_team(user_store, 2, "Second team")
    await record(user_store, team_id=1)
    await record(user_store, team_id=2)
    await record(user_store)
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url = f"{API}/factory/audit-events"

    for params in ({}, {"scope_id": "1"}, {"team_context_key": " "}):
        assert refusal(await read_client.get(url, headers=member, params=params)) == (403, "admin_required")

    response = await read_client.get(url, headers=member, params={"team_id": "1"})
    assert response.status_code == 200
    listing = response.json()
    assert listing["total"] == 1
    (event,) = listing["items"]
    assert event["team_preset_id"] == 1
    for params in (
        {"team_context_key": event["team_context_key"]},
        {"team_id": "1", "team_context_key": ""},
    ):
        filtered = await read_client.get(url, headers=member, params=params)
        assert filtered.status_code == 200
        assert filtered.json()["items"] == [event]

    for headers in (admin, OPERATOR):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200
        assert response.json()["total"] == 3
        assert {row["team_preset_id"] for row in response.json()["items"]} == {None, 1, 2}


@pytest.mark.asyncio
async def test_member_revisions_redact_command_details(read_client, user_store, mail_headers):
    async with user_store() as db:
        scope, item, revision, _ = await seed(db)
        private_fields = {
            "allowed_commands": ["synthetic-command"],
            "tool_fallbacks": {"synthetic-tool": {"package": "synthetic-package"}},
            "summary": "synthetic-scope",
            "result_summary": "synthetic-result",
            "cancellation_reason": "synthetic-cancellation",
            "evidence": {"text": "synthetic-evidence"},
            "dispatch_nonce": revision.dispatch_nonce,
        }
        for field, value in private_fields.items():
            setattr(revision, field, value)
        db.add(GithubApprovalRequest(
            work_item_id=item.id, scope_revision_id=revision.id, request_kind="continuation",
            approval_round=1, dispatch_nonce=revision.dispatch_nonce,
            owner_member_id=revision.owner_member_id, leader_member_id=revision.owner_member_id,
            request_fingerprint="synthetic-fingerprint", status="approved", reason="synthetic-reason",
        ))
        await db.commit()

    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url = f"{API}/agent-teams/github-work-items/{item.id}/scope-revisions"
    terminal_url = f"{API}/agent-teams/presets/{scope.preset_id}/terminal-revisions"

    response = await read_client.get(url, headers=member)
    assert response.status_code == 200
    (member_row,) = response.json()
    assert member_row["id"] == revision.id
    assert private_fields.keys().isdisjoint(member_row)
    assert {"dispatch_nonce", "reason"}.isdisjoint(member_row["approval_request"])
    assert member_row.get("details_redacted") is True
    assert member_row["approval_request"]["status"] == "approved"
    assert refusal(await read_client.get(url, headers=mail_headers)) == (403, "not_team_member")
    assert refusal(await read_client.get(url)) == (401, "signin_required")

    response = await read_client.get(terminal_url, headers=member)
    assert response.status_code == 200
    (member_terminal,) = response.json()["revisions"]
    assert member_terminal["revision_id"] == revision.id
    assert "context_sha256" not in member_terminal
    assert member_terminal.get("details_redacted") is True

    for headers in (admin, OPERATOR):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200
        (full,) = response.json()
        assert {field: full[field] for field in private_fields} == private_fields
        assert full["approval_request"]["reason"] == "synthetic-reason"
        assert full["approval_request"]["dispatch_nonce"] == private_fields["dispatch_nonce"]
        assert "details_redacted" not in full
        response = await read_client.get(terminal_url, headers=headers)
        assert response.status_code == 200
        (full_terminal,) = response.json()["revisions"]
        assert len(full_terminal["context_sha256"]) == 64
        assert "details_redacted" not in full_terminal


FULL_ROW, SHORT_ROW = "GithubApprovalRequestResponse", "RedactedGithubApprovalRequestResponse"


def documented_rows(row) -> list[str]:
    """The approval rows of the OpenAPI document that this real row fits."""
    components = app.openapi()["components"]
    return [name for name in (FULL_ROW, SHORT_ROW) if Draft202012Validator(
        {"$ref": f"#/components/schemas/{name}", "components": components}).is_valid(row)]


def test_the_document_names_both_rows_of_the_approval_history():
    """A field that is added to one row needs a decision about the other. (#3255)"""
    document = app.openapi()
    path = f"{API}/agent-teams/github-work-items/{{item_id}}/approval-requests"
    answer, cancelled = (
        document["paths"][route][method]["responses"]["200"]["content"]["application/json"]["schema"]
        for route, method in ((path, "get"), (path + "/{request_id}/cancel", "post")))
    full, short = ({"$ref": f"#/components/schemas/{name}"} for name in (FULL_ROW, SHORT_ROW))
    assert answer["anyOf"] == [{"type": "array", "items": full}, {"type": "array", "items": short}]
    assert cancelled == full
    full, short = (document["components"]["schemas"][name] for name in (FULL_ROW, SHORT_ROW))
    assert short["properties"].keys() ^ full["properties"].keys() == {"dispatch_nonce", "reason", "details_redacted"}
    assert short["properties"]["details_redacted"]["const"] is True
    assert set(short["required"]) == set(full["required"]) - {"dispatch_nonce"} | {"details_redacted"}


@pytest.mark.asyncio
async def test_approval_history_for_each_caller_of_the_read_gate(read_client, user_store, mail_headers):
    """A person gets no nonce and no free text. An agent cannot tell another team's item from none. (#3250)"""
    async with user_store() as db:
        scope, item, revision, _ = await seed(db)
        db.add(GithubApprovalRequest(
            work_item_id=item.id, request_kind="initial_plan", approval_round=1, dispatch_nonce="synthetic-nonce",
            owner_member_id=revision.owner_member_id, leader_member_id=revision.owner_member_id,
            request_fingerprint="synthetic-fingerprint", status="rejected", reason="synthetic-reason",
        ))
        slot_id = await seed_slot(db, scope.preset_id)
        await db.commit()
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url, missing = (f"{API}/agent-teams/github-work-items/{number}/approval-requests" for number in (item.id, 999))
    short_rows = []

    for headers in (member, admin):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        (row,) = response.json()
        assert {"dispatch_nonce", "reason"}.isdisjoint(row) and row["details_redacted"] is True
        assert (row["status"], row["request_delivery_status"]) == ("rejected", "not_pending")
        assert documented_rows(row) == [SHORT_ROW]
        short_rows.append(row)
        assert refusal(await read_client.get(missing, headers=headers)) == (404, "work_item_not_found")

    async with user_store() as db, agent(app, db, slot_id=slot_id) as teammate:
        for response in (await teammate.get(url), await read_client.get(url, headers=OPERATOR)):
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            (row,) = response.json()
            assert (row["dispatch_nonce"], row["reason"]) == ("synthetic-nonce", "synthetic-reason")
            assert "details_redacted" not in row
            assert documented_rows(row) == [FULL_ROW]
            shared = {name: value for name, value in row.items() if name not in ("dispatch_nonce", "reason")}
            assert short_rows == [shared | {"details_redacted": True}] * 2  # the times too, with their Z

    assert refusal(await read_client.get(url)) == (401, "signin_required")
    for path in (url, missing):
        assert refusal(await read_client.get(path, headers=mail_headers)) == (403, "not_team_member")


@pytest.mark.asyncio
async def test_coordination_request_gives_its_token_to_the_leader_alone(read_client, user_store, monkeypatch):
    """Every signed-in person reads the request. Of the agents only the current Leader does. (#3250)"""
    await add_team(user_store, 98, "Other team")
    async with user_store() as db:
        team = await _make_team(db, monkeypatch)
        await github_coordination_service.reconcile(db, team.scope_id, team.client)
        db.add(AgentPaneBinding(preset_id=team.preset.id, slot_id=team.leader.team_slot_id,
                                pane_pid=team.leader.bound_pane_pid, pane_proc_start=team.leader.bound_pane_proc_start))
        other_slot = await seed_slot(db, 98)
        await db.commit()
    monkeypatch.setattr("app.services.github_coordination_service.github_client", team.client)
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    leader = {"X-Synth-City-Session-Token": "fixture-session-token"}
    url, missing = (f"{API}/agent-teams/github-scopes/{number}/coordination-request" for number in (team.scope_id, 999))

    for headers, has_token in ((leader, True), (member, False), (admin, False), (OPERATOR, False)):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert [seen["issue_number"] for seen in response.json()["observations"]] == [7, 8]
        assert ("snapshot_token" in response.json(), "token" in response.text) == (has_token, has_token)

    assert refusal(await read_client.get(url)) == (401, "signin_required")
    async with user_store() as db, agent(app, db, slot_id=team.item.owner_slot_id) as teammate:
        for autonomy in (True, False):  # with autonomy off no token exists, and the read is still the Leader's
            (await db.get(AgentTeamPreset, team.preset.id)).autonomy_enabled = autonomy
            await db.commit()
            assert refusal(await teammate.get(url)) == (403, "current_leader_required")
    async with user_store() as db, agent(app, db, slot_id=other_slot) as outsider:
        for path in (url, missing):
            assert refusal(await outsider.get(path)) == (403, "not_team_member")


@pytest.mark.asyncio
async def test_user_session_never_treated_as_operator_on_reads(read_client, user_store, mail_headers):
    await add_team(user_store, 1, "Limits team", scope=(7, "fixture", "fixture"))
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url = f"{API}/factory/context-keys"
    assert refusal(await read_client.get(url, headers=member)) == (403, "admin_required")
    assert refusal(await read_client.get(url, headers=admin | WRONG_KEY)) == (401, "operator_token_invalid")
    assert refusal(await read_client.get(url, headers=admin | mail_headers)) == (403, "director_action_not_via_mail")
    for headers in (admin, OPERATOR):
        assert (await read_client.get(url, headers=headers)).status_code == 200
    assert (await read_client.get(f"{API}/users", headers=member)).status_code == 200
    assert (await read_client.get(f"{API}/agent-teams/github-scopes/7/settings", headers=member)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/users", "/factory/context-keys"], ids=["user", "admin"])
async def test_wrong_operator_key_alone_is_rejected_on_protected_reads(read_client, path):
    assert refusal(await read_client.get(f"{API}{path}", headers=WRONG_KEY)) == (
        401, "operator_token_invalid",
    )


@pytest.mark.asyncio
async def test_unclassified_mounted_read_fails_closed(read_client, user_store, monkeypatch):
    _, _, member = await issue_session(user_store, "member")
    url = f"{API}/users"
    assert (await read_client.get(url, headers=member)).status_code == 200

    monkeypatch.delitem(READ_AUTHORITY, ("GET", url))

    assert refusal(await read_client.get(url, headers=member)) == (
        500, "Read authority is not configured",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["file", "raw"])
async def test_admin_session_passes_file_read_guard(route, read_client, user_store, monkeypatch):
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    fixture = {"contents": "synthetic file content"}
    monkeypatch.setattr(CodexConfigService, "get_file_content", lambda self, path: fixture)
    url = f"{API}/codex-config/{route}"
    params = {"path": "fixture.toml"}
    assert refusal(await read_client.get(url, params=params, headers=member)) == (403, "admin_required")
    for headers in (admin, OPERATOR):
        response = await read_client.get(url, params=params, headers=headers)
        assert response.status_code == 200
        assert response.json() == fixture


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "settings_method", "expected_payload"),
    [
        ("/backup/1/download", None, None),
        ("/config/resolved", "get_resolved_config", SYNTHETIC_SETTINGS),
        ("/config/scopes", "get_all_scoped_settings", {"scopes": SYNTHETIC_SETTINGS}),
        (
            "/config/settings/user", "get_settings_by_scope",
            {"settings": SYNTHETIC_SETTINGS, "scope": "user"},
        ),
    ],
    ids=["backup-download", "resolved-config", "scoped-config", "settings-by-scope"],
)
async def test_raw_reads_require_admin_with_signin_on(
    path, settings_method, expected_payload, read_client, user_store, monkeypatch, tmp_path,
):
    if settings_method is None:
        archive_path = tmp_path / "synthetic.zip"
        with ZipFile(archive_path, "w") as archive:
            archive.writestr("fixture.txt", "Synthetic backup")
        expected_payload = archive_path.read_bytes()

        async def get_backup(self, backup_id):
            return SimpleNamespace(file_path=str(archive_path))

        monkeypatch.setattr(BackupService, "get_backup", get_backup)
    else:
        monkeypatch.setattr(config_service, settings_method, lambda *args: SYNTHETIC_SETTINGS)

    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url = f"{API}{path}"
    assert refusal(await read_client.get(url, headers=member)) == (403, "admin_required")

    for headers in (admin, OPERATOR):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200
        if isinstance(expected_payload, bytes):
            assert response.content == expected_payload
        else:
            assert response.json() == expected_payload


@pytest.mark.asyncio
async def test_mail_session_reads_agent_routes_only(read_client, user_store, mail_headers):
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    status_url = f"{API}/agent-mail/authentication-status"
    inbox_url = f"{API}/agent-mail/agent/inbox"
    assert (await read_client.get(status_url, headers=mail_headers)).status_code == 200
    assert (await read_client.get(inbox_url, headers=mail_headers)).status_code == 200
    assert refusal(await read_client.get(inbox_url, headers=admin)) == (401, "session_token_required")
    assert refusal(await read_client.get(f"{API}/users", headers=mail_headers)) == (401, "signin_required")


@pytest.mark.asyncio
async def test_public_liveness_and_protected_reads(read_client, user_store, monkeypatch):
    _, _, member = await issue_session(user_store, "member")
    url = f"{API}/health"
    assert refusal(await read_client.get(url)) == (401, "signin_required")
    protected_health = await read_client.get(url, headers=member)
    assert protected_health.status_code == 200
    assert {"name", "version", "health", "reasons", "read_admission"} <= protected_health.json().keys()
    for path in API_DOCUMENTATION_PATHS:
        assert refusal(await read_client.get(path)) == (401, "signin_required")
        assert (await read_client.head(path)).status_code == 401
        assert (await read_client.get(path, headers=member)).status_code == 200
    # #2402: the public probe names no version with sign-in on; signed-in clients read it from /auth/me.
    assert (await read_client.get("/health")).json() == {"status": "running"}

    def unexpected_database():
        pytest.fail("The documentation read gate opened a database without a session")

    with monkeypatch.context() as patch:
        patch.setattr(database, "AsyncSessionLocal", unexpected_database)
        assert refusal(await read_client.get("/docs")) == (401, "signin_required")
        assert (await read_client.get("/docs", headers=OPERATOR)).status_code == 200


@pytest.mark.asyncio
async def test_anonymous_read_401_everywhere_but_public(read_client, user_store):
    # A local session on another computer is refused like nobody (SI-A3). The client's Host is not local.
    async with user_store.begin() as db:
        admin = await seed_user(db, "local-admin", "admin")
        local_session = {"X-Synth-City-User-Session": await create_session(db, admin.id, "browser", None, method="local")}
    effects = []
    with record_external_effects(effects):
        for (method, path), authority in READ_AUTHORITY.items():
            if authority in {"user", "admin", "admin_or_team_director", "agent_or_user"}:
                url = re.sub(r"\{[^}]+\}", "0", path)
                response = await read_client.request(method, url)
                assert response.status_code == 401, (method, path, response.status_code)
                response = await read_client.request(method, url, headers=local_session)
                assert response.status_code == 401, (method, path, response.status_code)
                if method != "HEAD":
                    assert response.json()["detail"] == "local_session_requires_local_request", path
    assert effects == []


async def _assert_web_completion_checks(client, monkeypatch):
    now = 1000
    with monkeypatch.context() as patch:
        patch.setattr(github_signin, "time", lambda: now)
        state = github_signin.start_web_signin("fixture-nonce", CHALLENGE, False)["state"]
        payload, signature = state.split(".")
        invalid_signature = ("x" if signature[0] != "x" else "y") + signature[1:]
        invalid = await complete_web_signin(client, f"{payload}.{invalid_signature}")
        wrong_verifier = await complete_web_signin(client, state, verifier="w" * 43)
        now += 600
        expired = await complete_web_signin(client, state)
    for response in (invalid, wrong_verifier, expired):
        assert refusal(response) == (400, "github_state_invalid")


async def _assert_web_start_checks(client, monkeypatch):
    monkeypatch.setattr(auth_github, "_start_limiter", github_device_signin.SigninStartLimiter())
    for _ in range(5):
        assert (await client.post(START, json=START_BODY)).status_code == 200
    assert refusal(await client.post(START, json=START_BODY)) == (429, "too_many_signin_attempts")
    transport = ASGITransport(app=app, client=("192.0.2.1", 123))
    async with AsyncClient(transport=transport, base_url="http://test") as other:
        assert (await other.post(START, json=START_BODY)).status_code == 200


async def _assert_device_checks(client, user_store, monkeypatch):
    provider = FakeGithub()
    transport = MockTransport(provider.handle)
    limiter = github_device_signin.SigninStartLimiter
    monkeypatch.setattr(github_device_signin, "_start_limiter", limiter())
    monkeypatch.setattr(
        github_device_signin, "github_http_client",
        lambda base_url, _: AsyncClient(transport=transport, base_url=base_url),
    )
    for _ in range(5):
        await device_start(client)
    assert refusal(await client.post(DEVICE_START)) == (429, "too_many_signin_attempts")

    now = github_device_signin._utc_now()
    expired_handle, consumed_handle = "e" * 43, "c" * 43
    invalid_attempts = (
        (expired_handle, now - timedelta(minutes=1), None),
        (consumed_handle, now + timedelta(minutes=10), now),
    )
    async with user_store.begin() as db:
        db.add_all([
            SigninAttempt(
                handle_sha256=sha256(str(index).encode()).hexdigest(),
                flow="device", created_at=now, expires_at=now + timedelta(minutes=10),
            )
            for index in range(195)
        ])
        db.add_all([
            SigninAttempt(
                handle_sha256=sha256(handle.encode()).hexdigest(), flow="device", created_at=now,
                expires_at=expires_at, consumed_at=consumed_at, interval_seconds=5,
                device_code="synthetic-device-code",
            )
            for handle, expires_at, consumed_at in invalid_attempts
        ])
    for handle in (expired_handle, consumed_handle, "x" * 43, "malformed"):
        assert refusal(await device_poll(client, handle)) == (400, "github_state_invalid")
    monkeypatch.setattr(github_device_signin, "_start_limiter", limiter())
    assert refusal(await client.post(DEVICE_START)) == (429, "too_many_signin_attempts")
    assert provider.calls == [("POST", "/login/device/code")] * 5


@pytest.mark.asyncio
async def test_open_and_agent_writes_refuse_anonymous_with_signin_on(
    read_client, user_store, signin_config, monkeypatch, tmp_path,
):
    public = {
        ("GET", f"{API}/auth/status"),
        ("GET", f"{API}/mcp/auth/callback"),
        ("POST", f"{API}/auth/github/web/start"),
        ("POST", f"{API}/auth/github/web/complete"),
        ("POST", f"{API}/auth/github/device/start"),
        ("POST", f"{API}/auth/github/device/poll"),
    }
    native_fallbacks = {
        f"{API}/agent-mail/hooks/{path}": {"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": "Check your Albiex Synth City inbox.",
        }}
        for path, event in (("session-start", "SessionStart"), ("user-prompt-submit", "UserPromptSubmit"))
    }
    native_fallbacks.update({f"{API}/agent-mail/hooks/{path}": {}
                             for path in ("session-end", "input-wait", "post-tool-use")})
    native_fallbacks[f"{API}/agent-mail/hooks/pre-tool-use"] = {"guard": "allow"}
    reads = {"GET", "HEAD", "OPTIONS", "WEBSOCKET"}
    register = f"{API}/agent-mail/agent/register"
    registration = {"source": "mcp", "provider": "codex-cli", "session_key": "mcp:anonymous-fixture",
                    "cwd": str(tmp_path)}
    monkeypatch.setattr(agent_mail, "resolve_request_pane", lambda request: None)
    monkeypatch.setattr(github_device_signin, "monotonic", lambda: 100.0)
    effects = []
    with record_external_effects(effects):
        for (method, path), authority in ROUTE_AUTHORITY.items():
            if method in reads or (method, path) in public or authority.holder not in {"open", "agent"}:
                continue
            url = re.sub(r"\{[^}]+\}", "0", path)
            response = await read_client.request(method, url, json=registration if path == register else {})
            if path in native_fallbacks:
                assert (response.status_code, response.json()) == (200, native_fallbacks[path]), (method, path)
                continue
            assert 400 <= response.status_code < 500, (method, path, response.status_code)
        await _assert_web_completion_checks(read_client, monkeypatch)
        await _assert_web_start_checks(read_client, monkeypatch)
        signin_config.github_device_flow_enabled = True
        await _assert_device_checks(read_client, user_store, monkeypatch)
        status = await read_client.get(f"{API}/auth/status")
        assert status.status_code == 200
        assert status.json() == {
            "signin_enabled": True, "device_flow_enabled": True, "instance_id": status.json()["instance_id"],
            "github_signin_available": True, "remembered_sessions": True, "local_signin_available": False,
        }
    assert effects == []


@pytest.mark.asyncio
async def test_emergency_key_reads_and_writes_with_signin_on(read_client, user_store, previewed_user):
    url = f"{API}/users"
    assert (await read_client.get(url, headers=OPERATOR)).status_code == 200
    assert (await read_client.post(url, headers=OPERATOR, json=previewed_user)).status_code == 201
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.actor_credential == "emergency_key"))
    assert event is not None
    assert (event.actor_kind, event.via) == ("operator", "api")


@pytest.mark.asyncio
async def test_factory_read_visibility_uses_signin_principal(read_client, user_store, monkeypatch):
    observed = []

    async def project(request, db, visibility, query, model, load, *, retain=None):
        observed.append(visibility)
        return Response(status_code=204)

    monkeypatch.setattr(factory, "_shared_projection", project)
    member_id, _, headers = await issue_session(user_store, "visibility-member")
    _, _, admin = await issue_session(user_store, "visibility-admin", role="admin")
    for credential in (headers, admin, OPERATOR):
        assert (await read_client.get(f"{API}/factory/overview", headers=credential)).status_code == 204
    assert observed == [("user", member_id, "member"), ("operator",), ("operator",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["mail", "user"])
async def test_wrong_key_refused_with_mail_session_signin_on(credential, read_client, user_store, mail_headers):
    if credential == "user":
        _, _, headers = await issue_session(user_store, "read-member")
        path = "/users"
    else:
        headers = mail_headers
        path = "/agent-mail/agent/inbox"
    assert refusal(await read_client.get(API + path, headers=headers | WRONG_KEY)) == (401, "operator_token_invalid")
    if credential == "mail":
        result = await read_client.post(
            API + "/agent-teams/github-work-items/-1/retry", headers=headers | WRONG_KEY, json={},
        )
        assert refusal(result) == (401, "operator_token_invalid")


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge,purpose", [("agent", "readonly"), ("agent", "attachment"), ("cc", "readonly")])
async def test_readonly_ticket_needs_signin_when_on(bridge, purpose, read_client, user_store, watch):
    path = f"{API}/{bridge}-bridge/token"
    params = {"target": "deck:0.0", "purpose": purpose}
    assert refusal(await read_client.get(path, params=params)) == (401, "signin_required")
    _, _, member = await issue_session(user_store, "ticket-member")
    if purpose == "readonly":
        assert refusal(await read_client.get(path, params=params, headers=member)) == (403, "admin_required")
        _, member = await watch.director_session()
    else:
        assert refusal(await read_client.get(path, params=params, headers=member)) == (403, "admin_required")
        _, _, member = await issue_session(user_store, "attachment-admin", role="admin")
    response = await read_client.get(path, params=params, headers=member)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["token"]


@pytest.mark.asyncio
async def test_shim_ticket_with_mail_session_still_works(read_client, user_store, mail_headers, monkeypatch):
    async with user_store.begin() as db:
        session = await db.scalar(select(MailAgentSession))
        session.tmux_target, session.pane_id = "own-pane", "%7"
        session.pid = session.bound_pane_pid
    store = TerminalTokenStore()
    monkeypatch.setattr(agent_bridge, "_terminal_tokens", store)

    async def target_team(db, targets, params):
        assert targets == (("pane", "target"),)
        return {"own-pane": 98, "other-pane": 99}.get(params["target"])

    monkeypatch.setattr(read_authority, "team_for_route", target_team)
    path = f"{API}/agent-bridge/token"
    response = await read_client.get(path, params={"target": "own-pane", "purpose": "attachment"}, headers=mail_headers)
    assert response.status_code == 200
    assert store._tokens[response.json()["token"]].principal == MailTicketPrincipal(
        session.member_id, session.id, "%7", session.bound_pane_pid, session.bound_pane_proc_start,
    )
    response = await read_client.get(path, params={"target": "other-pane", "purpose": "attachment"}, headers=mail_headers)
    assert refusal(response) == (403, "not_team_member")
    response = await read_client.get(path, params={"target": "own-pane", "purpose": "readonly"}, headers=mail_headers)
    assert refusal(response) == (401, "signin_required")


@pytest.mark.asyncio
async def test_bound_actor_attachment_ticket_retains_actor_and_team(read_client, user_store, monkeypatch):
    await add_team(user_store, 1, "Actor attachment team")
    credential = "synthetic-attachment-actor-key"
    async with user_store.begin() as db:
        actor = MailExternalActor(actor_key="attachment-actor", display_name="Attachment actor",
                                  token_hash=external_agent_mail_service._hash_token(credential))
        db.add(actor)
        await db.flush()
        (await db.get(AgentTeamPreset, 1)).supervisor_actor_id = actor.id
    store = TerminalTokenStore()
    monkeypatch.setattr(agent_bridge, "_terminal_tokens", store)

    async def fixture_team(_db, _kind, target):
        return 1 if target == "own-pane" else 2

    async def target_team(db, targets, params):
        assert targets == (("pane", "target"),)
        return await fixture_team(db, "pane", params["target"])

    monkeypatch.setattr(read_authority, "team_for_route", target_team)
    monkeypatch.setattr(agent_bridge, "team_for", fixture_team)
    headers = {"Authorization": f"Bearer {credential}"}
    path = f"{API}/agent-bridge/token"
    response = await read_client.get(path, params={"target": "own-pane", "purpose": "attachment"}, headers=headers)
    assert response.status_code == 200
    assert store._tokens[response.json()["token"]].principal == ActorTicketPrincipal(actor.id, 1)
    denied = await read_client.get(path, params={"target": "other-pane", "purpose": "attachment"}, headers=headers)
    assert refusal(denied) == (403, "not_team_member")


@pytest.mark.asyncio
async def test_actor_reads_limited_to_own_team(read_client, user_store, mail_headers):
    token = "synthetic-actor-read-key"
    await add_team(user_store, 1, "Actor team", scope=(11, "fixture", "own"))
    await add_team(user_store, 2, "Other team")
    async with user_store.begin() as db:
        actor = MailExternalActor(actor_key="read-actor", display_name="Read actor",
                                  token_hash=external_agent_mail_service._hash_token(token))
        db.add(actor)
        await db.flush()
        team = await db.get(AgentTeamPreset, 1)
        team.supervisor_actor_id = actor.id
        item = GithubWorkItem(scope_id=11, issue_number=1, issue_title="Fixture", issue_url="fixture",
                              github_updated_at=datetime(2026, 1, 1))
        db.add(item)
        await db.flush()
        item_id = item.id

    base = f"{API}/agent-teams/presets"
    bearer = {"Authorization": f"Bearer {token}"}
    own, other = f"{base}/1/github-work-items", f"{base}/2/github-work-items"
    assert (await read_client.get(own, headers=bearer)).status_code == 200
    assert refusal(await read_client.get(own, headers=bearer | WRONG_KEY)) == (401, "operator_token_invalid")
    assert refusal(await read_client.get(other, headers=bearer)) == (403, "not_team_member")
    assert refusal(await read_client.get(own, headers=bearer | mail_headers)) == (403, "not_team_member")
    assert [team["id"] for team in (await read_client.get(base, headers=bearer)).json()["presets"]] == [1]
    for path in (f"github-work-items/{item_id}/approval-requests", "github-scopes/11/coordination-request"):
        response = await read_client.get(f"{API}/agent-teams/{path}", headers=bearer)
        assert refusal(response) == (401, "signin_required")  # not for an actor, also on its own team
    _, _, member = await issue_session(user_store, "actor-test-user")
    assert (await read_client.get(other, headers=member)).status_code == 200


@pytest.mark.asyncio
async def test_mail_roster_lists_only_the_callers_team(read_client, user_store, mail_headers):
    await add_team(user_store, 99, "Other team")
    async with user_store.begin() as db:
        db.add(MailTeamMember(
            identity_key="other-team-member", display_name="Other team member",
            repo_id="fixture", repo_path="/fixture", repo_name="fixture", team_preset_id=99,
        ))

    response = await read_client.get(f"{API}/agent-mail/team", params={"sync": False}, headers=mail_headers)
    assert response.status_code == 200
    assert [member["team_preset_id"] for member in response.json()["members"]] == [98]


@pytest.mark.asyncio
async def test_mail_operational_reads_accept_keyless_web_sessions(read_client, user_store, mail_headers):
    async with user_store.begin() as db:
        recipient = await db.scalar(select(MailTeamMember).where(MailTeamMember.team_preset_id == 98))
        root = MailMessage(recipient_member_id=recipient.id, body_markdown="Synthetic Mail thread")
        db.add(root)
        await db.flush()
        root_id = root.id

    _, _, member = await issue_session(user_store, "mail-web-member")
    _, _, admin = await issue_session(user_store, "mail-web-admin", role="admin")
    for path in ("/team?sync=false", "/messages", f"/messages/{root_id}/thread"):
        url = f"{API}/agent-mail{path}"
        assert refusal(await read_client.get(url)) == (401, "signin_required")
        for headers in (member, admin, mail_headers, OPERATOR):
            response = await read_client.get(url, headers=headers)
            assert response.status_code == 200
            if path.endswith("/thread"):
                assert response.json()["root"]["id"] == root_id
            assert refusal(await read_client.get(url, headers=headers | WRONG_KEY)) == (
                401, "operator_token_invalid",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name", ["scope_id", "work_item_id"])
async def test_team_summary_refuses_foreign_filter(
    filter_name, read_client, user_store, mail_headers,
):
    other_scope_id = 56
    await add_team(user_store, 99, "Other team", scope=(other_scope_id, "fixture", "other-repo"))
    async with user_store.begin() as db:
        item = GithubWorkItem(
            scope_id=other_scope_id, issue_number=7, issue_title="Other issue",
            issue_url="https://example.invalid/fixture/other-repo/issues/7",
            github_updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(item)
        await db.flush()
        foreign_ids = {"scope_id": other_scope_id, "work_item_id": item.id}

    response = await read_client.get(
        f"{API}/agent-teams/presets/98/summary",
        params={filter_name: foreign_ids[filter_name]},
        headers=mail_headers,
    )
    assert refusal(response) == (403, "not_team_member")


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["status", "snippets"])
async def test_mail_install_reads_accept_only_admin_or_key(
    endpoint, read_client, user_store, mail_headers, monkeypatch,
):
    async def install_status():
        return {
            "claude_code_hooks": [], "claude_code_hooks_missing": [],
            "claude_code_mcp_installed": False, "codex_cli_available": False,
            "codex_mcp_installed": False, "curl_available": False,
            "shim_path": "", "python_path": "", "synth_city_url": "",
        }

    def install_snippets():
        return {"codex_config_toml": "", "codex_agents_md": ""}

    monkeypatch.setattr(agent_mail_install_service, "get_install_status", install_status)
    monkeypatch.setattr(agent_mail_install_service, "get_snippets", install_snippets)
    _, _, member = await issue_session(user_store, "member")
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    url = f"{API}/agent-mail/install/{endpoint}"
    assert refusal(await read_client.get(url)) == (401, "signin_required")
    assert refusal(await read_client.get(url, headers=member)) == (403, "admin_required")
    assert refusal(await read_client.get(url, headers=mail_headers)) == (401, "signin_required")
    assert refusal(await read_client.get(url, headers=admin | WRONG_KEY)) == (401, "operator_token_invalid")
    for headers in (admin, OPERATOR):
        response = await read_client.get(url, headers=headers)
        assert response.status_code == 200
    assert refusal(await read_client.get(url, headers=WRONG_KEY)) == (401, "operator_token_invalid")


WORKSPACE_READINESS_PATH = "/agent-teams/github-scopes/{scope_id}/workspaces/readiness"


def _assert_workspace_readiness_scope_rule(targets):
    assert READ_AUTHORITY[("GET", API + WORKSPACE_READINESS_PATH)] == "admin_or_team_director"
    assert targets.get(WORKSPACE_READINESS_PATH) == (("scope", "scope_id"),)


def test_workspace_readiness_is_bound_to_the_route_scope():
    _assert_workspace_readiness_scope_rule(read_authority._DIRECTOR_READ_TARGETS)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The readiness policy must name its scope target.")
def test_workspace_readiness_team_target_removal():
    targets = dict(read_authority._DIRECTOR_READ_TARGETS)
    targets.pop(WORKSPACE_READINESS_PATH)
    _assert_workspace_readiness_scope_rule(targets)


def workspace_readiness(scope_id):
    return API + WORKSPACE_READINESS_PATH.format(scope_id=scope_id)


@pytest.mark.asyncio
async def test_workspace_readiness_director_admission_and_redaction(read_client, user_store, mail_headers):
    await add_team(user_store, 1, "Directed team", scope=(11, "fixture", "directed"))
    await add_team(user_store, 2, "Other team", scope=(22, "fixture", "other"))
    director_id, _, director = await issue_session(user_store, "workspace-director")
    _, _, member = await issue_session(user_store, "workspace-member")
    _, _, admin = await issue_session(user_store, "workspace-admin", role="admin")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=1, user_id=director_id))
        db.add_all([
            GithubWorkspace(id=101, scope_id=11, path="/fixture/private-checkout", enabled=False),
            GithubWorkspace(id=202, scope_id=22, path="/fixture/other-checkout", enabled=False),
        ])

    response = await read_client.get(workspace_readiness(11), headers=director)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"scope_id": 11, "workspaces": [{
        "workspace_id": 101, "path": None, "kind": "worktree", "state": "blocked",
        "reason": "workspace_disabled", "leased_issue_number": None,
    }], "waiting_items": []}
    for scope_id in (22, 33):
        assert refusal(await read_client.get(workspace_readiness(scope_id), headers=director)) == (
            403, "not_team_director",
        )
    assert refusal(await read_client.get(workspace_readiness(11), headers=member)) == (403, "not_team_director")
    for headers in ({}, mail_headers):
        assert (await read_client.get(workspace_readiness(11), headers=headers)).status_code == 401
    for path in ("activation-readiness", "workspaces"):
        assert refusal(await read_client.get(f"{API}/agent-teams/github-scopes/11/{path}", headers=director)) == (
            403, "admin_required",
        )
    for headers in (admin, OPERATOR):
        result = await read_client.get(workspace_readiness(22), headers=headers)
        assert result.status_code == 200
        assert result.json()["workspaces"][0]["path"] == "/fixture/other-checkout"


@pytest.mark.asyncio
async def test_workspace_readiness_rechecks_grant_after_observation(read_client, user_store, monkeypatch):
    await add_team(user_store, 1, "Directed team", scope=(11, "fixture", "directed"))
    director_id, _, director = await issue_session(user_store, "workspace-revoked-director")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=1, user_id=director_id))

    observe = agent_teams.read_workspace_readiness

    async def revoke_during_read(db, scope, *, director_view):
        result = await observe(db, scope, director_view=director_view)
        async with user_store.begin() as other:
            await other.execute(delete(TeamDirector).where(TeamDirector.preset_id == 1, TeamDirector.user_id == director_id))
        return result

    monkeypatch.setattr(agent_teams, "read_workspace_readiness", revoke_during_read)
    assert refusal(await read_client.get(workspace_readiness(11), headers=director)) == (403, "not_team_director")


@pytest.mark.asyncio
async def test_workspace_readiness_director_route_reports_overflow(read_client, user_store):
    await add_team(user_store, 1, "Directed team", scope=(11, "fixture", "directed"))
    director_id, _, director = await issue_session(user_store, "workspace-overflow-director")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=1, user_id=director_id))
        db.add_all([
            GithubWorkItem(scope_id=11, issue_number=number, issue_title="Waiting",
                           issue_url="https://example.test/issues", github_updated_at=datetime.utcnow(),
                           dispatch_status="pending", pending_reason="queued_no_workspace")
            for number in range(1, 66)
        ])
    assert refusal(await read_client.get(workspace_readiness(11), headers=director)) == (
        409, "workspace_readiness_limit",
    )


@pytest.mark.asyncio
async def test_workspace_readiness_director_route_times_out_and_reaps_probe(read_client, user_store, monkeypatch, tmp_path):
    await add_team(user_store, 1, "Directed team", scope=(11, "fixture", "directed"))
    director_id, _, director = await issue_session(user_store, "workspace-timeout-director")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=1, user_id=director_id))
        db.add(GithubWorkspace(scope_id=11, path=str(tmp_path.resolve()), enabled=True, dispatchable=True))

    actions = []
    deadlines = []
    route_delay = 3600
    timeout = asyncio.timeout

    def keep_route_deadline(delay):
        deadline = timeout(delay)
        if delay == route_delay:
            deadlines.append(deadline)
        return deadline

    async def communicate():
        actions.append("observe")
        # The route's deadline ends only now, after the probe has started, however slow the work before it was.
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.Future()

    async def wait():
        actions.append("wait")

    async def create_process(*args, **kwargs):
        return SimpleNamespace(communicate=communicate, kill=lambda: actions.append("kill"), wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(asyncio, "timeout", keep_route_deadline)
    monkeypatch.setattr(agent_teams, "_DIRECTOR_WORKSPACE_READ_TIMEOUT_SECONDS", route_delay)
    result = await asyncio.wait_for(read_client.get(workspace_readiness(11), headers=director), timeout=30)
    assert refusal(result) == (503, "workspace_readiness_timeout")
    assert actions == ["observe", "kill", "wait"]


@pytest.mark.asyncio
async def test_supervisor_status_requires_a_director_of_the_team_or_admin(read_client, user_store):
    await add_team(user_store, 1, "Directed team")
    await add_team(user_store, 2, "Other team")
    director_id, _, director = await issue_session(user_store, "supervisor-status-director")
    _, _, admin = await issue_session(user_store, "supervisor-status-admin", role="admin")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=1, user_id=director_id))

    def status(team):
        return f"{API}/agent-teams/presets/{team}/supervisor"

    assert (await read_client.get(status(1), headers=director)).status_code == 200
    denied = await read_client.get(status(2), headers=director)
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "not_team_director"
    assert (await read_client.get(status(2), headers=admin)).status_code == 200
    assert (await read_client.get(status(2), headers=OPERATOR)).status_code == 200
    assert (await read_client.get(status(1))).status_code == 401


@pytest.mark.asyncio
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Supervisor status must check the target team.")
async def test_supervisor_status_team_guard_removal(read_client, user_store, monkeypatch):
    await add_team(user_store, 1, "Inert team")
    _, _, member = await issue_session(user_store, "supervisor-status-member")
    monkeypatch.setattr(read_authority, "is_active_team_director", _allow_inert_supervisor_read)
    response = await read_client.get(f"{API}/agent-teams/presets/1/supervisor", headers=member)
    if response.status_code != 200:
        pytest.fail("The inert Supervisor status fixture was not read.")
    assert response.status_code == 403


async def _allow_inert_supervisor_read(_db, _team_id, _user_id):
    return True
