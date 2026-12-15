"""#1419 (#1245 part 4): "where the time went" in the campaign snapshot.

Item time is Q1's (recorded on #1245): per attempt, from waiting for dispatch to the merge, or ``as_of`` while open;
the first attempt from its dispatch (#1565: time before it is not item time). One item's attempt windows are contiguous, so their sum is the
item's campaign time. The stage engine splits each window into waiting on someone, process, active and an explicit
unaccounted remainder, so the stages plus unaccounted equal item time. A member with no recorded attempt is unknown,
never zero time.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.agent_teams.first_snapshot import freeze_snapshot
from app.models.database import (
    AgentTeamLaunch,
    AgentTeamSlot,
    CampaignSnapshot,
    CampaignUpgradeCoverage,
    GithubApprovalRequest,
    GithubCheckRunHistory,
    GithubCheckRunHistoryCoverage,
    GithubHeadReview,
    GithubRequiredCheckRecipient,
    GithubRequiredCheckWatch,
    GithubWorkItem,
    GithubWorkspace,
    MailMessage,
    MailTeamMember,
    TeamGithubScope,
)
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.github_ci_watch_service import record_review_start
from tests.agent_teams.test_campaign_item_time import (
    CREATED,
    MARKER,
    _dispatch,
    _m,
    _marker,
)
from tests.agent_teams.test_campaign_record import (  # noqa: F401  (fixtures)
    FakeGithub,
    _issue,
    db,
    world,
)
from tests.agent_teams.test_campaign_snapshot import OPERATOR, T0
from tests.agent_teams.test_head_acceptance import FakeSession

pytestmark = pytest.mark.asyncio
RUNS = count(50_000)
AS_OF = _m(180)
MIN = 60


@pytest.fixture(autouse=True)
def fresh_cache():
    snapshots.clear_cache()
    yield
    snapshots.clear_cache()


async def _launch(db, world, number):
    """A team launch row: the item row's ``launch_id`` names one (evidence E1 for its current nonce)."""
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash=f"plan-{number}")
    db.add(launch)
    await db.flush()
    return launch.id


async def _item(db, world, number, *, nonce=None, launch=None):
    launch = await _launch(db, world, number) if launch else None
    item = GithubWorkItem(scope_id=world.scopes["a1"], issue_number=number, issue_title="I", issue_url=f"u/{number}",
                          github_updated_at=T0, dispatch_status="dispatched", created_at=CREATED,
                          dispatch_nonce=nonce, launch_id=launch)
    db.add(item)
    await db.flush()
    return item


async def _merged(db, item, minutes, launch):
    """The merge fact, bound to the launch whose window it ends."""
    await audit.record_delivery_fact(
        db, item_id=item.id, delivery_outcome="delivered", completion_kind="merged_code",
        fact_source="github_pull_request_merged", fact_time=_m(minutes), artifact=f"o/a1/pull/{item.issue_number}",
        attempt=f"{audit.launch_attempt_key(item.id, launch)}:revision:None",
        launch_attempt=audit.launch_attempt_key(item.id, launch))


async def _effort(db, item, start, end):
    for kind, at in (("effort_wait_started", start), ("effort_wait_ended", end)):
        await audit.record_event(
            db, event_kind=kind, source="test", occurred_at=_m(at), fact_time=_m(at),
            actor=audit.derive_actor(actor_kind="system"), item_id=item.id, after_values={"awaited_role": "leader"},
            operation_id=f"{kind}:message:{item.id}", action_outcome="applied")


async def _watch(db, item, nonce, sha, *, completion=None, reviewer=None):
    watch = GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce=nonce, scope_revision=0, pr_number=5,
                                     head_sha=sha, owner_slot_id=1, policy_digest="p", observed_at=_m(1),
                                     changed_at=_m(1), completion_kind=completion, reviewer_member_id=reviewer)
    db.add(watch)
    await db.flush()
    return watch


async def _run(db, world, sha, name, queued, done, *, app_slug=None, workflow=None, required=True):
    db.add(GithubCheckRunHistory(repository="o/a1", check_run_id=next(RUNS), head_sha=sha,
                                 scope_id=world.scopes["a1"], pr_number=5, check_name=name, app_slug=app_slug,
                                 app_id=ACTIONS_APP_ID if workflow is not None else None, required=required,
                                 job_created_at=_m(queued), started_at=_m(queued), completed_at=_m(done),
                                 observed_at=_m(done), workflow_run_id=workflow))
    await db.flush()


async def _review(db, item, nonce, watch, noticed, verdict):
    if await db.get(MailTeamMember, 57) is None:  # the verifier's Mail identity, which a notice is addressed to
        db.add(MailTeamMember(id=57, identity_key="v1", repo_id="r", repo_path="/r", repo_name="r", display_name="V1"))
        await db.flush()
    mail = MailMessage(recipient_member_id=57, body_markdown="checks passed", created_at=_m(noticed),
                       delivery_key=f"required-checks:{watch.id}:member:57")
    db.add(mail)
    await db.flush()
    db.add(GithubRequiredCheckRecipient(watch_id=watch.id, member_id=57, message_id=mail.id))
    db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce=nonce, pr_number=5, head_sha=watch.head_sha,
                            scope_revision=0, reviewer_member_id=57, verdict="accepted", summary="s",
                            evidence_url="u", created_at=_m(verdict)))
    await db.flush()


async def _recording(db, *, checks=True, marker=MARKER):
    await _marker(db, marker)
    db.add(CampaignUpgradeCoverage(id=1, started_at=T0 - timedelta(days=3)))
    if checks:
        db.add(GithubCheckRunHistoryCoverage(id=1, started_at=T0 - timedelta(days=3)))
    await db.flush()


async def _build(db, world, numbers, *, cached=False, as_of=AS_OF):
    labelled = [_issue("a1", number, state="closed") for number in numbers]
    campaign = await campaigns.current(db, world.team)
    if campaign is None:
        await db.commit()
        campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    await db.commit()
    return await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": labelled}), as_of=as_of,
                                          cached=cached)


async def _two_items(db, world):
    """A: attempt 1 from 5 (an effort wait 10-20), attempt 2 from 60 (a check 70-80, review 85-95), merged at 120.
    B: dispatched at 30, open to the cutoff at 180. C: a member with no attempt."""
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a2", launch=True)
    await _dispatch(db, a.id, 5, launch=0)  # attempt 1: an earlier launch
    await _effort(db, a, 10, 20)
    await _dispatch(db, a.id, 60, launch=a.launch_id)
    watch = await _watch(db, a, "nonce-a2", "h1", completion="success", reviewer=57)
    await _run(db, world, "h1", "e2e", 70, 80)
    await _review(db, a, "nonce-a2", watch, 85, 95)
    await _merged(db, a, 120, launch=a.launch_id)
    b = await _item(db, world, 11, nonce="nonce-b", launch=True)
    await _dispatch(db, b.id, 30, launch=b.launch_id)
    await _item(db, world, 12)
    return a, b


# The acceptance: stages plus unaccounted equal item time
async def test_stages_and_unaccounted_reconcile_with_item_time_across_attempts(db, world):
    await _two_items(db, world)
    went = (await _build(db, world, [10, 11, 12])).time_went
    # A: 5-60 and 60-120, contiguous; B: 30-180. Item time 265 minutes: from each first dispatch (#1565).
    assert (went.items, went.attempts, went.total_seconds) == (2, 3, 265 * MIN)
    assert went.groups == {"waiting": 10 * MIN, "process": 20 * MIN, "active": 0}
    assert went.unaccounted_seconds == 235 * MIN
    assert sum(went.groups.values()) + went.unaccounted_seconds == went.total_seconds
    assert sum(row.share_seconds for row in went.stages) == sum(went.groups.values())
    assert {(row.group, row.stage, row.actor): row.share_seconds for row in went.stages} == {
        ("waiting", "effort", "leader"): 10 * MIN,
        ("process", "required_check", "o/a1:e2e"): 10 * MIN, ("process", "review", "member:57"): 10 * MIN}


async def test_a_member_without_an_attempt_is_unknown_not_zero_time(db, world):
    await _two_items(db, world)
    went = (await _build(db, world, [10, 11, 12])).time_went
    assert went.unknown_items == 1
    assert "no_attempt_recorded" in went.unknown_reasons
    assert went.coverage == "partial"


async def test_an_item_outside_the_campaign_adds_no_time(db, world):
    await _two_items(db, world)
    outside = await _item(db, world, 13, nonce="nonce-x", launch=True)  # tracked, but not a campaign member
    await _dispatch(db, outside.id, 0, launch=outside.launch_id)
    went = (await _build(db, world, [10, 11, 12])).time_went
    assert (went.items, went.attempts, went.total_seconds) == (2, 3, 265 * MIN)


async def test_bottlenecks_use_campaign_members_and_carry_the_same_attribution_gaps(db, world):
    await _two_items(db, world)
    outside = await _item(db, world, 13, nonce="outside", launch=True)
    await _dispatch(db, outside.id, 150, launch=outside.launch_id)
    snapshot = await _build(db, world, [10, 11, 12])
    whole, recent = snapshot.bottlenecks.whole_campaign, snapshot.bottlenecks.last_four_hours
    assert whole.credited_seconds == recent.credited_seconds == 30 * MIN
    assert whole.items == recent.items == 2
    assert (whole.coverage, whole.state) == ("partial", "below_thresholds")  # #1565 audit B3: never "unknown" here
    assert "no_attempt_recorded" in whole.unknown_reasons
    assert (whole.largest_observed.stage, whole.largest_observed.credited_seconds,
            whole.largest_observed.items) == ("effort", 10 * MIN, 1)


async def _checked_items(db, world, app_slugs, *, queued=10, done=70, merged_at=90):
    await _recording(db)
    numbers = list(range(10, 10 + len(app_slugs)))
    for number, app_slug in zip(numbers, app_slugs, strict=True):
        nonce, head = f"nonce-{number}", f"head-{number}"
        item = await _item(db, world, number, nonce=nonce, launch=True)
        await _dispatch(db, item.id, 0, launch=item.launch_id)
        await _watch(db, item, nonce, head)
        await _run(db, world, head, "verify", queued, done, app_slug=app_slug)
        await _merged(db, item, merged_at, launch=item.launch_id)
    return numbers


async def test_same_named_required_checks_keep_app_identity_in_credits_and_cache(db, world):
    numbers = await _checked_items(db, world, ["github-actions"] * 3 + ["other-app"] * 2)
    snapshot = await _build(db, world, numbers, cached=True)
    whole = snapshot.bottlenecks.whole_campaign
    assert (whole.state, whole.credited_seconds, whole.stages) == ("below_thresholds", 18_000, [])
    assert (whole.largest_observed.actor, whole.largest_observed.items) == ("o/a1[github-actions]:verify", 3)
    assert [(row.actor, row.share_seconds) for row in snapshot.time_went.stages] == [
        ("o/a1[github-actions]:verify", 10_800), ("o/a1[other-app]:verify", 7_200)]

    await db.execute(update(GithubCheckRunHistory).where(GithubCheckRunHistory.app_slug == "other-app")
                     .values(app_slug="github-actions"))
    await db.commit()
    refreshed = await _build(db, world, numbers, cached=True)
    rows = refreshed.bottlenecks.whole_campaign.stages
    assert [(row.actor, row.items, row.credited_seconds) for row in rows] == [
        ("o/a1[github-actions]:verify", 5, 18_000)]


async def test_complete_history_gives_known_zero_in_quiet_recent_window(db, world):
    numbers = await _checked_items(db, world, ["github-actions"] * 5)
    snapshot = await _build(db, world, numbers, as_of=_m(480))
    assert snapshot.bottlenecks.whole_campaign.stages[0].items == 5
    recent = snapshot.bottlenecks.last_four_hours
    assert (recent.coverage, recent.state, recent.items, recent.credited_seconds) == (
        "full", "below_thresholds", 0, 0)
    assert (recent.stages, recent.largest_observed, recent.unknown_reasons) == ([], None, [])


async def test_snapshot_recalculates_clipped_attempt_credits_for_recent_window(db, world):
    numbers = await _checked_items(db, world, ["github-actions"] * 5, queued=0, done=600, merged_at=600)
    snapshot = await _build(db, world, numbers, as_of=_m(600))
    whole, recent = snapshot.bottlenecks.whole_campaign, snapshot.bottlenecks.last_four_hours
    assert whole.credited_seconds == whole.stages[0].credited_seconds == 180_000
    assert recent.credited_seconds == recent.stages[0].credited_seconds == 72_000
    assert recent.stages[0].items == 5


@pytest.mark.invariant
async def test_required_gate_completion_matches_analysis_and_keeps_runner_time(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    a.pr_number = 5
    scope = await db.get(TeamGithubScope, world.scopes["a1"])
    scope.created_at = T0
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    await _watch(db, a, "nonce-a", "h1")
    await _run(db, world, "h1", "Build shard", 10, 19, app_slug="github-actions", workflow=1, required=False)
    await _run(db, world, "h1", "Release gate", 19, 20, app_slug="github-actions", workflow=1)
    await _run(db, world, "h1", "Unit", 12, 20, app_slug="github-actions", workflow=2)
    snapshot = await _build(db, world, [10])
    went = snapshot.time_went
    checks = {row.actor: (row.share_seconds, row.wall_seconds) for row in went.stages if row.stage == "required_check"}
    assert checks == {"o/a1[github-actions]:Release gate": (6 * MIN, 10 * MIN),
                      "o/a1[github-actions]:Unit": (4 * MIN, 8 * MIN)}
    assert went.overlap_seconds == 8 * MIN
    slowest = snapshot.ci.slowest_required_check
    assert slowest.check_name == "Release gate"
    assert slowest.median_seconds.value == checks["o/a1[github-actions]:Release gate"][1]
    assert (slowest.runner_seconds.value, slowest.queue_seconds.value) == (MIN, 0)


# Unknown, never zero
async def test_with_no_attempt_every_value_is_unknown(db, world):
    await _recording(db)
    await _item(db, world, 12)
    went = (await _build(db, world, [12])).time_went
    assert (went.total_seconds, went.unaccounted_seconds, went.groups, went.coverage) == (
        None, None, {"waiting": None, "process": None, "active": None}, "unavailable")
    assert (went.unknown_items, went.attempts) == (1, 0)


async def test_unattributed_evidence_is_unknown_with_its_reason(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    await audit.record_event(
        db, event_kind="mail_wait_started", source="test", occurred_at=_m(10), fact_time=_m(10),
        actor=audit.derive_actor(actor_kind="system"), team_preset_id=world.team,
        after_values={"owner_member_id": 999, "awaited_member_id": 60}, operation_id="mail_wait_started:message:1",
        action_outcome="applied")
    went = (await _build(db, world, [10])).time_went
    assert (went.unattributed, went.coverage) == (1, "partial")
    assert "no_open_attempt" in went.unknown_reasons
    # V1 review 119: the wait it couldn't place makes waiting a lower bound, not 0 with full coverage
    assert went.group_coverage["waiting"] == "partial"
    assert "waiting: unattributed_evidence" in went.unknown_reasons


# #1564: the unaccounted time by reason
async def _unproven_request(db, item, created, decided):
    """An approval request under a nonce that names no attempt: the item's own evidence, unattributed."""
    for member in (60, 61):  # the request's leader and owner Mail identities
        if await db.get(MailTeamMember, member) is None:
            db.add(MailTeamMember(id=member, identity_key=f"m{member}", repo_id="r", repo_path="/r", repo_name="r",
                                  display_name=f"M{member}"))
    await db.flush()
    db.add(GithubApprovalRequest(
        work_item_id=item.id, request_kind="initial_plan", dispatch_nonce="nonce-unknown", approval_round=1,
        owner_member_id=61, leader_member_id=60, request_fingerprint=f"fp-unknown-{created}", status="approved",
        created_at=_m(created), decided_at=_m(decided)))
    await db.flush()


async def test_the_items_own_evidence_explains_its_unaccounted_time_and_a_team_wait_never_does(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    await _unproven_request(db, a, 10, 30)
    await audit.record_event(  # a team wait no attempt could take: bound to no item
        db, event_kind="mail_wait_started", source="test", occurred_at=_m(40), fact_time=_m(40),
        actor=audit.derive_actor(actor_kind="system"), team_preset_id=world.team,
        after_values={"owner_member_id": 999, "awaited_member_id": 60}, operation_id="mail_wait_started:message:1",
        action_outcome="applied")
    went = (await _build(db, world, [10])).time_went
    assert (went.total_seconds, went.unaccounted_seconds) == (180 * MIN, 180 * MIN)
    assert went.unaccounted_by_reason == {"attempt_unproven": 20 * MIN, "no_recorded_interval": 160 * MIN}
    assert sum(went.groups.values()) + sum(went.unaccounted_by_reason.values()) == went.total_seconds
    # The team wait stays counted, with its reason, but explains none of the item's time.
    assert went.unattributed == 2
    assert {"attempt_unproven", "no_open_attempt"} <= set(went.unknown_reasons)


async def test_time_before_a_recorder_started_is_unaccounted_because_it_was_not_recording(db, world):
    await _marker(db, MARKER)
    db.add(CampaignUpgradeCoverage(id=1, started_at=_m(20)))  # decision waits recorded from 20 minutes in
    db.add(GithubCheckRunHistoryCoverage(id=1, started_at=T0 - timedelta(days=3)))
    await db.flush()
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    went = (await _build(db, world, [10])).time_went
    assert went.group_coverage["waiting"] == "partial"
    assert went.unaccounted_by_reason == {
        "decision_waits: recording_started_late": 20 * MIN, "no_recorded_interval": 160 * MIN}


async def test_a_recompute_of_an_earlier_frozen_version_keeps_its_cutoff_and_adds_the_breakdown(db, world):
    """#1531: a recompute measures to version 1's cutoff; under v16 it carries the unaccounted time by reason."""
    await _two_items(db, world)
    snapshot = await _build(db, world, [10, 11, 12])
    old = snapshot.model_dump(mode="json")
    old["time_went"].pop("unaccounted_by_reason")
    old["calculation_version"] = "campaign-snapshot-v15"
    campaign = await campaigns.current(db, world.team)
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v15",
                            payload=old, created_by="operator"))
    await db.commit()
    labelled = [_issue("a1", number, state="closed") for number in (10, 11, 12)]
    again = await snapshots.recompute(db, campaign, FakeGithub(labelled={"a1": labelled}), actor=OPERATOR)
    rows = (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign.id)
                             .order_by(CampaignSnapshot.version))).all()
    assert [(row.version, row.calculation_version) for row in rows] == [
        (1, "campaign-snapshot-v15"), (2, snapshots.CALCULATION_VERSION)]
    assert rows[0].payload == old
    assert rows[1].payload["as_of"] == old["as_of"] and again.as_of == snapshot.as_of
    reasons = rows[1].payload["time_went"]["unaccounted_by_reason"]
    assert reasons and sum(reasons.values()) == rows[1].payload["time_went"]["unaccounted_seconds"]


# #1569 part 1: the backlog queue before the first dispatch, a Flow measure outside item time
async def test_the_queue_before_the_first_dispatch_is_measured_and_adds_nothing_to_item_time(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)  # created before the campaign: admitted at its start
    await _dispatch(db, a.id, 180, launch=a.launch_id)
    snapshot = await _build(db, world, [10], as_of=_m(240))
    queued = snapshot.flow.queued
    assert (queued.items, queued.median_seconds, queued.open, queued.unknown, queued.coverage) == (
        1, 180 * MIN, 0, 0, "full")
    assert queued.basis == snapshots.QUEUE_BASIS
    assert snapshot.time_went.total_seconds == 60 * MIN  # from the first dispatch to the cutoff only


async def test_an_item_still_queued_at_the_cutoff_is_open_and_not_in_the_median(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 60, launch=a.launch_id)
    await _item(db, world, 11)  # admitted, never dispatched by the cutoff: it has no lifetime key yet
    queued = (await _build(db, world, [10, 11])).flow.queued
    assert (queued.items, queued.median_seconds, queued.p85_seconds, queued.open, queued.unknown) == (
        1, 60 * MIN, 60 * MIN, 1, 0)


# The ledger is complete only from the marker on. The item was created a day before the campaign and admitted at its
# start: a marker after the admission, or one before it but after the creation (V1 review 176), may hide an earlier
# dispatch, so the first one recorded may be a retry.
@pytest.mark.parametrize("marker", [_m(30), T0 - timedelta(hours=12)], ids=["after_admission", "after_creation"])
async def test_a_queue_that_may_hide_an_earlier_dispatch_is_unknown(db, world, marker):
    await _recording(db, marker=marker)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 60, launch=a.launch_id)
    queued = (await _build(db, world, [10])).flow.queued
    assert (queued.items, queued.median_seconds, queued.unknown, queued.coverage) == (0, None, 1, "unavailable")
    assert "dispatch_before_instrumentation" in queued.unknown_reasons


async def test_a_tracking_row_created_after_the_cutoff_leaves_a_known_queue_known(db, world):
    """V1 review 176: a row that didn't exist at the cutoff is no evidence about the queue then."""
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 180, launch=a.launch_id)
    twin = TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="A1", repo_path="/twin", enabled=True)
    db.add(twin)
    await db.flush()
    db.add(GithubWorkItem(scope_id=twin.id, issue_number=10, issue_title="I", issue_url="u/twin",
                          github_updated_at=T0, dispatch_status="pending", created_at=_m(300)))
    await db.flush()
    queued = (await _build(db, world, [10], as_of=_m(240))).flow.queued
    assert (queued.items, queued.median_seconds, queued.unknown, queued.coverage) == (1, 180 * MIN, 0, "full")


async def test_a_recompute_of_a_v16_frozen_version_keeps_its_cutoff_and_adds_the_queue(db, world):
    """#1531: a recompute measures to version 1's cutoff; under v17 it carries the queue before dispatch."""
    await _two_items(db, world)
    snapshot = await _build(db, world, [10, 11, 12])
    old = snapshot.model_dump(mode="json")
    old["flow"].pop("queued")
    old["calculation_version"] = "campaign-snapshot-v16"
    campaign = await campaigns.current(db, world.team)
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v16",
                            payload=old, created_by="operator"))
    await db.commit()
    labelled = [_issue("a1", number, state="closed") for number in (10, 11, 12)]
    again = await snapshots.recompute(db, campaign, FakeGithub(labelled={"a1": labelled}), actor=OPERATOR)
    rows = (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign.id)
                             .order_by(CampaignSnapshot.version))).all()
    assert [(row.version, row.calculation_version) for row in rows] == [
        (1, "campaign-snapshot-v16"), (2, snapshots.CALCULATION_VERSION)]
    assert rows[0].payload == old
    assert rows[1].payload["as_of"] == old["as_of"] and again.as_of == snapshot.as_of
    queued = rows[1].payload["flow"]["queued"]
    assert (queued["items"], queued["open"]) == (2, 1)  # A and B were dispatched; C is still queued at the cutoff


# #1852: the queue split at the dispatch limit by held workspace leases
async def _policy(db, world, minutes, *, limit=None, autonomy=None):
    """A recorded configuration change: the scope's dispatch limit, the team's autonomy, or both."""
    after = {**({"max_concurrent_dispatched": limit} if limit is not None else {}),
             **({"autonomy_enabled": autonomy} if autonomy is not None else {})}
    await audit.record_event(
        db, event_kind="policy_change", source="agent_teams.update_github_scope", occurred_at=_m(minutes),
        actor=audit.derive_actor(actor_kind="operator"), team_preset_id=world.team, scope_id=world.scopes["a1"],
        after_values=after, operation_id=f"policy:{minutes}:{sorted(after)}", action_outcome="applied")


async def _released(db, world, number, leased, released, *, dispatched=None):
    """An item whose lease the ledger proves by its applied release; ``dispatched`` inside it starts occupancy."""
    item = await _item(db, world, number, nonce=f"nonce-{number}", launch=True)
    if dispatched is not None:
        await _dispatch(db, item.id, dispatched, launch=item.launch_id)
    await audit.record_event(
        db, event_kind="workspace_release", source="test", occurred_at=_m(released),
        actor=audit.derive_actor(actor_kind="system"), scope_id=world.scopes["a1"], item_id=item.id,
        operation_id=f"workspace_release:workspace:{number}:leased_at:{_m(leased).isoformat()}",
        action_outcome="applied")
    return item


async def _held(db, world, number, leased, dispatched, *, failed=None):
    """An item still holding its workspace at the cutoff (an escalated or failed one keeps it too)."""
    item = await _item(db, world, number, nonce=f"nonce-{number}", launch=True)
    await _dispatch(db, item.id, dispatched, launch=item.launch_id)
    if failed is not None:
        await audit.record_event(
            db, event_kind="work_lifecycle", source="test", occurred_at=_m(failed),
            actor=audit.derive_actor(actor_kind="system"), item_id=item.id, after_values={"dispatch_status": "failed"},
            context_snapshot={"launch_attempt": audit.launch_attempt_key(item.id, item.launch_id)},
            action_outcome="applied")
    db.add(GithubWorkspace(scope_id=world.scopes["a1"], path=f"/tmp/split-{number}", leased_item_id=item.id,
                           leased_at=_m(leased), lease_token=f"synthetic-lease-{number}"))
    await db.flush()
    return item


async def _queued_split(db, world, *, dispatched=180, as_of=240, cached=False):
    """Member 10, admitted at the campaign start and dispatched at ``dispatched``: its queue split."""
    if await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.issue_number == 10)) is None:
        a = await _item(db, world, 10, nonce="nonce-a", launch=True)
        await _dispatch(db, a.id, dispatched, launch=a.launch_id)
    return (await _build(db, world, [10], as_of=_m(as_of), cached=cached)).flow.queued.split


@pytest.mark.parametrize("case", ["four_leased", "deleted_occupant"])
async def test_a_full_team_holds_the_queue_at_the_limit(db, world, case):
    await _recording(db)
    await _policy(db, world, -60, limit=4, autonomy=True)
    occupants = [await _released(db, world, n, leased=-30, released=freed, dispatched=-20)
                 for n, freed in ((20, 180), (21, 300), (22, 300), (23, 300))]  # 4 of 4 leased; the first frees at 180
    if case == "deleted_occupant":  # V1 review 729: its ledger lifetime still proves the lease
        await db.delete(occupants[0])
        await db.flush()
    split = await _queued_split(db, world)
    assert (split.at_limit_seconds, split.below_limit_seconds, split.unknown_seconds) == (180 * MIN, 0, 0)


@pytest.mark.parametrize("case", ["two_leased", "cached_then_leased"])
async def test_a_free_slot_makes_the_wait_below_the_limit(db, world, case):
    await _recording(db)
    await _policy(db, world, -60, limit=4, autonomy=True)
    for n in (20, 21):  # 2 of 4 leased through the wait
        await _released(db, world, n, leased=-30, released=300, dispatched=-20)
    item = await _item(db, world, 22, nonce="nonce-22", launch=True)  # not yet leased
    split = await _queued_split(db, world, cached=True)
    assert (split.at_limit_seconds, split.below_limit_seconds, split.unknown_seconds) == (0, 180 * MIN, 0)
    if case == "cached_then_leased":  # V1 review 729: a new lease changes only its workspace row, with no audit event
        db.add(GithubWorkspace(scope_id=world.scopes["a1"], path="/tmp/split-22", leased_item_id=item.id,
                               leased_at=_m(60), lease_token="synthetic-lease-22"))
        await db.commit()
        split = await _queued_split(db, world, cached=True)
        assert (split.below_limit_seconds, split.unknown_seconds) == (60 * MIN, 120 * MIN)


@pytest.mark.parametrize("case", ["escalated_still_leased", "pre_dispatch_lease", "held_without_start",
                                  "undated_then_released"])
async def test_a_held_lease_occupies_a_slot_only_from_its_recorded_dispatch(db, world, case):
    """A failed or escalated item still holding its workspace occupies a slot; the part of a lease before its item's
    recorded dispatch is unknown, since the acquisition is not audited (Supervisor instruction on #1852)."""
    await _recording(db)
    await _policy(db, world, -60, limit=3, autonomy=True)
    for n in (20, 21):
        await _released(db, world, n, leased=-30, released=300, dispatched=-20)
    if case == "escalated_still_leased":
        await _held(db, world, 22, leased=-30, dispatched=-20, failed=-10)
        expected = (180 * MIN, 0, 0)
    elif case == "pre_dispatch_lease":  # leased at 60, its dispatch recorded only at 120
        await _held(db, world, 22, leased=60, dispatched=120)
        expected = (60 * MIN, 60 * MIN, 60 * MIN)
    elif case == "held_without_start":  # V1 review 729: a held workspace with no leased_at is kept, unknown
        item = await _held(db, world, 22, leased=-30, dispatched=-20)
        await db.execute(update(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id).values(leased_at=None))
        expected = (0, 0, 180 * MIN)
    else:  # V1 review 729: a release with no recorded start leaves the time after it known
        item = await _item(db, world, 22, nonce="nonce-22", launch=True)
        await audit.record_event(
            db, event_kind="workspace_release", source="test", occurred_at=_m(60),
            actor=audit.derive_actor(actor_kind="system"), scope_id=world.scopes["a1"], item_id=item.id,
            operation_id="workspace_release:workspace:22:leased_at:None", action_outcome="applied")
        expected = (0, 120 * MIN, 60 * MIN)
    split = await _queued_split(db, world)
    assert (split.at_limit_seconds, split.below_limit_seconds, split.unknown_seconds) == expected
    reasons = {"pre_dispatch_lease": ["lease_before_dispatch_record"], "held_without_start": ["lease_start_not_recorded"],
               "undated_then_released": ["lease_start_not_recorded"]}
    assert split.unknown_reasons == reasons.get(case, [])


@pytest.mark.parametrize("case", ["change_mid_wait", "before_first_policy_change", "autonomy_tie"])
async def test_the_limit_in_force_is_the_last_recorded_change(db, world, case):
    await _recording(db)
    if case == "change_mid_wait":
        await _policy(db, world, -60, limit=4, autonomy=True)
        await _policy(db, world, 90, limit=2)
        expected = (90 * MIN, 90 * MIN, 0)  # 2 leased: below 4 until 90, at 2 after
    elif case == "before_first_policy_change":  # the first recorded limit is at 90: before it, unknown
        await _policy(db, world, -60, autonomy=True)
        await _policy(db, world, 90, limit=4)
        expected = (0, 90 * MIN, 90 * MIN)
    else:  # V1 review 729: two changes at one instant resolve in audit order, the later one disabling autonomy
        await _policy(db, world, -60, limit=4, autonomy=True)
        await _policy(db, world, -30, autonomy=True)
        await audit.record_event(
            db, event_kind="policy_change", source="agent_teams.update_github_scope", occurred_at=_m(-30),
            actor=audit.derive_actor(actor_kind="operator"), team_preset_id=world.team, scope_id=world.scopes["a1"],
            after_values={"autonomy_enabled": False}, operation_id="policy:tie:off", action_outcome="applied")
        expected = (0, 0, 0)
    for n in (20, 21):
        await _released(db, world, n, leased=-30, released=300, dispatched=-20)
    split = await _queued_split(db, world)
    assert (split.at_limit_seconds, split.below_limit_seconds, split.unknown_seconds) == expected
    if case == "before_first_policy_change":
        assert split.unknown_reasons == ["limit_before_first_policy_change"]
    if case == "autonomy_tie":
        assert split.paused_seconds == 180 * MIN


@pytest.mark.parametrize("case", ["lease_audit_starts_mid_wait", "no_marker"])
async def test_the_queue_before_lease_coverage_is_unknown(db, world, monkeypatch, case):
    if case == "no_marker":  # V1 review 729: no measurable queue is unavailable, never four zero durations
        db.add(CampaignUpgradeCoverage(id=1, started_at=T0 - timedelta(days=3)))
        db.add(GithubCheckRunHistoryCoverage(id=1, started_at=T0 - timedelta(days=3)))
        await db.flush()
        a = await _item(db, world, 10, nonce="nonce-a", launch=True)
        await _dispatch(db, a.id, 180, launch=a.launch_id)
        queued = (await _build(db, world, [10], as_of=_m(240))).flow.queued
        assert (queued.unknown, queued.split) == (1, None)
        return
    monkeypatch.setattr(snapshots, "LEASE_AUDIT_SINCE", _m(60))  # lease auditing begins an hour into the wait
    await _recording(db)
    await _policy(db, world, -60, limit=4, autonomy=True)
    await _released(db, world, 20, leased=-30, released=300, dispatched=-20)
    split = await _queued_split(db, world)
    assert (split.at_limit_seconds, split.below_limit_seconds, split.unknown_seconds) == (0, 120 * MIN, 60 * MIN)
    assert split.unknown_reasons == ["before_lease_coverage"]


# #1853: the queue's below-the-limit time feeds the ranking's "waiting for dispatch (a builder was free)"
async def _builder_free(db, world, *, held, numbers=(10,), dispatched=180):
    """Members queued from the campaign start to their dispatch at ``dispatched`` (None: still queued at the cutoff
    240), with ``held`` of 4 slots leased throughout."""
    await _recording(db)
    await _policy(db, world, -60, limit=4, autonomy=True)
    for n in range(20, 20 + held):
        await _released(db, world, n, leased=-30, released=300, dispatched=-20)
    for number in numbers:
        item = await _item(db, world, number, nonce=f"nonce-{number}", launch=True)
        if dispatched is not None:
            await _dispatch(db, item.id, dispatched, launch=item.launch_id)
    return await _build(db, world, list(numbers), as_of=_m(240))


@pytest.mark.parametrize("case", ["free_slot", "full_team", "never_dispatched", "repository_view"])
async def test_only_the_queue_below_the_limit_is_ranked(db, world, case):
    if case == "repository_view":  # V1 review 6146314067: a repository row reads the same in both views (#1906)
        numbers = tuple(range(10, 15))
        whole = await _builder_free(db, world, held=2, numbers=numbers)
        top = whole.bottlenecks.whole_campaign.stages[0]
        assert (top.stage, top.items, top.share) == ("dispatch_builder_free", 5, 1.0)  # the snapshot ranks it
        row = next(row for row in whole.repositories if row.repo == "o/a1")
        labelled = [_issue("a1", number, state="closed") for number in numbers]
        filtered = await snapshots.build_snapshot(db, await campaigns.current(db, world.team),
                                                  FakeGithub(labelled={"a1": labelled}), as_of=_m(240),
                                                  cached=False, repository=row.repo)
        assert next(row for row in filtered.repositories if row.repo == "o/a1").top_bottleneck == row.top_bottleneck
        assert row.top_bottleneck.stage is None  # the row ranks without the queue in both views
        return
    snapshot = await _builder_free(db, world, held=4 if case == "full_team" else 2,
                                   dispatched=None if case == "never_dispatched" else 180)
    whole = snapshot.bottlenecks.whole_campaign
    queued = snapshot.flow.queued.split
    if case == "full_team":  # the wait at the limit is context beside the team size, never a ranked stage
        assert (queued.at_limit_seconds, queued.below_limit_seconds) == (180 * MIN, 0)
        assert (whole.largest_observed, whole.credited_seconds) == (None, 0)
    else:  # V1 review 6146314067: a queue measured before any dispatch still ranks, item time unknown
        waited = 240 if case == "never_dispatched" else 180
        assert queued.below_limit_seconds == waited * MIN
        observed = whole.largest_observed  # one item: below the 5-item threshold, so observed, not ranked
        assert (observed.stage, observed.actor, observed.items, observed.credited_seconds) == (
            "dispatch_builder_free", "dispatch", 1, waited * MIN)
    # the queue stays outside item time
    assert snapshot.time_went.total_seconds == (None if case == "never_dispatched" else 60 * MIN)


async def test_a_recompute_of_a_v19_frozen_version_keeps_its_cutoff_and_ranks_the_free_builder_wait(db, world):
    """#1531: a recompute measures to version 1's cutoff; under v20 its ranking carries the below-the-limit queue."""
    snapshot = await _builder_free(db, world, held=2)
    old = snapshot.model_dump(mode="json")
    for window in ("whole_campaign", "last_four_hours"):
        old["bottlenecks"][window].update(largest_observed=None, credited_seconds=0.0, items=1)
    old["calculation_version"] = "campaign-snapshot-v19"
    campaign = await campaigns.current(db, world.team)
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v19",
                            payload=old, created_by="operator"))
    await db.commit()
    labelled = [_issue("a1", 10, state="closed")]
    again = await snapshots.recompute(db, campaign, FakeGithub(labelled={"a1": labelled}), actor=OPERATOR)
    rows = (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign.id)
                             .order_by(CampaignSnapshot.version))).all()
    assert [(row.version, row.calculation_version) for row in rows] == [
        (1, "campaign-snapshot-v19"), (2, snapshots.CALCULATION_VERSION)]
    assert rows[0].payload == old
    assert rows[1].payload["as_of"] == old["as_of"] and again.as_of == snapshot.as_of
    observed = rows[1].payload["bottlenecks"]["whole_campaign"]["largest_observed"]
    assert (observed["stage"], observed["credited_seconds"]) == ("dispatch_builder_free", 180 * MIN)


async def test_check_runs_recorded_too_late_make_the_section_partial(db, world):
    await _recording(db, checks=False)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    went = (await _build(db, world, [10])).time_went
    assert went.coverage == "partial"
    assert "check_runs: recording_not_installed" in went.unknown_reasons


# V1 review 118
async def test_a_member_tracked_by_two_rows_with_overlapping_attempts_is_ambiguous_not_doubled(db, world):
    await _recording(db)
    twin = TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="A1", repo_path="/twin", enabled=True)
    db.add(twin)
    await db.flush()
    first = await _item(db, world, 10)
    second = GithubWorkItem(scope_id=twin.id, issue_number=10, issue_title="I", issue_url="u/twin",
                            github_updated_at=T0, dispatch_status="dispatched", created_at=CREATED)
    db.add(second)
    await db.flush()
    for item in (first, second):
        await _dispatch(db, item.id, 0, launch=0)
    went = (await _build(db, world, [10])).time_went
    assert (went.items, went.attempts, went.unknown_items, went.total_seconds) == (0, 0, 1, None)
    assert "ambiguous_tracking" in went.unknown_reasons
    assert "no_attempt_recorded" not in went.unknown_reasons  # both rows recorded attempts (V1 review 119)


async def test_a_zero_length_second_row_does_not_erase_the_members_time(db, world):
    """V1 review 119: a row created, dispatched and failed at minute 30 shares no positive time with the first."""
    await _recording(db)
    twin = TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="A1", repo_path="/twin", enabled=True)
    db.add(twin)
    await db.flush()
    first = await _item(db, world, 10)
    await _dispatch(db, first.id, 0, launch=0)
    second = GithubWorkItem(scope_id=twin.id, issue_number=10, issue_title="I", issue_url="u/twin",
                            github_updated_at=T0, dispatch_status="failed", created_at=_m(30))
    db.add(second)
    await db.flush()
    await _dispatch(db, second.id, 30, launch=0)
    await audit.record_event(
        db, event_kind="work_lifecycle", source="test", occurred_at=_m(30), actor=audit.derive_actor(actor_kind="system"),
        item_id=second.id, after_values={"dispatch_status": "failed"},
        context_snapshot={"launch_attempt": audit.launch_attempt_key(second.id, 0)}, action_outcome="applied")
    went = (await _build(db, world, [10])).time_went
    assert (went.items, went.attempts, went.total_seconds) == (1, 2, 180 * MIN)
    assert "ambiguous_tracking" not in went.unknown_reasons


@pytest.mark.parametrize("issue", [999, 10], ids=["another_issue", "the_same_issue"])
async def test_an_item_id_reused_between_the_snapshots_reads_adds_nothing(db, world, monkeypatch, issue):
    """V1 review 119: the team retires and a replacement issue takes the numeric item id between two reads. Even the
    same issue number, tracked by the replacement team, belongs to another team lifetime."""
    from app.services import retro_attempt_collector as collector

    await _recording(db)
    old = await _item(db, world, 10)
    original = collector.collect_team_attempts

    async def racing(session, preset_id, **kwargs):
        campaign = await campaigns.current(session, world.team)
        await session.execute(text("UPDATE factory_context_keys SET retired_at = :t WHERE key_kind IN ('team', 'item')"),
                              {"t": _m(1)})
        await session.execute(text("DELETE FROM github_work_items WHERE id = :i"), {"i": old.id})
        session.add(GithubWorkItem(id=old.id, scope_id=world.scopes["a1"], issue_number=issue, issue_title="R",
                                   issue_url=f"u/{issue}", github_updated_at=T0, dispatch_status="dispatched",
                                   created_at=CREATED))
        await session.flush()
        await _dispatch(session, old.id, 0, launch=0)
        await session.commit()
        assert campaign is not None
        return await original(session, preset_id, **kwargs)

    await _build(db, world, [10])  # start the campaign before the race
    snapshots.clear_cache()
    monkeypatch.setattr(collector, "collect_team_attempts", racing)
    went = (await _build(db, world, [10])).time_went
    assert (went.attempts, went.items, went.total_seconds) == (0, 0, None)


async def test_two_rows_tracking_one_issue_one_after_the_other_still_sum(db, world):
    """A replaced tracking row whose window follows the first one's is not ambiguous: the windows don't overlap."""
    await _recording(db)
    twin = TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="A1", repo_path="/twin", enabled=True)
    db.add(twin)
    await db.flush()
    first = await _item(db, world, 10)
    await _dispatch(db, first.id, 0, launch=0)
    await audit.record_event(
        db, event_kind="work_lifecycle", source="test", occurred_at=_m(50), actor=audit.derive_actor(actor_kind="system"),
        item_id=first.id, after_values={"dispatch_status": "failed"},
        context_snapshot={"launch_attempt": audit.launch_attempt_key(first.id, 0)}, action_outcome="applied")
    second = GithubWorkItem(scope_id=twin.id, issue_number=10, issue_title="I", issue_url="u/twin",
                            github_updated_at=T0, dispatch_status="dispatched", created_at=_m(55))
    db.add(second)
    await db.flush()
    await _dispatch(db, second.id, 60, launch=0)
    went = (await _build(db, world, [10])).time_went
    assert (went.items, went.attempts, went.total_seconds) == (1, 2, (50 + 120) * MIN)  # each from its dispatch
    assert "ambiguous_tracking" not in went.unknown_reasons


async def test_a_replacement_teams_wait_stays_out_of_the_retired_campaign(db, world):
    await _recording(db)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    snapshot = await _build(db, world, [10])
    campaign = await campaigns.current(db, world.team)
    await db.execute(text("UPDATE factory_context_keys SET retired_at = :t WHERE key_kind = 'team' "
                          "AND context_key = :k"), {"t": _m(30), "k": campaign.team_context_key})
    await audit.record_event(  # the replacement team reuses the preset id under a new lifetime key
        db, event_kind="mail_wait_started", source="test", occurred_at=_m(40), fact_time=_m(40),
        actor=audit.derive_actor(actor_kind="system"), team_preset_id=world.team,
        after_values={"owner_member_id": 999, "awaited_member_id": 60}, operation_id="mail_wait_started:message:9",
        action_outcome="applied")
    await db.commit()
    snapshots.clear_cache()
    went = (await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, "closed")]}),
                                           as_of=AS_OF, cached=False)).time_went
    assert snapshot.time_went.unattributed == 0
    assert went.unattributed == 0
    assert "no_open_attempt" not in went.unknown_reasons


async def test_lifecycle_recording_that_starts_inside_the_window_is_partial(db, world):
    await _recording(db, marker=_m(45))
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 60, launch=a.launch_id)
    went = (await _build(db, world, [10])).time_went
    assert went.coverage == "partial"
    assert "dispatch_before_instrumentation" in went.unknown_reasons
    assert went.total_seconds == 120 * MIN  # the known contribution is kept, from the dispatch (#1565)


async def test_without_a_check_run_recorder_process_time_is_unknown_not_zero(db, world):
    await _recording(db, checks=False)
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 30, launch=a.launch_id)
    went = (await _build(db, world, [10])).time_went
    assert (went.groups["process"], went.group_coverage["process"]) == (None, "unavailable")
    assert (went.groups["waiting"], went.group_coverage["waiting"]) == (0, "full")  # no wait before the dispatch


async def test_check_runs_recorded_late_make_process_time_a_lower_bound(db, world):
    await _recording(db, checks=False)
    db.add(GithubCheckRunHistoryCoverage(id=1, started_at=_m(5)))
    a = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, a.id, 0, launch=a.launch_id)
    await _watch(db, a, "nonce-a", "h1")
    await _run(db, world, "h1", "e2e", 10, 20)
    went = (await _build(db, world, [10])).time_went
    assert (went.groups["process"], went.group_coverage["process"]) == (10 * MIN, "partial")  # a lower bound
    assert "check_runs: recording_started_late" in went.unknown_reasons
    (check,) = [row for row in went.stages if row.stage == "required_check"]
    assert check.coverage == "partial"


async def test_a_cached_read_after_a_check_name_change_matches_a_fresh_read(db, world):
    await _two_items(db, world)
    await _build(db, world, [10, 11, 12], cached=True)
    await db.execute(text("UPDATE github_check_run_history SET check_name = 'renamed'"))
    await db.commit()
    cached = (await _build(db, world, [10, 11, 12], cached=True)).time_went
    snapshots.clear_cache()
    fresh = (await _build(db, world, [10, 11, 12])).time_went
    assert cached == fresh
    assert any(row.actor == "o/a1:renamed" for row in fresh.stages)


async def test_stage_rows_carry_their_attempts_coverage_and_the_dispatch_basis(db, world):
    a, _ = await _two_items(db, world)
    await audit.record_event(  # A's attempt 1 fails at 40, so it waits for its re-dispatch at 60 (#1565)
        db, event_kind="work_lifecycle", source="test", occurred_at=_m(40), actor=audit.derive_actor(actor_kind="system"),
        item_id=a.id, after_values={"dispatch_status": "failed"},
        context_snapshot={"launch_attempt": audit.launch_attempt_key(a.id, 0)}, action_outcome="applied")
    went = (await _build(db, world, [10, 11, 12])).time_went
    rows = {(row.group, row.stage): row for row in went.stages}
    dispatch = rows[("waiting", "dispatch")]
    assert (dispatch.attempts, dispatch.share_seconds, dispatch.basis, dispatch.coverage) == (
        1, 20 * MIN, "from the previous attempt's end to the next dispatch; time before the first dispatch is not item "
        "time", "full")
    assert (rows[("process", "required_check")].attempts, rows[("process", "review")].attempts) == (1, 1)
    assert went.group_coverage == {"waiting": "full", "process": "partial", "active": "full"}
    assert rows[("process", "review")].coverage == "partial"
    assert "review_start_not_recorded" in went.unknown_reasons


# V1 review 121: a lifetime replaced after the item read and before the evidence read
async def _race(db, world, monkeypatch, replace, *, keyed=False, again=None):
    """Issue 10 (no attempt) is read; then, before its evidence is read, ``replace`` runs and commits. With ``keyed``
    the row already has a lifetime key (an earlier event); ``again`` runs before its second, first-key read."""
    from app.services import retro_attempt_collector as collector

    await _recording(db)
    old = await _item(db, world, 10)
    if keyed:
        await _effort(db, old, -50, -45)
    await _build(db, world, [10])  # the campaign starts before the race
    snapshots.clear_cache()
    original, raced = collector._collect_item, []

    async def interleaved(session, item, *args, **kwargs):
        if item.id == old.id and len(raced) < (2 if again else 1):  # issue 10's own row, after the item read
            raced.append(True)
            await (replace if len(raced) == 1 else again)(session, item)
            await session.commit()
        return await original(session, item, *args, **kwargs)

    monkeypatch.setattr(collector, "_collect_item", interleaved)
    return old, (await _build(db, world, [10])).time_went


async def _replaced_by_999(session, item, *, dispatch=True, request=False):
    item_id = item.id
    cached = await session.get(GithubWorkItem, item_id)  # the collector passes a read-only row, not this entity
    if cached is not None:
        session.expunge(cached)
    await session.execute(text("DELETE FROM github_work_items WHERE id = :i"), {"i": item_id})
    session.add(GithubWorkItem(id=item_id, scope_id=item.scope_id, issue_number=999, issue_title="R", issue_url="u/999",
                               github_updated_at=T0, dispatch_status="dispatched", created_at=CREATED,
                               dispatch_nonce="nonce-999"))
    await session.flush()
    await _dispatch(session, item_id, 0, launch=0)  # the replacement's own lifetime key
    if dispatch is False:
        await session.execute(text("DELETE FROM factory_audit_events WHERE event_kind = 'work_lifecycle' "
                                   "AND item_id = :i"), {"i": item_id})
    if request:
        for member in (60, 61):  # the request's owner and leader Mail identities
            if await session.get(MailTeamMember, member) is None:
                session.add(MailTeamMember(id=member, identity_key=f"m{member}", repo_id="r", repo_path="/r",
                                           repo_name="r", display_name=f"M{member}"))
        await session.flush()
        session.add(GithubApprovalRequest(work_item_id=item_id, request_kind="initial_plan", dispatch_nonce="nonce-999",
                                          approval_round=1, owner_member_id=61, leader_member_id=60,
                                          request_fingerprint="fp-999", created_at=_m(10)))
    await session.flush()


async def test_a_replacement_committed_after_the_item_read_adds_no_time(db, world, monkeypatch):
    _, went = await _race(db, world, monkeypatch, _replaced_by_999)
    assert (went.attempts, went.items, went.unknown_items, went.total_seconds) == (0, 0, 1, None)
    assert "item_lifetime_changed_during_read" in went.unknown_reasons
    assert "no_attempt_recorded" not in went.unknown_reasons  # it is unknown for the race, not for a missing attempt


async def test_a_replacements_item_owned_rows_add_no_unattributed_evidence(db, world, monkeypatch):
    async def rows_only(session, item):
        await _replaced_by_999(session, item, dispatch=False, request=True)

    _, went = await _race(db, world, monkeypatch, rows_only, keyed=True)  # its numeric-id rows are read
    assert (went.unattributed, went.attempts) == (0, 0)
    assert "item_lifetime_changed_during_read" in went.unknown_reasons


async def test_a_dispatch_on_the_original_lifetime_during_the_same_interleaving_still_counts(db, world, monkeypatch):
    async def own_dispatch(session, item):
        await _dispatch(session, item.id, 0, launch=0)

    _, went = await _race(db, world, monkeypatch, own_dispatch)
    assert (went.attempts, went.items, went.total_seconds) == (1, 1, 180 * MIN)
    assert "item_lifetime_changed_during_read" not in went.unknown_reasons


async def test_a_row_replaced_during_the_first_key_read_is_dropped(db, world, monkeypatch):
    """The original lifetime's first dispatch arrives, then the row is replaced before that read completes."""
    async def own_dispatch(session, item):
        await _dispatch(session, item.id, 0, launch=0)

    _, went = await _race(db, world, monkeypatch, own_dispatch, again=_replaced_by_999)
    assert (went.attempts, went.total_seconds) == (0, None)
    assert "item_lifetime_changed_during_read" in went.unknown_reasons


# V1 review 123: a session that already holds the item must still read the row as it is now
async def _replace_elsewhere(db, item_id, scope_id, *, dispatch=True):
    """Another connection replaces the row under the same numeric id (issue 999) and commits."""
    other = async_sessionmaker(db.bind, expire_on_commit=False)()
    try:
        await other.execute(text("DELETE FROM github_work_items WHERE id = :i"), {"i": item_id})
        other.add(GithubWorkItem(id=item_id, scope_id=scope_id, issue_number=999, issue_title="R", issue_url="u/999",
                                 github_updated_at=T0, dispatch_status="dispatched", created_at=CREATED))
        await other.flush()
        if dispatch:
            await _dispatch(other, item_id, 0, launch=0)
        await other.commit()
    finally:
        await other.close()


async def test_a_session_holding_the_item_reads_a_reused_id_as_unknown_not_its_time(db, world):
    """V1's two-connection case: issue 10's entity stays cached here while issue 999 takes its id elsewhere."""
    await _recording(db)
    old = await _item(db, world, 10)
    await _build(db, world, [10])
    held = await db.get(GithubWorkItem, old.id)
    await db.commit()  # the entity stays loaded (expire_on_commit=False)
    await _replace_elsewhere(db, old.id, world.scopes["a1"])
    snapshots.clear_cache()
    went = (await _build(db, world, [10])).time_went
    assert (went.attempts, went.items, went.unknown_items, went.total_seconds) == (0, 0, 1, None)
    assert held.issue_number == 10  # the caller's entity is left as it was


async def test_the_race_with_the_item_still_held_adds_no_time(db, world, monkeypatch):
    """#1461's interleaving, with the replacement committed by another connection and nothing expunged."""
    from app.services import retro_attempt_collector as collector

    await _recording(db)
    old = await _item(db, world, 10)
    await _build(db, world, [10])
    snapshots.clear_cache()
    original, raced = collector._collect_item, []

    async def interleaved(session, item, *args, **kwargs):
        if not raced and item.id == old.id:
            raced.append(True)
            await _replace_elsewhere(session, old.id, world.scopes["a1"])
        return await original(session, item, *args, **kwargs)

    monkeypatch.setattr(collector, "_collect_item", interleaved)
    went = (await _build(db, world, [10])).time_went
    assert (went.attempts, went.total_seconds) == (0, None)


async def test_a_pending_edit_survives_the_snapshot_read(db, world):
    """V1's control: with autoflush off, as the app runs, a caller's pending edit and dirty state are untouched."""
    await _recording(db)
    old = await _item(db, world, 10)
    await _dispatch(db, old.id, 0, launch=0)
    await _build(db, world, [10])
    caller = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)()
    try:
        mine = await caller.get(GithubWorkItem, old.id)
        mine.issue_title = "edited, not yet saved"
        campaign = await campaigns.current(caller, world.team)
        snapshots.clear_cache()
        went = (await snapshots.build_snapshot(caller, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, "closed")]}),
                                               as_of=AS_OF, cached=False)).time_went
        assert (mine.issue_title, mine in caller.dirty) == ("edited, not yet saved", True)
        assert went.total_seconds == 180 * MIN
    finally:
        await caller.rollback()
        await caller.close()


# V1 review 464: evidence another connection changed is read as it is now, also by a reader holding the old rows
def _wall(went, stage):
    return sum(row.wall_seconds or 0 for row in went.stages if row.stage == stage)


async def _three_reads(db, world, stage):
    """The holding reader with the cache on, then a separate reader's cache hit, then a separate uncached read."""
    held = (await _build(db, world, [10], cached=True)).time_went
    walls = [_wall(held, stage)]
    for cached in (True, False):
        other = async_sessionmaker(db.bind, expire_on_commit=False)()
        try:
            walls.append(_wall((await _build(other, world, [10], cached=cached)).time_went, stage))
        finally:
            await other.close()
    return walls


@pytest.mark.invariant
@pytest.mark.parametrize("start_evidence", [
    "legacy_notice", "early_binding", "missing", "other_head", "historical_early", "historical_late",
    "replacement", "replacement_verdict",
])
async def test_a_watch_completed_elsewhere_counts_its_review_for_every_reader(db, world, monkeypatch, start_evidence):
    """The reader holds a pending watch while another connection records a verdict and its available evidence."""
    from app.api.v1 import agent_teams

    await _recording(db)
    item = await _item(db, world, 10, nonce="nonce-a", launch=True)
    item.pr_number = 5
    head = "a" * 40
    await _dispatch(db, item.id, 0, launch=item.launch_id)
    watch = await _watch(db, item, "nonce-a", head, reviewer=57)
    await _run(db, world, head, "e2e", 10, 20)
    assert _wall((await _build(db, world, [10], cached=True)).time_went, "review") == 0  # warm, nothing to review yet
    writer = async_sessionmaker(db.bind, expire_on_commit=False)()
    try:
        await writer.execute(text("UPDATE github_required_check_watches SET completion_kind = 'success', "
                                  "completed_at = :t WHERE id = :i"), {"t": _m(80), "i": watch.id})
        if start_evidence in {"early_binding", "other_head", "replacement", "replacement_verdict"}:
            slot = AgentTeamSlot(preset_id=world.team, display_name="V1 Codex", provider="codex-cli",
                                 repo_id="r", repo_path="/r", repo_name="r", role="verifier")
            writer.add(slot)
            await writer.flush()
            reviewer = MailTeamMember(id=57, identity_key="v1", repo_id="r", repo_path="/r", repo_name="r",
                                      display_name="V1", team_preset_id=world.team, team_slot_id=slot.id)
            writer.add(reviewer)

            async def bind(candidate, minute):
                class BindingClock(datetime):
                    @classmethod
                    def utcnow(cls):
                        return _m(minute)

                bound = await writer.get(GithubWorkItem, item.id)
                bound.verification_head_sha = candidate
                await writer.flush()
                with monkeypatch.context() as patch:
                    patch.setattr(agent_teams, "datetime", BindingClock)
                    await agent_teams.get_github_review_binding(item.id, session=FakeSession(reviewer), db=writer)

            await bind("b" * 40 if start_evidence == "other_head" else head,
                       10 if start_evidence.startswith("replacement") else 60)
        if start_evidence.startswith("replacement"):
            new_head = "b" * 40
            next_watch = await _watch(writer, item, "nonce-a", new_head, reviewer=57)
            if start_evidence == "replacement":
                await _run(writer, world, new_head, "e2e", 20, 25)
                await bind(new_head, 20)
            await _review(writer, item, "nonce-a", next_watch, 25, 30)
            await _merged(writer, item, 50, launch=item.launch_id)
        else:
            verdict = {"legacy_notice": 95, "historical_late": 90}.get(start_evidence, 75)
            await _review(writer, item, "nonce-a", watch, 85, verdict)
        if start_evidence.startswith("historical"):
            for member, name in ((56, "owner"), (60, "leader")):
                writer.add(MailTeamMember(id=member, identity_key=name, display_name=name,
                                          repo_id="r", repo_path="/r", repo_name="r"))
            await writer.flush()
            writer.add(GithubApprovalRequest(
                work_item_id=item.id, request_kind="initial_plan", dispatch_nonce="nonce-a", approval_round=1,
                owner_member_id=56, leader_member_id=60, created_at=_m(1), status="approved", decided_at=_m(2),
                request_fingerprint="historical-review-test-plan",
            ))
            writer.add(MailMessage(
                sender_type="member", sender_member_id=56, recipient_member_id=57, created_at=_m(60),
                subject=f"#5 ready for review at {head[:8]}",
                body_markdown=f"Draft PR 5 (item {item.id}, #10) targets release/v4.4. Exact head: {head}. Please review.",
            ))
        await writer.commit()
    finally:
        await writer.close()
    expected = {"legacy_notice": 10, "early_binding": 15, "missing": 0, "other_head": 0,
                "historical_early": 15, "historical_late": 30, "replacement": 20, "replacement_verdict": 20}
    assert await _three_reads(db, world, "review") == [expected[start_evidence] * MIN] * 3
    time_went = (await _build(db, world, [10])).time_went
    partial = start_evidence in {"legacy_notice", "missing", "other_head", "replacement_verdict"}
    assert time_went.group_coverage["process"] == ("partial" if partial else "full")
    if start_evidence == "early_binding":
        assert any(row.actor == "member:57" and row.stage == "review" for row in time_went.stages)
    if partial:
        assert "review_start_not_recorded" in time_went.unknown_reasons
    assert (watch.completion_kind, watch in db.dirty) == (None, False)  # the held entity is not refreshed


async def test_a_check_run_corrected_elsewhere_counts_its_new_time_for_every_reader(db, world):
    """The reader holds the check run; another connection corrects its recorded completion time."""
    await _recording(db)
    item = await _item(db, world, 10, nonce="nonce-a", launch=True)
    await _dispatch(db, item.id, 0, launch=item.launch_id)
    await _watch(db, item, "nonce-a", "h1")
    await _run(db, world, "h1", "e2e", 10, 20)
    run = (await db.scalars(select(GithubCheckRunHistory))).one()
    assert _wall((await _build(db, world, [10], cached=True)).time_went, "required_check") == 10 * MIN
    writer = async_sessionmaker(db.bind, expire_on_commit=False)()
    try:
        await writer.execute(text("UPDATE github_check_run_history SET completed_at = :t WHERE check_run_id = :i"),
                             {"t": _m(40), "i": run.check_run_id})
        await writer.commit()
    finally:
        await writer.close()
    assert await _three_reads(db, world, "required_check") == [30 * MIN] * 3
    assert (run.completed_at, run in db.dirty) == (_m(20), False)


async def test_the_collector_reads_no_entity_so_no_held_row_can_be_stale(db, world):
    """Every evidence read, not only the watch and check runs above: a fresh session (an empty identity map, so a
    ``get`` must query too) sees each statement the collector issues, and none of them loads an ORM entity."""
    from sqlalchemy import event

    from app.services import retro_attempt_collector as collector

    await _two_items(db, world)
    campaign = await _build(db, world, [10, 11, 12]) and await campaigns.current(db, world.team)
    reader = async_sessionmaker(db.bind, expire_on_commit=False)()
    entities: list[str] = []

    def record(state):
        if state.is_select:
            entities.extend(d["name"] for d in state.statement.column_descriptions
                            if d.get("entity") is not None and d.get("expr") is d.get("entity"))

    event.listen(reader.sync_session, "do_orm_execute", record)
    try:
        collected = await collector.collect_team_attempts(reader, campaign.preset_id, campaign_start=T0, as_of=AS_OF,
                                                          team_context_key=campaign.team_context_key)
        assert collected.attempts and entities == []
        assert not reader.identity_map
    finally:
        await reader.close()


# The cache: inserts, updates and deletions with no audit event
async def _key(db, world):
    return await snapshots._fingerprint(db, await campaigns.current(db, world.team))


@pytest.mark.parametrize("change", ["insert_check_run", "complete_check_run", "complete_watch", "review_status",
                                    "delete_review", "delete_watch"])
async def test_each_record_change_misses_the_cache(db, world, change):
    await _two_items(db, world)
    await _build(db, world, [10, 11, 12])
    before = await _key(db, world)
    if change == "insert_check_run":
        await _run(db, world, "h1", "lint", 71, 72)
    elif change == "complete_check_run":
        await db.execute(text("UPDATE github_check_run_history SET completed_at = :t"), {"t": _m(79)})
    elif change == "complete_watch":
        await db.execute(text("UPDATE github_required_check_watches SET completed_at = :t"), {"t": _m(90)})
    elif change == "review_status":
        await db.execute(text("UPDATE github_head_reviews SET status = 'superseded'"))
    elif change == "delete_review":
        await db.execute(text("DELETE FROM github_head_reviews"))
    else:
        await db.execute(text("DELETE FROM github_required_check_recipients"))
        await db.execute(text("DELETE FROM github_required_check_watches"))
    await db.commit()
    assert await _key(db, world) != before


# Frozen snapshots
async def test_a_stored_v3_snapshot_without_the_section_reads_back_unchanged(db, world):
    await _two_items(db, world)
    snapshot = await _build(db, world, [10, 11, 12])
    old = snapshot.model_dump(mode="json")
    old.pop("time_went")
    old.pop("bottlenecks")
    old["calculation_version"] = "campaign-snapshot-v3"
    campaign = await campaigns.current(db, world.team)
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v3",
                            payload=old, created_by="operator"))
    await db.commit()
    frozen = await freeze_snapshot(db, campaign, FakeGithub(), actor=OPERATOR)
    assert (frozen.time_went, frozen.bottlenecks, frozen.calculation_version) == (None, None, "campaign-snapshot-v3")
    assert (await snapshots.latest(db, campaign.id)).payload == old


async def test_a_new_freeze_stores_the_current_version_with_both_sections(db, world):
    await _two_items(db, world)
    await _build(db, world, [10, 11, 12])
    campaign = await campaigns.current(db, world.team)
    labelled = [_issue("a1", number, state="closed") for number in (10, 11, 12)]
    frozen = await freeze_snapshot(db, campaign, FakeGithub(labelled={"a1": labelled}), actor=OPERATOR, as_of=AS_OF)
    stored = await snapshots.latest(db, campaign.id)
    assert (stored.calculation_version, frozen.calculation_version) == (snapshots.CALCULATION_VERSION,) * 2
    assert stored.payload["time_went"]["total_seconds"] == 265 * MIN
    assert stored.payload["bottlenecks"]["whole_campaign"]["credited_seconds"] == 30 * MIN


async def test_the_snapshot_names_each_member_actor_by_its_slot(db, world):
    """#1565 item 11: a stage's actor ``member:N`` is a Mail member id, which the page showed as "Member #57". The
    snapshot carries each member actor's name: its team slot's display name, or the member's own name without a slot.
    A name is not a measurement, so renaming a slot does not change the version digest."""
    await _two_items(db, world)
    snapshot = await _build(db, world, [10, 11, 12])
    assert ("process", "review", "member:57") in {(row.group, row.stage, row.actor) for row in snapshot.time_went.stages}
    assert snapshot.actor_labels == {"member:57": "V1"}
    slot = AgentTeamSlot(preset_id=world.team, display_name="V1 GPT-6.2 Astra reviewer", provider="codex-cli",
                         repo_id="r", repo_path="/r", repo_name="r", role="verifier")
    db.add(slot)
    await db.flush()
    (await db.get(MailTeamMember, 57)).team_slot_id = slot.id
    await db.commit()
    snapshot = await _build(db, world, [10, 11, 12])
    assert snapshot.actor_labels == {"member:57": "V1 GPT-6.2 Astra reviewer"}
    payload = snapshot.model_dump(mode="json")
    assert snapshots.metrics_digest(payload) == snapshots.metrics_digest({**payload, "actor_labels": {"member:57": "V2"}})


async def test_a_stored_snapshot_without_actor_labels_reads_back_with_none(db, world):
    await _two_items(db, world)
    payload = (await _build(db, world, [10, 11, 12])).model_dump(mode="json")
    payload.pop("actor_labels")
    assert snapshots.Snapshot.model_validate(payload).actor_labels == {}


# #1570: stage waits and the CI share on each side of a change marker, over the item-time comparison's items
async def _reviewed(db, world, number, dispatched, review):
    """A member dispatched at ``dispatched``: a 10-minute required check, a ``review``-minute review, merged 5 later."""
    nonce, head = f"nonce-{number}", f"{number:040x}"
    item = await _item(db, world, number, nonce=nonce, launch=True)
    item.pr_number = 5
    await _dispatch(db, item.id, dispatched, launch=item.launch_id)
    watch = await _watch(db, item, nonce, head, completion="success", reviewer=57)
    await _run(db, world, head, "e2e", dispatched + 5, dispatched + 15, app_slug="github-actions")
    await _review(db, item, nonce, watch, dispatched + 20, dispatched + 20 + review)
    await record_review_start(db, item, head, 57, actor_member_id=57,
                              source="agent_teams.get_github_review_binding", occurred_at=_m(dispatched + 20))
    await _merged(db, item, dispatched + 25 + review, launch=item.launch_id)
    return item


async def _paused(db, item, start, end):
    for kind, at in (("pause_wait_started", start), ("pause_wait_ended", end)):
        await audit.record_event(
            db, event_kind=kind, source="test", occurred_at=_m(at), fact_time=_m(at),
            actor=audit.derive_actor(actor_kind="system"), item_id=item.id, after_values={"awaited_role": "operator"},
            operation_id=f"{kind}:pause:{item.id}", action_outcome="applied")


async def _changed(db, world, minutes, field, before, after):
    await audit.record_event(
        db, event_kind="policy_change", source="agent_teams.update_github_scope", occurred_at=_m(minutes),
        actor=audit.derive_actor(actor_kind="operator"), team_preset_id=world.team, scope_id=world.scopes["a1"],
        before_values={field: before}, after_values={field: after}, operation_id=f"change:{minutes}:{field}",
        action_outcome="applied")


async def _marker_stages(db, world, reviews, *, field="max_approval_rounds", at=100, checks=True, paused=False,
                         checks_from=None, redispatched=False):
    """Members 10 and 11 dispatched at 0 and 10, the marker at ``at``, members 12 and 13 at 110 and 120. They share
    the watched PR 5, so its required runs are theirs. ``paused``: member 10 waits on an effort decision 16-20 and is
    paused 18-20. ``checks_from``: check runs recorded from that minute. ``redispatched``: member 11 is dispatched
    again at 170 after its merge, waits on an effort decision 175-195 and merges again at 195."""
    await _recording(db, checks=checks and checks_from is None)
    if checks_from is not None:
        db.add(GithubCheckRunHistoryCoverage(id=1, started_at=_m(checks_from)))
    (await db.get(TeamGithubScope, world.scopes["a1"])).created_at = T0 - timedelta(days=1)  # before its runs
    for number, dispatched, review in zip((10, 11, 12, 13), (0, 10, 110, 120), reviews, strict=True):
        item = await _reviewed(db, world, number, dispatched, review)
        if paused and number == 10:
            await _effort(db, item, 16, 20)
            await _paused(db, item, 18, 20)
        if redispatched and number == 11:
            again = await _launch(db, world, 111)
            await _dispatch(db, item.id, 170, launch=again)
            await _effort(db, item, 175, 195)
            await _merged(db, item, 195, launch=again)
    await _changed(db, world, at, field, 3, 2)
    snapshot = await _build(db, world, [10, 11, 12, 13], as_of=_m(240))
    [marker] = snapshot.flow.markers
    return snapshot, marker, {row.stage: row for row in marker.stages}


def _side(side):
    return side.items, side.median_seconds, side.coverage, side.unknown_reasons


# V1 review 6143436430: member 11's later attempt is outside its completed item time, so the before side is unchanged
@pytest.mark.parametrize("case", ["once", "redispatched_after_merge"])
async def test_a_review_setting_marker_records_review_waits_and_the_ci_share_on_each_side(db, world, case):
    redispatched = case == "redispatched_after_merge"
    snapshot, marker, stages = await _marker_stages(db, world, (30, 30, 10, 10), paused=True,
                                                    redispatched=redispatched)
    review = stages["review"]
    assert (_side(review.before), _side(review.after)) == ((2, 30 * MIN, "full", []), (2, 10 * MIN, "full", []))
    assert (review.changed, review.mapped, review.shown) == (True, True, True)
    assert [row.stage for row in marker.stages if row.shown] == ["review"]  # the 10-minute checks didn't move
    # The headline's allocation (Supervisor 42189): member 10's decision wait is its 2 unpaused minutes plus half of
    # the 2 paused ones, as in the headline's stage rows; a disclosed limit
    headline = {row.stage: row.share_seconds for row in snapshot.time_went.stages}
    assert (headline["effort"], headline["pause"]) == ((23 if redispatched else 3) * MIN, 1 * MIN)
    assert (stages["decision"].before.median_seconds, stages["decision"].before.items) == (1.5 * MIN, 2)
    # The headline's definition: required-check seconds over attempt seconds, 20 of 110 minutes, then 20 of 70
    share = marker.ci_share
    assert (share.before.items, share.before.share, share.before.coverage) == (2, pytest.approx(20 / 110), "full")
    assert (share.after.items, share.after.share, share.after.coverage) == (2, pytest.approx(20 / 70), "full")
    # Both sides together are the headline tile. The later attempt, contiguous from the first merge at 65 to 195, is
    # only in the headline
    assert snapshot.ci.item_time_share.value == pytest.approx(40 / (310 if redispatched else 180))
    assert snapshot.flow.marker_limits == ["required_check_changes_not_marker_sources",
                                           "decision_waits_share_pause_overlap"]


async def test_a_marker_with_nothing_dispatched_after_it_says_so_for_every_stage(db, world):
    _, marker, stages = await _marker_stages(db, world, (30, 30, 10, 10), at=200)
    assert (marker.before.items, marker.after.items) == (4, 0)
    assert {stage: _side(row.after) for stage, row in stages.items()} == {
        **{stage: (0, None, "unavailable", ["no_item_dispatched_and_merged_since"])
           for stage in ("review", "required_check", "decision")},
        "rework": (0, None, "unavailable", ["stage_not_recorded"])}
    after = marker.ci_share.after
    assert (after.items, after.share, after.unknown_reasons) == (0, None, ["no_item_dispatched_and_merged_since"])
    assert stages["review"].before.items == 4 and not any(row.changed for row in marker.stages)


# V1 review 6143436430: items that merged before the recorder started have no recorded wait, never a zero
@pytest.mark.parametrize("case", ["not_installed", "started_after_the_before_side"])
async def test_a_stage_without_a_recorder_is_not_recorded_never_zero(db, world, case):
    late = case == "started_after_the_before_side"
    _, marker, stages = await _marker_stages(db, world, (30, 30, 10, 10), checks=False,
                                             checks_from=100 if late else None)
    unrecorded = (0, None, "unavailable",
                  [f"check_runs: {'recording_started_late' if late else 'recording_not_installed'}"])
    for stage in ("review", "required_check"):
        assert _side(stages[stage].before) == unrecorded
        assert _side(stages[stage].after) == ((2, 10 * MIN, "full", []) if late else unrecorded)
        assert not stages[stage].changed
    assert _side(stages["rework"].before) == (0, None, "unavailable", ["stage_not_recorded"])
    assert _side(stages["decision"].after) == (2, 0, "full", [])  # its recorder is installed: a recorded zero
    review = stages["review"]
    assert (review.changed, review.mapped, review.shown) == (False, True, True)
    assert (marker.ci_share.before.share, marker.ci_share.before.coverage) == (None, "unavailable")


# A stage is changed only when its median moved by at least 20% and 5 minutes; the setting's stage is always shown
@pytest.mark.parametrize("case", ["under_20_percent", "under_five_minutes", "mapped_unchanged"])
async def test_a_stage_is_shown_when_it_moved_past_the_threshold_or_the_setting_is_about_it(db, world, case):
    reviews, field, expected = {
        "under_20_percent": ((60, 60, 54, 54), "dispatch_label", (False, False, False)),  # 6 minutes, 10%
        "under_five_minutes": ((10, 10, 7, 7), "dispatch_label", (False, False, False)),  # 30%, 3 minutes
        "mapped_unchanged": ((30, 30, 30, 30), "max_approval_rounds", (False, True, True)),
    }[case]
    _, marker, stages = await _marker_stages(db, world, reviews, field=field)
    review = stages["review"]
    assert (review.before.median_seconds, review.after.median_seconds) == (reviews[0] * MIN, reviews[2] * MIN)
    assert (review.changed, review.mapped, review.shown) == expected
    assert not any(row.shown for row in marker.stages if row.stage != "review")


async def test_a_recompute_of_a_v18_frozen_version_keeps_its_cutoff_and_adds_the_marker_stages(db, world):
    """#1531: a recompute measures to version 1's cutoff; under v19 its markers carry stage waits and the CI share."""
    snapshot, _, _ = await _marker_stages(db, world, (30, 30, 10, 10))
    old = snapshot.model_dump(mode="json")
    for marker in old["flow"]["markers"]:
        marker.pop("stages")
        marker.pop("ci_share")
    old["flow"].pop("marker_limits")
    old["calculation_version"] = "campaign-snapshot-v18"
    campaign = await campaigns.current(db, world.team)
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v18",
                            payload=old, created_by="operator"))
    await db.commit()
    labelled = [_issue("a1", number, state="closed") for number in (10, 11, 12, 13)]
    again = await snapshots.recompute(db, campaign, FakeGithub(labelled={"a1": labelled}), actor=OPERATOR)
    rows = (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign.id)
                             .order_by(CampaignSnapshot.version))).all()
    assert [(row.version, row.calculation_version) for row in rows] == [
        (1, "campaign-snapshot-v18"), (2, snapshots.CALCULATION_VERSION)]
    assert rows[0].payload == old
    assert rows[1].payload["as_of"] == old["as_of"] and again.as_of == snapshot.as_of
    [marker] = rows[1].payload["flow"]["markers"]
    assert [(row["stage"], row["shown"]) for row in marker["stages"]] == [
        ("review", True), ("required_check", False), ("decision", False), ("rework", False)]
    assert marker["stages"][0]["after"]["median_seconds"] == 10 * MIN
    # Read after the cutoff, the headline share is unknown, and so is the marker's, for the same reason
    headline = rows[1].payload["ci"]["item_time_share"]
    assert (headline["value"], marker["ci_share"]["after"]["share"]) == (None, None)
    assert marker["ci_share"]["after"]["unknown_reasons"] == headline["unknown_reasons"] == [
        "membership_read_after_cutoff"]
