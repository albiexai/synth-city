"""Shared display facts do not change wake or work authority."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, AgentPaneBinding, MailTeamMember, MailAgentSession,
    TeamGithubScope, GithubWorkItem, GithubWorkspace, MailPaneLifecycle,
)
from app.models.schemas import AgentActivityObservation
from app.services import agent_activity_service as activity
from app.services.agent_mail_service import agent_mail_service, MailWakeError
from app.api.v1.agent_bridge.router import _project_mail_wake_state
from app.utils import peer_process
from tests.agent_teams.test_github_verification_service import _database as _team_database


async def seed_agent(db, monkeypatch, *, observation_age=timedelta(hours=3)):
    now = datetime.utcnow()
    team = AgentTeamPreset(name="Status fixture")
    db.add(team)
    await db.flush()
    slot = AgentTeamSlot(preset_id=team.id, display_name="Owner", provider="codex-cli",
                         repo_id="fixture", repo_name="fixture", repo_path="/tmp/status-fixture",
                         launch_options={"session_id": "11111111-1111-4111-8111-111111111111"})
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key=f"slot:{slot.id}", participant_kind="team_slot",
                            team_preset_id=team.id, team_slot_id=slot.id,
                            repo_id="fixture", repo_name="fixture", repo_path=slot.repo_path,
                            display_name="Owner")
    db.add(member)
    await db.flush()
    pane = MailAgentSession(member_id=member.id, provider=slot.provider, source="observed",
                           session_key="tmux:%fixture", pane_id="%fixture", pid=710001,
                           tmux_target="status-fixture:0.0", team_preset_id=team.id,
                           team_slot_id=slot.id, mailbox_status="observed",
                           last_seen_at=now-observation_age)
    mcp = MailAgentSession(member_id=member.id, provider=slot.provider, source="mcp",
                          session_key="mcp:fixture", team_preset_id=team.id,
                          team_slot_id=slot.id, mailbox_status="connected", last_seen_at=now,
                          capability_token_hash="synthetic-private-hash", wake_enabled=True,
                          bound_pane_pid=pane.pid, bound_pane_proc_start="fixture-start",
                          cwd=slot.repo_path)
    db.add_all([pane,mcp,AgentPaneBinding(preset_id=team.id, slot_id=slot.id,
                  pane_pid=pane.pid, pane_proc_start="fixture-start", tmux_target=pane.tmux_target)])
    scope = TeamGithubScope(preset_id=team.id, repo_owner="fixture", repo_name="repo",
                            repo_path=slot.repo_path)
    db.add(scope)
    await db.flush()
    item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Status fixture",
                         issue_url="https://github.com/fixture/repo/issues/1",
                         github_updated_at=now, dispatch_status="dispatched",
                         owner_slot_id=slot.id, dispatch_nonce="fixture-epoch")
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(scope_id=scope.id, path="/tmp/status-fixture-owner",
                                leased_item_id=item.id, lease_token="synthetic-private-lease",
                                lease_last_owner_contact_at=now-timedelta(minutes=5))
    db.add(workspace)
    await db.commit()
    idle_at = (now-observation_age).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_: True)
    monkeypatch.setattr(agent_mail_service, "_pid_is_running", lambda *_: True)
    def native_observation(slot_id, *_args, **_kwargs):
        return AgentActivityObservation(slot_id=slot_id, state="idle",
                                        reason="native_turn_completed", observed_at=idle_at)
    monkeypatch.setattr(activity, "_observe", native_observation)
    return team,slot,member,pane,mcp,item,workspace,idle_at


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_team_and_factory_publish_the_same_status_facts():
    for check in (
        _check_old_observation_has_shared_online_idle_and_actual_wake_refusal,
        _check_factory_session_uses_the_same_display_facts,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _team_database() as db:
                await check(db, monkeypatch)


async def _check_old_observation_has_shared_online_idle_and_actual_wake_refusal(db, monkeypatch):
    team,slot,member,pane,mcp,item,workspace,idle_at = await seed_agent(db,monkeypatch)
    before = (pane.last_seen_at,mcp.last_seen_at,item.dispatch_status,item.last_nudge_at,
              item.ack_received_at,workspace.lease_token,workspace.lease_last_owner_contact_at)
    def no_input(*_args, **_kwargs):
        raise AssertionError("An expired observation must not send input")

    async def keep_observation(_db):
        pass

    async def unread_mail(_db, _member_id):
        return 1, 0

    with monkeypatch.context() as wake:
        wake.setattr(agent_mail_service, "sync_observed_sessions", keep_observation)
        wake.setattr(agent_mail_service, "counts_for_member", unread_mail)
        wake.setattr(agent_mail_service, "_send_tmux_inbox_check", no_input)
        result = await agent_mail_service.wake_members_with_results(db, {member.id})
        assert result[member.id] == {
            "wake_attempted": False,
            "wake_succeeded": False,
            "wake_error": "wake_target_stale",
        }

    monkeypatch.setattr(agent_mail_service,"_wake_member",no_input)
    mail = next(m for m in await agent_mail_service.list_team(db) if m.id==member.id)
    live = (await _project_mail_wake_state([{"provider":slot.provider,"tmux_target":pane.tmux_target,
                  "pane_id":pane.pane_id,"cwd":slot.repo_path,"pid":str(pane.pid)}],db))[0]
    roster = (await activity.observe_team(db,team.id)).slots[0]
    facts = [mail.model_dump(mode="json").get("agent_status"), live.get("agent_status"),
             roster.model_dump(mode="json").get("agent_status")]
    for status in facts:
        assert status is not None, "Each real read must expose the shared display status"
        assert status["session_state"]=="online"
        assert status["activity_state"]=="idle"
        assert status["wake_state"]=="cannot_wake"
        assert status["wake_reason"]=="wake_target_stale"
        assert status["idle_since"]==idle_at.isoformat().replace("+00:00","Z")
    await db.refresh(pane)
    await db.refresh(mcp)
    await db.refresh(item)
    await db.refresh(workspace)
    after = (pane.last_seen_at,mcp.last_seen_at,item.dispatch_status,item.last_nudge_at,
             item.ack_received_at,workspace.lease_token,workspace.lease_last_owner_contact_at)
    assert after==before
    assert "synthetic-private" not in str(facts)


async def _check_factory_session_uses_the_same_display_facts(db,monkeypatch):
    from app.services.factory_projection_service import work_projections
    team,slot,member,pane,mcp,item,workspace,idle_at = await seed_agent(db,monkeypatch)
    scope = await db.get(TeamGithubScope,item.scope_id)
    projections = await work_projections(db,[(item,scope,team)],datetime.now(timezone.utc))
    status = projections[0].session.agent_status
    assert status is not None
    assert status.session_state=="online"
    assert status.activity_state=="idle"
    assert status.wake_state=="cannot_wake"
    assert status.wake_reason=="wake_target_stale"
    assert status.idle_since==idle_at


@pytest.mark.asyncio
async def test_mail_activity_does_not_override_native_evidence():
    cases = (
        'unknown',
        'stopped',
    )
    for native_state in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _team_database() as db:
                from app.services.agent_status_service import agent_status_service
                team,slot,member,pane,mcp,*_ = await seed_agent(db,monkeypatch)
                mcp.activity="working"
                await db.commit()
                monkeypatch.setattr(activity,"_observe",lambda slot_id,*args,**kwargs:
                                    AgentActivityObservation(slot_id=slot_id,state=native_state,
                                                             reason="native_log_unavailable"))
                status=(await agent_status_service.for_members(db,[member]))[member.id]
                assert status.activity_state==native_state
                assert status.idle_since is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_shared_status_read_cannot_save_native_identity(db,monkeypatch):
    from app.services.agent_status_service import agent_status_service
    team,slot,member,pane,mcp,*_=await seed_agent(db,monkeypatch)
    before=dict(slot.launch_options)
    def fake_native(slot_id,*args,provenance=None,**kwargs):
        if provenance is not None:
            provenance["discovered_session_id"]="22222222-2222-4222-8222-222222222222"
        return AgentActivityObservation(slot_id=slot_id,state="unknown",
                                         reason="restart_needed_for_observation")
    monkeypatch.setattr(activity,"_observe",fake_native)
    async def no_save(*args,**kwargs):
        raise AssertionError("The shared display must not save native identity")
    monkeypatch.setattr(activity,"_save_codex_identities",no_save)
    status=(await agent_status_service.for_members(db,[member]))[member.id]
    assert status.activity_state=="unknown"
    await db.refresh(slot)
    assert slot.launch_options==before


@pytest.mark.asyncio
async def test_shared_status_unknown_idle_time_is_not_mailbox_age(db,monkeypatch):
    from app.services.agent_status_service import agent_status_service
    team,slot,member,*_=await seed_agent(db,monkeypatch)
    monkeypatch.setattr(activity,"_observe",lambda slot_id,*args,**kwargs:
                        AgentActivityObservation(slot_id=slot_id,state="idle",
                                                 reason="native_turn_completed"))
    status=(await agent_status_service.for_members(db,[member]))[member.id]
    assert status.activity_state=="idle"
    assert status.idle_since is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('fresh', None),
    ), id="allowed"),
    pytest.param((
        ('opted_out', 'wake_opted_out'),
    ), id="opted-out"),
    pytest.param((
        ('expired_mcp', 'wake_target_unbound'),
        ('wrong_provider', 'wake_target_unbound'),
        ('wrong_slot', 'wake_target_unbound'),
    ), id="unbound"),
    pytest.param((
        ('ambiguous', 'wake_target_ambiguous'),
    ), id="ambiguous"),
])
async def test_shared_wake_state_matches_delivery_resolver(cases):
    for case, reason in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _team_database() as db:
                await _check_shared_wake_state_matches_delivery_resolver(db, monkeypatch, case, reason)


async def _check_shared_wake_state_matches_delivery_resolver(db, monkeypatch, case, reason):
    from app.services.agent_status_service import agent_status_service
    team, slot, member, pane, mcp, *_ = await seed_agent(
        db, monkeypatch, observation_age=timedelta(seconds=1))
    if case == "opted_out":
        mcp.wake_enabled = False
    elif case == "expired_mcp":
        mcp.last_seen_at = datetime.utcnow() - timedelta(hours=3)
    elif case == "wrong_provider":
        mcp.provider = "claude-code"
    elif case == "wrong_slot":
        mcp.team_slot_id = slot.id + 100
    elif case == "ambiguous":
        db.add(MailAgentSession(
            member_id=member.id, provider=mcp.provider, source="mcp", session_key="mcp:second",
            team_preset_id=team.id, team_slot_id=slot.id, mailbox_status="connected",
            capability_token_hash="synthetic-second-hash", last_seen_at=datetime.utcnow(),
            bound_pane_pid=pane.pid, bound_pane_proc_start=mcp.bound_pane_proc_start,
            cwd=slot.repo_path, wake_enabled=True))
    await db.commit()
    if reason is None:
        assert (await agent_mail_service._nudge_session_for_member(db, member.id, datetime.utcnow())).id == pane.id
    else:
        with pytest.raises(MailWakeError, match=reason):
            await agent_mail_service._nudge_session_for_member(db, member.id, datetime.utcnow())
    status = (await agent_status_service.for_members(db, [member]))[member.id]
    assert status.wake_state == ("can_wake" if reason is None else "cannot_wake")
    assert status.wake_reason == reason


@pytest.mark.asyncio
async def test_factory_native_inputs_match_team_inputs_for_lifecycle():
    cases = (
        False,
        True,
    )
    for retired in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _team_database() as db:
                await _check_factory_native_inputs_match_team_inputs_for_lifecycle(db, monkeypatch, retired)


async def _check_factory_native_inputs_match_team_inputs_for_lifecycle(db, monkeypatch, retired):
    from app.services.agent_status_service import agent_status_service
    from app.services.factory_projection_service import actor_evidence
    team, slot, member, pane, mcp, *_ = await seed_agent(db, monkeypatch)
    db.add(MailPaneLifecycle(pane_pid=pane.pid, pane_proc_start=mcp.bound_pane_proc_start,
                            retired_at=datetime.utcnow() if retired else None))
    await db.commit()
    expected = await activity._team_inputs(db, team.id)
    seen = []
    def capture_inputs(slot_id, provider, session_id, bindings, duplicate, now):
        seen.append((slot_id, provider, session_id, bindings, duplicate))
        return AgentActivityObservation(slot_id=slot_id, state="unknown", reason="observation_unavailable")
    monkeypatch.setattr(activity, "_observe", capture_inputs)
    slots, members, sessions, bindings, lifecycles = await actor_evidence(db, {team.id}, {})
    # Legacy association keeps membership for both lifecycle rows.
    assert (pane.pid, mcp.bound_pane_proc_start) in lifecycles
    await agent_status_service.for_snapshot(db, members, slots, sessions, bindings, lifecycles)
    assert seen == expected
    assert bool(seen[0][3]) is not retired


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_input_wait_display_does_not_change_wake_or_owner_authority(db, monkeypatch):
    from app.models.schemas import NativeInputWait
    team, slot, member, pane, mcp, item, workspace, _ = await seed_agent(db, monkeypatch)
    now = datetime.now(timezone.utc)
    before = (item.dispatch_status, item.ack_received_at, workspace.lease_last_owner_contact_at)

    def waiting(slot_id, *_args, **_kwargs):
        return AgentActivityObservation(slot_id=slot_id, state="idle", reason="native_input_wait",
            observed_at=now, waiting_input=NativeInputWait(reason="question", observed_at=now))

    monkeypatch.setattr(activity, "_observe", waiting)
    result = (await activity.observe_team(db, team.id)).slots[0]
    assert result.waiting_input.reason == "question"
    assert result.agent_status.waiting_input.reason == "question"
    assert result.agent_status.wake_state == "cannot_wake"
    await db.refresh(item); await db.refresh(workspace)
    assert before == (item.dispatch_status, item.ack_received_at, workspace.lease_last_owner_contact_at)


def test_opencode_member_below_2_shows_its_refusal_only_where_probes_are_allowed():
    cases = (
        True,
        False,
    )
    for check_opencode in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            _check_opencode_member_below_2_shows_its_refusal_only_where_probes_are_allowed(monkeypatch, check_opencode)


def _check_opencode_member_below_2_shows_its_refusal_only_where_probes_are_allowed(monkeypatch, check_opencode):
    from types import SimpleNamespace

    from app.services import agent_mail_service as mail
    from app.services.agent_status_service import agent_status_service
    from app.services.opencode_version import BLOCK_CODE

    calls = []

    def refuse(session):
        calls.append(session)
        raise MailWakeError(BLOCK_CODE)

    monkeypatch.setattr(agent_mail_service, "_nudge_from_sessions", lambda *_a: SimpleNamespace(provider="opencode-cli"))
    monkeypatch.setattr(mail.AgentMailService, "_require_opencode_2_pane", staticmethod(refuse))
    member = SimpleNamespace(id=7, team_slot_id=None, team_preset_id=None, participant_kind="repo")
    status = agent_status_service._project([member], {}, [], {}, datetime.now(timezone.utc), check_opencode=check_opencode)[7]
    if check_opencode:
        assert (status.wake_state, status.wake_reason) == ("cannot_wake", BLOCK_CODE)
        assert len(calls) == 1
    else:
        # Factory reads never run the OpenCode check (no version probe).
        assert status.wake_state == "can_wake"
        assert calls == []


# --- #982: the factory snapshot and the team read must count shared native session ids the same way -------------

SHARED_ID = "22222222-2222-4222-8222-222222222222"


async def _two_slots_sharing_a_session(db, team, provider):
    for index in range(2):
        db.add(AgentTeamSlot(preset_id=team.id, display_name=f"{provider}-{index}", provider=provider,
                             repo_id="fixture", repo_name="fixture", repo_path="/tmp/status-fixture",
                             position=10 + index, launch_options={"session_id": SHARED_ID}))
    await db.commit()


async def _snapshot_and_team_inputs(db, monkeypatch, team):
    from app.services.agent_status_service import agent_status_service
    from app.services.factory_projection_service import actor_evidence
    expected = await activity._team_inputs(db, team.id)
    seen = []

    def capture_inputs(slot_id, provider, session_id, bindings, duplicate, now):
        seen.append((slot_id, provider, session_id, bindings, duplicate))
        return AgentActivityObservation(slot_id=slot_id, state="unknown", reason="observation_unavailable")

    monkeypatch.setattr(activity, "_observe", capture_inputs)
    slots, members, sessions, bindings, lifecycles = await actor_evidence(db, {team.id}, {})
    await agent_status_service.for_snapshot(db, members, slots, sessions, bindings, lifecycles)
    return expected, seen


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_two_slots_sharing_a_native_session_are_flagged_alike_in_the_snapshot_and_the_team_read():
    cases = (
        'codex-cli',
        'claude-code',
        'muse-cli',
        'antigravity-cli',
    )
    for provider in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _team_database() as db:
                team, *_ = await seed_agent(db, monkeypatch)
                await _two_slots_sharing_a_session(db, team, provider)
                expected, seen = await _snapshot_and_team_inputs(db, monkeypatch, team)
                assert seen == expected
                shared = [entry for entry in seen if entry[2] == SHARED_ID]
                assert len(shared) == 2 and all(entry[4] is True for entry in shared)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_shared_conversation_is_unattributable_for_antigravity_and_not_consulted_for_muse(monkeypatch):
    """What the flag changes today, in the observer itself: it matters for antigravity-cli only."""
    from app.services.agent_activity_service import ActivityBinding, _observe
    now = datetime.now(timezone.utc)
    binding = ActivityBinding(710001, "fixture-start", "/tmp/status-fixture", None, None, "t:0.0", 1)
    monkeypatch.setattr(activity, "_process", lambda pid: ("S", "fixture-start"))
    antigravity = _observe(1, "antigravity-cli", SHARED_ID, [binding], True, now)
    assert (antigravity.state, antigravity.reason) == ("unknown", "duplicate_native_identity")
    reasons = {}
    for flag in (False, True):
        muse = _observe(1, "muse-cli", SHARED_ID, [binding], flag, now)
        reasons[flag] = (muse.state, muse.reason)
    assert reasons[True] == reasons[False] and reasons[True][1] != "duplicate_native_identity"
