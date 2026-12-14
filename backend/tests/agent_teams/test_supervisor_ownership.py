"""Exercise Supervisor ownership against isolated data and synthetic identities."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import false, select

from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailExternalActor
from app.services import agent_team_supervisor_service as binding
from tests.agent_teams.test_agent_team_supervisor import make_actor
from tests.users.test_read_authority import read_client as read_client
from tests.users.test_user_sessions import issue_session
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, refusal, seed_directed_team
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


def binding_path(team_id):
    return f"/api/v1/agent-teams/presets/{team_id}/supervisor"


async def bind_fixture(user_store, owner):
    director, _, headers = await issue_session(user_store, "binding-director")
    other, _, _ = await issue_session(user_store, "another-user")
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Owned Supervisor test", director)
    async with user_store() as db:
        actor_id = await make_actor(db, "owned-supervisor")
    async with user_store.begin() as db:
        actor = await db.get(MailExternalActor, actor_id)
        actor.owner_user_id = {"director": director, "other": other, None: None}[owner]
    return team_id, actor_id, headers


async def assert_binding_refusal(client, user_store, owner, code):
    team_id, actor_id, headers = await bind_fixture(user_store, owner)
    response = await client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=headers)
    assert refusal(response) == (403, code)
    async with user_store() as db:
        assert (await db.get(AgentTeamPreset, team_id)).supervisor_actor_id is None


async def test_bind_refuses_actor_owned_by_non_director(read_client, user_store):
    await assert_binding_refusal(read_client, user_store, "other", "supervisor_owner_not_team_director")


async def test_bind_refuses_unowned_actor_with_signin_on(read_client, user_store):
    await assert_binding_refusal(read_client, user_store, None, "supervisor_actor_unowned")


@pytest.mark.parametrize(("owner", "code"), [
    ("other", "supervisor_owner_not_team_director"), (None, "supervisor_actor_unowned"),
])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Ownership refusal requires the bind guard.")
async def test_binding_guard_removal(read_client, user_store, monkeypatch, owner, code):
    from app.services import supervisor_ownership

    # Keep the substituted handler path inert even if the contract fails.
    inert_write = AsyncMock(return_value={
        "status": "absent", "grace_seconds": 1800, "actor_id": None,
        "address": None, "checked_at": None, "next_check_at": None,
        "note": None, "attention": None,
    })
    monkeypatch.setattr(binding, "bind_supervisor", inert_write)
    monkeypatch.setattr(supervisor_ownership, "check_bind_owner", AsyncMock())
    await assert_binding_refusal(read_client, user_store, owner, code)


async def test_bind_accepts_actor_owned_by_director(read_client, user_store):
    team_id, actor_id, headers = await bind_fixture(user_store, "director")
    response = await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=headers)
    assert response.status_code == 200
    assert response.json()["actor_id"] == actor_id


async def test_emergency_key_binds_any_actor(read_client, user_store):
    team_id, actor_id, _ = await bind_fixture(user_store, "other")
    response = await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=OPERATOR)
    assert response.status_code == 200
    assert response.json()["actor_id"] == actor_id


async def test_signin_off_unchanged(read_client, user_store, signin_config):
    team_id, actor_id, _ = await bind_fixture(user_store, None)
    signin_config.github_oauth_client_id = ""
    response = await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=OPERATOR)
    assert response.status_code == 200
    assert response.json()["actor_id"] == actor_id


async def test_grace_edit_on_legacy_binding_allowed(read_client, user_store):
    team_id, actor_id, headers = await bind_fixture(user_store, None)
    path = binding_path(team_id)
    assert (await read_client.put(path, json={"actor_id": actor_id}, headers=OPERATOR)).status_code == 200
    edit = await read_client.put(path, json={"actor_id": actor_id, "grace_seconds": 90}, headers=headers)
    assert edit.status_code == 200
    assert edit.json()["grace_seconds"] == 90
    async with user_store() as db:
        reasons = (await db.scalars(select(FactoryAuditEvent.sanitized_reason).where(
            FactoryAuditEvent.source == "agent_team_supervisor.registration",
        ).order_by(FactoryAuditEvent.id))).all()
    assert reasons == ["supervisor_registered", "supervisor_registered"]


async def test_binding_cas_miss_preserves_caller_transaction_and_actor_provenance(user_store, monkeypatch):
    team_id, actor_id, _ = await bind_fixture(user_store, "director")
    async with user_store.begin() as db:
        team = await db.get(AgentTeamPreset, team_id)
        team.description = "Caller change"
        await db.flush()
        monkeypatch.setattr(binding, "_current_binding", lambda team: (false(),))
        with pytest.raises(ValueError, match="^supervisor_binding_changed$"):
            await binding.apply_binding(db, team_id, actor_id=actor_id, grace_seconds=None,
                                        set_grace=False, recording_actor=None)
    async with user_store() as db:
        team = await db.get(AgentTeamPreset, team_id)
        assert team.description == "Caller change"
        assert team.supervisor_actor_id is None
        assert not (await db.get(MailExternalActor, actor_id)).was_bound_as_supervisor
        assert await db.scalar(select(FactoryAuditEvent.id).where(
            FactoryAuditEvent.source == "agent_team_supervisor.registration",
        )) is None
