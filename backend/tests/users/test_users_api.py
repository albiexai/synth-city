"""Step 1 user management through the mounted API and an isolated database."""

import asyncio

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.router import router
from app.config import settings
from app.database import Base, _sqlite_columns, _sqlite_migrate_factory_users, get_db
from app.models.base import configure_sqlite_connection
from app.models.database import AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactoryUser, TeamDirector
from app.services import principal
from app.services.github_client import GithubUserProfile, github_client
from app.services.instance_identity import install_factory_instance
from tests.auth_clients import admin, anonymous, gated_app, member

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
USERS = "/api/v1/users"
OPERATOR = {"X-Synth-City-Operator-Token": "synthetic-task-six-key"}


def acting_as(user_id):
    return {"X-Fixture-User": str(user_id)}


@pytest_asyncio.fixture
async def user_store(tmp_path, request):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'users.db'}")
    if getattr(request, "param", True):
        event.listen(engine.sync_engine, "connect",
                     lambda connection, _: configure_sqlite_connection(connection))
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await install_factory_instance(connection)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def user_client(user_store, monkeypatch):
    """Made-up callers below the gate, for the files that still import this fixture. No test here uses it."""
    async def fixture_user(request, db):
        claimed_id = request.headers.get("X-Fixture-User")
        user = await db.get(FactoryUser, int(claimed_id)) if claimed_id else None
        if user and user.removed_at is None:
            return principal.Principal(user.id, user.role, "emergency_key", "api")
        return None

    async def isolated_db():
        async with user_store() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    monkeypatch.setattr(settings, "operator_token", OPERATOR["X-Synth-City-Operator-Token"])
    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [fixture_user, principal.operator_key_source])
    app = FastAPI()
    app.dependency_overrides[get_db] = isolated_db
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def seed_user(db, login, role="member", *, bootstrap=False):
    user = FactoryUser(github_login=login, display_name=login or "Director",
                       role=role, is_bootstrap=bootstrap)
    db.add(user)
    await db.flush()
    return user


async def seed_directed_team(db, name, user_id):
    team = AgentTeamPreset(name=name)
    db.add(team)
    await db.flush()
    db.add(TeamDirector(preset_id=team.id, user_id=user_id))
    return team.id


async def seed_slot(db, preset_id):
    slot = AgentTeamSlot(preset_id=preset_id, display_name="Fixture agent", provider="claude-code",
                         repo_id="fixture", repo_path="/fixture", repo_name="fixture")
    db.add(slot)
    await db.flush()
    return slot.id


async def policy_events(db):
    return (await db.scalars(
        select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "policy_change")
        .order_by(FactoryAuditEvent.id)
    )).all()


def refusal(response):
    detail = None if response.is_success else response.json().get("detail")
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


@pytest_asyncio.fixture
async def admin_client(user_store):
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as client:
            yield client


@pytest_asyncio.fixture
async def member_client(user_store):
    with gated_app(user_store) as app:
        async with user_store() as db, member(app, db) as client:
            yield client


async def _own_id(client):
    return (await client.get("/api/v1/auth/me")).json()["user_id"]


async def test_active_user_lifecycle_and_audit(admin_client, member_client, user_store, monkeypatch):
    async def profile(*, login):
        return GithubUserProfile(91, login, "Fixture Name", None, None)

    monkeypatch.setattr(github_client, "get_user_profile", profile)
    for name, value in {"github_oauth_client_id": "fixture-client", "github_oauth_client_secret": "fixture-secret",
                        "synth_city_public_url": "https://factory.invalid"}.items():
        monkeypatch.setattr(settings, name, value)
    async with user_store.begin() as db:
        await seed_user(db, None, "admin", bootstrap=True)
    payload = {"github_login": "fixture-user", "display_name": "Fixture Name", "role": "member"}
    response = await admin_client.post(USERS, json=payload | {"github_user_id": 91})
    assert response.status_code == 201
    user = response.json()
    user_id = user["id"]
    legacy = {"id": user_id, **payload, "is_bootstrap": False}
    assert user == {
        **legacy, "github_user_id": 91, "github_avatar_url": None, "removed_at": None, "last_signed_in_at": None,
    }
    assert refusal(await admin_client.post(USERS, json=payload | {"github_user_id": 91})) == (409, "user_exists")

    listing = await member_client.get(USERS)
    assert listing.status_code == 200
    assert {**user, "directed_preset_ids": []} in listing.json()
    assert sum(entry["is_bootstrap"] for entry in listing.json()) == 1

    patched = await admin_client.patch(f"{USERS}/{user_id}", json={"role": "admin", "display_name": "New name"})
    assert patched.status_code == 200
    assert patched.json() == {**legacy, "display_name": "New name", "role": "admin"}
    assert (await admin_client.delete(f"{USERS}/{user_id}")).status_code == 204
    assert user_id not in {entry["id"] for entry in (await member_client.get(USERS)).json()}

    async with user_store() as db:
        assert (await db.get(FactoryUser, user_id)).removed_at is not None
        audit = await policy_events(db)
        assert len(audit) == 3
        for entry in audit:
            assert (entry.actor_kind, entry.via, entry.team_preset_id) == ("operator", "api", None)
            assert f"user {user_id}." in entry.sanitized_reason


async def test_users_lists_each_users_directed_presets(member_client, user_store):
    async with user_store.begin() as db:
        first = await seed_user(db, "first", role="admin")
        second = await seed_user(db, "second")
        first_team = await seed_directed_team(db, "first team", first.id)
        second_team = await seed_directed_team(db, "second team", second.id)
        shared_team = await seed_directed_team(db, "shared team", first.id)
        db.add(TeamDirector(preset_id=shared_team, user_id=second.id))

    response = await member_client.get(USERS)
    assert response.status_code == 200
    assignments = {row["id"]: row["directed_preset_ids"] for row in response.json()}
    assert assignments[first.id] == [first_team, shared_team]
    assert assignments[second.id] == [second_team, shared_team]


@pytest_asyncio.fixture
async def login_migration_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'login-upgrade.db'}")
    event.listen(engine.sync_engine, "connect", lambda conn, _: configure_sqlite_connection(conn))
    try:
        async with engine.connect() as conn:
            await conn.execute(text("""CREATE TABLE factory_users (
                id INTEGER PRIMARY KEY, github_login VARCHAR, github_user_id BIGINT,
                github_avatar_url VARCHAR, removed_at DATETIME, UNIQUE (github_login)
            )"""))
            await conn.execute(text(
                "CREATE TABLE user_ref (id INTEGER PRIMARY KEY REFERENCES factory_users(id) ON DELETE CASCADE)"
            ))
            await conn.execute(text(
                "INSERT INTO factory_users (id, github_login, github_user_id) VALUES (1, 'Alice', 21), (2, 'alice', 22)"
            ))
            await conn.execute(text("INSERT INTO user_ref (id) VALUES (1), (2)"))
            await conn.commit()
            yield conn
    finally:
        await engine.dispose()


async def test_login_case_migration_refuses_collisions(login_migration_db):
    conn = login_migration_db
    columns = await _sqlite_columns(conn, "factory_users")
    with pytest.raises(RuntimeError, match="Case-insensitive GitHub login collision: 'Alice', 'alice'"):
        await _sqlite_migrate_factory_users(conn, columns)
    assert await _sqlite_columns(conn, "factory_users") == columns
    rows = (await conn.execute(text("SELECT id, github_login, github_user_id FROM factory_users ORDER BY id"))).all()
    assert rows == [(1, "Alice", 21), (2, "alice", 22)]
    assert (await conn.execute(text("SELECT id FROM user_ref ORDER BY id"))).scalars().all() == [1, 2]
    assert await conn.scalar(text("PRAGMA foreign_keys")) == 1


async def test_login_case_migration_ignores_removed(login_migration_db):
    conn = login_migration_db
    await conn.execute(text("UPDATE factory_users SET removed_at=CURRENT_TIMESTAMP WHERE id=1"))
    await _sqlite_migrate_factory_users(conn, await _sqlite_columns(conn, "factory_users"))
    await _sqlite_migrate_factory_users(conn, await _sqlite_columns(conn, "factory_users"))
    assert "last_signed_in_at" in await _sqlite_columns(conn, "factory_users")
    assert (await conn.execute(text("SELECT id FROM user_ref ORDER BY id"))).scalars().all() == [1, 2]
    assert (await conn.execute(text("PRAGMA foreign_key_check"))).all() == []
    with pytest.raises(IntegrityError):
        await conn.execute(text("INSERT INTO factory_users (id, github_login) VALUES (3, 'ALICE')"))
    await conn.execute(text("UPDATE factory_users SET removed_at=CURRENT_TIMESTAMP WHERE id=2"))
    await conn.execute(text("INSERT INTO factory_users (id, github_login) VALUES (3, 'Alice')"))


@pytest.mark.parametrize(("method", "path", "payload"), [
    ("POST", USERS, {"github_login": "new-user", "display_name": "New User", "role": "member"}),
    ("PATCH", f"{USERS}/1", {"role": "member"}),
    ("DELETE", f"{USERS}/1", None),
])
async def test_user_writes_require_an_admin(user_store, method, path, payload):
    with gated_app(user_store) as app:
        async with user_store() as db, member(app, db) as person, anonymous(app) as nobody:
            assert refusal(await nobody.request(method, path, json=payload)) == (401, "signin_required")
            assert refusal(await person.request(method, path, json=payload)) == (403, "admin_required")


async def test_bootstrap_user_cannot_be_demoted_or_removed(admin_client, user_store):
    async with user_store.begin() as db:
        bootstrap = await seed_user(db, None, "admin", bootstrap=True)
    path = f"{USERS}/{bootstrap.id}"
    assert refusal(await admin_client.patch(path, json={"role": "member"})) == (409, "bootstrap_user_fixed")
    assert refusal(await admin_client.delete(path)) == (409, "bootstrap_user_fixed")
    assert (await admin_client.patch(path, json={"display_name": "Operator"})).status_code == 200


async def test_last_active_admin_cannot_be_demoted_or_removed(admin_client):
    path = f"{USERS}/{await _own_id(admin_client)}"
    assert refusal(await admin_client.patch(path, json={"role": "member"})) == (409, "last_admin")
    assert refusal(await admin_client.delete(path)) == (409, "last_admin")


async def test_concurrent_admin_changes_leave_one_active_admin(user_store):
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as first, admin(app, db) as second:
            first_path, second_path = f"{USERS}/{await _own_id(first)}", f"{USERS}/{await _own_id(second)}"
            responses = await asyncio.gather(
                first.patch(first_path, json={"role": "member"}), second.delete(second_path),
            )
    assert sorted(response.status_code for response in responses) in ([200, 409], [204, 409])
    assert refusal(next(response for response in responses if response.status_code == 409)) == (409, "last_admin")
    async with user_store() as db:
        assert await db.scalar(select(func.count()).select_from(FactoryUser).where(
            FactoryUser.role == "admin", FactoryUser.removed_at.is_(None))) == 1


async def test_user_removal_preserves_all_affected_teams(admin_client, user_store):
    async with user_store.begin() as db:
        await seed_user(db, None, "admin", bootstrap=True)
        departing = await seed_user(db, "departing-director")
        successor = await seed_user(db, "successor")
        teams = [AgentTeamPreset(name="North"), AgentTeamPreset(name="South")]
        db.add_all(teams)
        await db.flush()
        db.add_all(TeamDirector(preset_id=team.id, user_id=departing.id) for team in teams)

    path = f"{USERS}/{departing.id}"
    denied = await admin_client.delete(path)
    assert refusal(denied) == (409, "last_team_director")
    assert denied.json()["detail"]["team_ids"] == [team.id for team in teams]
    async with user_store.begin() as db:
        assert (await db.get(FactoryUser, departing.id)).removed_at is None
        db.add_all(TeamDirector(preset_id=team.id, user_id=successor.id) for team in teams)

    assert (await admin_client.delete(path)).status_code == 204
    async with user_store() as db:
        remaining = (await db.scalars(select(TeamDirector).order_by(TeamDirector.preset_id))).all()
        assert [(entry.preset_id, entry.user_id) for entry in remaining] == [
            (team.id, successor.id) for team in teams
        ]
        events = await policy_events(db)
        assert {entry.team_preset_id for entry in events} == {team.id for team in teams}
        assert all(f"user {departing.id}." in entry.sanitized_reason for entry in events)
