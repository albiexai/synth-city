"""#1417 (#1245 part 2): attempt windows and the waiting-on-someone and active collectors.

Each dispatch attempt of an item becomes a window and typed intervals for the stage engine. Every interval comes from
a recorded source. The ledger never holds a nonce, so a nonce maps to an attempt only on persisted evidence: the item
row (current nonce and launch) or a revision-bound audit event. Anything without evidence, or with conflicting
evidence, is unattributed with its reason, never placed by time. Mail and input waits follow answer Q4.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.database import (
    GithubOwnerObservationPause,
    MailMessage,
    OperationsFinding,
    AgentTeamPreset,
    AgentTeamSlot,
    Base,
    FactoryAuditEvent,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubCheckRunHistory,
    GithubCommitStatusHistory,
    GithubHeadReview,
    GithubRequiredCheckWatch,
    GithubRevisionReview,
    GithubWorkItem,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services.campaign_snapshot_service import MeasureCoverageEntry, _time_went
from app.services.decision_wait_service import record_wait_ended, record_wait_started
from app.services.github_dispatch_service import observe_work_lifecycle
from app.services.retro_attempt_collector import CollectedAttempt, _factory_spans, _wait_facts, collect_team_attempts
from app.services.retro_stage_engine import AttemptWindow, WaitFacts, breakdown

T0 = datetime(2026, 11, 20, 9, 0)
LABEL = "from the first dispatch; time before it is not item time"
OWNER, OTHER = 61, 62
RUNS = count(1)


pytestmark = pytest.mark.asyncio


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


@asynccontextmanager
async def _fresh_db(tmp_path, tag="retro"):
    """A database of its own at ``tmp_path / f"{tag}.db"``, as the ``db`` fixture gives each test."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / f'{tag}.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db(tmp_path):
    async with _fresh_db(tmp_path) as session:
        yield session


async def _team(db, items=1):
    team = AgentTeamPreset(name="Retro", description="Ship.")
    db.add(team)
    await db.flush()
    scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="repo", repo_path="/r")
    slot = AgentTeamSlot(preset_id=team.id, display_name="B3", provider="claude-code", repo_path="/r",
                         repo_id="r", repo_name="repo")
    db.add_all([scope, slot])
    await db.flush()
    rows = [GithubWorkItem(scope_id=scope.id, issue_number=n, issue_title="Item", issue_url=f"u/{n}",
                           github_updated_at=T0, dispatch_status="dispatched", owner_slot_id=slot.id,
                           created_at=_at(-30)) for n in range(1, items + 1)]
    db.add_all(rows)
    await db.flush()
    return team, rows


def _key(item, launch):
    return audit.launch_attempt_key(item.id, launch)


async def _ev(db, kind, at, *, item=None, team=None, op=None, request_id=None, revision_id=None, after=None,
              snapshot=None, outcome=None, fact_source=None, timed=True):
    await audit.record_event(
        db, event_kind=kind, source="test", occurred_at=at, fact_time=at if timed else None, fact_source=fact_source,
        actor=audit.derive_actor(actor_kind="system"), item_id=item.id if item else None, team_preset_id=team,
        request_id=request_id, revision_id=revision_id, after_values=after, context_snapshot=snapshot,
        delivery_outcome=outcome, action_outcome="applied", operation_id=op, correlation_id=op)


async def _dispatch(db, item, launch, at, *, current_nonce=None):
    """The real lifecycle event at launch; the item row holds the current nonce and launch (evidence E1)."""
    item.launch_id, item.dispatch_nonce = launch, current_nonce
    await _ev(db, "work_lifecycle", at, item=item, after={"dispatch_status": "dispatched"},
              snapshot={"launch_attempt": _key(item, launch)})


async def _revision(db, item, nonce, owner=OWNER, number=0):
    row = GithubAttemptScopeRevision(
        work_item_id=item.id, dispatch_nonce=nonce, revision=number, owner_slot_id=item.owner_slot_id,
        owner_member_id=owner, phase="initial", execution_target="workspace", summary="s", allowed_paths=[],
        allowed_actions=[], allowed_commands=[], prohibited_actions=[], tool_fallbacks=[], baseline_head_sha="b",
        baseline_tree_sha="t", originating_escalation_reason="none", expected_workspace_id="w",
        expected_lease_token_hash="h", max_failed_heads=3, created_at=T0)
    db.add(row)
    await db.flush()
    return row


async def _bound(db, item, launch, revision, at, *, kind="delivery_evidence", merged=False, timed=True):
    """A revision-bound audit event (evidence E2): its revision row holds the nonce, its context the launch. An
    untimed merge is the automatic merge's fact: GitHub's merge response carries no merge time (#1565 audit §0)."""
    key = _key(item, launch)
    await _ev(db, kind, at, item=item, revision_id=revision.id, outcome="delivered" if merged else None,
              fact_source="github_pull_request_merged" if merged else "test", timed=timed,
              snapshot={"attempt": f"{key}:revision:{revision.id}", "launch_attempt": key})


async def _request(db, item, nonce, created, decided=None, *, status="pending", kind="initial_plan", owner=OWNER):
    row = GithubApprovalRequest(
        work_item_id=item.id, request_kind=kind, dispatch_nonce=nonce, approval_round=1, owner_member_id=owner,
        leader_member_id=60, request_fingerprint=f"fp-{nonce}-{created}", status=status, created_at=created,
        decided_at=decided)
    db.add(row)
    await db.flush()
    return row


async def _wait(db, family, suffix, start, end=None, *, item=None, team=None, request_id=None, after=None,
                snapshot=None):
    for kind, at in ((f"{family}_wait_started", start), (f"{family}_wait_ended", end)):
        if at is not None:
            await _ev(db, kind, at, item=item, team=team, op=f"{kind}:{suffix}", request_id=request_id,
                      after=after, snapshot=snapshot)


async def _head(db, item, nonce, sha, pushed, *, verdict=None, reviewed=None, pr=5):
    """A head of the attempt's PR: its first check run, and optionally its review verdict."""
    db.add(GithubCheckRunHistory(repository="example/repo", check_run_id=next(RUNS),
                                 head_sha=sha, scope_id=item.scope_id, pr_number=pr, required=True,
                                 job_created_at=pushed, observed_at=pushed))
    if verdict:
        db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce=nonce, pr_number=pr, head_sha=sha,
                                reviewer_member_id=57, verdict=verdict, summary="s", evidence_url="u",
                                created_at=reviewed))
    await db.flush()


async def _watch(db, item, nonce, sha, at, *, pr=5):
    row = GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce=nonce, scope_revision=0, pr_number=pr,
                                   head_sha=sha, owner_slot_id=item.owner_slot_id, policy_digest="p", observed_at=at,
                                   changed_at=at)
    db.add(row)
    await db.flush()
    return row


async def _revision_verdict(db, item, revision, watch, at, *, nonce="nonce-a", verdict="changes_required", status=None,
                            ended_at=None, cause=None):
    db.add(GithubRevisionReview(work_item_id=item.id, revision_id=revision.id, watch_id=watch.id, dispatch_nonce=nonce,
                                head_sha=watch.head_sha, reviewer_member_id=57, expected_lease_token_hash="h",
                                verdict=verdict, summary="s", evidence_url="u", created_at=at,
                                ended_at=ended_at, cause=cause,
                                **({"status": status} if status else {})))
    await db.flush()


async def _collect(db, team, as_of=120, start=-10):
    await db.commit()
    return await collect_team_attempts(db, team.id, campaign_start=_at(start), as_of=_at(as_of))


def _spans(attempt):
    return sorted((i.group, i.stage, i.actor, (i.start - T0) / timedelta(minutes=1), (i.end - T0) / timedelta(
        minutes=1)) for i in attempt.intervals)


def _lost(result):
    return sorted((u.source, u.reason) for u in result.unattributed)


# One attempt: the window and each collector
async def test_one_attempt_waits_for_dispatch_plans_waits_on_the_leader_and_builds(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    plan = await _request(db, item, "nonce-a", _at(10), _at(20), status="approved")
    await _wait(db, "decision", f"request:{plan.id}", _at(10), _at(20), item=item, request_id=plan.id,
                after={"awaited_role": "leader"})
    await _head(db, item, "nonce-a", "h1", _at(35), verdict="accepted", reviewed=_at(40))
    rev = await _revision(db, item, "nonce-a")
    await _bound(db, item, 1, rev, _at(50), merged=True)
    result = await _collect(db, team)
    (attempt,) = result.attempts
    # #1565: the first window starts at the dispatch, never before it
    assert (attempt.window.start, attempt.window.end, attempt.window.start_label) == (_at(0), _at(50), LABEL)
    assert _spans(attempt) == [
        ("active", "building", "owner", 20, 35), ("active", "planning", "owner", 0, 10),
        ("waiting", "decision", "leader", 10, 20)]
    stages = breakdown(attempt.window, attempt.intervals)
    assert stages.groups == {"waiting": 600, "process": 0, "active": 1500}
    assert sum(stages.groups.values()) + stages.unaccounted_seconds == stages.total_seconds == 3000
    assert result.unattributed == []


async def test_the_first_window_starts_at_the_first_dispatch_whenever_the_item_joined(db):
    team, (item,) = await _team(db)
    item.created_at = _at(-5)  # #1565: before, the window started at the item's creation
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    (attempt,) = (await _collect(db, team, as_of=30)).attempts
    assert (attempt.window.start, attempt.window.end) == (_at(0), _at(30))


async def test_time_before_the_first_dispatch_is_not_item_time_but_a_redispatch_wait_is(db):
    """#1565 audit C-2 (A), the Director's decision for 4.4.1: the first window starts at the first dispatch, so the
    backlog queue behind the dispatch limit is no "waiting for dispatch". A failed attempt's wait to its re-dispatch
    stays, with a truthful basis."""
    team, (item,) = await _team(db)
    item.created_at = _at(-300)  # admitted five hours before its first dispatch
    await _dispatch(db, item, 1, _at(0))
    await _ev(db, "work_lifecycle", _at(20), item=item, after={"dispatch_status": "failed"},
              snapshot={"launch_attempt": _key(item, 1)})
    await _dispatch(db, item, 2, _at(50), current_nonce="nonce-b")
    first, second = (await _collect(db, team, as_of=90, start=-400)).attempts
    assert (first.window.start, first.window.end, first.window.start_label) == (_at(0), _at(20), LABEL)
    assert all(i.stage != "dispatch" for i in first.intervals)
    assert (second.window.start, second.window.start_label) == (_at(20), None)
    assert _spans(second) == [("waiting", "dispatch", "dispatch", 20, 50)]


async def test_waits_are_split_by_who_had_to_answer(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    cont = await _request(db, item, "nonce-a", _at(1), kind="continuation")
    await _wait(db, "effort", "message:1", _at(5), _at(10), item=item, after={"awaited_role": "leader"})
    await _wait(db, "ceiling", "message:2", _at(10), _at(20), item=item, after={"awaited_role": "supervisor"},
                snapshot={"launch_attempt": _key(item, 1)})
    await _wait(db, "hold", f"request:{cont.id}:merge", _at(20), _at(25), item=item, request_id=cont.id,
                after={"awaited_role": "operator"})
    await _wait(db, "pause", "pause:3", _at(25), _at(30), item=item, after={"awaited_role": "operator"})
    (attempt,) = (await _collect(db, team, as_of=40)).attempts
    assert [s for s in _spans(attempt) if s[1] != "dispatch"] == [
        ("waiting", "ceiling", "supervisor", 10, 20), ("waiting", "effort", "leader", 5, 10),
        ("waiting", "hold", "operator", 20, 25), ("waiting", "pause", "operator", 25, 30)]


async def test_an_unended_wait_runs_to_the_cutoff(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    plan = await _request(db, item, "nonce-a", _at(10))
    await _wait(db, "decision", f"request:{plan.id}", _at(10), item=item, request_id=plan.id,
                after={"awaited_role": "leader"})
    (attempt,) = (await _collect(db, team, as_of=30)).attempts
    assert ("waiting", "decision", "leader", 10, 30) in _spans(attempt)


@pytest.mark.parametrize("end", [20, None])
async def test_provider_block_is_a_process_interval_for_its_launch(db, end):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, "provider", "episode", _at(10), _at(end) if end else None, item=item,
                after={"provider": "codex-cli"}, snapshot={"launch_attempt": _key(item, 1)})
    (attempt,) = (await _collect(db, team, as_of=30)).attempts
    assert ("process", "provider_blocked", "codex-cli", 10, end or 30) in _spans(attempt)


async def test_a_review_verdict_to_the_next_head_is_building(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _request(db, item, "nonce-a", _at(5), _at(10), status="approved")
    await _head(db, item, "nonce-a", "h1", _at(20), verdict="changes_required", reviewed=_at(30))
    await _head(db, item, "nonce-a", "h2", _at(45), verdict="accepted", reviewed=_at(50))
    await _head(db, item, "nonce-a", "h2", _at(35), pr=6)  # the same head on another PR is not this attempt's
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert [s for s in _spans(attempt) if s[1] == "building"] == [
        ("active", "building", "owner", 10, 20), ("active", "building", "owner", 30, 45)]


async def test_an_attempt_counts_its_changes_required_verdicts_in_its_window(db):
    """#1565 audit A2: rework inside one attempt is a changes-required verdict and a new head; exact-head and revision
    verdicts both count, an accepted one or one outside the window doesn't."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _head(db, item, "nonce-a", "h1", _at(5), verdict="changes_required", reviewed=_at(10))
    await _head(db, item, "nonce-a", "h2", _at(15), verdict="changes_required", reviewed=_at(200))  # after as_of
    await _head(db, item, "nonce-a", "h3", _at(20), verdict="accepted", reviewed=_at(25))
    revision = await _revision(db, item, "nonce-a")
    watch = await _watch(db, item, "nonce-a", "h4", _at(30))
    await _revision_verdict(db, item, revision, watch, _at(35))
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert attempt.changes_required == 2


async def test_a_withdrawn_verdict_is_no_rework_and_two_verdicts_on_one_head_are_one(db):
    """V2 review (PR #1566): rework counts distinct PR heads asked to change; a withdrawn verdict doesn't count."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    revision = await _revision(db, item, "nonce-a")
    watch = await _watch(db, item, "nonce-a", "h1", _at(5))
    await _head(db, item, "nonce-a", "h1", _at(5), verdict="changes_required", reviewed=_at(10))
    await _revision_verdict(db, item, revision, watch, _at(11), cause="Missing test")
    other = await _watch(db, item, "nonce-a", "h2", _at(20))
    await _revision_verdict(db, item, revision, other, _at(25), status="withdrawn")  # retracted: none
    later = await _watch(db, item, "nonce-a", "h3", _at(30))
    await _revision_verdict(db, item, revision, later, _at(35), status="withdrawn", ended_at=_at(80))
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert attempt.changes_required == 1
    assert [(review.pr_number, review.head_sha, review.cause) for review in attempt.reviews] == [
        (5, "h1", None), (5, "h1", "Missing test"), (5, "h3", None)]
    (after_withdrawal,) = (await _collect(db, team, as_of=90)).attempts
    assert [review.head_sha for review in after_withdrawal.reviews] == ["h1", "h1"]


# Several attempts: windows and evidence-only attribution
async def _redispatched(db, *, evidence=True):
    """Attempt 1 (nonce-a, launch 1) from 0 to 60, attempt 2 (nonce-b, current, launch 2) from 60."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0))
    if evidence:
        await _bound(db, item, 1, await _revision(db, item, "nonce-a"), _at(30))
    await _dispatch(db, item, 2, _at(60), current_nonce="nonce-b")
    await _request(db, item, "nonce-b", _at(70))
    return team, item


async def test_a_second_attempt_starts_where_the_first_ended(db):
    team, item = await _redispatched(db)
    await _request(db, item, "nonce-a", _at(10), status="superseded")
    first, second = (await _collect(db, team, as_of=90)).attempts
    assert (first.window.end, second.window.start, second.window.end, second.window.start_label) == (
        _at(60), _at(60), _at(90), None)
    assert ("active", "planning", "owner", 0, 10) in _spans(first)
    assert ("active", "planning", "owner", 60, 70) in _spans(second)


async def test_provider_interval_uses_its_launch_and_closes_at_the_attempt_boundary(db):
    team, item = await _redispatched(db)
    await _wait(db, "provider", "overlap", _at(50), _at(70), item=item,
                after={"provider": "codex-cli"}, snapshot={"launch_attempt": _key(item, 1)})
    await _wait(db, "provider", "after", _at(65), _at(80), item=item,
                after={"provider": "codex-cli"}, snapshot={"launch_attempt": _key(item, 1)})
    result = await _collect(db, team, as_of=90)
    first, second = result.attempts
    assert ("process", "provider_blocked", "codex-cli", 50, 60) in _spans(first)
    assert all(row.stage != "provider_blocked" for row in second.intervals)
    assert not result.unattributed


async def test_unrecorded_provider_launch_makes_retrospective_process_coverage_partial(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, "provider", "unrecorded", _at(10), _at(20), item=item,
                after={"provider": "codex-cli"}, snapshot={"launch_attempt": _key(item, 2)})
    result = await _collect(db, team, as_of=30)
    assert _lost(result) == [("provider", "attempt_not_recorded")]
    assert all(row.stage != "provider_blocked" for row in result.attempts[0].intervals)

    campaign = SimpleNamespace(preset_id=team.id, started_at=_at(-10), team_context_key=None)
    coverage = [MeasureCoverageEntry(measure=measure, started_at=_at(-20), covered=True)
                for measure in ("check_runs", "decision_waits")]
    section, *_ = await _time_went(db, campaign, [("example/repo", item.issue_number)], coverage, _at(30), [])
    assert section.group_coverage["process"] == "partial"
    assert "process: unattributed_evidence" in section.unknown_reasons


@pytest.mark.parametrize(("evidence", "expected"), [(True, []), (False, [("head_review", "attempt_unproven")] * 2)])
async def test_an_old_nonce_whose_plan_request_is_gone_maps_only_on_evidence(db, evidence, expected):
    """A missing first record: only a delayed verdict of attempt 1 survives."""
    team, item = await _redispatched(db, evidence=evidence)
    await _request(db, item, "nonce-a", _at(5), _at(8), status="approved")
    await db.execute(GithubApprovalRequest.__table__.delete().where(GithubApprovalRequest.dispatch_nonce == "nonce-a"))
    await _head(db, item, "nonce-a", "h1", _at(20), verdict="changes_required", reviewed=_at(40))
    await _head(db, item, "nonce-a", "h2", _at(50), verdict="accepted", reviewed=_at(55))
    result = await _collect(db, team, as_of=90)
    assert _lost(result) == expected
    first, second = result.attempts
    assert [s for s in _spans(first) if s[1] == "building"] == ([("active", "building", "owner", 40, 50)]
                                                                 if evidence else [])
    assert all(s[1] != "building" for s in _spans(second))


async def test_an_old_nonce_first_seen_after_the_redispatch_stays_out_of_the_new_attempt(db):
    """A late first record: attempt 1's only surviving rows are dated inside attempt 2."""
    team, item = await _redispatched(db)
    await _head(db, item, "nonce-a", "h1", _at(20), verdict="changes_required", reviewed=_at(65))
    await _head(db, item, "nonce-a", "h3", _at(80), verdict="accepted", reviewed=_at(85))
    result = await _collect(db, team, as_of=90)
    first, second = result.attempts
    assert all(s[1] != "building" for a in (first, second) for s in _spans(a))
    assert [(u.source, u.reason, u.start, u.end) for u in result.unattributed] == [
        ("building", "after_attempt_end", _at(65), _at(80))]
    assert result.review_gaps == {item.id: {"outside_attempts"}}


async def test_a_late_record_without_evidence_is_unproven_not_the_new_attempt(db):
    team, item = await _redispatched(db, evidence=False)
    plan = await _request(db, item, "nonce-a", _at(65), status="superseded")
    await _wait(db, "decision", f"request:{plan.id}", _at(65), _at(75), item=item, request_id=plan.id,
                after={"awaited_role": "leader"})
    result = await _collect(db, team, as_of=90)
    first, second = result.attempts
    assert all(s[1] not in ("decision", "planning") for s in _spans(first))
    assert [s for s in _spans(second) if s[1] in ("decision", "planning")] == [("active", "planning", "owner", 60, 70)]
    assert _lost(result) == [("approval_request", "attempt_unproven"), ("decision", "attempt_unproven")]


async def test_a_delayed_decision_with_the_old_nonce_stays_in_its_attempt_and_is_clipped(db):
    team, item = await _redispatched(db)
    plan = await _request(db, item, "nonce-a", _at(40), _at(75), status="rejected")
    await _wait(db, "decision", f"request:{plan.id}", _at(40), _at(75), item=item, request_id=plan.id,
                after={"awaited_role": "leader"})
    await _wait(db, "ceiling", "message:2", _at(62), _at(70), item=item, after={"awaited_role": "supervisor"},
                snapshot={"launch_attempt": _key(item, 1)})
    current = (await db.scalars(select(GithubApprovalRequest).where(GithubApprovalRequest.dispatch_nonce == "nonce-b"))).one()
    await _wait(db, "hold", f"request:{current.id}:merge", _at(55), _at(65), item=item, request_id=current.id,
                after={"awaited_role": "operator"})
    result = await _collect(db, team, as_of=90)
    first, second = result.attempts
    assert [s for s in _spans(first) if s[0] == "waiting" and s[1] != "dispatch"] == [
        ("waiting", "decision", "leader", 40, 60)]
    assert [s for s in _spans(second) if s[0] == "waiting"] == [("waiting", "hold", "operator", 60, 65)]
    assert sorted((u.source, u.reason, u.start, u.end) for u in result.unattributed) == [
        ("ceiling", "after_attempt_end", _at(62), _at(70)), ("decision", "after_attempt_end", _at(60), _at(75)),
        ("hold", "before_attempt_start", _at(55), _at(60))]


async def test_a_nonce_with_conflicting_launch_evidence_is_unattributed(db):
    """One revision row claimed for two launches: both claims on launch 2 are ambiguous, so neither maps."""
    team, item = await _redispatched(db)
    revision = (await db.scalars(select(GithubAttemptScopeRevision))).one()
    await _bound(db, item, 2, revision, _at(65))
    await _request(db, item, "nonce-a", _at(10), status="superseded")
    result = await _collect(db, team, as_of=90)
    assert _lost(result) == [("approval_request", "attempt_conflict")] * 2
    assert all(s[1] != "planning" for a in result.attempts for s in _spans(a))


async def test_a_nonce_bound_to_two_launches_maps_to_neither(db):
    """No other nonce claims either launch: the nonce's own two claims are the conflict."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0))
    revision = await _revision(db, item, "nonce-a")
    await _bound(db, item, 1, revision, _at(30))
    await _dispatch(db, item, 2, _at(60))
    await _bound(db, item, 2, revision, _at(65))
    await _request(db, item, "nonce-a", _at(10))
    result = await _collect(db, team, as_of=90)
    assert _lost(result) == [("approval_request", "attempt_conflict")]
    assert all(s[1] != "planning" for a in result.attempts for s in _spans(a))


async def test_an_effort_wait_past_its_attempts_end_is_split(db):
    team, item = await _redispatched(db)
    await _wait(db, "effort", "message:1", _at(50), _at(70), item=item, after={"awaited_role": "leader"})
    result = await _collect(db, team, as_of=90)
    first, second = result.attempts
    assert ("waiting", "effort", "leader", 50, 60) in _spans(first)
    assert all(s[1] != "effort" for s in _spans(second))
    assert [(u.source, u.reason, u.start, u.end) for u in result.unattributed] == [
        ("effort", "after_attempt_end", _at(60), _at(70))]


async def test_a_wait_outside_every_attempt_is_unattributed(db):
    team, (item,) = await _team(db)
    item.created_at = _at(-5)  # the item joined after the campaign started: its first window starts then
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, "pause", "pause:1", _at(-9), _at(-7), item=item, after={"awaited_role": "operator"})
    assert _lost(await _collect(db, team, as_of=30)) == [("pause", "outside_attempts")]


async def test_a_revision_event_whose_attempt_key_names_another_revision_is_no_evidence(db):
    team, item = await _redispatched(db, evidence=False)
    revision = await _revision(db, item, "nonce-a")
    key = _key(item, 1)
    await _ev(db, "delivery_evidence", _at(30), item=item, revision_id=revision.id,
              snapshot={"attempt": f"{key}:revision:{revision.id + 1}", "launch_attempt": key})
    await _request(db, item, "nonce-a", _at(10), status="superseded")
    assert _lost(await _collect(db, team, as_of=90)) == [("approval_request", "attempt_unproven")]


async def test_a_failed_event_of_the_launch_ends_its_attempt(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _ev(db, "work_lifecycle", _at(20), item=item, after={"dispatch_status": "failed"},
              snapshot={"launch_attempt": _key(item, 1)})
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert attempt.window.end == _at(20)


async def test_an_automatic_merge_without_a_merge_time_ends_its_attempt_at_its_record(db):
    """#1565 audit §0 fix 1: the automatic merge's fact has no merge time and is recorded in the merge transaction, so
    its record time ends the attempt. Before, only a timed merge did, and every merged item ran to the cutoff."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    rev = await _revision(db, item, "nonce-a")
    await _bound(db, item, 1, rev, _at(60), merged=True, timed=False)
    (attempt,) = (await _collect(db, team, as_of=600)).attempts
    assert attempt.window.end == _at(60)
    result = breakdown(attempt.window, attempt.intervals)
    assert result.unaccounted_seconds == 60 * 60  # dispatch to merge, never merge to cutoff


# V1 review 431: the campaign period, revision verdicts and head pairs
async def test_the_period_runs_from_the_campaign_start_and_drops_what_lies_wholly_before_it(db):
    """An attempt that ended before the campaign is not shown; its nonce's later wait is not the next attempt's."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(-40))
    await _bound(db, item, 1, await _revision(db, item, "nonce-a"), _at(-35))
    old = await _request(db, item, "nonce-a", _at(-30), _at(20), status="rejected")
    await _wait(db, "decision", f"request:{old.id}", _at(-30), _at(20), item=item, request_id=old.id,
                after={"awaited_role": "leader"})
    await _dispatch(db, item, 2, _at(0), current_nonce="nonce-b")
    await _request(db, item, "nonce-b", _at(5))
    result = await _collect(db, team, as_of=60, start=10)
    (attempt,) = result.attempts
    assert (attempt.window.start, attempt.window.end, attempt.window.start_label) == (
        _at(10), _at(60), "from the campaign start; the attempt began before it")
    assert _spans(attempt) == []  # dispatch at 0 and planning to 5 both precede the campaign
    assert [(u.source, u.reason, u.start, u.end) for u in result.unattributed] == [
        ("decision", "after_attempt_end", _at(10), _at(20))]


async def test_unattributed_spans_are_clipped_to_the_cutoff_and_later_ones_left_out(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    for message, start, end in ((9, 25, 40), (10, 40, 45), (11, -30, -20)):
        await _wait(db, "mail", f"message:{message}", _at(start), _at(end), team=team.id,
                    after={"owner_member_id": OTHER, "awaited_member_id": 60})
    result = await _collect(db, team, as_of=30)
    assert [(u.source, u.reason, u.start, u.end) for u in result.unattributed] == [
        ("mail", "no_open_attempt", _at(25), _at(30))]


async def test_a_proven_revision_alone_names_the_attempts_owner(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _bound(db, item, 1, await _revision(db, item, "nonce-a"), _at(2))
    await _wait(db, "mail", "message:9", _at(10), _at(15), team=team.id,
                after={"owner_member_id": OWNER, "awaited_member_id": 60})
    result = await _collect(db, team, as_of=30)
    assert ("waiting", "mail", "member:60", 10, 15) in _spans(result.attempts[0])
    assert result.unattributed == []


@pytest.mark.parametrize("proof", ["proven", "unproven", "conflicting"])
async def test_a_revision_verdict_to_the_next_head_is_building_only_with_proof(db, proof):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a" if proof != "unproven" else "nonce-z")
    revision = await _revision(db, item, "nonce-a" if proof != "conflicting" else "nonce-x")
    rejected = await _watch(db, item, "nonce-a", "h1", _at(5))
    await _head(db, item, "nonce-a", "h1", _at(5))
    await _revision_verdict(db, item, revision, rejected, _at(10))
    await _watch(db, item, "nonce-a", "h2", _at(25))
    await _head(db, item, "nonce-a", "h2", _at(25))
    result = await _collect(db, team, as_of=60)
    building = [s for s in _spans(result.attempts[0]) if s[1] == "building"]
    if proof == "proven":
        assert (building, result.unattributed) == ([("active", "building", "owner", 10, 25)], [])
        assert result.review_gaps == {}
    else:
        assert building == []
        reason = "attempt_unproven" if proof == "unproven" else "attempt_conflict"
        assert ("revision_review", reason) in _lost(result)
        assert result.review_gaps == {item.id: {reason}}


async def test_overlapping_head_and_revision_verdicts_count_their_building_once(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    revision = await _revision(db, item, "nonce-a")
    rejected = await _watch(db, item, "nonce-a", "h1", _at(5))
    await _head(db, item, "nonce-a", "h1", _at(5), verdict="changes_required", reviewed=_at(12))
    await _revision_verdict(db, item, revision, rejected, _at(10))
    await _watch(db, item, "nonce-a", "h2", _at(25))
    await _head(db, item, "nonce-a", "h2", _at(25))
    (attempt,) = (await _collect(db, team, as_of=30)).attempts
    assert breakdown(attempt.window, attempt.intervals).groups["active"] == 900  # 10 to 25, once


async def test_a_late_first_check_on_the_rejected_commit_is_not_its_successor(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _head(db, item, "nonce-a", "h1", _at(15), verdict="changes_required", reviewed=_at(10))
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert all(s[1] != "building" for s in _spans(attempt))


async def test_a_check_of_the_same_commit_on_another_pr_is_not_this_pairs_head(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _head(db, item, "nonce-a", "h1", _at(5), verdict="changes_required", reviewed=_at(10))
    await _head(db, item, "nonce-a", "h2", _at(35), verdict="accepted", reviewed=_at(40))
    await _watch(db, item, "nonce-a", "h9", _at(1), pr=6)  # the attempt also watched PR 6
    await _head(db, item, "nonce-a", "h2", _at(15), pr=6)  # the same commit, checked earlier on PR 6
    (attempt,) = (await _collect(db, team, as_of=60)).attempts
    assert [s for s in _spans(attempt) if s[1] == "building"] == [("active", "building", "owner", 10, 35)]


async def test_a_required_commit_status_places_one_gate_interval_on_the_watched_head(db):
    team, (item,) = await _team(db)
    scope = await db.get(TeamGithubScope, item.scope_id)
    scope.created_at = _at(-30)
    await _dispatch(db, item, 1, T0, current_nonce="nonce-a")
    await _watch(db, item, "nonce-a", "candidate", _at(3))

    def event(number, state, created, *, observed=20, updated=None, requirement="required",
              pr=5, sha="candidate", context="ci/external"):
        return GithubCommitStatusHistory(
            repository="example/repo", scope_id=item.scope_id, pr_number=pr, head_sha=sha,
            status_id=number, context=context, state=state, required_state=requirement,
            created_at=_at(created), updated_at=_at(updated) if updated is not None else None,
            observed_at=_at(observed),
        )

    db.add_all([
        event(1, "pending", 4, observed=5, requirement="unknown"),
        event(1, "pending", 4),
        event(2, "pending", 6),
        event(3, "success", 11, updated=12),
        event(4, "pending", 2, pr=6),
        event(5, "success", 13, pr=6),
        event(6, "pending", 1, sha="different"),
        event(7, "success", 9, sha="different"),
        event(8, "pending", 5, requirement="unknown", context="ci/unknown"),
        event(9, "success", 10, requirement="unknown", context="ci/unknown"),
        GithubCheckRunHistory(
            repository="example/repo", scope_id=item.scope_id, pr_number=5, head_sha="candidate",
            check_run_id=3, check_name="ci/external", app_id=404, app_slug="buildbot", required=True,
            job_created_at=_at(1), started_at=_at(7), completed_at=_at(9), observed_at=_at(20),
        ),
    ])
    (attempt,) = (await _collect(db, team, as_of=30)).attempts
    assert [span for span in _spans(attempt) if span[1] == "required_check"] == [
        ("process", "required_check", "example/repo[buildbot]:ci/external", 7, 9),
        ("process", "required_check", "example/repo[commit status]:ci/external", 4, 12),
    ]
    assert attempt.placed_required_runs == {
        ("example/repo", 3), ("example/repo", item.scope_id, 5, "candidate", 3),
    }


@pytest.mark.parametrize("family", ["effort", "pause", "ceiling"])
async def test_a_wait_begun_before_the_campaign_keeps_its_attempt_and_is_clipped(db, family):
    """V1 review 434: the attempt is chosen at the wait's own start, then the span is clipped to the campaign."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(-40), current_nonce="nonce-a")
    await _wait(db, family, "x:1", _at(-30), _at(-5), item=item, after={"awaited_role": "leader"},
                snapshot={"launch_attempt": _key(item, 1)})
    result = await _collect(db, team, as_of=30, start=-20)
    (attempt,) = result.attempts
    assert [s for s in _spans(attempt) if s[1] == family] == [("waiting", family, "leader", -20, -5)]
    assert result.unattributed == []


# Mail and input waits (Q4)
async def test_mail_and_input_waits_follow_the_owner_of_the_one_open_attempt(db):
    team, (mine, theirs) = await _team(db, items=2)
    await _dispatch(db, mine, 1, _at(0), current_nonce="nonce-a")
    await _request(db, mine, "nonce-a", _at(5))
    await _dispatch(db, theirs, 1, _at(0), current_nonce="nonce-b")
    await _request(db, theirs, "nonce-b", _at(5), owner=OTHER)
    await _revision(db, theirs, "nonce-b", owner=OWNER)  # two recorded owners: the attempt has no owner
    await _wait(db, "mail", "message:9", _at(10), _at(20), team=team.id,
                after={"owner_member_id": OWNER, "awaited_member_id": 60})
    await _wait(db, "input", "binding:4:x", _at(20), _at(25), team=team.id,
                after={"owner_member_id": OWNER, "awaited_actor_id": 6})
    await _wait(db, "mail", "message:8", _at(-5), _at(-2), team=team.id,
                after={"owner_member_id": OWNER, "awaited_member_id": 60})  # before the owner's dispatch
    result = await _collect(db, team, as_of=30)
    first, second = result.attempts
    assert _lost(result) == [("mail", "no_open_attempt")]
    assert [s for s in _spans(first) if s[1] in ("mail", "input")] == [
        ("waiting", "input", "actor:6", 20, 25), ("waiting", "mail", "member:60", 10, 20)]
    assert all(s[1] not in ("mail", "input") for s in _spans(second))


async def test_a_mail_wait_with_no_or_several_open_attempts_is_shown_once_unattributed(db):
    team, (one, two) = await _team(db, items=2)
    await _dispatch(db, one, 1, _at(0), current_nonce="nonce-a")
    await _request(db, one, "nonce-a", _at(5))
    await _dispatch(db, two, 1, _at(0), current_nonce="nonce-b")
    await _request(db, two, "nonce-b", _at(5))
    await _wait(db, "mail", "message:9", _at(10), _at(20), team=team.id,
                after={"owner_member_id": OWNER, "awaited_member_id": 60})
    await _wait(db, "mail", "message:10", _at(10), _at(20), team=team.id,
                after={"owner_member_id": OTHER, "awaited_member_id": 60})
    result = await _collect(db, team, as_of=30)
    assert _lost(result) == [("mail", "no_open_attempt"), ("mail", "several_open_attempts")]
    assert all(s[1] != "mail" for a in result.attempts for s in _spans(a))


async def test_a_mail_wait_ambiguous_when_sent_stays_ambiguous_after_one_attempt_ends_before_the_campaign(db):
    """V1 review 434: ambiguity is decided among the attempts open at the send, not the ones shown."""
    team, (one, two) = await _team(db, items=2)
    await _dispatch(db, one, 1, _at(-40), current_nonce="nonce-a")
    await _request(db, one, "nonce-a", _at(-38))
    await _bound(db, one, 1, await _revision(db, one, "nonce-a"), _at(-15), merged=True)
    await _dispatch(db, two, 1, _at(-40), current_nonce="nonce-b")
    await _request(db, two, "nonce-b", _at(-38))
    await _wait(db, "mail", "message:9", _at(-20), _at(5), team=team.id,
                after={"owner_member_id": OWNER, "awaited_member_id": 60})
    result = await _collect(db, team, as_of=30, start=-10)
    assert [a.item_id for a in result.attempts] == [two.id]
    assert [(u.source, u.reason, u.start, u.end) for u in result.unattributed] == [
        ("mail", "several_open_attempts", _at(-10), _at(5))]
    assert all(s[1] != "mail" for s in _spans(result.attempts[0]))


# The real producers, and reading only
async def test_the_real_lifecycle_and_decision_wait_events_are_read(db):
    team, (item,) = await _team(db)
    item.launch_id, item.dispatch_nonce = 1, "nonce-a"
    await observe_work_lifecycle(db, item=item, from_status=None, to_status="dispatched", source="test")
    started = datetime.now(UTC).replace(tzinfo=None)
    plan = await _request(db, item, "nonce-a", started + timedelta(minutes=1))
    await record_wait_started(db, plan, source="test")
    plan.decided_at = started + timedelta(minutes=4)
    await record_wait_ended(db, [plan.id], outcome="approved", source="test", ended_at=plan.decided_at)
    await db.commit()
    result = await collect_team_attempts(db, team.id, campaign_start=started - timedelta(minutes=5),
                                         as_of=started + timedelta(minutes=10))
    (attempt,) = result.attempts
    assert {(i.group, i.stage, i.actor) for i in attempt.intervals} == {
        ("active", "planning", "owner"), ("waiting", "decision", "leader")}  # no wait before the dispatch (#1565)


async def test_collecting_writes_nothing(db):
    team, item = await _redispatched(db)
    await _wait(db, "effort", "message:1", _at(50), _at(70), item=item, after={"awaited_role": "leader"})
    await db.commit()
    before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    await collect_team_attempts(db, team.id, campaign_start=_at(-10), as_of=_at(90))
    assert not (db.new or db.dirty or db.deleted)
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == before


@pytest.mark.parametrize("as_of", [-20, 0])
async def test_no_attempt_before_its_dispatch(db, as_of):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    assert len((await _collect(db, team, as_of=as_of)).attempts) == (0 if as_of < 0 else 1)


async def _plan_message(db, item, plan, metadata, binding):
    """The initial plan's request message, bound as the approval service writes it, or with an incomplete binding (a
    message the approval matcher rejects: here, from another sender)."""
    from app.services.github_approval_service import GithubApprovalService

    payload = {"work_item_id": item.id, "dispatch_nonce": plan.dispatch_nonce, "approval_round": plan.approval_round,
               "summary": "plan", **({"plan_metadata": metadata} if metadata is not None else {})}
    plan.request_fingerprint = GithubApprovalService.initial_request_fingerprint(summary="plan",
                                                                                 plan_metadata=metadata or {})
    root = MailMessage(kind="context_request", body_markdown="plan", payload=payload, request_status="answered",
                       sender_member_id=OTHER if binding == "incomplete" else OWNER, recipient_member_id=60,
                       delivery_key=f"github-approval:{plan.id + 1 if binding == 'other_key' else plan.id}:request")
    db.add(root)
    await db.flush()
    return root.id


# #1496: each decision wait carries its request kind, outcome and correction class
async def _correction(db, item, *, kind="continuation", base=("a.py",), allowed=("a.py", "b.py", "c.py"),
                      verdicts=(("changes_required", 30), ("accepted", 60)), revision=True, status="approved",
                      decided=50, path_set_approved=50, earlier=(), recorded_kind=None, initial_plan=None):
    for verdict, at in verdicts:  # a verdict after the request (at 60) doesn't decide what it corrected
        await _head(db, item, "nonce-a", f"h{at}", _at(at - 5), verdict=verdict, reviewed=_at(at))
    for number, paths, *rest in earlier:  # earlier revisions: (number, paths[, nonce[, approved]])
        nonce, approved = (rest + ["nonce-a", True])[:2] if rest else ("nonce-a", True)
        row = await _revision(db, item, nonce, number=number)
        row.allowed_paths, row.approved_at = list(paths), _at(5) if approved else None
    if initial_plan is not None:  # (status, plan_metadata, binding): the attempt's initial plan and its request
        plan_status, metadata, binding = initial_plan
        plan = await _request(db, item, "nonce-a", _at(1), _at(2), status=plan_status)
        if binding is not None:
            plan.request_message_id = await _plan_message(db, item, plan, metadata, binding)
    request = await _request(db, item, "nonce-a", _at(40), _at(decided) if decided is not None else None,
                             status=status, kind=kind)
    if revision:
        row = await _revision(db, item, "nonce-a", number=2)
        row.amendment_base_paths, row.allowed_paths = list(base), list(allowed)
        row.approved_at = _at(path_set_approved) if path_set_approved is not None else None
        request.scope_revision_id = row.id
    after = {"awaited_role": "leader", "wait_outcome": "approved", **({"request_kind": recorded_kind}
                                                                       if recorded_kind else {})}
    await _wait(db, "decision", f"request:{request.id}", _at(40), _at(50), item=item, request_id=request.id,
                after=after)
    await _wait(db, "hold", f"request:{request.id}", _at(50), _at(55), item=item, request_id=request.id,
                after={"awaited_role": "leader"})  # a hold on the same request is not a decision wait


# Each row: (the correction's inputs, the expected wait facts); verbatim from the former parametrize list.
DECISION_ROWS = [
    ({}, WaitFacts("continuation", "approved", "small")),  # two paths added to the approved set
    ({"kind": "scope_amendment"}, WaitFacts("scope_amendment", "approved", "small")),
    ({"allowed": ("a.py", "b.py", "c.py", "d.py")}, WaitFacts("continuation", "approved", "other")),  # three added
    ({"base": ()}, WaitFacts("continuation", "approved", "unknown")),  # the path baseline isn't recorded
    ({"revision": False}, WaitFacts("continuation", "approved", "unknown")),
    ({"verdicts": ()}, WaitFacts("continuation", "approved", "other")),  # no review before it: not a correction
    ({"verdicts": (("changes_required", 20), ("accepted", 30))}, WaitFacts("continuation", "approved", "other")),
    ({"kind": "initial_plan"}, WaitFacts("initial_plan", "approved", "other")),
    # V1 review 523: only a path set approved as of the observation counts
    ({"status": "pending", "decided": None}, WaitFacts("continuation", "approved", "unknown")),
    ({"status": "rejected"}, WaitFacts("continuation", "approved", "other")),  # no approved path set
    ({"path_set_approved": None}, WaitFacts("continuation", "approved", "unknown")),
    # the ordinary continuation's baseline is the attempt's preceding approved revision
    ({"base": (), "earlier": ((1, ("a.py",)),), "allowed": ("a.py", "b.py")},
     WaitFacts("continuation", "approved", "small")),
    ({"base": (), "earlier": ((1, ("a.py",)),), "allowed": ("a.py", "b.py", "c.py", "d.py")},
     WaitFacts("continuation", "approved", "other")),
    ({"base": (), "earlier": ((0, ("x.py",)), (1, ("a.py",)))}, WaitFacts("continuation", "approved", "small")),
    ({"base": (), "earlier": ((1, ()),)}, WaitFacts("continuation", "approved", "unknown")),  # no recorded paths
    ({"base": (), "earlier": ((1, ("a.py",), "nonce-b"),)}, WaitFacts("continuation", "approved", "unknown")),
    ({"base": (), "earlier": ((1, ("a.py",), "nonce-a", False),)}, WaitFacts("continuation", "approved", "unknown")),
    ({"path_set_approved": 130}, WaitFacts("continuation", "approved", "unknown")),  # after the observation at 120
    # V1 review 527: the first ordinary continuation's baseline is the attempt's approved initial plan
    ({"base": (), "allowed": ("a.py", "b.py"), "initial_plan": ("approved", {"allowed_paths": ["a.py"]}, "valid")},
     WaitFacts("continuation", "approved", "small")),
    ({"base": (), "allowed": ("a.py", "b.py", "c.py", "d.py"),
      "initial_plan": ("approved", {"allowed_paths": ["a.py"]}, "valid")}, WaitFacts("continuation", "approved", "other")),
    # V1 review 530: a message the approval service's matcher rejects is not the plan's verified path authority
    ({"base": (), "allowed": ("a.py", "b.py"), "initial_plan": ("approved", {"allowed_paths": ["a.py"]}, "incomplete")},
     WaitFacts("continuation", "approved", "unknown")),
    ({"base": (), "allowed": ("a.py", "b.py"), "initial_plan": ("approved", {"allowed_paths": ["a.py"]}, "other_key")},
     WaitFacts("continuation", "approved", "unknown")),  # another request's delivery
    ({"base": (), "initial_plan": ("approved", {"allowed_paths": ["a.py"]}, None)},
     WaitFacts("continuation", "approved", "unknown")),  # no message
    ({"base": (), "initial_plan": ("approved", None, "valid")}, WaitFacts("continuation", "approved", "unknown")),
    ({"base": (), "initial_plan": ("rejected", {"allowed_paths": ["a.py"]}, "valid")},
     WaitFacts("continuation", "approved", "unknown")),
    # the wait-start event's recorded kind is kept: the amendment writer stores a continuation request
    ({"recorded_kind": "scope_amendment"}, WaitFacts("scope_amendment", "approved", "small")),
]

# A row shares a collected case only with rows of the same expected class from the same source.
DECISION_GROUPS = {
    "small_default": [0],
    "small_from_revision_history": [11, 13],
    "small_from_initial_plan": [18],
    "scope_amendment_kind_requested_or_recorded": [1, 25],
    "initial_plan_kind": [7],
    "other_large_base_set": [2],
    "other_large_from_revision_history": [12],
    "other_large_from_initial_plan": [19],
    "other_from_verdicts": [5, 6],
    "other_rejected_status": [9],
    "unknown_no_base_set": [3],
    "unknown_no_revision": [4],
    "unknown_pending_status": [8],
    "unknown_path_set_timing": [10, 17],
    "unknown_revision_history_failure": [14, 15, 16],
    "unknown_initial_plan_binding_failure": [20, 21, 22, 23, 24],
}


@pytest.mark.parametrize("group", list(DECISION_GROUPS))
async def test_a_decision_wait_carries_its_request_kind_outcome_and_correction_class(tmp_path, group):
    # Scenario: every row of the group, each on its own database (was 26 parametrized cases).
    for n in DECISION_GROUPS[group]:
        case, facts = DECISION_ROWS[n]
        async with _fresh_db(tmp_path, f"v{n}") as db:
            try:
                await _case_a_decision_wait_carries_its_request_kind_outcome_and_correction_class(db, case, facts)
            except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                error.add_note(f"group: {group}, row {n}: {case!r}")
                raise


async def _case_a_decision_wait_carries_its_request_kind_outcome_and_correction_class(db, case, facts):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _correction(db, item, **case)
    (attempt,) = (await _collect(db, team)).attempts
    (wait,) = [i for i in attempt.intervals if i.stage == "decision"]
    assert (wait.actor, wait.wait) == ("leader", facts)
    assert [i.stage for i in attempt.intervals if i.group == "waiting"].count("hold") == 1
    assert all(i.wait is None for i in attempt.intervals if i.stage != "decision")


def test_a_wait_without_a_recorded_request_is_of_unknown_kind():
    assert _wait_facts(None, None, "approved", [], {}, _at(120)) == WaitFacts(None, "approved", "unknown")


# Each row: (the request's final status, the read's as_of, the expected wait facts); verbatim from the former
# parametrize list.
HISTORICAL_ROWS = [
    ("approved", 45, WaitFacts("continuation", None, "unknown")),  # neither the decision nor the outcome is known yet
    ("approved", 60, WaitFacts("continuation", "approved", "small")),
    ("rejected", 45, WaitFacts("continuation", None, "unknown")),  # V1 review 527: a later rejection isn't known yet
    ("rejected", 60, WaitFacts("continuation", "approved", "other")),
    ("superseded", 45, WaitFacts("continuation", None, "unknown")),  # nor a later withdrawal
    ("superseded", 60, WaitFacts("continuation", "approved", "other")),
]

HISTORICAL_GROUPS = {
    "before_the_decision": [0, 2, 4],
    "after_approved": [1],
    "after_rejected_or_superseded": [3, 5],
}


@pytest.mark.parametrize("group", list(HISTORICAL_GROUPS))
async def test_a_historical_read_never_shows_a_later_decision(tmp_path, group):
    # Scenario: every row of the group, each on its own database (was 6 parametrized cases).
    for n in HISTORICAL_GROUPS[group]:
        status, as_of, facts = HISTORICAL_ROWS[n]
        async with _fresh_db(tmp_path, f"v{n}") as db:
            try:
                await _case_a_historical_read_never_shows_a_later_decision(db, status, as_of, facts)
            except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                error.add_note(f"group: {group}, row {n}: {status} at {as_of}")
                raise


async def _case_a_historical_read_never_shows_a_later_decision(db, status, as_of, facts):
    """V1 reviews 523 and 527: the same persisted wait, opened at 40 and decided at 50, read on both sides of its end."""
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _correction(db, item, verdicts=(("changes_required", 30),), path_set_approved=42, status=status)
    (attempt,) = (await _collect(db, team, as_of=as_of)).attempts
    (wait,) = [i for i in attempt.intervals if i.stage == "decision"]
    assert wait.wait == facts


async def test_an_unended_decision_wait_has_no_outcome(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    request = await _request(db, item, "nonce-a", _at(40), kind="initial_plan")
    await _wait(db, "decision", f"request:{request.id}", _at(40), item=item, request_id=request.id,
                after={"awaited_role": "leader"})
    (attempt,) = (await _collect(db, team)).attempts
    (wait,) = [i for i in attempt.intervals if i.stage == "decision"]
    assert wait.wait == WaitFacts("initial_plan", None, "other")


# #1497: when the effort limit or ceiling was reached, and the attempt's recorded factory-caused spans
def _observation(item, created, *, paused=None, resumed=None, status="waiting", deadline=200):
    return GithubOwnerObservationPause(work_item_id=item.id, wait_key=f"k{created}", authority_sha256="a", status=status,
                                       deadline=_at(deadline), paused_at=_at(paused) if paused is not None else None,
                                       resumed_at=_at(resumed) if resumed is not None else None,
                                       notice_status="sent", created_at=_at(created))


def _poll(first, resolved=None, *, repo="example/repo"):
    return OperationsFinding(kind="poll_rolled_back", subject=f"repo:{repo}", detail="d", status="open",
                             occurrences=1, first_seen_at=_at(first), last_seen_at=_at(first),
                             resolved_at=_at(resolved) if resolved is not None else None)


def _factory(attempt):
    return sorted((source, (start - T0) / timedelta(minutes=1), (end - T0) / timedelta(minutes=1))
                  for source, start, end in attempt.factory_spans)


async def test_an_attempt_records_when_its_effort_limit_was_reached_and_its_factory_spans(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    key = _key(item, 1)
    await _wait(db, "provider", "p1", _at(10), _at(20), item=item, after={"provider": "codex-cli"},
                snapshot={"launch_attempt": key})
    await _wait(db, "pause", "x1", _at(60), _at(65), item=item, after={"awaited_role": "operator"})
    first = _observation(item, 22, paused=25, status="paused")  # waiting until it paused
    second = _observation(item, 30, status="ended")  # waiting until its recorded end
    db.add_all([first, second, _poll(40, 45), _poll(42, repo="other/repo")])  # one finding row per repository
    await db.flush()
    await _ev(db, "observation_wait_ended", _at(33), item=item, op=f"observation_wait_ended:{second.id}",
              after={"status": "ended", "wait_pause_id": second.id})
    await _wait(db, "effort", "m1", _at(50), _at(55), item=item, after={"awaited_role": "leader"})
    await _wait(db, "ceiling", "c1", _at(70), _at(75), item=item, after={"awaited_role": "supervisor"},
                snapshot={"launch_attempt": key})
    (attempt,) = (await _collect(db, team)).attempts
    assert attempt.limit_reached_at == _at(50)  # the earlier of its effort and ceiling waits
    assert _factory(attempt) == [  # the first row is still paused: to the observation (V1 review 6100372271)
        ("observation_paused", 25, 120), ("observation_paused", 60, 65), ("observation_waiting", 22, 25),
        ("observation_waiting", 30, 33), ("poll_rolled_back", 40, 45), ("provider_blocked", 10, 20)]


async def test_a_ceiling_alone_marks_the_limit_and_spans_are_clipped_to_the_attempt(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    db.add(_poll(-30, 5))  # began before the attempt's window
    await db.flush()
    await _wait(db, "ceiling", "c1", _at(70), _at(75), item=item, after={"awaited_role": "supervisor"},
                snapshot={"launch_attempt": _key(item, 1)})
    (attempt,) = (await _collect(db, team)).attempts
    assert attempt.limit_reached_at == _at(70)
    assert _factory(attempt) == [("poll_rolled_back", 0, 5)]  # from the recorded dispatch, not before it


async def test_an_unresolved_poll_rollback_runs_to_the_observation(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    db.add(_poll(100))
    await db.flush()
    (attempt,) = (await _collect(db, team)).attempts
    assert _factory(attempt) == [("poll_rolled_back", 100, 120)]


async def test_an_attempt_that_never_reached_its_limit_has_none(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    (attempt,) = (await _collect(db, team)).attempts
    assert (attempt.limit_reached_at, attempt.factory_spans) == (None, [])



# V1 review 6100372271
async def test_a_limit_reached_and_resolved_at_once_still_marks_the_limit(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, "effort", "m1", _at(20), _at(20), item=item, after={"awaited_role": "leader"})
    (attempt,) = (await _collect(db, team)).attempts
    assert attempt.limit_reached_at == _at(20)


@pytest.mark.parametrize("family", ["ceiling", "effort"])  # placed by its launch, and by time
async def test_a_limit_reached_at_the_observation_marks_the_limit(db, family):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, family, "c1", _at(120), item=item, after={"awaited_role": "supervisor"},
                snapshot={"launch_attempt": _key(item, 1)})
    (attempt,) = (await _collect(db, team)).attempts
    assert attempt.limit_reached_at == _at(120)


async def test_an_attempt_before_the_campaign_start_keeps_its_earlier_factory_spans(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    await _wait(db, "provider", "p1", _at(2), _at(8), item=item, after={"provider": "codex-cli"},
                snapshot={"launch_attempt": _key(item, 1)})
    await _wait(db, "pause", "x1", _at(4), _at(12), item=item, after={"awaited_role": "operator"})
    (attempt,) = (await _collect(db, team, start=10)).attempts
    assert _factory(attempt) == [("observation_paused", 4, 12), ("provider_blocked", 2, 8)]


async def test_a_resumed_observation_contributes_its_paused_stretch(db):
    team, (item,) = await _team(db)
    await _dispatch(db, item, 1, _at(0), current_nonce="nonce-a")
    db.add(_observation(item, 2, paused=3, resumed=18, status="resumed"))
    await db.flush()
    (attempt,) = (await _collect(db, team)).attempts
    assert _factory(attempt) == [("observation_paused", 3, 18), ("observation_waiting", 2, 3)]



# V1 review 6100440758: a failed attempt ends at 10 and its retry is dispatched at 20 (its window opens at 10)
def _retry_pair(item):
    first = CollectedAttempt(item_id=item.id, launch_attempt="L1", dispatched_at=_at(0), opened_at=_at(0),
                             window=AttemptWindow(_at(0), _at(10)))
    retry = CollectedAttempt(item_id=item.id, launch_attempt="L2", dispatched_at=_at(20), opened_at=_at(10),
                             window=AttemptWindow(_at(10), _at(60)))
    return first, retry


def _event(kind, at, *, launch=None, op=None):
    return SimpleNamespace(event_kind=kind, fact_time=_at(at), occurred_at=_at(at), operation_id=op or f"{kind}:{at}",
                           after_values={}, context_snapshot={"launch_attempt": launch} if launch else {})


async def test_a_limit_notice_counts_only_inside_its_attempts_dispatch(db):
    team, (item,) = await _team(db)
    first, retry = _retry_pair(item)
    events = [_event("effort_wait_started", 15),  # between the attempts: neither's limit
              _event("ceiling_wait_started", 20, launch="L1"),  # names a launch that ended at 10
              _event("effort_wait_started", 50), _event("provider_wait_started", 30, launch="L2"),
              _event("provider_wait_ended", 36, launch="L2", op="provider_wait_ended:30")]
    await _factory_spans(db, item, [first, retry], events, _at(60))
    assert (first.limit_reached_at, retry.limit_reached_at) == (None, _at(50))
    assert _factory(retry) == [("provider_blocked", 30, 36)]  # 6 of the retry's 30 minutes


async def test_a_previous_dispatchs_observation_wait_stays_out_of_a_retry(db):
    team, (item,) = await _team(db)
    first, retry = _retry_pair(item)
    db.add(_observation(item, 2, deadline=3))  # no recorded end: it lasts to its deadline
    await db.flush()
    await _factory_spans(db, item, [first, retry], [_event("effort_wait_started", 50)], _at(60))
    assert (_factory(first), _factory(retry)) == ([("observation_waiting", 2, 3)], [])


async def test_an_earlier_dispatchs_observation_wait_ending_in_a_retry_stays_with_its_dispatch(db):
    """Its recorded end is at 30, inside the retry; the wait opened in the first dispatch and is that dispatch's."""
    team, (item,) = await _team(db)
    first, retry = _retry_pair(item)
    row = _observation(item, 2, status="ended")
    db.add(row)
    await db.flush()
    ended = _event("observation_wait_ended", 30)
    ended.after_values = {"status": "ended", "wait_pause_id": row.id}
    await _factory_spans(db, item, [first, retry], [ended, _event("effort_wait_started", 50)], _at(60))
    assert (_factory(first), _factory(retry)) == ([("observation_waiting", 2, 10)], [])


async def test_a_terminal_pause_end_bounds_the_paused_row_and_stays_with_its_dispatch(db):
    """V1 review 6100498017: the reconciler ends the pause wait at 10 (``item_terminal``) but leaves the row paused;
    the retry from 20 has no factory span of its own."""
    team, (item,) = await _team(db)
    first, retry = _retry_pair(item)
    row = _observation(item, 2, paused=5, status="paused")
    db.add(row)
    await db.flush()
    started = _event("pause_wait_started", 5, op="pause_wait_started:p1")
    started.after_values = {"wait_pause_id": row.id}
    ended = _event("pause_wait_ended", 10, op="pause_wait_ended:p1")
    await _factory_spans(db, item, [first, retry], [started, ended, _event("effort_wait_started", 50)], _at(60))
    assert _factory(first) == [("observation_paused", 5, 10), ("observation_paused", 5, 10),
                               ("observation_waiting", 2, 5)]
    assert _factory(retry) == []


async def test_each_paused_row_ends_at_its_recorded_end_within_its_own_dispatch(db):
    """One row pauses in the retry at 25 and its wait ends at 30; another pauses in the first dispatch at 5 and its
    recorded end, at 30, falls in the retry. Both rows stay paused."""
    team, (item,) = await _team(db)
    first, retry = _retry_pair(item)
    late, early = _observation(item, 25, paused=25, status="paused"), _observation(item, 5, paused=5, status="paused")
    db.add_all([late, early])
    await db.flush()
    events = [_event("effort_wait_started", 50)]
    for row, key in ((late, "late"), (early, "early")):
        started = _event("pause_wait_started", int((row.paused_at - T0) / timedelta(minutes=1)),
                         op=f"pause_wait_started:{key}")
        started.after_values = {"wait_pause_id": row.id}
        events += [started, _event("pause_wait_ended", 30, op=f"pause_wait_ended:{key}")]
    await _factory_spans(db, item, [first, retry], events, _at(60))
    assert [span for span in _factory(retry) if span[0] == "observation_paused"] == [
        ("observation_paused", 25, 30), ("observation_paused", 25, 30)]  # its own event and its row, to 30
    assert [span for span in _factory(first) if span[0] == "observation_paused"] == [
        ("observation_paused", 5, 10), ("observation_paused", 5, 10)]


async def test_the_collector_reads_each_items_check_runs_once_and_the_poll_rollbacks_once_per_team(db):
    """#1656: the item's repository comes from its identity read, its heads' check runs from one read for all its
    attempts, and the poll rollbacks from one read for the team; each attempt still gets only its own heads' runs."""
    team, items = await _team(db, items=2)
    db.add(_poll(65, 75))
    for item in items:
        await _dispatch(db, item, 1, _at(0))
        await _bound(db, item, 1, await _revision(db, item, f"a{item.id}"), _at(30))
        await _dispatch(db, item, 2, _at(60), current_nonce=f"b{item.id}")
        # the second attempt's head ``c`` ran inside the first attempt's window: it is still not the first's
        for nonce, sha, at in ((f"a{item.id}", f"h{item.id}a", 10), (f"b{item.id}", f"h{item.id}b", 70),
                               (f"b{item.id}", f"h{item.id}c", 40)):
            await _watch(db, item, nonce, sha, _at(at))
            db.add(GithubCheckRunHistory(repository="example/repo", check_run_id=next(RUNS), head_sha=sha,
                                         scope_id=item.scope_id, pr_number=5, check_name="ci", required=True,
                                         conclusion="success", job_created_at=_at(at), started_at=_at(at),
                                         completed_at=_at(at + 5), observed_at=_at(at)))
    await db.commit()
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        result = await collect_team_attempts(db, team.id, campaign_start=_at(-10), as_of=_at(120))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    reads = [sum(f"FROM {table}" in sql for sql in statements) for table in (
        "github_check_run_history", "operations_findings")]
    assert reads == [2, 1]
    assert not [sql for sql in statements if "FROM team_github_scopes \nWHERE team_github_scopes.id" in sql]
    by_item = {item.id: [a for a in result.attempts if a.item_id == item.id] for item in items}
    for first, second in by_item.values():
        assert ([s for s in _spans(first) if s[1] == "required_check"],
                [s for s in _spans(second) if s[1] == "required_check"]) == (
            [("process", "required_check", "example/repo:ci", 10, 15)],
            [("process", "required_check", "example/repo:ci", 70, 75)])
        assert ([s for s in _factory(first) if s[0] == "poll_rolled_back"],
                [s for s in _factory(second) if s[0] == "poll_rolled_back"]) == (
            [], [("poll_rolled_back", 65, 75)])
