"""Installation fixes through the mounted guards and an isolated audit store."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api.v1 import agent_teams
from app.config import settings
from app.models.database import AgentTeamPreset, FactoryAuditEvent, TeamGithubScope
from app.services.installation import runner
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
