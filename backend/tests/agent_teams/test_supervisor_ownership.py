"""Exercise Supervisor ownership against isolated data and synthetic identities."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import false, select

from app.models.database import AgentTeamPreset, FactoryAuditEvent, FactoryUser, MailExternalActor, TeamDirector
from app.services import agent_team_supervisor_service as binding
from app.services.user_bootstrap import bootstrap_user_id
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


async def transfer_events(user_store):
    async with user_store() as db:
        return (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.source == "supervisor_ownership.assignment"))).all()


@pytest.mark.parametrize("caller", ["admin", "emergency-key"])
async def test_transfer_event_names_the_new_owner(read_client, user_store, caller):
    owner, _, director = await issue_session(user_store, "receiving-owner")
    admin_id, _, admin = await issue_session(user_store, "transferring-admin", role="admin")
    async with user_store() as db:
        actor_id = await make_actor(db, "transferred-supervisor")
        token_hash = (await db.get(MailExternalActor, actor_id)).token_hash
    path, payload = f"{ACTORS}/{actor_id}/owner", {"user_id": owner}
    assert refusal(await read_client.put(path, json=payload, headers=director)) == (403, "admin_required")
    assert await transfer_events(user_store) == []

    headers = admin if caller == "admin" else OPERATOR
    for _ in range(2):  # the second request changes nothing
        assert (await read_client.put(path, json=payload, headers=headers)).status_code == 204

    [event] = await transfer_events(user_store)
    async with user_store() as db:
        key_user = await bootstrap_user_id(db)  # the emergency key acts as this user
    assert event.before_values == {"supervisor_actor_id": actor_id, "owner_user_id": None}
    assert event.after_values == {"supervisor_actor_id": actor_id, "owner_user_id": owner}
    assert (event.actor_kind, event.actor_user_id, event.actor_reference) == (
        ("operator", admin_id, f"user:{admin_id}") if caller == "admin" else
        ("operator", key_user, "shared-operator-credential"))
    stored = json.dumps({column.key: getattr(event, column.key) for column in event.__table__.columns}, default=str)
    credentials = [value.removeprefix("Bearer ") for sent in (admin, director, OPERATOR) for value in sent.values()]
    # A failure must not print them either.
    assert not any(value in stored for value in (*credentials, "transferred-supervisor", token_hash))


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
    assert await transfer_events(user_store) == []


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


async def departing_supervisor_fixture(read_client, user_store, *, replacement=True):
    owner, _, director = await issue_session(user_store, "departing-director")
    other, _, admin = await issue_session(user_store, "remaining-director", role="admin")
    async with user_store.begin() as db:
        teams = [await seed_directed_team(db, name, owner) for name in ("First", "Second")]
        if replacement:
            db.add_all(TeamDirector(preset_id=team, user_id=other) for team in teams)
    async with user_store() as db:
        actor_id = await make_actor(db, "departing-owner-supervisor")
    assert (await read_client.put(f"{ACTORS}/{actor_id}/owner", json={"user_id": owner}, headers=admin)).status_code == 204
    for team in teams:
        assert (await read_client.put(binding_path(team), json={"actor_id": actor_id}, headers=director)).status_code == 200
    return owner, teams, actor_id, admin, director


def removal_path(owner, teams, kind):
    if kind == "director":
        return f"/api/v1/agent-teams/presets/{teams[0]}/directors/{owner}"
    return f"/api/v1/users/{owner}"


async def assert_unbound_teams(db, teams, expected, reason):
    bindings = (await db.scalars(select(AgentTeamPreset.supervisor_actor_id).where(
        AgentTeamPreset.id.in_(teams),
    ).order_by(AgentTeamPreset.id))).all()
    assert bindings == expected
    audited_teams = (await db.scalars(select(FactoryAuditEvent.team_preset_id).where(
        FactoryAuditEvent.sanitized_reason == reason,
    ).order_by(FactoryAuditEvent.team_preset_id))).all()
    assert audited_teams == [team for team, actor in zip(teams, expected) if actor is None]


@pytest.mark.parametrize("kind", ["director", "user"])
async def test_role_loss_unbinds_only_affected_presets(read_client, user_store, kind):
    owner, teams, actor, admin, _ = await departing_supervisor_fixture(read_client, user_store)
    response = await read_client.delete(removal_path(owner, teams, kind), headers=admin)
    assert response.status_code == 204
    async with user_store() as db:
        await assert_unbound_teams(db, teams, [None, actor if kind == "director" else None], f"{kind}_removed")


@pytest.mark.parametrize("kind", ["director", "user"])
async def test_refusing_last_director_removal_keeps_bindings(read_client, user_store, kind):
    owner, teams, actor, admin, director = await departing_supervisor_fixture(read_client, user_store, replacement=False)
    response = await read_client.delete(removal_path(owner, teams, kind), headers=director if kind == "director" else admin)
    assert refusal(response) == (409, "last_team_director")
    async with user_store() as db:
        await assert_unbound_teams(db, teams, [actor, actor], f"{kind}_removed")


async def test_second_unbind_failure_rolls_back_user_directors_and_both_presets(read_client, user_store, monkeypatch):
    owner, teams, actor, admin, _ = await departing_supervisor_fixture(read_client, user_store)
    original = binding.apply_binding

    async def fail_second(db, preset_id, **kwargs):
        if preset_id == teams[1]:
            raise RuntimeError("Synthetic second binding failure")
        return await original(db, preset_id, **kwargs)

    monkeypatch.setattr(binding, "apply_binding", fail_second)
    with pytest.raises(RuntimeError, match="Synthetic second binding failure"):
        await read_client.delete(removal_path(owner, teams, "user"), headers=admin)
    async with user_store() as db:
        assert (await db.get(FactoryUser, owner)).removed_at is None
        assert (await db.scalars(select(TeamDirector.preset_id).where(
            TeamDirector.user_id == owner,
        ).order_by(TeamDirector.preset_id))).all() == teams
        await assert_unbound_teams(db, teams, [actor, actor], "user_removed")


@pytest.mark.parametrize("misses", [2, 3])
async def test_role_loss_retries_binding_conflicts_up_to_three_times(read_client, user_store, monkeypatch, misses):
    owner, teams, actor, admin, _ = await departing_supervisor_fixture(read_client, user_store)
    original = binding.apply_binding
    attempts = []

    async def changing_binding(db, preset_id, **kwargs):
        attempts.append(preset_id)
        if len(attempts) <= misses:
            raise ValueError("supervisor_binding_changed")
        return await original(db, preset_id, **kwargs)

    monkeypatch.setattr(binding, "apply_binding", changing_binding)
    response = await read_client.delete(removal_path(owner, teams, "director"), headers=admin)
    assert attempts == [teams[0]] * 3
    async with user_store() as db:
        if misses == 3:
            assert refusal(response) == (409, "supervisor_binding_changed")
            assert await db.get(TeamDirector, (teams[0], owner)) is not None
            await assert_unbound_teams(db, teams, [actor, actor], "director_removed")
        else:
            assert response.status_code == 204
            await assert_unbound_teams(db, teams, [None, actor], "director_removed")


@pytest.mark.parametrize("kind", ["director", "user"])
async def test_role_loss_lock_order(read_client, user_store, monkeypatch, kind):
    from app.services import team_directors_service as users
    from app.services.principal import Principal

    owner, teams, _, _, _ = await departing_supervisor_fixture(read_client, user_store)
    principal = Principal(owner, "admin", "emergency_key", "api")
    actual = []
    serialize = users.serialize_policy_write

    async def policy_lock(db):
        actual.append("user policy")
        await serialize(db)

    monkeypatch.setattr(users, "serialize_policy_write", policy_lock)
    async with user_store.begin() as db:
        execute = db.execute

        async def watch(statement, *args, **kwargs):
            if getattr(statement, "_for_update_arg", None) is not None:
                model = statement.column_descriptions[0]["entity"]
                assert tuple(statement._order_by_clauses) == (model.id.expression,)
                actual.append(model)
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", watch)
        if kind == "director":
            await users.remove_director(db, principal, teams[0], owner)
        else:
            await users.remove_user(db, principal, owner)
    assert actual[:3] == ["user policy", MailExternalActor, AgentTeamPreset]


@pytest.mark.parametrize("kind", ["director", "user"])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Authority loss requires the in-transaction unbind.")
async def test_role_loss_unbind_removal(read_client, user_store, monkeypatch, kind):
    from app.services import team_directors_service as users
    from app.services.principal import Principal

    owner, teams, actor, _, _ = await departing_supervisor_fixture(read_client, user_store)
    principal = Principal(owner, "admin", "emergency_key", "api")
    inert_unbind = AsyncMock(return_value=[])
    monkeypatch.setattr(users, "unbind_teams_no_longer_directed", inert_unbind)
    # The substituted path runs inside a rolled-back synthetic transaction.
    async with user_store() as db:
        try:
            if kind == "director":
                await users.remove_director(db, principal, teams[0], owner)
            else:
                await users.remove_user(db, principal, owner)
            if not inert_unbind.await_count:
                pytest.fail("The fixture did not reach the unbind step.")
            await assert_unbound_teams(db, teams, [None, actor if kind == "director" else None], f"{kind}_removed")
        finally:
            await db.rollback()


async def trace_ownership_policy_reads(monkeypatch, operation, *, remove_lock=False):
    from app.api.v1 import agent_teams
    from app.models.schemas import SupervisorBindingRequest
    from app.services import supervisor_ownership, team_directors_service as users
    from app.services.principal import Principal

    calls = []

    async def lock_policy(_db):
        calls.append("lock")

    async def read_eligibility(*_args):
        calls.append("read")
        return None

    async def read_caller_authority(*_args):
        calls.append("caller")
        return True

    # Replace the lock and the reads with trace points. The probe drops the lock trace point.
    monkeypatch.setattr(users, "serialize_policy_write", AsyncMock() if remove_lock else lock_policy)
    if operation == "bind":
        principal = Principal(1, "member", "session", "api")
        request = SimpleNamespace(state=SimpleNamespace(route_authority_identity=principal))
        current = SimpleNamespace(one_or_none=lambda: SimpleNamespace(supervisor_actor_id=None))
        db = SimpleNamespace(commit=AsyncMock(), execute=AsyncMock(return_value=current))
        monkeypatch.setattr(agent_teams, "signin_enabled", lambda: True)
        monkeypatch.setattr(supervisor_ownership, "is_active_team_director", read_caller_authority)
        monkeypatch.setattr(supervisor_ownership, "check_bind_owner", read_eligibility)
        monkeypatch.setattr(binding, "bind_supervisor", AsyncMock())
        await agent_teams.update_supervisor(1, SupervisorBindingRequest(actor_id=1), request, db, None)
    else:
        db = SimpleNamespace(scalar=read_eligibility)
        principal = Principal(1, "admin", "session", "api")
        monkeypatch.setattr(supervisor_ownership, "is_active_admin", read_caller_authority)
        with pytest.raises(supervisor_ownership.SupervisorOwnershipError, match="User not found"):
            await supervisor_ownership.assign_owner(db, actor_id=1, user_id=1, principal=principal)
    if "read" not in calls:
        pytest.fail("The fixture did not reach the eligibility read.")
    return calls


@pytest.mark.parametrize("operation", ["bind", "assign"])
async def test_supervisor_policy_lock_precedes_eligibility_read(monkeypatch, operation):
    assert await trace_ownership_policy_reads(monkeypatch, operation) == ["lock", "caller", "read"]


@pytest.mark.parametrize("operation", ["bind", "assign"])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The eligibility read needs the user-policy lock.")
async def test_ownership_policy_lock_removal(monkeypatch, operation):
    assert await trace_ownership_policy_reads(monkeypatch, operation, remove_lock=True) == ["lock", "caller", "read"]


async def shared_team_with_another_owner(read_client, user_store, owner, admin):
    foreign_owner, _, director = await issue_session(user_store, "another-supervisor-owner")
    async with user_store.begin() as db:
        team = await seed_directed_team(db, "Team with another owner's Supervisor", owner)
        db.add(TeamDirector(preset_id=team, user_id=foreign_owner))
    async with user_store() as db:
        actor = await make_actor(db, "another-owners-supervisor")
    assigned = await read_client.put(f"{ACTORS}/{actor}/owner", json={"user_id": foreign_owner}, headers=admin)
    assert assigned.status_code == 204
    bound = await read_client.put(binding_path(team), json={"actor_id": actor}, headers=director)
    assert bound.status_code == 200
    return team, actor


async def test_user_removal_preserves_another_owners_binding(read_client, user_store):
    owner, teams, _, admin, _ = await departing_supervisor_fixture(read_client, user_store)
    shared, foreign_actor = await shared_team_with_another_owner(read_client, user_store, owner, admin)
    assert (await read_client.delete(removal_path(owner, teams, "user"), headers=admin)).status_code == 204
    async with user_store() as db:
        await assert_unbound_teams(db, teams + [shared], [None, None, foreign_actor], "user_removed")


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The owner predicate prevents a foreign unbind.")
async def test_role_loss_owner_predicate_removal(read_client, user_store, monkeypatch):
    from sqlalchemy import true

    from app.services import team_directors_service as users
    from app.services.principal import Principal

    owner, owned_teams, _, admin, _ = await departing_supervisor_fixture(read_client, user_store)
    shared, _ = await shared_team_with_another_owner(read_client, user_store, owner, admin)
    owner_column = MailExternalActor.owner_user_id
    column_type = type(owner_column)
    original_equality = column_type.__eq__

    def without_owner_filter(column, value):
        if column is owner_column and isinstance(value, int) and value == owner:
            return true()
        return original_equality(column, value)

    applied = []

    async def inspect_unbind(_db, preset_id, **_kwargs):
        applied.append(preset_id)
        return {}

    unbind = users.unbind_teams_no_longer_directed

    async def probe_unbind(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(column_type, "__eq__", without_owner_filter)
            return await unbind(*args, **kwargs)

    # Substitute only the unbind selector and observe its targets without changing a binding.
    monkeypatch.setattr(users, "unbind_teams_no_longer_directed", probe_unbind)
    monkeypatch.setattr(binding, "apply_binding", inspect_unbind)
    async with user_store() as db:
        try:
            await users.remove_user(db, Principal(owner, "admin", "emergency_key", "api"), owner)
            if not set(owned_teams) <= set(applied):
                pytest.fail("The fixture did not reach both owned bindings.")
            assert shared not in applied
        finally:
            await db.rollback()


async def supervisor_write_after_caller_role_loss(user_store, monkeypatch, operation, *, remove_guard=False):
    from fastapi import HTTPException

    from app.api.v1 import agent_teams, external_agent_mail
    from app.models.schemas import SupervisorBindingRequest
    from app.services import supervisor_ownership, team_directors_service as users
    from app.services.principal import Principal
    from tests.users.test_users_api import seed_user

    async with user_store.begin() as db:
        target = await seed_user(db, "retained-supervisor-director", role="admin")
        caller = await seed_user(db, "departing-supervisor-caller", role="member" if operation == "bind" else "admin")
        team = await seed_directed_team(db, "Team with retained authority", target.id)
        db.add(TeamDirector(preset_id=team, user_id=caller.id))
        row = MailExternalActor(actor_key="role-loss-supervisor", display_name="Synthetic Supervisor",
                                token_hash="synthetic-role-loss-digest", owner_user_id=target.id if operation == "bind" else None)
        db.add(row)
        await db.flush()
        actor_id, target_id = row.id, target.id
        prior_caller = Principal(caller.id, caller.role, "session", "api")
        operator = Principal(target.id, "admin", "session", "api")

    # Capture an authenticated caller from before a legitimate policy change.
    async with user_store.begin() as db:
        if operation == "bind":
            await users.remove_director(db, operator, team, prior_caller.user_id)
        else:
            await users.update_user(db, operator, prior_caller.user_id, role="member", display_name=None)
    request = SimpleNamespace(state=SimpleNamespace(route_authority_identity=prior_caller))

    async with user_store() as db:
        with monkeypatch.context() as patch:
            if operation == "bind":
                inert_write = AsyncMock()
                patch.setattr(binding, "bind_supervisor", inert_write)
                if remove_guard:
                    active_director = supervisor_ownership.is_active_team_director

                    async def waive_caller_check(db, preset_id, user_id):
                        if user_id == prior_caller.user_id:
                            return True
                        return await active_director(db, preset_id, user_id)

                    patch.setattr(supervisor_ownership, "is_active_team_director", waive_caller_check)
                write = agent_teams.update_supervisor(team, SupervisorBindingRequest(actor_id=actor_id), request, db, None)
            else:
                inert_write = AsyncMock()
                patch.setattr(supervisor_ownership.audit, "record_event", inert_write)
                # Substitute the assignment row so the probe cannot persist owner changes.
                patch.setattr(db, "get", AsyncMock(return_value=SimpleNamespace(
                    id=actor_id, owner_user_id=None, browser_user_id=None, browser_admission=None,
                )))
                if remove_guard:
                    patch.setattr(supervisor_ownership, "is_active_admin", AsyncMock(return_value=True))
                write = external_agent_mail.assign_supervisor_owner(
                    actor_id, external_agent_mail.SupervisorOwnerRequest(user_id=target_id), request, db,
                )
            refused = None
            try:
                await write
            except HTTPException as exc:
                refused = exc.status_code, exc.detail
            if remove_guard and not inert_write.await_count:
                pytest.fail("The fixture did not reach the inert write with the caller guard removed.")
            return refused, inert_write.await_count


@pytest.mark.parametrize(("operation", "code"), [("bind", "not_team_director"), ("assign", "admin_required")])
async def test_supervisor_write_refuses_caller_who_lost_authority(user_store, signin_config, monkeypatch, operation, code):
    refusal, writes = await supervisor_write_after_caller_role_loss(user_store, monkeypatch, operation)
    assert refusal == (403, {"code": code})
    assert writes == 0


@pytest.mark.parametrize(("operation", "code"), [("bind", "not_team_director"), ("assign", "admin_required")])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The write depends on the fresh caller-authority guard.")
async def test_supervisor_caller_authority_guard_removal(user_store, signin_config, monkeypatch, operation, code):
    refusal, writes = await supervisor_write_after_caller_role_loss(user_store, monkeypatch, operation, remove_guard=True)
    assert refusal == (403, {"code": code})
    assert writes == 0
