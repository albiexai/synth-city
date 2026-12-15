"""Supervisor status with synthetic panes and in-process check-ins."""

from datetime import datetime, timedelta, timezone
from inspect import getsource, getsourcefile
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.api.v1.supervisor_sessions import SupervisorSessionDetail
from app.models.database import MailExternalActor, OperationsFinding, SupervisorSession
from app.services import agent_team_supervisor_service as checkins
from app.services.supervisor_sessions import reconcile, service, tmux
from tests.supervisor_sessions.test_launch import _launch, env as env
from tests.supervisor_sessions.test_stop_restart import FakePaneProbe
from tests.users.test_user_sessions import signin_config as signin_config


pytestmark = pytest.mark.asyncio

QUESTION = "❯ 1. Confirm the next step\n☐ Continue\nEnter to select · ↑/↓ to navigate · Esc to cancel"


async def test_running_supervisor_projects_question_and_clears_on_idle_screen(env):
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": "claude-code"}))
    probe = FakePaneProbe(row)
    probe.capture = Mock(side_effect=[QUESTION, "Running a tool", QUESTION, "❯ "])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with env.sessions() as db:
        for offset in (0, 5, 10):
            await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=offset), spawner=env.spawner)
            current = await db.get(SupervisorSession, row.id)
            assert SupervisorSessionDetail.from_session(current).model_dump()["waiting_input"] == {
                "reason": "question", "since": now,
            }
        await reconcile.reconcile_all(db, probe=probe, now=now + timedelta(seconds=15), spawner=env.spawner)
        assert SupervisorSessionDetail.from_session(current).model_dump()["waiting_input"] is None
        assert current.waiting_input_reason is None and current.waiting_input_since is None
    assert [call.args for call in probe.capture.call_args_list] == [(row.pane_id,)] * 4
    assert env.spawner.kills == []


async def test_capture_is_ignored_when_pane_changes_during_observation(env):
    row = await _launch(env, payload=env.payload.model_copy(update={"provider": "claude-code"}))
    probe = FakePaneProbe(row)

    def replace_before_return(_):
        probe.starts.clear()
        return QUESTION

    probe.capture = Mock(side_effect=replace_before_return)
    async with env.sessions() as db:
        await reconcile.reconcile_all(db, probe=probe, now=datetime.now(timezone.utc), spawner=env.spawner)
        current = await db.get(SupervisorSession, row.id)
        assert current.waiting_input_reason is None and current.waiting_input_since is None
    probe.capture.assert_called_once_with(row.pane_id)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="A captured screen needs a current pane identity.")
async def test_capture_invariant_detects_removed_identity_check(env, monkeypatch):
    monkeypatch.setattr(service, "pane_matches", lambda *_: True)
    await test_capture_is_ignored_when_pane_changes_during_observation(env)


async def test_managed_pane_capture_only_uses_the_dedicated_socket(monkeypatch):
    run = Mock()
    run.return_value.returncode = 0
    run.return_value.stdout = QUESTION
    monkeypatch.setattr(tmux.subprocess, "run", run)
    assert tmux.PaneProbe().capture("%42") == QUESTION
    assert run.call_args.args[0] == ["tmux", "--supervisor-server", "capture-pane", "-p", "-t", "%42"]


async def test_nonrunning_supervisor_does_not_capture(env):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    probe.capture = Mock()
    async with env.sessions() as db:
        current = await db.get(SupervisorSession, row.id)
        current.state = "starting"
        await db.commit()
        await reconcile.reconcile_all(db, probe=probe, now=datetime.now(timezone.utc), spawner=env.spawner)
    probe.capture.assert_not_called()


async def test_unverified_supervisor_does_not_capture(env):
    row = await _launch(env)
    probe = FakePaneProbe(row)
    probe.starts.clear()
    probe.capture = Mock(return_value=QUESTION)
    async with env.sessions() as db:
        await reconcile.reconcile_all(db, probe=probe, now=datetime.now(timezone.utc), spawner=env.spawner)
    probe.capture.assert_not_called()


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Verify the pane before capturing its screen.")
async def test_capture_invariant_detects_removed_identity_preflight(env, monkeypatch):
    monkeypatch.setattr(service, "pane_matches", lambda *_: True)
    await test_unverified_supervisor_does_not_capture(env)


async def test_token_checkin_records_one_overlap_finding_for_the_running_session(env):
    row = await _launch(env)
    now = datetime.now(timezone.utc)
    async with env.sessions() as db:
        actor = await db.get(MailExternalActor, row.actor_id)
        query = select(OperationsFinding).where(OperationsFinding.kind == "two_supervisors")
        await checkins.supervisor_checkin(db, actor, row.preset_id, now + timedelta(minutes=10), via="pane", now=now)
        assert (await db.scalars(query)).all() == []

        await checkins.supervisor_checkin(db, actor, row.preset_id, now + timedelta(minutes=10), via="token", now=now)
        [finding] = (await db.scalars(query)).all()
        assert finding.subject == f"supervisor_session:{row.id}"
        assert finding.scope_id == row.scope_id and finding.occurrences == 1
        finding.status = "resolved"
        await db.commit()

        await checkins.supervisor_checkin(db, actor, row.preset_id, now + timedelta(minutes=11), via="token", now=now)
        assert (await db.scalars(query)).all() == [finding]
        assert (await db.get(SupervisorSession, row.id)).state == "running"
    assert env.spawner.kills == []


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Pane check-ins must not raise an overlap finding.")
async def test_overlap_invariant_detects_removed_token_source_check(env, monkeypatch):
    original = checkins.supervisor_checkin
    source = getsource(original)
    condition = 'if via == "token":'
    if source.count(condition) != 1:
        raise RuntimeError("could not isolate the check-in source condition")
    variant = dict(vars(checkins))
    exec(compile(source.replace(condition, "if True:", 1), getsourcefile(original), "exec"), variant)
    monkeypatch.setattr(checkins, "supervisor_checkin", variant["supervisor_checkin"])
    await test_token_checkin_records_one_overlap_finding_for_the_running_session(env)
