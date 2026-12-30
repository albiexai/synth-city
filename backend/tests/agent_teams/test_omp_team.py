"""Isolated oh-my-pi belongs to the slot without granting Agent Mail authority."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.database import AgentPaneBinding, AgentTeamSlot, MailAgentSession
from app.models.schemas import AgentTeamLaunchRequest, AgentTeamPresetCreate, AgentTeamSlotCreate
from app.services import agent_activity_service as activity
from app.services import agent_team_service as teams
from app.services import omp_activity_service as omp_activity
from app.services import omp_mail_readiness
from app.services.providers import omp_cli as omp


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_omp_team_uses_saved_identity_and_separates_display_from_mail(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(teams, "isolated_omp_root", lambda: tmp_path)
    monkeypatch.setattr(omp, "isolated_omp_root", lambda: tmp_path)
    monkeypatch.setattr(omp_mail_readiness, "omp_mail_readiness", lambda: (True, None))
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
    with monkeypatch.context() as missing:
        missing.setattr(omp_mail_readiness, "omp_mail_readiness", lambda: (False, "Missing extension"))
        blocked = await teams.agent_team_service.plan_launch(db, preset.id, request, synchronize=False)
        assert blocked.items[0].block_code == "agent_mail_not_configured"
    launches = []

    def spawn(provider, options, **kwargs):
        assert provider == "omp-cli"
        assert options.omp_slot_id == slot.id
        launches.append(options)
        return {"session_id": options.omp_plain_session_id, "pane_pid": 52, "tmux_target": "isolated:0.0"}

    monkeypatch.setattr(teams, "spawn_session", spawn)
    monkeypatch.setattr(teams, "read_proc_stat", lambda pid: (1, "17"))
    monkeypatch.setattr(teams, "process_is_confirmed_dead", lambda pid: False)  # the fake pane is alive
    monkeypatch.setattr(teams, "START_CHECK_SECONDS", 0)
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
    with monkeypatch.context() as outside_fixture:
        outside_fixture.setattr(settings, "test_instance", False)
        assert (await activity._team_inputs(db, preset.id))[0][3] == []

    foreign = tmp_path / "other-checkout"
    foreign.mkdir()
    with pytest.raises(omp.ProviderLaunchError) as override:
        teams.agent_team_service._spawn_options_for_slot(slot, prompt=None, repo_path_override=str(foreign))
    assert override.value.block_code == omp.OMP_SESSION_CODE

    detected = {"provider": slot.provider, "pid": db_binding.pane_pid, "cwd": str(repo),
                "tmux_target": db_binding.tmux_target}
    other_binding = AgentPaneBinding(preset_id=preset.id, slot_id=slot.id,
                                     pane_pid=53, pane_proc_start="17", tmux_target="isolated-other:0.0")

    async def matching(sessions, bindings):
        return await teams.agent_team_service._matching_session(
            db, slot, sessions, set(), requires_disambiguation=False,
            attached_sessions=[], pane_bindings=bindings,
        )

    monkeypatch.setattr(omp_activity, "bound_omp_process", lambda *args: None)
    assert await matching([detected], [db_binding]) == {"binding_status": "ambiguous"}
    monkeypatch.setattr(omp_activity, "bound_omp_process", lambda *args: object())
    assert (await matching([detected], [db_binding]))["binding_status"] == "bound"
    assert await matching([
        detected, {**detected, "pid": other_binding.pane_pid, "tmux_target": other_binding.tmux_target},
    ], [db_binding, other_binding]) == {"binding_status": "ambiguous"}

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
    for session_id, duplicate in ((inputs[0][2], True), (None, False)):
        refused = activity._observe(slot.id, slot.provider, session_id, inputs[0][3], duplicate, now)
        assert (refused.state, refused.reason, refused.waiting_input) == ("unknown", "native_identity_mismatch", None)
    assert not activity._private_activities(inputs, [snapshot], [metadata], now)[slot.id].settlement_id

    binding = replace(inputs[0][3][0], native_pid=54, registered_at=now)
    monkeypatch.setattr(activity, "observe_omp_pane", lambda *_: ("working", "native_pane_title"))
    monkeypatch.setattr(activity, "observe_omp_extension",
                        lambda *_: ("idle", "native_turn_completed", now, "synthetic-event", "session_stop"))
    note = {}
    contradicted = activity._observe(slot.id, slot.provider, inputs[0][2], [binding], False, now, provenance=note)
    assert (contradicted.state, contradicted.reason, note["input_wait_reason"]) == (
        "working", "native_pane_title", "clear",
    )
    assert "event_id" not in note

    incomplete = activity._observe(slot.id, slot.provider, inputs[0][2],
                                   [binding, replace(binding, tmux_target="other:0.0")], False, now)
    assert (incomplete.state, incomplete.reason) == ("unknown", "observation_unavailable")

    monkeypatch.setattr(activity, "observe_omp_pane", lambda *_: ("idle", "native_pane_title"))
    corroborated = activity._observe(slot.id, slot.provider, inputs[0][2], [binding], False, now)
    assert (corroborated.state, corroborated.reason) == ("idle", "native_turn_completed")
    ambiguous = activity._observe(slot.id, slot.provider, inputs[0][2],
                                  [binding, replace(binding, binding_id=1234)], False, now)
    assert (ambiguous.state, ambiguous.reason) == ("idle", "native_pane_title")

    plan = await teams.agent_team_service.plan_launch(db, preset.id, request, synchronize=False)
    assert plan.items[0].block_code == "omp_session_invalid"
    assert [omp_activity.omp_title_state(title) for title in (
        "π > example", "π ! example", "π : example", "π ⠙ example", "transport idle", "π X example",
    )] == ["idle", "waiting_input", "working", "working", None, None]
    assert activity.recognize_native_input_wait("omp-cli", "╭─ Ask ─╮") == "question"
    assert activity.recognize_native_input_wait("omp-cli", "│ Allow tool: bash") == "question"
