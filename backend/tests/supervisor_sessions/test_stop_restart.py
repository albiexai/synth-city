"""Supervisor lifecycle decisions with synthetic process and harness boundaries."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from functools import partial
from inspect import getsource, getsourcefile
import re
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app import database
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, ConversationMessage, FactoryAuditEvent, FactoryUser, MailExternalActor,
    OperationsFinding, SupervisorSession, TeamDirector, UserSession,
)
from app.services.agent_bridge import spawn
from app.services.conversation import notices
from app.services.providers import get_provider
from app.services.providers.base import SpawnCommandOptions
from app.services.supervisor_sessions import service
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests.auth_clients import gated_app
from tests.conversation.conftest import link
from tests.supervisor_sessions.test_launch import (
    ASKS, _api, _charter, _launch, _model_slot, _owned_binding, env as env,
)
from tests.users.test_mobile_sessions import mobile_config as mobile_config
from tests.users.test_user_sessions import signin_config as signin_config


pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signin_config")]
SESSIONS = "/api/v1/supervisor-sessions"


class FakePaneProbe:
    def __init__(self, record):
        self.rows = {record.tmux_session: [(record.pane_id, record.pane_pid)]}
        self.boot = record.boot_id
        self.starts = {record.pane_pid: record.pane_proc_start}

    def panes(self):
        return self.rows

    def boot_id(self):
        return self.boot

    def process_matches(self, pid, start_time):
        return self.starts.get(pid) == start_time

    def capture(self, pane_id):
        return None


def _fake_runtime(env, row, monkeypatch, *, killed=True):
    probe = FakePaneProbe(row)

    def kill(name, *, supervisor):
        assert name == row.tmux_session and supervisor
        env.spawner.kills.append((name, supervisor))
        if killed:
            probe.rows.pop(name, None)
        return {"killed": killed}

    monkeypatch.setattr(env.spawner, "kill_session", kill)
    return probe


async def test_stop_confirms_pane_is_gone_and_rechecks_after_commit(env, monkeypatch):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    recheck = Mock()
    monkeypatch.setattr(service.access_revocation, "recheck_after_commit", recheck)
    async with env.sessions() as db:
        stopped = await service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
        assert stopped.state == "stopped" and stopped.ended_at is not None
        recheck.assert_called_with(db)
    assert env.spawner.kills == [(row.tmux_session, True)]


@pytest.mark.parametrize("drift", ["pid", "start", "boot", "pane", "multiple", "unreadable"])
async def test_stop_refuses_unproven_pane_identity(env, monkeypatch, drift):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    if drift == "pid":
        probe.rows[row.tmux_session] = [(row.pane_id, row.pane_pid + 1)]
    elif drift == "start":
        probe.starts[row.pane_pid] = "3333"
    elif drift == "boot":
        probe.boot = "different-boot"
    elif drift == "pane":
        probe.rows[row.tmux_session] = [("%99", row.pane_pid)]
    elif drift == "multiple":
        probe.rows[row.tmux_session].append(("%99", row.pane_pid + 1))
    else:
        probe.panes = Mock(side_effect=OSError("Fixture discovery unavailable"))

    async with env.sessions() as db:
        with pytest.raises(service.SupervisorSessionError, match="^supervisor_identity_unproven$"):
            await service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
        assert (await db.get(SupervisorSession, row.id)).state == "running"
    assert not env.spawner.kills


async def _assert_stopping_rechecks(env, monkeypatch, acknowledged):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    recheck = Mock()
    monkeypatch.setattr(service.access_revocation, "recheck_after_commit", recheck)

    def fake_kill(name, *, supervisor):
        assert name == row.tmux_session and supervisor
        assert recheck.call_count == 1, "Expected a connection recheck before the fake kill"
        return {"killed": acknowledged}

    monkeypatch.setattr(env.spawner, "kill_session", fake_kill)
    async with env.sessions() as db:
        stopping = await service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
        assert stopping.state == "stopping" and stopping.ended_at is None
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).state == "stopping"


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_stop_keeps_reservation_when_pane_still_exists(env, monkeypatch, acknowledged):
    await _assert_stopping_rechecks(env, monkeypatch, acknowledged)


@pytest.mark.removal_probe
async def test_stop_entry_recheck_guard_is_required(env, monkeypatch):
    _replace_guard(monkeypatch, "stop_record", "access_revocation.recheck_after_commit(db)", "pass")
    with pytest.raises(AssertionError, match="Expected a connection recheck before the fake kill"):
        await _assert_stopping_rechecks(env, monkeypatch, False)


async def test_managed_checkin_does_not_prevent_owner_restart(env, monkeypatch):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    async with env.sessions() as db:
        team = await db.get(AgentTeamPreset, row.preset_id)
        team.supervisor_checked_at, team.supervisor_checkin_via = datetime.utcnow(), "pane"
        await db.commit()
        new = await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="plain"),
                                    probe=probe, spawner=env.spawner)
        assert (new.actor_id, new.scope_id, new.provider) == (row.actor_id, row.scope_id, row.provider)
        assert new.id != row.id and new.state == "running"
        assert (await db.get(SupervisorSession, row.id)).state == "stopped"
    assert env.spawner.calls[-1][1].mode == "plain"
    assert env.spawner.kills == [(row.tmux_session, True)]


async def test_restart_refuses_incompatible_stored_model_before_stopping(env, monkeypatch):
    async with env.sessions() as db:
        db.add_all([
            _model_slot(env, 1, "Default", {"model": "fixture-default"}),
            _model_slot(env, 2, "Matching", {"model": "fixture-choice"}),
        ])
        await db.commit()
    row = await _launch(env, payload=env.payload.model_copy(update={"model": "fixture-choice"}))
    probe = _fake_runtime(env, row, monkeypatch)
    async with env.sessions() as db:
        slot = await db.get(AgentTeamSlot, 2)
        slot.launch_options = {"platform": "bedrock", "bedrock_model": "fixture-choice"}
        await db.commit()
        with pytest.raises(service.SupervisorSessionError, match="^supervisor_model_incompatible$") as caught:
            await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="plain"),
                                  probe=probe, spawner=env.spawner)
        assert caught.value.status == 409
        current = await db.get(SupervisorSession, row.id)
        assert current.state == "running" and current.model == "fixture-choice" and current.ended_at is None
    assert not env.spawner.kills and len(env.spawner.calls) == 1
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).state == "running"


async def _restart(env, row, probe):
    async with env.sessions() as db:
        return await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="plain"),
                                     probe=probe, spawner=env.spawner)


async def _change(env, row, **values):
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, row.id)
        for name, value in values.items():
            setattr(record, name, value)
        await db.commit()


@pytest.mark.parametrize("mode", ["unattended", "ask", "full_access"])
@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
async def test_restart_reuses_the_recorded_mode(env, monkeypatch, provider, mode):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,unattended,full_access")
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": provider, "permission_mode": mode}))
    new = await _restart(env, row, _fake_runtime(env, row, monkeypatch))
    assert new.id != row.id and new.permission_mode == mode
    # The new conversation gets the same command, apart from its own session id.
    first, second = (get_provider(provider).build_spawn_command(replace(options, session_id=None))
                     for _, options, _ in env.spawner.calls)
    assert second == first
    assert (first[-len(ASKS[provider]):] == ASKS[provider]) == (mode == "ask")


@pytest.mark.parametrize("setting, recorded, code, status", [
    ("ask", {"permission_mode": "full_access"}, "supervisor_permission_mode_not_allowed", 409),
    ("full_access", {"permission_mode": None}, "supervisor_permission_mode_not_allowed", 409),  # an old session: ask
    ("ask", {"effort": "fixture-effort"}, "supervisor_effort_unknown", 422),
])
async def test_restart_with_a_mode_no_longer_allowed_stops_nothing(env, monkeypatch, setting, recorded, code, status):
    row = await _launch(env)
    await _change(env, row, **recorded)
    monkeypatch.setattr(settings, "supervisor_permission_modes", setting)
    with pytest.raises(service.SupervisorSessionError, match=f"^{code}$") as caught:
        await _restart(env, row, _fake_runtime(env, row, monkeypatch))
    assert caught.value.status == status
    assert not env.spawner.kills and len(env.spawner.calls) == 1
    async with env.sessions() as db:
        current = await db.get(SupervisorSession, row.id)
        assert current.state == "running" and current.ended_at is None


async def _ended(env, monkeypatch, state="lost", *, gone=True, **changes):
    """A session that ended without a stop, and a probe that sees its pane and process, or neither."""
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    if gone:
        probe.rows.clear()
        probe.starts.clear()
    await _change(env, row, state=state, **{"ended_at": datetime.utcnow(), **changes})
    return row, probe


async def _refused(env, code, action, *, launches=1):
    """The action is refused with this code. It kills nothing, starts nothing and adds no session."""
    with pytest.raises(service.SupervisorSessionError, match=f"^{code}$") as caught:
        await action
    assert not env.spawner.kills and len(env.spawner.calls) == launches
    async with env.sessions() as db:
        assert len((await db.scalars(select(SupervisorSession))).all()) == launches
    return caught.value.status


async def _move_binding(env):
    async with env.sessions() as db:
        other = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=2)
        (await db.get(AgentTeamPreset, 1)).supervisor_actor_id = other.id
        await db.commit()


@pytest.mark.parametrize("state", ["lost", "failed"])
async def test_restart_after_lost_with_pane_gone(env, monkeypatch, state):
    row, probe = await _ended(env, monkeypatch, state)
    new = await _restart(env, row, probe)
    assert new.id != row.id and new.state == "running"
    assert (new.actor_id, new.scope_id, new.provider, new.permission_mode) == (
        row.actor_id, row.scope_id, row.provider, row.permission_mode)
    assert not env.spawner.kills
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).state == state


@pytest.mark.parametrize("gone, proven, steps", [(False, True, 1), (True, False, 4), (True, True, 5)])
async def test_restart_proves_the_end_before_the_reservation_and_the_mail_server_before_the_start(
    env, monkeypatch, gone, proven, steps,
):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,unattended")
    env.payload = env.payload.model_copy(update={"provider": "codex-cli", "permission_mode": "unattended"})
    row, probe = await _ended(env, monkeypatch, gone=gone)
    env.mail_check.return_value.returncode, seen = 10 if proven else 1, []
    for target, name in ((service, "_has_ended"), (service, "_reserve"), (env, "mail_check"),
                         (env.spawner, "spawn_session")):
        def noted(*args, real=getattr(target, name), step=name, **options):
            seen.append(step)
            return real(*args, **options)
        monkeypatch.setattr(*((service.subprocess, "run") if name == "mail_check" else (target, name)), noted)
    with nullcontext() if steps == 5 else pytest.raises(service.SupervisorSessionError, match="_unproven$"):
        await _restart(env, row, probe)
    assert seen == ["_has_ended", "_has_ended", "_reserve", "mail_check", "spawn_session"][:steps]


async def test_restart_after_host_reboot(env, monkeypatch):
    # The new boot can give the same PID and start time to another process, and tmux may not run yet.
    row, probe = await _ended(env, monkeypatch, gone=False)
    probe.boot = "next-boot"
    probe.panes = Mock(side_effect=OSError("Fixture tmux unavailable"))
    assert (await _restart(env, row, probe)).state == "running"


@pytest.mark.parametrize("evidence", ["pane", "process"])
async def test_restart_refused_while_the_old_process_lives(env, monkeypatch, evidence):
    row, probe = await _ended(env, monkeypatch, gone=False)
    if evidence == "pane":
        probe.starts.clear()
    else:
        probe.rows.clear()
    assert await _refused(env, "supervisor_end_unproven", _restart(env, row, probe)) == 409


@pytest.mark.parametrize("reading", ["panes", "boot_id", "process_matches"])
async def test_restart_refused_when_tmux_cannot_answer(env, monkeypatch, reading):
    row, probe = await _ended(env, monkeypatch)
    setattr(probe, reading, Mock(side_effect=OSError("Fixture observation unavailable")))
    await _refused(env, "supervisor_end_unproven", _restart(env, row, probe))


async def test_reused_pid_with_another_start_time_counts_as_ended(env, monkeypatch):
    row, probe = await _ended(env, monkeypatch)
    probe.starts[row.pane_pid] = "9999"
    assert (await _restart(env, row, probe)).state == "running"


@pytest.mark.parametrize("state", ["lost", "failed", "stopped"])
async def test_restart_refused_after_binding_moved(env, monkeypatch, state):
    row, probe = await _ended(env, monkeypatch, state)
    await _move_binding(env)
    assert await _refused(env, "supervisor_restart_unbound", _restart(env, row, probe)) == 409


@pytest.mark.parametrize("change", ["binding moved", "actor revoked"])
async def test_restart_refused_when_the_binding_changes_before_the_reservation(env, monkeypatch, change):
    row, probe = await _ended(env, monkeypatch)
    launch, changed = service.launch, []

    async def change_then_launch(*args, **options):  # the first check of the restart has passed
        if change == "binding moved":
            await _move_binding(env)
        else:
            async with env.sessions() as db:
                (await db.get(MailExternalActor, row.actor_id)).revoked_at = datetime.utcnow()
                await db.commit()
        changed.append(True)
        return await launch(*args, **options)

    monkeypatch.setattr(service, "launch", change_then_launch)
    assert await _refused(env, "supervisor_restart_unbound", _restart(env, row, probe)) == 409
    assert changed


async def test_restart_refused_for_a_former_director(env, monkeypatch):
    row, probe = await _ended(env, monkeypatch)
    async with env.sessions() as db:
        await db.delete(await db.scalar(select(TeamDirector).where(TeamDirector.user_id == 1)))
        await db.commit()
    assert await _refused(env, "not_team_director", _restart(env, row, probe)) == 403


async def _failed_launch(env):
    env.spawner.failure = RuntimeError("Fixture launch failure")
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_failed$"):
        await _launch(env)
    env.spawner.failure = None
    async with env.sessions() as db:
        row = await db.scalar(select(SupervisorSession))
        assert (row.state, row.pane_pid, row.boot_id) == ("failed", None, None) and row.ended_at
        return row, FakePaneProbe(row)


async def test_failed_later_launch_without_a_pane_restarts(env):
    await _owned_binding(env)
    row, probe = await _failed_launch(env)
    probe.boot = "current-boot"
    await _refused(env, "supervisor_end_unproven", _restart(env, row, probe))  # a pane with its name is there
    probe.rows.clear()
    assert (await _restart(env, row, probe)).state == "running"


async def test_failed_first_launch_without_a_binding_is_refused(env):
    row, probe = await _failed_launch(env)
    probe.rows.clear()
    await _refused(env, "supervisor_restart_unbound", _restart(env, row, probe))


async def test_lost_without_ended_at_is_refused(env, monkeypatch):
    row, probe = await _ended(env, monkeypatch, ended_at=None)
    await _refused(env, "supervisor_end_unproven", _restart(env, row, probe))


async def test_ordinary_launch_is_refused_while_the_old_process_lives(env, monkeypatch):
    row, probe = await _ended(env, monkeypatch, gone=False)
    assert await _refused(env, "supervisor_end_unproven", _launch(env, probe=probe)) == 409
    probe.rows.clear()
    probe.starts.clear()
    assert (await _launch(env, probe=probe)).actor_id == row.actor_id


async def test_session_that_is_lost_after_the_probe_is_refused(env, monkeypatch):
    row, probe = await _ended(env, monkeypatch, state="running", gone=False, ended_at=None)
    take_lock, probed = service.serialize_policy_write, []

    async def lost_before_the_lock(db):
        if not probed:  # the launch has probed; the reconciler gives the session up now, and its process still runs
            probed.append(True)
            await _change(env, row, state="lost", ended_at=datetime.utcnow())
        await take_lock(db)

    monkeypatch.setattr(service, "serialize_policy_write", lost_before_the_lock)
    await _refused(env, "supervisor_end_unproven", _launch(env, probe=probe))
    assert probed


async def test_restart_with_a_moved_binding_stops_nothing(env, monkeypatch):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    await _move_binding(env)
    await _refused(env, "supervisor_launch_context_changed", _restart(env, row, probe))
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).state == "running"


async def test_restart_hints_are_for_the_owner_and_never_ask_tmux(env, monkeypatch):
    row = await _launch(env)
    monkeypatch.setattr(service.PaneProbe, "_run", Mock(side_effect=AssertionError("A read asked tmux")))

    async def hints(client, headers):
        [listed] = (await client.get(SESSIONS, headers=headers)).json()
        detail = (await client.get(f"{SESSIONS}/{row.id}", headers=headers)).json()
        assert [listed[name] for name in ("can_restart", "can_resume")] == [
            detail[name] for name in ("can_restart", "can_resume")]
        return listed["can_restart"], listed["can_resume"]

    async with _api(env, monkeypatch) as (client, owner, admin, _):
        assert await hints(client, owner) == (True, False)
        await _change(env, row, harness_session_id=str(uuid4()))
        for state, ended_at, expected in (
            ("running", None, True), ("starting", None, False), ("stopping", None, False), ("lost", None, False),
            ("lost", datetime.utcnow(), True), ("failed", datetime.utcnow(), True), ("stopped", datetime.utcnow(), True),
        ):
            await _change(env, row, state=state, ended_at=ended_at)
            assert await hints(client, owner) == (expected, expected)
        assert await hints(client, admin) == (False, False)
        await _change(env, row, checkout_path=None)  # a launch that failed before it had a checkout
        assert await hints(client, owner) == (True, False)
        await _move_binding(env)
        assert await hints(client, owner) == (False, False)


async def test_old_session_reads_as_ask(env, monkeypatch):
    # The factory default is another mode now: an old session keeps the one it had.
    row = await _launch(env)
    await _change(env, row, permission_mode=None)
    monkeypatch.setattr(settings, "supervisor_permission_modes", "full_access,ask")
    async with _api(env, monkeypatch) as (client, owner, _, _):
        response = await client.get(f"/api/v1/supervisor-sessions/{row.id}", headers=owner)
        assert response.status_code == 200 and response.json()["permission_mode"] == "ask"
    assert (await _restart(env, row, _fake_runtime(env, row, monkeypatch))).permission_mode == "ask"


@pytest.mark.parametrize("start", ["plain", "resume"])
@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
async def test_session_without_a_recorded_mode_asks_after_a_restart(env, monkeypatch, provider, start):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "full_access,ask")
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": provider}))
    await _change(env, row, permission_mode=None, harness_session_id=row.harness_session_id or str(uuid4()))
    records = Mock(spec=service.HarnessRecords)
    records.claude_session_exists.return_value = True
    async with env.sessions() as db:
        new = await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode=start),
                                    probe=_fake_runtime(env, row, monkeypatch), spawner=env.spawner, records=records)
    options = env.spawner.calls[-1][1]
    command = get_provider(provider).build_spawn_command(options)
    assert (new.permission_mode, options.mode) == ("ask", start)
    expected = [*_charter(provider, "ask"), *ASKS[provider]]
    if provider == "claude-code":
        assert command == ["claude", "--session-id" if start == "plain" else "--resume", options.session_id, *expected]
    else:
        assert command == ["codex", "--cd", str(env.path), *expected,
                           *(["resume", options.session_id] if start == "resume" else [])]


async def test_every_session_answer_has_the_mode(env, monkeypatch):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,full_access")
    url = "/api/v1/supervisor-sessions"
    async with _api(env, monkeypatch) as (client, owner, _, _):
        answers = [await client.post(url, json={**env.payload.model_dump(), "permission_mode": "full_access"}, headers=owner)]
        for action, body in (("restart", {"mode": "plain"}), ("stop", None)):
            async with env.sessions() as db:
                row = await db.scalar(select(SupervisorSession).order_by(SupervisorSession.id.desc()).limit(1))
            real, probe = getattr(service, action), _fake_runtime(env, row, monkeypatch)
            monkeypatch.setattr(service, action, partial(real, probe=probe, spawner=env.spawner))
            answers += [await client.get(f"{url}/{row.id}", headers=owner),
                        await client.post(f"{url}/{row.id}/{action}", json=body, headers=owner)]
        listed = await client.get(url, headers=owner)
    assert [answer.status_code for answer in (*answers, listed)] == [201, 200, 200, 200, 200, 200]
    assert [answer.json()["permission_mode"] for answer in answers] == ["full_access"] * 5
    assert [session["permission_mode"] for session in listed.json()] == ["full_access"] * 2


@pytest.mark.parametrize(("provider", "verified"), [
    ("claude-code", False), ("claude-code", True), ("codex-cli", False), ("codex-cli", True),
])
async def test_resume_only_for_exact_recorded_session(env, monkeypatch, provider, verified):
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": provider}))
    probe = _fake_runtime(env, row, monkeypatch)
    session_id = row.harness_session_id or str(uuid4())
    records = Mock(spec=service.HarnessRecords)
    records.claude_session_exists.return_value = verified
    async with env.sessions() as db:
        if provider == "codex-cli" and verified:
            (await db.get(SupervisorSession, row.id)).harness_session_id = session_id
            await db.commit()
        request = service.SupervisorRestart(mode="resume")
        if not verified:
            with pytest.raises(service.SupervisorSessionError, match="^supervisor_resume_unverified$"):
                await service.restart(db, env.principal, row.id, request, probe=probe, spawner=env.spawner,
                                      records=records)
            assert not env.spawner.kills
            assert len(env.spawner.calls) == 1
        else:
            new = await service.restart(db, env.principal, row.id, request, probe=probe, spawner=env.spawner,
                                        records=records)
            options = env.spawner.calls[-1][1]
            assert new.harness_session_id == options.session_id == session_id
            assert new.launch_mode == options.mode == "resume"
            assert not options.use_last
    if provider == "claude-code":
        records.claude_session_exists.assert_called_once_with(row.checkout_path, session_id)
    else:
        records.claude_session_exists.assert_not_called()


async def _resumed_command(env, monkeypatch, provider, mode="ask"):
    """Launch, then resume through the real launcher. Returns the command that reaches tmux, and the session id."""
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask,unattended,full_access")
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": provider, "permission_mode": mode}))
    probe = _fake_runtime(env, row, monkeypatch)
    session_id = row.harness_session_id or str(uuid4())
    records = Mock(spec=service.HarnessRecords)
    records.claude_session_exists.return_value = True
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "123|%42|0.0\n", ""))
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(run=run))
    monkeypatch.setattr(spawn, "kill_session", env.spawner.kill_session)
    async with env.sessions() as db:
        if provider == "codex-cli":
            (await db.get(SupervisorSession, row.id)).harness_session_id = session_id
            await db.commit()
        new = await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="resume"),
                                    probe=probe, spawner=spawn, records=records)
        assert new.state == "running" and new.harness_session_id == session_id
        assert (await db.get(SupervisorSession, row.id)).state == "stopped"
    run.assert_called_once()
    argv = run.call_args.args[0]
    assert argv[:3] == ["tmux", "--supervisor-server", "new-session"]
    return shlex.split(argv[-1]), session_id


@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
async def test_verified_resume_reaches_real_launcher_with_exact_argv(env, monkeypatch, provider):
    command, session_id = await _resumed_command(env, monkeypatch, provider)
    given = [*_charter(provider, "ask"), *ASKS[provider]]
    expected = ["claude", "--resume", session_id, *given] if provider == "claude-code" else [
        "codex", "--config", 'mcp_servers.albiex-synth-city-mail.env_vars=["SYNTH_CITY_SUPERVISOR_SESSION_ID"]',
        "--config", "mcp_servers.albiex-synth-city-mail.tool_timeout_sec=120", "--cd", str(env.path), *given, "resume", session_id,
    ]
    assert command == expected


@pytest.mark.parametrize("mode", ["unattended", "full_access"])
@pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
async def test_resume_keeps_the_mode_options(env, monkeypatch, provider, mode):
    command, session_id = await _resumed_command(env, monkeypatch, provider, mode)
    if (provider, mode) == ("codex-cli", "unattended"):
        proof, command = command[:7], command[7:]
    first = get_provider(provider).build_spawn_command(env.spawner.calls[0][1])
    if provider == "claude-code":
        # The first launch names a new session; a resume names the same one. Everything after it is equal.
        assert first[:3] == ["claude", "--session-id", session_id] and len(first) > 3
        assert command == ["claude", "--resume", session_id, *first[3:]]
    else:
        assert first[:3] == ["codex", "--cd", str(env.path)] and len(first) > 3
        assert command[3:5] == ["--config", "mcp_servers.albiex-synth-city-mail.tool_timeout_sec=120"]
        assert command[5:] == [*first[1:], "resume", session_id]
    if (provider, mode) == ("codex-cli", "unattended"):
        # Each start is checked in the checkout, with options that its real command has too.
        assert env.mail_check.call_count == 2
        checked = shlex.split(env.mail_check.call_args.args[0][-1])
        assert checked[3] == str(env.path) and len(checked[8:]) == 10 and set(checked[8:]) <= set(command)
        assert (checked[:8], proof[6]) == ([*proof[:6], "check", "codex"], "start")


@pytest.mark.parametrize("start, answer", [(a, b) for a in ("launch", "resume") for b in ("same", "other")])
async def test_pane_runs_only_the_codex_that_it_checked(env, monkeypatch, tmp_path, start, answer):
    # The tmux server and the new pane can have different PATH values, with a different Codex in each.
    command, _ = await _resumed_command(env, monkeypatch, "codex-cli", "unattended")
    if start == "launch":
        spawn.spawn_session("codex-cli", env.spawner.calls[0][1], session_name="synth-supervisor-1-2", supervisor=True,
                            extra_env={"SYNTH_CITY_SUPERVISOR_SESSION_ID": "2"})
        command = shlex.split(spawn.subprocess.run.call_args.args[0][-1])
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(f'[projects."{env.path}"]\ntrust_level = "trusted"\n')
    for name, entry in (("server", command[5]), ("pane", command[5] if answer == "same" else "{}")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "answer").write_text(entry)
        codex = tmp_path / name / "codex"
        codex.write_text(f'''#!/bin/sh
case " $* " in *" mcp get "*) exec cat "{codex.parent}/answer";; esac
{{ echo "$$ $0 $PWD"; printf '%s\\n' "$@"; env | grep LC_; grep SigIgn /proc/self/status; }} > "{tmp_path}/ran"
''')
        codex.chmod(0o755)

    def run(argv, folder):
        path = {"HOME": str(tmp_path), "PATH": f"{tmp_path / folder}:/usr/bin:/bin"}
        process = subprocess.Popen(argv, env=path, cwd="/", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return process.communicate(timeout=30)[0], process.returncode, process.pid

    assert run([*command[:6], "check", *command[7:]], "server")[:2] == (b"", 10)
    # What a direct child ignores depends on the shell that started the tests. The check must add nothing to it.
    ignored = run(["grep", "SigIgn", "/proc/self/status"], "pane")[0].decode().strip()
    output, code, pid = run(command, "pane")
    assert (output, code) == (b"", 0 if answer == "same" else 1)
    ran = [f"{pid} {tmp_path}/pane/codex {env.path}", *command[8:], ignored]
    assert [file.read_text().splitlines() for file in tmp_path.glob("ran")] == ([ran] if answer == "same" else [])


@pytest.mark.parametrize("mode,session_id,use_last", [
    ("resume", None, False), ("resume", "fixture", True), ("fork", "fixture", False),
])
async def test_managed_launcher_refuses_unbound_or_unsupported_mode(tmp_path, monkeypatch, mode, session_id, use_last):
    run = Mock(side_effect=AssertionError("Unverified resume reached the fake process boundary"))
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(run=run))
    options = SpawnCommandOptions(directory=str(tmp_path), mode=mode, session_id=session_id, use_last=use_last)
    with pytest.raises(ValueError, match="plain launch or an exact resume ID"):
        spawn.spawn_session("codex-cli", options, session_name="synth-supervisor-1-2", supervisor=True)
    run.assert_not_called()


async def _assert_resume_rejects_checkout_change(env, monkeypatch):
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": "claude-code"}))
    probe = _fake_runtime(env, row, monkeypatch)
    records = Mock(spec=service.HarnessRecords)
    records.claude_session_exists.return_value = True
    env.checkout.return_value = env.path / "different-checkout"
    async with env.sessions() as db:
        with pytest.raises(service.SupervisorSessionError, match="^supervisor_resume_unverified$"):
            await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="resume"),
                                  probe=probe, spawner=env.spawner, records=records)
    assert len(env.spawner.calls) == 1


async def test_resume_rejects_checkout_change(env, monkeypatch):
    await _assert_resume_rejects_checkout_change(env, monkeypatch)


@pytest.mark.removal_probe
async def test_resume_checkout_guard_is_required(env, monkeypatch):
    _replace_guard(monkeypatch, "launch", "resume_id is not None and str(checkout) != resume_checkout", "False")
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        await _assert_resume_rejects_checkout_change(env, monkeypatch)


async def test_claude_record_reader_stays_with_exact_project_and_id(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    projects = tmp_path / ".claude" / "projects"
    monkeypatch.setattr(service, "resolve_scope_user", lambda _: SimpleNamespace(home=tmp_path))
    record_id = str(uuid4())
    unrelated = projects / "other-project"
    unrelated.mkdir(parents=True)
    (unrelated / f"{record_id}.jsonl").touch()
    reader = service.HarnessRecords()
    assert not reader.claude_session_exists(str(checkout), record_id)
    project = projects / re.sub(r"[^A-Za-z0-9-]", "-", str(checkout))
    project.mkdir()
    (project / f"{record_id}.jsonl").touch()
    assert reader.claude_session_exists(str(checkout), record_id)


@pytest_asyncio.fixture
async def phones(env, mobile_config, monkeypatch):
    """The real app, the owner's and an admin's consenting phones, and a fake process behind the session service."""
    runtime = SimpleNamespace(probe=None)

    def with_fakes(call, *names):
        async def faked(*args, **given):  # a restart calls launch with its own spawner
            fakes = {"spawner": env.spawner, **{name: getattr(runtime, name) for name in names}}
            return await call(*args, **{**fakes, **given})
        return faked

    monkeypatch.setattr(service, "launch", with_fakes(service.launch))
    monkeypatch.setattr(service, "stop", with_fakes(service.stop, "probe"))
    monkeypatch.setattr(service, "restart", with_fakes(service.restart, "probe"))
    async with env.sessions() as db:
        tokens = [await create_session(db, user, "mobile", None, supervisor_control=True) for user in (1, 2)]
        await db.commit()
    with gated_app(env.sessions) as gated:
        async with AsyncClient(transport=ASGITransport(app=gated), base_url="http://test") as client:
            yield client, *({USER_SESSION_HEADER: token} for token in tokens), runtime


async def _launch_from(phones, env, monkeypatch):
    client, owner, _, runtime = phones
    response = await client.post(SESSIONS, headers=owner, json=env.payload.model_dump())
    assert response.status_code == 201, response.text
    return await _run_as(runtime, env, monkeypatch, response.json()["id"])


async def _run_as(runtime, env, monkeypatch, session_id):
    async with env.sessions() as db:
        row = await db.get(SupervisorSession, session_id)
    assert (row.owner_user_id, row.state) == (1, "running")
    runtime.probe = _fake_runtime(env, row, monkeypatch)
    return row


async def test_consenting_phone_launches_stops_restarts_its_own(phones, env, monkeypatch):
    client, owner, _, runtime = phones
    first = await _launch_from(phones, env, monkeypatch)
    response = await client.post(f"{SESSIONS}/{first.id}/restart", headers=owner, json={"mode": "plain"})
    assert response.status_code == 200 and response.json()["id"] != first.id
    second = await _run_as(runtime, env, monkeypatch, response.json()["id"])
    response = await client.post(f"{SESSIONS}/{second.id}/stop", headers=owner)
    assert response.status_code == 200 and response.json()["state"] == "stopped"
    assert env.spawner.kills == [(first.tmux_session, True), (second.tmux_session, True)]


async def test_consenting_phone_cannot_stop_another_users_supervisor(phones, env, monkeypatch):
    client, _, admin, _ = phones
    row = await _launch_from(phones, env, monkeypatch)
    for action, body in (("stop", None), ("restart", {"mode": "plain"})):
        response = await client.post(f"{SESSIONS}/{row.id}/{action}", headers=admin, json=body)
        assert (response.status_code, response.json()["detail"]) == (403, "supervisor_session_not_owner")
    assert not env.spawner.kills


async def test_control_with_an_operator_key_is_refused(phones, env, monkeypatch, signin_config):
    client, _, admin, _ = phones
    row = await _launch_from(phones, env, monkeypatch)
    key = {"X-Synth-City-Operator-Token": signin_config.operator_token}
    async with env.sessions() as db:
        old = {USER_SESSION_HEADER: await create_session(db, 2, "mobile", None)}
        await db.commit()
    for phone in (admin, old):
        response = await client.post(f"{SESSIONS}/{row.id}/stop", headers={**phone, **key})
        assert (response.status_code, response.json()["detail"]) == (403, "mixed_credentials")
    assert not env.spawner.kills
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).state == "running"
    # The key alone keeps its emergency stop.
    assert (await client.post(f"{SESSIONS}/{row.id}/stop", headers=key)).status_code == 200


CALLERS = {  # who asks: their user, the client of their sign-in, and the reason in the audit trail or None for a refusal
    "owner": (1, "browser", "owner_stop"), "owner's phone": (1, "mobile", "owner_stop"),
    "admin": (2, "browser", "admin_stop"), "admin's terminal client": (2, "device", "admin_stop"),
    "admin's phone": (2, "mobile", None), "member": (3, "browser", None), "Director of the team": (4, "browser", None),
    "emergency key": (None, None, "break_glass"),
}


async def _sign_in(env, user_id, client, control=True):
    async with env.sessions.begin() as db:
        token = await create_session(db, user_id, client, None, supervisor_control=control and client == "mobile")
    return {USER_SESSION_HEADER: token}


@pytest.mark.parametrize("caller", CALLERS)
async def test_who_may_stop_a_supervisor(phones, env, monkeypatch, signin_config, caller):
    """Through the real sign-in and routes. Only an admin's stop names the admin and tells the owner in the chat."""
    client, _, _, runtime = phones
    user_id, kind, reason = CALLERS[caller]
    row = await _run_as(runtime, env, monkeypatch, (await _launch(env)).id)
    async with env.sessions.begin() as db:
        db.add_all([FactoryUser(id=4, display_name="Second Director", role="member"),
                    link(1, actor_id=row.actor_id), link(2, actor_id=row.actor_id, receives_unprompted=True)])
        await db.flush()
        db.add(TeamDirector(preset_id=1, user_id=4))
    key = {"X-Synth-City-Operator-Token": signin_config.operator_token}
    headers = key if user_id is None else await _sign_in(env, user_id, kind)

    if user_id != 1:  # the start of a new process stays with the owner
        answer = await client.post(f"{SESSIONS}/{row.id}/restart", headers=headers, json={"mode": "plain"})
        assert answer.status_code == 403 and not env.spawner.kills
    answer = await client.post(f"{SESSIONS}/{row.id}/stop", headers=headers)

    by_admin = user_id if reason == "admin_stop" else None
    if reason is None:
        assert (answer.status_code, answer.json()["detail"]) == (403, "supervisor_session_not_owner")
    else:
        assert (answer.status_code, answer.json()["state"]) == (200, "stopped")
        assert answer.json()["stopped_by_admin_id"] == by_admin
    listed = (await client.get(SESSIONS, headers=await _sign_in(env, 1, "browser"))).json()
    assert [(item["state"], item["stopped_by_admin_id"]) for item in listed] == [
        ("stopped" if reason else "running", by_admin)]
    assert env.spawner.kills == ([(row.tmux_session, True)] if reason else [])
    async with env.sessions() as db:
        events = (await db.execute(select(
            FactoryAuditEvent.event_kind, FactoryAuditEvent.sanitized_reason, FactoryAuditEvent.actor_user_id,
        ).where(FactoryAuditEvent.event_kind.like("supervisor_session.stop%")).order_by(FactoryAuditEvent.id))).all()
        told = (await db.execute(select(ConversationMessage.link_id, ConversationMessage.body))).all()
    assert [event[:2] for event in events] == ([
        ("supervisor_session.stop_requested", reason), ("supervisor_session.stop", reason)] if reason else [])
    assert user_id is None or {event.actor_user_id for event in events} <= {user_id}
    assert [(number, "An admin stopped your Supervisor" in body) for number, body in told] == (
        [(2, True)] if by_admin else [])


@pytest.mark.parametrize("lost", ["role", "sign-in", "user"])
async def test_admin_who_lost_the_right_while_waiting_stops_nothing(phones, env, monkeypatch, lost):
    """The route guard admitted the admin. The right ends while the request waits for the policy lock."""
    client, _, _, runtime = phones
    row = await _run_as(runtime, env, monkeypatch, (await _launch(env)).id)
    headers, lock = await _sign_in(env, 2, "browser"), service.serialize_policy_write

    async def lose_then_lock(db):
        async with env.sessions.begin() as other:
            if lost == "sign-in":
                await other.execute(update(UserSession).where(UserSession.user_id == 2).values(revoked_at=datetime.utcnow()))
            else:
                await other.execute(update(FactoryUser).where(FactoryUser.id == 2).values(
                    {"role": "member"} if lost == "role" else {"removed_at": datetime.utcnow()}))
        await lock(db)

    monkeypatch.setattr(service, "serialize_policy_write", lose_then_lock)
    answer = await client.post(f"{SESSIONS}/{row.id}/stop", headers=headers)
    assert (answer.status_code, answer.json()["detail"]) == (403, "supervisor_session_not_owner")
    assert not env.spawner.kills


async def test_failed_notice_leaves_the_admins_stop(phones, env, monkeypatch, caplog):
    client, _, _, runtime = phones
    row = await _run_as(runtime, env, monkeypatch, (await _launch(env)).id)
    async with env.sessions.begin() as db:
        db.add(link(1, actor_id=row.actor_id, receives_unprompted=True))
    monkeypatch.setattr(notices, "enqueue", AsyncMock(side_effect=OSError("private-path")))
    answer = await client.post(f"{SESSIONS}/{row.id}/stop", headers=await _sign_in(env, 2, "browser"))
    assert (answer.status_code, answer.json()["state"], answer.json()["stopped_by_admin_id"]) == (200, "stopped", 2)
    async with env.sessions() as db:
        assert (await db.get(SupervisorSession, row.id)).stopped_by_admin_id == 2
        assert await db.scalar(select(FactoryAuditEvent.actor_user_id).where(
            FactoryAuditEvent.event_kind == "supervisor_session.stop")) == 2
        assert await db.scalar(select(ConversationMessage.id)) is None
    assert "Supervisor stop notice failed (OSError)" in caplog.text and "private-path" not in caplog.text


@pytest.mark.parametrize("teams", [[1], [1, 2]])
async def test_list_names_the_teams_that_a_running_supervisor_serves(phones, env, monkeypatch, teams):
    """A Director sees the Supervisor of a person only when they direct each of its teams. So the dialog never guesses."""
    client, owner, admin, _ = phones
    row = await _launch(env)
    async with env.sessions.begin() as db:
        db.add(FactoryUser(id=4, display_name="Second Director", role="member"))
        await db.flush()
        db.add(TeamDirector(preset_id=1, user_id=4))
        if 2 in teams:
            db.add(TeamDirector(preset_id=2, user_id=1))
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == 2).values(supervisor_actor_id=row.actor_id))
    for headers in (owner, admin):
        assert [item["serves"] for item in (await client.get(SESSIONS, headers=headers)).json()] == [teams]
    director = (await client.get(SESSIONS, headers=await _sign_in(env, 4, "browser"))).json()
    assert [item["serves"] for item in director] == ([[1]] if teams == [1] else [])


async def _assert_owner_matching_emergency_restart_denied(env, monkeypatch):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    kill = Mock(side_effect=AssertionError("Emergency restart reached the fake kill boundary"))
    monkeypatch.setattr(env.spawner, "kill_session", kill)
    principal = replace(env.principal, role="admin", credential="emergency_key")
    async with env.sessions() as db:
        with pytest.raises(service.SupervisorSessionError, match="^signin_required$"):
            await service.restart(db, principal, row.id, service.SupervisorRestart(mode="plain"),
                                  probe=probe, spawner=env.spawner)
        assert (await db.get(SupervisorSession, row.id)).state == "running"
    kill.assert_not_called()


async def test_owner_matching_emergency_key_cannot_restart(env, monkeypatch):
    await _assert_owner_matching_emergency_restart_denied(env, monkeypatch)


@pytest.mark.removal_probe
async def test_emergency_restart_credential_guard_is_required(env, monkeypatch):
    _replace_guard(monkeypatch, "_owned_session", "require_user(principal)", "pass")
    with pytest.raises(AssertionError, match="Emergency restart reached the fake kill boundary"):
        await _assert_owner_matching_emergency_restart_denied(env, monkeypatch)


def _replace_guard(monkeypatch, name, condition, replacement):
    function = getattr(service, name)
    source = getsource(function)
    assert source.count(condition) == 1
    variant = {}
    exec(compile(source.replace(condition, replacement), getsourcefile(function), "exec"), vars(service), variant)
    monkeypatch.setattr(service, name, variant[name])


@pytest.mark.parametrize("verified", [True, False])
async def test_removal_commits_before_stopping_owned_supervisor(env, monkeypatch, verified):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    if not verified:
        probe.boot = "other-boot"
    original_stop = service.stop_owned_sessions
    cleanup_finished = asyncio.Event()
    cleanup_errors = []

    async def stop_after_commit(db, user_id):
        try:
            async with env.sessions() as observer:
                assert (await observer.get(FactoryUser, user_id)).removed_at is not None
            await original_stop(db, user_id, probe=probe, spawner=env.spawner)
        except Exception as exc:
            cleanup_errors.append(exc)
        finally:
            cleanup_finished.set()

    async def fixture_db():
        async with env.sessions() as db:  # Like the app's own: the route guard may commit the session's last use.
            yield db
            await db.commit()

    monkeypatch.setattr(database, "AsyncSessionLocal", env.sessions)
    monkeypatch.setattr(service, "stop_owned_sessions", stop_after_commit)
    monkeypatch.setitem(app.dependency_overrides, get_db, fixture_db)
    async with env.sessions() as db:
        db.add(TeamDirector(preset_id=1, user_id=2))
        admin = await create_session(db, 2, "browser", None)
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete("/api/v1/users/1", headers={"X-Synth-City-User-Session": admin})
        assert response.status_code == 204
    await asyncio.wait_for(cleanup_finished.wait(), timeout=5)
    assert not cleanup_errors
    async with env.sessions() as db:
        removed = await db.get(SupervisorSession, row.id)
        assert removed.state == ("stopped" if verified else "lost")
        finding = await db.scalar(select(OperationsFinding).where(OperationsFinding.kind == "supervisor_stop_unproven"))
        assert (finding is None) == verified
    assert bool(env.spawner.kills) == verified


@pytest.mark.removal_probe
@pytest.mark.parametrize("guard", ["owner", "identity", "resume"])
async def test_guard_dependency_stops_before_fake_process_boundary(env, monkeypatch, guard):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    boundary = Mock(side_effect=AssertionError("Reached the fake process boundary"))
    monkeypatch.setattr(env.spawner, "kill_session", boundary)
    async with env.sessions() as db:
        if guard == "owner":
            principal = replace(env.principal, user_id=3)
            monkeypatch.setattr(service, "_owned_session", AsyncMock(return_value=await db.get(SupervisorSession, row.id)))
            action = service.stop(db, principal, row.id, probe=probe, spawner=env.spawner)
        elif guard == "identity":
            probe.starts.clear()
            monkeypatch.setattr(service, "_proved_pane", lambda *_: True)
            action = service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
        else:
            monkeypatch.setattr(service, "_verified_resume", lambda *_: str(uuid4()))
            action = service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="resume"),
                                     probe=probe, spawner=env.spawner)
        with pytest.raises(AssertionError, match="Reached the fake process boundary"):
            await action
        boundary.assert_called_once_with(row.tmux_session, supervisor=True)


@pytest.mark.removal_probe
@pytest.mark.parametrize("guard", ["kill_acknowledged", "pane_gone"])
async def test_stopped_transition_depends_on_both_completion_guards(env, monkeypatch, guard):
    row = await _launch(env)
    probe = FakePaneProbe(row)

    def fake_kill(name, *, supervisor):
        assert name == row.tmux_session and supervisor
        if guard == "kill_acknowledged":
            probe.rows.clear()
        return {"killed": guard == "pane_gone"}

    monkeypatch.setattr(env.spawner, "kill_session", fake_kill)
    check = {
        "kill_acknowledged": 'result.get("killed") is True',
        "pane_gone": 'record.end_reason = "stop_waiting_for_pane"\n'
        '            if name not in await asyncio.to_thread(probe.panes)',
    }[guard]
    stop_record = service.stop_record
    source = getsource(stop_record)
    assert source.count(check) == 1
    variant = {}
    omitted = check.rsplit("if ", 1)[0] + "if True" if guard == "pane_gone" else "True"
    exec(compile(source.replace(check, omitted), getsourcefile(stop_record), "exec"), vars(service), variant)
    monkeypatch.setattr(service, "stop_record", variant["stop_record"])
    async with env.sessions() as db:
        stopped = await service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
        assert stopped.state == "stopped", "Removing the guard must trip its stopping-state assertion"


async def test_removal_cleanup_does_not_run_on_rollback_or_nested_commit(env, monkeypatch):
    cleanup = AsyncMock()
    monkeypatch.setattr(service, "_stop_committed_removal", cleanup)
    async with env.sessions() as db:
        async with db.begin_nested():
            service.stop_owned_sessions_after_commit(db, env.principal.user_id)
        await asyncio.sleep(0)
        cleanup.assert_not_awaited()
        await db.rollback()
    await asyncio.sleep(0)
    cleanup.assert_not_awaited()
