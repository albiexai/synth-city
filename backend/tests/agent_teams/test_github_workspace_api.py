"""HTTP contract tests for GitHub workspace operations."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, update

from app.api.v1.deps import mail_session
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.database import (
    AgentPaneBinding,
    FactoryAuditEvent,
    GithubApprovalRequest,
    GithubAcceptedSourceImport,
    GithubAttemptScopeRevision,
    AgentTeamPreset,
    AgentTeamSlot,
    GithubWorkItem,
    GithubWorkspace,
    MailAgentSession,
    MailMessage,
    MailTeamMember,
    TeamGithubScope,
)
from app.services.github_app_auth_service import (
    GithubAppMintError,
    GithubAppMintRejected,
    GithubAppNotInstalled,
    GithubAppUnconfigured,
    github_app_auth_service,
)
from app.services.github_approval_service import (
    GithubApprovalError,
    github_approval_service,
)
from app.services import github_head_acceptance_service
from app.services.github_client import (
    GithubCommitSnapshot,
    GithubClientResponseError,
    GithubTreeEntry,
    github_client,
)
from app.services.github_verification_service import github_verification_service
from app.services.github_workspace_service import (
    GithubWorkspaceCredentialRevokeError,
    GithubWorkspaceConfigError,
    GithubWorkspaceError,
    GithubWorkspaceResetError,
    github_workspace_service,
)
from app.utils.peer_process import PeerPane, PeerPaneResolution
from tests.agent_teams.test_github_workspace_service import _row_overrides, _workspace_database


OPERATOR_TOKEN = "test-operator-token-for-workspace-api"


@pytest.fixture(autouse=True)
def operator_token(monkeypatch):
    """Every guarded call in this file authenticates as the operator."""
    monkeypatch.setattr(settings, "operator_token", OPERATOR_TOKEN)


OPERATOR_HEADERS = {"X-Synth-City-Operator-Token": OPERATOR_TOKEN}


@asynccontextmanager
async def _workspace_client(db):
    async def _override():
        yield db

    previous = app.dependency_overrides.copy()
    try:
        app.dependency_overrides[get_db] = _override
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


@pytest_asyncio.fixture
async def client(db):
    async with _workspace_client(db) as http:
        yield http


@asynccontextmanager
async def _workspace_case(tmp_path_factory):
    path = tmp_path_factory.mktemp("workspace-api")
    with _row_overrides() as monkeypatch:
        async with _workspace_database() as db, _workspace_client(db) as client:
            yield client, db, path, monkeypatch


async def _scope(db, repo_path: Path):
    repo_path.mkdir(exist_ok=True)
    (repo_path / "tracked").write_text("x")
    preset = AgentTeamPreset(name=f"Workspace {repo_path.name}", description="", created_by="test")
    db.add(preset)
    await db.flush()
    scope = TeamGithubScope(
        preset_id=preset.id,
        repo_owner="owner",
        repo_name=repo_path.name,
        repo_path=str(repo_path),
    )
    db.add(scope)
    await db.commit()
    return preset, scope


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_workspace_readiness_is_operator_only_and_scope_local(client, db, tmp_path):
    preset, scope = await _scope(db, tmp_path / "repo")
    _, other_scope = await _scope(db, tmp_path / "other")
    items = [
        GithubWorkItem(
            scope_id=scope_id,
            issue_number=number,
            issue_title=f"Issue {number}",
            issue_url="https://example.test/issues",
            github_updated_at=datetime.utcnow(),
            dispatch_status=status,
            pending_reason=pending_reason,
            workspace_wait_reason=detail,
            milestone_replaced_at=datetime.utcnow() if number == 7 else None,
        )
        for scope_id, number, status, pending_reason, detail in (
            (scope.id, 1, "pending", "queued_no_workspace", "workspace_missing"),
            (scope.id, 2, "pending", "queued_no_workspace", None),
            (scope.id, 3, "pending", "queued_slot_busy", "workspace_missing"),
            (scope.id, 4, "dispatched", None, "workspace_missing"),
            (scope.id, 5, "pending", "queued_no_workspace", "private diagnostic"),
            (other_scope.id, 6, "pending", "queued_no_workspace", "workspace_missing"),
            (scope.id, 7, "pending", "queued_no_workspace", "workspace_missing"),
        )
    ]
    db.add_all(items)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id, path=str(tmp_path / "leased"), leased_item_id=items[3].id,
        leased_at=datetime.utcnow(), lease_token="private diagnostic",
    )
    cross_scope = GithubWorkspace(
        scope_id=scope.id, path=str(tmp_path / "foreign-lease"), leased_item_id=items[5].id,
    )
    other_workspace = GithubWorkspace(scope_id=other_scope.id, path=str(tmp_path / "other-workspace"))
    db.add_all([workspace, cross_scope, other_workspace])
    await db.commit()

    root = "/api/v1/agent-teams"
    route = f"{root}/github-scopes/{scope.id}/workspaces/readiness"
    assert (await client.get(route)).status_code == 401
    assert (await client.get(
        f"{root}/github-scopes/{other_scope.id + 1}/workspaces/readiness", headers=OPERATOR_HEADERS,
    )).status_code == 404

    def refuse_write(_conn, _cursor, sql, _parameters, _context, _many):
        assert sql.lstrip().upper().startswith("SELECT")

    event.listen(db.bind.sync_engine, "before_cursor_execute", refuse_write)
    try:
        result = await client.get(route, headers=OPERATOR_HEADERS)
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", refuse_write)
    assert result.status_code == 200
    assert "private diagnostic" not in result.text
    assert result.json() == {
        "scope_id": scope.id,
        "workspaces": [
            {
                "workspace_id": row.id, "path": row.path, "kind": "worktree",
                "state": "leased", "reason": None, "leased_issue_number": issue_number,
            }
            for row, issue_number in [(workspace, 4), (cross_scope, None)]
        ],
        "waiting_items": [
            {"work_item_id": items[index].id, "issue_number": items[index].issue_number, "reason": reason}
            for index, reason in [(0, "workspace_missing"), (1, "no_free_workspace"), (4, "no_free_workspace")]
        ],
    }

    listing = await client.get(f"{root}/presets/{preset.id}/github-work-items")
    assert listing.status_code == 200
    assert {row["issue_number"]: row["workspace_wait_reason"] for row in listing.json()["items"]} == {
        1: "workspace_missing", 2: "no_free_workspace", 3: None, 4: None,
        5: "no_free_workspace", 7: "workspace_missing",
    }


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_policy_is_operator_only_and_updates_all_fields(
    client, db, tmp_path
):
    _, scope = await _scope(db, tmp_path / "policy-repo")
    payload = {
        "continuation_enabled": True,
        "max_continuation_revisions": 4,
        "max_continuation_failed_heads": 6,
        "max_failed_heads_per_revision": 2,
        "max_scope_paths": 24,
        "max_scope_commands": 12,
    }

    refused = await client.patch(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/continuation-policy",
        json=payload,
    )
    updated = await client.patch(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/continuation-policy",
        headers=OPERATOR_HEADERS,
        json=payload,
    )

    assert refused.status_code == 401
    assert refused.json()["detail"] == "operator_token_required"
    assert updated.status_code == 200
    assert {
        key: updated.json()[key]
        for key in payload
    } == payload
    await db.refresh(scope)
    assert scope.continuation_enabled is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_generic_scope_patch_cannot_enable_continuation(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "generic-policy-repo")

    response = await client.patch(
        f"/api/v1/agent-teams/github-scopes/{scope.id}",
        headers=OPERATOR_HEADERS,
        json={"continuation_enabled": True},
    )

    assert response.status_code == 200
    assert response.json()["continuation_enabled"] is False
    await db.refresh(scope)
    assert scope.continuation_enabled is False


@pytest.mark.asyncio
async def test_scope_settings_read_definitions_and_audit_history(client, db, tmp_path):
    from app.services import factory_audit_service as audit

    _, scope = await _scope(db, tmp_path / "settings-repo")
    _, other = await _scope(db, tmp_path / "other-settings-repo")
    scope_id, other_scope_id = scope.id, other.id
    path = f"/api/v1/agent-teams/github-scopes/{scope_id}"
    other_path = f"/api/v1/agent-teams/github-scopes/{other_scope_id}"
    assert (await client.get(f"{path}/settings")).status_code == 401
    response = await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)
    assert response.status_code == 200
    definitions = response.json()["definitions"]
    assert set(response.json()["required"]) == {"repo_owner", "repo_name", "repo_path"}
    effort = definitions["max_item_effort_minutes"]
    assert (effort["type"], effort["minimum"], effort["maximum"], effort["default"]) == ("integer", 15, 1440, 120)
    assert definitions["merge_policy"]["enum"] == ["human", "auto"]
    assert definitions["builds_out_of_tree"]["default"] is False
    assert definitions["initial_paths_required"]["type"] == "boolean"
    assert definitions["initial_paths_required"]["default"] is False
    assert response.json()["history"] == []

    invalid = await client.patch(path, headers=OPERATOR_HEADERS, json={"max_item_effort_minutes": 14})
    assert invalid.status_code == 422
    update_response = await client.patch(path, headers=OPERATOR_HEADERS, json={
        "max_item_effort_minutes": 45, "review_hold_label": "needs-review", "reason": "Use the project review gate",
        "initial_paths_required": True,
    })
    assert update_response.status_code == 200
    assert update_response.json()["initial_paths_required"] is True
    clear_response = await client.patch(path, headers=OPERATOR_HEADERS, json={"review_hold_label": None})
    assert clear_response.status_code == 200
    assert (await client.patch(path, headers=OPERATOR_HEADERS, json={"review_hold_label": None})).status_code == 200

    page = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS, params={"limit": 1})).json()
    latest, = page["history"]
    assert latest["changes"] == {"review_hold_label": {"before": "needs-review", "after": None}}
    assert latest["reason"] == "scope configuration update"
    assert latest["actor_kind"] == "operator"
    assert latest["via"] == "api"
    assert latest["occurred_at"]
    assert page["next_before_id"] == latest["event_id"]

    older = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS, params={
        "limit": 1, "before_id": page["next_before_id"],
    })).json()
    first, = older["history"]
    assert first["changes"] == {
        "review_hold_label": {"before": None, "after": "needs-review"},
        "max_item_effort_minutes": {"before": 120, "after": 45},
        "initial_paths_required": {"before": False, "after": True},
    }
    assert first["reason"] == "Use the project review gate"
    assert older["next_before_id"] is None
    event = await db.get(FactoryAuditEvent, first["event_id"])
    assert (event.scope_id, event.source) == (scope_id, "agent_teams.update_github_scope")
    assert event.before_values["max_item_effort_minutes"] == 120
    assert event.after_values["max_item_effort_minutes"] == 45

    other_update = await client.patch(
        other_path, headers=OPERATOR_HEADERS, json={"max_item_effort_minutes": 60},
    )
    assert other_update.status_code == 200

    before = {"max_item_effort_minutes": 45}
    after = {"max_item_effort_minutes": 90}
    for source, outcome in (
        ("agent_teams.update_github_scope_continuation_policy", "applied"),
        ("agent_teams.update_github_scope", "rejected"),
    ):
        ignored = await audit.record_event(
            db,
            event_kind="policy_change",
            source=source,
            occurred_at=datetime.now(timezone.utc),
            actor=audit.derive_actor(actor_kind="operator"),
            scope_id=scope_id,
            before_values=before,
            after_values=after,
            action_outcome=outcome,
        )
        assert (ignored.before_values, ignored.after_values) == (before, after)
    await db.commit()

    scope_history = await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)
    assert scope_history.status_code == 200
    assert [entry["event_id"] for entry in scope_history.json()["history"]] == [
        latest["event_id"], first["event_id"],
    ]
    other_history = await client.get(f"{other_path}/settings", headers=OPERATOR_HEADERS)
    assert other_history.status_code == 200
    other_entry, = other_history.json()["history"]
    assert other_entry["changes"] == {
        "max_item_effort_minutes": {"before": 120, "after": 60},
    }


@pytest.mark.asyncio
async def test_plan_estimate_setting_validates_the_ceiling_and_records_history(client, db, tmp_path):
    preset, scope = await _scope(db, tmp_path / "plan-settings-repo")
    path = f"/api/v1/agent-teams/github-scopes/{scope.id}"
    definitions = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()["definitions"]
    plan = definitions["max_plan_estimate_minutes"]
    assert (plan["type"], plan["minimum"], plan["maximum"], plan["default"]) == ("integer", 15, 120, 60)
    for invalid in (14, 121):
        response = await client.patch(path, headers=OPERATOR_HEADERS, json={"max_plan_estimate_minutes": invalid})
        assert response.status_code == 422

    update = {"max_item_effort_minutes": 80, "max_plan_estimate_minutes": 75}
    response = await client.patch(path, headers=OPERATOR_HEADERS, json=update)
    assert response.status_code == 200
    assert {name: response.json()[name] for name in update} == update
    refused = await client.patch(path, headers=OPERATOR_HEADERS, json={"max_item_effort_minutes": 74})
    assert (refused.status_code, refused.json()["detail"]) == (422, "plan_estimate_limit_exceeds_effort_ceiling")
    await db.refresh(scope)
    assert (scope.max_item_effort_minutes, scope.max_plan_estimate_minutes) == (80, 75)

    response = await client.patch(path, headers=OPERATOR_HEADERS, json={
        "max_item_effort_minutes": 45, "max_plan_estimate_minutes": None,
    })
    assert response.status_code == 200
    assert response.json()["max_plan_estimate_minutes"] == 45
    readback = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()
    plan = readback["definitions"]["max_plan_estimate_minutes"]
    assert (plan["maximum"], plan["default"]) == (45, 45)
    assert [row["changes"]["max_plan_estimate_minutes"] for row in readback["history"]] == [
        {"before": 75, "after": None}, {"before": None, "after": 75},
    ]

    create_url = f"/api/v1/agent-teams/presets/{preset.id}/github-scopes"
    payload = {"repo_owner": "owner", "repo_name": "plan-create", "repo_path": scope.repo_path,
               "max_item_effort_minutes": 45}
    refused = await client.post(create_url, headers=OPERATOR_HEADERS, json=payload | {"max_plan_estimate_minutes": 46})
    assert (refused.status_code, refused.json()["detail"]) == (422, "plan_estimate_limit_exceeds_effort_ceiling")
    created = await client.post(create_url, headers=OPERATOR_HEADERS, json=payload)
    assert created.status_code == 200
    assert created.json()["max_plan_estimate_minutes"] == 45


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_settings_history_records_private_fields_without_values(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "private-settings-repo")
    path = f"/api/v1/agent-teams/github-scopes/{scope.id}"
    payload = {"build_command_hint": "private-local-operation {parallelism}"}
    for _ in range(2):
        assert (await client.patch(path, headers=OPERATOR_HEADERS, json=payload)).status_code == 200

    response = await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)
    assert response.status_code == 200
    entry, = response.json()["history"]
    assert entry["changes"] == {}
    assert entry["redacted_fields"] == ["build_command_hint"]
    assert "private-local-operation" not in response.text

    event = await db.get(FactoryAuditEvent, entry["event_id"])
    assert event.context_snapshot["scope_changed_fields"] == ["build_command_hint"]
    assert "build_command_hint" not in event.before_values
    assert "build_command_hint" not in event.after_values


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_patch_rolls_back_settings_and_history_on_audit_error(client, db, tmp_path, monkeypatch):
    from app.services import factory_audit_service as audit

    _, scope = await _scope(db, tmp_path / "audit-settings-repo")
    scope_id = scope.id
    original = audit.record_event

    async def fail_after_insert(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("synthetic settings audit failure")

    monkeypatch.setattr(audit, "record_event", fail_after_insert)
    with pytest.raises(RuntimeError, match="synthetic settings audit failure"):
        await client.patch(f"/api/v1/agent-teams/github-scopes/{scope_id}", headers=OPERATOR_HEADERS,
                           json={"max_item_effort_minutes": 45, "reason": "Change budget",
                                 "merge_check_wait_minutes": 12, "effort_extension_cap_minutes": 7,
                                 "effort_extension_cap_percent": 10, "max_scope_amendments": 2})
    await db.refresh(scope)
    assert scope.max_item_effort_minutes == 120
    assert (scope.merge_check_wait_minutes, scope.effort_extension_cap_minutes,
            scope.effort_extension_cap_percent) == (60, 30, 25)
    assert scope.max_scope_amendments == 3
    assert await db.scalar(select(FactoryAuditEvent.id).where(FactoryAuditEvent.scope_id == scope_id)) is None


@pytest.mark.asyncio
async def test_scope_timing_settings_validate_and_record_history(tmp_path_factory):
    for field, default, minimum, maximum, custom in (
        ('merge_check_wait_minutes', 60, 1, 1440, 12),
        ('effort_extension_cap_minutes', 30, 0, 1440, 7),
        ('effort_extension_cap_percent', 25, 0, 100, 10),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, _):
            await _assert_scope_timing_settings_validate_and_record_history(
                client, db, tmp_path, field, default, minimum, maximum, custom,
            )


async def _assert_scope_timing_settings_validate_and_record_history(
    client, db, tmp_path, field, default, minimum, maximum, custom,
):
    preset, scope = await _scope(db, tmp_path / "timing-settings")
    path = f"/api/v1/agent-teams/github-scopes/{scope.id}"
    create_url = f"/api/v1/agent-teams/presets/{preset.id}/github-scopes"
    payload = {"repo_owner": "owner", "repo_name": "new-timing", "repo_path": scope.repo_path, "enabled": False}
    initial = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()
    definition = initial["definitions"][field]
    assert (definition["type"], definition["default"], definition["minimum"], definition["maximum"]) == (
        "integer", default, minimum, maximum,
    )
    assert getattr(scope, field) == default
    for invalid in (minimum - 1, maximum + 1, True):
        assert (await client.post(create_url, headers=OPERATOR_HEADERS, json={**payload, field: invalid})).status_code == 422
        assert (await client.patch(path, headers=OPERATOR_HEADERS, json={field: invalid})).status_code == 422
    assert (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()["history"] == []

    created = await client.post(create_url, headers=OPERATOR_HEADERS, json={**payload, field: custom})
    assert created.status_code == 200 and created.json()[field] == custom
    changed = await client.patch(path, headers=OPERATOR_HEADERS, json={field: custom, "reason": "Tune scope limits"})
    assert changed.status_code == 200 and changed.json()[field] == custom
    record, = (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()["history"]
    assert record["changes"] == {field: {"before": default, "after": custom}}
    assert (record["actor_kind"], record["via"], record["reason"]) == ("operator", "api", "Tune scope limits")
    assert record["occurred_at"]
    await db.refresh(scope)
    assert getattr(scope, field) == custom


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_safety_bound_only_requires_confirmation_for_increase(tmp_path_factory):
    for field, default, maximum in (
        ('max_scope_amendments', 3, 32),
        ('max_scope_amendment_requests', 8, 128),
        ('max_amendment_added_paths', 16, 256),
        ('max_companion_paths', 32, 128),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, _):
            await _assert_scope_safety_bound_only_requires_confirmation_for_increase(
                client, db, tmp_path, field, default, maximum,
            )


async def _assert_scope_safety_bound_only_requires_confirmation_for_increase(client, db, tmp_path, field, default, maximum):
    _, scope = await _scope(db, tmp_path / "safety-bounds")
    path = f"/api/v1/agent-teams/github-scopes/{scope.id}"
    settings_path = f"{path}/settings"
    settings = (await client.get(settings_path, headers=OPERATOR_HEADERS)).json()
    definition = settings["definitions"][field]
    assert (definition["type"], definition["minimum"], definition["maximum"], definition["default"]) == (
        "integer", 0, maximum, default,
    )
    for invalid in (-1, maximum + 1, True, "2"):
        assert (await client.patch(path, headers=OPERATOR_HEADERS, json={field: invalid})).status_code == 422
    for confirm in ({}, {"confirm": "Safety_Bounds"}):
        refused = await client.patch(path, headers=OPERATOR_HEADERS, json={field: default + 1, **confirm})
        assert refused.status_code == 400
        assert refused.json()["detail"] == {
            "code": "director_confirmation_required", "confirm": "safety_bounds",
            "increases": {field: {"before": default, "after": default + 1}},
        }
    assert (await client.get(settings_path, headers=OPERATOR_HEADERS)).json()["history"] == []

    tight = await client.patch(path, headers=OPERATOR_HEADERS, json={field: 0})
    assert tight.status_code == 200 and tight.json()[field] == 0
    loose = await client.patch(path, headers=OPERATOR_HEADERS, json={field: default, "confirm": "safety_bounds"})
    assert loose.status_code == 200 and loose.json()[field] == default
    history = (await client.get(settings_path, headers=OPERATOR_HEADERS)).json()["history"]
    assert [event["changes"] for event in history] == [
        {field: {"before": 0, "after": default}}, {field: {"before": default, "after": 0}},
    ]
    assert all(event["via"] == "api" and event["actor_kind"] == "operator" for event in history)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_safety_bound_refuses_mail_even_with_operator_token(client, db, tmp_path, monkeypatch):
    from app.utils import peer_process
    from tests.agent_mail.test_api import _dispatch_approval_fixture

    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_args: True)
    _, _, tokens = await _dispatch_approval_fixture(db)
    _, scope = await _scope(db, tmp_path / "director-only")
    path = f"/api/v1/agent-teams/github-scopes/{scope.id}"
    refused = await client.patch(path, headers={**OPERATOR_HEADERS, "X-Synth-City-Session-Token": tokens[1]},
                                 json={"max_scope_amendments": 2})
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "director_action_not_via_mail"
    await db.refresh(scope)
    assert scope.max_scope_amendments == 3
    assert (await client.get(f"{path}/settings", headers=OPERATOR_HEADERS)).json()["history"] == []


class ApiGitRunner:
    def __init__(self, repo_path: Path):
        self.repo_path = repo_path
        self.calls: list[list[str]] = []
        self.status_output = ""
        self.rev_count = "0"
        self.worktree_add_error: str | None = None

    async def __call__(self, args: list[str]):
        self.calls.append(args)
        path = Path(args[1])
        command = args[2]
        common = self.repo_path / ".git"
        if command == "rev-parse":
            linked = path != self.repo_path
            git_dir = common / "worktrees" / path.name if linked else common
            return 0, f"{git_dir}\n{common}\n{path}\n"
        if command == "status":
            return 0, self.status_output
        if command == "rev-list":
            return 0, f"{self.rev_count}\n"
        if command == "worktree" and self.worktree_add_error:
            return 128, self.worktree_add_error
        return 0, ""


@pytest.fixture
def no_live_sessions(monkeypatch):
    monkeypatch.setattr(
        "app.services.github_workspace_service.discover_agent_sessions", lambda: []
    )


async def _leased_workspace(db, scope, path: Path, *, token="lease-current"):
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=1,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="merged",
    )
    db.add(item)
    await db.flush()
    leased_at = datetime.utcnow() - timedelta(seconds=90)
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(path),
        leased_item_id=item.id,
        leased_at=leased_at,
        lease_token=token,
    )
    db.add(workspace)
    await db.commit()
    return item, workspace, leased_at


async def _slot(db, preset, position, *, enabled=True):
    slot = AgentTeamSlot(
        preset_id=preset.id,
        position=position,
        display_name=f"Slot {position}",
        provider="codex-cli",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        launch_mode="plain",
        launch_options={},
        enabled=enabled,
    )
    db.add(slot)
    await db.flush()
    return slot


async def _continuation_proposal_context(db, tmp_path):
    preset, scope = await _scope(db, tmp_path / "continuation-proposal-repo")
    scope.continuation_enabled = True
    scope.github_auth_mode = "ambient"
    leader_slot = await _slot(db, preset, 0)
    owner_slot = await _slot(db, preset, 1)
    leader_slot.role = "Leader"
    preset.leader_slot_id = leader_slot.id
    leader = MailTeamMember(
        identity_key=f"leader:{leader_slot.id}",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Leader",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=leader_slot.id,
    )
    owner = MailTeamMember(
        identity_key=f"owner:{owner_slot.id}",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Owner",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=owner_slot.id,
    )
    db.add_all([leader, owner])
    await db.flush()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=73,
        issue_title="Continue safely",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        issue_type="code",
        dispatch_status="escalated",
        escalation_reason="retry_count_exhausted",
        owner_slot_id=owner_slot.id,
        dispatch_nonce="continuation-nonce",
        approval_round_count=2,
        pr_number=42,
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "continuation-proposal-worktree"),
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-secret",
    )
    db.add(workspace)
    await db.commit()
    return scope, item, workspace, owner_slot, owner


def _continuation_proposal_kwargs(item, owner_slot, owner):
    return {
        "authenticated_owner_member_id": owner.id,
        "authenticated_owner_slot_id": owner_slot.id,
        "dispatch_nonce": item.dispatch_nonce,
        "phase": "implementation",
        "execution_target": "workspace",
        "summary": " Apply one bounded correction ",
        "allowed_paths": ["src/z.py", "src/a.py", "src/z.py"],
        "allowed_actions": [
            "push_pr_head",
            "request_verification",
            "edit_production",
            "edit_production",
        ],
        "allowed_commands": ["pytest -q", "git diff --check", "pytest -q"],
        "prohibited_actions": ["Do not edit CI", "Do not edit CI"],
        "max_failed_heads": 2,
        "tool_fallbacks": {},
        "lease_token": "lease-secret",
    }


def _stub_continuation_github(monkeypatch):
    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "a" * 40}}

    async def get_commit_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="a" * 40, tree_sha="b" * 40)

    async def get_recursive_tree(*_args, **_kwargs):
        return [
            GithubTreeEntry(
                path="src/a.py",
                mode="100644",
                object_type="blob",
                sha="c" * 40,
            )
        ]

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)
    monkeypatch.setattr(github_client, "get_recursive_tree", get_recursive_tree)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_proposal_persists_canonical_server_authority(
    db, tmp_path, monkeypatch
):
    scope, item, workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)

    revision, approval, created = await github_approval_service.create_continuation_request(
        db,
        item,
        scope,
        **_continuation_proposal_kwargs(item, owner_slot, owner),
    )
    replay_revision, replay_approval, replay_created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **_continuation_proposal_kwargs(item, owner_slot, owner),
        )
    )

    assert created is True
    assert replay_created is False
    assert replay_revision.id == revision.id
    assert replay_approval.id == approval.id
    assert revision.revision == 1
    assert revision.allowed_paths == ["src/a.py", "src/z.py"]
    assert revision.allowed_actions == [
        "edit_production",
        "push_pr_head",
        "request_verification",
    ]
    assert revision.allowed_commands == ["git diff --check", "pytest -q"]
    assert revision.summary == "Apply one bounded correction"
    assert revision.baseline_head_sha == "a" * 40
    assert revision.baseline_tree_sha == "b" * 40
    assert revision.expires_at is not None
    assert revision.expires_at > datetime.utcnow()
    assert revision.expires_at <= datetime.utcnow() + timedelta(
        seconds=settings.github_continuation_proposal_expiry_seconds
    )
    assert revision.expected_workspace_id == workspace.id
    assert revision.expected_lease_token_hash != workspace.lease_token
    assert github_approval_service.lease_token_matches(
        "lease-secret", revision.expected_lease_token_hash
    )
    assert approval.request_kind == "continuation"
    assert approval.scope_revision_id == revision.id
    assert revision.approval_request_id == approval.id
    assert (
        await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision))
    ) == 1
    assert (
        await db.scalar(select(func.count()).select_from(GithubApprovalRequest))
    ) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_implementation_proposal_requires_completion_actions_before_authority(tmp_path_factory):
    for allowed_actions in (
        ['edit_production', 'request_verification'],
        ['edit_production', 'push_pr_head'],
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with _row_overrides() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_implementation_proposal_requires_completion_actions_before_authority(
                    db, tmp_path, monkeypatch, allowed_actions,
                )


async def _assert_implementation_proposal_requires_completion_actions_before_authority(
    db,
    tmp_path,
    monkeypatch,
    allowed_actions,
):
    scope, item, _workspace, owner_slot, owner = (
        await _continuation_proposal_context(db, tmp_path)
    )
    _stub_continuation_github(monkeypatch)
    payload = _continuation_proposal_kwargs(item, owner_slot, owner)
    payload["allowed_actions"] = allowed_actions

    with pytest.raises(
        GithubApprovalError,
        match="implementation_completion_actions_required",
    ) as exc_info:
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **payload,
        )

    assert exc_info.value.status_code == 400
    assert (
        await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision))
    ) == 0
    assert (
        await db.scalar(select(func.count()).select_from(GithubApprovalRequest))
    ) == 0
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_expired_approved_revision_allows_identical_fresh_proposal(
    db,
    tmp_path,
    monkeypatch,
):
    scope, item, _workspace, owner_slot, owner = (
        await _continuation_proposal_context(db, tmp_path)
    )
    _stub_continuation_github(monkeypatch)
    proposal = _continuation_proposal_kwargs(item, owner_slot, owner)
    first_revision, first_approval, created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **proposal,
        )
    )
    first_approval.status = "approved"
    first_approval.reason = "Approved but never acknowledged"
    first_approval.decided_at = datetime.utcnow()
    first_revision.status = "expired"
    first_revision.expires_at = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()

    second_revision, second_approval, second_created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **proposal,
        )
    )

    assert created is True
    assert second_created is True
    assert second_revision.id != first_revision.id
    assert second_revision.revision == 2
    assert second_approval.id != first_approval.id
    assert second_approval.status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_proposal_rejects_unbounded_or_stale_authority(tmp_path_factory):
    for override, detail in (
        ({'allowed_paths': ['src/**']}, 'allowed_paths_invalid'),
        ({'allowed_actions': ['run_anything']}, 'allowed_actions_invalid'),
        ({'lease_token': 'wrong'}, 'lease_token_mismatch'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with _row_overrides() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_continuation_proposal_rejects_unbounded_or_stale_authority(
                    db, tmp_path, monkeypatch, override, detail,
                )


async def _assert_continuation_proposal_rejects_unbounded_or_stale_authority(
    db, tmp_path, monkeypatch, override, detail
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    payload = _continuation_proposal_kwargs(item, owner_slot, owner)
    payload.update(override)

    with pytest.raises(GithubApprovalError, match=detail) as exc_info:
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **payload,
        )

    assert exc_info.value.detail == detail
    assert (
        await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision))
    ) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_proposal_persists_closed_hosted_policy(
    db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    payload = _continuation_proposal_kwargs(item, owner_slot, owner)
    payload.update(
        phase="diagnostic",
        execution_target="hosted_ci",
        summary="Collect a gdb backtrace from hosted playback CI",
        allowed_paths=[".github/workflows/playback.yml", "tests/playback_smoke.py.in"],
        allowed_actions=[
            "collect_hosted_logs",
            "edit_ci_workflow",
            "install_hosted_ci_tool",
            "push_pr_head",
            "revert_diagnostic_changes",
        ],
        allowed_commands=["git diff --check"],
        tool_fallbacks={
            "gdb": {
                "target": "hosted_ci",
                "if_missing": "install_temporarily",
                "package": "gdb",
                "revert_required": True,
            }
        },
    )

    revision, approval, created = await github_approval_service.create_continuation_request(
        db,
        item,
        scope,
        **payload,
    )

    assert created is True
    assert revision.phase == "diagnostic"
    assert revision.execution_target == "hosted_ci"
    assert revision.summary == "Collect a gdb backtrace from hosted playback CI"
    assert revision.tool_fallbacks == payload["tool_fallbacks"]
    assert approval.scope_revision_id == revision.id
    assert item.dispatch_status == "escalated"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_proposal_rejects_unsafe_policy(tmp_path_factory):
    for override, detail in (
        ({'allowed_actions': ['collect_hosted_logs']}, 'diagnostic_revert_required'),
        ({'allowed_commands': ['cmake -S . -B build']}, 'hosted_diagnostic_local_build_forbidden'),
        ({'tool_fallbacks': {}}, 'hosted_tool_fallback_required'),
        ({'tool_fallbacks': {'gdb': {'target': 'hosted_ci', 'if_missing': 'install_temporarily', 'package': 'gdb', 'revert_required': False}}}, 'tool_fallbacks_invalid'),
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with _row_overrides() as monkeypatch:
            async with _workspace_database() as db:
                await _assert_diagnostic_proposal_rejects_unsafe_policy(
                    db, tmp_path, monkeypatch, override, detail,
                )


async def _assert_diagnostic_proposal_rejects_unsafe_policy(
    db, tmp_path, monkeypatch, override, detail
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    payload = _continuation_proposal_kwargs(item, owner_slot, owner)
    payload.update(
        phase="diagnostic",
        execution_target="hosted_ci",
        allowed_actions=[
            "collect_hosted_logs",
            "install_hosted_ci_tool",
            "revert_diagnostic_changes",
        ],
        tool_fallbacks={
            "gdb": {
                "target": "hosted_ci",
                "if_missing": "install_temporarily",
                "package": "gdb",
                "revert_required": True,
            }
        },
    )
    payload.update(override)

    with pytest.raises(GithubApprovalError, match=detail) as exc_info:
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **payload,
        )

    assert exc_info.value.detail == detail
    assert (
        await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision))
    ) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_proposal_requires_scope_rollout_gate(
    db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    scope.continuation_enabled = False
    await db.commit()
    _stub_continuation_github(monkeypatch)
    payload = _continuation_proposal_kwargs(item, owner_slot, owner)
    payload.update(
        phase="diagnostic",
        allowed_actions=["revert_diagnostic_changes"],
    )

    with pytest.raises(GithubApprovalError, match="continuation_disabled"):
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **payload,
        )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_proposal_guard_rejects_database_current_non_escalated_item(
    db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)

    async def transition_during_snapshot(*_args, **_kwargs):
        await db.execute(
            update(GithubWorkItem)
            .where(GithubWorkItem.id == item.id)
            .values(dispatch_status="ready_for_review")
            .execution_options(synchronize_session=False)
        )
        return []

    monkeypatch.setattr(github_client, "get_recursive_tree", transition_during_snapshot)

    with pytest.raises(GithubApprovalError, match="stale_continuation_context"):
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **_continuation_proposal_kwargs(item, owner_slot, owner),
        )

    assert (
        await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision))
    ) == 0
    assert (
        await db.scalar(select(func.count()).select_from(GithubApprovalRequest))
    ) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_lists_and_cancels_continuation_without_secret_projection(
    client, db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    revision, approval, _created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **_continuation_proposal_kwargs(item, owner_slot, owner),
        )
    )
    root = MailMessage(
        kind="context_request",
        sender_member_id=approval.owner_member_id,
        recipient_member_id=approval.leader_member_id,
        subject="Continuation",
        body_markdown=revision.summary,
        payload=github_approval_service.continuation_request_payload(
            approval,
            revision,
        ),
        request_status="pending",
        delivery_key=f"github-approval:{approval.id}:request",
    )
    db.add(root)
    await db.flush()
    approval.request_message_id = root.id
    await db.commit()

    unauthenticated = await client.get(
        f"/api/v1/agent-teams/github-work-items/{item.id}/scope-revisions"
    )
    listed = await client.get(
        f"/api/v1/agent-teams/github-work-items/{item.id}/scope-revisions",
        headers=OPERATOR_HEADERS,
    )
    cancelled = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/continuation-requests/"
        f"{approval.id}/cancel",
        headers=OPERATOR_HEADERS,
    )

    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["detail"] == "operator_token_required"
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["allowed_commands"] == revision.allowed_commands
    assert listed.json()[0]["approval_request"]["id"] == approval.id
    assert listed.json()[0]["approval_request"]["leader_member_id"] == approval.leader_member_id
    assert "expected_lease_token_hash" not in listed.text
    assert "lease-secret" not in listed.text
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "superseded"
    await db.refresh(revision)
    await db.refresh(root)
    assert revision.status == "superseded"
    assert root.request_status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_work_item_feed_bulk_projects_normalized_continuation_authority(
    client, db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    revision, approval, _created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **_continuation_proposal_kwargs(item, owner_slot, owner),
        )
    )
    second_item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=74,
        issue_title="No continuation authority",
        issue_url="u2",
        github_updated_at=datetime.utcnow(),
    )
    db.add(second_item)
    await db.commit()
    statements = []

    def count_statement(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(db.bind.sync_engine, "before_cursor_execute", count_statement)
    try:
        response = await client.get(
            f"/api/v1/agent-teams/presets/{scope.preset_id}/github-work-items"
        )
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", count_statement)

    assert response.status_code == 200
    assert len(statements) <= 4
    body = response.json()
    assert len(body["items"]) == 2
    projected = next(row for row in body["items"] if row["id"] == item.id)
    assert projected["active_scope_revision"] == 0
    assert projected["active_scope_summary"] is None
    assert projected["active_scope_status"] is None
    assert projected["pending_approval_request_id"] == approval.id
    assert projected["pending_approval_kind"] == "continuation"
    assert projected["pending_approval_status"] == "pending"
    assert projected["revision_failed_head_count"] == 0
    assert projected["revision_failed_head_budget"] == revision.max_failed_heads
    assert projected["continuation_block_code"] == "approval_pending"
    assert projected["retry_allowed"] is False
    assert projected["retry_block_code"] == "approval_pending"
    assert "allowed_commands" not in projected
    assert "expected_lease_token_hash" not in response.text
    assert "lease-secret" not in response.text

    approval.status = "approved"
    revision.status = "active"
    revision.approved_at = datetime.utcnow()
    item.active_scope_revision = revision.revision
    item.dispatch_status = "dispatched"
    item.escalation_reason = None
    await db.commit()

    active = await client.get(
        f"/api/v1/agent-teams/presets/{scope.preset_id}/github-work-items"
    )

    assert active.status_code == 200
    active_item = next(row for row in active.json()["items"] if row["id"] == item.id)
    assert active_item["active_scope_summary"] == revision.summary
    assert active_item["active_scope_status"] == "active"
    assert active_item["pending_approval_request_id"] is None
    assert active_item["pending_approval_kind"] is None
    assert active_item["pending_approval_status"] is None
    assert active_item["revision_failed_head_count"] == 0
    assert active_item["revision_failed_head_budget"] == revision.max_failed_heads
    assert active_item["revision_approved_at"] is not None
    assert active_item["continuation_block_code"] is None

    abandoned = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/abandon",
        json={"reason": "operator stopped the continuation"},
        headers=OPERATOR_HEADERS,
    )

    assert abandoned.status_code == 200
    abandoned_item = abandoned.json()
    assert abandoned_item["active_scope_summary"] == revision.summary
    assert abandoned_item["active_scope_status"] == "active"
    assert abandoned_item["retry_allowed"] is False
    assert abandoned_item["retry_block_code"] == "active_continuation"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_retry_blocks_pending_approval_and_active_revision(
    client, db, tmp_path, monkeypatch
):
    scope, item, _workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    _stub_continuation_github(monkeypatch)
    revision, approval, _created = (
        await github_approval_service.create_continuation_request(
            db,
            item,
            scope,
            **_continuation_proposal_kwargs(item, owner_slot, owner),
        )
    )

    pending = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/retry",
        headers=OPERATOR_HEADERS,
    )

    assert pending.status_code == 409
    assert pending.json()["detail"]["block_code"] == "approval_pending"

    approval.status = "approved"
    revision.status = "active"
    item.active_scope_revision = revision.revision
    await db.commit()
    active = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/retry",
        headers=OPERATOR_HEADERS,
    )

    assert active.status_code == 409
    assert active.json()["detail"]["block_code"] == "active_continuation"
    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.pr_number == 42


async def _credential_context(db, tmp_path):
    preset, scope = await _scope(db, tmp_path / "credential-repo")
    slot = await _slot(db, preset, 0)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=99,
        issue_title="credential",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slot.id,
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "credential-worktree"),
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="workspace-secret",
    )
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    binding = AgentPaneBinding(
        pane_pid=4321,
        pane_proc_start="proc-start",
        slot_id=slot.id,
        preset_id=preset.id,
        tmux_target="team:0.0",
    )
    db.add_all([workspace, binding])
    await db.commit()
    return preset, scope, slot, item, workspace


def _credential_resolution(start="proc-start"):
    pane = PeerPane(
        pane_pid=4321,
        pane_proc_start=start,
        tmux_target="team:0.0",
        peer_pid=5000,
    )
    return PeerPaneResolution(pane, (5000, 4321), "resolved", 16)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_mints_only_for_kernel_derived_owner(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, _, workspace = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )
    calls = []

    async def mint(installation_id, owner, repo, **kwargs):
        calls.append((installation_id, owner, repo, kwargs))
        return "installation-secret"

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", mint)
    monkeypatch.setattr(
        github_app_auth_service,
        "cached_repository_token_expiry",
        lambda *_args, **_kwargs: datetime.now(timezone.utc) + timedelta(hours=1),
    )

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "username": "x-access-token",
        "password": "installation-secret",
    }
    assert calls == [
        (
            55,
            "owner",
            scope.repo_name,
            {
                "purpose": "push",
                "cache_subject": "workspace:1:lease:workspace-secret:slot:1",
            },
        )
    ]
    assert response.headers["cache-control"] == "no-store"
    await db.refresh(workspace)
    assert workspace.push_token_expires_at is not None
    assert workspace.push_token_expires_at > datetime.utcnow()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_refuses_invalid_target_before_mint(tmp_path_factory):
    for updates, status, detail in (
        ({'path': None}, 400, 'credential_path_required'),
        ({'protocol': 'ssh'}, 403, 'credential_target_refused'),
        ({'host': 'example.com'}, 403, 'credential_target_refused'),
        ({'workspace_token': 'stale'}, 403, 'workspace_lease_not_current'),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_git_credential_refuses_invalid_target_before_mint(
                client, db, tmp_path, monkeypatch, updates, status, detail,
            )


async def _assert_git_credential_refuses_invalid_target_before_mint(
    client, db, tmp_path, monkeypatch, updates, status, detail
):
    _, scope, _, _, _ = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def unexpected_mint(*_args):
        raise AssertionError("mint must not run")

    monkeypatch.setattr(
        github_app_auth_service, "mint_repository_token", unexpected_mint
    )
    payload = {
        "workspace_token": "workspace-secret",
        "protocol": "https",
        "host": "github.com",
        "path": f"owner/{scope.repo_name}.git",
    }
    payload.update(updates)

    response = await client.post(
        "/api/v1/agent-teams/git-credential", json=payload
    )

    assert response.status_code == status
    assert response.json()["detail"] == detail


@pytest.mark.asyncio
async def test_git_credential_repo_mismatch_names_both_repositories(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, _, _ = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("pane resolution must follow repo authorization")
        ),
    )

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": "other/repository.git",
        },
    )

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "credential_repo_mismatch"
    assert "other/repository" in detail["message"]
    assert f"owner/{scope.repo_name}" in detail["message"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_missing_token_refuses_before_pane_walk(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, _, _ = await _credential_context(db, tmp_path)
    called = False

    def resolve(*_args, **_kwargs):
        nonlocal called
        called = True
        return _credential_resolution()

    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed", resolve
    )

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 422
    assert called is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_non_loopback_refuses_before_database_or_mint(
    db, tmp_path, monkeypatch
):
    _, scope, _, _, _ = await _credential_context(db, tmp_path)
    calls = []

    async def _override():
        calls.append("db")
        yield db

    app.dependency_overrides[get_db] = _override
    monkeypatch.setattr(
        github_app_auth_service,
        "mint_repository_token",
        lambda *_args: (_ for _ in ()).throw(AssertionError("mint must not run")),
    )
    transport = httpx.ASGITransport(app=app, client=("10.0.0.2", 32100))
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as remote:
            response = await remote.post(
                "/api/v1/agent-teams/git-credential",
                json={
                    "workspace_token": "workspace-secret",
                    "protocol": "https",
                    "host": "github.com",
                    "path": f"owner/{scope.repo_name}.git",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"] == "loopback_required"
    assert calls == ["db"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_requires_full_pane_identity(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, _, _ = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution("reused-pid"),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "not_item_owner"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_rechecks_owner_after_mint(
    client, db, tmp_path, monkeypatch
):
    preset, scope, _, item, _ = await _credential_context(db, tmp_path)
    replacement = await _slot(db, preset, 1)
    await db.commit()
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def mint(*_args, **_kwargs):
        item.owner_slot_id = replacement.id
        await db.commit()
        return "must-not-escape"

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", mint)

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "not_item_owner"
    assert "must-not-escape" not in response.text


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_credential_distinguishes_stale_app_and_missing_config(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, item, workspace = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: (_ for _ in ()).throw(GithubAppUnconfigured()),
    )
    payload = {
        "workspace_token": "workspace-secret",
        "protocol": "https",
        "host": "github.com",
        "path": f"owner/{scope.repo_name}.git",
    }

    unconfigured = await client.post(
        "/api/v1/agent-teams/git-credential", json=payload
    )
    assert unconfigured.status_code == 503
    assert unconfigured.json()["detail"] == "app_auth_unconfigured"

    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def gone(*_args, **_kwargs):
        raise GithubAppNotInstalled("owner", scope.repo_name, 55)

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", gone)
    not_installed = await client.post(
        "/api/v1/agent-teams/git-credential", json=payload
    )
    assert not_installed.status_code == 409
    assert not_installed.json()["detail"] == "app_not_installed"
    await db.refresh(scope)
    assert scope.github_auth_mode == "app"
    assert scope.github_app_installation_id == 55
    await db.refresh(workspace)
    assert workspace.push_token_expires_at is None

    async def config_runner(_args):
        return 0, ""

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    assert await github_workspace_service.release(db, item.id) is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_failed_credential_refresh_preserves_an_existing_token_quarantine(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, item, workspace = await _credential_context(db, tmp_path)
    previous_expiry = datetime.utcnow() + timedelta(minutes=20)
    workspace.push_token_expires_at = previous_expiry
    await db.commit()
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "cached_repository_token_expiry",
        lambda *_args, **_kwargs: previous_expiry.replace(tzinfo=timezone.utc),
    )

    async def gone(*_args, **_kwargs):
        raise GithubAppNotInstalled("owner", scope.repo_name, 55)

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", gone)

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 409
    await db.refresh(workspace)
    assert workspace.push_token_expires_at >= previous_expiry

    async def cache_miss(*_args, **_kwargs):
        return False

    async def config_runner(_args):
        return 0, ""

    monkeypatch.setattr(
        github_app_auth_service,
        "revoke_cached_repository_token",
        cache_miss,
    )
    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    with pytest.raises(GithubWorkspaceCredentialRevokeError):
        await github_workspace_service.release(db, item.id)


@pytest.mark.asyncio
async def test_definitive_mint_rejection_does_not_quarantine_a_first_request(
    client, db, tmp_path, monkeypatch
):
    _, scope, _, item, workspace = await _credential_context(db, tmp_path)
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def rejected(*_args, **_kwargs):
        raise GithubAppMintRejected("owner", scope.repo_name)

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", rejected)

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "app_token_mint_failed"
    await db.refresh(workspace)
    assert workspace.push_token_expires_at is None

    async def config_runner(_args):
        return 0, ""

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    assert await github_workspace_service.release(db, item.id) is True


@pytest.mark.asyncio
async def test_ambiguous_mint_failure_keeps_the_workspace_quarantined(tmp_path_factory):
    for with_previous_token in [False, True]:
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_ambiguous_mint_failure_keeps_the_workspace_quarantined(
                client, db, tmp_path, monkeypatch, with_previous_token,
            )


async def _assert_ambiguous_mint_failure_keeps_the_workspace_quarantined(
    client, db, tmp_path, monkeypatch, with_previous_token
):
    _, scope, _, item, workspace = await _credential_context(db, tmp_path)
    if with_previous_token:
        workspace.push_token_expires_at = datetime.utcnow() + timedelta(minutes=20)
        await db.commit()
    monkeypatch.setattr(
        "app.api.v1.agent_teams.resolve_request_pane_detailed",
        lambda *_args, **_kwargs: _credential_resolution(),
    )
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def ambiguous(*_args, **_kwargs):
        raise GithubAppMintError("owner", scope.repo_name)

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", ambiguous)

    response = await client.post(
        "/api/v1/agent-teams/git-credential",
        json={
            "workspace_token": "workspace-secret",
            "protocol": "https",
            "host": "github.com",
            "path": f"owner/{scope.repo_name}.git",
        },
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "app_token_mint_failed"
    await db.refresh(workspace)
    assert workspace.push_token_expires_at > datetime.utcnow()

    async def cache_miss(*_args, **_kwargs):
        return False

    async def config_runner(_args):
        return 0, ""

    monkeypatch.setattr(
        github_app_auth_service,
        "revoke_cached_repository_token",
        cache_miss,
    )
    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    with pytest.raises(GithubWorkspaceCredentialRevokeError):
        await github_workspace_service.release(db, item.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_resume_prepared_attempt_requires_operator_and_preserves_identity(
    client, db, tmp_path
):
    preset, scope = await _scope(db, tmp_path / "resume-repo")
    owner = await _slot(db, preset, 0)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=70,
        issue_title="resume",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="prepared_owner_unavailable",
        owner_slot_id=owner.id,
        routing_method="label",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{owner.id}/issue-70-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=2,
        last_verified_sha="abc123",
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "resume-worktree"),
        leased_item_id=item.id,
        lease_token="lease-kept",
    )
    db.add(workspace)
    await db.commit()
    url = (
        f"/api/v1/agent-teams/presets/{preset.id}/work-items/"
        f"{item.id}/resume-attempt"
    )

    unauthorized = await client.post(url, json={"resume": True})
    assert unauthorized.status_code == 401
    response = await client.post(
        url,
        json={"resume": True},
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    await db.refresh(item)
    await db.refresh(workspace)
    assert item.dispatch_status == "pending"
    assert item.escalation_reason is None
    assert item.owner_slot_id == owner.id
    assert item.routing_method == "label"
    assert item.dispatch_nonce == "0123456789abcdef"
    assert item.dispatch_head_ref.endswith("0123456789abcdef")
    assert item.approval_round_count == 2
    assert item.last_verified_sha == "abc123"
    assert workspace.lease_token == "lease-kept"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_resume_reassignment_refuses_unknown_previous_owner_liveness(
    client, db, tmp_path
):
    preset, scope = await _scope(db, tmp_path / "reassign-repo")
    owner = await _slot(db, preset, 0, enabled=False)
    target = await _slot(db, preset, 1)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=71,
        issue_title="reassign",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="prepared_owner_unavailable",
        owner_slot_id=owner.id,
        routing_method="label",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{owner.id}/issue-71-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=1,
    )
    db.add(item)
    await db.flush()
    db.add(
        GithubWorkspace(
            scope_id=scope.id,
            path=str(tmp_path / "reassign-worktree"),
            leased_item_id=item.id,
            lease_token="lease-kept",
        )
    )
    await db.commit()

    response = await client.post(
        f"/api/v1/agent-teams/presets/{preset.id}/work-items/"
        f"{item.id}/resume-attempt",
        json={"resume": True, "reassign_to_slot_id": target.id},
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == (
        "previous_owner_liveness_unknown"
    )
    assert item.dispatch_status == "escalated"
    assert item.owner_slot_id == owner.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_owner_claims_persisted_continuation_with_no_store(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    preset, scope = await _scope(db, tmp_path / "continuation-repo")
    leader = await _slot(db, preset, 0)
    owner = await _slot(db, preset, 1)
    preset.leader_slot_id = leader.id
    leader_member = MailTeamMember(
        identity_key=f"leader:{leader.id}",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Leader",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=leader.id,
    )
    owner_member = MailTeamMember(
        identity_key=f"owner:{owner.id}",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Owner",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=owner.id,
    )
    db.add_all([leader_member, owner_member])
    await db.flush()
    session = MailAgentSession(
        member_id=owner_member.id,
        provider="codex-cli",
        source="mcp",
        session_key="mcp:continuation",
        cwd="/tmp/r",
        team_preset_id=preset.id,
        team_slot_id=owner.id,
        mailbox_status="connected",
        last_seen_at=datetime.utcnow(),
        bound_pane_pid=4321,
        bound_pane_proc_start="9876",
    )
    db.add(session)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=72,
        issue_title="continue",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        issue_type="code",
        dispatch_status="dispatched",
        owner_slot_id=owner.id,
        routing_method="reassigned",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{owner.id}/issue-72-0123456789abcdef",
        approval_round_count=2,
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "continuation-worktree"),
        leased_item_id=item.id,
        lease_token="lease-secret",
    )
    db.add(workspace)
    await db.commit()

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/claim-continuation"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["dispatch_nonce"] == item.dispatch_nonce
    assert body["dispatch_head_ref"] == item.dispatch_head_ref
    assert body["approval_round_count"] == 2
    assert body["workspace_path"] == workspace.path
    assert body["lease_token"] == "lease-secret"
    assert body["leader_member_id"] == leader_member.id
    assert "ORDINARY PR REVIEW CORRECTIONS" in body["review_rework_guidance"]
    assert "not approval" in body["review_rework_guidance"]
    assert "lease-secret" not in item.status_note if item.status_note else True
    await db.refresh(workspace)
    assert workspace.leased_owner_pid == 4321
    assert workspace.leased_owner_proc_start == "9876"
    assert workspace.lease_last_owner_contact_at is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_same_slot_member_cannot_claim_continuation_lease(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    stale_member = MailTeamMember(
        identity_key=f"stale-owner:{owner_slot.id}",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Stale Owner",
        participant_kind="team_slot",
        team_preset_id=scope.preset_id,
        team_slot_id=owner_slot.id,
        created_at=owner.created_at - timedelta(days=1),
        updated_at=owner.updated_at - timedelta(days=1),
    )
    db.add(stale_member)
    await db.flush()
    stale_session = MailAgentSession(
        member_id=stale_member.id,
        provider="codex-cli",
        source="mcp",
        session_key="mcp:stale-owner",
        cwd="/tmp/r",
        team_preset_id=scope.preset_id,
        team_slot_id=owner_slot.id,
        mailbox_status="connected",
        last_seen_at=datetime.utcnow(),
        bound_pane_pid=4321,
        bound_pane_proc_start="9876",
    )
    db.add(stale_session)
    await db.commit()

    async def authenticated_session():
        return stale_session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/claim-continuation"
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "not_item_owner"
    assert "lease-secret" not in response.text
    await db.refresh(workspace)
    assert workspace.leased_owner_pid is None
    assert workspace.leased_owner_proc_start is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claim_continuation_does_not_overwrite_handoff_owner_binding(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    target_slot = (
        await db.execute(
            select(AgentTeamSlot).where(
                AgentTeamSlot.preset_id == scope.preset_id,
                AgentTeamSlot.id != owner_slot.id,
            )
        )
    ).scalars().first()
    workspace.leased_owner_pid = 9999
    workspace.leased_owner_proc_start = "target-start"
    owner_session = MailAgentSession(
        member_id=owner.id,
        provider="codex-cli",
        source="mcp",
        session_key="mcp:handoff-race-owner",
        cwd=str(tmp_path),
        team_preset_id=scope.preset_id,
        team_slot_id=owner_slot.id,
        mailbox_status="connected",
        last_seen_at=datetime.utcnow(),
        bound_pane_pid=4321,
        bound_pane_proc_start="9876",
    )
    db.add(owner_session)
    await db.commit()
    original_get = github_workspace_service.get_leased_workspace
    moved = False

    async def handoff_after_lookup(db_, item_id):
        nonlocal moved
        found = await original_get(db_, item_id)
        if not moved:
            moved = True
            await db_.execute(
                update(GithubWorkItem)
                .where(GithubWorkItem.id == item.id)
                .values(owner_slot_id=target_slot.id)
                .execution_options(synchronize_session=False)
            )
        return found

    monkeypatch.setattr(
        github_workspace_service,
        "get_leased_workspace",
        handoff_after_lookup,
    )

    async def authenticated_session():
        return owner_session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/claim-continuation"
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "continuation_context_changed"
    assert "lease-secret" not in response.text
    await db.refresh(workspace)
    assert workspace.leased_owner_pid == 9999
    assert workspace.leased_owner_proc_start == "target-start"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_restarted_owner_reads_the_same_active_continuation_scope(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    item.dispatch_status = "dispatched"
    item.escalation_reason = None
    item.active_scope_revision = 1
    item.attempt_phase = "implementation"
    revision = GithubAttemptScopeRevision(
        work_item_id=item.id,
        dispatch_nonce=item.dispatch_nonce,
        revision=1,
        owner_slot_id=owner_slot.id,
        owner_member_id=owner.id,
        phase="implementation",
        execution_target="workspace",
        summary="Resume the same bounded work",
        allowed_paths=["src/example.py"],
        allowed_actions=["edit_production", "request_verification"],
        allowed_commands=["pytest -q"],
        prohibited_actions=["Do not edit CI"],
        tool_fallbacks={},
        baseline_head_sha="a" * 40,
        baseline_tree_sha="b" * 40,
        originating_escalation_reason="retry_count_exhausted",
        expected_workspace_id=workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash(
            workspace.lease_token
        ),
        max_failed_heads=1,
        status="active",
        approved_at=datetime.utcnow(),
        delivered_at=datetime.utcnow(),
        acknowledged_at=datetime.utcnow(),
    )
    db.add(revision)
    sessions = []
    for index in range(2):
        session = MailAgentSession(
            member_id=owner.id,
            provider="codex-cli",
            source="mcp",
            session_key=f"mcp:restart:{index}",
            cwd="/tmp/r",
            team_preset_id=scope.preset_id,
            team_slot_id=owner_slot.id,
            mailbox_status="connected",
            last_seen_at=datetime.utcnow(),
            bound_pane_pid=5000 + index,
            bound_pane_proc_start=f"restart-{index}",
        )
        db.add(session)
        sessions.append(session)
    await db.commit()

    async def first_session():
        return sessions[0]

    async def second_session():
        return sessions[1]

    app.dependency_overrides[mail_session] = first_session
    first = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/claim-continuation"
    )
    app.dependency_overrides[mail_session] = second_session
    second = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/claim-continuation"
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert first.json() == second.json()
    assert first.json()["active_scope_revision"] == 1
    assert first.json()["active_revision"]["allowed_paths"] == ["src/example.py"]
    assert first.json()["continuation_block_code"] is None
    assert first.json()["lease_token"] == "lease-secret"


async def _active_completion_context(db, tmp_path, *, allowed_actions=None):
    scope, item, workspace, owner_slot, owner = await _continuation_proposal_context(
        db, tmp_path
    )
    item.dispatch_status = "dispatched"
    item.escalation_reason = None
    item.active_scope_revision = 1
    item.attempt_phase = "implementation"
    item.dispatch_base_ref = "origin/master"  # a dispatched item always has its prepared base
    revision = GithubAttemptScopeRevision(
        work_item_id=item.id,
        dispatch_nonce=item.dispatch_nonce,
        revision=1,
        owner_slot_id=owner_slot.id,
        owner_member_id=owner.id,
        phase="implementation",
        execution_target="workspace",
        summary="Complete one bounded path",
        allowed_paths=["src/example.py"],
        allowed_actions=(
            allowed_actions
            if allowed_actions is not None
            else ["edit_production", "push_pr_head", "request_verification"]
        ),
        allowed_commands=["pytest -q"],
        prohibited_actions=["Do not edit CI"],
        tool_fallbacks={},
        baseline_head_sha="a" * 40,
        baseline_tree_sha="b" * 40,
        originating_escalation_reason="retry_count_exhausted",
        expected_workspace_id=workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash(
            workspace.lease_token
        ),
        max_failed_heads=1,
        status="active",
        approved_at=datetime.utcnow(),
        delivered_at=datetime.utcnow(),
        acknowledged_at=datetime.utcnow(),
    )
    session = MailAgentSession(
        member_id=owner.id,
        provider="codex-cli",
        source="mcp",
        session_key="mcp:completion",
        cwd="/tmp/r",
        team_preset_id=scope.preset_id,
        team_slot_id=owner_slot.id,
        mailbox_status="connected",
        last_seen_at=datetime.utcnow(),
        bound_pane_pid=6000,
        bound_pane_proc_start="completion",
    )
    db.add_all([revision, session])
    await db.commit()
    return scope, item, workspace, revision, session


def _stub_completion_github(monkeypatch, *, extra_current=()):
    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}, "base": {"ref": "master", "sha": "9" * 40}}

    async def get_commit_snapshot(_owner, _repo, sha, **_kwargs):
        return GithubCommitSnapshot(sha=sha, tree_sha="b" * 40 if sha == "a" * 40 else "e" * 40)

    async def get_merge_base(*_args, **_kwargs):
        return "a" * 40  # the baseline's own fork point: no base-side change to subtract

    baseline = [
        GithubTreeEntry(
            path="src",
            mode="040000",
            object_type="tree",
            sha="1" * 40,
        ),
        GithubTreeEntry(
            path="src/example.py",
            mode="100644",
            object_type="blob",
            sha="c" * 40,
        ),
    ]
    current = [
        GithubTreeEntry(
            path="src",
            mode="040000",
            object_type="tree",
            sha="2" * 40,
        ),
        GithubTreeEntry(
            path="src/example.py",
            mode="100755",
            object_type="blob",
            sha="c" * 40,
        ),
        *extra_current,
    ]
    if extra_current:
        baseline.extend(
            GithubTreeEntry(
                path=entry.path,
                mode="100644",
                object_type=entry.object_type,
                sha=entry.sha,
            )
            for entry in extra_current
        )

    async def get_recursive_tree(_owner, _repo, tree_sha, **_kwargs):
        entries = baseline if tree_sha == "b" * 40 else current
        return {entry.path: entry for entry in entries}

    async def read_ref(endpoint, **_kwargs):
        assert endpoint.endswith("/git/ref/heads/master")
        return {"ref": "refs/heads/master", "object": {"type": "commit", "sha": "a" * 40}}

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)
    monkeypatch.setattr(github_client, "get_merge_base", get_merge_base, raising=False)
    monkeypatch.setattr(github_client, "get_recursive_tree", get_recursive_tree)
    monkeypatch.setattr(github_client, "read_test_evidence_object", read_ref)


def _completion_report(item):
    return {
        "work_item_id": item.id,
        "status": "continuation_completed",
        "lease_token": "lease-secret",
        "revision": 1,
        "dispatch_nonce": item.dispatch_nonce,
        "current_head_sha": "d" * 40,
        "summary": "Completed one bounded path",
        "evidence": {"checks": ["pytest -q"]},
    }


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_completion_submits_exact_tree_diff_for_verification(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    _stub_completion_github(monkeypatch)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    submitted = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_completion_report(item),
    )
    replay = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_completion_report(item),
    )

    assert submitted.status_code == 200
    assert replay.status_code == 200, replay.text
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert item.dispatch_status == "verifying"
    assert revision.status == "submitted"
    assert revision.submitted_head_sha == "d" * 40
    assert revision.completed_at is None
    assert revision.result_summary == "Completed one bounded path"
    assert revision.evidence == {"checks": ["pytest -q"]}
    assert workspace.lease_token == "lease-secret"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_completion_requires_explicit_directory_authority(tmp_path_factory):
    for allowed_paths, extra_path, expected in (
        (['src/'], 'src/nested/example.py', 200),
        (['src/', 'README.md'], 'README.md', 200),
        (['src'], 'src/nested/example.py', 409),
        (['src/'], 'src-other/example.py', 409),
        (['src/example.py'], 'src/example.py/child', 409),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_continuation_completion_requires_explicit_directory_authority(
                client, db, tmp_path, monkeypatch, allowed_paths, extra_path, expected,
            )


async def _assert_continuation_completion_requires_explicit_directory_authority(
    client, db, tmp_path, monkeypatch, allowed_paths, extra_path, expected
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(db, tmp_path)
    revision.allowed_paths = allowed_paths
    await db.commit()
    _stub_completion_github(monkeypatch, extra_current=[
        GithubTreeEntry(extra_path, "100755", "blob", "f" * 40)
    ])

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post(
        "/api/v1/agent-teams/dispatch-status", json=_completion_report(item)
    )
    assert response.status_code == expected, response.text
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert workspace.lease_token == "lease-secret"
    assert item.retry_count == 0
    if expected == 200:
        assert item.dispatch_status == "verifying"
        assert revision.status == "submitted"
        assert revision.submitted_head_sha == "d" * 40
    else:
        assert response.json()["detail"] == "continuation_paths_out_of_scope"
        assert item.dispatch_status == "dispatched"
        assert revision.status == "active"


def _stub_base_merge_github(monkeypatch, case, db, item, scope):
    def entry(path, digit, mode="100644"):
        return GithubTreeEntry(path, mode, "blob", digit * 40)

    fork = {entry.path: entry for entry in (
        entry("src/example.py", "c"), entry("README.md", "0"), entry("docs/old.md", "1"),
    )}
    baseline = dict(fork)
    tip = {**fork, "ci/shard.py": entry("ci/shard.py", "3")}
    del tip["docs/old.md"]
    head = {**tip, "src/example.py": entry("src/example.py", "4")}
    if case == "own_outside_edit":
        head["README.md"] = entry("README.md", "f")
    if case in {"hidden_edit", "stale_auto"}:
        head["ci/shard.py"] = entry("ci/shard.py", "f")
    if case in {"hidden_deletion", "only_base_addition_removed", "manual_import_masks_base_addition"}:
        del head["ci/shard.py"]
    no_visible_base_change = {"unapproved_empty_tree", "retained_empty_tree", "only_allowed", "populate_empty_tree"}
    if case in no_visible_base_change | {"only_base_addition_removed"}:
        tip["docs/old.md"] = head["docs/old.md"] = fork["docs/old.md"]
    if case in no_visible_base_change:
        del tip["ci/shard.py"], head["ci/shard.py"]
    if case in {"inherited_empty_tree", "unapproved_empty_tree", "retained_empty_tree", "populate_empty_tree"}:
        empty = GithubTreeEntry("empty", "040000", "tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
        head[empty.path] = empty
        if case == "inherited_empty_tree":
            tip[empty.path] = empty
        if case == "retained_empty_tree":
            baseline[empty.path] = fork[empty.path] = empty
        if case == "populate_empty_tree":
            baseline[empty.path] = fork[empty.path] = tip[empty.path] = empty
            head[empty.path] = GithubTreeEntry("empty", "040000", "tree", "6" * 40)
            head["empty/file"] = entry("empty/file", "4")
    if case in {"file_to_directory", "directory_with_allowed_child", "hidden_directory"}:
        head["docs/old.md"] = GithubTreeEntry("docs/old.md", "040000", "tree", "6" * 40)
        head["docs/old.md/new"] = entry("docs/old.md/new", "4")
        if case in {"file_to_directory", "directory_with_allowed_child"}:
            tip.update({path: head[path] for path in ("docs/old.md", "docs/old.md/new")})
        if case == "directory_with_allowed_child":
            head["docs/old.md"] = GithubTreeEntry("docs/old.md", "040000", "tree", "a" * 40)
            head["docs/old.md/new"] = entry("docs/old.md/new", "f")
    if case == "hidden_mode":
        head["ci/shard.py"] = entry("ci/shard.py", "3", "100755")
    if case == "revert_outside":
        tip["docs/old.md"] = head["docs/old.md"] = fork["docs/old.md"]
        baseline["docs/old.md"] = entry("docs/old.md", "2")
    if case == "discard_baseline_edit":
        baseline["ci/shard.py"] = entry("ci/shard.py", "1")
    if case == "masked_baseline_mode":
        fork["README.md"] = entry("README.md", "0", "100755")
        baseline["README.md"] = head["README.md"] = entry("README.md", "f", "100755")
    if case == "preserved_base_change":
        tip["README.md"] = entry("README.md", "f")
        baseline["README.md"] = head["README.md"] = entry("README.md", "f", "100755")
    if case == "preserved_baseline_mode":
        baseline["README.md"] = entry("README.md", "0", "100755")
        tip["README.md"] = head["README.md"] = entry("README.md", "f", "100755")
    trees = {"b" * 40: baseline, "6" * 40: fork, "8" * 40: tip, "e" * 40: head,
             "9" * 40: {**tip, "src/example.py": entry("src/example.py", "5")}}
    commits = {"a" * 40: ("6" if case == "foreign_baseline_tree" else "b") * 40,
               "d" * 40: "e" * 40, "5" * 40: "6" * 40, "7" * 40: "8" * 40, "2" * 40: "9" * 40}
    branch = "release/approved+hotfix"
    repository = {"full_name": f"{scope.repo_owner}/{scope.repo_name}"}
    head_ref = item.dispatch_head_ref
    pull_reads = 0

    async def get_pull(*_args, **_kwargs):
        nonlocal pull_reads
        pull_reads += 1
        if case == "late_replay_owner" and pull_reads == 3:
            db.add(MailTeamMember(identity_key="replacement", repo_id="repo", repo_path=scope.repo_path,
                                  repo_name=scope.repo_name, display_name="Replacement", team_slot_id=item.owner_slot_id))
            await db.flush()
        retargeted = case in {"moving_base_ref", "legacy_replay"} and pull_reads > 1
        ref = "other" if case == "foreign_base" or retargeted else branch
        # The PR response's base SHA can lag the branch ref.
        base = None if case == "missing_base" else {"ref": ref, "sha": "9" * 40, "repo": repository}
        head_sha = "f" * 40 if case == "moving_head" and pull_reads > 1 else "d" * 40
        different_ref = (case == "foreign_head" and pull_reads == 1) or (case == "moving_head_ref" and pull_reads > 1)
        source = "foreign" if different_ref else head_ref
        number = item.pr_number + 1 if case == "foreign_pr" else item.pr_number
        state = "closed" if case == "closed_pr" and pull_reads > 1 else "open"
        return {"number": number, "state": state, "base": base,
                "head": {"sha": head_sha, "ref": source, "repo": repository}}

    async def read_ref(endpoint, **_kwargs):
        assert endpoint.endswith("/git/ref/heads/release/approved%2Bhotfix")
        github_client._test_evidence_path(endpoint)
        if case in {"unreadable_tip", "legacy_replay"}:
            raise GithubClientResponseError("GitHub ref unavailable")
        moved = case == "moving_tip" and await db.scalar(
            select(GithubWorkItem.dispatch_status).where(GithubWorkItem.id == item.id)) == "verifying"
        sha = "f" * 40 if moved else "7" * 40
        ref = "refs/heads/other" if case == "foreign_tip" else f"refs/heads/{branch}"
        return {"ref": ref, "object": {"type": "commit", "sha": sha}}

    async def read_pulls(endpoint, _token, _max_bytes, params):
        assert endpoint.endswith("/pulls")
        if "base" in params:
            assert params["base"] == branch
        elif case in {"descendant", "foreign_merge", "unrelated_merge"}:
            return []
        if case == "late_owner":
            db.add(MailTeamMember(identity_key="replacement", repo_id="repo", repo_path=scope.repo_path,
                                  repo_name=scope.repo_name, display_name="Replacement", team_slot_id=item.owner_slot_id))
            await db.flush()
        if case in {"late_dispatch_base", "late_dispatch_head"}:
            field = "dispatch_base_ref" if case == "late_dispatch_base" else "dispatch_head_ref"
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id)
                             .values({field: "other"}).execution_options(synchronize_session=False))
        accepted = {
            "number": 999, "base": {"ref": "other" if case == "merge_for_other_base" else branch,
                                    "repo": {"full_name": "other/repo"} if case == "foreign_merge_repo" else repository},
            "merge_commit_sha": (
                ({"descendant": "2", "foreign_merge": "2", "unrelated_merge": "5"}.get(case, "7")) * 40),
            "merged_at": None if case == "no_merge" else "2026-01-01T00:00:00Z",
        }
        if case != "missing_merge_state":
            accepted["state"] = "open" if case == "open_merge" else "closed"
        return [accepted]

    async def get_commit_snapshot(_owner, _repo, sha, **_kwargs):
        return GithubCommitSnapshot(sha=sha, tree_sha=commits[sha])

    async def get_merge_base(_owner, _repo, base, head_sha, **_kwargs):
        assert (base, head_sha) == ("7" * 40, "a" * 40)
        if case == "unreadable_fork":
            raise GithubClientResponseError("GitHub comparison identities changed")
        return "5" * 40

    async def ancestor(_owner, _repo, first, second, **_kwargs):
        if (first, second) == ("7" * 40, "d" * 40):
            return case != "unmerged_tip"
        if second == "d" * 40:
            assert first in {"a" * 40, "5" * 40}
            return case != "orphan_baseline"
        assert first in {"2" * 40, "5" * 40} and second == "7" * 40
        return case in {"descendant", "unrelated_merge"}

    async def get_recursive_tree(_owner, _repo, tree_sha, **_kwargs):
        return trees[tree_sha]

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "read_test_evidence_object", read_ref)
    monkeypatch.setattr(github_client, "_read_test_evidence_json", read_pulls)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)
    monkeypatch.setattr(github_client, "get_merge_base", get_merge_base)
    monkeypatch.setattr(github_client, "is_commit_ancestor", ancestor)
    monkeypatch.setattr(github_client, "get_recursive_tree", get_recursive_tree)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "expected"), [
    ("base_merge", None),
    ("descendant", None),
    ("file_to_directory", None),
    ("directory_with_allowed_child", None),
    ("populate_empty_tree", None),
    ("inherited_empty_tree", None),
    ("legacy_replay", None),
    ("preserved_base_change", None),
    ("preserved_baseline_mode", None),
    ("late_replay_owner", None),
    ("own_outside_edit", "continuation_paths_out_of_scope"),
    ("hidden_edit", "continuation_paths_out_of_scope"),
    ("stale_auto", "continuation_paths_out_of_scope"),
    ("hidden_deletion", "continuation_paths_out_of_scope"),
    ("only_base_addition_removed", "continuation_paths_out_of_scope"),
    ("manual_import_masks_base_addition", "continuation_paths_out_of_scope"),
    ("unapproved_empty_tree", "continuation_paths_out_of_scope"),
    ("retained_empty_tree", "continuation_paths_out_of_scope"),
    ("hidden_directory", "continuation_paths_out_of_scope"),
    ("masked_baseline_mode", "continuation_paths_out_of_scope"),
    ("discard_baseline_edit", "continuation_paths_out_of_scope"),
    ("orphan_baseline", "continuation_diff_inconclusive"),
    ("foreign_baseline_tree", "continuation_diff_inconclusive"),
    ("hidden_mode", "continuation_paths_out_of_scope"),
    ("revert_outside", "continuation_paths_out_of_scope"),
    ("unreadable_tip", "continuation_diff_inconclusive"),
    ("moving_tip", "continuation_diff_inconclusive"),
    ("unmerged_tip", "continuation_diff_inconclusive"),
    ("foreign_tip", "continuation_diff_inconclusive"),
    ("no_merge", "continuation_diff_inconclusive"),
    ("missing_merge_state", "continuation_diff_inconclusive"),
    ("open_merge", "continuation_diff_inconclusive"),
    ("merge_for_other_base", "continuation_diff_inconclusive"),
    ("foreign_merge_repo", "continuation_diff_inconclusive"),
    ("foreign_merge", "continuation_diff_inconclusive"),
    ("unrelated_merge", "continuation_diff_inconclusive"),
    ("unreadable_fork", "continuation_diff_inconclusive"),
    ("missing_base", "continuation_diff_inconclusive"),
    ("foreign_base", "continuation_diff_inconclusive"),
    ("missing_dispatch_base", "continuation_diff_inconclusive"),
    ("moving_base_ref", "continuation_diff_inconclusive"),
    ("moving_head", "continuation_head_changed"),
    ("closed_pr", "continuation_pr_not_open"),
    ("foreign_head", "continuation_diff_inconclusive"),
    ("foreign_pr", "continuation_diff_inconclusive"),
    ("moving_head_ref", "continuation_diff_inconclusive"),
    ("late_owner", "stale_continuation_context"),
    ("late_dispatch_head", "stale_continuation_context"),
    ("late_dispatch_base", "stale_continuation_context"),
    ("capacity", "stale_continuation_context"),
])
async def test_continuation_completion_auto_imports_base_changes(client, db, tmp_path, monkeypatch, case, expected):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, revision, session = await _active_completion_context(db, tmp_path)
    item.dispatch_base_ref = "origin/release/approved+hotfix"
    item.dispatch_head_ref = "fix/dispatch"
    if case == "legacy_replay":
        report = _completion_report(item)
        item.dispatch_status = "verifying"
        revision.status, revision.submitted_head_sha = "submitted", report["current_head_sha"]
        revision.result_summary, revision.evidence = report["summary"], report["evidence"]
    if case == "missing_dispatch_base":
        scope.base_ref, item.dispatch_base_ref = item.dispatch_base_ref, None
    if case in {"hidden_directory", "directory_with_allowed_child"}:
        revision.allowed_paths = [*revision.allowed_paths, "docs/old.md/new"]
    if case == "populate_empty_tree":
        revision.allowed_paths = [*revision.allowed_paths, "empty/file"]
    existing = {"capacity": 64, "stale_auto": 1, "file_to_directory": 1,
                "manual_import_masks_base_addition": 1}.get(case, 0)
    if existing:
        from app.services.accepted_source_imports import source_import_context
        context = source_import_context(item, revision, workspace, scope)
        paths = {
            "stale_auto": {"ci/shard.py": ["100644", "blob", "f" * 40]},
            "file_to_directory": {"docs/old.md": ["100644", "blob", "f" * 40]},
            "manual_import_masks_base_addition": {"docs/old.md": None},
        }.get(case, {})
        merge_sha = ("7" if case == "manual_import_masks_base_addition" else "5") * 40
        db.add_all(GithubAcceptedSourceImport(
            operation_id="auto-inherited-" + "0" * 64 if case == "stale_auto" else f"historic-{i}",
            work_item_id=item.id, scope_revision_id=revision.id,
            context_sha256=context, request_sha256="0" * 64, accepted_pull_number=1,
            accepted_repository=f"{scope.repo_owner}/{scope.repo_name}", accepted_source_sha="5" * 40,
            accepted_merge_sha=merge_sha, observed_head_sha="f" * 40, path_snapshots=paths)
            for i in range(existing))
    await db.commit()
    _stub_base_merge_github(monkeypatch, case, db, item, scope)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post("/api/v1/agent-teams/dispatch-status", json=_completion_report(item))
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert workspace.lease_token == "lease-secret" and item.retry_count == 0
    if expected is not None:
        assert response.status_code == 409 and response.json()["detail"] == expected, response.text
        assert item.dispatch_status == "dispatched" and revision.status == "active"
        assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == existing
        return
    assert response.status_code == 200, response.text
    assert item.dispatch_status == "verifying" and revision.status == "submitted"
    last_contact = workspace.lease_last_owner_contact_at
    replay = await client.post("/api/v1/agent-teams/dispatch-status", json=_completion_report(item))
    if case == "legacy_replay":
        assert replay.status_code == 409 and replay.json()["detail"] == "continuation_diff_inconclusive"
        assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == 0
        return
    assert revision.submitted_base_ref == "release/approved+hotfix" and revision.submitted_base_sha == "7" * 40
    if case == "late_replay_owner":
        assert replay.status_code == 409 and replay.json()["detail"] == "stale_continuation_context"
        await db.refresh(workspace)
        assert workspace.lease_last_owner_contact_at == last_contact
    else:
        assert replay.status_code == 200, replay.text
    if case == "populate_empty_tree":
        assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == 0
        return
    record = (await db.scalars(select(GithubAcceptedSourceImport).where(
        GithubAcceptedSourceImport.operation_id.like("auto-inherited-%")))).one()
    assert record.operation_id.startswith("auto-inherited-")
    assert record.accepted_repository == f"{scope.repo_owner}/{scope.repo_name}"
    assert record.accepted_pull_number == 999
    assert record.accepted_source_sha == "7" * 40
    assert record.accepted_merge_sha == ("2" if case == "descendant" else "7") * 40
    assert record.observed_head_sha == "d" * 40
    paths = {"ci/shard.py": ["100644", "blob", "3" * 40], "docs/old.md": None}
    if case in {"file_to_directory", "directory_with_allowed_child"}:
        paths["docs/old.md"] = ["040000", "tree", "6" * 40]
    if case == "file_to_directory":
        paths["docs/old.md/new"] = ["100644", "blob", "4" * 40]
    if case == "preserved_baseline_mode":
        paths["README.md"] = ["100755", "blob", "f" * 40]
    if case == "inherited_empty_tree":
        paths["empty"] = ["040000", "tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904"]
    assert record.path_snapshots == paths


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "movement"), [
    ("base_merge", "rewind"),
    ("base_merge", "diverged"),
    ("base_merge", "fast_forward"),
    ("base_merge", "merged_after_rewind"),
    ("base_merge", "merge_masks_rewind"),
    ("base_merge", "clean_merge"),
    ("base_merge", "escalated_merge"),
    ("base_merge", "exhausted_merge"),
    ("base_merge", "settled_promotion"),
    ("only_allowed", "rewind"),
    ("manual_only", "rewind"),
])
async def test_verification_rechecks_inherited_base_with_unchanged_head(client, db, tmp_path, monkeypatch, case, movement):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, revision, session = await _active_completion_context(db, tmp_path)
    item.dispatch_base_ref, item.dispatch_head_ref = "origin/release/approved+hotfix", "fix/dispatch"
    if case == "manual_only":
        from app.services.accepted_source_imports import source_import_context
        db.add(GithubAcceptedSourceImport(
            operation_id="manual-import", work_item_id=item.id, scope_revision_id=revision.id,
            context_sha256=source_import_context(item, revision, workspace, scope), request_sha256="0" * 64,
            accepted_pull_number=999, accepted_repository=f"{scope.repo_owner}/{scope.repo_name}",
            accepted_source_sha="7" * 40, accepted_merge_sha="7" * 40, observed_head_sha="d" * 40,
            path_snapshots={"ci/shard.py": ["100644", "blob", "3" * 40], "docs/old.md": None},
        ))
    await db.commit()
    _stub_base_merge_github(monkeypatch, case, db, item, scope)
    base_tip = "7" * 40
    escalated_cases = {"escalated_merge", "exhausted_merge"}
    merged_cases = {"merged_after_rewind", "merge_masks_rewind", "clean_merge"} | escalated_cases
    updated_tip = ({"fast_forward": "f", "diverged": "f", "merge_masks_rewind": "3", "clean_merge": "3"}
                   .get(movement, "5")) * 40
    commit, read_ref, get_pull, ancestor, snapshot = (
        db.commit, github_client.read_test_evidence_object, github_client.get_pull,
        github_client.is_commit_ancestor, github_client.get_commit_snapshot)

    async def commit_after_base_moves():
        nonlocal base_tip
        base_tip = updated_tip
        await commit()

    async def read_current_ref(*args, **kwargs):
        ref = await read_ref(*args, **kwargs)
        ref["object"]["sha"] = base_tip
        return ref

    async def current_pull(*args, **kwargs):
        pull = await get_pull(*args, **kwargs)
        pull.update(draft=False, merged_at=None)
        if base_tip == updated_tip and movement in merged_cases:
            pull.update(state="closed", merged=True, merged_at="2026-01-01T00:00:00Z", merge_commit_sha="3" * 40)
        return pull

    async def is_ancestor(owner, repo, first, second, **kwargs):
        if (first, second) == ("7" * 40, updated_tip):
            return movement in {"fast_forward", "merge_masks_rewind", "clean_merge"}
        if (first, second) == ("7" * 40, "5" * 40):
            return False
        return await ancestor(owner, repo, first, second, **kwargs)

    async def get_snapshot(owner, repo, sha, **kwargs):
        if sha == "3" * 40:
            parent = ("7" if movement == "clean_merge" else "5") * 40
            return GithubCommitSnapshot(sha, "e" * 40, parents=(parent, "d" * 40))
        return await snapshot(owner, repo, sha, **kwargs)

    monkeypatch.setattr(db, "commit", commit_after_base_moves)
    monkeypatch.setattr(github_client, "read_test_evidence_object", read_current_ref)
    monkeypatch.setattr(github_client, "get_pull", current_pull)
    monkeypatch.setattr(github_client, "is_commit_ancestor", is_ancestor)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_snapshot)
    monkeypatch.setattr(github_client, "list_check_runs_for_ref", AsyncMock(return_value=[
        {"head_sha": "d" * 40, "name": "Tests", "status": "completed", "conclusion": "success"},
    ]))
    monkeypatch.setattr(github_verification_service, "_process_review_item", AsyncMock())
    monkeypatch.setattr(github_verification_service, "_notify_blocker_merged", AsyncMock())
    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    response = await client.post("/api/v1/agent-teams/dispatch-status", json=_completion_report(item))
    assert response.status_code == 200 and base_tip == updated_tip, response.text
    await db.refresh(revision)
    assert revision.status == "submitted" and revision.submitted_head_sha == "d" * 40
    assert revision.submitted_base_ref == "release/approved+hotfix" and revision.submitted_base_sha == "7" * 40
    if case != "base_merge":
        assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id)).where(
            GithubAcceptedSourceImport.operation_id.like("auto-inherited-%"))) == 0

    if movement in escalated_cases:
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        preset.autonomy_enabled = scope.enabled = True
        item.dispatch_status = "escalated"
        item.escalation_reason = "retry_count_exhausted"
        if movement == "exhausted_merge":
            revision.status = "exhausted"
        await db.commit()
        await github_verification_service._reconcile_escalated_merge(db, scope, item, github_client, notify=False)
    elif movement == "settled_promotion":
        revision.status = "completed"
        revision.completed_at = datetime.utcnow()
        await db.commit()
        monkeypatch.setattr(github_head_acceptance_service, "gate_note", AsyncMock(return_value=None))
        monkeypatch.setattr(github_client, "get_combined_status_for_ref", AsyncMock(return_value={"state": "success"}))
        await github_verification_service._promote_settled_revision(
            db, scope, item, github_client, revision, await current_pull())
    else:
        await github_verification_service._verify_item(db, scope, item, github_client, revision=revision)
    await db.refresh(item)
    await db.refresh(revision)
    if movement == "fast_forward":
        assert item.dispatch_status == "ready_for_review" and revision.status == "completed", item.status_note
    elif movement == "clean_merge":
        assert item.dispatch_status == "merged" and revision.status == "completed", item.status_note
    else:
        assert item.dispatch_status == ("escalated" if movement in escalated_cases else "verifying"), item.status_note
        assert revision.status == {"settled_promotion": "completed", "exhausted_merge": "exhausted"}.get(movement, "submitted")
        assert revision.submitted_head_sha == "d" * 40
        reason = "rewritten base history" if movement == "merge_masks_rewind" else "base history changed"
        assert reason in item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_completion_fails_closed_before_mutation(tmp_path_factory):
    for failure, detail in (
        ('missing_actions', 'continuation_actions_missing'),
        ('out_of_scope_mode', 'continuation_paths_out_of_scope'),
        ('inconclusive', 'continuation_diff_inconclusive'),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_continuation_completion_fails_closed_before_mutation(
                client, db, tmp_path, monkeypatch, failure, detail,
            )


async def _assert_continuation_completion_fails_closed_before_mutation(
    client, db, tmp_path, monkeypatch, failure, detail
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    actions = ["edit_production"] if failure == "missing_actions" else None
    _scope, item, _workspace, revision, session = await _active_completion_context(
        db,
        tmp_path,
        allowed_actions=actions,
    )
    extra = (
        GithubTreeEntry(
            path="scripts/run.sh",
            mode="100755",
            object_type="blob",
            sha="9" * 40,
        ),
    ) if failure == "out_of_scope_mode" else ()
    _stub_completion_github(monkeypatch, extra_current=extra)
    if failure == "inconclusive":
        async def inconclusive(*_args, **_kwargs):
            raise GithubClientResponseError("truncated")

        monkeypatch.setattr(github_client, "get_recursive_tree", inconclusive)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_completion_report(item),
    )

    assert refused.status_code == 409
    assert refused.json()["detail"] == detail
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "dispatched"
    assert revision.status == "active"


def _diagnostic_completion_report(item):
    return {
        "work_item_id": item.id,
        "status": "diagnostic_completed",
        "lease_token": "lease-secret",
        "revision": 1,
        "dispatch_nonce": item.dispatch_nonce,
        "current_head_sha": "d" * 40,
        "summary": "Captured the hosted crash evidence and restored the tree",
        "evidence": {"run_url": "https://example.test/runs/42"},
    }


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_completion_requires_exact_restored_tree_and_preserves_history(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    item.attempt_phase = "diagnostic"
    item.retry_count = 5
    item.last_verified_sha = "product-head"
    item.diagnostic_retry_count = 1
    item.diagnostic_last_verified_sha = "diagnostic-head"
    revision.phase = "diagnostic"
    revision.originating_escalation_reason = "retry_count_exhausted"
    revision.evidence = {
        "version": 1,
        "diagnostic_observations": {
            "diagnostic-head": {"state": "red", "head_sha": "diagnostic-head"}
        },
    }
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}}

    async def get_commit_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="b" * 40)

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    completed = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )
    replay = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert completed.status_code == 200, completed.text
    assert replay.status_code == 200, replay.text
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert item.attempt_phase == "implementation"
    assert item.active_scope_revision == 0
    assert item.retry_count == 5
    assert item.last_verified_sha == "product-head"
    assert item.diagnostic_retry_count == 1
    assert item.diagnostic_last_verified_sha == "diagnostic-head"
    assert revision.status == "completed"
    assert revision.result_summary == (
        "Captured the hosted crash evidence and restored the tree"
    )
    assert revision.evidence["diagnostic_observations"]["diagnostic-head"]["state"] == "red"
    assert revision.evidence["diagnostic_completion"] == {
        "run_url": "https://example.test/runs/42"
    }
    assert revision.completed_at is not None
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "lease-secret"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_exhausted_diagnostic_can_complete_mandatory_exact_restoration(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    preserved = (
        item.pr_number,
        item.owner_slot_id,
        item.dispatch_nonce,
        item.dispatch_head_ref,
        item.retry_count,
        workspace.id,
        workspace.leased_item_id,
        workspace.lease_token,
    )
    item.dispatch_status = "escalated"
    item.escalation_reason = "continuation_budget_exhausted"
    item.attempt_phase = "diagnostic"
    item.diagnostic_retry_count = 1
    item.diagnostic_last_verified_sha = "d" * 40
    revision.phase = "diagnostic"
    revision.status = "exhausted"
    revision.failed_head_count = 1
    revision.last_failed_head_sha = "d" * 40
    revision.originating_escalation_reason = "retry_count_exhausted"
    revision.evidence = {
        "version": 1,
        "diagnostic_observations": {
            "d" * 40: {"state": "red", "head_sha": "d" * 40}
        },
    }
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}}

    async def get_commit_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="b" * 40)

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    completed = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )
    replay = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert completed.status_code == 200, completed.text
    assert replay.status_code == 200, replay.text
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert item.attempt_phase == "implementation"
    assert item.active_scope_revision == 0
    assert item.retry_count == preserved[4]
    assert item.diagnostic_retry_count == 1
    assert revision.status == "completed"
    assert revision.failed_head_count == 1
    assert revision.result_summary == (
        "Captured the hosted crash evidence and restored the tree"
    )
    assert revision.evidence["diagnostic_completion"] == {
        "run_url": "https://example.test/runs/42"
    }
    assert (
        item.pr_number,
        item.owner_slot_id,
        item.dispatch_nonce,
        item.dispatch_head_ref,
        item.retry_count,
        workspace.id,
        workspace.leased_item_id,
        workspace.lease_token,
    ) == preserved
    notices = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key == f"github-diagnostic:{revision.id}:completed"
            )
        )
    ).scalars().all()
    assert len(notices) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_exhausted_diagnostic_completion_rejects_non_budget_contexts(tmp_path_factory):
    for invalid_state in ['wrong_reason', 'not_current', 'wrong_item_status']:
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_exhausted_diagnostic_completion_rejects_non_budget_contexts(
                client, db, tmp_path, monkeypatch, invalid_state,
            )


async def _assert_exhausted_diagnostic_completion_rejects_non_budget_contexts(
    client, db, tmp_path, monkeypatch, invalid_state
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    item.dispatch_status = "escalated"
    item.escalation_reason = "continuation_budget_exhausted"
    item.attempt_phase = "diagnostic"
    revision.phase = "diagnostic"
    revision.status = "exhausted"
    if invalid_state == "wrong_reason":
        item.escalation_reason = "retry_count_exhausted"
    elif invalid_state == "not_current":
        item.active_scope_revision = 2
    else:
        item.dispatch_status = "ready_for_review"
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}}

    async def get_commit_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="b" * 40)

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert refused.status_code == 409
    assert refused.json()["detail"] == "stale_continuation_context"
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert revision.status == "exhausted"
    assert revision.completed_at is None
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "lease-secret"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_completion_rejects_tree_mismatch_and_missing_evidence(
    client, db, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, _workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    item.attempt_phase = "diagnostic"
    revision.phase = "diagnostic"
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}}

    async def get_commit_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="f" * 40)

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", get_commit_snapshot)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    missing_evidence = _diagnostic_completion_report(item)
    missing_evidence["evidence"] = {}
    refused_missing = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=missing_evidence,
    )
    refused_tree = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert refused_missing.status_code == 400
    assert refused_missing.json()["detail"] == "evidence_required"
    assert refused_tree.status_code == 409
    assert refused_tree.json()["detail"] == "diagnostic_tree_not_restored"
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "dispatched"
    assert item.attempt_phase == "diagnostic"
    assert item.active_scope_revision == 1
    assert revision.status == "active"
    assert revision.completed_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_completion_rechecks_pr_head_after_tree_snapshot(
    client,
    db,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    _scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    item.attempt_phase = "diagnostic"
    revision.phase = "diagnostic"
    await db.commit()
    pull_calls = 0

    async def moving_pull(*_args, **_kwargs):
        nonlocal pull_calls
        pull_calls += 1
        sha = "d" * 40 if pull_calls == 1 else "e" * 40
        return {"state": "open", "head": {"sha": sha}}

    async def restored_snapshot(*_args, **_kwargs):
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="b" * 40)

    monkeypatch.setattr(github_client, "get_pull", moving_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", restored_snapshot)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert refused.status_code == 409
    assert refused.json()["detail"] == "continuation_head_changed"
    assert pull_calls == 2
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert item.dispatch_status == "dispatched"
    assert item.attempt_phase == "diagnostic"
    assert item.active_scope_revision == 1
    assert revision.status == "active"
    assert revision.completed_at is None
    assert workspace.lease_token == "lease-secret"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_diagnostic_completion_does_not_overwrite_owner_handoff(
    client,
    db,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, revision, session = await _active_completion_context(
        db, tmp_path
    )
    item.attempt_phase = "diagnostic"
    revision.phase = "diagnostic"
    target = AgentTeamSlot(
        preset_id=scope.preset_id,
        position=2,
        display_name="Handoff Target",
        provider="codex-cli",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
    )
    db.add(target)
    await db.commit()
    target_id = target.id

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "head": {"sha": "d" * 40}}

    async def snapshot_then_handoff(*_args, **_kwargs):
        await db.execute(
            update(GithubWorkItem)
            .where(GithubWorkItem.id == item.id)
            .values(
                owner_slot_id=target_id,
                dispatch_status="escalated",
                escalation_reason="retry_count_exhausted",
                attempt_phase="implementation",
                status_note="Owner handoff requires a fresh revision.",
            )
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(GithubAttemptScopeRevision)
            .where(GithubAttemptScopeRevision.id == revision.id)
            .values(status="superseded")
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return GithubCommitSnapshot(sha="d" * 40, tree_sha="b" * 40)

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", snapshot_then_handoff)

    async def authenticated_session():
        return session

    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post(
        "/api/v1/agent-teams/dispatch-status",
        json=_diagnostic_completion_report(item),
    )

    assert refused.status_code == 409
    assert refused.json()["detail"] == "stale_continuation_context"
    await db.refresh(item)
    await db.refresh(revision)
    await db.refresh(workspace)
    assert item.owner_slot_id == target_id
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert item.attempt_phase == "implementation"
    assert item.active_scope_revision == 1
    assert item.status_note == "Owner handoff requires a fresh revision."
    assert revision.status == "superseded"
    assert revision.completed_at is None
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "lease-secret"


@pytest.mark.asyncio
async def test_list_workspaces_derives_all_lease_states(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "repo")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=1,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.flush()
    leased_at = datetime.utcnow() - timedelta(seconds=90)
    owner_contact = datetime.utcnow() - timedelta(seconds=20)
    reminded_at = datetime.utcnow() - timedelta(seconds=10)
    db.add_all(
        [
            GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "available")),
            GithubWorkspace(
                scope_id=scope.id,
                path=str(tmp_path / "leased"),
                leased_item_id=item.id,
                leased_at=leased_at,
                lease_token="lease-visible",
                lease_last_owner_contact_at=owner_contact,
                lease_release_reminded_at=reminded_at,
            ),
            GithubWorkspace(
                scope_id=scope.id,
                path=str(tmp_path / "disabled"),
                enabled=False,
            ),
            GithubWorkspace(
                scope_id=scope.id,
                path=str(tmp_path / "reserved"),
                dispatchable=False,
            ),
        ]
    )
    await db.commit()

    response = await client.get(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    rows = response.json()["workspaces"]
    assert [row["lease_state"] for row in rows] == [
        "available",
        "leased",
        "disabled",
        "disabled_for_dispatch",
    ]
    assert all("lease_token" not in row for row in rows)
    assert rows[0]["lease_last_owner_contact_at"] is None
    assert rows[0]["lease_release_reminded_at"] is None
    assert rows[0]["lease_age_seconds"] is None
    assert rows[1]["lease_last_owner_contact_at"] is not None
    assert rows[1]["lease_release_reminded_at"] is not None
    assert 89 <= rows[1]["lease_age_seconds"] < 120
    missing = await client.get(
        "/api/v1/agent-teams/github-scopes/999999/workspaces",
        headers=OPERATOR_HEADERS,
    )
    assert missing.status_code == 404


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_with_matching_acquisition(client, db, tmp_path, monkeypatch):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    item, workspace, leased_at = await _leased_workspace(db, scope, tmp_path / "ws")
    monkeypatch.setattr(github_workspace_service, "_runner", ApiGitRunner(repo_path))

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": leased_at.isoformat(),
            "reason": "owner is unavailable",
            "requested_by": "operator",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["released_item_id"] == item.id
    assert body["workspace"]["leased_item_id"] is None
    assert "lease_token" not in body["workspace"]
    await db.refresh(workspace)
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_reports_config_failure_without_clearing_lease(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    _, workspace, leased_at = await _leased_workspace(db, scope, tmp_path / "ws")
    (tmp_path / "ws").mkdir()

    async def fail_snapshot(_workspace):
        raise GithubWorkspaceConfigError("unreadable worktree config")

    monkeypatch.setattr(github_workspace_service, "_runner", ApiGitRunner(repo_path))
    monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", fail_snapshot)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": leased_at.isoformat(),
            "reason": "owner unavailable",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_config_failed"
    await db.refresh(workspace)
    assert workspace.leased_item_id is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_missing_worktree_clears_lease(client, db, tmp_path):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    _, workspace, leased_at = await _leased_workspace(
        db, scope, tmp_path / "deleted-worktree"
    )

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": leased_at.isoformat(),
            "reason": "worktree directory was removed",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    await db.refresh(workspace)
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_refusal_names_no_lease_token(
    client, db, tmp_path, monkeypatch
):
    """The old version asserted the 409 echoed both tokens; that was the leak."""
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    item, workspace, _ = await _leased_workspace(db, scope, tmp_path / "ws")
    item_id = item.id
    monkeypatch.setattr(github_workspace_service, "_runner", ApiGitRunner(repo_path))

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": "2020-01-01T00:00:00",
            "reason": "owner is unavailable",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "lease_changed"
    assert "lease-current" not in response.text
    await db.refresh(workspace)
    assert workspace.leased_item_id == item_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_reports_dirty_paths_and_proceeds(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    _, workspace, leased_at = await _leased_workspace(db, scope, tmp_path / "ws")
    runner = ApiGitRunner(repo_path)
    runner.status_output = " M src/foo.c\n?? scratch.txt\n"
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": leased_at.isoformat(),
            "reason": "discard abandoned changes",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["discarded_paths"] == " M src/foo.c\n?? scratch.txt"
    await db.refresh(workspace)
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_rejects_unleased_workspace(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "repo")
    workspace = GithubWorkspace(scope_id=scope.id, path=str(tmp_path / "ws"))
    db.add(workspace)
    await db.commit()

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": "2026-08-08T12:00:00",
            "reason": "nothing owns it",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_not_leased"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_reports_clean_unpushed_commits(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    _, workspace, leased_at = await _leased_workspace(db, scope, tmp_path / "ws")
    runner = ApiGitRunner(repo_path)
    runner.rev_count = "3"
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json={
            "force": True,
            "expected_leased_at": leased_at.isoformat(),
            "reason": "discard abandoned commits",
        },
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["discarded_paths"] is None
    assert response.json()["unpushed_commits"] == 3
    await db.refresh(workspace)
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_force_release_requires_reason_and_acquisition(tmp_path_factory):
    for body in (
        {'force': True, 'expected_leased_at': '2026-08-08T12:00:00'},
        {'force': True, 'reason': 'missing the acquisition'},
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, _):
            await _assert_force_release_requires_reason_and_acquisition(
                client, db, tmp_path, body,
            )


async def _assert_force_release_requires_reason_and_acquisition(client, db, tmp_path, body):
    _, scope = await _scope(db, tmp_path / "repo")
    _, workspace, _ = await _leased_workspace(db, scope, tmp_path / "ws")

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/"
        f"{workspace.id}/force-release",
        json=body,
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_workspace_provisions_and_honors_explicit_flags(
    client, db, tmp_path, monkeypatch, no_live_sessions
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    runner = ApiGitRunner(repo_path)
    monkeypatch.setattr(github_workspace_service, "_runner", runner)
    workspace_path = tmp_path / "ws"

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={
            "path": str(workspace_path),
            "kind": "worktree",
            "dispatchable": False,
            "enabled": False,
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["dispatchable"] is False
    assert body["enabled"] is False
    assert [
        "-C", str(repo_path), "worktree", "add", "--detach",
        str(workspace_path), "origin/HEAD",
    ] in runner.calls


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_create_primary_defaults_non_dispatchable_and_never_mutates_git(
    client, db, tmp_path, monkeypatch, no_live_sessions
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    runner = ApiGitRunner(repo_path)
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={"path": str(repo_path), "kind": "primary"},
    )

    assert response.status_code == 201
    assert response.json()["dispatchable"] is False
    assert all(call[2] == "rev-parse" for call in runner.calls)


@pytest.mark.asyncio
async def test_create_workspace_rejects_duplicate_before_git_mutation(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    missing_path = tmp_path / "missing-ws"
    db.add(GithubWorkspace(scope_id=scope.id, path=str(missing_path)))
    await db.commit()
    runner = ApiGitRunner(repo_path)
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={"path": str(missing_path), "kind": "worktree"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_path_registered"
    assert runner.calls == []


@pytest.mark.asyncio
async def test_create_workspace_rejects_invalid_kind(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "repo")
    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={"path": str(tmp_path / "ws"), "kind": "Primary"},
    )
    assert response.status_code == 400


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_create_workspace_rejects_path_outside_scope_checkout_parent(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "pool" / "repo"
    repo_path.parent.mkdir()
    _, scope = await _scope(db, repo_path)
    runner = ApiGitRunner(repo_path)
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={"path": str(tmp_path / "outside"), "kind": "worktree"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_path_outside_root"
    assert runner.calls == []


@pytest.mark.asyncio
async def test_create_workspace_failure_persists_no_row(
    client, db, tmp_path, monkeypatch
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    runner = ApiGitRunner(repo_path)
    runner.worktree_add_error = "stale worktree registration"
    monkeypatch.setattr(github_workspace_service, "_runner", runner)

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={"path": str(tmp_path / "ws"), "kind": "worktree"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_not_a_worktree"
    rows = (await db.execute(select(GithubWorkspace))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_create_workspace_conflicts_include_machine_code(tmp_path_factory):
    for block_code, path_kind, dispatchable in (
        ('workspace_is_primary', 'primary', True),
        ('workspace_dirty', 'linked', True),
        ('workspace_occupied', 'linked', True),
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_create_workspace_conflicts_include_machine_code(
                client, db, tmp_path, monkeypatch, block_code, path_kind, dispatchable,
            )


async def _assert_create_workspace_conflicts_include_machine_code(
    client,
    db,
    tmp_path,
    monkeypatch,
    block_code,
    path_kind,
    dispatchable,
):
    repo_path = tmp_path / "repo"
    _, scope = await _scope(db, repo_path)
    candidate = repo_path if path_kind == "primary" else tmp_path / "ws"
    if candidate != repo_path:
        candidate.mkdir()
        (candidate / "tracked").write_text("x")
    runner = ApiGitRunner(repo_path)
    if block_code == "workspace_dirty":
        runner.status_output = "?? untracked\n"
    monkeypatch.setattr(github_workspace_service, "_runner", runner)
    sessions = (
        [{"cwd": str(candidate), "tmux_target": "deck:0.0"}]
        if block_code == "workspace_occupied"
        else []
    )
    monkeypatch.setattr(
        "app.services.github_workspace_service.discover_agent_sessions",
        lambda: sessions,
    )

    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces",
        headers=OPERATOR_HEADERS,
        json={
            "path": str(candidate),
            "kind": "worktree",
            "dispatchable": dispatchable,
        },
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["block_code"] == block_code
    assert isinstance(detail["message"], str)


@pytest.mark.asyncio
async def test_reprobe_reenables_only_after_success(client, db, tmp_path, monkeypatch):
    _, scope = await _scope(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        enabled=False,
        provision_error="old",
    )
    db.add(workspace)
    await db.commit()

    async def succeeds(*_args):
        return None

    monkeypatch.setattr(github_workspace_service, "reset_workspace", succeeds)
    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/{workspace.id}/reprobe",
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert response.json()["provision_error"] is None


@pytest.mark.asyncio
async def test_reprobe_failure_stays_disabled_with_block_code(
    client, db, tmp_path, monkeypatch
):
    _, scope = await _scope(db, tmp_path / "repo")
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        enabled=False,
    )
    db.add(workspace)
    await db.commit()

    async def fails(_db, _scope, target):
        target.enabled = False
        target.provision_error = "still broken"
        raise GithubWorkspaceResetError("still broken", transient=False)

    monkeypatch.setattr(github_workspace_service, "reset_workspace", fails)
    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/{workspace.id}/reprobe",
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["detail"]["block_code"] == "workspace_reset_failed"
    assert workspace.enabled is False


@pytest.mark.asyncio
async def test_reprobe_guard_runs_before_reset(tmp_path_factory):
    for guard in ['leased', 'primary']:
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_reprobe_guard_runs_before_reset(
                client, db, tmp_path, monkeypatch, guard,
            )


async def _assert_reprobe_guard_runs_before_reset(client, db, tmp_path, monkeypatch, guard):
    _, scope = await _scope(db, tmp_path / "repo")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=2,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        kind="primary" if guard == "primary" else "worktree",
        leased_item_id=item.id if guard == "leased" else None,
        enabled=False,
    )
    db.add(workspace)
    await db.commit()
    called = False

    async def should_not_run(*_args):
        nonlocal called
        called = True

    monkeypatch.setattr(github_workspace_service, "reset_workspace", should_not_run)
    response = await client.post(
        f"/api/v1/agent-teams/github-scopes/{scope.id}/workspaces/{workspace.id}/reprobe",
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    if guard == "leased":
        assert response.json()["detail"]["block_code"] == "workspace_leased"
    assert called is False


@pytest.mark.asyncio
async def test_abandon_changes_status_but_retains_workspace(client, db, tmp_path, monkeypatch):
    _, scope = await _scope(db, tmp_path / "repo")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=3,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="ready_for_review",
        pr_number=42,
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=item.id,
    )
    db.add(workspace)
    await db.commit()
    monkeypatch.setattr(
        "app.services.github_dispatch_service.GithubDispatchService._send_escalation_broadcast",
        lambda *_args, **_kwargs: _async_none(),
    )

    response = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/abandon",
        json={"reason": "PR will not proceed"},
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["dispatch_status"] == "escalated"
    assert response.json()["escalation_reason"] == "abandoned_by_operator"
    assert workspace.leased_item_id == item.id


async def _async_none():
    return None


@pytest.mark.asyncio
async def test_abandon_terminal_item_returns_machine_code(client, db, tmp_path):
    _, scope = await _scope(db, tmp_path / "repo")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=4,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="merged",
    )
    db.add(item)
    await db.commit()

    response = await client.post(
        f"/api/v1/agent-teams/github-work-items/{item.id}/abandon",
        headers=OPERATOR_HEADERS,
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["block_code"] == "work_item_not_abandonable"
    assert "message" in detail


@pytest.mark.asyncio
async def test_work_item_feed_outer_joins_workspace_path(client, db, tmp_path):
    preset, scope = await _scope(db, tmp_path / "repo")
    leased = GithubWorkItem(
        scope_id=scope.id,
        issue_number=5,
        issue_title="leased",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    unleased = GithubWorkItem(
        scope_id=scope.id,
        issue_number=6,
        issue_title="unleased",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add_all([leased, unleased])
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path=str(tmp_path / "ws"),
        leased_item_id=leased.id,
    )
    db.add(workspace)
    await db.commit()

    response = await client.get(
        f"/api/v1/agent-teams/presets/{preset.id}/github-work-items"
    )

    assert response.status_code == 200
    rows = {row["issue_number"]: row for row in response.json()["items"]}
    assert rows[5]["workspace_path"] == str(tmp_path / "ws")
    assert rows[6]["workspace_path"] is None


async def _accepted_import_context(db, tmp_path, monkeypatch):
    scope, item, workspace, revision, session = await _active_completion_context(db, tmp_path)
    item.delivery_policy = {"required_checks": [{"name": "Tests", "app_slug": "github-actions"}]}
    item.delivery_policy_revision = 2
    item.retry_count = 3
    leader = await db.scalar(select(MailTeamMember).where(MailTeamMember.id != revision.owner_member_id))
    approval = GithubApprovalRequest(
        work_item_id=item.id, request_kind="continuation", dispatch_nonce=item.dispatch_nonce,
        approval_round=item.approval_round_count, owner_member_id=revision.owner_member_id,
        leader_member_id=leader.id, scope_revision_id=revision.id,
        request_fingerprint="accepted-import-fixture", status="approved",
    )
    db.add(approval)
    await db.flush()
    revision.approval_request_id = approval.id
    await db.commit()
    scope.base_ref = item.dispatch_base_ref  # one real branch for the scope, the item and the PR (#1030)
    await db.commit()
    imported = GithubTreeEntry("scripts/run.sh", "100755", "blob", "9" * 40)
    _stub_completion_github(monkeypatch, extra_current=(imported,))
    base = {"ref": scope.base_ref.removeprefix("origin/"), "sha": "9" * 40,
            "repo": {"full_name": scope.repo_owner + "/" + scope.repo_name}}

    async def get_pull(_owner, _repo, number, **_kwargs):
        if number == 999:
            return {"number": 999, "merged": True, "head": {"sha": "8" * 40},
                    "merge_commit_sha": "7" * 40, "base": base}
        return {"number": item.pr_number, "state": "open", "merged_at": None, "draft": False, "base": base,
                "head": {"sha": "d" * 40, "ref": item.dispatch_head_ref, "repo": base["repo"]}}

    async def snapshot(_owner, _repo, head, **_kwargs):
        return GithubCommitSnapshot(head, "b" * 40 if head == "a" * 40 else "e" * 40)

    async def ancestor(*_args, **_kwargs):
        return True

    async def checks(*_args, **_kwargs):
        return [{"name": "Tests", "head_sha": "8" * 40, "app": {"slug": "github-actions"},
                 "status": "completed", "conclusion": "success"}]

    async def token(*_args, **_kwargs):
        return "synthetic-read-token"

    monkeypatch.setattr(github_client, "get_pull", get_pull)
    monkeypatch.setattr(github_client, "get_commit_snapshot", snapshot)
    monkeypatch.setattr(github_client, "is_commit_ancestor", ancestor)
    monkeypatch.setattr(github_client, "list_check_runs_for_ref", checks)
    monkeypatch.setattr(github_approval_service, "github_read_token", token)
    request = {
        "operation_id": "accepted-observer-import", "expected_dispatch_nonce": item.dispatch_nonce,
        "expected_scope_revision": revision.revision, "expected_baseline_head": "a" * 40,
        "expected_head": "d" * 40, "accepted_pull_number": 999,
        "accepted_source_sha": "8" * 40, "accepted_merge_sha": "7" * 40,
        "paths": [imported.path],
    }
    return scope, item, workspace, revision, session, request


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_import_preserves_authority_and_allows_normal_completion(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, workspace, revision, session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    original = (revision.baseline_head_sha, revision.baseline_tree_sha, list(revision.allowed_paths),
                list(revision.allowed_commands), revision.approval_request_id, revision.acknowledged_at,
                item.retry_count, revision.failed_head_count, item.delivery_policy_revision,
                workspace.lease_token, workspace.leased_item_id)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    recorded = await client.post(url, json=request, headers=OPERATOR_HEADERS)
    replay = await client.post(url, json=request, headers=OPERATOR_HEADERS)
    assert recorded.status_code == 200, recorded.text
    assert replay.status_code == 200 and replay.json()["status"] == "already_recorded"
    await db.refresh(revision); await db.refresh(item); await db.refresh(workspace)
    assert (revision.baseline_head_sha, revision.baseline_tree_sha, revision.allowed_paths,
            revision.allowed_commands, revision.approval_request_id, revision.acknowledged_at,
            item.retry_count, revision.failed_head_count, item.delivery_policy_revision,
            workspace.lease_token, workspace.leased_item_id) == original
    assert item.dispatch_status == "dispatched" and revision.status == "active"
    history = await client.get(url, headers=OPERATOR_HEADERS)
    assert history.status_code == 200 and history.headers["cache-control"] == "no-store"
    assert history.json()["imports"][0]["paths"] == ["scripts/run.sh"]
    assert "context_sha256" not in history.text and "lease-secret" not in history.text

    async def unexpected_merge_lookup(*_args, **_kwargs):
        pytest.fail("a matching manual import should not require automatic merge provenance")

    monkeypatch.setattr(github_client, "_read_test_evidence_json", unexpected_merge_lookup)
    item.dispatch_base_ref = None  # Older items can still complete with a recorded manual import.
    item.dispatch_head_ref = "fix/dispatch"
    await db.commit()
    async def authenticated_session(): return session
    app.dependency_overrides[mail_session] = authenticated_session
    report_url = "/api/v1/agent-teams/dispatch-status"
    pull = await github_client.get_pull(scope.repo_owner, scope.repo_name, item.pr_number)
    pull["base"]["ref"] = "other"
    refused = await client.post(report_url, json=_completion_report(item))
    assert refused.status_code == 409 and refused.json()["detail"] == "continuation_diff_inconclusive"
    pull["base"]["ref"] = scope.base_ref.removeprefix("origin/")
    submitted = await client.post(report_url, json=_completion_report(item))
    assert submitted.status_code == 200, submitted.text
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "verifying" and revision.status == "submitted"
    assert item.retry_count == 3 and revision.failed_head_count == 0
    assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == 1
    assert item.dispatch_base_ref == revision.submitted_base_ref == scope.base_ref.removeprefix("origin/")
    monkeypatch.setattr(github_client, "list_check_runs_for_ref", AsyncMock(return_value=[
        {"head_sha": "d" * 40, "name": "Tests", "app": {"slug": "github-actions"},
         "status": "completed", "conclusion": "success"},
    ]))
    monkeypatch.setattr(github_verification_service, "_process_review_item", AsyncMock())
    await github_verification_service._verify_item(db, scope, item, github_client, revision=revision)
    assert item.dispatch_status == "ready_for_review" and revision.status == "completed", item.status_note
    assert item.retry_count == 3 and revision.failed_head_count == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_import_never_allows_changed_or_unregistered_outside_file(tmp_path_factory):
    for change in ['blob', 'mode', 'deleted', 'foreign_merge', 'unregistered']:
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_import_never_allows_changed_or_unregistered_outside_file(
                client, db, tmp_path, monkeypatch, change,
            )


async def _assert_import_never_allows_changed_or_unregistered_outside_file(client, db, tmp_path, monkeypatch, change):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, _workspace, revision, session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    if change != "unregistered":
        response = await client.post(url, json=request, headers=OPERATOR_HEADERS)
        assert response.status_code == 200, response.text
    if change == "foreign_merge":
        async def not_ancestor(*_args, **_kwargs): return False
        monkeypatch.setattr(github_client, "is_commit_ancestor", not_ancestor)
    elif change in {"blob", "mode", "deleted"}:
        original_tree = github_client.get_recursive_tree
        async def changed_tree(*args, **kwargs):
            values = await original_tree(*args, **kwargs)
            if args[2] != "b" * 40:
                if change == "deleted": values.pop("scripts/run.sh", None)
                else: values["scripts/run.sh"] = GithubTreeEntry("scripts/run.sh",
                    "120000" if change == "mode" else "100755", "blob",
                    "6" * 40 if change == "blob" else "9" * 40)
            return values
        monkeypatch.setattr(github_client, "get_recursive_tree", changed_tree)
    async def authenticated_session(): return session
    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post("/api/v1/agent-teams/dispatch-status", json=_completion_report(item))
    assert refused.status_code == 409 and refused.json()["detail"] == "continuation_paths_out_of_scope"
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and revision.status == "active"
    assert item.retry_count == 3 and revision.failed_head_count == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_source_import_registration_refuses_without_proof_or_current_authority(tmp_path_factory):
    for problem in (
        'unauthenticated',
        'nonce',
        'baseline',
        'paths',
        'CI',
        'ancestry',
        'replay',
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_source_import_registration_refuses_without_proof_or_current_authority(
                client, db, tmp_path, monkeypatch, problem,
            )


async def _assert_source_import_registration_refuses_without_proof_or_current_authority(client, db, tmp_path, monkeypatch, problem):
    scope, item, _workspace, revision, _session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    if problem == "nonce": request["expected_dispatch_nonce"] = "stale-nonce"
    elif problem == "baseline": request["expected_baseline_head"] = "f" * 40
    elif problem == "paths": request["paths"] = ["src/example.py"]
    elif problem == "CI":
        async def missing_checks(*_args, **_kwargs): return []
        monkeypatch.setattr(github_client, "list_check_runs_for_ref", missing_checks)
    elif problem == "ancestry":
        async def not_ancestor(*_args, **_kwargs): return False
        monkeypatch.setattr(github_client, "is_commit_ancestor", not_ancestor)
    elif problem == "replay":
        first = await client.post(url, json=request, headers=OPERATOR_HEADERS)
        assert first.status_code == 200, first.text
        request["accepted_source_sha"] = "6" * 40
    refused = await client.post(url, json=request, headers={} if problem == "unauthenticated" else OPERATOR_HEADERS)
    assert refused.status_code == (401 if problem == "unauthenticated" else 409), refused.text
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and revision.status == "active"
    assert item.retry_count == 3 and revision.failed_head_count == 0
    assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == (1 if problem == "replay" else 0)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_source_import_refuses_foreign_malformed_or_incomplete_evidence(tmp_path_factory):
    for problem in (
        'accepted_base',
        'accepted_repo',
        'accepted_source',
        'accepted_unmerged',
        'accepted_null_head',
        'accepted_null_repo',
        'current_number',
        'current_null_base',
        'tree_incomplete',
        'confirmed_head',
        'CI_pending',
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_source_import_refuses_foreign_malformed_or_incomplete_evidence(
                client, db, tmp_path, monkeypatch, problem,
            )


async def _assert_source_import_refuses_foreign_malformed_or_incomplete_evidence(client, db, tmp_path, monkeypatch, problem):
    scope, item, _workspace, revision, _session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    original = github_client.get_pull
    count = 0
    async def changed_pull(owner, repo, number, **kwargs):
        nonlocal count
        from copy import deepcopy
        value = deepcopy(await original(owner, repo, number, **kwargs))
        if number == 999:
            if problem == "accepted_base": value["base"]["ref"] = "foreign"
            elif problem == "accepted_repo": value["base"]["repo"]["full_name"] = "foreign/repo"
            elif problem == "accepted_source": value["head"]["sha"] = "f" * 40
            elif problem == "accepted_unmerged": value["merged"] = False
            elif problem == "accepted_null_head": value["head"] = None
            elif problem == "accepted_null_repo": value["base"]["repo"] = None
        else:
            count += 1
            if problem == "current_number": value["number"] = 9999
            elif problem == "current_null_base": value["base"] = None
            elif problem == "confirmed_head" and count == 2: value["head"]["sha"] = "f" * 40
        return value
    monkeypatch.setattr(github_client, "get_pull", changed_pull)
    if problem == "tree_incomplete":
        async def incomplete(*_args, **_kwargs): raise GithubClientResponseError("Truncated tree")
        monkeypatch.setattr(github_client, "get_recursive_tree", incomplete)
    elif problem == "CI_pending":
        async def pending(*_args, **_kwargs):
            return [{"name": "Tests", "head_sha": "8" * 40, "app": {"slug": "github-actions"},
                     "status": "in_progress", "conclusion": None}]
        monkeypatch.setattr(github_client, "list_check_runs_for_ref", pending)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    refused = await client.post(url, json=request, headers=OPERATOR_HEADERS)
    assert refused.status_code == 409, refused.text
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and item.retry_count == 3
    assert revision.status == "active" and revision.failed_head_count == 0
    assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_source_import_registration_refuses_late_authority_change(tmp_path_factory):
    for change in (
        'nonce',
        'policy',
        'scope',
        'workspace',
        'revision',
        'approval',
        'ACK',
        'capacity',
    ):
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_source_import_registration_refuses_late_authority_change(
                client, db, tmp_path, monkeypatch, change,
            )


async def _assert_source_import_registration_refuses_late_authority_change(client, db, tmp_path, monkeypatch, change):
    scope, item, workspace, revision, _session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    original = github_client.get_pull
    count = 0
    async def changed_pull(owner, repo, number, **kwargs):
        nonlocal count
        value = await original(owner, repo, number, **kwargs)
        if number != 999:
            count += 1
            if count == 2:
                if change == "nonce": query = update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(dispatch_nonce="changed")
                elif change == "policy": query = update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(delivery_policy_revision=99)
                elif change == "scope": query = update(TeamGithubScope).where(TeamGithubScope.id == scope.id).values(base_ref="origin/other")
                elif change == "workspace": query = update(GithubWorkspace).where(GithubWorkspace.id == workspace.id).values(path="/other")
                elif change == "revision": query = update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id).values(allowed_paths=["other.py"])
                elif change == "approval": query = update(GithubApprovalRequest).where(GithubApprovalRequest.id == revision.approval_request_id).values(owner_member_id=999)
                elif change == "ACK": query = update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id).values(acknowledged_at=None)
                else:
                    from app.services.accepted_source_imports import source_import_context
                    context = source_import_context(item, revision, workspace, scope)
                    for i in range(64):
                        db.add(GithubAcceptedSourceImport(operation_id=f"capacity-{i}", work_item_id=item.id,
                            scope_revision_id=revision.id, context_sha256=context, request_sha256="0" * 64,
                            accepted_repository="owner/repo", accepted_pull_number=1, accepted_source_sha="8" * 40,
                            accepted_merge_sha="7" * 40, observed_head_sha="d" * 40, path_snapshots={}))
                    await db.flush()
                    return value
                await db.execute(query.execution_options(synchronize_session=False))
        return value
    monkeypatch.setattr(github_client, "get_pull", changed_pull)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    refused = await client.post(url, json=request, headers=OPERATOR_HEADERS)
    assert refused.status_code == 409 and refused.json()["detail"] == "source_import_context_changed"
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and item.retry_count == 3
    assert revision.status == "active" and revision.failed_head_count == 0
    assert await db.scalar(select(func.count(GithubAcceptedSourceImport.id))) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_source_import_completion_keeps_context_and_ancestry_guards(tmp_path_factory):
    for problem in ['stale_context', 'late_scope', 'inconclusive']:
        async with _workspace_case(tmp_path_factory) as (client, db, tmp_path, monkeypatch):
            await _assert_source_import_completion_keeps_context_and_ancestry_guards(
                client, db, tmp_path, monkeypatch, problem,
            )


async def _assert_source_import_completion_keeps_context_and_ancestry_guards(client, db, tmp_path, monkeypatch, problem):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    scope, item, _workspace, revision, session, request = await _accepted_import_context(db, tmp_path, monkeypatch)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/accepted-source-imports"
    response = await client.post(url, json=request, headers=OPERATOR_HEADERS)
    assert response.status_code == 200, response.text
    if problem == "stale_context":
        item.delivery_policy_revision += 1
        await db.commit()
    else:
        async def changed_ancestry(*_args, **_kwargs):
            if problem == "inconclusive": raise GithubClientResponseError("Incomplete comparison")
            await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope.id)
                .values(base_ref="origin/other").execution_options(synchronize_session=False))
            return True
        monkeypatch.setattr(github_client, "is_commit_ancestor", changed_ancestry)
    async def authenticated_session(): return session
    app.dependency_overrides[mail_session] = authenticated_session
    refused = await client.post("/api/v1/agent-teams/dispatch-status", json=_completion_report(item))
    expected = {"stale_context": "continuation_paths_out_of_scope", "late_scope": "stale_continuation_context",
                "inconclusive": "continuation_import_inconclusive"}[problem]
    assert refused.status_code == 409 and refused.json()["detail"] == expected, refused.text
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and item.retry_count == 3
    assert revision.status == "active" and revision.failed_head_count == 0
