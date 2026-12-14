"""Director recovery authority with signed-in users and isolated work items."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api.v1 import deps, factory_maintenance
from app.models.database import FactoryAuditEvent, TeamDirector
from tests.agent_teams.test_end_stopped_work_item import _body, _stopped
from tests.users.test_read_authority import API, read_client as read_client
from tests.users.test_user_sessions import issue_session, signin_config as signin_config
from tests.users.test_users_api import user_store as user_store


pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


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
