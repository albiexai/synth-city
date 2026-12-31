"""Reconcile database lifecycles against a fake managed server and clock."""

from datetime import datetime, timedelta, timezone
from inspect import getsource, getsourcefile
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.database import ConversationMessage, FactoryAuditEvent, FactoryUser, OperationsFinding, SupervisorSession
from app.services.principal import Principal
from app.services.supervisor_sessions import reconcile, service, tmux
from app.services.user_sessions import create_session
from tests.conversation.conftest import link
from tests.supervisor_sessions.test_launch import _launch, env as env
from tests.supervisor_sessions.test_stop_restart import FakePaneProbe, _fake_runtime
from tests.users.test_user_sessions import signin_config as signin_config


pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signin_config")]


async def test_verified_running_codex_session_captures_exact_rollout_once(env, monkeypatch):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    now = datetime.now(timezone.utc)
    native_id = str(uuid4())
    lookup = Mock(return_value=SimpleNamespace(session_id=native_id))
    monkeypatch.setattr(reconcile, "_new_codex_rollout", lookup)
    async with env.sessions() as db:
        result = await reconcile.reconcile_all(db, probe=probe, now=now, spawner=env.spawner)
        assert result["verified"] == 1
        found = await db.get(SupervisorSession, row.id)
        assert found.verified_at == now.replace(tzinfo=None)
        assert found.harness_session_id == native_id
        await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=30), spawner=env.spawner)
    lookup.assert_called_once_with(row.pane_pid, row.checkout_path, now, row.started_at.replace(tzinfo=timezone.utc))
    assert not env.spawner.kills


@pytest.mark.parametrize("gone", [False, True])
async def test_startup_marks_old_boot_or_missing_pane_lost_before_yield(env, monkeypatch, gone):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    if gone:
        probe.rows.clear()
    else:
        probe.boot = "different-boot"
    recheck = Mock()
    monkeypatch.setattr(reconcile, "PaneProbe", lambda: probe)
    monkeypatch.setattr(service.access_revocation, "recheck_after_commit", recheck)
    async with reconcile.reconcile_supervisor_sessions(env.sessions):
        async with env.sessions() as db:
            lost = await db.get(SupervisorSession, row.id)
            assert lost.state == "lost" and lost.ended_at is not None
            assert lost.verified_at is None and lost.end_reason == "pane_lost"
            audit = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "supervisor_session.lost"))
            assert audit.sanitized_reason == "pane_lost"
    recheck.assert_called_once()
    assert not env.spawner.kills


@pytest.mark.parametrize("has_orphan", [False, True])
async def test_stale_start_detects_orphan_and_never_touches_team_panes(env, has_orphan):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    if not has_orphan:
        probe.rows.clear()
    probe.rows["unrelated-team"] = [("%99", 999)]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with env.sessions() as db:
        starting = await db.get(SupervisorSession, row.id)
        starting.state = "starting"
        starting.created_at = now - timedelta(seconds=60)
        await db.commit()
        await reconcile.reconcile_all(db, probe=probe, now=now, spawner=env.spawner)
        assert starting.state == "starting"

        outcome = await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=1), spawner=env.spawner)
        if has_orphan:
            assert outcome["lost"] == 1 and starting.state == "lost" and starting.ended_at is None
            assert starting.end_reason == "launch_incomplete_orphan_pane"
            finding = await db.scalar(select(OperationsFinding).where(
                OperationsFinding.kind == "launch_incomplete_orphan_pane"))
            assert finding is not None
            outcome = await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=2), spawner=env.spawner)
            assert outcome["released"] == 0 and starting.ended_at is None, "A visible orphan must keep its reservation"
            assert not service.prove_ended(starting, probe=probe)
            probe.rows.pop(row.tmux_session)
            assert not service.prove_ended(starting, probe=probe), "Only the reconciler releases an orphan"
            outcome = await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=3), spawner=env.spawner)
            assert outcome["released"] == 1 and starting.ended_at == now + timedelta(seconds=3)
            starting.pane_pid = starting.pane_proc_start = starting.boot_id = None  # an orphan has no recorded pane
            assert service.prove_ended(starting, probe=probe)
            await db.refresh(finding)
            assert finding.status == "resolved"
        else:
            assert outcome["failed"] == 1 and starting.state == "failed"
            assert starting.ended_at == now + timedelta(seconds=1)
    assert not env.spawner.kills
    assert probe.rows == {"unrelated-team": [("%99", 999)]}


async def test_expired_launch_reservation_cannot_spawn_after_checkout(env):
    async def expire_during_checkout(*args, **kwargs):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with env.sessions() as db:
            row = await db.scalar(select(SupervisorSession))
            row.created_at = now - timedelta(seconds=61)
            await db.commit()
            probe = SimpleNamespace(panes=lambda: {})
            results = await reconcile.reconcile_all(db, probe=probe, now=now, spawner=env.spawner)
            assert results["failed"] == 1
        return env.path

    env.checkout.side_effect = expire_during_checkout
    with pytest.raises(service.SupervisorSessionError, match="^supervisor_launch_context_changed$"):
        await _launch(env)
    assert not env.spawner.calls and not env.spawner.kills
    async with env.sessions() as db:
        released = await db.scalar(select(SupervisorSession))
        assert released.state == "failed" and released.end_reason == "launch_incomplete"


@pytest.mark.parametrize("verified", [True, False])
async def test_stopping_retry_requires_proof(env, monkeypatch, verified):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    if not verified:
        probe.starts.clear()
    async with env.sessions() as db:
        stopping = await db.get(SupervisorSession, row.id)
        stopping.state = "stopping"
        await db.commit()
        results = await reconcile.reconcile_all(db, probe=probe, now=datetime.utcnow(), spawner=env.spawner)
        expected = "stopped" if verified else "stopping"
        assert results[expected] == 1 and stopping.state == expected
        assert (stopping.ended_at is not None) == verified
    assert bool(env.spawner.kills) == verified


@pytest.mark.parametrize(("prior_boot", "visible", "expected"), [
    (True, False, "lost"),
    (True, True, "stopping"),
    (False, False, "stopping"),
])
async def test_stopping_reconciliation_resolves_only_absent_prior_boot(env, prior_boot, visible, expected):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    if prior_boot:
        probe.boot = "different-boot"
    if not visible:
        probe.rows.clear()
    now = datetime.utcnow()
    async with env.sessions() as db:
        stopping = await db.get(SupervisorSession, row.id)
        stopping.state = "stopping"
        await db.commit()
        counts = await reconcile.reconcile_all(db, probe=probe, now=now, spawner=env.spawner)
        assert counts[expected] == 1 and stopping.state == expected
        assert stopping.ended_at == (now if expected == "lost" else None)
    assert not env.spawner.kills


@pytest.mark.removal_probe
async def test_orphan_release_depends_on_pane_disappearance(env, monkeypatch):
    original = reconcile._reconcile_record
    source = getsource(original)
    condition = "record.end_reason == _ORPHAN_PANE and name not in panes"
    assert source.count(condition) == 1
    variant = {}
    exec(compile(source.replace(condition, "record.end_reason == _ORPHAN_PANE"),
                 getsourcefile(original), "exec"), vars(reconcile), variant)
    monkeypatch.setattr(reconcile, "_reconcile_record", variant["_reconcile_record"])
    with pytest.raises(AssertionError, match="A visible orphan must keep its reservation"):
        await test_stale_start_detects_orphan_and_never_touches_team_panes(env, True)


async def test_tick_recovers_user_removal_committed_before_cleanup(env, monkeypatch):
    row = await _launch(env)
    probe = _fake_runtime(env, row, monkeypatch)
    async with env.sessions() as db:
        now = datetime.utcnow()
        (await db.get(FactoryUser, env.principal.user_id)).removed_at = now
        await db.commit()
        results = await reconcile.reconcile_all(db, probe=probe, now=now, spawner=env.spawner)
        assert results["stopped"] == 1
    assert env.spawner.kills == [(row.tmux_session, True)]


async def test_unavailable_discovery_preserves_current_binding(env):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    probe.panes = Mock(side_effect=OSError("Fixture pane probe unavailable"))
    async with env.sessions() as db:
        results = await reconcile.reconcile_all(db, probe=probe, now=datetime.utcnow(), spawner=env.spawner)
        assert results["unavailable"] == 1
        existing = await db.get(SupervisorSession, row.id)
        assert existing.state == "running" and existing.verified_at == row.verified_at
    assert not env.spawner.kills


@pytest.mark.parametrize(("state", "sessions", "expected"), [
    ("stopping", "", "stopped"),
    ("stopping", "$1\n", "stopping"),
    ("running", "", "lost"),
    ("running", "$1\n", "unavailable"),
])
async def test_a_running_server_without_sessions(env, monkeypatch, state, sessions, expected):
    """#3570: a stop that waits finishes and a lost Supervisor is found, but not on an unclear answer."""
    answers = {"list-panes": (1, "", "no current target\n"), "list-sessions": (0, sessions, ""),
               "--probe-socket-state": (0, "present\n", "")}
    monkeypatch.setattr(tmux.PaneProbe, "_run", lambda _, *args: subprocess.CompletedProcess(args, *answers[args[0]]))
    row = await _launch(env)
    probe = FakePaneProbe(row)  # the same start of the computer, and the process number is in use
    probe.panes = tmux.PaneProbe().panes
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, row.id)
        record.state = state
        record.end_reason = "stop_waiting_for_pane" if state == "stopping" else None
        await db.commit()
        results = await reconcile.reconcile_all(db, probe=probe, now=datetime.utcnow(), spawner=env.spawner)
        assert results[expected] == 1
        assert record.state == (state if sessions else expected)
        assert (record.ended_at is None) == bool(sessions)
    assert not env.spawner.kills


@pytest.mark.parametrize("socket_state", ["absent", "present", "unknown"])
async def test_raw_probe_distinguishes_absence_from_unavailable_server(monkeypatch, socket_state):
    failed = subprocess.CompletedProcess([], 1, "", "")
    socket = subprocess.CompletedProcess([], 0 if socket_state != "unknown" else 1, socket_state, "")
    runner = Mock(side_effect=[failed, socket])
    monkeypatch.setattr(tmux.subprocess, "run", runner)
    if socket_state == "absent":
        assert tmux.PaneProbe().panes() == {}
    else:
        with pytest.raises(OSError, match="observation failed"):
            tmux.PaneProbe().panes()
    commands = [call.args[0] for call in runner.call_args_list]
    assert all(command[:2] == ["tmux", "--supervisor-server"] for command in commands)
    assert commands[-1][2:] == ["--probe-socket-state"]


@pytest.mark.removal_probe
@pytest.mark.parametrize(("check", "alter"), [
    ("record.tmux_session == name", lambda row, probe: setattr(row, "tmux_session", "unrelated-team")),
    ("panes.get(name) == [(record.pane_id, pid)]", lambda row, probe: probe.rows.clear()),
    ("record.boot_id == boot_id", lambda row, probe: setattr(probe, "boot", "different-boot")),
    ("probe.process_matches(pid, record.pane_proc_start)", lambda row, probe: probe.starts.clear()),
])
async def test_proof_guard_removal_is_visible_with_fake_identity(check, alter):
    row = SimpleNamespace(
        actor_id=2, id=1, tmux_session="synth-supervisor-2-1", pane_id="%42",
        pane_pid=123, pane_proc_start="222", boot_id="initial-boot",
    )
    probe = FakePaneProbe(row)
    alter(row, probe)
    original = service.pane_matches
    assert not original(row, probe, probe.panes(), probe.boot_id())
    source = getsource(original)
    assert source.count(check) == 1
    variant = {}
    exec(compile(source.replace(check, "True"), getsourcefile(original), "exec"), vars(service), variant)
    assert variant["pane_matches"](row, probe, probe.panes(), probe.boot_id())


async def test_reconciler_finishes_an_admins_stop_and_tells_the_owner_once(env, monkeypatch):
    """The pane outlives the request. The page then still names the admin who began the stop."""
    row = await _launch(env)
    probe = FakePaneProbe(row)
    monkeypatch.setattr(env.spawner, "kill_session", lambda name, *, supervisor: {"killed": True})
    async with env.sessions.begin() as db:
        await create_session(db, 2, "browser", None)
        db.add(link(1, actor_id=row.actor_id, receives_unprompted=True))
    admin = Principal(2, "admin", "session", "api", session_id=1)
    async with env.sessions() as db:
        assert (await service.stop(db, admin, row.id, probe=probe, spawner=env.spawner)).state == "stopping"
        assert await db.scalar(select(func.count(ConversationMessage.id))) == 0, "It has not stopped yet"
    probe.rows.clear()
    async with env.sessions() as db:
        for _ in range(2):
            await reconcile.reconcile_all(db, probe=probe, now=datetime.now(timezone.utc), spawner=env.spawner)
        found = await db.get(SupervisorSession, row.id, populate_existing=True)
        assert (found.state, found.stopped_by_admin_id) == ("stopped", 2)
        assert await db.scalar(select(func.count(ConversationMessage.id))) == 1
