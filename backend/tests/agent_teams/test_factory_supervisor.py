"""Factory Supervisor registration and inherited coverage with isolated data."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, literal, select, text
from sqlalchemy.sql import Select, Update

from app.database import _backfill_supervisor_binding_source
from app.models.database import AgentTeamPreset, FactoryAuditEvent, FactoryUser, MailExternalActor, TeamDirector
from app.services import agent_team_supervisor_service, factory_supervisor, team_directors_service
from app.services.factory_audit_service import derive_actor
from app.services.principal import Principal
from tests.agent_teams.test_agent_team_supervisor import make_actor
from tests.signin_required import required_signin as required_signin
from tests.test_test_instance import startup_calls as startup_calls
from tests.users.test_read_authority import read_client as read_client
from tests.users.test_user_sessions import issue_session
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, refusal, seed_directed_team
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]

FACTORY = "/api/v1/factory/supervisor"
PRESETS = "/api/v1/agent-teams/presets"
USERS = "/api/v1/users"


@pytest.fixture(autouse=True)
def match_production_session(user_store):
    user_store.configure(autoflush=False)


def _removed_guard(guard, *values):
    return pytest.param(*(values or (guard,)), marks=[
        pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"The {guard} guard must hold."),
    ], id=f"without-{guard}")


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
    admin, _, member, actor, _, other_headers, member_headers = await setup_factory(user_store)
    assert (await read_client.get(FACTORY, headers=member_headers)).status_code == 403
    assert (await register(read_client, member_headers, actor)).status_code == 403
    assert refusal(await register(read_client, other_headers, actor)) == (403, "factory_supervisor_not_owned")
    async with user_store.begin() as db:
        (await db.get(MailExternalActor, actor)).owner_user_id = member
    assert refusal(await register(read_client, OPERATOR, actor)) == (403, "factory_supervisor_not_owned")
    async with user_store.begin() as db:
        (await db.get(MailExternalActor, actor)).owner_user_id = admin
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
    admin, _, _, actor, headers, other_headers, _ = await setup_factory(user_store)
    if browser:
        async with user_store.begin() as db:
            (await db.get(MailExternalActor, actor)).browser_user_id = admin
    skipped = AsyncMock()
    monkeypatch.setattr(factory_supervisor, "_check_registration_actor", skipped)
    monkeypatch.setattr(factory_supervisor, "sync_factory_supervisor", AsyncMock())
    response = await register(read_client, headers if browser else other_headers, actor)
    if skipped.await_count != 1 or response.status_code != 200:
        pytest.fail("The substituted eligibility guard did not admit the fixture registration.")
    expected = (409, "browser_actor_not_assignable") if browser else (403, "factory_supervisor_not_owned")
    assert refusal(response) == expected


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Registration needs the version predicate.")
async def test_registration_version_guard_removal(read_client, user_store, monkeypatch):
    _, _, _, actor, headers, _, _ = await setup_factory(user_store)
    assert (await register(read_client, headers, actor)).is_success
    update = factory_supervisor.update

    def update_without_version(model):
        return SimpleNamespace(where=lambda singleton, version: update(model).where(singleton))

    monkeypatch.setattr(factory_supervisor, "update", update_without_version)
    response = await register(read_client, headers, None)
    if response.status_code != 200:
        pytest.fail("The substituted version predicate did not admit the fixture update.")
    assert refusal(response) == (409, "factory_supervisor_binding_changed")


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
        assert await db.scalar(text(
            "SELECT count(*) FROM deck_compat_migrations WHERE name = 'v46_team_supervisor_binding_source'"
        )) == 1
    assert await team_binding(user_store, legacy) == (actor, "team", 0)
    assert await team_binding(user_store, inherited) == (actor, "factory", 0)


async def test_sync_team_lifecycle(read_client, user_store):
    admin, other, _, actor, headers, _, _ = await setup_factory(user_store)
    async with user_store() as db:
        own_actor = await make_actor(db, "team-supervisor")
    async with user_store.begin() as db:
        covered = await seed_directed_team(db, "Initially covered", admin)
        separate = await seed_directed_team(db, "Own Supervisor", admin)
        uncovered = await seed_directed_team(db, "Initially uncovered", other)
        (await db.get(MailExternalActor, own_actor)).owner_user_id = admin
    separate_url = f"{PRESETS}/{separate}/supervisor"
    assert (await read_client.put(separate_url, headers=headers, json={"actor_id": own_actor})).is_success
    assert (await register(read_client, headers, actor)).is_success
    assert await team_binding(user_store, covered) == (actor, "factory", 1)
    assert await team_binding(user_store, separate) == (own_actor, "team", 1)
    assert await team_binding(user_store, uncovered) == (None, None, 0)

    directors_url = f"{PRESETS}/{uncovered}/directors"
    added = await read_client.post(directors_url, headers=headers, json={"user_id": admin})
    assert added.status_code == 201
    assert await team_binding(user_store, uncovered) == (actor, "factory", 1)
    removed = await read_client.delete(f"{directors_url}/{admin}", headers=headers)
    assert removed.status_code == 204
    assert await team_binding(user_store, uncovered) == (None, None, 2)

    created = await read_client.post(PRESETS, headers=headers, json={"name": "New directed team", "slots": []})
    assert created.status_code == 200
    assert await team_binding(user_store, created.json()["id"]) == (actor, "factory", 1)

    assert (await read_client.put(separate_url, headers=headers, json={"actor_id": None})).is_success
    assert await team_binding(user_store, separate) == (actor, "factory", 3)
    assert (await read_client.put(separate_url, headers=headers, json={"actor_id": own_actor})).is_success
    assert await team_binding(user_store, separate) == (own_actor, "team", 4)
    async with user_store.begin() as db:
        assert await factory_supervisor.sync_factory_supervisor(
            db, recording_actor=derive_actor(actor_kind="system"),
        ) == {"bound": 0, "unbound": 0}
    assert await team_binding(user_store, separate) == (own_actor, "team", 4)


@pytest.mark.parametrize("remove_lock", [False, _removed_guard("legacy-binding-policy-lock", True)])
async def test_legacy_team_binding_serializes_with_factory_sync(
    read_client, user_store, signin_config, monkeypatch, remove_lock,
):
    admin, _, _, factory_actor, headers, _, _ = await setup_factory(user_store)
    async with user_store() as db:
        explicit_actor = await make_actor(db, "legacy-team-specific-actor")
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Legacy team binding", admin)
    assert (await register(read_client, headers, factory_actor)).is_success
    assert await team_binding(user_store, team_id) == (factory_actor, "factory", 1)

    steps = []
    policy_lock = team_directors_service.serialize_policy_write
    apply_binding = agent_team_supervisor_service.apply_binding

    async def observe_policy_lock(db):
        if remove_lock:
            steps.append("omitted")
        else:
            await policy_lock(db)
            steps.append("policy")

    async def observe_binding(*args, **kwargs):
        steps.append("apply")
        return await apply_binding(*args, **kwargs)

    monkeypatch.setattr(team_directors_service, "serialize_policy_write", observe_policy_lock)
    monkeypatch.setattr(agent_team_supervisor_service, "apply_binding", observe_binding)
    # The service is called directly: with sign-in the route takes the same lock first, which would hide this one.
    async with user_store() as db:
        await agent_team_supervisor_service.bind_supervisor(
            db, team_id, actor_id=explicit_actor, grace_seconds=None, set_grace=False)
    if remove_lock and "omitted" not in steps:
        pytest.fail("The fixture did not reach the legacy binding lock under test.")
    assert steps == ["policy", "apply"]
    async with user_store.begin() as db:
        await policy_lock(db)
        assert await factory_supervisor.sync_factory_supervisor(
            db, recording_actor=derive_actor(actor_kind="system"),
        ) == {"bound": 0, "unbound": 0}
    assert await team_binding(user_store, team_id) == (explicit_actor, "team", 2)


@pytest.mark.parametrize("remove", (False, True), ids=("demote", "remove"))
async def test_factory_coverage_ends_on_admin_role_loss(read_client, user_store, remove):
    admin, other, _, actor, headers, other_headers, _ = await setup_factory(user_store)
    async with user_store.begin() as db:
        team_ids = [await seed_directed_team(db, name, admin) for name in ("First", "Second")]
        for team_id in team_ids:
            db.add(TeamDirector(preset_id=team_id, user_id=other))
    assert (await register(read_client, headers, actor)).is_success
    if remove:
        response = await read_client.delete(f"{USERS}/{admin}", headers=other_headers)
        assert response.status_code == 204
    else:
        response = await read_client.patch(f"{USERS}/{admin}", headers=other_headers, json={"role": "member"})
        assert response.status_code == 200
    for team_id in team_ids:
        assert await team_binding(user_store, team_id) == (None, None, 2)


@pytest.mark.parametrize("guard_removed", [False, pytest.param(
    True, marks=(pytest.mark.removal_probe,
                 pytest.mark.xfail(strict=True, raises=AssertionError, reason="Sync requires an active admin owner.")),
)])
async def test_sync_rechecks_factory_admin_role(read_client, user_store, monkeypatch, guard_removed):
    admin, _, _, actor, headers, _, _ = await setup_factory(user_store)
    async with user_store.begin() as db:
        team_id = await seed_directed_team(db, "Reconciled team", admin)
    assert (await register(read_client, headers, actor)).is_success
    if guard_removed:
        monkeypatch.setattr(factory_supervisor, "is_active_admin", AsyncMock(return_value=True))
    async with user_store.begin() as db:
        (await db.get(FactoryUser, admin)).role = "member"
        await factory_supervisor.sync_factory_supervisor(db, recording_actor=derive_actor(actor_kind="system"))
    assert await team_binding(user_store, team_id) == (None, None, 2)
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(
            FactoryAuditEvent.sanitized_reason == "factory_supervisor_sync",
        ).order_by(FactoryAuditEvent.id.desc()).limit(1))
        assert event.actor_kind == "system"


@pytest.mark.parametrize("guard", ("caller-admin", "owner-admin", "initial-version"))
@pytest.mark.parametrize("guard_removed", [False, _removed_guard("eligibility-or-version", True)])
async def test_registration_rechecks_authority_and_initial_version(read_client, user_store, monkeypatch,
                                                                     guard, guard_removed):
    admin, _, member, actor, headers, _, _ = await setup_factory(user_store)
    actor_id, expected_version, expected = None, 0, (403, "admin_required")
    if guard == "caller-admin":
        policy_lock = factory_supervisor.serialize_policy_write

        async def demote_before_policy_lock(db):
            async with user_store.begin() as writer:
                (await writer.get(FactoryUser, admin)).role = "member"
            await policy_lock(db)

        monkeypatch.setattr(factory_supervisor, "serialize_policy_write", demote_before_policy_lock)
    if guard == "owner-admin":
        async with user_store.begin() as db:
            (await db.get(MailExternalActor, actor)).owner_user_id = member
        headers = OPERATOR
        actor_id, expected = actor, (403, "factory_supervisor_not_owned")
    if guard == "initial-version":
        expected_version, expected = 1, (409, "factory_supervisor_binding_changed")
    if guard_removed:
        if guard == "initial-version":
            monkeypatch.setattr(factory_supervisor, "_check_initial_registration_version", lambda _: None)
        else:
            monkeypatch.setattr(factory_supervisor, "is_active_admin", AsyncMock(return_value=True))
    response = await register(read_client, headers, actor_id, expected_version)
    if guard_removed and response.status_code != 200:
        pytest.fail("The substituted registration check did not admit the fixture request.")
    assert refusal(response) == expected


@pytest.mark.parametrize(("operation", "skip"), [
    ("register", None), ("registered", None), ("add", None), ("remove", None), ("unbind", None),
    _removed_guard("policy", "register", "policy"),
    _removed_guard("registration-actor", "register", "actor"),
    _removed_guard("registered-helper", "registered", "actor"),
    _removed_guard("add-policy", "add", "policy"),
    _removed_guard("add-registered-actor-call", "add", "add-call"),
    _removed_guard("add-team", "add", "team"),
    _removed_guard("role-removal-actor", "remove", "actor"),
    _removed_guard("role-removal-factory-actor", "remove", "factory-filter"),
    _removed_guard("unbind-policy", "unbind", "policy"),
    _removed_guard("unbind-registered-actor", "unbind", "actor"),
])
async def test_policy_and_actor_locks_precede_team_locks(read_client, user_store, monkeypatch, operation, skip):
    admin, other, _, actor, headers, _, _ = await setup_factory(user_store)
    principal = Principal(admin, "admin", "session", "api")
    expected = ["policy", "actor"]
    if operation in {"add", "remove", "unbind"}:
        async with user_store.begin() as db:
            director = admin if operation == "unbind" else other
            team_id = await seed_directed_team(db, "Lock order fixture", director)
            if operation == "remove":
                db.add(TeamDirector(preset_id=team_id, user_id=admin))
        if operation == "unbind":
            async with user_store() as db:
                team_actor = await make_actor(db, "team-binding-lock-fixture")
            binding = await read_client.put(f"{PRESETS}/{team_id}/supervisor", headers=OPERATOR,
                                            json={"actor_id": team_actor})
            assert binding.is_success
            expected.append("actor")
        expected.append("team")
    if operation != "register":
        assert (await register(read_client, headers, actor)).is_success
    if skip == "add-call":
        removed_call = AsyncMock()
        monkeypatch.setattr(factory_supervisor, "lock_registered_actor", removed_call)

    observed = []
    skipped = False
    async with user_store() as db:
        @event.listens_for(db.sync_session, "do_orm_execute")
        def watch(state):
            nonlocal skipped
            statement = state.statement
            if isinstance(statement, Update) and statement.table.name == "factory_users":
                step = "policy"
            elif isinstance(statement, Update) and statement.table.name == "agent_team_presets":
                step = "team"
            elif isinstance(statement, Select) and statement._for_update_arg is not None:
                model = statement.column_descriptions[0].get("entity")
                step = {MailExternalActor: "actor", AgentTeamPreset: "team"}.get(model)
            else:
                return
            if step is None:
                return
            if operation == "remove" and step == "actor" and skip != "actor":
                if skip == "factory-filter":
                    state.statement = select(MailExternalActor.id).where(
                        MailExternalActor.owner_user_id == other,
                    ).order_by(MailExternalActor.id).with_for_update()
                    skipped = True
                locked = state.invoke_statement().freeze()
                if actor in locked().scalars().all():
                    observed.append("actor")
                return locked()
            if step == skip and not skipped:
                skipped = True
                if step == "team":
                    statement = statement._generate()
                    statement._for_update_arg = None  # The fixture still needs the team row.
                    state.statement = statement
                else:
                    state.statement = select(literal(1))  # Drop the lock in this isolated transaction.
            else:
                observed.append(step)

        if operation == "register":
            await factory_supervisor.bind_factory_supervisor(
                db, principal=principal, actor_id=actor, expected_binding_version=0,
            )
        elif operation == "registered":
            await team_directors_service.serialize_policy_write(db)
            await factory_supervisor.lock_registered_actor(db)
        elif operation == "unbind":
            await agent_team_supervisor_service.bind_supervisor(db, team_id, actor_id=None, grace_seconds=None,
                                                                set_grace=False)
        else:
            operation_fn = (team_directors_service.add_director if operation == "add"
                            else team_directors_service.remove_director)
            await operation_fn(db, principal, team_id, other if operation == "remove" else admin)
            await db.commit()
    if skip == "add-call":
        skipped = removed_call.await_count == 1
    if skip and not skipped:
        pytest.fail("The fixture did not reach the lock under test.")
    assert observed[:len(expected)] == expected


@pytest.mark.parametrize("skip", (None, _removed_guard("policy-lock"), _removed_guard("sync")))
async def test_reconcile_tick_runs_with_policy_lock_and_system_attribution(user_store, monkeypatch, skip):
    from app.services.supervisor_sessions import reconcile

    calls = []
    sleeps = asyncio.Queue()
    tick = asyncio.Event()
    lock, sync = reconcile.serialize_policy_write, reconcile.sync_factory_supervisor

    async def sleep(seconds):
        sleeps.put_nowait(seconds)
        await tick.wait()
        tick.clear()

    async def observe_lock(db):
        calls.append("policy")
        await lock(db)

    async def observe_sync(db, *, recording_actor):
        calls.append(recording_actor["actor_kind"])
        return await sync(db, recording_actor=recording_actor)

    monkeypatch.setattr(reconcile, "asyncio", SimpleNamespace(
        sleep=sleep, create_task=asyncio.create_task, gather=asyncio.gather,
    ))
    monkeypatch.setattr(reconcile, "serialize_policy_write",
                        AsyncMock() if skip == "policy-lock" else observe_lock)
    monkeypatch.setattr(reconcile, "sync_factory_supervisor",
                        AsyncMock() if skip == "sync" else observe_sync)
    async with reconcile.reconcile_supervisor_sessions(user_store):
        assert calls == ["policy", "system"]
        assert await asyncio.wait_for(sleeps.get(), timeout=2) == 30
        tick.set()
        assert await asyncio.wait_for(sleeps.get(), timeout=2) == 30
    assert calls == ["policy", "system", "policy", "system"]


@pytest.mark.parametrize(("test_instance", "skip"), [
    (False, False), (True, False), _removed_guard("lifespan-start", False, True),
])
async def test_lifespan_starts_and_stops_reconcile_only_in_normal_controller(
    user_store, startup_calls, monkeypatch, skip, test_instance,
):
    from app import main
    from app.services import provider_upgrade

    calls = []

    @asynccontextmanager
    async def observe(sessions):
        assert sessions is user_store
        calls.append("start")
        try:
            yield
        finally:
            calls.append("stop")

    monkeypatch.setattr(main.settings, "test_instance", test_instance)
    monkeypatch.setattr(main, "AsyncSessionLocal", user_store)
    monkeypatch.setattr(main, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(main, "stop_live_snapshot_reads", AsyncMock())
    monkeypatch.setattr(provider_upgrade, "upgrade_providers", AsyncMock())
    for component in ("memory_diagnostics", "installation_runner_lifespan", "revocation_sweep", "campaign_finish_poller"):
        monkeypatch.setattr(main, component, lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(main, "reconcile_supervisor_sessions", nullcontext if skip else observe)
    async with main.lifespan(main.app):
        assert calls == ([] if test_instance else ["start"])
    assert calls == ([] if test_instance else ["start", "stop"])
