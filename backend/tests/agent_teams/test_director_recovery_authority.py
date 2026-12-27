"""Director recovery authority with signed-in users and isolated work items."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api.v1 import deps, factory_maintenance
from app.models.database import FactoryAuditEvent, GithubWorkItem, GithubWorkspace, TeamDirector
from app.services import team_directors_service
from app.services.github_workspace_service import GithubWorkspaceConfigError, github_workspace_service
from app.services.principal import Principal
from tests.agent_teams.test_end_stopped_work_item import _body, _stopped
from tests.signin_required import required_signin as required_signin
from tests.users.test_read_authority import API, read_client as read_client
from tests.users.test_user_sessions import issue_session, signin_config as signin_config
from tests.users.test_users_api import user_store as user_store


pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]


@pytest.mark.parametrize("role,directorship", [
    ("member", "own"), ("admin", "none"), ("member", "foreign"), ("member", "none"),
])
async def test_end_stopped_authority(read_client, user_store, tmp_path, role, directorship):
    user_id, _, headers = await issue_session(user_store, "end-stopped-caller", role=role)
    async with user_store() as db:
        preset, _, item, workspace = await _stopped(db, tmp_path)
        team_id, item_id = preset.id, item.id
        await db.delete(workspace)
        if directorship == "own":
            db.add(TeamDirector(preset_id=team_id, user_id=user_id))
        elif directorship == "foreign":
            foreign, _, _, _ = await _stopped(db, tmp_path / "foreign")
            db.add(TeamDirector(preset_id=foreign.id, user_id=user_id))
        await db.commit()
    response = await read_client.post(
        f"{API}/agent-teams/presets/{team_id}/work-items/{item_id}/end-stopped",
        json=_body(item_id, "deferred"), headers=headers,
    )
    if role == "admin" or directorship == "own":
        assert response.status_code == 200, response.text
        async with user_store() as db:
            event = await db.scalar(select(FactoryAuditEvent).where(
                FactoryAuditEvent.event_kind == "stopped_work_item_ended",
                FactoryAuditEvent.item_id == item_id,
            ))
        assert event.actor_user_id == user_id and event.actor_reference == f"user:{user_id}"
    else:
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "not_team_director"


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="End-stopped must check the caller's team.")
async def test_end_stopped_team_guard_removal(read_client, user_store, tmp_path, monkeypatch):
    _, _, headers = await issue_session(user_store, "unrelated-caller")
    async with user_store() as db:
        preset, _, item, _ = await _stopped(db, tmp_path)
        team_id, item_id = preset.id, item.id
    end = AsyncMock(return_value={"status": "inert"})
    monkeypatch.setattr(factory_maintenance, "end_stopped_item", end)
    monkeypatch.setattr(deps, "_is_team_director", AsyncMock(return_value=True))
    response = await read_client.post(
        f"{API}/agent-teams/presets/{team_id}/work-items/{item_id}/end-stopped",
        json=_body(item_id, "deferred"), headers=headers,
    )
    if end.await_count != 1:
        pytest.fail("The inert handler did not run.")
    assert response.status_code == 403


async def end_stopped_during_director_removal(read_client, user_store, tmp_path, monkeypatch, *, remove_guard=False):
    caller_id, _, caller = await issue_session(user_store, "departing-director")
    admin_id, _, _ = await issue_session(user_store, "continuing-director", role="admin")
    async with user_store() as db:
        preset, _, item, workspace = await _stopped(db, tmp_path)
        team_id, item_id, workspace_id = preset.id, item.id, workspace.id
        db.add_all(TeamDirector(preset_id=team_id, user_id=user) for user in (caller_id, admin_id))
        await db.commit()

    checks = 0

    async def inspect_workspace(*_args):
        nonlocal checks
        checks += 1
        if checks == 1:
            async with user_store.begin() as db:
                await team_directors_service.remove_director(
                    db, Principal(admin_id, "admin", "session", "api"), team_id, caller_id,
                )

    revoke = AsyncMock(side_effect=GithubWorkspaceConfigError("Inert release boundary"))
    monkeypatch.setattr(github_workspace_service, "delegated_release_blocker", inspect_workspace)
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    if remove_guard:
        monkeypatch.setattr(factory_maintenance, "check_recovery_caller", AsyncMock())

    response = await read_client.post(
        f"{API}/agent-teams/presets/{team_id}/work-items/{item_id}/end-stopped",
        json=_body(item_id, "deferred"), headers=caller,
    )
    if checks == 0:
        pytest.fail("The request did not reach the workspace evidence check.")
    async with user_store() as db:
        assert (await db.get(GithubWorkItem, item_id)).dispatch_status == "escalated"
        assert (await db.get(GithubWorkspace, workspace_id)).leased_item_id == item_id
    return response, revoke


async def test_end_stopped_rechecks_directorship_before_workspace_release(read_client, user_store, tmp_path, monkeypatch):
    response, revoke = await end_stopped_during_director_removal(read_client, user_store, tmp_path, monkeypatch)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "not_team_director"
    revoke.assert_not_awaited()


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="End-stopped must recheck the caller before release.")
async def test_end_stopped_settlement_authority_removal(read_client, user_store, tmp_path, monkeypatch):
    response, revoke = await end_stopped_during_director_removal(
        read_client, user_store, tmp_path, monkeypatch, remove_guard=True,
    )
    if revoke.await_count != 1:
        pytest.fail("The inert release boundary was not reached.")
    assert response.status_code == 403


async def trace_end_stopped_policy_lock(read_client, user_store, tmp_path, monkeypatch, *, remove_lock=False):
    trace = []
    take_policy_lock = factory_maintenance.serialize_policy_write
    check_caller = factory_maintenance.check_recovery_caller

    async def lock_policy(db):
        if not remove_lock:
            await take_policy_lock(db)
            trace.append("lock")

    async def read_caller(*args, **kwargs):
        trace.append("read")
        await check_caller(*args, **kwargs)

    monkeypatch.setattr(factory_maintenance, "serialize_policy_write", lock_policy)
    monkeypatch.setattr(factory_maintenance, "check_recovery_caller", read_caller)
    response, revoke = await end_stopped_during_director_removal(read_client, user_store, tmp_path, monkeypatch)
    if response.status_code != 403 or response.json()["detail"]["code"] != "not_team_director":
        pytest.fail("The final authority read did not refuse the departing Director.")
    revoke.assert_not_awaited()
    if trace.count("read") != 1:
        pytest.fail("The settlement fence did not re-read the caller exactly once.")
    return trace


async def test_end_stopped_policy_lock_precedes_caller_recheck(read_client, user_store, tmp_path, monkeypatch):
    assert await trace_end_stopped_policy_lock(read_client, user_store, tmp_path, monkeypatch) == ["lock", "read"]


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="End-stopped must take the policy lock before rechecking the caller.")
async def test_end_stopped_policy_lock_removal(read_client, user_store, tmp_path, monkeypatch):
    assert await trace_end_stopped_policy_lock(
        read_client, user_store, tmp_path, monkeypatch, remove_lock=True,
    ) == ["lock", "read"]
