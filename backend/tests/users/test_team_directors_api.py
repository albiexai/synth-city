"""Team Directors and creator attribution through the mounted Step 1 API."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app import main
from app.models.database import AgentTeamPreset, AgentTeamSlot, TeamDirector
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_team_service import agent_team_service
from tests import auth_clients as callers
from tests.users.test_users_api import (
    OPERATOR, USERS, acting_as, policy_events, refusal, seed_user, user_client, user_store,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
PRESETS = "/api/v1/agent-teams/presets"


async def seed_directed_team(db, director, name="Directed team"):
    team = AgentTeamPreset(name=name, created_by_user_id=director.id)
    db.add(team)
    await db.flush()
    db.add(TeamDirector(preset_id=team.id, user_id=director.id, added_by_user_id=director.id))
    return team


async def test_admin_exception_is_limited_to_adding_directors(user_client, user_store):
    async with user_store.begin() as db:
        director = await seed_user(db, "director")
        outsider = await seed_user(db, "outsider")
        admin = await seed_user(db, "admin", "admin")
        team = await seed_directed_team(db, director)
    path = f"{PRESETS}/{team.id}/directors"
    listing = await user_client.get(path)
    assert listing.status_code == 200
    projection = listing.json()
    assert projection["created_by_user_id"] == director.id
    assert projection["directors"] == [{
        "user_id": director.id, "display_name": "director",
        "added_at": projection["directors"][0]["added_at"], "added_by_user_id": director.id,
    }]

    assert refusal(await user_client.post(path, headers=acting_as(outsider.id),
                                          json={"user_id": outsider.id})) == (403, "not_team_director")
    assert refusal(await user_client.delete(f"{path}/{director.id}",
                                            headers=acting_as(admin.id))) == (403, "not_team_director")
    team_path = f"{PRESETS}/{team.id}"
    assert refusal(await user_client.patch(team_path, headers=acting_as(admin.id),
                                           json={"name": "Renamed"})) == (403, "not_team_director")
    assert (await user_client.post(path, headers=acting_as(admin.id),
                                   json={"user_id": outsider.id})).status_code == 201
    assert (await user_client.post(path, headers=acting_as(admin.id),
                                   json={"user_id": admin.id})).status_code == 201
    assert (await user_client.patch(team_path, headers=acting_as(admin.id),
                                    json={"name": "Renamed"})).status_code == 200
    assert (await user_client.delete(f"{path}/{outsider.id}",
                                     headers=acting_as(director.id))).status_code == 204
    async with user_store() as db:
        audit = await policy_events(db)
        assert len(audit) == 3
        assert all(entry.team_preset_id == team.id for entry in audit)
        assert [entry.sanitized_reason.rsplit(" ", 1)[-1] for entry in audit] == [
            f"{outsider.id}.", f"{admin.id}.", f"{outsider.id}."
        ]


async def test_mail_refusal_precedes_director_add_authority(user_client, user_store):
    async with user_store.begin() as db:
        director = await seed_user(db, "director")
        team = await seed_directed_team(db, director)
        slot = AgentTeamSlot(preset_id=team.id, display_name="Fixture slot", provider="codex-cli",
                             repo_path="/fixture", repo_id="fixture", repo_name="fixture")
        db.add(slot)
    async with user_store() as db, callers.agent(main.app, db, slot_id=slot.id) as agent:
        response = await user_client.post(
            f"{PRESETS}/{team.id}/directors",
            headers={**OPERATOR, "X-Synth-City-Session-Token": agent.headers["X-Synth-City-Session-Token"]},
            json={"user_id": director.id},
        )
    assert refusal(response) == (403, "director_action_not_via_mail")


async def test_cannot_delete_the_last_director(user_client, user_store):
    async with user_store.begin() as db:
        director = await seed_user(db, "director")
        team = await seed_directed_team(db, director)
    response = await user_client.delete(f"{PRESETS}/{team.id}/directors/{director.id}",
                                        headers=acting_as(director.id))
    assert refusal(response) == (409, "last_team_director")


async def test_director_changes_are_committed_before_the_answer(user_client, user_store):
    """A client reads the list again at once. Another connection must see the change when the answer starts."""
    async with user_store.begin() as db:
        director = await seed_user(db, "director")
        added = await seed_user(db, "added")
        team = await seed_directed_team(db, director)
    app, seen = user_client._transport.app, []

    async def observed(scope, receive, send):
        async def at_answer(message):
            if message["type"] == "http.response.start":
                async with user_store() as db:
                    seen.append((message["status"], sorted(await db.scalars(select(TeamDirector.user_id)))))
            await send(message)

        await app(scope, receive, at_answer)

    user_client._transport.app = observed
    path = f"{PRESETS}/{team.id}/directors"
    await user_client.post(path, headers=acting_as(director.id), json={"user_id": added.id})
    await user_client.delete(f"{path}/{added.id}", headers=acting_as(director.id))
    assert seen == [(201, [director.id, added.id]), (204, [director.id])]


@pytest.mark.parametrize("remove_user", [False, True])
async def test_concurrent_deletions_leave_one_director(user_client, user_store, remove_user):
    async with user_store.begin() as db:
        await seed_user(db, None, "admin", bootstrap=True)
        first = await seed_user(db, "first-director")
        second = await seed_user(db, "second-director")
        team = await seed_directed_team(db, first)
        db.add(TeamDirector(preset_id=team.id, user_id=second.id))

    first_path = f"{PRESETS}/{team.id}/directors/{first.id}"
    second_path = f"{USERS}/{second.id}" if remove_user else f"{PRESETS}/{team.id}/directors/{second.id}"
    responses = await asyncio.gather(
        user_client.delete(first_path, headers=OPERATOR),
        user_client.delete(second_path, headers=OPERATOR),
    )
    assert sorted(response.status_code for response in responses) == [204, 409]
    assert refusal(next(response for response in responses if response.status_code == 409)) == (
        409, "last_team_director",
    )
    async with user_store() as db:
        remaining = (await db.scalars(select(TeamDirector.user_id).where(TeamDirector.preset_id == team.id))).all()
        assert len(remaining) == 1
        assert remaining[0] in {first.id, second.id}


@pytest.mark.parametrize("creation", ["direct", "duplicate", "mail", "bridge"])
async def test_preset_creation_assigns_the_acting_user(user_client, user_store, monkeypatch, tmp_path, creation):
    async with user_store.begin() as db:
        creator = await seed_user(db, "creator")
        prior_director = await seed_user(db, "prior-director")
        source = await seed_directed_team(db, prior_director)

    if creation == "mail":
        monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", AsyncMock())
        monkeypatch.setattr(agent_team_service, "_fallback_provider", AsyncMock(return_value="codex-cli"))
    if creation == "bridge":
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(agent_team_service, "_discover_sessions", lambda: [{
            "provider": "codex-cli", "cwd": str(tmp_path), "session_name": "Fixture",
        }])
    monkeypatch.setattr(agent_team_service, "_provision_slot_workspace_trust", AsyncMock())
    path = {
        "direct": PRESETS,
        "duplicate": f"{PRESETS}/{source.id}/duplicate",
        "mail": f"{PRESETS}/from-agent-mail",
        "bridge": f"{PRESETS}/from-agent-bridge",
    }[creation]
    response = await user_client.post(path, headers=acting_as(creator.id), json={"name": f"Fixture {creation}"})
    assert response.status_code == 200, response.json()
    roster = (await user_client.get(f"{PRESETS}/{response.json()['id']}/directors")).json()
    assert roster["created_by_user_id"] == creator.id
    assert [entry["user_id"] for entry in roster["directors"]] == [creator.id]
    assert roster["directors"][0]["added_by_user_id"] == creator.id


@pytest.mark.parametrize("user_store", [False], indirect=True)
async def test_recreated_preset_has_only_its_new_creator_as_director(user_client, user_store):
    async with user_store.begin() as db:
        assert await db.scalar(text("PRAGMA foreign_keys")) == 0
        await seed_user(db, None, "admin", bootstrap=True)
        previous_director = await seed_user(db, "previous-director")
        new_creator = await seed_user(db, "new-creator")
        team = await seed_directed_team(db, previous_director)

    team_path = f"{PRESETS}/{team.id}"
    assert (await user_client.delete(team_path, headers=OPERATOR)).status_code == 204
    recreated = await user_client.post(PRESETS, headers=acting_as(new_creator.id), json={"name": "New lifetime"})
    assert recreated.status_code == 200
    assert recreated.json()["id"] == team.id

    roster = (await user_client.get(f"{team_path}/directors")).json()
    assert roster["created_by_user_id"] == new_creator.id
    assert [entry["user_id"] for entry in roster["directors"]] == [new_creator.id]
