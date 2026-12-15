"""Factory Supervisor registration and inherited coverage with isolated data."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.database import _backfill_supervisor_binding_source
from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailExternalActor
from tests.agent_teams.test_agent_team_supervisor import make_actor
from tests.users.test_read_authority import read_client as read_client
from tests.users.test_user_sessions import issue_session
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, refusal, seed_directed_team
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

FACTORY = "/api/v1/factory/supervisor"
PRESETS = "/api/v1/agent-teams/presets"
USERS = "/api/v1/users"


async def setup_factory(user_store):
    admin, _, headers = await issue_session(user_store, "factory-admin", role="admin")
    other, _, other_headers = await issue_session(user_store, "other-admin", role="admin")
    member, _, member_headers = await issue_session(user_store, "factory-member")
    async with user_store() as db:
        actor_id = await make_actor(db, "factory-supervisor")
    async with user_store.begin() as db:
        actor = await db.get(MailExternalActor, actor_id)
        actor.owner_user_id = admin
    return admin, other, member, actor_id, headers, other_headers, member_headers


async def register(client, headers, actor_id, version=0):
    return await client.put(FACTORY, headers=headers,
                            json={"actor_id": actor_id, "expected_binding_version": version})


async def team_binding(user_store, team_id):
    async with user_store() as db:
        team = await db.get(AgentTeamPreset, team_id)
        return team.supervisor_actor_id, team.supervisor_binding_source, team.supervisor_binding_version


async def test_register_and_clear_factory_supervisor(read_client, user_store):
    admin, _, _, actor, headers, _, _ = await setup_factory(user_store)
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Factory-covered", admin)

    assert (await read_client.get(FACTORY, headers=headers)).json()["binding_version"] == 0
    response = await register(read_client, headers, actor)
    assert response.status_code == 200
    bound = response.json()
    assert (bound["actor_id"], bound["binding_version"], bound["bound_by_user_id"]) == (actor, 1, admin)
    assert (await read_client.get(FACTORY, headers=headers)).json() == bound
    assert await team_binding(user_store, team_id) == (actor, "factory", 1)

    stale = await register(read_client, headers, None)
    assert refusal(stale) == (409, "factory_supervisor_binding_changed")
    assert await team_binding(user_store, team_id) == (actor, "factory", 1)

    cleared = await register(read_client, headers, None, version=1)
    assert (cleared.json()["actor_id"], cleared.json()["binding_version"]) == (None, 2)
    assert await team_binding(user_store, team_id) == (None, None, 2)
    async with user_store() as db:
        assert (await db.get(MailExternalActor, actor)).was_bound_as_supervisor
        assert len((await db.scalars(select(FactoryAuditEvent.id).where(
            FactoryAuditEvent.source == "factory_supervisor.registration",
        ))).all()) == 2


async def test_registration_authority(read_client, user_store):
    _, _, _, actor, _, other_headers, member_headers = await setup_factory(user_store)
    assert (await read_client.get(FACTORY, headers=member_headers)).status_code == 403
    assert (await register(read_client, member_headers, actor)).status_code == 403
    assert refusal(await register(read_client, other_headers, actor)) == (403, "factory_supervisor_not_owned")
    response = await register(read_client, OPERATOR, actor)
    assert response.status_code == 200
    assert response.json()["actor_id"] == actor


async def test_browser_actor_is_not_assignable(read_client, user_store):
    admin, _, _, actor_id, headers, _, _ = await setup_factory(user_store)
    async with user_store.begin() as db:
        actor = await db.get(MailExternalActor, actor_id)
        actor.browser_user_id = admin
    assert refusal(await register(read_client, headers, actor_id)) == (409, "browser_actor_not_assignable")


@pytest.mark.parametrize("browser", (False, True), ids=("ownership", "browser-actor"))
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Registration requires the actor eligibility check.")
async def test_registration_guard_removal(read_client, user_store, monkeypatch, browser):
    from app.services import factory_supervisor

    admin, _, _, actor, headers, other_headers, _ = await setup_factory(user_store)
    if browser:
        async with user_store.begin() as db:
            (await db.get(MailExternalActor, actor)).browser_user_id = admin
    skipped = AsyncMock()
    monkeypatch.setattr(factory_supervisor, "_check_registration_actor", skipped)
    monkeypatch.setattr(factory_supervisor, "sync_factory_supervisor", AsyncMock())
    response = await register(read_client, headers if browser else other_headers, actor)
    skipped.assert_awaited_once()
    expected = (409, "browser_actor_not_assignable") if browser else (403, "factory_supervisor_not_owned")
    assert refusal(response) == expected


async def test_legacy_binding_source_backfill(user_store):
    admin, _, _, actor, _, _, _ = await setup_factory(user_store)
    async with user_store.begin() as db:
        legacy = await seed_directed_team(db, "Legacy binding", admin)
        inherited = await seed_directed_team(db, "Inherited binding", admin)
        for team_id, source in ((legacy, None), (inherited, "factory")):
            team = await db.get(AgentTeamPreset, team_id)
            team.supervisor_actor_id = actor
            team.supervisor_binding_source = source
        await db.flush()
        await _backfill_supervisor_binding_source(await db.connection())
        await _backfill_supervisor_binding_source(await db.connection())
    assert await team_binding(user_store, legacy) == (actor, "team", 0)
    assert await team_binding(user_store, inherited) == (actor, "factory", 0)
