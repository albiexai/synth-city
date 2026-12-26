"""Team summaries collect existing observations without adding authority."""
from contextlib import asynccontextmanager
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, GithubApprovalRequest, GithubBacklogCoordination,
    GithubOwnerObservationPause, GithubWorkItem, GithubWorkspace,
    MailAgentSession, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.models.github_work_progress_schemas import GithubPublicationObservation, GithubWorkProgressResponse, GithubWorkRemainingView
from app.models.schemas import AgentActivityObservation, NativeInputWait
from app.services import agent_activity_service as activity
from app.services.agent_team_campaign_service import agent_team_campaign_service
from app.services.agent_team_summary_service import AgentTeamSummaryService, TeamSummaryBusy
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.github_operator_context_service import bind_attempt
from tests.agent_teams.test_native_activity import _codex_long_turn


@pytest_asyncio.fixture
async def db(tmp_path):
    async with _summary_database(tmp_path) as session:
        yield session


@asynccontextmanager
async def _summary_database(tmp_path):
    # Timeout cancellation can discard a connection. A file preserves the store across that boundary.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'summary.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def seed(db, statuses=("dispatched",), *, enabled=True):
    team = AgentTeamPreset(name="Summary", description="Ship the release.",
                           parent_issue_url="https://github.com/example/repo/issues/506", autonomy_enabled=enabled)
    db.add(team)
    await db.flush()
    scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="repo",
                            repo_path="/private/repo", enabled=enabled)
    db.add(scope)
    await db.flush()
    slot = AgentTeamSlot(preset_id=team.id, display_name="Owner", provider="codex-cli",
                         repo_path="/private/repo", repo_id="private", repo_name="repo",
                         bootstrap_prompt="private-launch-prompt", launch_options={"secret": "private-launch-option"})
    db.add(slot)
    await db.flush()
    items = []
    for n, status in enumerate(statuses, 1):
        item = GithubWorkItem(scope_id=scope.id, issue_number=n, issue_title="Item",
                              issue_url=f"https://github.com/example/repo/issues/{n}",
                              github_updated_at=datetime.utcnow(), dispatch_status=status,
                              owner_slot_id=slot.id, dispatch_nonce=f"private-nonce-{n}")
        db.add(item)
        items.append(item)
    await db.commit()
    return team, scope, items


def progress(item_id, *, low=10, high=20, actor="owner", state="current", expired=False, confidence="medium"):
    now = datetime.now(timezone.utc)
    return GithubWorkProgressResponse(work_item_id=item_id, dispatch_nonce="private-nonce", owner_slot_id=1,
        checked_at=now, valid_until=now + timedelta(seconds=-1 if expired else 15),
        phase="implementation", next_actor=actor, next_action="Continue the approved work.",
        publication=GithubPublicationObservation(state="current"),
        remaining_work=GithubWorkRemainingView(state=state, effort_low_minutes=low,
            effort_high_minutes=high, confidence=confidence, reason=None, reported_at=now))


class Progress:
    def __init__(self, values=None):
        self.values = values or {}
        self.calls = []

    async def summary(self, db, item_id):
        self.calls.append(item_id)
        value = self.values.get(item_id, progress(item_id))
        if callable(value):
            return await value(db, item_id)
        return value


class Attention:
    async def summary(self, db, preset_id):
        return {"coverage_complete": True, "actions": [],
                "observation_expires_at": datetime.now(timezone.utc) + timedelta(seconds=60)}

    async def dispatch_snapshot(self, db, scopes):
        return {"complete": True, "actions": []}


class InspectionAttention(Attention):
    async def dispatch_snapshot(self, db, scopes):
        return await github_operator_attention_service.dispatch_snapshot(db, scopes)


def service(monkeypatch, values=None, attention=None, hold=None, **kwargs):
    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: hold)
    reads = Progress(values)
    return AgentTeamSummaryService(progress=reads, attention=attention or Attention(), **kwargs), reads


class ObservationClock:
    """Advance the summary deadline only when a test read spends time."""

    def __init__(self):
        self.now = 0.0
        self.deadline = 0.0

    def time(self):
        return self.now

    async def wait_for(self, read, timeout):
        self.deadline = self.now + timeout
        task = asyncio.create_task(read)
        try:
            return await task
        except asyncio.CancelledError:
            if task.cancelled() and self.now == self.deadline:
                raise TimeoutError from None
            raise

    async def spend(self, seconds):
        self.now = min(self.now + seconds, self.deadline)
        if self.now == self.deadline:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)  # Deliver cancellation without waiting on wall time.


@pytest.fixture
def observation_clock(monkeypatch):
    return _prepare_observation_clock(monkeypatch)


def _prepare_observation_clock(monkeypatch):
    from app.models.schemas import UnansweredRequestView
    from app.services import agent_team_summary_service as summary_module
    from app.services.mail_request_stall_service import mail_request_stall_service

    clock = ObservationClock()
    monkeypatch.setattr(summary_module, "asyncio", SimpleNamespace(
        get_running_loop=lambda: clock, wait_for=clock.wait_for,
    ))
    # Mail has its own real monotonic deadline. These cases exercise progress reads only.
    monkeypatch.setattr(mail_request_stall_service, "capture_baseline", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(mail_request_stall_service, "observe", AsyncMock(return_value=UnansweredRequestView()))
    return clock


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_summary_reads_share_the_team_slot_and_cache_by_scope(db, monkeypatch):
    team, _, _ = await seed(db, ())
    summary, _ = service(monkeypatch)
    real_summary = summary.summary
    observed = await real_summary(db, team.id)
    gate, entered = asyncio.Event(), asyncio.Event()
    clock = 0.0
    current_hold = None
    calls = []

    async def observe(db, preset_id, scope_id=None, provider=None, *, publication):
        calls.append((preset_id, scope_id, provider))
        entered.set()
        await gate.wait()
        return observed.model_copy(update={
            "description": f"Observation {len(calls)}", "hold_code": current_hold,
        })

    monkeypatch.setattr(summary, "summary", observe)
    monkeypatch.setattr(summary, "_clock", lambda: clock)
    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: current_hold)
    readers = [asyncio.create_task(summary._shared_summary(db, team.id)) for _ in range(20)]
    await entered.wait()
    await asyncio.sleep(0)
    assert calls == [(team.id, None, None)]
    gate.set()
    first, *others = await asyncio.gather(*readers)
    assert all(result is first for result in others)
    assert first.checked_at == observed.checked_at
    assert await summary._shared_summary(db, team.id) is first

    forced = await summary._shared_summary(db, team.id, force=True)
    assert forced.description == "Observation 2"
    assert await summary._shared_summary(db, team.id, force=True) is forced
    filtered = await summary._shared_summary(db, team.id, scope_id=41)
    assert filtered.description == "Observation 3"
    assert await summary._shared_summary(db, team.id, scope_id=41, force=True) is filtered
    assert await summary._shared_summary(db, team.id) is forced

    # An expired result or changed HOLD must not serve a pre-existing gate.
    clock = 10
    gate.clear()
    entered.clear()
    canceled = asyncio.create_task(summary._shared_summary(db, team.id, force=True))
    await entered.wait()
    monkeypatch.setattr(summary, "observation_seconds", 0.001)
    busy = Mock()
    monkeypatch.setattr("app.services.agent_team_summary_service.operations_health_service.note_team_summary_failure", busy)
    with pytest.raises(TeamSummaryBusy):
        await summary._shared_summary(db, team.id, scope_id=42, source="filtered")
    busy.assert_called_once_with(team.id, "filtered", "busy")
    monkeypatch.setattr(summary, "observation_seconds", 8)
    survivor = asyncio.create_task(summary._shared_summary(db, team.id, force=True))
    other_scope = asyncio.create_task(summary._shared_summary(db, team.id, provider="codex-cli"))
    await asyncio.sleep(0)
    canceled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await canceled
    assert len(calls) == 4
    gate.set()
    renewed, provider = await asyncio.gather(survivor, other_scope)
    assert renewed.description == "Observation 4" and provider.description == "Observation 5"
    current_hold = "hold"
    held = await summary._shared_summary(db, team.id)
    assert held.hold_code == "hold" and held.description == "Observation 6"

    # A busy native worker is one failed summary observation even for a shared HTTP result.
    clock = 20
    monkeypatch.setattr(summary, "summary", real_summary)
    monkeypatch.setattr(activity, "observe_team", AsyncMock(side_effect=activity.NativeObservationBusy))
    busy.reset_mock()
    native_busy = await summary._shared_summary(db, team.id, force=True)
    assert not native_busy.coverage_complete
    busy.assert_called_once_with(team.id, "team", "busy", "native")


@pytest.mark.asyncio
async def test_empty_team_has_zero_effort_and_no_actor(db, monkeypatch):
    team, _, _ = await seed(db, ())
    summary, reads = service(monkeypatch)
    result = await summary.summary(db, team.id)
    assert result.description == "Ship the release."
    assert "outcome" not in type(result).model_fields
    assert "done_when" not in type(result).model_fields
    assert result.parent_issue_url.endswith("/issues/506")
    assert result.supervisor == "none"
    assert result.supervisor_source is None
    assert result.remaining_work.state == "known"
    assert result.remaining_work.effort_low_minutes == result.remaining_work.effort_high_minutes == 0
    assert result.next_actors == [] and result.next_actor_coverage_complete
    assert result.coverage_complete and result.coverage_reason == []
    assert reads.calls == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_summary_reports_public_native_reason_without_private_identity(tmp_path_factory):
    cases = (
        ('restart_needed_for_observation', 'restart_needed_for_observation'),
        ('no_native_event', 'no_native_event'),
        ('completion_unconfirmed', 'completion_unconfirmed'),
        ('native_event_unsupported', 'native_event_unsupported'),
        ('native_progress_without_start', 'native_progress_without_start'),
        ('native_history_limit', 'native_history_limit'),
        ('observation_invalid', 'observation_invalid'),
        ('observation_incomplete', 'observation_incomplete'),
        (None, 'observation_unavailable'),
        ('private-native-debug-value', 'observation_unavailable'),
    )
    for reason, expected in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_summary_reports_public_native_reason_without_private_identity(db, monkeypatch, reason, expected)


async def _check_summary_reports_public_native_reason_without_private_identity(db, monkeypatch, reason, expected):
    team, _, items = await seed(db)
    slot_id = items[0].owner_slot_id

    async def native(db, preset_id, **kwargs):
        inputs = await activity._team_inputs(db, preset_id, 256)
        kwargs["input_fence"].update({entry[0]: entry for entry in inputs})
        return SimpleNamespace(slots=[SimpleNamespace(slot_id=slot_id, state="unknown", reason=reason,
            waiting_input=None)], valid_until=datetime.now(timezone.utc) + timedelta(seconds=60))

    from app.services import agent_activity_service as activity
    monkeypatch.setattr(activity, "observe_team", native)
    summary, _ = service(monkeypatch)
    result = await summary.summary(db, team.id)
    assert not result.coverage_complete
    assert [(entry.code, entry.slot_id, entry.activity_reason) for entry in result.coverage_reason] == [
        ("native_unknown", slot_id, expected)]
    assert result.remaining_work.state == "known"
    assert "private-launch-option" not in result.model_dump_json()
    assert "private-native-debug-value" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('token_count', 1, True),
    ), id="recent"),
    pytest.param((
        ('item_completed', 181, False),
        (None, 1, False),
    ), id="missing-or-expired"),
])
async def test_work_item_gate_observes_long_codex_activity(tmp_path_factory, cases):
    for event, age, complete in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_work_item_gate_observes_long_codex_activity(db, monkeypatch, tmp_path, event, age, complete)


async def _check_work_item_gate_observes_long_codex_activity(db, monkeypatch, tmp_path, event, age, complete):
    team, _, (candidate, active_work) = await seed(db, ("verifying", "dispatched"))
    worker = AgentTeamSlot(preset_id=team.id, position=1, display_name="Other owner", provider="codex-cli",
        repo_path="/synthetic/project", repo_id="fixture", repo_name="fixture")
    db.add(worker)
    await db.flush()
    active_work.owner_slot_id = worker.id
    await db.commit()
    team_id, owner_slot_id, worker_slot_id = team.id, candidate.owner_slot_id, worker.id
    gate_item_id = candidate.id if complete else active_work.id

    observed = datetime.now(timezone.utc)
    rollout = {"log": tmp_path / "long.jsonl", "cwd": tmp_path, "now": observed}
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    monkeypatch.setattr(activity, "_MAX_HISTORY_BYTES", 8192)
    session_id = "isolated-long-turn"
    _codex_long_turn(rollout, session_id, start_age=3600, filler_bytes=4 * 4096,
                     progress_event=event, progress_age=age)
    state, reason, timestamp = activity._native_state(rollout["log"], session_id, str(tmp_path),
        observed, observed - timedelta(hours=2))

    async def native(db, preset_id, **kwargs):
        inputs = await activity._team_inputs(db, preset_id, 256)
        kwargs["input_fence"].update({entry[0]: entry for entry in inputs})
        return SimpleNamespace(slots=[
            AgentActivityObservation(slot_id=owner_slot_id, state="idle", reason="native_turn_completed"),
            AgentActivityObservation(slot_id=worker_slot_id, state=state, reason=reason, observed_at=timestamp),
        ], valid_until=observed + timedelta(seconds=60))

    monkeypatch.setattr(activity, "observe_team", native)
    summary, _ = service(monkeypatch)
    global_summary = await summary.summary(db, team_id)
    assert global_summary.coverage_complete is complete
    gate = await summary.for_work_item(db, team_id, gate_item_id)
    assert gate.coverage_complete is complete
    assert [(row.code, row.slot_id) for row in gate.coverage_reason] == (
        [] if complete else [("native_unknown", worker_slot_id)])


async def bind_quiet_summary_member(
    db, team, monkeypatch, *, reason, age_seconds=600, waiting=False, recent_registration=False,
):
    slot = await db.scalar(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == team.id))
    slot_id = slot.id
    if recent_registration:
        # The Pi binding takes its registration time from the authenticated Mail session.
        slot.provider = "pi-cli"
    member = MailTeamMember(identity_key="quiet-member", repo_id="fixture", repo_path="/synthetic/project",
        repo_name="fixture", display_name="Worker", team_preset_id=team.id, team_slot_id=slot_id)
    db.add(member)
    await db.flush()
    db.add_all([
        AgentPaneBinding(pane_pid=41002, pane_proc_start="29", slot_id=slot_id, preset_id=team.id, tmux_target="%10"),
        MailAgentSession(member_id=member.id, provider=slot.provider, source="mcp", session_key="quiet-session",
            team_slot_id=slot_id, team_preset_id=team.id, bound_pane_pid=41002, bound_pane_proc_start="29",
            cwd="/synthetic/project", capability_token_hash="synthetic-hash", mailbox_status="connected",
            pid=41003 if recent_registration else None, created_at=datetime.utcnow()),
    ])
    await db.commit()

    def observe(slot_id, provider, session_id, bindings, duplicate, now, *, provenance=None):
        assert len(bindings) == 1
        observed_at = now - timedelta(seconds=age_seconds) if reason == "native_event_stale" else None
        wait = NativeInputWait(reason="question", observed_at=now) if waiting else None
        return AgentActivityObservation(
            slot_id=slot_id, state="unknown", reason=reason, observed_at=observed_at, waiting_input=wait)

    monkeypatch.setattr(activity, "_observe", observe)
    monkeypatch.setattr(activity, "_process_started_at",
        lambda start: datetime.now(timezone.utc) - timedelta(seconds=age_seconds))
    return member


def request_for(member_id):
    return MailMessage(kind="context_request", request_status="pending", recipient_member_id=member_id,
        audience_type="member", audience_id=str(member_id), body_markdown="Fixture request")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('quiet', 'native_event_stale', True),
        ('quiet', 'no_native_event', True),
    ), id="quiet"),
    pytest.param((
        ('just-launched', 'no_native_event', False),
        ('recent-registration', 'no_native_event', False),
    ), id="recent-start"),
    pytest.param((
        ('waiting-for-input', 'no_native_event', False),
        ('pending-request', 'native_event_stale', False),
    ), id="interactive-or-mail-wait"),
    pytest.param((
        ('dispatched', 'no_native_event', False),
        ('filtered-dispatch', 'native_event_stale', False),
        ('retained-lease', 'native_event_stale', False),
    ), id="owned-work"),
    pytest.param((
        ('unreadable', 'observation_unavailable', False),
    ), id="evidence-unreadable"),
])
async def test_only_quiet_live_slots_without_work_stop_blocking_coverage(tmp_path_factory, cases):
    for scenario, reason, expected_complete in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_only_quiet_live_slots_without_work_stop_blocking_coverage(db, monkeypatch, scenario, reason, expected_complete)


async def _check_only_quiet_live_slots_without_work_stop_blocking_coverage(
    db, monkeypatch, scenario, reason, expected_complete,
):
    statuses = {"dispatched": ("dispatched",), "filtered-dispatch": ("dispatched",), "retained-lease": ("merged",)}
    team, scope, items = await seed(db, statuses.get(scenario, ()))
    member = await bind_quiet_summary_member(
        db, team, monkeypatch, reason=reason, age_seconds=5 if scenario == "just-launched" else 600,
        waiting=scenario == "waiting-for-input", recent_registration=scenario == "recent-registration")
    scope_filter = None
    if scenario == "retained-lease":
        db.add(GithubWorkspace(scope_id=scope.id, path="/synthetic/leased", leased_item_id=items[0].id,
            lease_token="fixture-retained-lease"))
    if scenario == "pending-request":
        db.add(request_for(member.id))
    if scenario == "filtered-dispatch":
        other_scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="other",
            repo_path="/synthetic/other")
        db.add(other_scope)
        await db.flush()
        scope_filter = other_scope.id
    await db.commit()

    slot_id = member.team_slot_id
    summary, _ = service(monkeypatch)
    result = await summary.summary(db, team.id, scope_id=scope_filter)
    assert result.coverage_complete is expected_complete
    assert [(row.code, row.slot_id, row.activity_reason) for row in result.coverage_reason] == (
        [] if expected_complete else [("native_unknown", slot_id, reason)])
    assert [row.reason for row in result.waiting_input] == (["question"] if scenario == "waiting-for-input" else [])


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_request_arriving_during_the_summary_invalidates_quiet_coverage(db, monkeypatch):
    team, _, _ = await seed(db, ())
    member = await bind_quiet_summary_member(db, team, monkeypatch, reason="native_event_stale")
    member_id = member.id

    class NewRequestCampaign:
        async def summary(self, db, preset_id, actions, **kwargs):
            result = await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)
            db.add(request_for(member_id))
            await db.commit()
            return result

    summary, _ = service(monkeypatch, campaign=NewRequestCampaign())
    result = await summary.summary(db, team.id)
    assert not result.coverage_complete
    assert [row.code for row in result.coverage_reason] == ["source_changed"]
    assert result.waiting_input is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_work_item_summary_stays_complete_during_unrelated_progress_writes(db, monkeypatch):
    await db.execute(text("PRAGMA journal_mode=WAL"))
    await db.commit()
    team, _, (target, other) = await seed(db, ("dispatched", "dispatched"))
    member = await bind_quiet_summary_member(db, team, monkeypatch, reason="native_event_stale")
    target_id, other_id, member_id = target.id, other.id, member.id
    other_nonce = other.dispatch_nonce
    writer_sessions = async_sessionmaker(db.bind)
    writes = []

    async def write_progress(stage):
        async with writer_sessions() as writer:
            await writer.execute(update(GithubWorkItem).where(GithubWorkItem.id == other_id)
                                 .values(updated_at=datetime.utcnow()))
            if stage == "campaign":
                request = request_for(member_id)
                request.payload = {"work_item_id": other_id}
                writer.add(request)
                await writer.execute(update(GithubApprovalRequest).where(GithubApprovalRequest.work_item_id == other_id,
                    GithubApprovalRequest.status == "pending").values(status="superseded"))
                approval_round = writes.count("campaign") + 1
                writer.add(GithubApprovalRequest(work_item_id=other_id, request_kind="initial_plan",
                    dispatch_nonce=other_nonce, approval_round=approval_round, owner_member_id=member_id,
                    leader_member_id=member_id, request_fingerprint=f"unrelated-approval-{approval_round}"))
            await writer.commit()
        writes.append(stage)

    async def read_progress(db, item_id):
        await write_progress("progress")
        return progress(item_id)

    native_inputs = activity._team_inputs

    async def read_native(db, preset_id, max_rows=None, identity=None):
        result = await native_inputs(db, preset_id, max_rows, identity=identity)
        if identity is not None:
            await write_progress("baseline")
        return result

    def idle(slot_id, provider, session_id, bindings, duplicate, now, *, provenance=None):
        return AgentActivityObservation(slot_id=slot_id, state="idle", reason="turn_completed", observed_at=now)

    class WritingCampaign:
        async def summary(self, db, preset_id, actions, **kwargs):
            await write_progress("campaign")
            return await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)

    monkeypatch.setattr(activity, "_team_inputs", read_native)
    monkeypatch.setattr(activity, "_observe", idle)
    summary, reads = service(monkeypatch, {target_id: read_progress}, campaign=WritingCampaign())
    result = await summary.for_work_item(db, team.id, target_id)
    assert result.coverage_complete, result.coverage_reason
    assert result.supervisor_observation.unanswered_requests.complete
    assert reads.calls == [target_id]
    assert writes == ["baseline", "progress", "campaign"]

    full = await summary.summary(db, team.id)
    assert not full.coverage_complete
    assert any(reason.code == "source_changed" for reason in full.coverage_reason)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["item_once", "item_repeated", "request_repeated", "decision_between_attempts"])
async def test_work_item_summary_retries_only_within_the_scoped_source_limit(db, monkeypatch, scenario):
    team, scope, (target,) = await seed(db)
    item_id = target.id
    scope_id = scope.id
    recipient_id = None
    writes = 0
    if scenario == "request_repeated":
        recipient = MailTeamMember(identity_key="scoped-request-recipient", repo_id="fixture", repo_path="/fixture",
            repo_name="repo", display_name="Recipient", team_preset_id=team.id, team_slot_id=target.owner_slot_id)
        db.add(recipient)
        await db.commit()
        recipient_id = recipient.id

    async def read_progress(db, item_id):
        nonlocal writes
        if scenario != "request_repeated" and (not writes or scenario == "item_repeated"):
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                             .values(updated_at=datetime.utcnow()))
            await db.commit()
            writes += 1
        return progress(item_id)

    class RequestDuringPublication:
        async def summary(self, db, preset_id, actions, **kwargs):
            result = await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)
            # The Mail read has already run, so only the publication fence sees this unanswered request.
            request = request_for(recipient_id)
            request.payload = {"work_item_id": item_id}
            request.created_at = datetime.utcnow() - timedelta(days=1)
            db.add(request)
            await db.commit()
            return result

    campaign = RequestDuringPublication() if scenario == "request_repeated" else None
    summary, reads = service(monkeypatch, {item_id: read_progress}, campaign=campaign)
    if scenario == "decision_between_attempts":
        observe = summary._observe_summary

        async def observe_with_late_decision(*args, **kwargs):
            result = await observe(*args, **kwargs)
            if len(reads.calls) == 1:
                # Both snapshots on the next attempt see the same decision. Compare with the first attempt too.
                db.add(GithubBacklogCoordination(scope_id=scope_id, enabled=True, assessment_revision=1))
                await db.commit()
            return result

        monkeypatch.setattr(summary, "_observe_summary", observe_with_late_decision)

    result = await summary.for_work_item(db, team.id, item_id)
    complete = scenario == "item_once"
    repeated = scenario in {"item_repeated", "request_repeated"}
    changed_item = None if scenario == "decision_between_attempts" else item_id
    assert result.coverage_complete is complete
    assert reads.calls == [item_id] * (3 if repeated else 2)
    assert [(reason.code, reason.work_item_id) for reason in result.coverage_reason] == (
        [] if complete else [("source_changed", changed_item)])
    assert result.supervisor_observation.unanswered_requests.reason == (None if complete else "fence_changed")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["hold", "pause", "dispatch_action", "leader_assessment"])
async def test_work_item_summary_fails_closed_on_a_late_team_decision_gate(db, monkeypatch, gate):
    team, scope, (target, other) = await seed(db, ("dispatched", "dispatched"))
    target_id, other_id, scope_id = target.id, other.id, scope.id
    hold = None

    class DecisionCampaign:
        async def summary(self, db, preset_id, actions, **kwargs):
            nonlocal hold
            result = await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)
            if gate == "hold":
                hold = "hold"
            elif gate == "leader_assessment":
                db.add(GithubBacklogCoordination(scope_id=scope_id, enabled=True, assessment_revision=1))
            elif gate == "dispatch_action":
                item = await db.get(GithubWorkItem, other_id)
                item.dispatch_status = "awaiting_human_review"
                item.pr_number = 7
            else:
                item = await db.get(GithubWorkItem, other_id)
                item.dispatch_status = "escalated"
                item.escalation_reason = "owner_observation_pause"
                now = datetime.utcnow()
                db.add(GithubOwnerObservationPause(work_item_id=other_id, wait_key="fixture",
                    authority_sha256="fixture", status="paused", deadline=now, paused_at=now,
                    resume_deadline=now + timedelta(minutes=15)))
            await db.commit()
            return result

    attention = Attention() if gate == "pause" else InspectionAttention()
    summary, reads = service(monkeypatch, attention=attention, campaign=DecisionCampaign())
    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: hold)
    result = await summary.for_work_item(db, team.id, target_id)
    assert not result.coverage_complete
    assert reads.calls == [target_id]
    assert [(reason.code, reason.work_item_id) for reason in result.coverage_reason] == [("source_changed", None)]
    assert result.hold_code == hold
    assert result.waiting_input is None
    assert result.supervisor_observation.unanswered_requests.reason == "fence_changed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('native', OSError, 'observation_failed'),
        ('native', TimeoutError, 'observation_timeout'),
    ), id="native-observation"),
    pytest.param((
        ('publication', OperationalError, 'observation_failed'),
    ), id="publication-observation"),
])
async def test_summary_logs_sanitized_observation_failure(caplog, tmp_path_factory, cases):
    for phase, error_type, coverage_code in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                caplog.clear()
                await _check_summary_logs_sanitized_observation_failure(db, monkeypatch, caplog, phase, error_type, coverage_code)


async def _check_summary_logs_sanitized_observation_failure(db, monkeypatch, caplog, phase, error_type, coverage_code):
    team, _, _ = await seed(db, ())
    team_id = team.id
    summary, _ = service(monkeypatch)
    diagnostic = "forced observation failure\npassword=fixture-private-password"

    if phase == "native":
        async def fail(*args, **kwargs):
            raise error_type(diagnostic)

        monkeypatch.setattr(activity, "observe_team", fail)
    else:
        original = summary._snapshot
        snapshots = 0

        async def fail_at_publication(*args, **kwargs):
            nonlocal snapshots
            snapshots += 1
            if snapshots == 3:
                raise OperationalError("fixture-private-statement", ("fixture-private-parameter",), OSError(diagnostic))
            return await original(*args, **kwargs)

        monkeypatch.setattr(summary, "_snapshot", fail_at_publication)

    with caplog.at_level("WARNING", logger="app.services.agent_team_summary_service"):
        result = await summary.summary(db, team_id)
    assert not result.coverage_complete
    assert coverage_code in {reason.code for reason in result.coverage_reason}
    records = [record for record in caplog.records if record.name == "app.services.agent_team_summary_service"]
    (record,) = records
    message = record.getMessage()
    assert phase in message and error_type.__name__ in message
    assert "forced observation failure password=[redacted]" in message
    assert "fixture-private" not in message
    assert "\n" not in message and record.exc_info is None


@pytest.mark.asyncio
async def test_summary_reports_missing_progress_and_dispatch_coverage(db, monkeypatch):
    class Incomplete(Attention):
        async def dispatch_snapshot(self, db, scopes):
            return {"complete": False, "actions": []}

    team, _, items = await seed(db)
    item_id = items[0].id
    summary, _ = service(monkeypatch, {item_id: None}, attention=Incomplete())
    result = await summary.summary(db, team.id)
    assert not result.coverage_complete
    assert ("dispatch_incomplete", None) in [(entry.code, entry.work_item_id) for entry in result.coverage_reason]
    assert ("progress_missing", item_id) in [(entry.code, entry.work_item_id) for entry in result.coverage_reason]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_fresh_guard_allows_one_prompt_label_write(db, monkeypatch):
    from types import SimpleNamespace

    team, _, _ = await seed(db, ())
    summary, _ = service(monkeypatch)

    async def native(db, preset_id, *, input_fence, **kwargs):
        from app.services.agent_activity_service import _team_inputs

        input_fence.update({entry[0]: entry for entry in await _team_inputs(db, preset_id, 256)})
        return SimpleNamespace(slots=[], valid_until=datetime.now(timezone.utc) + timedelta(seconds=60))

    monkeypatch.setattr("app.services.agent_activity_service.observe_team", native)
    guard = await summary.summary(db, team.id)
    labels = {"synth-city-v43-review-hold"}
    attempted_at = guard.checked_at + timedelta(seconds=16)
    if guard.coverage_complete and attempted_at < guard.valid_until and guard.hold_code is None:
        labels.remove("synth-city-v43-review-hold")
    assert labels == set()
    assert guard.coverage_reason == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["hold", "work_item"])
async def test_late_changes_invalidate_the_guard_before_publication(db, monkeypatch, change):
    from app.services.agent_team_campaign_service import agent_team_campaign_service

    team, _, items = await seed(db)
    item_id = items[0].id
    hold_code = None

    class LateChange:
        async def summary(self, db, preset_id, actions, **kwargs):
            nonlocal hold_code
            result = await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)
            if change == "hold":
                hold_code = "hold"
            else:
                item = await db.get(GithubWorkItem, item_id)
                item.active_scope_revision += 1
                await db.commit()
            return result

    summary, _ = service(monkeypatch, campaign=LateChange())
    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: hold_code)
    result = await summary.summary(db, team.id)

    assert not result.coverage_complete and not result.next_actor_coverage_complete
    assert {entry.code for entry in result.coverage_reason} == {"source_changed"}
    assert result.hold_code == ("hold" if change == "hold" else None)
    assert ("hold" in {entry.code for entry in result.attention}) is (change == "hold")
    assert ("operator" in result.next_actors) is (change == "hold")
    assert result.waiting_input is None
    assert result.remaining_work.state == "unknown"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_session_ending_during_campaign_read_invalidates_native_coverage(tmp_path_factory):
    cases = (
        False,
        True,
    )
    for partial_mail_timeout in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_a_session_ending_during_campaign_read_invalidates_native_coverage(db, monkeypatch, partial_mail_timeout)


async def _check_a_session_ending_during_campaign_read_invalidates_native_coverage(db, monkeypatch, partial_mail_timeout):
    from sqlalchemy import select
    from app.config import settings
    from app.models.database import AgentPaneBinding, MailAgentSession, MailMessage, MailTeamMember
    from app.models.schemas import AgentActivityObservation
    from app.services import agent_activity_service as activity
    from app.services.agent_team_campaign_service import agent_team_campaign_service
    from app.services.mail_request_stall_service import mail_request_stall_service

    team, _, _ = await seed(db, ())
    slot_id = await db.scalar(select(AgentTeamSlot.id).where(AgentTeamSlot.preset_id == team.id))
    member = MailTeamMember(identity_key="late-session", repo_id="fixture", repo_path="/synthetic/project",
        repo_name="fixture", display_name="Worker", team_preset_id=team.id, team_slot_id=slot_id)
    db.add(member)
    await db.flush()
    binding = AgentPaneBinding(pane_pid=41001, pane_proc_start="28", slot_id=slot_id, preset_id=team.id, tmux_target="%9")
    session = MailAgentSession(member_id=member.id, provider="codex-cli", source="mcp", session_key="late-session",
        team_slot_id=slot_id, team_preset_id=team.id, bound_pane_pid=41001, bound_pane_proc_start="28",
        cwd="/synthetic/project", capability_token_hash="test-hash", mailbox_status="connected")
    db.add_all([binding, session])
    if partial_mail_timeout:
        requester = MailTeamMember(identity_key="late-session-requester", repo_id="fixture", repo_path="/synthetic/project",
            repo_name="fixture", display_name="Requester", team_preset_id=team.id)
        db.add(requester)
        await db.flush()
        created_at = datetime.utcnow() - timedelta(seconds=settings.mail_request_unanswered_seconds + 60)
        db.add_all(MailMessage(kind="context_request", request_status="pending", sender_member_id=requester.id,
            recipient_member_id=member.id, audience_type="member", audience_id=str(member.id),
            body_markdown="Disposable request", created_at=created_at) for _ in range(17))
    await db.commit()
    session_id, team_id = session.id, team.id
    session_ended = False
    earlier_mail = []
    read_native_inputs = activity._team_inputs
    read_mail = mail_request_stall_service.observe

    async def native_inputs(*args, **kwargs):
        if partial_mail_timeout and session_ended:
            raise TimeoutError
        return await read_native_inputs(*args, **kwargs)

    async def observe_mail(*args, **kwargs):
        result = await read_mail(*args, **kwargs)
        earlier_mail.append(result)
        return result

    def observe(slot_id, provider, session_id, bindings, duplicate, now, *, provenance=None):
        assert len(bindings) == 1
        return AgentActivityObservation(slot_id=slot_id, state="idle", reason="turn_completed", observed_at=now)

    class EndsSession:
        async def summary(self, db, preset_id, actions, **kwargs):
            nonlocal session_ended
            result = await agent_team_campaign_service.summary(db, preset_id, actions, **kwargs)
            session = await db.get(MailAgentSession, session_id)
            session.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
            session_ended = True
            return result

    monkeypatch.setattr(activity, "_observe", observe)
    monkeypatch.setattr(activity, "_team_inputs", native_inputs)
    monkeypatch.setattr(mail_request_stall_service, "observe", observe_mail)
    summary, _ = service(monkeypatch, campaign=EndsSession())
    result = await summary.summary(db, team_id)
    assert not result.coverage_complete and not result.next_actor_coverage_complete
    coverage_reason = "observation_timeout" if partial_mail_timeout else "fence_changed"
    assert [(entry.code, entry.source) for entry in result.coverage_reason] == [(coverage_reason, "native")]
    assert result.waiting_input is None
    assert result.remaining_work.state == "known"
    if partial_mail_timeout:
        (partial,) = earlier_mail
        assert not partial.complete and partial.reason == "entry_limit" and len(partial.items) == 16
        published_mail = result.supervisor_observation.unanswered_requests
        assert published_mail.items == [] and not published_mail.complete and published_mail.reason == "stall_timeout"
        assert all(entry.code != "unanswered_request" for entry in result.attention)
        (incomplete,) = [entry for entry in result.attention if entry.code == "unanswered_request_incomplete"]
        assert incomplete.coverage_reason == "stall_timeout"


@pytest.mark.asyncio
async def test_harness_filter_keeps_a_reason_without_exposing_the_other_slot(db, monkeypatch):
    from types import SimpleNamespace
    from app.services import agent_activity_service as activity

    team, _, _ = await seed(db, ())
    other = AgentTeamSlot(preset_id=team.id, display_name="Other", provider="claude-code",
                          repo_path="/private/repo", repo_id="private", repo_name="repo")
    db.add(other)
    await db.commit()
    other_id = other.id

    async def native(db, preset_id, *, input_fence, **kwargs):
        input_fence.update({entry[0]: entry for entry in await activity._team_inputs(db, preset_id, 256)})
        slots = [SimpleNamespace(slot_id=slot_id, state="unknown" if slot_id == other_id else "idle",
                                 reason="no_native_event", waiting_input=None) for slot_id in input_fence]
        return SimpleNamespace(slots=slots, valid_until=datetime.now(timezone.utc) + timedelta(seconds=60))

    monkeypatch.setattr(activity, "observe_team", native)
    summary, _ = service(monkeypatch)
    full = await summary.summary(db, team.id)
    assert [entry.slot_id for entry in full.coverage_reason] == [other_id]

    result = await summary.needs_you(db, team.id, provider="codex-cli")
    assert not result.coverage_complete and not result.next_actor_coverage_complete
    assert [(entry.code, entry.slot_id, entry.activity_reason) for entry in result.coverage_reason] == [
        ("native_unknown", None, "observation_unavailable")]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("binding_source", "expected"), [(None, "team"), ("team", "team"), ("factory", "factory")])
async def test_supervisor_summary_is_additive_sanitized_and_clock_derived(db, monkeypatch, binding_source, expected):
    import hashlib
    import json
    from app.models.database import MailExternalActor
    team, _, _ = await seed(db, ())
    actor = MailExternalActor(actor_key="summary-supervisor", display_name="Supervisor", kind="external_tool",
        token_hash=hashlib.sha256(b"private-actor-token").hexdigest(), description="private-actor-description")
    db.add(actor); await db.flush()
    now = datetime.now(timezone.utc)
    team.supervisor_actor_id = actor.id
    team.supervisor_binding_source = binding_source
    team.supervisor_checked_at = (now - timedelta(minutes=10)).replace(tzinfo=None)
    team.supervisor_next_check_at = (now - timedelta(seconds=1)).replace(tzinfo=None)
    team.supervisor_note = "token=private-note Checked."
    await db.commit()
    actor_id, actor_hash = actor.id, actor.token_hash
    summary, _ = service(monkeypatch)
    result = await summary.summary(db, team.id)
    assert result.supervisor == "none"
    assert result.supervisor_source == expected
    observation = result.supervisor_observation
    assert observation.status == "late" and observation.attention == "Supervisor check-in overdue"
    assert observation.address.actor_id == actor_id and observation.grace_seconds == 1800
    serialized = json.dumps(result.model_dump(mode="json"))
    for private in (actor_hash, "private-actor-token", "private-actor-description", "private-note", "private-launch-prompt"):
        assert private not in serialized
    assert result.remaining_work.state == "known"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leased_team_summary_get_is_read_only_and_scheduler_records_observations(db, monkeypatch):
    from app.api.v1 import agent_teams
    from app.database import get_db
    from app.main import app
    from app.models.database import GithubTeamProgress, MailExternalActor
    from app.models.github_work_progress import GithubWorkProgressSnapshot
    from app.services.github_dispatch_scheduler import GithubDispatchScheduler
    from app.services.github_work_progress_service import github_work_progress_service

    team, scope, (item,) = await seed(db)
    team_id, item_id = team.id, item.id
    now = datetime.now(timezone.utc)
    actor = MailExternalActor(actor_key="sqlite-summary", display_name="Supervisor", kind="external_tool",
                              token_hash="fixture-only")
    db.add(actor)
    await db.flush()
    team.supervisor_actor_id = actor.id
    team.supervisor_observed_status = "healthy"
    team.supervisor_checked_at = (now - timedelta(minutes=10)).replace(tzinfo=None)
    team.supervisor_next_check_at = (now - timedelta(minutes=1)).replace(tzinfo=None)
    item.dispatch_head_ref = "deck/fixture"
    item.ack_received_at = now.replace(tzinfo=None)
    db.add(GithubWorkspace(scope_id=scope.id, path="/fixture/work", leased_item_id=item_id,
                           leased_at=now.replace(tzinfo=None), lease_token="fixture-lease"))
    await db.commit()

    def observe(slot_id, *_args, **_kwargs):
        return AgentActivityObservation(slot_id=slot_id, state="working", reason="native_turn_started",
                                        observed_at=now)

    wait_recorder = AsyncMock(return_value=False)
    monkeypatch.setattr(activity, "_observe", observe)
    monkeypatch.setattr(activity, "_record_input_waits", wait_recorder)
    progress_read = AsyncMock(return_value=(GithubPublicationObservation(state="unavailable"), None))
    monkeypatch.setattr(github_work_progress_service, "_observe_progress", progress_read)
    monkeypatch.setattr(github_operator_attention_service, "summary", Attention().summary)
    monkeypatch.setattr(agent_teams, "agent_team_summary_service", AgentTeamSummaryService(attention=Attention()))
    for module_name in ("agent_team_summary_service", "github_team_idle_service", "github_work_progress_service"):
        monkeypatch.setattr(f"app.services.{module_name}.hold_code", lambda: None)

    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    async def override():
        async with sessions() as request_db:
            yield request_db

    async def read_summary():
        with pytest.MonkeyPatch.context() as overrides:
            overrides.setitem(app.dependency_overrides, get_db, override)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
                response = await client.get(f"/api/v1/agent-teams/presets/{team_id}/summary")
        assert response.status_code == 200
        return response.json()

    writes = []

    def capture_writes(_connection, _cursor, statement, _parameters, _context, _many):
        operation = statement.lstrip().split(maxsplit=1)[0].upper()
        if operation in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(operation)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture_writes)
    try:
        result = await read_summary()
    finally:
        event.remove(engine, "before_cursor_execute", capture_writes)
    assert result["coverage_complete"] is True
    assert result["supervisor_observation"]["status"] == "late"
    assert writes == []
    wait_recorder.assert_not_awaited()
    progress_read.assert_awaited_once()
    assert await db.get(GithubTeamProgress, team_id) is None
    assert await db.get(GithubWorkProgressSnapshot, item_id) is None
    await db.rollback()

    await GithubDispatchScheduler()._record_team_observation(db, team_id)
    wait_recorder.assert_awaited_once()
    assert (await db.get(AgentTeamPreset, team_id, populate_existing=True)).supervisor_observed_status == "late"
    assert (await db.get(GithubTeamProgress, team_id)).fingerprint != "unknown"
    await github_work_progress_service.summary(db, item_id)
    assert await db.get(GithubWorkProgressSnapshot, item_id) is not None


@pytest.mark.asyncio
async def test_team_ci_signal_has_safe_context_and_clears_without_authority_changes(db, monkeypatch):
    team, scope, items = await seed(db, ("verifying", "verifying", "merged"))
    team_id, scope_id, item_id = team.id, scope.id, items[0].id
    started = datetime.utcnow() - timedelta(minutes=16)
    items[0].checks_unavailable_since = started
    items[0].checks_unavailable_reason = "synthetic-private-error"
    items[1].checks_unavailable_since = datetime.utcnow()
    items[1].checks_unavailable_reason = "api_error"
    items[2].checks_unavailable_since = started
    await db.commit()
    summary, _ = service(monkeypatch)
    result = await summary.summary(db, team_id)
    assert result.attention == []
    assert len(result.required_ci_unreadable) == 1
    signal = result.required_ci_unreadable[0]
    assert (signal.work_item_id, signal.scope_id, signal.issue_number) == (item_id, scope_id, 1)
    assert signal.since == started.replace(tzinfo=timezone.utc)
    assert signal.reason == "unknown"
    public = result.model_dump_json()
    for private in ("synthetic-private-error", "private-nonce", "private-launch", "/private", "lease_token"):
        assert private not in public
    item = await db.get(GithubWorkItem, item_id)
    assert item.dispatch_status == "verifying" and item.retry_count == item.diagnostic_retry_count == 0
    item.checks_unavailable_since = item.checks_unavailable_reason = None
    await db.commit()
    assert (await summary.summary(db, team_id)).required_ci_unreadable == []
    assert (await db.get(TeamGithubScope, scope_id)).enabled


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_work_item_gate_keeps_only_its_own_unreadable_ci(db, monkeypatch):
    team, _, (candidate, unrelated) = await seed(db, ("verifying", "verifying"))
    unrelated.checks_unavailable_since = datetime.utcnow() - timedelta(minutes=20)
    unrelated.checks_unavailable_reason = "api_error"
    await db.commit()
    team_id, candidate_id, unrelated_id = team.id, candidate.id, unrelated.id

    summary, _ = service(monkeypatch)
    whole = await summary.summary(db, team_id)
    scoped = await summary.for_work_item(db, team_id, candidate_id)
    blocked = await summary.for_work_item(db, team_id, unrelated_id)
    assert not scoped.required_ci_unreadable
    assert [row.work_item_id for row in blocked.required_ci_unreadable] == [unrelated_id]
    assert blocked.required_ci_unreadable == whole.required_ci_unreadable
    assert scoped.coverage_complete == whole.coverage_complete


@pytest.mark.asyncio
async def test_active_team_sums_all_unfinished_items_and_preserves_actors(db, monkeypatch):
    team, _, items = await seed(db, ("dispatched", "verifying", "merged", "completed"))
    summary, reads = service(monkeypatch, {
        items[0].id: progress(items[0].id, confidence="low"),
        items[1].id: progress(items[1].id, low=30, high=60, actor="controller", confidence="high")})
    item_ids = [items[0].id, items[1].id]
    result = await summary.summary(db, team.id)
    assert result.remaining_work.effort_low_minutes == 40
    assert result.remaining_work.effort_high_minutes == 80
    assert result.remaining_work.unfinished_items == 2
    assert result.remaining_work.confidence == "low"
    assert set(result.next_actors) == {"owner", "controller"}
    assert reads.calls == item_ids
    public = result.model_dump_json()
    for private in ("private-nonce", "private-launch", "/private", "launch_options", "remaining_work_context", "lease_token"):
        assert private not in public


@pytest.mark.asyncio
async def test_one_unknown_item_keeps_the_whole_estimate_unknown(tmp_path_factory):
    cases = (
        'historical',
        'unavailable',
        'unknown',
        'expired',
        'missing',
    )
    for failure in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                team, _, items = await seed(db, ("dispatched", "dispatched"))
                value = None if failure == "missing" else progress(items[1].id,
                    state=failure if failure in {"historical", "unavailable"} else "current",
                    low=None if failure == "unknown" else 10, high=None if failure == "unknown" else 20,
                    expired=failure == "expired")
                summary, _ = service(monkeypatch, {items[1].id: value})
                result = await summary.summary(db, team.id)
                assert result.remaining_work.state == "unknown"
                assert result.remaining_work.effort_low_minutes is None
                assert result.remaining_work.effort_high_minutes is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_existing_hold_is_collected_without_changing_policy(tmp_path_factory):
    cases = (
        'hold',
        'recovery_only',
        'hold_unavailable',
    )
    for hold in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                team, scope, _ = await seed(db, ())
                team_id, scope_id = team.id, scope.id
                summary, _ = service(monkeypatch, hold=hold)
                result = await summary.summary(db, team.id)
                assert result.hold_code == hold
                assert result.next_actors == ["operator"]
                assert result.attention[0].code == hold
                assert (await db.get(TeamGithubScope, scope_id)).enabled
                assert (await db.get(AgentTeamPreset, team_id)).autonomy_enabled


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stopped_attempts_and_recorded_pauses_use_existing_signals(db, monkeypatch):
    team, _, items = await seed(db, ("escalated",))
    items[0].escalation_reason = "owner_observation_pause"
    pause = GithubOwnerObservationPause(work_item_id=items[0].id, wait_key="private-wait-key",
        authority_sha256="private-authority", status="paused", deadline=datetime.utcnow(),
        paused_at=datetime.utcnow(), resume_deadline=datetime.utcnow() + timedelta(minutes=15))
    db.add(pause)
    await db.commit()
    item_id, scope_id = items[0].id, items[0].scope_id
    class Existing(Attention):
        async def dispatch_snapshot(self, db, scopes):
            return {"complete": True, "actions": [{"kind": "inspect_checkpoint", "work_item_id": item_id,
                    "scope_id": scope_id, "issue_number": 1}]}
    summary, _ = service(monkeypatch, attention=Existing())
    result = await summary.summary(db, team.id)
    assert {a.code for a in result.attention} == {"recovery_decision", "observation_pause"}
    assert "private-wait-key" not in result.model_dump_json()
    await db.refresh(pause)
    assert pause.status == "paused"


@pytest.mark.asyncio
async def test_oversized_or_timed_out_observation_cannot_publish_a_partial_total(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("scenario")
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _summary_database(tmp_path) as db:
            observation_clock = _prepare_observation_clock(monkeypatch)
            await _check_shared_time_limit_and_item_limit_keep_unknown_coverage(db, monkeypatch, observation_clock)

    tmp_path = tmp_path_factory.mktemp("scenario")
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _summary_database(tmp_path) as db:
            observation_clock = _prepare_observation_clock(monkeypatch)
            await _check_observation_budget_is_shared_across_items(db, monkeypatch, observation_clock)

    tmp_path = tmp_path_factory.mktemp("scenario")
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _summary_database(tmp_path) as db:
            await _check_more_than_64_items_cannot_produce_a_partial_total(db, monkeypatch)


async def _check_shared_time_limit_and_item_limit_keep_unknown_coverage(db, monkeypatch, observation_clock):
    team, _, items = await seed(db, ("dispatched", "dispatched"))
    started, cancelled = [], []

    async def blocked(db, item_id):
        started.append(item_id)
        try:
            await observation_clock.spend(2)
        except asyncio.CancelledError:
            cancelled.append(item_id)
            raise

    summary, reads = service(monkeypatch, {items[0].id: blocked}, observation_seconds=1)
    item_id, team_id = items[0].id, team.id
    result = await summary.summary(db, team.id)
    assert result.remaining_work.state == "unknown"
    assert not result.next_actor_coverage_complete
    assert reads.calls == [item_id]
    assert started == [item_id]
    assert cancelled == [item_id]
    assert [(entry.code, entry.source, entry.work_item_id) for entry in result.coverage_reason] == [
        ("observation_timeout", "progress", item_id)]
    summary, reads = service(monkeypatch, item_limit=1)
    result = await summary.summary(db, team_id)
    assert result.remaining_work.unfinished_items == 2
    assert result.remaining_work.state == "unknown"
    assert not result.coverage_complete and len(reads.calls) <= 1
    assert "work_item_limit" in {entry.code for entry in result.coverage_reason}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_changed_context_invalidates_the_complete_total(db, monkeypatch):
    team, _, items = await seed(db)
    async def change(db, item_id):
        item = await db.get(GithubWorkItem, item_id)
        item.active_scope_revision += 1
        await db.commit()
        return progress(item_id)
    summary, _ = service(monkeypatch, {items[0].id: change})
    result = await summary.summary(db, team.id)
    assert result.remaining_work.state == "unknown"
    assert not result.next_actor_coverage_complete
    assert "source_changed" in {entry.code for entry in result.coverage_reason}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_human_actions_preserve_pending_details_and_drop_private_fields(db, monkeypatch):
    team, _, _ = await seed(db, ())
    class Existing(Attention):
        async def summary(self, db, preset_id):
            return {"coverage_complete": False, "actions": [{"scope_id": 1, "issue_number": 1,
                "kind": "scope_clarification", "state": "context_pending", "source": "leader",
                "assessment_current": True, "dispatch_epoch": "private-epoch",
                "context_template": "private-prompt"}],
                "observation_expires_at": datetime.now(timezone.utc) + timedelta(seconds=60)}
    summary, _ = service(monkeypatch, attention=Existing())
    result = await summary.summary(db, team.id)
    assert result.human_actions[0].state == "context_pending"
    # #1107: incomplete human-action coverage is reported as coverage, not as unknown remaining work. This team has no
    # unfinished items, so its remaining work is known and zero.
    assert result.coverage_complete is False
    assert "human_actions_incomplete" in {entry.code for entry in result.coverage_reason}
    assert (result.remaining_work.state, result.remaining_work.unfinished_items) == ("known", 0)
    assert result.next_actors == ["operator"]
    assert "private-" not in result.model_dump_json()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('escalated', 'leader_ack_timeout', 'inspect_attempt', 'leader_ack_timeout'),
        ('failed', 'retry_count_exhausted', 'inspect_attempt', 'retry_count_exhausted'),
        ('escalated', 'owner_observation_pause', 'inspect_attempt', 'owner_observation_pause'),
    ), id="public-reason"),
    pytest.param((
        ('escalated', 'private-arbitrary-reason', 'inspect_attempt', None),
    ), id="private-reason"),
    pytest.param((
        ('escalated', 'leader_ack_timeout', 'inspect_checkpoint', None),
        ('dispatched', 'leader_ack_timeout', 'inspect_attempt', None),
    ), id="scope-of-action"),
])
async def test_human_action_exposes_only_a_known_attempt_reason(tmp_path_factory, cases):
    for status, reason, kind, expected in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_human_action_exposes_only_a_known_attempt_reason(db, monkeypatch, status, reason, kind, expected)


async def _check_human_action_exposes_only_a_known_attempt_reason(db, monkeypatch, status, reason, kind, expected):
    team, scope, (item,) = await seed(db, (status,))
    item.escalation_reason = reason
    await db.commit()
    action = {"scope_id": scope.id, "issue_number": item.issue_number, "work_item_id": item.id,
              "kind": kind, "state": "context_pending", "source": "dispatch", "assessment_current": True,
              "gate_reason": "private-action-gate"}
    bind_attempt(action, item)

    class PendingAction(InspectionAttention):
        async def summary(self, db, preset_id):
            result = await super().summary(db, preset_id)
            result["actions"] = [action, {**action, "issue_number": item.issue_number + 1}]
            return result

    summary, _ = service(monkeypatch, attention=PendingAction())
    result = await summary.summary(db, team.id)
    assert result.human_actions[0].model_dump()["escalation_reason"] == expected
    assert result.human_actions[1].model_dump()["escalation_reason"] is None
    assert all(entry.state == "context_pending" for entry in result.human_actions)
    assert "private-" not in result.model_dump_json()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inspection_reason_is_omitted_if_the_attempt_is_replaced(db, monkeypatch):
    team, scope, (item,) = await seed(db, ("escalated",))
    item.escalation_reason = "owner_offline"
    item.pr_number = 42
    await db.commit()
    item_id = item.id

    class ReplacedAttempt(InspectionAttention):
        async def summary(self, db, preset_id):
            replacement = await db.get(GithubWorkItem, item_id)
            replacement.dispatch_nonce = "private-replacement"
            replacement.dispatched_at = datetime.utcnow()
            replacement.escalation_reason = "leader_ack_timeout"
            await db.commit()
            observed = await self.dispatch_snapshot(db, [scope])
            return {**await super().summary(db, preset_id), "actions": observed["actions"]}

    summary, _ = service(monkeypatch, attention=ReplacedAttempt())
    result = await summary.summary(db, team.id)
    (action,) = result.human_actions
    assert action.kind == "inspect_attempt"
    assert action.work_item_id == item_id
    assert action.escalation_reason is None
    assert not result.coverage_complete


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inspection_reason_survives_the_unfinished_item_limit(db, monkeypatch):
    team, scope, items = await seed(db, ("pending",) * 64 + ("escalated",))
    item = items[-1]
    item.escalation_reason = "leader_ack_timeout"
    item.pr_number = 42
    await db.commit()
    item_id = item.id

    class CurrentInspection(InspectionAttention):
        async def summary(self, db, preset_id):
            observed = await self.dispatch_snapshot(db, [scope])
            return {**await super().summary(db, preset_id), "actions": observed["actions"]}

    summary, _ = service(monkeypatch, attention=CurrentInspection())
    result = await summary.summary(db, team.id)
    (action,) = result.human_actions
    assert action.work_item_id == item_id
    assert action.escalation_reason == "leader_ack_timeout"
    assert not result.coverage_complete


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inspection_scope_does_not_narrow_a_provider_only_campaign(db, monkeypatch):
    team, scope, (stopped, active) = await seed(db, ("escalated", "dispatched"))
    other_scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="other",
                                  repo_path="/private/other", enabled=True)
    db.add(other_scope)
    await db.flush()
    active.scope_id = other_scope.id
    stopped.escalation_reason = "leader_ack_timeout"
    stopped.pr_number = 42
    await db.commit()
    scope_id = scope.id

    class CurrentInspection(InspectionAttention):
        async def summary(self, db, preset_id):
            observed = await self.dispatch_snapshot(db, [scope, other_scope])
            return {**await super().summary(db, preset_id), "actions": observed["actions"]}

    summary, _ = service(monkeypatch, attention=CurrentInspection())
    result = await summary.needs_you(db, team.id, provider="codex-cli")
    (action,) = result.human_actions
    assert action.scope_id == scope_id
    assert action.escalation_reason == "leader_ack_timeout"
    assert result.campaign.under_way_count == 1
    assert result.campaign.attention_count == 1


@pytest.mark.asyncio
async def test_unknown_team_returns_none(db, monkeypatch):
    summary, _ = service(monkeypatch)
    assert await summary.summary(db, 999999) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_real_progress_preserves_paused_and_missing_workspace_actors(tmp_path_factory):
    cases = (
        True,
        False,
    )
    for enabled in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_real_progress_preserves_paused_and_missing_workspace_actors(db, monkeypatch, enabled)


async def _check_real_progress_preserves_paused_and_missing_workspace_actors(db, monkeypatch, enabled):
    from app.services.github_work_progress_service import GithubWorkProgressService
    team, scope, items = await seed(db, enabled=enabled)
    ids = team.id, scope.id, items[0].id
    monkeypatch.setattr("app.services.github_work_progress_service.hold_code", lambda: None)
    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: None)
    result = await AgentTeamSummaryService(progress=GithubWorkProgressService(), attention=Attention()).summary(db, team.id)
    assert result.next_actors == ["leader" if enabled else "operator"]
    assert result.remaining_work.state == "unknown"
    assert (await db.get(GithubWorkItem, ids[2])).dispatch_status == "dispatched"
    assert (await db.get(AgentTeamPreset, ids[0])).autonomy_enabled is enabled
    assert (await db.get(TeamGithubScope, ids[1])).enabled is enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('escalated', 'auto', 'owner_idle_timeout', {'attempt_stopped', 'owner_stalled'}),
        ('failed', 'auto', None, {'attempt_stopped'}),
    ), id="stopped"),
    pytest.param((
        ('ready_for_review', 'auto', None, set()),
        ('ready_for_review', 'human', None, {'human_review'}),
        ('awaiting_human_review', 'auto', None, {'human_review'}),
    ), id="review-policy"),
])
async def test_real_existing_attention_rules_are_collected(tmp_path_factory, cases):
    for status, merge, reason, expected in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await _check_real_existing_attention_rules_are_collected(db, monkeypatch, status, merge, reason, expected)


async def _check_real_existing_attention_rules_are_collected(db, monkeypatch, status, merge, reason, expected):
    from app.services.github_operator_attention_service import GithubOperatorAttentionService
    team, scope, items = await seed(db, (status,))
    scope.merge_policy = merge
    items[0].escalation_reason = reason
    items[0].pr_number = 12
    await db.commit()
    class Existing(Attention):
        async def dispatch_snapshot(self, db, scopes):
            return await GithubOperatorAttentionService().dispatch_snapshot(db, scopes)
    summary, _ = service(monkeypatch, attention=Existing())
    result = await summary.summary(db, team.id)
    assert {signal.code for signal in result.attention} == expected


@pytest.mark.asyncio
async def test_an_approved_plan_without_an_acknowledgement_names_its_builder_as_stalled(db, monkeypatch):
    team, scope, items = await seed(db)
    member = MailTeamMember(identity_key="builder", repo_id="private", repo_path="/private/repo", repo_name="repo",
                            display_name="Builder B4", participant_kind="team_slot", team_preset_id=team.id,
                            team_slot_id=items[0].owner_slot_id)
    db.add(member)
    await db.flush()
    items[0].approval_round_count = 1
    db.add(GithubApprovalRequest(
        work_item_id=items[0].id, request_kind="initial_plan", dispatch_nonce=items[0].dispatch_nonce,
        approval_round=1, owner_member_id=member.id, leader_member_id=member.id, request_fingerprint="f",
        status="approved", decided_at=datetime.utcnow() - timedelta(hours=1)))
    await db.commit()
    summary, _ = service(monkeypatch)

    result = await summary.summary(db, team.id)
    assert [(s.code, s.reason, s.recipient, s.work_item_id, s.issue_number) for s in result.attention] == [
        ("owner_stalled", "plan_unacknowledged", "Builder B4", items[0].id, 1)]

    await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == items[0].id)
                     .values(ack_received_at=datetime.utcnow()))
    await db.commit()
    later, _ = service(monkeypatch)
    assert (await later.summary(db, team.id)).attention == []


@pytest.mark.asyncio
async def test_repository_milestone_conflict_appears_on_both_teams(db, monkeypatch):
    team, scope, _ = await seed(db, ())
    team.backlog_milestone = "V1"
    other = AgentTeamPreset(name="Other", backlog_milestone="V1")
    db.add(other)
    await db.flush()
    peer = TeamGithubScope(preset_id=other.id, repo_owner="EXAMPLE", repo_name=scope.repo_name,
                           repo_path=scope.repo_path)
    db.add(peer)
    await db.commit()
    summary, _ = service(monkeypatch)
    for preset_id, repo_scope_id in ((team.id, scope.id), (other.id, peer.id)):
        result = await summary.summary(db, preset_id)
        assert any(signal.code == "milestone_routing_conflict" and signal.scope_id == repo_scope_id
                   for signal in result.attention)


@pytest.mark.asyncio
async def test_deleted_team_during_read_returns_none(db, monkeypatch):
    from sqlalchemy import delete
    team, _, items = await seed(db)
    team_id = team.id
    async def change(db, item_id):
        await db.execute(delete(AgentTeamPreset).where(AgentTeamPreset.id == team_id))
        await db.commit()
        return progress(item_id)
    summary, _ = service(monkeypatch, {items[0].id: change})
    assert await summary.summary(db, team_id) is None


async def _check_observation_budget_is_shared_across_items(db, monkeypatch, observation_clock):
    team, _, items = await seed(db, ("dispatched", "dispatched"))
    item_ids = [item.id for item in items]

    async def delayed(db, item_id):
        await observation_clock.spend(3)
        return progress(item_id)

    summary, reads = service(monkeypatch, dict.fromkeys(item_ids, delayed), observation_seconds=4)
    result = await summary.summary(db, team.id)
    assert reads.calls == item_ids
    assert result.remaining_work.reported_items == 1
    assert result.remaining_work.state == "unknown"
    assert not result.next_actor_coverage_complete
    assert [(entry.code, entry.source, entry.work_item_id) for entry in result.coverage_reason] == [
        ("observation_timeout", "progress", item_ids[1])]


async def _check_more_than_64_items_cannot_produce_a_partial_total(db, monkeypatch):
    team, _, _ = await seed(db, ("dispatched",) * 65)
    summary, reads = service(monkeypatch)
    result = await summary.summary(db, team.id)
    assert result.remaining_work.unfinished_items == 65
    assert len(reads.calls) == 64
    assert result.remaining_work.state == "unknown"
    assert not result.coverage_complete


@pytest.mark.asyncio
async def test_report_age_is_rechecked_before_the_total(tmp_path_factory):
    cases = (
        timedelta(hours=2, seconds=1),
        timedelta(minutes=-6),
    )
    for age in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                team, _, items = await seed(db)
                value = progress(items[0].id)
                value.remaining_work.reported_at = datetime.now(timezone.utc) - age
                summary, _ = service(monkeypatch, {items[0].id: value})
                result = await summary.summary(db, team.id)
                assert result.remaining_work.state == "unknown"
                assert result.remaining_work.effort_low_minutes is None


@pytest.mark.asyncio
async def test_summary_expiry_cannot_outlive_a_current_report(db, monkeypatch):
    team, _, items = await seed(db)
    value = progress(items[0].id)
    value.remaining_work.reported_at = datetime.now(timezone.utc) - timedelta(hours=2) + timedelta(seconds=5)
    summary, _ = service(monkeypatch, {items[0].id: value})
    result = await summary.summary(db, team.id)
    assert result.remaining_work.state == "known"
    assert result.valid_until <= value.remaining_work.reported_at + timedelta(hours=2)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_team_summary_exports_fixed_current_input_wait_only(db, monkeypatch):
    from sqlalchemy import select
    from app.models.database import AgentPaneBinding, MailAgentSession, MailTeamMember
    from app.models.schemas import AgentActivityObservation, NativeInputWait
    from app.services import agent_activity_service as activity
    team, _, _ = await seed(db, ())
    slot = await db.scalar(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == team.id))
    member = MailTeamMember(identity_key="summary-wait", repo_id="fixture", repo_path="/synthetic/project",
        repo_name="fixture", display_name="Worker", team_preset_id=team.id, team_slot_id=slot.id)
    db.add(member); await db.flush()
    binding = AgentPaneBinding(pane_pid=41000, pane_proc_start="27", slot_id=slot.id, preset_id=team.id, tmux_target="%8")
    session = MailAgentSession(member_id=member.id, provider=slot.provider, source="mcp", session_key="summary-wait",
        team_slot_id=slot.id, team_preset_id=team.id, bound_pane_pid=41000, bound_pane_proc_start="27",
        cwd="/synthetic/project", capability_token_hash="synthetic-hash", mailbox_status="connected")
    db.add_all([binding, session]); await db.commit()

    def observe(slot_id, provider, session_id, bindings, duplicate, now, *, provenance=None):
        return AgentActivityObservation(slot_id=slot_id, state="idle", reason="native_input_wait",
            observed_at=now, waiting_input=NativeInputWait(reason="sign_in", observed_at=now))

    monkeypatch.setattr(activity, "_observe", observe)
    summary, _ = service(monkeypatch)
    slot_id = slot.id
    result = await summary.summary(db, team.id)
    assert [entry.model_dump() for entry in result.waiting_input] == [
        {"slot_id": slot_id, "reason": "sign_in", "label": "Waiting for input"}]
    assert "synthetic/project" not in result.model_dump_json()
    assert "private-launch" not in result.model_dump_json()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_capped_release_reminder_is_one_safe_current_attention(db, monkeypatch):
    import json
    from app.models.database import GithubWorkspace
    from app.services.factory_projection_service import overview
    from app.models.factory_schemas import FactoryFilters
    team, scope, items = await seed(db, ("merged",))
    started = datetime.utcnow() - timedelta(hours=11)
    workspace = GithubWorkspace(scope_id=scope.id, path="/private/workspace", leased_item_id=items[0].id,
        lease_token="private-lease-token", leased_at=started,
        lease_release_reminder_started_at=started, lease_release_reminded_at=started,
        lease_release_reminder_count=4)
    db.add(workspace); await db.commit()
    team_id, item_id, slot_id = team.id, items[0].id, items[0].owner_slot_id
    summary, _ = service(monkeypatch)
    for _ in range(2):
        result = await summary.summary(db, team_id)
        rows = result.reminder_attention
        assert len(rows) == 1
        row = rows[0]
        assert row.kind == "workspace_release"
        assert row.work_item_id == item_id and row.issue_number == 1
        assert row.owner_slot_id == slot_id and row.owner_name == "Owner"
        assert row.reminder_count == row.reminder_cap == 4
        assert row.elapsed_seconds >= 11 * 3600
        serialized = json.dumps(result.model_dump(mode="json"))
        assert "private-lease-token" not in serialized and "/private/workspace" not in serialized
        assert result.human_actions == []
    view = await overview(db, FactoryFilters(team_id=team_id))
    assert len(view.reminder_attention) == 1
    await db.refresh(workspace)
    workspace.leased_item_id = None; workspace.lease_token = None
    await db.commit()
    assert (await summary.summary(db, team_id)).reminder_attention == []
    assert (await overview(db, FactoryFilters(team_id=team_id))).reminder_attention == []


# --- #1107 (U7): remaining work depends only on the unfinished items ------------------------------------------------


class AgingAttention(Attention):
    """The human-action observation of a paused team: current after a coordination poll, stale 120 s later."""

    def __init__(self, stale_reads):
        self.stale_reads = list(stale_reads)

    async def summary(self, db, preset_id):
        stale = self.stale_reads.pop(0) if self.stale_reads else False
        now = datetime.now(timezone.utc)
        return {"coverage_complete": not stale, "actions": [],
                "observation_expires_at": now - timedelta(seconds=1) if stale else now + timedelta(seconds=60)}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_finished_paused_team_reads_the_same_remaining_work_on_every_read(db, monkeypatch):
    team, _, _ = await seed(db, ("merged", "completed"), enabled=False)
    pattern = [False, True, False, True, True, False]
    summary, _ = service(monkeypatch, attention=AgingAttention(pattern))
    reads = [await summary.summary(db, team.id) for _ in pattern]
    assert {(r.remaining_work.state, r.remaining_work.reason, r.remaining_work.unfinished_items,
             r.remaining_work.effort_low_minutes, r.remaining_work.effort_high_minutes) for r in reads} == {
        ("known", "complete", 0, 0, 0)}
    # The stale human-action observation is still reported where it belongs.
    assert [r.coverage_complete for r in reads] == [not stale for stale in pattern]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_active_teams_remaining_work_ignores_a_stale_human_action_observation(db, monkeypatch):
    team, _, items = await seed(db, ("dispatched", "merged"))
    summary, _ = service(monkeypatch, {items[0].id: progress(items[0].id, low=10, high=20, confidence="high")},
                         attention=AgingAttention([True]))
    result = await summary.summary(db, team.id)
    assert (result.remaining_work.state, result.remaining_work.effort_low_minutes,
            result.remaining_work.effort_high_minutes) == ("known", 10, 20)
    assert result.coverage_complete is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_missing_or_expired_item_report_keeps_remaining_work_unknown(tmp_path_factory):
    for check in (
        _check_an_expired_item_report_still_makes_remaining_work_unknown,
        _check_a_missing_item_report_still_makes_remaining_work_unknown,
    ):
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _summary_database(tmp_path) as db:
                await check(db, monkeypatch)


async def _check_an_expired_item_report_still_makes_remaining_work_unknown(db, monkeypatch):
    team, _, items = await seed(db, ("dispatched",))
    summary, _ = service(monkeypatch, {items[0].id: progress(items[0].id, expired=True)})
    result = await summary.summary(db, team.id)
    assert (result.remaining_work.state, result.remaining_work.reason) == ("unknown", "observation_incomplete")
    assert "window_expired" in {entry.code for entry in result.coverage_reason}


async def _check_a_missing_item_report_still_makes_remaining_work_unknown(db, monkeypatch):
    team, _, items = await seed(db, ("dispatched",))
    summary, _ = service(monkeypatch, {items[0].id: None})
    result = await summary.summary(db, team.id)
    assert (result.remaining_work.state, result.remaining_work.reason) == ("unknown", "observation_incomplete")
