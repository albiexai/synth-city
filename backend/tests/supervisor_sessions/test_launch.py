"""Managed launch through the API and reservation service, with fake host effects."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from inspect import getsource, getsourcefile
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import read_authority
from app.config import Settings, settings
from app.database import Base, get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactorySupervisorBinding, FactoryUser,
    MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services import agent_mail_install_service as mail_install
from app.services.agent_bridge import spawn
from app.services import agent_config_client
from app.services.agent_config_client import AgentConfigBusy, AgentConfigError
from app.services.agent_config_settings import AgentConfigSettings
from app.services.installation.settings_view import settings_report
from app.services.principal import Principal
from app.services.providers import get_provider
from app.services.providers.launch_contract import PROVIDER_REASONING_EFFORTS
from app.services.supervisor_sessions import service, tmux
from app.services.supervisor_sessions.charter import charter
from app.services.user_sessions import create_session
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = pytest.mark.usefixtures("signin_config")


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
            TeamGithubScope(id=2, preset_id=2, repo_owner="example", repo_name="other", repo_path=str(tmp_path)),
            TeamDirector(preset_id=1, user_id=1),
        ])
        await db.commit()
    spawner = FakeSpawner()
    checkout = AsyncMock(return_value=tmp_path)
    install_mail = AsyncMock()
    monkeypatch.setattr(service, "uses_agent_config", lambda provider: False)
    monkeypatch.setattr(service, "ensure_supervisor_mail", install_mail)
    monkeypatch.setattr(service, "supervisor_tmux_problem", lambda: None)
    mail_check = Mock(return_value=SimpleNamespace(returncode=10))
    monkeypatch.setattr(service, "subprocess", SimpleNamespace(run=mail_check, SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(service.github_workspace_service, "prepare_supervisor_checkout", checkout)
    monkeypatch.setattr(service, "read_proc_stat", lambda pid: (1, "2222") if pid == 123 else None)
    yield SimpleNamespace(
        sessions=sessions, principal=Principal(1, "member", "session", "api"),
        payload=service.SupervisorLaunch(preset_id=1, scope_id=1, provider="codex-cli"),
        spawner=spawner, checkout=checkout, path=tmp_path, install_mail=install_mail,
        mail_check=mail_check,
    )
    await engine.dispose()


# The Supervisor server answers, and it has no pane. A launch asks it about sessions that failed or were lost.
NO_PANES = SimpleNamespace(panes=dict, boot_id=lambda: "fixture-boot", process_matches=lambda pid, start: False)


async def _launch(env, *, principal=None, payload=None, **options):
    async with env.sessions() as db:
        return await service.launch(
            db, principal or env.principal, payload or env.payload, spawner=env.spawner, **options,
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
@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
async def test_launch_prepares_mail_before_starting_the_supervisor(env, provider):
    def install_before_spawning(_):
        assert not env.spawner.calls

    env.install_mail.side_effect = install_before_spawning
    await _launch(env, payload=env.payload.model_copy(update={"provider": provider}))
    env.install_mail.assert_awaited_once_with(provider)
    [(_, _, spawn_options)] = env.spawner.calls
    assert set(spawn_options["extra_env"]) == {"SYNTH_CITY_SUPERVISOR_SESSION_ID"}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,problem", [
    ("absent", None), ("present", None), ("usage", "supervisor_tmux_wrapper_missing"), ("", "supervisor_tmux_unavailable"),
])
async def test_launch_asks_the_wrapper_after_the_authority_and_before_the_checkout(env, monkeypatch, answer, problem):
    calls = []

    def run(argv, **options):
        calls.append(argv)
        usage = answer == "usage"
        return subprocess.CompletedProcess(argv, int(usage), "" if usage else answer, "usage: tmux [-2]\n" if usage else "")

    monkeypatch.setattr(service, "supervisor_tmux_problem", tmux.supervisor_tmux_problem)
    monkeypatch.setattr(tmux, "subprocess", SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError))
    with pytest.raises(service.SupervisorSessionError, match="^not_team_director$"):
        await _launch(env, principal=Principal(3, "member", "session", "api"))
    assert calls == []
    if problem is None:
        assert (await _launch(env)).state == "running"
    else:
        with pytest.raises(service.SupervisorSessionError) as caught:
            await _launch(env)
        assert (caught.value.code, caught.value.failure_code) == (problem, None)
        async with env.sessions() as db:
            assert (await db.scalar(select(SupervisorSession))).state == "failed"
        env.checkout.assert_not_awaited()
        env.install_mail.assert_not_awaited()
        assert not env.spawner.calls
    assert calls == [["tmux", "--supervisor-server", "--probe-socket-state"]]


@pytest.mark.asyncio
async def test_reservation_is_committed_before_any_spawn(env):
    async def verify_reservation(scope, actor_id, *, actor_display_name):
        async with env.sessions() as db:
            team = await db.get(AgentTeamPreset, 1)
            actor = await db.get(MailExternalActor, actor_id)
            row = await db.scalar(select(SupervisorSession))
            assert team.supervisor_actor_id == actor_id
            assert actor.owner_user_id == 1 and actor_display_name == actor.display_name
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
            "slot_model": "fixture-model", "supervisor_status": "running", "permission_mode": "unattended",
        }


def _model_slot(env, slot_id, name, options, *, provider="codex-cli", preset_id=1, enabled=True):
    return AgentTeamSlot(
        id=slot_id, preset_id=preset_id, display_name=name, repo_id="repo", repo_path=str(env.path),
        repo_name="test", provider=provider, enabled=enabled, launch_options=options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("default_options, expected_model, expected_effort", [
    ({"model": "fixture-default", "reasoning_effort": "high"}, "fixture-default", "high"),
    ({"platform": "bedrock", "bedrock_model": "fixture-bedrock"}, "fixture-bedrock", None),
    ({"reasoning_effort": "medium"}, None, "medium"),
])
async def test_launch_options_describe_the_actual_first_enabled_slot(env, default_options, expected_model, expected_effort):
    async with env.sessions() as db:
        db.add_all([
            _model_slot(env, 1, "Disabled", {"model": "fixture-disabled"}, enabled=False),
            _model_slot(env, 2, "Default", {**default_options, "prompt": "internal fixture prompt", "aws_profile": "private-fixture-profile"}),
            _model_slot(env, 3, "Builder", {"model": "fixture-other"}),
            _model_slot(env, 4, "Reviewer", {"model": "fixture-other"}),
            _model_slot(env, 5, "Different provider", {"model": "fixture-claude"}, provider="claude-code"),
            _model_slot(env, 6, "Other team", {"model": "fixture-unrelated"}, preset_id=2),
        ])
        await db.commit()
        preview = await service.launch_options(db, env.principal, 1, "codex-cli")
        compatible = default_options.get("platform") != "bedrock"
        expected_choices = []
        if expected_model:
            expected_choices.append({"model": expected_model, "slot_names": ["Default"], "selectable": True})
        expected_choices.append({"model": "fixture-other", "slot_names": ["Builder", "Reviewer"], "selectable": compatible})
        assert preview.model_dump() == {
            "default_model": expected_model, "default_effort": expected_effort, "team_models": expected_choices,
            "permission_modes": ["unattended", "ask"], "efforts": ["low", "medium", "high", "xhigh"], "host_warning": None,
        }
        empty = await service.launch_options(db, env.principal, 1, "claude-code")
        assert empty.model_dump() == {
            "default_model": "fixture-claude", "default_effort": None,
            "team_models": [{"model": "fixture-claude", "slot_names": ["Different provider"], "selectable": True}],
            "permission_modes": ["unattended", "ask"], "efforts": ["low", "medium", "high", "xhigh", "max"], "host_warning": None,
        }
    row = await _launch(env)
    assert (row.model, row.effort) == (expected_model, expected_effort)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex-cli", "claude-code"])
async def test_launch_options_disable_models_with_incompatible_platform_settings(env, provider):
    default = {"platform": "bedrock", "aws_region": "fixture-region", "aws_profile": "fixture-profile"}
    async with env.sessions() as db:
        db.add_all([
            _model_slot(env, 1, "Default", {**default, "bedrock_model": "fixture-default"}, provider=provider),
            _model_slot(env, 2, "Other platform", {"model": "fixture-other-platform"}, provider=provider),
            _model_slot(env, 3, "Other region", {**default, "aws_region": "other-region", "bedrock_model": "fixture-other-region"}, provider=provider),
            _model_slot(env, 4, "Other profile", {**default, "aws_profile": "other-profile", "bedrock_model": "fixture-other-profile"}, provider=provider),
            _model_slot(env, 5, "Other platform duplicate", {"model": "fixture-shared"}, provider=provider),
            _model_slot(env, 6, "Matching", {**default, "aws_region": " fixture-region ", "bedrock_model": "fixture-shared"}, provider=provider),
            _model_slot(env, 7, "Disabled match", {**default, "bedrock_model": "fixture-other-platform"}, provider=provider, enabled=False),
            _model_slot(env, 8, "Disabled only", {**default, "bedrock_model": "fixture-disabled"}, provider=provider, enabled=False),
        ])
        await db.commit()
        preview = await service.launch_options(db, env.principal, 1, provider)
    assert preview.model_dump() == {
        "default_model": "fixture-default", "default_effort": None,
        "team_models": [
            {"model": "fixture-default", "slot_names": ["Default"], "selectable": True},
            {"model": "fixture-other-platform", "slot_names": ["Other platform"], "selectable": False},
            {"model": "fixture-other-region", "slot_names": ["Other region"], "selectable": False},
            {"model": "fixture-other-profile", "slot_names": ["Other profile"], "selectable": False},
            {"model": "fixture-shared", "slot_names": ["Other platform duplicate", "Matching"], "selectable": True},
        ],
        "permission_modes": ["unattended", "ask"], "efforts": list(PROVIDER_REASONING_EFFORTS[provider]), "host_warning": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("model, accepted", [
    ("fixture-matching", True), ("fixture-incompatible", False), ("fixture-shared", True),
    ("fixture-disabled-match", True), ("fixture-disabled-mismatch", False), ("fixture-unknown", True),
])
async def test_explicit_launch_models_use_the_inherited_configuration(env, model, accepted):
    async with env.sessions() as db:
        db.add_all([
            _model_slot(env, 1, "Default", {"model": "fixture-default"}),
            _model_slot(env, 2, "Matching", {"model": "fixture-matching"}),
            _model_slot(env, 3, "Other platform", {"platform": "bedrock", "bedrock_model": "fixture-incompatible"}),
            _model_slot(env, 4, "Disabled duplicate", {"model": "fixture-incompatible"}, enabled=False),
            _model_slot(env, 5, "Other platform duplicate", {"platform": "bedrock", "bedrock_model": "fixture-shared"}),
            _model_slot(env, 6, "Matching duplicate", {"model": "fixture-shared"}),
            _model_slot(env, 7, "Disabled compatible", {"model": "fixture-disabled-match"}, enabled=False),
            _model_slot(env, 8, "Disabled incompatible", {"platform": "bedrock", "bedrock_model": "fixture-disabled-mismatch"}, enabled=False),
        ])
        await db.commit()
    payload = env.payload.model_copy(update={"model": model})
    if accepted:
        row = await _launch(env, payload=payload)
        assert row.model == model and len(env.spawner.calls) == 1
    else:
        with pytest.raises(service.SupervisorSessionError, match="^supervisor_model_incompatible$") as caught:
            await _launch(env, payload=payload)
        assert caught.value.status == 409
        env.checkout.assert_not_awaited()
        assert not env.spawner.calls
        async with env.sessions() as db:
            assert await db.scalar(select(func.count()).select_from(SupervisorSession)) == 0
            assert await db.scalar(select(func.count()).select_from(MailExternalActor)) == 0


@pytest.mark.asyncio
async def test_launch_rechecks_model_compatibility_after_checkout(env):
    async with env.sessions() as db:
        db.add_all([
            _model_slot(env, 1, "Default", {"model": "fixture-default"}),
            _model_slot(env, 2, "Matching", {"model": "fixture-choice"}),
        ])
        await db.commit()

    async def change_configuration(*args, **kwargs):
        async with env.sessions() as db:
            slot = await db.get(AgentTeamSlot, 2)
            slot.launch_options = {"platform": "bedrock", "bedrock_model": "fixture-choice"}
            await db.commit()
        return env.path

    env.checkout.side_effect = change_configuration
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_model_incompatible$"):
        await _launch(env, payload=env.payload.model_copy(update={"model": "fixture-choice"}))
    assert not env.spawner.calls
    async with env.sessions() as db:
        record = await db.scalar(select(SupervisorSession))
        assert record.state == "failed" and record.end_reason == "supervisor_model_incompatible"


@pytest.mark.asyncio
async def test_two_launches_reserve_once(env):
    reserved = asyncio.Event()
    proceed = asyncio.Event()

    async def pause_checkout(*args, **kwargs):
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
    second = await _launch(env, probe=NO_PANES)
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


_FAKE_SECRET, _FAKE_PATH = "FAKE-TOKEN-2564", "/srv/private/FAKE-PATH-2564"


class _UntrustedCodeError(AgentConfigError):
    code = f"agent_config_{_FAKE_SECRET}"


def _step_failure(env, monkeypatch, step):
    error = RuntimeError(f"failed at {_FAKE_PATH} with {_FAKE_SECRET}")
    if step == "checkout":
        env.checkout.side_effect = error
    elif step == "trust_helper_busy":
        # #2563: the real helper client, answering as the helper does while Claude Code runs under the agent user.
        def run(argv, **kwargs):
            assert json.loads(kwargs["input"]) == {"operation": "folder_trust", "provider": "claude-code", "folder": str(env.path)}
            return subprocess.CompletedProcess(argv, 75, '{"ok": false, "error": "agent_config_busy"}\n', "")
        monkeypatch.setattr(type(settings), "agent_config", property(lambda _: AgentConfigSettings()))
        monkeypatch.setattr(agent_config_client.subprocess, "run", run)
        monkeypatch.setattr(service, "uses_agent_config", lambda provider: provider == "claude-code")
        env.payload = service.SupervisorLaunch(preset_id=1, scope_id=1, provider="claude-code")
    elif step.startswith("trust"):
        def helper(provider, checkout):
            raise AgentConfigBusy() if step == "trust_busy" else _UntrustedCodeError()
        monkeypatch.setattr(service, "uses_agent_config", lambda provider: True)
        monkeypatch.setattr(service, "prepare_workspace_trust_via_helper", helper)
    elif step == "mail":
        env.install_mail.side_effect = error
    else:
        env.spawner.failure = error


@pytest.mark.parametrize("step, logged_step, exception, logged_code, failure_code", [
    ("checkout", "checkout", "RuntimeError", "none", "supervisor_checkout_failed"),
    ("trust_busy", "trust", "AgentConfigBusy", "agent_config_busy", "supervisor_trust_busy"),
    ("trust_helper_busy", "trust", "AgentConfigBusy", "agent_config_busy", "supervisor_trust_busy"),
    ("trust_refused", "trust", "_UntrustedCodeError", "none", "supervisor_trust_refused"),
    ("mail", "mail", "RuntimeError", "none", "supervisor_mail_unavailable"),
    ("spawn", "spawn", "RuntimeError", "none", "supervisor_spawn_failed"),
])
@pytest.mark.asyncio
async def test_failed_launch_step_is_logged_and_named(
    env, monkeypatch, caplog, step, logged_step, exception, logged_code, failure_code,
):
    _step_failure(env, monkeypatch, step)
    with caplog.at_level("WARNING", logger=service.logger.name):
        with pytest.raises(service.SupervisorSessionError) as caught:
            await _launch(env)
    # `detail` stays the code older clients know; only the new field names the step.
    assert (caught.value.code, caught.value.failure_code) == ("supervisor_launch_failed", failure_code)
    [record] = [record for record in caplog.records if record.name == service.logger.name]
    assert record.levelname == "WARNING"
    message = record.getMessage()
    assert f"step={logged_step} exception={exception} code={logged_code} " in message
    assert f"failure_code={failure_code}" in message
    assert _FAKE_SECRET not in caplog.text and _FAKE_PATH not in caplog.text and record.exc_info is None


def _separate_users(env, monkeypatch, git_answer='{"ok": true, "changed": true}'):
    """#3571: agents with their own user. The real helper client runs, and only the helper program is a fake."""
    folder = env.path / "supervisors" / "1"
    folder.mkdir(parents=True)
    env.checkout.return_value = folder
    policy = AgentConfigSettings(agent_config_agent_user="fixture-agent", agent_config_work_root=str(env.path))
    requests = []

    def run(argv, **kwargs):
        requests.append(json.loads(kwargs["input"]))
        if requests[-1]["operation"] == "folder_trust":
            return subprocess.CompletedProcess(argv, 0, '{"ok": true, "changed": true}', "")
        if git_answer == "timeout":
            raise subprocess.TimeoutExpired(argv, 6)
        return subprocess.CompletedProcess(argv, int('"ok": false' in git_answer), git_answer, "")

    def read_policy(_settings):
        if git_answer == "unreadable policy" and requests:
            raise ValueError(f"Invalid policy at {_FAKE_PATH}")
        return policy

    monkeypatch.setattr(settings, "harness_agent_user", "fixture-agent")
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", True)
    monkeypatch.setattr(type(settings), "agent_config", property(read_policy))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.geteuid() + 1))
    monkeypatch.setattr(agent_config_client.subprocess, "run", run)
    monkeypatch.setattr(service, "uses_agent_config", agent_config_client.uses_agent_config)
    info = folder.stat()
    return requests, {"operation": "dispatch_git_trust", "folder": str(folder), "repo": str(env.path),
                      "device": info.st_dev, "inode": info.st_ino}


@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
@pytest.mark.asyncio
async def test_each_start_with_separate_users_asks_for_git_trust_of_the_one_folder(env, monkeypatch, provider):
    requests, git_trust = _separate_users(env, monkeypatch)
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": provider}))
    expected = [{"operation": "folder_trust", "provider": provider, "folder": git_trust["folder"]}, git_trust]
    assert (row.state, requests) == ("running", expected)

    async with env.sessions() as db:
        ended = await db.get(SupervisorSession, row.id)
        ended.state, ended.ended_at = "failed", datetime.utcnow()
        await db.commit()
        again = await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="plain"),
                                      probe=NO_PANES, spawner=env.spawner)
    assert (again.state, requests) == ("running", expected * 2)


@pytest.mark.parametrize("answer", ['{"ok": false, "error": "agent_config_refused"}', "timeout", "unreadable policy"])
@pytest.mark.asyncio
async def test_a_supervisor_starts_without_git_trust(env, monkeypatch, caplog, answer):
    """An older installed helper refuses the folder. The installation check then names the command."""
    _separate_users(env, monkeypatch, answer)
    with caplog.at_level("WARNING"):
        assert (await _launch(env)).state == "running"
    [record] = [record for record in caplog.records if "Git trust" in record.getMessage()]
    assert record.exc_info is None and str(env.path) not in caplog.text and _FAKE_PATH not in caplog.text


@pytest.mark.parametrize("setting, value", [("harness_agent_user", None), ("team_workspace_trust_helper_enabled", False)],
                         ids=["quick start", "helper off"])
@pytest.mark.asyncio
async def test_no_git_trust_is_asked_for_without_separate_users_or_the_helper(env, monkeypatch, setting, value):
    requests, _ = _separate_users(env, monkeypatch)
    monkeypatch.setattr(settings, setting, value)
    assert (await _launch(env)).state == "running"
    assert "dispatch_git_trust" not in [request["operation"] for request in requests]


_AUTHORITY_CHANGES = (
    "director", "user", "scope_team", "repo_path", "repo_owner", "repo_name", "base_ref",
    "team_binding", "actor_owner", "actor_revoked",
)


async def _assert_changed_context_refused(env, fact):
    async def change_during_checkout(scope, actor_id, *, actor_display_name):
        async with env.sessions() as db:
            if fact == "director":
                await db.delete(await db.get(TeamDirector, (1, 1)))
            elif fact == "user":
                user = await db.get(FactoryUser, 1)
                user.removed_at = datetime.utcnow()
            elif fact == "scope_team":
                current = await db.get(TeamGithubScope, scope.id)
                current.preset_id = 2
            elif fact in {"repo_path", "repo_owner", "repo_name", "base_ref"}:
                current = await db.get(TeamGithubScope, scope.id)
                setattr(current, fact, "changed")
            elif fact == "team_binding":
                other = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=3)
                team = await db.get(AgentTeamPreset, 1)
                team.supervisor_actor_id = other.id
                team.supervisor_binding_version += 1
            else:
                actor = await db.get(MailExternalActor, actor_id)
                if fact == "actor_owner":
                    actor.owner_user_id = 3
                else:
                    assert fact == "actor_revoked"
                    actor.revoked_at = datetime.utcnow()
            await db.commit()
        return env.path

    env.checkout.side_effect = change_during_checkout
    try:
        await _launch(env)
    except service.SupervisorSessionError as exc:
        assert exc.code == "supervisor_launch_context_changed" and not env.spawner.calls
    else:
        raise AssertionError("Changed launch context reached spawn")
    if fact == "team_binding":
        async with env.sessions() as db:
            team = await db.get(AgentTeamPreset, 1)
            owner = await db.get(MailExternalActor, team.supervisor_actor_id)
            assert owner.owner_user_id == 3


@pytest.mark.parametrize("fact", _AUTHORITY_CHANGES)
@pytest.mark.asyncio
async def test_launch_rechecks_authority_after_checkout(env, fact):
    await _assert_changed_context_refused(env, fact)


@pytest.mark.removal_probe
@pytest.mark.parametrize("fact", _AUTHORITY_CHANGES)
@pytest.mark.asyncio
async def test_launch_detects_removed_authority_recheck(env, monkeypatch, fact):
    if fact in {"director", "user", "scope_team"}:
        check = "await _authorized_scope(db, principal, request)"
        omitted = "await db.get(TeamGithubScope, request.scope_id, populate_existing=True)"
    elif fact in {"repo_path", "repo_owner", "repo_name", "base_ref"}:
        check, omitted = "_scope_identity(current_scope) != scope_identity", "False"
    elif fact == "team_binding":
        check, omitted = "team is None or team.supervisor_actor_id != actor_id", "False"
    elif fact == "actor_owner":
        check, omitted = "actor.owner_user_id != principal.user_id", "False"
    else:
        check, omitted = "actor.revoked_at is not None", "False"
    original = service._recheck_launch_context
    source = getsource(original)
    assert source.count(check) == 1
    # Compile a variant of the local test target only. The checkout on disk is untouched.
    variant = {}
    exec(compile(source.replace(check, omitted), getsourcefile(original), "exec"), vars(service), variant)
    monkeypatch.setattr(service, "_recheck_launch_context", variant[original.__name__])
    with pytest.raises(AssertionError, match="Changed launch context reached spawn"):
        await _assert_changed_context_refused(env, fact)


async def _assert_policy_locks(env, monkeypatch):
    engine = env.sessions.kw["bind"].sync_engine
    phases = {"proof": [], "reservation": [], "post-checkout": []}
    phase = "proof"

    def record_sql(conn, cursor, statement, params, context, executemany):
        normalized = " ".join(statement.upper().split())
        if normalized.startswith(("SELECT ", "UPDATE ")):
            phases[phase].append(normalized)

    def commit(conn):
        nonlocal phase
        phases[phase].append("COMMIT")
        if phase == "proof":
            phase = "reservation"

    async def checkout(scope, actor_id, *, actor_display_name):
        nonlocal phase
        phase = "post-checkout"
        return env.path

    original_spawn = env.spawner.spawn_session

    def spawn_after_checks(*args, **kwargs):
        phases[phase].append("SPAWN")
        return original_spawn(*args, **kwargs)

    env.checkout.side_effect = checkout
    monkeypatch.setattr(env.spawner, "spawn_session", spawn_after_checks)
    event.listen(engine, "before_cursor_execute", record_sql)
    event.listen(engine, "commit", commit)
    try:
        await _launch(env)
    finally:
        event.remove(engine, "commit", commit)
        event.remove(engine, "before_cursor_execute", record_sql)
    # Before the lock: only the sessions to prove ended, in a transaction of their own.
    [ended, committed] = phases.pop("proof")
    assert ended.startswith("SELECT SUPERVISOR_SESSIONS.ID") and committed == "COMMIT"
    for name, calls in phases.items():
        assert calls[0].startswith("UPDATE FACTORY_USERS SET ID=FACTORY_USERS.ID"), f"{name} must lock before reads"
        assert any(call.startswith("SELECT ") for call in calls)
    after = phases["post-checkout"]
    assert after.index("SPAWN") < after.index("COMMIT"), "post-checkout lock must hold through spawn"


@pytest.mark.asyncio
async def test_both_policy_locks_precede_the_authority_reads(env, monkeypatch):
    await _assert_policy_locks(env, monkeypatch)


@pytest.mark.removal_probe
@pytest.mark.parametrize("omit, phase", [(1, "reservation"), (2, "post-checkout")])
@pytest.mark.asyncio
async def test_launch_detects_removed_policy_lock(env, monkeypatch, omit, phase):
    original = service.serialize_policy_write
    calls = 0

    async def omit_one(db):
        nonlocal calls
        calls += 1
        if calls != omit:
            await original(db)

    monkeypatch.setattr(service, "serialize_policy_write", omit_one)
    with pytest.raises(AssertionError, match=f"{phase} must lock before reads"):
        await _assert_policy_locks(env, monkeypatch)


@pytest.mark.asyncio
async def test_failed_launch_cannot_overwrite_a_newer_binding_version(env):
    async def renew_binding(scope, actor_id, *, actor_display_name):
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


async def _assert_real_spawn_failure_contract(env, monkeypatch, *, timeout):
    calls = []

    def boundary(argv, **kwargs):
        assert argv[:3] == ["tmux", "--supervisor-server", "new-session"]
        calls.append(argv)
        if timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 1, "", "Synthetic definite failure")

    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(
        run=boundary, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    monkeypatch.setattr(spawn, "get_provider", lambda _: SimpleNamespace(
        id="codex-cli", display_name="Test process",
        build_spawn_command=lambda _: ["synthetic-harness"], build_spawn_env=lambda _: {},
    ))
    async with env.sessions() as db:
        with pytest.raises(service.SupervisorSessionError) as caught:
            await service.launch(db, env.principal, env.payload, spawner=spawn)
    code = "supervisor_launch_unconfirmed" if timeout else "supervisor_launch_failed"
    assert caught.value.code == code, "The real spawner must preserve timeout uncertainty"
    async with env.sessions() as db:
        row = await db.scalar(select(SupervisorSession))
        team = await db.get(AgentTeamPreset, 1)
        if timeout:
            assert row.state == "starting" and row.ended_at is None
            assert team.supervisor_actor_id == row.actor_id
        else:
            assert row.state == "failed" and row.ended_at is not None
            assert team.supervisor_actor_id is None
    if timeout:
        async with env.sessions() as db:
            with pytest.raises(service.SupervisorSessionError, match="^supervisor_session_active$"):
                await service.launch(db, env.principal, env.payload, spawner=spawn)
    assert len(calls) == 1


@pytest.mark.parametrize("timeout", [True, False])
@pytest.mark.asyncio
async def test_actual_spawn_distinguishes_timeout_from_definite_failure(env, monkeypatch, timeout):
    await _assert_real_spawn_failure_contract(env, monkeypatch, timeout=timeout)


@pytest.mark.removal_probe
@pytest.mark.asyncio
async def test_launch_detects_removed_spawner_timeout_signal(env, monkeypatch):
    original = spawn.spawn_session

    def omit_signal(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except spawn.SpawnSessionError as exc:
            raise spawn.SpawnSessionError(str(exc), exc.workspace_trust_changed) from exc

    monkeypatch.setattr(spawn, "spawn_session", omit_signal)
    with pytest.raises(AssertionError, match="The real spawner must preserve timeout uncertainty"):
        await _assert_real_spawn_failure_contract(env, monkeypatch, timeout=True)


@asynccontextmanager
async def _api(env, monkeypatch):
    """The real routes and authority on the test database. Gives a client and the owner's, admin's and member's headers."""
    async def fixture_db():
        async with env.sessions() as db:
            yield db

    # Keep route and read authority real. Inject the fake only into the launch call.
    real_launch = service.launch

    async def launch_with_fake(db, principal, request, **options):
        return await real_launch(db, principal, request, **{"spawner": env.spawner, "probe": NO_PANES, **options})

    monkeypatch.setattr(service, "launch", launch_with_fake)
    monkeypatch.setattr(read_authority, "_read_db", asynccontextmanager(lambda request: fixture_db()))
    monkeypatch.setitem(app.dependency_overrides, get_db, fixture_db)
    async with env.sessions() as db:
        tokens = [await create_session(db, user_id, "browser", None) for user_id in (1, 2, 3)]
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, *({"X-Synth-City-User-Session": token} for token in tokens)


@pytest.mark.asyncio
async def test_api_launch_and_reads_require_the_expected_authority(env, monkeypatch, signin_config):
    url = "/api/v1/supervisor-sessions"
    async with _api(env, monkeypatch) as (client, owner, admin, other):
        launch_options_url = f"{url}/launch-options?preset_id=1&provider=codex-cli"
        response = await client.get(launch_options_url, headers=owner)
        assert response.status_code == 200 and response.json() == {
            "default_model": None, "default_effort": None, "team_models": [],
            "permission_modes": ["unattended", "ask"], "efforts": ["low", "medium", "high", "xhigh"], "host_warning": None,
        }
        async with env.sessions() as db:
            db.add(_model_slot(env, 1, "Disabled", {"model": "fixture-disabled", "prompt": "internal fixture prompt"}, enabled=False))
            await db.commit()
        response = await client.get(launch_options_url, headers=owner)
        assert response.status_code == 200 and response.json() == {
            "default_model": None, "default_effort": None, "team_models": [],
            "permission_modes": ["unattended", "ask"], "efforts": ["low", "medium", "high", "xhigh"], "host_warning": None,
        }
        for headers in (admin, other):
            response = await client.get(launch_options_url, headers=headers)
            assert response.status_code == 403 and response.json()["detail"] == "not_team_director"
        assert (await client.get(f"{url}/launch-options?preset_id=2&provider=codex-cli", headers=owner)).status_code == 403
        async with env.sessions() as db:
            db.add_all([
                _model_slot(env, 2, "Default", {"model": "fixture-default"}),
                _model_slot(env, 3, "Other platform", {"platform": "bedrock", "bedrock_model": "fixture-incompatible"}),
            ])
            await db.commit()
        response = await client.post(url, json={**env.payload.model_dump(), "model": "fixture-incompatible"}, headers=owner)
        assert response.status_code == 409 and response.json() == {"detail": "supervisor_model_incompatible"}
        assert not env.spawner.calls
        response = await client.post(url, json=env.payload.model_dump(), headers=admin)
        assert response.status_code == 403 and response.json()["detail"] == "not_team_director"
        env.install_mail.side_effect = RuntimeError("Test failure")
        response = await client.post(url, json=env.payload.model_dump(), headers=owner)
        assert response.status_code == 409 and response.json() == {
            "detail": "supervisor_launch_failed", "failure_code": "supervisor_mail_unavailable",
        }
        env.install_mail.side_effect = None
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
        assert (await client.get(launch_options_url, headers=emergency)).status_code == 403
        assert (await client.get(url, headers=emergency)).status_code == 403
        assert (await client.post(url, headers=emergency, json=env.payload.model_dump())).status_code == 403
    assert len(env.spawner.calls) == 1


async def _refused(env, code, status, **choices):
    """The launch is refused with this code, and nothing was prepared, recorded or started."""
    with pytest.raises(service.SupervisorSessionError, match=f"^{code}$") as caught:
        await _launch(env, payload=env.payload.model_copy(update=choices))
    assert caught.value.status == status
    env.checkout.assert_not_awaited()
    assert not env.spawner.calls
    async with env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SupervisorSession)) == 0


@pytest.mark.asyncio
async def test_default_is_unattended(env):
    assert Settings.model_fields["supervisor_permission_modes"].default == "unattended,ask"
    assert (await _launch(env)).permission_mode == "unattended"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting, modes", [
    ("full_access,ask", ["full_access", "ask"]), (" ask , full_access ", ["ask", "full_access"]),
    ("unattended,ask", ["unattended", "ask"]),
])
async def test_default_mode_is_the_first_allowed(env, monkeypatch, setting, modes):
    monkeypatch.setattr(settings, "supervisor_permission_modes", setting)
    async with env.sessions() as db:
        assert (await service.launch_options(db, env.principal, 1, "codex-cli")).permission_modes == modes
    assert (await _launch(env)).permission_mode == modes[0]


@pytest.mark.asyncio
async def test_full_access_needs_the_setting(env, monkeypatch):
    await _refused(env, "supervisor_permission_mode_not_allowed", 409, permission_mode="full_access")
    monkeypatch.setattr(settings, "supervisor_permission_modes", "full_access")
    for mode in ("ask", "unattended"):
        await _refused(env, "supervisor_permission_mode_not_allowed", 409, permission_mode=mode)
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,full_access")
    row = await _launch(env, payload=env.payload.model_copy(update={"permission_mode": "full_access"}))
    assert row.permission_mode == "full_access" and len(env.spawner.calls) == 1


@pytest.mark.parametrize("value", ["", " ", "ask,", "unattended,", "ask,everything"])
def test_setting_with_a_mode_that_cannot_be_listed_is_refused_at_start(tmp_path, value):
    assert Settings(supervisor_permission_modes="unattended,ask")
    with pytest.raises(ValidationError):
        Settings(supervisor_permission_modes=value)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"SUPERVISOR_PERMISSION_MODES={value}\n")
    assert settings_report(Settings(_env_file=None), {}, dotenv).invalid_fields == ["supervisor_permission_modes"]


def _charter(provider, mode):
    """The option that gives a harness its charter. Its text has its own tests in test_charter.py."""
    text = charter(provider, mode, f"{sys.executable} {Path(mail_install.shim_path()).with_name('supervisor_api.py')}")
    if provider == "claude-code":
        return ["--append-system-prompt", text]
    return ["--config", f"developer_instructions={json.dumps(text)}"]


# The options that make a harness ask the person, whatever its own default or the settings files say (#3548).
ASKS = {
    "claude-code": ["--permission-mode", "default"],
    "codex-cli": [
        "--ask-for-approval", "on-request", "--sandbox", "read-only", "--config", 'approvals_reviewer="user"',
    ],
}


async def _command(env, monkeypatch, provider, mode):
    """The harness command that a launch with this mode builds."""
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,unattended,full_access")
    await _launch(env, payload=env.payload.model_copy(update={"provider": provider, "permission_mode": mode}))
    [(_, options, _)] = env.spawner.calls
    return get_provider(provider).build_spawn_command(options), options.session_id


def test_question_tool_is_not_in_the_list():
    assert not [rule for rule in service.CLAUDE_UNATTENDED_TOOLS if "AskUserQuestion" in rule]


def test_list_has_no_general_shell():
    rules = [rule for rule in service.CLAUDE_UNATTENDED_TOOLS if rule.startswith("Bash")]
    script = str(Path(mail_install.shim_path()).with_name("supervisor_api.py"))
    assert Path(script).is_file()
    named = [("git", name) for name in ("status", "diff", "log", "show", "fetch", "switch", "add", "commit", "push", "tag")]
    named += [("gh", name) for name in ("issue", "pr", "run", "release")]
    # Each rule names a program and one of its commands. So "git -c", "git config" and "gh api" are left out.
    assert rules == [f"Bash({program} {name} *)" for program, name in [*named, (sys.executable, script)]]


@pytest.mark.asyncio
async def test_claude_unattended_command(env, monkeypatch):
    command, session_id = await _command(env, monkeypatch, "claude-code", "unattended")
    mcp_config, hooks = mail_install.claude_launch_config()
    assert service.CLAUDE_UNATTENDED_TOOLS[:6] == (
        "mcp__albiex-synth-city-mail", "Read", "Glob", "Grep", "Edit(./**)", "Write(./**)",
    )
    assert command == [
        "claude", "--session-id", session_id, *_charter("claude-code", "unattended"), "--permission-mode", "dontAsk",
        "--allowedTools", *service.CLAUDE_UNATTENDED_TOOLS, "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", mcp_config, "--settings", hooks,
    ]


@pytest.mark.asyncio
async def test_claude_unattended_loads_no_setting_sources(env, monkeypatch):
    # A rule in the user's or the repository's own settings would add to the list.
    command, _ = await _command(env, monkeypatch, "claude-code", "unattended")
    assert command.count("--setting-sources") == 1
    assert command[command.index("--setting-sources") + 1] == ""
    given = json.loads(command[command.index("--settings") + 1])
    assert set(given) == {"hooks"}


@pytest.mark.asyncio
async def test_codex_unattended_command(env, monkeypatch):
    command, _ = await _command(env, monkeypatch, "codex-cli", "unattended")
    assert command == [
        "codex", "--cd", str(env.path), *_charter("codex-cli", "unattended"),
        "--ask-for-approval", "never", "--sandbox", "workspace-write",
        "--config", "sandbox_workspace_write.network_access=true",
        "--config", "sandbox_workspace_write.writable_roots=[]",
        "--config", f'mcp_servers.albiex-synth-city-mail.command="{sys.executable}"',
        "--config", f'mcp_servers.albiex-synth-city-mail.args=["{mail_install.shim_path()}"]',
        "--config", 'mcp_servers.albiex-synth-city-mail.env={SYNTH_CITY_URL="' + mail_install.synth_city_base_url()
        + '",SYNTH_CITY_PROVIDER="codex-cli"}',
        "--config", 'mcp_servers.albiex-synth-city-mail.default_tools_approval_mode="approve"',
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [0, 1, 127, OSError("fixture-value"), subprocess.TimeoutExpired("fixture-value", 1)])
async def test_unproven_codex_mail_server_starts_nothing(env, monkeypatch, caplog, answer):
    env.mail_check.side_effect = [answer if isinstance(answer, Exception) else SimpleNamespace(returncode=answer)]
    with pytest.raises(service.SupervisorSessionError) as caught:
        await _command(env, monkeypatch, "codex-cli", "unattended")
    assert (str(caught.value), caught.value.failure_code) == ("supervisor_mail_server_unproven", None)
    assert not env.spawner.calls and "fixture-value" not in caplog.text
    assert env.mail_check.call_args.args[0][:2] == ["tmux", "--supervisor-server"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, mode, added", [
    ("claude-code", "ask", ASKS["claude-code"]), ("codex-cli", "ask", ASKS["codex-cli"]),
    ("claude-code", "full_access", ["--dangerously-skip-permissions"]),
    ("codex-cli", "full_access", ["--dangerously-bypass-approvals-and-sandbox"]),
])
async def test_ask_and_full_access_commands(env, monkeypatch, provider, mode, added):
    # `ask` names the person as the one who decides. Only a recorded full_access turns the questions off.
    command, session_id = await _command(env, monkeypatch, provider, mode)
    env.mail_check.assert_not_called()
    start = ["claude", "--session-id", session_id] if provider == "claude-code" else ["codex", "--cd", str(env.path)]
    assert command == start + _charter(provider, mode) + added


@pytest.mark.asyncio
async def test_efforts_per_harness(env):
    # Codex has no "max". Neither the request nor the team's default may name an effort the harness does not have.
    await _refused(env, "supervisor_effort_unknown", 422, effort="max")
    async with env.sessions() as db:
        db.add(_model_slot(env, 1, "Default", {"reasoning_effort": "max"}))
        await db.commit()
    await _refused(env, "supervisor_effort_unknown", 422)
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": "claude-code", "effort": "max"}))
    assert row.effort == env.spawner.calls[0][1].reasoning_effort == "max"


@pytest.mark.asyncio
async def test_mode_is_audited(env, monkeypatch):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,full_access")
    env.spawner.failure = spawn.SpawnSessionError("Fixture failure", False)
    with pytest.raises(service.SupervisorSessionError):
        await _launch(env, payload=env.payload.model_copy(update={"permission_mode": "full_access"}))
    env.spawner.failure = None
    await _launch(env, probe=NO_PANES)
    async with env.sessions() as db:
        events = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "supervisor_session.launch").order_by(FactoryAuditEvent.id))).all()
    assert [(event.action_outcome, event.after_values["permission_mode"]) for event in events] == [
        ("failed", "full_access"), ("succeeded", "ask"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("field, code", [
    ("permission_mode", "supervisor_permission_mode_unknown"), ("effort", "supervisor_effort_unknown"),
])
async def test_unknown_choices_get_a_fixed_answer_without_the_input(env, monkeypatch, field, code):
    url = "/api/v1/supervisor-sessions"
    async with _api(env, monkeypatch) as (client, owner, _, _):
        for value in ("fixture-input", "", 7654321, True, ["fixture-input"], {"fixture-input": 1}, "fixture-input" * 1000):
            body = {**env.payload.model_dump(), field: value}
            response = await client.post(url, json=body, headers=owner)
            assert response.status_code == 422 and response.json() == {"detail": code}
            # Another wrong field gets the framework's own answer, which repeats what it read.
            del body["scope_id"]
            response = await client.post(url, json=body, headers=owner)
            assert response.status_code == 422 and response.json()["detail"][0]["loc"] == ["body", "scope_id"]
            assert "fixture-input" not in response.text and "7654321" not in response.text
    env.checkout.assert_not_awaited()
    assert not env.spawner.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [None, ("8:1", "free_space"), ("memory", "memory"), "restoring", "restoring, memory"])
async def test_a_hold_of_the_host_warns_and_does_not_stop_a_launch(env, monkeypatch, held):
    """#3705. The Director learns the kind of the problem, never a folder or a number, and can go on."""
    from app.services import host_levels

    levels = host_levels.HostLevels(None)
    monkeypatch.setattr("app.services.github_dispatch_service.host_levels", levels)
    monkeypatch.setattr(levels, "holds", lambda: host_levels.Holds(
        "restoring" in (held or ""), frozenset({("memory", "memory")} if held == "restoring, memory" else
                                               {held} if isinstance(held, tuple) else ())))
    async with env.sessions() as db:
        warning = (await service.launch_options(db, env.principal, 1, "codex-cli")).host_warning
    assert warning == {
        None: None,
        ("8:1", "free_space"): "A disk of the host is low on space, filling fast, or read-only."
                               " New work waits until this ends. You can start anyway.",
        ("memory", "memory"): "The host is low on memory. New work waits until this ends. You can start anyway.",
        "restoring": "The factory still reads the host after its start. New work waits until this ends. You can start anyway.",
        "restoring, memory": "The host is low on memory. New work waits until this ends. You can start anyway.",
    }[held]
    assert (await _launch(env)).state == "running"
