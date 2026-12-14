"""Exercise Supervisor ownership against isolated data and synthetic identities."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import false, select

from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailExternalActor
from app.services import agent_team_supervisor_service as binding
from tests.agent_teams.test_agent_team_supervisor import make_actor, supervisor_member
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
    try:
        await assert_binding_refusal(read_client, user_store, owner, code)
    finally:
        if not inert_write.await_count:
            pytest.fail("The fixture did not reach the inert binding write.")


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


ACTORS = "/api/v1/external/agent-mail/actors"
UNOWNED = f"{ACTORS}/unowned-supervisors"


async def test_only_admin_can_assign_and_list_unowned_supervisors(read_client, user_store, signin_config):
    owner, _, director = await issue_session(user_store, "prospective-owner")
    _, _, admin = await issue_session(user_store, "assigning-admin", role="admin")
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Covered team", owner)
    async with user_store() as db:
        actor_id = await make_actor(db, "legacy-assigned-supervisor")
    assert (await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=OPERATOR)).status_code == 200
    path = f"{ACTORS}/{actor_id}/owner"
    payload = {"user_id": owner}
    assert refusal(await read_client.put(path, json=payload, headers=director)) == (403, "admin_required")
    assert refusal(await read_client.get(UNOWNED, headers=director)) == (403, "admin_required")
    before = await read_client.get(UNOWNED, headers=admin)
    assert before.status_code == 200
    assert [entry["id"] for entry in before.json()] == [actor_id]
    assert "token_hash" not in before.json()[0]
    for _ in range(2):
        assert (await read_client.put(path, json=payload, headers=admin)).status_code == 204
    assert (await read_client.get(UNOWNED, headers=admin)).json() == []
    signin_config.github_oauth_client_id = ""
    assert refusal(await read_client.get(UNOWNED)) == (401, "operator_token_required")
    assert (await read_client.get(UNOWNED, headers=OPERATOR)).status_code == 200


@pytest.mark.parametrize(("case", "code"), [
    ("owned", "actor_owned_by_other_user"),
    ("bound", "actor_bound_to_other_users_team"),
    ("browser", "browser_actor_not_assignable"),
])
async def test_admin_cannot_assign_an_ineligible_actor(read_client, user_store, case, code):
    target, _, admin = await issue_session(user_store, "assignment-target", role="admin")
    other, _, _ = await issue_session(user_store, "assignment-other")
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Other user's team", other)
    async with user_store() as db:
        actor_id = await make_actor(db, "actor-to-assign")
    async with user_store.begin() as db:
        actor = await db.get(MailExternalActor, actor_id)
        if case == "owned":
            actor.owner_user_id = other
        if case == "browser":
            actor.browser_user_id = target
            actor.browser_admission = 0
    if case == "bound":
        result = await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=OPERATOR)
        assert result.status_code == 200
    assert refusal(await read_client.put(f"{ACTORS}/{actor_id}/owner", json={"user_id": target}, headers=admin)) == (409, code)
    async with user_store() as db:
        assert (await db.get(MailExternalActor, actor_id)).owner_user_id == (other if case == "owned" else None)


async def test_unowned_supervisor_can_still_send_mail(read_client, user_store):
    team_id, actor_id, _ = await bind_fixture(user_store, None)
    async with user_store() as db:
        member, _ = await supervisor_member(db, await db.get(AgentTeamPreset, team_id))
    result = await read_client.put(binding_path(team_id), json={"actor_id": actor_id}, headers=OPERATOR)
    assert result.status_code == 200
    sent = await read_client.post("/api/v1/external/agent-mail/messages", headers={"Authorization": "Bearer owned-supervisor"},
                                 json={"recipient_member_id": member.id, "body_markdown": "Synthetic Supervisor contact."})
    assert sent.status_code == 200
    assert sent.json()["message"]["sender_actor_id"] == actor_id


@pytest.mark.parametrize(("method", "path"), [("PUT", f"{ACTORS}/1/owner"), ("GET", UNOWNED)])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The admin classification enforces the refusal.")
async def test_assignment_admin_guard_removal(read_client, user_store, monkeypatch, method, path):
    from app.api.v1 import external_agent_mail
    from app.api.v1.read_authority import READ_AUTHORITY
    from app.api.v1.route_authority import ROUTE_AUTHORITY, Authority

    user_id, _, headers = await issue_session(user_store, "inventory-member")
    # The substituted handler only returns a synthetic response.
    if method == "PUT":
        monkeypatch.setitem(ROUTE_AUTHORITY, ("PUT", f"{ACTORS}/{{actor_id}}/owner"), Authority("any_user"))
        inert_handler = AsyncMock()
        monkeypatch.setattr(external_agent_mail, "assign_owner", inert_handler)
    else:
        monkeypatch.setitem(READ_AUTHORITY, ("GET", UNOWNED), "user")
        inert_handler = AsyncMock(return_value=[])
        monkeypatch.setattr(external_agent_mail, "_actor_inventory", inert_handler)
    payload = {"user_id": user_id} if method == "PUT" else None
    response = await read_client.request(method, path, headers=headers, json=payload)
    if not inert_handler.await_count:
        pytest.fail("The fixture did not reach the inert admin handler.")
    assert refusal(response) == (403, "admin_required")


@pytest.mark.parametrize(("owner", "browser", "foreign_team", "code"), [
    (2, None, None, "actor_owned_by_other_user"),
    (None, None, 2, "actor_bound_to_other_users_team"),
    (None, 1, None, "browser_actor_not_assignable"),
])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Each assignment guard prevents its refusal case.")
async def test_assignment_guard_removal(monkeypatch, owner, browser, foreign_team, code):
    from app.services import supervisor_ownership

    actor = SimpleNamespace(id=1, owner_user_id=owner, browser_user_id=browser, browser_admission=None)
    db = SimpleNamespace(scalar=AsyncMock(return_value=foreign_team))
    original = supervisor_ownership._assignment_refusal
    if await original(db, actor, 1) != code:
        pytest.fail("The fixture did not exercise the selected assignment guard.")

    async def without_one_guard(*args):
        actual = await original(*args)
        return None if actual == code else actual

    monkeypatch.setattr(supervisor_ownership, "_assignment_refusal", without_one_guard)
    assert await supervisor_ownership._assignment_refusal(db, actor, 1) == code
