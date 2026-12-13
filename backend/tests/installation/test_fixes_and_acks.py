"""Installation fixes through the mounted guards and an isolated audit store."""
from datetime import UTC, datetime
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.api.v1 import agent_teams
from app.config import settings
from app.models.database import AgentTeamPreset, FactoryAuditEvent, TeamGithubScope
from app.models.schemas import GithubWorkspaceReadiness, GithubWorkspaceReadinessResponse
from app.services import github_workspace_readiness
from app.services.github_client import GithubClient
from app.services.installation import engine, runner
from app.services.installation.checks import git_github
from app.services.installation.layout import InstallationLayout, LayoutResult
from tests.users.test_read_authority import read_client  # noqa: F401
from tests.users.test_user_sessions import issue_session, signin_config  # noqa: F401
from tests.users.test_users_api import OPERATOR, refusal, user_store  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
CHECKS = "/api/v1/installation/checks"
FIXES = "/api/v1/installation/fixes"
REFRESH = f"{FIXES}/refresh_checks"
CONFIRM = {"confirm": "FIX"}


async def fix_events(store):
    async with store() as db:
        return (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "installation_fix"
        ))).all()


@pytest.fixture
def isolated_check_runner(user_store, monkeypatch, tmp_path):
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="controller", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    instance = runner.InstallationRunner()
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(engine, "check_cache", engine.CheckCache(60, datetime.now(UTC)))
    monkeypatch.setattr(runner, "installation_runner", instance)
    monkeypatch.setattr(runner, "load_layout", lambda: LayoutResult(layout, "derived", None, []))
    monkeypatch.setattr(runner, "AsyncSessionLocal", user_store)
    return instance


async def check_scopes(store, **repositories):
    async with store.begin() as db:
        team = AgentTeamPreset(name="Installation fix fixture")
        db.add(team)
        await db.flush()
        scopes = {
            name: TeamGithubScope(
                preset_id=team.id, repo_owner="test", repo_name=name, repo_path=f"/fixture/{name}",
                enabled=True, **options,
            )
            for name, options in repositories.items()
        }
        db.add_all(scopes.values())
        await db.flush()
        return {name: scope.id for name, scope in scopes.items()}


async def test_emitted_refresh_fix_rechecks_a_corrected_github_observation(
    read_client, user_store, isolated_check_runner, monkeypatch,
):
    github_responses = {
        "denied": (403, {"message": "synthetic access refusal"}),
        "unauthorized": (401, {}),
        "invalid_request": (422, {}),
        "malformed": (200, []),
        "unavailable": (503, {}),
    }
    scopes = await check_scopes(
        user_store, retry={"github_auth_mode": "ambient"},
        unmeasurable={"github_auth_mode": "app"},
        **{name: {} for name in github_responses},
    )
    user_id, _, admin = await issue_session(user_store, "emitted-refresh-admin", role="admin")
    observation_available = False
    reads = []

    def observe(request):
        reads.append(request.url.path)
        if request.url.path == "/repos/test/retry":
            if not observation_available:
                raise httpx.ReadTimeout("synthetic read timeout", request=request)
            return httpx.Response(200, json={"permissions": {"admin": False}})
        repository = request.url.path.removeprefix("/repos/test/")
        status, body = github_responses[repository]
        return httpx.Response(status, json=body)

    expected_reads = sorted(f"/repos/test/{name}" for name in ("retry", *github_responses))
    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(observe),
    ) as github:
        monkeypatch.setattr(git_github, "github_client", lambda _token: GithubClient(http=github, token="fixture"))
        monkeypatch.setattr(runner, "run_checks", partial(engine.run_checks, ids={"github.agent_token_rights"}))
        assert await isolated_check_runner.refresh() is not None
        response = await read_client.get(CHECKS, headers=admin)
        assert response.status_code == 200
        rows = {row["subject"]: row for row in response.json()["results"]}
        retry = rows[f"scope:{scopes['retry']}"]
        denied = rows[f"scope:{scopes['denied']}"]
        unmeasurable = rows[f"scope:{scopes['unmeasurable']}"]
        assert retry["state"] == "unknown"
        assert denied["state"] == "fail"
        assert (denied["fix"]["kind"], denied["fix"]["action_id"]) == ("info", None)
        assert "read access" in denied["fix"]["text"]
        assert unmeasurable["state"] == "unknown" and unmeasurable["fix"] is None
        for repository, evidence in (
            ("unauthorized", {"reason": "http_401"}),
            ("invalid_request", {"reason": "http_422"}),
            ("malformed", {"error": "GithubClientResponseError"}),
        ):
            row = rows[f"scope:{scopes[repository]}"]
            assert (row["state"], row["evidence"], row["fix"]) == ("unknown", evidence, None)
        unavailable = rows[f"scope:{scopes['unavailable']}"]
        assert unavailable["state"] == "unknown" and unavailable["evidence"] == {"reason": "http_503"}
        assert (unavailable["fix"]["kind"], unavailable["fix"]["action_id"]) == ("action", "refresh_checks")
        fix = retry["fix"]
        assert fix is not None
        assert (fix["kind"], fix["action_id"]) == ("action", "refresh_checks")
        url = f"{FIXES}/{fix['action_id']}"

        preview = await read_client.get(url, params={"preview": "1"}, headers=admin)
        assert preview.status_code == 200
        assert preview.json()["action_id"] == fix["action_id"] and preview.json()["scope_id"] is None
        assert sorted(reads) == expected_reads
        assert not await fix_events(user_store)

        observation_available = True
        applied = await read_client.post(url, headers=admin, json=CONFIRM)
        assert applied.status_code == 200
        assert applied.json()["action_id"] == fix["action_id"]
        refreshed = await read_client.get(CHECKS, headers=admin)
        assert refreshed.status_code == 200
        current = {row["subject"]: row for row in refreshed.json()["results"]}[retry["subject"]]
        assert (current["state"], current["fix"]) == ("pass", None)
        assert current in applied.json()["result"]["results"]
        assert sorted(reads) == sorted(expected_reads * 2)
        [event] = await fix_events(user_store)
        assert (event.source, event.scope_id, event.actor_user_id) == ("installation.refresh_checks", None, user_id)


@pytest.mark.parametrize(
    ("status", "headers", "message", "state", "evidence", "expected_fix"),
    [
        pytest.param(
            403, {"retry-after": "30", "x-ratelimit-remaining": "37"},
            "You have exceeded a secondary rate limit.",
            "unknown", {"reason": "rate_limited"}, ("action", "refresh_checks"), id="secondary-limit",
        ),
        pytest.param(
            403, {"x-ratelimit-remaining": "37"}, "You have exceeded a secondary rate limit.",
            "unknown", {"reason": "rate_limited"}, ("action", "refresh_checks"), id="secondary-limit-message-only",
        ),
        pytest.param(
            401, {"x-ratelimit-remaining": "0"}, "You have exceeded a secondary rate limit.",
            "unknown", {"reason": "http_401"}, None, id="credential-refusal",
        ),
        pytest.param(
            403, {"x-ratelimit-remaining": "37"}, "Forbidden",
            "fail", {"repository": "test/classification", "status": "403"}, ("info", None),
            id="ordinary-forbidden",
        ),
        pytest.param(
            404, {}, "You have exceeded a secondary rate limit.",
            "fail", {"repository": "test/classification", "status": "404"}, ("info", None),
            id="ordinary-not-found",
        ),
        pytest.param(
            429, {}, "Fixture response.", "unknown", {"reason": "rate_limited"}, ("action", "refresh_checks"),
            id="rate-limit",
        ),
    ],
)
async def test_retry_action_uses_shared_github_rate_limit_classification(
    status, headers, message, state, evidence, expected_fix, read_client, user_store, isolated_check_runner, monkeypatch,
):
    await check_scopes(user_store, classification={"github_auth_mode": "ambient"})
    _, _, admin = await issue_session(user_store, "classification-admin", role="admin")

    def observe(request):
        assert request.url.path == "/repos/test/classification"
        return httpx.Response(status, headers=headers, json={"message": message})

    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(observe),
    ) as github:
        monkeypatch.setattr(git_github, "github_client", lambda _token: GithubClient(http=github, token="fixture"))
        monkeypatch.setattr(runner, "run_checks", partial(engine.run_checks, ids={"github.agent_token_rights"}))
        assert await isolated_check_runner.refresh() is not None
        response = await read_client.get(CHECKS, headers=admin)

    assert response.status_code == 200
    [row] = response.json()["results"]
    assert (row["state"], row["evidence"]) == (state, evidence)
    fix = row["fix"]
    assert ((fix["kind"], fix["action_id"]) if fix else None) == expected_fix
    if state == "fail":
        assert "read access" in fix["text"]


async def test_emitted_workspace_fix_refreshes_after_a_repair(
    read_client, user_store, isolated_check_runner, monkeypatch, tmp_path,
):
    scopes = await check_scopes(user_store, sibling={}, selected={}, usable={})
    user_id, _, admin = await issue_session(user_store, "emitted-workspace-admin", role="admin")
    read_workspaces = github_workspace_readiness.read_workspace_readiness
    workspace_reads = []
    selected_repaired = False

    async def workspace_read(db, scope):
        workspace_reads.append(scope.id)
        if scope.id == scopes["usable"] or (scope.id == scopes["selected"] and selected_repaired):
            return GithubWorkspaceReadinessResponse(
                scope_id=scope.id, workspaces=[
                    GithubWorkspaceReadiness(workspace_id=1, path=str(tmp_path), kind="worktree", state="free"),
                ], waiting_items=[],
            )
        return await read_workspaces(db, scope)

    monkeypatch.setattr(github_workspace_readiness, "read_workspace_readiness", workspace_read)
    monkeypatch.setattr(runner, "run_checks", partial(engine.run_checks, ids={"scope.usable_workspace"}))
    assert await isolated_check_runner.refresh() is not None
    response = await read_client.get(CHECKS, headers=admin)
    assert response.status_code == 200
    rows = {row["subject"]: row for row in response.json()["results"]}
    selected_id = scopes["selected"]
    selected = rows[f"scope:{selected_id}"]
    sibling = rows[f"scope:{scopes['sibling']}"]
    usable = rows[f"scope:{scopes['usable']}"]
    assert selected["state"] == sibling["state"] == "fail"
    assert (usable["state"], usable["fix"]) == ("pass", None)
    fix = selected["fix"]
    assert fix is not None and sibling["fix"] is not None
    assert (fix["kind"], fix["action_id"]) == ("action", "refresh_checks")
    assert "Add or repair a dispatch workspace" in fix["text"]
    assert sibling["fix"] == fix
    url = f"{FIXES}/{fix['action_id']}"

    preview = await read_client.get(url, params={"preview": "1"}, headers=admin)
    assert preview.status_code == 200
    assert (preview.json()["action_id"], preview.json()["scope_id"]) == (fix["action_id"], None)
    assert sorted(workspace_reads) == sorted(scopes.values())
    assert not await fix_events(user_store)

    selected_repaired = True
    applied = await read_client.post(url, headers=admin, json=CONFIRM)
    assert applied.status_code == 200
    assert applied.json()["action_id"] == fix["action_id"]
    refreshed = await read_client.get(CHECKS, headers=admin)
    assert refreshed.status_code == 200
    current = {row["subject"]: row for row in refreshed.json()["results"]}
    repaired = current[selected["subject"]]
    assert (repaired["state"], repaired["fix"]) == ("pass", None)
    assert repaired in applied.json()["result"]["results"]
    assert (current[sibling["subject"]]["state"], current[sibling["subject"]]["fix"]) == ("fail", fix)
    assert (current[usable["subject"]]["state"], current[usable["subject"]]["fix"]) == ("pass", None)
    assert sorted(workspace_reads) == sorted(list(scopes.values()) * 2)
    [event] = await fix_events(user_store)
    assert (event.source, event.scope_id, event.actor_user_id) == ("installation.refresh_checks", None, user_id)


async def test_fix_preview_then_confirm_writes_audit(read_client, user_store, monkeypatch):
    refresh = AsyncMock(return_value=[])
    monkeypatch.setattr(runner.installation_runner, "refresh", refresh)
    user_id, _, admin = await issue_session(user_store, "fix-admin", role="admin")

    preview = await read_client.get(REFRESH, params={"preview": "1"}, headers=admin)
    assert preview.status_code == 200
    assert preview.json()["action_id"] == "refresh_checks"
    assert preview.json()["description"]
    refresh.assert_not_awaited()
    assert not await fix_events(user_store)

    applied = await read_client.post(REFRESH, headers=admin, json=CONFIRM)
    assert applied.status_code == 200
    assert applied.json()["result"] == {"results": []}
    refresh.assert_awaited_once_with()
    [event] = await fix_events(user_store)
    assert (event.source, event.scope_id) == ("installation.refresh_checks", None)
    assert (event.actor_user_id, event.actor_credential) == (user_id, "session")
    assert not event.before_values and not event.after_values


async def test_fix_audit_is_committed_before_unavailable_refresh(read_client, user_store, monkeypatch):
    user_id, _, admin = await issue_session(user_store, "refresh-audit-admin", role="admin")

    async def unavailable_refresh():
        # A separate session can see the audit only after the handler commits.
        events = await fix_events(user_store)
        assert len(events) == 1
        [event] = events
        assert (event.action_outcome, event.source) == ("accepted", "installation.refresh_checks")
        assert (event.actor_user_id, event.actor_credential) == (user_id, "session")
        return None

    monkeypatch.setattr(runner.installation_runner, "refresh", unavailable_refresh)
    response = await read_client.post(REFRESH, headers=admin, json=CONFIRM)
    assert refusal(response) == (503, "installation_checks_unknown")
    [event] = await fix_events(user_store)
    assert (event.action_outcome, event.actor_user_id) == ("accepted", user_id)


async def test_rerun_checks_only_the_selected_scope(read_client, user_store, monkeypatch):
    async with user_store.begin() as db:
        team = AgentTeamPreset(name="Fixture team")
        db.add(team)
        await db.flush()
        scope = TeamGithubScope(preset_id=team.id, repo_owner="test", repo_name="fixture", repo_path="/fixture")
        db.add(scope)
        await db.flush()
        scope_id = scope.id
    readiness = AsyncMock(return_value={"status": "blocked", "blockers": []})
    monkeypatch.setattr(agent_teams, "evaluate_activation_readiness", readiness)
    url = f"{FIXES}/rerun_activation_readiness:{scope_id}"

    preview = await read_client.get(url, params={"preview": "1"}, headers=OPERATOR)
    assert preview.status_code == 200
    assert preview.json()["scope_id"] == scope_id
    readiness.assert_not_awaited()

    applied = await read_client.post(url, headers=OPERATOR, json=CONFIRM)
    assert applied.status_code == 200
    assert applied.json()["result"] == readiness.return_value
    readiness.assert_awaited_once()
    assert readiness.await_args.args[0] == scope_id
    [event] = await fix_events(user_store)
    assert (event.source, event.scope_id) == ("installation.rerun_activation_readiness", scope_id)
    assert event.actor_credential == "emergency_key"


@pytest.mark.parametrize("name", ["unknown", "refresh_checks:1", "rerun_activation_readiness",
                                  "rerun_activation_readiness:999", "rerun_activation_readiness:9223372036854775808"])
async def test_fix_unknown_action_404(name, read_client, user_store):
    url = f"{FIXES}/{name}"
    assert (await read_client.get(url, headers=OPERATOR)).status_code == 404
    assert (await read_client.post(url, headers=OPERATOR, json=CONFIRM)).status_code == 404
    assert not await fix_events(user_store)


async def test_apply_requires_admin_and_confirmation(read_client, user_store, monkeypatch):
    refresh = AsyncMock(return_value=[])
    monkeypatch.setattr(runner.installation_runner, "refresh", refresh)
    _, _, member = await issue_session(user_store, "fix-member")
    assert refusal(await read_client.post(REFRESH, headers=member, json=CONFIRM)) == (403, "admin_required")
    assert refusal(await read_client.post(REFRESH, headers=OPERATOR, json={})) == (
        400, "director_confirmation_required",
    )
    refresh.assert_not_awaited()
    assert not await fix_events(user_store)


async def test_preview_requires_admin_with_signin_on(read_client, user_store):
    _, _, member = await issue_session(user_store, "preview-member")
    assert refusal(await read_client.get(REFRESH, headers=member)) == (403, "admin_required")


async def test_preview_requires_configured_key_with_signin_off(read_client, signin_config):
    signin_config.github_oauth_client_id = ""
    assert refusal(await read_client.get(REFRESH)) == (401, "operator_token_required")
    assert (await read_client.get(REFRESH, headers=OPERATOR)).status_code == 200


async def test_fixes_503_without_key(read_client, signin_config, monkeypatch):
    signin_config.github_oauth_client_id = ""
    monkeypatch.setattr(settings, "operator_token", "")
    assert refusal(await read_client.get(REFRESH)) == (503, "operator_token_unconfigured")
    assert refusal(await read_client.post(REFRESH, json=CONFIRM)) == (503, "operator_token_unconfigured")


async def test_checks_report_key_presence_only_to_an_authenticated_admin(
    read_client, user_store, signin_config, monkeypatch,
):
    _, _, admin = await issue_session(user_store, "checks-admin", role="admin")
    _, _, member = await issue_session(user_store, "checks-member")
    assert refusal(await read_client.get(CHECKS, headers=member)) == (403, "admin_required")
    assert (await read_client.get(CHECKS, headers=admin)).json()["operator_key_configured"] is True
    monkeypatch.setattr(settings, "operator_token", "")
    assert (await read_client.get(CHECKS, headers=admin)).json()["operator_key_configured"] is False
    signin_config.github_oauth_client_id = ""
    anonymous = await read_client.get(CHECKS)
    assert anonymous.status_code == 200
    assert "operator_key_configured" not in anonymous.json()
    monkeypatch.setattr(settings, "operator_token", next(iter(OPERATOR.values())))
    keyed = await read_client.get(CHECKS, headers=OPERATOR)
    assert keyed.json()["operator_key_configured"] is True
    assert next(iter(OPERATOR.values())) not in keyed.text
