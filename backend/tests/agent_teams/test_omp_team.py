"""Isolated oh-my-pi belongs to the slot without granting Agent Mail authority."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.database import AgentPaneBinding, AgentTeamSlot, MailAgentSession
from app.models.schemas import AgentTeamLaunchRequest, AgentTeamPresetCreate, AgentTeamSlotCreate
from app.services import agent_activity_service as activity
from app.services import agent_team_service as teams
from app.services.omp_activity_service import omp_title_state
from app.services.providers import omp_cli as omp


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_omp_team_uses_saved_identity_and_separates_display_from_mail(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(teams, "isolated_omp_root", lambda: tmp_path)
    monkeypatch.setattr(omp, "isolated_omp_root", lambda: tmp_path)
    monkeypatch.setattr(omp.OmpCliProvider, "get_status", lambda self: {"installed": True})
    async def no_external_sessions(_db):
        return None

    monkeypatch.setattr(teams.agent_mail_service, "sync_observed_sessions", no_external_sessions)
    repo = tmp_path / "repo"
    repo.mkdir()
    preset = await teams.agent_team_service.create_preset(db, AgentTeamPresetCreate(name="Isolated omp fixture", slots=[
        AgentTeamSlotCreate(display_name="Member", provider="omp-cli", repo_path=str(repo)),
    ]))
    slot = await db.get(AgentTeamSlot, preset.slots[0].id)
    request = AgentTeamLaunchRequest(skip_plan_confirmation=True, reuse_existing=False)
    launches = []

    def spawn(provider, options, **kwargs):
        assert provider == "omp-cli"
        assert options.omp_slot_id == slot.id
        launches.append(options)
        return {"session_id": options.omp_plain_session_id, "pane_pid": 52, "tmux_target": "isolated:0.0"}

    monkeypatch.setattr(teams, "spawn_session", spawn)
    monkeypatch.setattr(teams, "read_proc_stat", lambda pid: (1, "17"))
    monkeypatch.setattr(teams.agent_team_service, "_discover_sessions", lambda: [])
    result = await teams.agent_team_service.launch(db, preset.id, request)
    assert result.items[0].status == "spawned"
    assert slot.launch_mode == "resume"
    assert slot.launch_options["session_id"] == launches[0].omp_plain_session_id

    identity = {}
    inputs = await activity._team_inputs(db, preset.id, identity=identity)
    assert identity[slot.id][1] == ()
    assert (await db.scalars(select(MailAgentSession))).all() == []
    db_binding = (await db.scalars(select(AgentPaneBinding))).one()
    assert inputs[0][3][0].pane_pid == db_binding.pane_pid

    def observe(pid, start, slot_id, session_id, cwd, target):
        assert (pid, start, slot_id, session_id, cwd, target) == (
            52, "17", slot.id, slot.launch_options["session_id"], str(repo), "isolated:0.0",
        )
        return "waiting_input", "native_pane_title"

    monkeypatch.setattr(activity, "observe_omp_pane", observe)
    monkeypatch.setattr(activity, "_process", lambda pid: ("S", "17"))
    now = datetime.now(timezone.utc)
    metadata = {}
    snapshot = activity._observe(*inputs[0], now, provenance=metadata)
    assert snapshot.waiting_input.reason == "question"
    assert not activity._private_activities(inputs, [snapshot], [metadata], now)[slot.id].settlement_id
    plan = await teams.agent_team_service.plan_launch(db, preset.id, request, synchronize=False)
    assert plan.items[0].block_code == "omp_session_invalid"
    assert [omp_title_state(title) for title in (
        "π > example", "π ! example", "π : example", "π ⠙ example", "transport idle", "π X example",
    )] == ["idle", "waiting_input", "working", "working", None, None]
    assert activity.recognize_native_input_wait("omp-cli", "╭─ Ask ─╮") == "question"
    assert activity.recognize_native_input_wait("omp-cli", "│ Allow tool: bash") == "question"
