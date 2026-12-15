"""Managed launch through the API and reservation service, with fake host effects."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import read_authority
from app.database import Base, get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactorySupervisorBinding, FactoryUser,
    MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services.principal import Principal
from app.services.supervisor_sessions import service
from app.services.user_sessions import create_session
from tests.users.test_user_sessions import signin_config as signin_config


class FakeSpawner:
    def __init__(self):
        self.calls = []
        self.kills = []
        self.failure = None
        self.pane_id = "%42"

    def spawn_session(self, provider, options, **kwargs):
        self.calls.append((provider, options, kwargs))
        if self.failure:
            raise self.failure
        return {"session_name": kwargs["session_name"], "pane_id": self.pane_id, "pane_pid": 123}

    def kill_session(self, name, *, supervisor):
        self.kills.append((name, supervisor))
        return {"killed": True}


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch, signin_config):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'launch.db'}", hide_parameters=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with sessions() as db:
        db.add_all([
            FactoryUser(id=1, display_name="Owner", role="member"),
            FactoryUser(id=2, display_name="Admin", role="admin"),
            FactoryUser(id=3, display_name="Another member", role="member"),
            AgentTeamPreset(id=1, name="Directed team"),
            AgentTeamPreset(id=2, name="Other team"),
            TeamGithubScope(id=1, preset_id=1, repo_owner="example", repo_name="test", repo_path=str(tmp_path)),
            TeamGithubScope(id=2, preset_id=2, repo_owner="example", repo_name="test", repo_path=str(tmp_path)),
            TeamDirector(preset_id=1, user_id=1),
        ])
        await db.commit()
    spawner = FakeSpawner()
    checkout = AsyncMock(return_value=tmp_path)
    monkeypatch.setattr(service, "uses_agent_config", lambda provider: False)
    monkeypatch.setattr(service.github_workspace_service, "prepare_supervisor_checkout", checkout)
    monkeypatch.setattr(service, "read_proc_stat", lambda pid: (1, "2222") if pid == 123 else None)
    yield SimpleNamespace(
        sessions=sessions, principal=Principal(1, "member", "session", "api"),
        payload=service.SupervisorLaunch(preset_id=1, scope_id=1, provider="codex-cli"),
        spawner=spawner, checkout=checkout, path=tmp_path,
    )
    await engine.dispose()


async def _launch(env, *, principal=None, payload=None):
    async with env.sessions() as db:
        return await service.launch(
            db, principal or env.principal, payload or env.payload, spawner=env.spawner,
        )


async def _owned_binding(env, *, owner=1, source="team", checked=None, via="token"):
    async with env.sessions() as db:
        actor = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=owner)
        team = await db.get(AgentTeamPreset, 1)
        team.supervisor_actor_id = actor.id
        team.supervisor_binding_source = source
        team.supervisor_checked_at = checked
        team.supervisor_checkin_via = via
        await db.commit()
        return actor.id


@pytest.mark.asyncio
async def test_reservation_is_committed_before_any_spawn(env):
    async def verify_reservation(scope, actor_id):
        async with env.sessions() as db:
            team = await db.get(AgentTeamPreset, 1)
            actor = await db.get(MailExternalActor, actor_id)
            row = await db.scalar(select(SupervisorSession))
            assert team.supervisor_actor_id == actor_id
            assert actor.owner_user_id == 1
            assert row.actor_id == actor_id and row.state == "starting"
            assert env.spawner.calls == []
        return env.path

    env.checkout.side_effect = verify_reservation
    async with env.sessions() as db:
        db.add(AgentTeamSlot(
            preset_id=1, display_name="Configured Claude", repo_id="repo", repo_path=str(env.path),
            repo_name="test", provider="claude-code",
            launch_options={"platform": "bedrock", "aws_region": "us-east-1", "bedrock_model": "fixture-model",
                            "prompt": "Do not copy this", "skip_permissions": True},
        ))
        await db.commit()
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": "claude-code"}))
    assert row.state == "running" and row.pane_id == "%42" and row.pane_pid == 123
    assert row.pane_proc_start == "2222" and row.boot_id and row.verified_at
    assert len(env.spawner.calls) == 1
    provider, options, args = env.spawner.calls[0]
    assert provider == "claude-code" and options.session_id == row.harness_session_id
    assert options.platform == "bedrock" and options.bedrock_model == row.model == "fixture-model"
    assert options.directory == str(env.path) and options.prompt is None and not options.skip_permissions
    assert args["session_name"] == f"synth-supervisor-{row.actor_id}-{row.id}"
    assert args["supervisor"] is True
    assert args["extra_env"] == {"SYNTH_CITY_SUPERVISOR_SESSION_ID": str(row.id)}
    async with env.sessions() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "supervisor_session.launch"))
        assert event.after_values == {
            "supervisor_actor_id": row.actor_id, "provider": "claude-code",
            "slot_model": "fixture-model", "supervisor_status": "running",
        }


@pytest.mark.asyncio
async def test_two_launches_reserve_once(env):
    reserved = asyncio.Event()
    proceed = asyncio.Event()

    async def pause_checkout(*args):
        if not reserved.is_set():
            reserved.set()
            await proceed.wait()
        return env.path

    env.checkout.side_effect = pause_checkout
    first = asyncio.create_task(_launch(env))
    try:
        await asyncio.wait_for(reserved.wait(), 5)
        async with env.sessions() as duplicate:
            duplicate.flush = AsyncMock(side_effect=AssertionError("Duplicate launch reached a write"))
            with pytest.raises(service.SupervisorSessionError, match="^supervisor_session_active$"):
                await service.launch(duplicate, env.principal, env.payload, spawner=env.spawner)
            duplicate.flush.assert_not_awaited()
    finally:
        proceed.set()
        await first
    async with env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(MailExternalActor)) == 1
        assert await db.scalar(select(func.count()).select_from(SupervisorSession)) == 1
    assert len(env.spawner.calls) == 1


@pytest.mark.parametrize("role", ["member", "admin"])
@pytest.mark.asyncio
async def test_non_director_cannot_launch_even_as_admin(env, role):
    with pytest.raises(service.SupervisorSessionError, match="^not_team_director$") as caught:
        await _launch(env, principal=Principal(2, role, "session", "api"))
    assert caught.value.status == 403
    env.checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_emergency_key_is_not_a_launch_credential(env):
    with pytest.raises(service.SupervisorSessionError, match="^signin_required$"):
        await _launch(env, principal=Principal(1, "admin", "emergency_key", "api"))
    env.checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_team_scope_is_refused(env):
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_scope_mismatch$"):
        await _launch(env, payload=env.payload.model_copy(update={"scope_id": 2}))
    env.checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_teams_direct_actor_binding_is_not_overwritten(env):
    original = await _owned_binding(env, owner=3)
    with pytest.raises(service.SupervisorSessionError, match="^team_has_other_supervisor$"):
        await _launch(env)
    async with env.sessions() as db:
        assert (await db.get(AgentTeamPreset, 1)).supervisor_actor_id == original
        assert await db.scalar(select(func.count()).select_from(MailExternalActor)) == 1
    env.checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_recent_external_checkin_requires_explicit_confirmation(env):
    actor = await _owned_binding(env, checked=datetime.utcnow())
    with pytest.raises(service.SupervisorSessionError, match="^external_supervisor_recent$"):
        await _launch(env)
    env.checkout.assert_not_awaited()
    row = await _launch(env, payload=env.payload.model_copy(update={"confirm_external_stopped": True}))
    assert row.actor_id == actor


@pytest.mark.asyncio
async def test_recent_managed_checkin_does_not_block_relaunch(env):
    actor = await _owned_binding(env, checked=datetime.utcnow(), via="pane")
    first = await _launch(env)
    async with env.sessions() as db:
        row = await db.get(SupervisorSession, first.id)
        row.state, row.ended_at = "lost", datetime.utcnow()
        await db.commit()
    second = await _launch(env)
    assert first.actor_id == second.actor_id == actor
    assert first.tmux_session != second.tmux_session


@pytest.mark.asyncio
async def test_failed_spawn_restores_the_replaced_factory_binding(env):
    inherited_actor = await _owned_binding(env, owner=2, source="factory")
    async with env.sessions() as db:
        db.add_all([TeamDirector(preset_id=1, user_id=2), FactorySupervisorBinding(id=1, actor_id=inherited_actor)])
        await db.commit()
    env.spawner.failure = RuntimeError("Test failure")
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_failed$"):
        await _launch(env)
    async with env.sessions() as db:
        team = await db.get(AgentTeamPreset, 1)
        row = await db.scalar(select(SupervisorSession))
        assert team.supervisor_actor_id == inherited_actor and team.supervisor_binding_source == "factory"
        assert row.state == "failed" and row.ended_at is not None
    assert env.spawner.kills == []


@pytest.mark.asyncio
async def test_launch_rechecks_actor_after_checkout(env):
    async def revoke_during_checkout(scope, actor_id):
        async with env.sessions() as db:
            actor = await db.get(MailExternalActor, actor_id)
            actor.revoked_at = datetime.utcnow()
            await db.commit()
        return env.path

    env.checkout.side_effect = revoke_during_checkout
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_context_changed$"):
        await _launch(env)
    assert env.spawner.calls == []


@pytest.mark.asyncio
async def test_failed_launch_cannot_overwrite_a_newer_binding_version(env):
    async def renew_binding(scope, actor_id):
        async with env.sessions() as db:
            team = await db.get(AgentTeamPreset, 1)
            assert team.supervisor_actor_id == actor_id
            team.supervisor_binding_version += 1
            await db.commit()
        return env.path

    env.checkout.side_effect = renew_binding
    env.spawner.failure = RuntimeError("Test failure after a newer binding")
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_failed$"):
        await _launch(env)
    async with env.sessions() as db:
        team = await db.get(AgentTeamPreset, 1)
        row = await db.scalar(select(SupervisorSession))
        assert team.supervisor_actor_id == row.actor_id and team.supervisor_binding_version == 2


@pytest.mark.asyncio
async def test_failed_identity_verification_kills_only_on_supervisor_server(env):
    env.spawner.pane_id = None
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_identity_unproven$"):
        await _launch(env)
    async with env.sessions() as db:
        row = await db.scalar(select(SupervisorSession))
        assert row.state == "failed" and row.ended_at
    assert env.spawner.kills == [(row.tmux_session, True)]


@pytest.mark.asyncio
async def test_spawn_timeout_retains_reservation(env):
    timeout = RuntimeError("The launch result was lost")
    timeout.__cause__ = TimeoutExpired("tmux", 10)
    env.spawner.failure = timeout
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_unconfirmed$"):
        await _launch(env)
    async with env.sessions() as db:
        row = await db.scalar(select(SupervisorSession))
        assert row.state == "starting" and row.ended_at is None
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_session_active$"):
        await _launch(env)
    assert len(env.spawner.calls) == 1 and not env.spawner.kills


@pytest.mark.asyncio
async def test_api_launch_and_reads_require_the_expected_authority(env, monkeypatch, signin_config):
    from app.api.v1 import supervisor_sessions

    async def fixture_db():
        async with env.sessions() as db:
            yield db

    # Keep route and read authority real. Inject the fake only into the endpoint's launch call.
    real_launch = service.launch

    async def launch_with_fake(db, principal, request):
        return await real_launch(db, principal, request, spawner=env.spawner)

    monkeypatch.setattr(supervisor_sessions.service, "launch", launch_with_fake)
    monkeypatch.setattr(read_authority, "_read_db", asynccontextmanager(lambda request: fixture_db()))
    monkeypatch.setitem(app.dependency_overrides, get_db, fixture_db)
    async with env.sessions() as db:
        tokens = [await create_session(db, user_id, "browser", None) for user_id in (1, 2, 3)]
        await db.commit()
    owner, admin, other = ({"X-Synth-City-User-Session": token} for token in tokens)
    url = "/api/v1/supervisor-sessions"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(url, json=env.payload.model_dump(), headers=admin)
        assert response.status_code == 403 and response.json()["detail"] == "not_team_director"
        response = await client.post(url, json=env.payload.model_dump(), headers=owner)
        assert response.status_code == 201, response.text
        session_url = f"{url}/{response.json()['id']}"
        async with env.sessions() as db:
            event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "supervisor_session.launch"))
            assert event.actor_user_id == 1
        assert (await client.get(session_url, headers=owner)).status_code == 200
        assert (await client.get(session_url, headers=admin)).status_code == 200
        assert (await client.get(session_url, headers=other)).status_code == 404
        assert (await client.get(url, headers=other)).json() == []
        emergency = {"X-Synth-City-Operator-Token": signin_config.operator_token}
        assert (await client.get(url, headers=emergency)).status_code == 403
        assert (await client.post(url, headers=emergency, json=env.payload.model_dump())).status_code == 403
        signin_config.github_oauth_client_secret = ""
        for method, path in (("GET", url), ("GET", session_url), ("POST", url)):
            response = await client.request(method, path, json=env.payload.model_dump())
            assert response.status_code == 409 and response.json()["detail"] == "supervisor_sessions_require_signin"
    assert len(env.spawner.calls) == 1
