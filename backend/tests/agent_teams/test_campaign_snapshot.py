"""#1244: the campaign snapshot service (design §3 and §9).

A snapshot is built from the campaign, its live membership and the recorded facts, with a calculation version. The
same inputs give the same snapshot. A partial history is unknown with a reason, never zero. The cache serves the
Overview panel's polls for a short time and misses on any new record a measure reads. Frozen snapshots are append-only:
a freeze or the Director's recompute adds a version and leaves the earlier ones unchanged.
"""
from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text

from tests.agent_teams.first_snapshot import freeze_snapshot
from app.database import Base
from app.models.database import (
    AgentTeamLaunch,
    CampaignSnapshot,
    CampaignUpgradeCoverage,
    GithubCheckRunHistory,
    GithubCheckRunHistoryCoverage,
    GithubCommitStatusHistory,
    GithubMergeAttemptCoverage,
    GithubRequiredCheckWatch,
    GithubRateLimitHistoryCoverage,
    GithubRateLimitWindow,
    GithubWorkItem,
    MailTeamMember,
    TeamGithubScope,
)
from app.models.repository_test_suites import RepositoryTestSuite
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import campaign_suite_metrics_service as suite_metrics
from app.services import factory_audit_service as audit
from app.services.factory_campaign_list_service import campaign_list
from app.services.factory_metrics_service import build_metrics_window
from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.github_rate_limit_history import _active_writers
from app.services.repository_test_evidence import RepositoryTestEvidence
from app.services.repository_test_reports import SuiteCounts
from tests.agent_teams.test_campaign_record import (  # noqa: F401  (fixtures)
    FakeGithub,
    _issue,
    _stopped,
    db as db,
    fresh_world,
    world as world
)

from tests.agent_teams.test_retro_attempt_collector import _dispatch, _request, _wait

pytestmark = pytest.mark.asyncio
T0 = datetime(2026, 11, 20, 9, 0, 0)
AS_OF = T0 + timedelta(days=10)
OPERATOR = audit.derive_actor(actor_kind="operator")
SYSTEM = audit.derive_actor(actor_kind="system")


def _client(**changes):
    """Team A's campaign issues: a1#1 open, a1#2 closed, a2#3 closed."""
    labelled = {"a1": [_issue("a1", 1), _issue("a1", 2, state="closed")], "a2": [_issue("a2", 3, state="closed")]}
    return FakeGithub(labelled=labelled, **changes)


@pytest.fixture(autouse=True)
def fresh_cache():
    snapshots.clear_cache()
    yield
    snapshots.clear_cache()


async def _record_merge_fixture(db, item_id, *, observed_at, fact_time, artifact, source="github_pull_request_merged",
                                launch_attempt=None):
    """Seed a merged delivery with an observation time independent of when pytest runs."""
    snapshot = {"artifact": artifact, "artifact_version": "b" * 40, "fact_source": "github_pull_request_merged",
                "attempt": launch_attempt or f"item:{item_id}:launch:None:revision:None"}
    if launch_attempt is not None:
        snapshot["launch_attempt"] = launch_attempt
    await audit.record_event(
        db, event_kind="delivery_evidence", source=source, occurred_at=observed_at, fact_time=fact_time,
        fact_source="github_pull_request_merged", actor=SYSTEM, item_id=item_id, action_outcome="applied",
        delivery_outcome="delivered", completion_kind="merged_code", context_snapshot=snapshot)


async def _deliver(db, item_id, at):
    """The merge fact the delivery recorder writes, at ``at``."""
    item = await db.get(GithubWorkItem, item_id)
    item.dispatch_status = "merged"
    await _record_merge_fixture(db, item_id, observed_at=at, fact_time=at, artifact=f"pr:{item_id}")
    await db.commit()


async def _close_undelivered(db, item_id, at):
    """The recorded non-delivery the watcher writes for an issue closed as not planned."""
    await audit.record_delivery_fact(
        db, item_id=item_id, delivery_outcome="closed_without_delivery", completion_kind="closed",
        fact_source="github_issue_closed", fact_time=at, artifact=f"issue:{item_id}",
        attempt=f"item:{item_id}:launch:None:revision:None")
    await db.commit()


async def _campaign(db, world, *, recording=T0 - timedelta(days=1), undelivered=True):
    if recording is not None:
        db.add(GithubRateLimitHistoryCoverage(id=1, started_at=recording))
        await db.commit()
    await _deliver(db, world.items[("a1", 2)], T0 + timedelta(days=1))
    if undelivered:  # a2#3 was closed without delivery, and that is recorded
        await _close_undelivered(db, world.items[("a2", 3)], T0 + timedelta(days=1))
    return await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)


def _measures(snapshot):
    return {sample.name: sample for sample in snapshot.metrics}


async def _run_cases(tmp_path, monkeypatch, cases):
    """Run each ``(case, variant)`` of a folded test with its own patches and its own database and world from
    ``fresh_world``, which clears the snapshot cache on entry and exit; ``tmp_path`` is that variant's directory."""
    for n, (case, variant) in enumerate(cases):
        wanted = set(inspect.signature(case).parameters)
        with monkeypatch.context() as mp:
            async with fresh_world(tmp_path, f"v{n}") as (fresh_db, fresh):
                arguments = dict(variant)
                if "db" in wanted:
                    arguments["db"] = fresh_db
                if "world" in wanted:
                    arguments["world"] = fresh
                if "monkeypatch" in wanted:
                    arguments["monkeypatch"] = mp
                if "tmp_path" in wanted:
                    arguments["tmp_path"] = tmp_path / f"v{n}"
                try:
                    await case(**arguments)
                except (AssertionError, pytest.fail.Exception) as failure:  # an assert or an unmet pytest.raises
                    failure.add_note(f"case: {case.__name__}, variant: {variant}")
                    raise


def _run_rows(case, variants):
    """Run a pure-function case once per row, naming the failing row."""
    for variant in variants:
        try:
            case(**variant)
        except (AssertionError, pytest.fail.Exception) as failure:
            failure.add_note(f"case: {case.__name__}, variant: {variant}")
            raise


# The acceptance
@pytest.mark.invariant
async def test_the_same_inputs_give_the_same_snapshot(db, world):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    assert first == second and first is not second
    assert first.model_dump_json() == second.model_dump_json()
    by_name = _measures(first)
    assert [s.name for s in first.metrics] == sorted(by_name)
    assert {name: by_name[name].value for name in (
        "issues_in_scope", "merged", "closed_without_delivery", "deferred", "rate_limited_seconds")} == {
        "issues_in_scope": 2, "merged": 1, "closed_without_delivery": 1, "deferred": 0, "rate_limited_seconds": 0.0}
    assert all(s.calculation_version == snapshots.CALCULATION_VERSION for s in first.metrics)
    assert first.calculation_version == snapshots.CALCULATION_VERSION


@pytest.mark.invariant
async def test_a_partial_membership_is_unknown_with_a_reason(db, world):
    campaign = await _campaign(db, world)
    snapshot = await snapshots.build_snapshot(db, campaign, _client(broken={"a2"}), as_of=AS_OF, cached=False)
    by_name = _measures(snapshot)
    for name in ("issues_in_scope", "merged", "closed_without_delivery"):
        assert by_name[name].value is None and by_name[name].coverage == "partial"
        assert any("github_unreadable: o/a2" in reason for reason in by_name[name].unknown_reasons)
    assert by_name["deferred"].value == 0  # departures are recorded facts, not GitHub reads


@pytest.mark.invariant
async def test_a_campaign_from_before_the_recording_is_a_lower_bound_with_a_reason(db, world):
    campaign = await _campaign(db, world, recording=T0 + timedelta(days=2))
    snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    rate = _measures(snapshot)["rate_limited_seconds"]
    # #1565 (the Director's decision): the recording began during the campaign, so the time since then is measured and
    # shown as a lower bound; before, it was unknown
    assert rate.value == 0.0 and rate.coverage == "partial"
    assert rate.unknown_reasons == ["before_recording"]
    coverage = {entry.measure: entry for entry in snapshot.recorded_coverage}
    assert not coverage["rate_limit_windows"].covered


@pytest.mark.invariant
async def test_a_campaign_without_a_recording_marker_is_unknown_not_zero(db, world):
    campaign = await _campaign(db, world, recording=None)
    rate = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))[
        "rate_limited_seconds"]
    assert rate.value is None and rate.coverage == "unavailable"
    assert "recording_not_installed" in rate.unknown_reasons


@pytest.mark.invariant
@pytest.mark.parametrize("later_disposition", [
    "deferred", "superseded", "merged", "merged_closed", "closed", "active", "other_selector", "before_return", "unreadable",
    "unreadable_mixed", "after_cutoff_read", "same_item",
])
async def test_the_latest_departure_counts_once_per_issue(db, world, later_disposition):
    campaign = await _campaign(db, world)
    await _stopped(db, world.items[("a1", 1)], "deferred", T0 + timedelta(days=1), target_milestone="v4.5")
    original = await db.get(GithubWorkItem, world.items[("a1", 1)])
    if later_disposition == "same_item":
        original.created_at = T0 + timedelta(days=2)
        returned = original
    else:
        original.milestone_replaced_at = T0 + timedelta(days=2)
        await db.flush()
        returned = GithubWorkItem(scope_id=world.scopes["a1"], issue_number=1, issue_title="Issue 1",
                                  issue_url="https://x/a1/1", github_updated_at=T0 + timedelta(days=2),
                                  created_at=T0 + timedelta(days=2))
        db.add(returned)
    await db.flush()
    later = T0 + timedelta(days=3)
    if later_disposition == "deferred":
        await _stopped(db, returned.id, "deferred", later, target_milestone="v4.6")
    elif later_disposition == "superseded":
        await _stopped(db, returned.id, "superseded", later, superseding_pr_number=77)
    elif later_disposition in {"merged", "merged_closed"}:
        await _deliver(db, returned.id, later)
    elif later_disposition == "closed":
        await _close_undelivered(db, returned.id, later)
    elif later_disposition == "unreadable_mixed":
        await _stopped(db, world.items[("a2", 3)], "deferred", later, target_milestone="v4.6")
    client = _client(broken={"a1"}) if later_disposition.startswith("unreadable") else _client()
    if later_disposition == "other_selector":
        client.labelled["a1"] = [issue for issue in client.labelled["a1"] if issue["number"] != 1]
    elif later_disposition in {"merged_closed", "closed"}:
        returned_issue = next(issue for issue in client.labelled["a1"] if issue["number"] == 1)
        returned_issue["state"] = "closed"
        if later_disposition == "closed":
            returned_issue["state_reason"] = "not_planned"
    cutoff = T0 + timedelta(hours=36) if later_disposition == "before_return" else AS_OF
    observed = AS_OF + timedelta(days=1) if later_disposition == "after_cutoff_read" else cutoff
    snapshot = await snapshots.build_snapshot(db, campaign, client, as_of=cutoff, observed_at=observed, cached=False)
    by_name = _measures(snapshot)
    deferred = by_name["deferred"]
    if later_disposition in {"unreadable", "after_cutoff_read"}:
        assert (deferred.value, deferred.sample_count, deferred.coverage, deferred.unknown_count) == (
            None, 0, "unavailable", 1)
        assert deferred.unknown_reasons == ["readmission_selector_unavailable"]
    elif later_disposition == "unreadable_mixed":
        assert (deferred.value, deferred.sample_count, deferred.coverage, deferred.unknown_count) == (1, 1, "partial", 1)
        assert deferred.unknown_reasons == ["readmission_selector_unavailable"]
    else:
        expected = int(later_disposition in {"deferred", "other_selector", "before_return", "same_item"})
        assert (deferred.value, deferred.sample_count, deferred.coverage) == (expected, expected, "full")
    if later_disposition == "active":
        assert (by_name["issues_in_scope"].value, by_name["merged"].value) == (2, 1)
    if later_disposition in {"merged", "merged_closed"}:
        assert (by_name["issues_in_scope"].value, by_name["merged"].value) == (2, 2)
    if later_disposition == "closed":
        assert (by_name["issues_in_scope"].value, by_name["closed_without_delivery"].value) == (1, 2)


# The cache
@pytest.mark.invariant
async def test_a_live_read_is_served_from_the_cache_while_its_records_are_unchanged(tmp_path, monkeypatch):
    # Scenario: a poll within the cache lifetime, then another team's audit event, each on its own database (was
    # test_a_poll_within_the_lifetime_is_served_from_the_cache and
    # test_another_teams_audit_event_leaves_a_live_read_cached).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_poll_within_the_lifetime_is_served_from_the_cache, {}),
        (_case_another_teams_audit_event_leaves_a_live_read_cached, {})])


async def _case_a_poll_within_the_lifetime_is_served_from_the_cache(db, world):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert await snapshots.build_snapshot(db, campaign, _client(broken={"a1", "a2"}), as_of=AS_OF) is first


@pytest.mark.invariant
async def test_a_change_the_snapshot_reads_misses_the_cache(tmp_path, monkeypatch):
    # Scenario: a new departure, rate-limit window, work item or campaign start; a start changed without an event; a
    # newly watched repository; a status change at an unchanged timestamp; a legacy merge time set later; and the
    # factory-evidence changes; each on its own database (was test_a_new_record_invalidates_the_cache[4 cases],
    # test_a_changed_campaign_start_misses_the_cache_without_any_event,
    # test_a_newly_watched_repository_misses_the_cache,
    # test_a_status_change_at_an_unchanged_timestamp_misses_the_cache,
    # test_a_legacy_merge_time_set_later_misses_the_cache and test_factory_evidence_changes_miss_the_snapshot_cache).
    await _run_cases(tmp_path, monkeypatch, [
        *[(_case_a_new_record_invalidates_the_cache, {"record": record})
          for record in ["departure", "rate_limit_window", "work_item", "campaign_start"]],
        (_case_a_changed_campaign_start_misses_the_cache_without_any_event, {}),
        (_case_a_newly_watched_repository_misses_the_cache, {}),
        (_case_a_status_change_at_an_unchanged_timestamp_misses_the_cache, {}),
        (_case_a_legacy_merge_time_set_later_misses_the_cache, {}),
        (_case_factory_evidence_changes_miss_the_snapshot_cache, {})])


async def _case_a_new_record_invalidates_the_cache(db, world, record):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    if record == "departure":
        await _stopped(db, world.items[("a1", 1)], "deferred", T0 + timedelta(days=1), target_milestone="v4.5")
    elif record == "rate_limit_window":
        db.add(GithubRateLimitWindow(source="core", window_reset_at=T0 + timedelta(days=1, hours=1),
                                     reset_at=T0 + timedelta(days=1, hours=1), started_at=T0 + timedelta(days=1)))
        await db.commit()
    elif record == "work_item":
        item = await db.get(GithubWorkItem, world.items[("a2", 3)])
        item.dispatch_status = "merged"
        item.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await db.commit()
        await _deliver(db, item.id, T0 + timedelta(days=2))
    else:
        await campaigns.adjust_start(db, world.team, started_at=T0 - timedelta(days=1), expected_started_at=T0,
                                     actor=OPERATOR)
        campaign = await campaigns.current(db, world.team)
    second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert second is not first and second != first


@pytest.mark.invariant
async def test_the_cache_expires_after_its_lifetime(db, world, monkeypatch):
    campaign = await _campaign(db, world)
    now = [1000.0]
    monkeypatch.setattr(snapshots, "_clock", lambda: now[0])
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    now[0] += snapshots.CACHE_SECONDS - 1
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is first
    now[0] += 2
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is not first


# #1565: a live read is served from the cache while this team's records are unchanged, and concurrent live reads share
# one build
async def _case_another_teams_audit_event_leaves_a_live_read_cached(db, world):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client())
    await audit.record_event(db, event_kind="owner_status_report", source="test",
                             occurred_at=datetime.now(UTC).replace(tzinfo=None), actor=SYSTEM,
                             action_outcome="rejected")  # no team, scope or item of this campaign
    await db.commit()
    assert await snapshots.build_snapshot(db, campaign, _client()) is first


@pytest.mark.invariant
async def test_concurrent_live_reads_of_one_campaign_share_one_build(db, world, monkeypatch):
    campaign = await _campaign(db, world)
    builds, release = [], asyncio.Event()
    real_build = snapshots._build

    async def slow_build(*args, **kwargs):
        builds.append(1)
        await release.wait()
        return await real_build(*args, **kwargs)
    monkeypatch.setattr(snapshots, "_build", slow_build)

    async def fingerprint(*_args, **_kwargs):  # the second read must not touch the shared test session meanwhile
        return ("records",)
    monkeypatch.setattr(snapshots, "_fingerprint", fingerprint)
    first = asyncio.ensure_future(snapshots.build_snapshot(db, campaign, _client()))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(snapshots.build_snapshot(db, campaign, _client()))
    await asyncio.sleep(0)
    release.set()
    one, two = await asyncio.gather(first, second)
    assert builds == [1] and one is two


@pytest.mark.invariant
async def test_a_cancelled_build_lets_a_waiting_read_build_itself(db, world, monkeypatch):
    # V2 review (PR #1566): the request that builds is cancelled; a read waiting for it builds instead of failing
    campaign = await _campaign(db, world)
    builds, gate = [], asyncio.Event()
    real_build = snapshots._build

    async def build(*args, **kwargs):
        builds.append(1)
        if len(builds) == 1:
            await gate.wait()  # the first build never finishes: its request is cancelled
        return await real_build(*args, **kwargs)
    monkeypatch.setattr(snapshots, "_build", build)

    async def fingerprint(*_args, **_kwargs):
        return ("records",)
    monkeypatch.setattr(snapshots, "_fingerprint", fingerprint)
    first = asyncio.ensure_future(snapshots.build_snapshot(db, campaign, _client()))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(snapshots.build_snapshot(db, campaign, _client()))
    await asyncio.sleep(0)
    first.cancel()
    snapshot = await second
    assert snapshot is not None and len(builds) == 2
    assert first.cancelled()


@pytest.mark.invariant
async def test_a_failed_build_does_not_leave_later_reads_waiting(db, world, monkeypatch):
    campaign = await _campaign(db, world)

    async def failing(*_args, **_kwargs):
        raise RuntimeError("build failed")
    real_build = snapshots._build
    monkeypatch.setattr(snapshots, "_build", failing)
    with pytest.raises(RuntimeError):
        await snapshots.build_snapshot(db, campaign, _client())
    monkeypatch.setattr(snapshots, "_build", real_build)
    assert not snapshots._building  # the failed build is no longer waited on
    assert await snapshots.build_snapshot(db, campaign, _client()) is not None


# Frozen snapshots: append-only versions
async def _versions(db, campaign_id):
    return (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign_id)
                             .order_by(CampaignSnapshot.version))).all()


@pytest.mark.invariant
async def test_each_freeze_or_recompute_creates_a_new_version_and_leaves_earlier_ones_unchanged(db, world):
    campaign = await _campaign(db, world)
    first = await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    stored = (await _versions(db, campaign.id))[0].payload
    await _stopped(db, world.items[("a1", 1)], "deferred", T0 + timedelta(days=1), target_milestone="v4.5")
    second = await snapshots.recompute(db, campaign, _client(), actor=OPERATOR, as_of=AS_OF)
    rows = await _versions(db, campaign.id)
    assert [(row.version, row.calculation_version) for row in rows] == [
        (1, snapshots.CALCULATION_VERSION), (2, snapshots.CALCULATION_VERSION)]
    assert rows[0].payload == stored == first.model_dump(mode="json")
    assert rows[1].payload == second.model_dump(mode="json") != stored
    assert (await snapshots.latest(db, campaign.id)).version == 2


@pytest.mark.invariant
async def test_only_the_director_recomputes_a_frozen_snapshot(tmp_path, monkeypatch):
    # Scenario: a member, the system and the Supervisor each try to recompute, each on its own database (was 3
    # parametrized cases).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_only_the_director_recomputes_a_frozen_snapshot, {"actor": actor}) for actor in [
            audit.derive_actor(actor_kind="member", member_id=61), SYSTEM,
            audit.derive_actor(actor_kind="external_actor", external_actor_id=6)]])


async def _case_only_the_director_recomputes_a_frozen_snapshot(db, world, actor):
    campaign = await _campaign(db, world)
    await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    with pytest.raises(campaigns.CampaignError) as refused:
        await snapshots.recompute(db, campaign, _client(), actor=actor, as_of=AS_OF)
    assert refused.value.code == "campaign_recompute_director_only"
    assert [row.version for row in await _versions(db, campaign.id)] == [1]


@pytest.mark.invariant
async def test_a_recompute_needs_a_frozen_snapshot(db, world):
    campaign = await _campaign(db, world)
    with pytest.raises(campaigns.CampaignError) as refused:
        await snapshots.recompute(db, campaign, _client(), actor=OPERATOR, as_of=AS_OF)
    assert refused.value.code == "campaign_snapshot_not_frozen"
    assert await _versions(db, campaign.id) == []


@pytest.mark.invariant
async def test_a_frozen_snapshot_records_who_made_it(db, world):
    campaign = await _campaign(db, world)
    await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    await snapshots.recompute(db, campaign, _client(), actor=OPERATOR, as_of=AS_OF)
    assert [row.created_by for row in await _versions(db, campaign.id)] == ["system", "operator"]


@pytest.mark.invariant
async def test_the_snapshot_table_is_created_on_upgrade_and_keeps_existing_rows(db, world):
    """A database from before #1244 gains the table at start; the campaign and its records stay."""
    campaign = await _campaign(db, world)
    await db.execute(text("DROP TABLE campaign_snapshots"))
    await db.commit()
    await db.run_sync(lambda session: Base.metadata.create_all(session.connection()))
    await db.commit()
    await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    assert [row.version for row in await _versions(db, campaign.id)] == [1]
    assert (await campaigns.current(db, world.team)).id == campaign.id


@pytest.mark.invariant
async def test_the_metrics_window_samples_keep_no_calculation_version(db, world):
    window = await build_metrics_window(db, window_start=T0, window_end=AS_OF)
    assert window.metrics and all(sample.calculation_version is None for sample in window.metrics)


async def _case_a_changed_campaign_start_misses_the_cache_without_any_event(db, world):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    await db.execute(text("UPDATE campaigns SET started_at = :start WHERE id = :id"),
                     {"start": T0 - timedelta(days=3), "id": campaign.id})
    await db.commit()
    await db.refresh(campaign)
    second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert second is not first and second.started_at == T0 - timedelta(days=3)


@pytest.mark.invariant
async def test_a_superseded_issue_is_not_deferred(db, world):
    campaign = await _campaign(db, world)
    await _stopped(db, world.items[("a1", 1)], "superseded", T0 + timedelta(days=1), superseding_pr_number=77)
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["deferred"].value, by_name["issues_in_scope"].value) == (0, 1)


@pytest.mark.invariant
@pytest.mark.parametrize("boundary", ["another_team_attribution", "replacement_team_race"])
async def test_another_teams_fact_never_counts_here(tmp_path, monkeypatch, boundary):
    # Scenario: [another_team_attribution] another team's delivery of the same issue, and a fact naming another team
    # read through a live item; [replacement_team_race] a replacement team during the read with a legacy auto-merge or a
    # keyless row. Each variant on its own database and patches (was
    # test_another_teams_delivery_of_the_same_issue_is_not_merged_here,
    # test_a_fact_that_names_another_team_never_counts_here_through_a_live_item and
    # test_a_replacement_team_during_the_read_never_adds_to_the_old_campaign[2 cases]).
    await _run_cases(tmp_path, monkeypatch, {
        "another_team_attribution": [
            (_case_another_teams_delivery_of_the_same_issue_is_not_merged_here, {}),
            (_case_a_fact_that_names_another_team_never_counts_here_through_a_live_item, {})],
        "replacement_team_race": [
            (_case_a_replacement_team_during_the_read_never_adds_to_the_old_campaign, {"evidence": evidence})
            for evidence in ["legacy_auto_merge", "keyless_row"]],
    }[boundary])


async def _case_another_teams_delivery_of_the_same_issue_is_not_merged_here(db, world):
    """Team B watches o/a2 too and delivered #3 there; for team A's campaign, a2#3 stays closed without delivery."""
    from app.models.database import TeamGithubScope

    campaign = await _campaign(db, world)
    scope = TeamGithubScope(preset_id=world.other, repo_owner="o", repo_name="a2", repo_path="/private/b-a2")
    db.add(scope)
    await db.flush()
    other = GithubWorkItem(scope_id=scope.id, issue_number=3, issue_title="Issue 3", issue_url="https://x/a2/3",
                           github_updated_at=T0, dispatch_status="pending")
    db.add(other)
    await db.commit()
    await _deliver(db, other.id, T0 + timedelta(days=1))
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)


# V1 review 6079984028
CUTOFF = T0 + timedelta(days=5)


@pytest.mark.invariant
async def test_a_fact_before_the_cutoff_counts(tmp_path, monkeypatch):
    # Scenario: a departure, a delivery, a legacy automatic merge and a recorded non-delivery an hour before the cutoff,
    # each on its own database (was the [before] cases of test_a_departure_counts_only_up_to_the_cutoff,
    # test_a_delivery_counts_only_up_to_the_cutoff, test_a_legacy_auto_merge_without_a_delivery_row_counts_as_merged
    # and test_a_recorded_non_delivery_counts_only_up_to_the_cutoff).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_departure_counts_only_up_to_the_cutoff, {"hours": -1, "deferred": 1, "in_scope": 1}),
        (_case_a_delivery_counts_only_up_to_the_cutoff, {"hours": -1, "merged": 2}),
        (_case_a_legacy_auto_merge_without_a_delivery_row_counts_as_merged, {"hours": -1, "merged": 2}),
        (_case_a_recorded_non_delivery_counts_only_up_to_the_cutoff, {"hours": -1, "undelivered": 1})])


@pytest.mark.invariant
async def test_a_fact_after_the_cutoff_is_never_counted_as_known(tmp_path, monkeypatch):
    # Scenario: the same four facts an hour after the cutoff, each on its own database, each keeping its unknown reason
    # or unknown count (was the [after] cases of the same four tests).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_departure_counts_only_up_to_the_cutoff, {"hours": 1, "deferred": 0, "in_scope": None}),
        (_case_a_delivery_counts_only_up_to_the_cutoff, {"hours": 1, "merged": None}),
        (_case_a_legacy_auto_merge_without_a_delivery_row_counts_as_merged, {"hours": 1, "merged": None}),
        (_case_a_recorded_non_delivery_counts_only_up_to_the_cutoff, {"hours": 1, "undelivered": None})])


async def _case_a_departure_counts_only_up_to_the_cutoff(db, world, hours, deferred, in_scope):
    campaign = await _campaign(db, world)
    await _stopped(db, world.items[("a1", 1)], "deferred", CUTOFF + timedelta(hours=hours), target_milestone="v4.5")
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=CUTOFF, cached=False))
    assert by_name["deferred"].value == deferred
    assert by_name["issues_in_scope"].value == in_scope  # membership after a later departure is indeterminate
    if in_scope is None:
        assert "departure_after_cutoff" in by_name["issues_in_scope"].unknown_reasons


async def _case_a_delivery_counts_only_up_to_the_cutoff(db, world, hours, merged):
    campaign = await _campaign(db, world)
    await _deliver(db, world.items[("a2", 3)], CUTOFF + timedelta(hours=hours))
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=CUTOFF, cached=False))
    assert by_name["merged"].value == merged
    if merged is None:
        assert "delivery_after_cutoff" in by_name["merged"].unknown_reasons
    else:
        assert by_name["closed_without_delivery"].value == 0


@pytest.mark.invariant
async def test_a_membership_read_after_the_cutoff_is_unknown(db, world):
    campaign = await _campaign(db, world)
    snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=CUTOFF,
                                              observed_at=CUTOFF + timedelta(minutes=1), cached=False)
    for name in ("issues_in_scope", "merged", "closed_without_delivery"):
        sample = _measures(snapshot)[name]
        assert sample.value is None and "membership_read_after_cutoff" in sample.unknown_reasons
    assert _measures(snapshot)["deferred"].value == 0  # recorded facts stay known


async def _case_a_newly_watched_repository_misses_the_cache(db, world):
    from app.models.database import TeamGithubScope

    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    db.add(TeamGithubScope(preset_id=world.team, repo_owner="o", repo_name="a3", repo_path="/private/a3"))
    await db.commit()
    client = _client()
    client.labelled["a3"] = [_issue("a3", 4)]
    second = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF)
    assert (_measures(first)["issues_in_scope"].value, _measures(second)["issues_in_scope"].value) == (2, 3)


async def _case_a_status_change_at_an_unchanged_timestamp_misses_the_cache(db, world):
    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    latest = await db.scalar(select(func.max(GithubWorkItem.updated_at)))
    await db.execute(text("UPDATE github_work_items SET dispatch_status = 'cancelled', updated_at = :at"
                          " WHERE id = :id"), {"at": latest, "id": world.items[("a1", 1)]})
    await db.commit()
    second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert second is not first


@pytest.mark.invariant
async def test_a_cache_hit_reports_rate_limit_coverage_that_became_incomplete(db, world, monkeypatch):
    from app.services.github_rate_limit_history import GithubRateLimitHistory

    campaign = await _campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert (_measures(first)["rate_limited_seconds"].value, _measures(first)["rate_limited_seconds"].coverage) == (
        0.0, "full")
    writer = GithubRateLimitHistory(None)
    monkeypatch.setattr(writer, "_ensure_task", lambda: None)  # the window stays awaiting persistence
    writer.observe("core", T0 + timedelta(days=1), T0 + timedelta(days=1, hours=1))
    _active_writers[db.bind] = writer
    try:
        second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    finally:
        _active_writers.pop(db.bind, None)
    rate = _measures(second)["rate_limited_seconds"]
    assert rate.value is None and rate.coverage == "partial"
    assert second.friction.rate_limited_time == rate


@pytest.mark.parametrize("late, seconds, reasons, coverage", [
    (True, 120.0, ["before_recording"], "partial"),
    (True, None, ["before_recording", "rate_limit_history_incomplete"], "unavailable"),
    (False, 120.0, [], "full"),
    (False, None, ["rate_limit_history_incomplete"], "partial"),
])
async def test_the_rate_limit_time_is_read_once_from_the_recording_or_the_campaign_start(
        monkeypatch, late, seconds, reasons, coverage):
    """#1946: one read of the rate-limit time, from the recording start when recording began inside the campaign,
    else from the campaign start, with each case's own reasons and coverage."""
    asked = []

    async def rate_limit_time(session, since, until):
        asked.append(since)
        return SimpleNamespace(seconds=seconds, sample_count=3)

    monkeypatch.setattr(snapshots, "campaign_rate_limit_time", rate_limit_time)
    recording = T0 + timedelta(days=2) if late else T0 - timedelta(days=1)
    entry = SimpleNamespace(measure="rate_limit_windows", started_at=recording, covered=not late,
                            reason=snapshots.BEFORE_RECORDING if late else None)
    sample = await snapshots._rate_limited(None, [entry], T0, AS_OF)
    assert asked == [(recording if late else T0).replace(tzinfo=UTC)]
    assert (sample.value, sample.sample_count, sample.unknown_reasons, sample.coverage) == (seconds, 3, reasons, coverage)


@pytest.mark.invariant
async def test_a_frozen_snapshot_is_never_rewritten(tmp_path, monkeypatch):
    # Scenario: a repeated finish, then two simultaneous first finishes on a second session of that variant's own file,
    # each on its own database (was test_a_repeated_finish_returns_the_first_frozen_version and
    # test_two_simultaneous_first_finishes_both_return_version_one).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_repeated_finish_returns_the_first_frozen_version, {}),
        (_case_two_simultaneous_first_finishes_both_return_version_one, {})])


async def _case_a_repeated_finish_returns_the_first_frozen_version(db, world):
    campaign = await _campaign(db, world)
    first = await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    await _stopped(db, world.items[("a1", 1)], "deferred", T0 + timedelta(days=1), target_milestone="v4.5")
    again = await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF + timedelta(minutes=5))
    assert again == first
    assert [row.version for row in await _versions(db, campaign.id)] == [1]


async def _second_session(tmp_path):
    from sqlalchemy import event as sa_event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'campaigns.db'}")

    def pragmas(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")

    sa_event.listen(engine.sync_engine, "connect", pragmas)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _case_two_simultaneous_first_finishes_both_return_version_one(db, world, tmp_path):
    import asyncio

    campaign = await _campaign(db, world)
    engine, maker = await _second_session(tmp_path)

    async def finish():
        async with maker() as session:
            own = await campaigns.current(session, world.team)
            return await freeze_snapshot(session, own, _client(), actor=SYSTEM, as_of=AS_OF)

    try:
        results = await asyncio.gather(finish(), finish())
    finally:
        await engine.dispose()
    assert results[0] == results[1]
    assert [row.version for row in await _versions(db, campaign.id)] == [1]


@pytest.mark.invariant
async def test_two_concurrent_director_recomputes_keep_every_version(db, world, tmp_path):
    import asyncio

    campaign = await _campaign(db, world)
    await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=AS_OF)
    campaign_id = campaign.id
    engine, maker = await _second_session(tmp_path)

    async def recompute():
        async with maker() as session:
            own = await campaigns.current(session, world.team)
            return await snapshots.recompute(session, own, _client(), actor=OPERATOR, as_of=AS_OF)

    try:
        await asyncio.gather(recompute(), recompute())
    finally:
        await engine.dispose()
    db.expire_all()
    assert [row.version for row in await _versions(db, campaign_id)] == [1, 2, 3]


@pytest.mark.invariant
async def test_a_recorded_non_delivery_is_not_merged(db, world):
    campaign = await _campaign(db, world)
    await audit.record_delivery_fact(
        db, item_id=world.items[("a2", 3)], delivery_outcome="closed_without_delivery", completion_kind="closed",
        fact_source="github_issue_closed", fact_time=T0 + timedelta(days=2), artifact="issue:3",
        attempt=f"item:{world.items[('a2', 3)]}:launch:None:revision:None")
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)


# V1 review 6080664549 (findings 1, 2 and 4; finding 3 is #1395)
@pytest.mark.invariant
async def test_a_recompute_reads_membership_after_the_cutoff_as_unknown(db, world):
    """GitHub's membership today says nothing about an earlier cutoff: the normal recompute entry point is unknown."""
    campaign = await _campaign(db, world)
    first = await freeze_snapshot(db, campaign, _client(), actor=SYSTEM, as_of=CUTOFF)
    assert _measures(first)["issues_in_scope"].value == 2
    later = _client()
    later.labelled["a2"].append(_issue("a2", 6))  # an issue added after the finish
    for observed_at in (None, CUTOFF + timedelta(days=1)):  # the real read time, by default or supplied
        again = await snapshots.recompute(db, campaign, later, actor=OPERATOR, as_of=CUTOFF, observed_at=observed_at)
        in_scope = _measures(again)["issues_in_scope"]
        assert in_scope.value is None and "membership_read_after_cutoff" in in_scope.unknown_reasons


@pytest.mark.invariant
async def test_an_overlapping_refresh_never_replaces_a_newer_cutoffs_entry(db, world, monkeypatch):
    campaign = await _campaign(db, world)
    older, newer = T0 + timedelta(days=2), T0 + timedelta(days=4)
    await snapshots.build_snapshot(db, campaign, _client(), as_of=older)
    real, interleaved = snapshots._rate_limited, []

    async def rate_limited_while_the_newer_read_lands(db_, coverage, started, as_of):
        sample = await real(db_, coverage, started, as_of)
        if not interleaved and as_of == older:
            interleaved.append(as_of)
            await snapshots.build_snapshot(db, campaign, _client(), as_of=newer)  # populates the newer entry
            return sample.model_copy(update={"value": None, "unknown_reasons": ["changed"]})  # forces a replace
        return sample

    monkeypatch.setattr(snapshots, "_rate_limited", rate_limited_while_the_newer_read_lands)
    refreshed = await snapshots.build_snapshot(db, campaign, _client(), as_of=older)
    assert interleaved and refreshed.as_of == older  # the caller gets its own refreshed result
    assert snapshots._cache[campaign.id][2].as_of == newer  # the newer read's entry stays
    monkeypatch.setattr(snapshots, "_rate_limited", real)
    assert (await snapshots.build_snapshot(db, campaign, _client(), as_of=newer)).as_of == newer


@pytest.mark.invariant
async def test_a_retired_team_without_repositories_does_not_keep_a_cached_zero(db, world):
    from app.models.database import AgentTeamPreset

    team = AgentTeamPreset(name="No repositories")
    db.add(team)
    await db.commit()
    campaign = await campaigns.start(db, team.id, "label:v4.4", started_at=T0, actor=OPERATOR)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert _measures(first)["issues_in_scope"].value == 0
    await db.execute(text("DELETE FROM agent_team_presets WHERE id = :id"), {"id": team.id})
    await db.commit()
    second = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF))["issues_in_scope"]
    assert second.value is None and "team_retired" in second.unknown_reasons


# #1395: missing delivery history reads as unknown, never as a non-delivery (V1 review 6080664549, finding 3)
async def _delete_item(db, item_id):
    await db.delete(await db.get(GithubWorkItem, item_id))
    await db.commit()


@pytest.mark.invariant
async def test_a_degraded_merge_link_is_still_placed(tmp_path, monkeypatch):
    # Scenario: a deleted item's recorded merge with its scope kept or its scope link gone, an upgraded row without its
    # identity read through its live item, an upgraded row whose item is gone placed by its live scope, a repository
    # owner in another capitalization, and a deleted scope's merge placed by its surviving team reference, each on its
    # own database (was test_a_deleted_items_recorded_merge_still_counts_as_merged[2 cases],
    # test_an_upgraded_delivery_row_without_its_identity_is_read_through_its_live_item,
    # test_an_upgraded_row_whose_item_is_gone_is_placed_by_its_live_scope,
    # test_a_repository_owner_is_matched_whatever_its_capitalization and
    # test_a_deleted_scopes_merge_is_placed_by_its_surviving_team_reference).
    await _run_cases(tmp_path, monkeypatch, [
        *[(_case_a_deleted_items_recorded_merge_still_counts_as_merged, {"scope_link": scope_link})
          for scope_link in [True, False]],
        (_case_an_upgraded_delivery_row_without_its_identity_is_read_through_its_live_item, {}),
        (_case_an_upgraded_row_whose_item_is_gone_is_placed_by_its_live_scope, {}),
        (_case_a_repository_owner_is_matched_whatever_its_capitalization, {}),
        (_case_a_deleted_scopes_merge_is_placed_by_its_surviving_team_reference, {})])


async def _case_a_deleted_items_recorded_merge_still_counts_as_merged(db, world, scope_link):
    campaign = await _campaign(db, world)
    await _delete_item(db, world.items[("a1", 2)])
    if not scope_link:  # the team key alone places it
        await db.execute(text("UPDATE factory_audit_events SET scope_id = NULL WHERE event_kind = 'delivery_evidence'"))
        await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)
    assert (by_name["merged"].unknown_count, by_name["merged"].coverage) == (0, "full")


async def _case_a_legacy_auto_merge_without_a_delivery_row_counts_as_merged(db, world, hours, merged):
    campaign = await _campaign(db, world, undelivered=False)
    item = await db.get(GithubWorkItem, world.items[("a2", 3)])
    item.auto_merged_at = CUTOFF + timedelta(hours=hours)
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=CUTOFF, cached=False))
    assert by_name["merged"].value == merged
    if merged is None:
        assert "delivery_after_cutoff" in by_name["merged"].unknown_reasons
    else:
        assert (by_name["closed_without_delivery"].value, by_name["merged"].unknown_count) == (0, 0)


@pytest.mark.invariant
@pytest.mark.parametrize("boundary", ["known_zero_non_delivery", "known_merge_kept"])
async def test_closed_issues_without_delivery_are_excluded(tmp_path, monkeypatch, boundary):
    # Missing non-delivery records do not make a closed issue part of the progress denominator.
    await _run_cases(tmp_path, monkeypatch, {
        "known_zero_non_delivery": [
            (_case_a_closed_issue_with_no_recorded_delivery_is_excluded, {}),
            (_case_a_recorded_unknown_outcome_does_not_inflate_progress, {})],
        "known_merge_kept": [
            (_case_a_non_delivery_that_cannot_be_placed_does_not_hide_the_merges, {}),
            (_case_a_reopened_issues_known_merge_is_kept_beside_an_excluded_closed_issue, {})],
    }[boundary])


async def _case_a_closed_issue_with_no_recorded_delivery_is_excluded(db, world):
    campaign = await _campaign(db, world, undelivered=False)
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    for name, known in (("merged", 1), ("closed_without_delivery", 1)):
        sample = by_name[name]
        assert (sample.value, sample.unknown_count, sample.coverage) == (known, 0, "full")
    assert by_name["issues_in_scope"].value == 2


@pytest.mark.invariant
async def test_closed_issues_with_no_remaining_delivery_evidence_do_not_inflate_progress(db, world):
    campaign = await _campaign(db, world, undelivered=False)
    await _delete_item(db, world.items[("a1", 2)])
    # Nothing left places the merge: no team key, and neither its item, its scope nor its team reference survives.
    await db.execute(text("UPDATE factory_audit_events SET team_context_key = NULL, scope_id = NULL, "
                          "team_preset_id = NULL WHERE event_kind = 'delivery_evidence'"))
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    for name, known in (("merged", 0), ("closed_without_delivery", 2), ("issues_in_scope", 1)):
        assert (by_name[name].value, by_name[name].unknown_count, by_name[name].coverage) == (known, 0, "full")


async def _case_a_recorded_non_delivery_counts_only_up_to_the_cutoff(db, world, hours, undelivered):
    campaign = await _campaign(db, world, undelivered=False)
    await _close_undelivered(db, world.items[("a2", 3)], CUTOFF + timedelta(hours=hours))
    snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=CUTOFF, cached=False)
    by_name = _measures(snapshot)
    # GitHub already showed the issue closed at the cutoff. The later audit
    # record cannot repair the coverage of the historical PR statistics.
    assert (by_name["closed_without_delivery"].value, by_name["closed_without_delivery"].unknown_count) == (1, 0)
    assert ("delivery_history_missing" in snapshot.size.unknown_reasons) == (undelivered is None)


def _strip(*fields):
    """An upgraded database: the delivery rows recorded before an identity field was snapshotted lack it."""
    return text("UPDATE factory_audit_events SET context_snapshot = json_remove(context_snapshot, "
                + ", ".join(f"'$.{field}'" for field in fields) + ") WHERE event_kind = 'delivery_evidence'")


async def _case_an_upgraded_delivery_row_without_its_identity_is_read_through_its_live_item(db, world):
    campaign = await _campaign(db, world)
    await db.execute(_strip("issue_number", "repo_owner", "repo_name"))
    await db.execute(text("UPDATE factory_audit_events SET team_context_key = NULL, scope_id = NULL, "
                          "team_preset_id = NULL WHERE event_kind = 'delivery_evidence'"))  # the live item alone
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)
    assert by_name["merged"].unknown_count == 0


@pytest.mark.invariant
async def test_an_upgraded_delivery_row_whose_item_is_gone_leaves_the_closed_issues_unknown(db, world):
    """Its merge can't be placed: it may be any closed issue's, so none of them is known to be undelivered."""
    campaign = await _campaign(db, world)
    await db.execute(_strip("issue_number", "repo_owner", "repo_name"))
    await db.commit()
    await _delete_item(db, world.items[("a1", 2)])
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    for name in ("merged", "closed_without_delivery"):
        assert (by_name[name].value, by_name[name].unknown_count) == (None, 2)
        assert by_name[name].unknown_reasons == ["delivery_identity_unknown"]


async def _case_a_recorded_unknown_outcome_does_not_inflate_progress(db, world):
    campaign = await _campaign(db, world, undelivered=False)
    await audit.record_delivery_fact(
        db, item_id=world.items[("a2", 3)], delivery_outcome="unknown", completion_kind="unknown",
        fact_source="github_issue_closed", fact_time=T0 + timedelta(days=2), artifact="issue:3",
        attempt=f"item:{world.items[('a2', 3)]}:launch:None:revision:None")
    await db.commit()
    sample = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))[
        "closed_without_delivery"]
    assert (sample.value, sample.unknown_count, sample.unknown_reasons) == (1, 0, [])


async def _case_a_non_delivery_that_cannot_be_placed_does_not_hide_the_merges(db, world):
    """An unplaced non-delivery does not change the count obtained from issue states."""
    campaign = await _campaign(db, world)
    await db.execute(text("UPDATE factory_audit_events SET context_snapshot = json_remove(context_snapshot, "
                          "'$.issue_number') WHERE delivery_outcome = 'closed_without_delivery'"))
    await db.commit()
    await _delete_item(db, world.items[("a2", 3)])
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["merged"].unknown_count) == (1, 0)
    assert (by_name["closed_without_delivery"].value, by_name["issues_in_scope"].value) == (1, 2)



# V1 review 6085711218
async def _case_an_upgraded_row_whose_item_is_gone_is_placed_by_its_live_scope(db, world):
    """No team key, the item deleted, but the row's scope is the team's own and its snapshot names the issue."""
    campaign = await _campaign(db, world)
    await _close_undelivered(db, world.items[("a1", 2)], T0 + timedelta(hours=12))  # before its merge
    await db.execute(text("UPDATE factory_audit_events SET team_context_key = NULL, team_preset_id = NULL "
                          "WHERE event_kind = 'delivery_evidence' AND delivery_outcome = 'delivered'"))  # scope alone
    await db.commit()
    await _delete_item(db, world.items[("a1", 2)])
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)
    assert by_name["merged"].unknown_count == 0


async def _case_a_repository_owner_is_matched_whatever_its_capitalization(db, world):
    from app.models.database import TeamGithubScope

    campaign = await _campaign(db, world)  # a1#2's merge is recorded under owner "o"
    scope = await db.get(TeamGithubScope, world.scopes["a1"])
    scope.repo_owner = "O"
    await db.commit()
    await _close_undelivered(db, world.items[("a1", 2)], T0 + timedelta(hours=12))  # recorded under "O"
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)
    assert by_name["merged"].unknown_count == 0


async def _case_a_reopened_issues_known_merge_is_kept_beside_an_excluded_closed_issue(db, world):
    campaign = await _campaign(db, world, undelivered=False)
    reopened = FakeGithub(labelled={"a1": [_issue("a1", 1), _issue("a1", 2)], "a2": [_issue("a2", 3, state="closed")]})
    by_name = _measures(await snapshots.build_snapshot(db, campaign, reopened, as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["merged"].unknown_count, by_name["merged"].coverage) == (1, 0, "full")
    assert (by_name["closed_without_delivery"].value, by_name["issues_in_scope"].value) == (1, 2)


async def _case_a_legacy_merge_time_set_later_misses_the_cache(db, world):
    campaign = await _campaign(db, world, undelivered=False)
    first = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF))
    assert (first["merged"].value, first["closed_without_delivery"].value) == (1, 1)
    await db.execute(text("UPDATE github_work_items SET auto_merged_at = :at WHERE id = :id"),
                     {"at": T0 + timedelta(days=2), "id": world.items[("a2", 3)]})
    await db.commit()
    again = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF))
    assert (again["merged"].value, again["merged"].unknown_count) == (2, 0)


# V1 review 6086115646
async def _case_a_deleted_scopes_merge_is_placed_by_its_surviving_team_reference(db, world):
    """No team key, the scope deleted with its items, and the team watching the repository again."""
    from app.models.database import TeamGithubScope

    campaign = await _campaign(db, world)
    await _close_undelivered(db, world.items[("a1", 2)], T0 + timedelta(hours=12))  # before its merge
    await db.execute(text("UPDATE factory_audit_events SET team_context_key = NULL "
                          "WHERE event_kind = 'delivery_evidence' AND delivery_outcome = 'delivered'"))
    await db.commit()
    await db.delete(await db.get(TeamGithubScope, world.scopes["a1"]))
    await db.commit()
    db.add(TeamGithubScope(preset_id=world.team, repo_owner="o", repo_name="a1", repo_path="/private/a1-again",
                           enabled=True))
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)
    assert by_name["merged"].unknown_count == 0


@pytest.mark.invariant
async def test_one_repository_watched_under_two_spellings_counts_each_issue_once(db, world):
    from app.models.database import TeamGithubScope

    campaign = await _campaign(db, world)
    db.add(TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="a1", repo_path="/private/a1-upper",
                           enabled=True))
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["issues_in_scope"].value, by_name["merged"].value, by_name["closed_without_delivery"].value) == (
        2, 1, 1)


async def _case_a_fact_that_names_another_team_never_counts_here_through_a_live_item(db, world):
    """The reconciliation writer keeps the original attempt's team key; the item and scope are this team's now."""
    campaign = await _campaign(db, world)
    other = await audit.context_key_for(db, "team", world.other)
    await db.commit()
    await _deliver(db, world.items[("a2", 3)], T0 + timedelta(days=2))
    await db.execute(text("UPDATE factory_audit_events SET team_context_key = :other WHERE event_kind = "
                          "'delivery_evidence' AND delivery_outcome = 'delivered' AND item_id = :item"),
                     {"other": other, "item": world.items[("a2", 3)]})
    await db.commit()
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)


# V1 review 6086713296
async def _case_a_replacement_team_during_the_read_never_adds_to_the_old_campaign(db, world, monkeypatch, evidence):
    """The team is retired and replaced under the same preset id after its membership was read: the replacement's
    merge of a2#3 (closed without delivery for the old team) must not count for the old campaign."""
    from app.models.database import FactoryContextKey

    campaign = await _campaign(db, world)
    read = campaigns.members

    async def replaced_during_the_read(db, campaign, client):
        membership = await read(db, campaign, client)
        await db.execute(text("UPDATE factory_context_keys SET retired_at = :at WHERE context_key = :key"),
                         {"at": AS_OF, "key": campaign.team_context_key})
        db.add(FactoryContextKey(key_kind="team", numeric_id=world.team, context_key="team:replacement"))
        if evidence == "legacy_auto_merge":
            await db.execute(text("UPDATE github_work_items SET auto_merged_at = :at WHERE id = :id"),
                             {"at": T0 + timedelta(days=3), "id": world.items[("a2", 3)]})
        else:  # a row with no team key that names the reused preset id
            await _deliver(db, world.items[("a2", 3)], T0 + timedelta(days=3))
            await db.execute(text("UPDATE factory_audit_events SET team_context_key = NULL, scope_id = NULL, "
                                  "item_id = NULL WHERE id = (SELECT max(id) FROM factory_audit_events)"))
        await db.commit()
        return membership

    monkeypatch.setattr(campaigns, "members", replaced_during_the_read)
    by_name = _measures(await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False))
    assert (by_name["merged"].value, by_name["closed_without_delivery"].value) == (1, 1)


# #1252: the issue count of each repository
@pytest.mark.invariant
async def test_a_snapshot_counts_the_issues_of_each_repository(db, world):
    campaign = await _campaign(db, world)
    snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    assert [(r.repo, r.issues, r.complete, r.reason) for r in snapshot.repositories] == [
        ("o/a1", 2, True, None), ("o/a2", 0, True, None)]
    assert sum(r.issues for r in snapshot.repositories) == _measures(snapshot)["issues_in_scope"].value


async def test_a_build_reads_the_pr_facts_and_the_coverage_marker_once_for_every_repository_row(db, world):
    """#1685: the team lifetime's PR facts and the forward-coverage marker are read once per build; the recorded PR
    facts, each repository row's merge times and the friction observations share them."""
    campaign = await _campaign(db, world)
    statements: list[tuple[str, str]] = []

    def record(conn, cursor, statement, parameters, *args):
        statements.append((statement, repr(parameters)))

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert [(row.repo, row.issues) for row in snapshot.repositories] == [("o/a1", 2), ("o/a2", 0)]
    pull_reads = [sql for sql, params in statements if "FROM factory_audit_events" in sql
                  and audit.PULL_FACTS_KIND in params and "event_kind != " not in sql]  # friction excludes them
    marker_reads = [sql for sql, _ in statements if "deck_compat_migrations" in sql and "sqlite_master" in sql]
    assert (len(pull_reads), len(marker_reads)) == (1, 1)


@pytest.mark.invariant
async def test_a_repository_that_could_not_be_read_has_an_unknown_count(db, world):
    campaign = await _campaign(db, world)
    snapshot = await snapshots.build_snapshot(db, campaign, _client(broken=("a2",)), as_of=AS_OF, cached=False)
    by_repo = {r.repo: r for r in snapshot.repositories}
    assert (by_repo["o/a1"].issues, by_repo["o/a1"].complete) == (2, True)
    assert (by_repo["o/a2"].issues, by_repo["o/a2"].complete) == (None, False) and by_repo["o/a2"].reason


@pytest.mark.invariant
async def test_a_snapshot_stored_before_repository_counts_still_reads(db, world):
    campaign = await _campaign(db, world)
    payload = (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)).model_dump(mode="json")
    del payload["repositories"]
    assert snapshots.Snapshot.model_validate(payload).repositories == []


@pytest.mark.invariant
async def test_the_cached_snapshot_is_read_without_building_one(db, world):
    campaign = await _campaign(db, world)
    assert snapshots.cached_snapshot(campaign.id) is None
    built = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert snapshots.cached_snapshot(campaign.id) == built


async def test_campaign_list_uses_only_cached_counts_for_its_current_selector(db, world):
    campaign = await _campaign(db, world)
    github = _client()
    github.labelled["a1"][0]["labels"].append({"name": "clients"})
    filters = {"team_id": world.team, "scope_id": None, "status": "all", "limit": 10, "cursor": None}
    await snapshots.build_snapshot(db, campaign, github, as_of=AS_OF)
    (before,) = (await campaign_list(db, **filters)).campaigns
    assert before.in_scope.value == 2 and before.source.kind == "live"

    corrected = "label:v4.4 -label:clients"
    await campaigns.adjust_selector(db, campaign.id, selector=corrected,
                                    expected_selector=campaign.selector, actor=OPERATOR)
    (pending,) = (await campaign_list(db, **filters)).campaigns
    assert pending.selector == corrected and pending.source is None
    assert pending.in_scope.value is None and all(repo.issues is None for repo in pending.repositories)

    await snapshots.build_snapshot(db, campaign, github, as_of=AS_OF)
    (after,) = (await campaign_list(db, **filters)).campaigns
    assert after.selector == corrected and after.in_scope.value == 1


@pytest.mark.invariant
async def test_a_cutoff_gap_leaves_every_repository_count_unknown_in_the_snapshot(db, world):
    campaign = await _campaign(db, world)
    snapshot = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, observed_at=AS_OF + timedelta(days=1), cached=False)
    assert [(r.issues, r.complete, r.cutoff_gaps) for r in snapshot.repositories] == [
        (None, True, ["membership_read_after_cutoff"])] * 2


async def _ci_campaign(db, world):
    db.add_all([CampaignUpgradeCoverage(id=1, started_at=T0),
                GithubCheckRunHistoryCoverage(id=1, started_at=T0),
                GithubMergeAttemptCoverage(id=1, started_at=T0)])
    await audit.install_forward_coverage(await db.connection(), installed_at=T0)
    for scope_id in world.scopes.values():
        scope = await db.get(TeamGithubScope, scope_id)
        scope.created_at = T0
    for (_, issue), item_id in world.items.items():
        item = await db.get(GithubWorkItem, item_id)
        item.pr_number = 100 + issue
        item.created_at = T0
    await db.commit()
    return await _campaign(db, world)


def _ci_run(world, run_id, *, repo="a1", pr=101, head="a" * 40, name="Compile", app="github-actions",
            required=True, outcome="success", queued=0, started=10, completed=30, observed=None, workflow=None):
    def at(seconds):
        return T0 + timedelta(seconds=seconds) if seconds is not None else None

    app_id = ACTIONS_APP_ID if app == "github-actions" else 404
    return GithubCheckRunHistory(
        repository=f"o/{repo}", check_run_id=run_id, scope_id=world.scopes[repo], pr_number=pr, head_sha=head,
        required=required, check_name=name, app_id=app_id, app_slug=app, conclusion=outcome, job_created_at=at(queued),
        started_at=at(started), completed_at=at(completed), observed_at=observed or at(completed or 1),
        workflow_path=workflow)


def _commit_status(world, status_id, state, at, *, required="required", head="a" * 40, context="Compile",
                   pr=101, observed=None):
    when = T0 + timedelta(seconds=at)
    return GithubCommitStatusHistory(
        repository="o/a1", scope_id=world.scopes["a1"], pr_number=pr, head_sha=head, status_id=status_id,
        required_state=required, context=context, state=state, created_at=when, updated_at=when,
        observed_at=observed or when,
    )


async def test_new_commit_status_evidence_invalidates_the_cache_and_adds_ci_duration(db, world):
    campaign = await _ci_campaign(db, world)
    db.add_all([
        _ci_run(world, 2),
        _commit_status(world, 1, "pending", 5),
    ])
    await db.commit()
    before = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert before.ci.required_checks[1].median_seconds.value is None
    assert before.ci.required_checks[1].median_seconds.unknown_count == 1
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is before
    stored = before.model_dump(mode="json")

    db.add_all([
        _commit_status(world, 2, "success", 29, required="unknown"),
        _commit_status(world, 2, "success", 29),
        _commit_status(world, 3, "pending", 15, pr=999),
    ])
    await db.commit()
    after = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    actions, status = after.ci.required_checks
    assert actions == before.ci.required_checks[0]
    assert (status.median_seconds.value, status.median_seconds.sample_count, status.median_seconds.source) == (
        24, 1, "github_commit_status_history")
    assert status.queue_seconds.value is None
    assert "ci_does_not_report_queue_time" in status.queue_seconds.unknown_reasons
    assert after.ci.observed_checks.value == 2
    assert snapshots.Snapshot.model_validate(stored).model_dump(mode="json") == stored


async def test_commit_statuses_with_unknown_requirements_or_missing_starts_stay_unknown(db, world):
    campaign = await _ci_campaign(db, world)
    db.add_all([
        _commit_status(world, 1, "success", 31, context="Required without pending"),
        _commit_status(world, 2, "pending", 5, context="Unknown requirement", required="unknown"),
        _commit_status(world, 3, "success", 15, context="Unknown requirement", required="unknown"),
        _commit_status(world, 4, "pending", 2, context="Required without pending", head="b" * 40),
        _commit_status(world, 5, "pending", 2, context="Required without pending",
                       observed=AS_OF + timedelta(seconds=1)),
    ])
    await db.commit()
    result = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    (required,) = result.ci.required_checks
    assert required.check_name == "Required without pending"
    assert required.median_seconds.value is None and required.median_seconds.unknown_count == 2
    assert result.ci.non_required_checks == []
    assert "commit_status_requirement_unknown" in result.ci.observed_checks.unknown_reasons


@pytest.mark.invariant
async def test_ci_measures_work_for_two_apps_and_preserve_their_evidence(db, world):
    campaign = await _ci_campaign(db, world)
    runs = [
        _ci_run(world, 1, outcome="failure", completed=40),
        _ci_run(world, 2, queued=40, started=60, completed=130),
        _ci_run(world, 3, head="b" * 40, completed=20),
        _ci_run(world, 4, name="lint", required=False, completed=50),
        _ci_run(world, 8, app="buildbot", queued=None, completed=15),
        _ci_run(world, 5, repo="a2", pr=103, name="Nightly suite", app="buildbot", outcome="failure", queued=None),
        _ci_run(world, 6, repo="a2", pr=103, name="Nightly suite", app="buildbot", started=31, completed=76),
        _ci_run(world, 7, pr=999, completed=1000),
        _ci_run(world, 9, repo="b1", pr=109),
        _ci_run(world, 10, observed=AS_OF + timedelta(seconds=1)),
    ]
    db.add_all(runs)
    await db.commit()
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    rows = {(row.repository, row.app_slug, row.check_name): row for row in first.ci.required_checks}
    actions = rows["o/a1", "github-actions", "Compile"]
    assert actions.median_seconds.value == 40 and actions.p85_seconds.value == 90
    assert actions.median_seconds.sample_count == 3 and actions.median_seconds.coverage == "full"
    assert actions.queue_seconds.value == 10 and actions.queue_seconds.sample_count == 3
    outcomes = {(row.repository, row.app_slug, row.check_name): row for row in first.ci.check_outcomes}
    actions_outcomes = outcomes["o/a1", "github-actions", "Compile"]
    assert (actions_outcomes.reruns.value, actions_outcomes.flaky_heads.value) == (1, 1)
    assert first.ci.slowest_required_check == actions
    assert len(rows) == 3 and outcomes["o/a1", "buildbot", "Compile"].reruns.value == 0
    buildbot = rows["o/a2", "buildbot", "Nightly suite"]
    assert buildbot.median_seconds.value == 32.5
    assert outcomes["o/a2", "buildbot", "Nightly suite"].flaky_heads.value == 1
    assert buildbot.queue_seconds.value is None and buildbot.queue_seconds.coverage == "unavailable"
    assert "ci_does_not_report_queue_time" in buildbot.queue_seconds.unknown_reasons
    (optional,) = first.ci.non_required_checks
    assert optional.runner_seconds.value == 40 and optional.runner_seconds.sample_count == 1

    runs[0].conclusion = "cancelled"
    await db.commit()
    refreshed = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert refreshed is not first
    refreshed_actions = next(row for row in refreshed.ci.check_outcomes
                             if row.app_slug == "github-actions" and row.check_name == "Compile")
    assert refreshed_actions.flaky_heads.value == 0


@pytest.mark.invariant
async def test_a_skipped_check_run_is_not_a_ci_measure(db, world):
    """#1565 audit C1: GitHub reports a skipped matrix job under its unexpanded name with no run time. It is dropped
    from the timings, the outcomes and the observed checks."""
    campaign = await _ci_campaign(db, world)
    skipped = "E2E shard ${{ matrix.shard }} of ${{ strategy.job-total }}"
    db.add_all([_ci_run(world, 1), _ci_run(world, 2, name=skipped, required=False, outcome="skipped", queued=0,
                                           started=1, completed=1),
                _ci_run(world, 3, name="e2e", outcome="skipped", queued=0, started=1, completed=1)])
    await db.commit()
    ci = (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)).ci
    assert [row.check_name for row in ci.required_checks] == ["Compile"]
    assert ci.non_required_checks == []
    assert [row.check_name for row in ci.check_outcomes] == ["Compile"]
    assert ci.observed_checks.value == 1


@pytest.mark.invariant
async def test_a_check_row_names_its_workflow_file_when_its_runs_agree(db, world):
    """#1565 item 15 (audit C4): the page groups the non-required checks by workflow file, one row per workflow with
    its shards' totals. A check row carries its runs' workflow path; none when no run recorded one or they differ."""
    campaign = await _ci_campaign(db, world)
    db.add_all([
        _ci_run(world, 1, name="E2E shard 1 of 2", required=False, workflow=".github/workflows/e2e.yml"),
        _ci_run(world, 2, name="E2E shard 1 of 2", required=False, pr=102, workflow=".github/workflows/e2e.yml"),
        _ci_run(world, 3, name="E2E shard 2 of 2", required=False, workflow=".github/workflows/e2e.yml"),
        _ci_run(world, 4, name="Lint", required=False),
        _ci_run(world, 5, name="Docs", required=False, workflow=".github/workflows/docs.yml"),
        _ci_run(world, 6, name="Docs", required=False, pr=102, workflow=".github/workflows/site.yml"),
        _ci_run(world, 7, name="Pages", required=False, workflow=".github/workflows/site.yml"),
        _ci_run(world, 8, name="Pages", required=False, pr=102),  # one run without a recorded path: not assumed
    ])
    await db.commit()
    ci = (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)).ci
    assert {row.check_name: row.workflow_path for row in ci.non_required_checks} == {
        "E2E shard 1 of 2": ".github/workflows/e2e.yml", "E2E shard 2 of 2": ".github/workflows/e2e.yml",
        "Lint": None, "Docs": None, "Pages": None}


@pytest.mark.invariant
async def test_ci_unknowns_and_queue_load_use_only_observed_overlapping_prs(db, world):
    campaign = await _ci_campaign(db, world)
    db.add(GithubWorkItem(scope_id=world.scopes["a1"], issue_number=4, issue_title="Issue 4",
                          issue_url="https://x/a1/4", github_updated_at=T0, pr_number=104, created_at=T0))
    client = _client()
    client.labelled["a1"].append(_issue("a1", 4))
    db.add_all([
        _ci_run(world, 1, queued=0, started=1, completed=100),
        _ci_run(world, 2, queued=0, started=1, completed=90, name="Other build"),
        _ci_run(world, 3, pr=102, queued=10, started=13, completed=100),
        _ci_run(world, 4, pr=104, queued=20, started=31, completed=100),
        _ci_run(world, 5, pr=104, queued=None, started=None, completed=110, name="Incomplete"),
    ])
    await db.commit()
    result = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    load = result.ci.queue_under_load
    assert load.quiet_queue_seconds.value == 1 and load.quiet_queue_seconds.sample_count == 2
    assert load.loaded_queue_seconds.value == 11 and load.loaded_queue_seconds.sample_count == 1
    incomplete = next(r for r in result.ci.required_checks if r.check_name == "Incomplete")
    assert incomplete.median_seconds.value is None and incomplete.median_seconds.unknown_count == 1

    partial = await snapshots.build_snapshot(db, campaign, _client(broken={"a2"}), as_of=AS_OF, cached=False)
    assert partial.ci.queue_under_load.quiet_queue_seconds.coverage == "partial"
    assert partial.ci.item_time_share.value is None


@pytest.mark.invariant
async def test_ci_share_measures_only_the_recorded_cohort_and_reports_its_coverage(db, world):
    campaign = await _ci_campaign(db, world)
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash="fixture-2038")
    db.add(launch)
    await db.flush()
    scope_id = world.scopes["a1"]
    measured = list(range(10, 24))
    unmeasured, timed_without_ci = 24, 25
    for issue in [*measured, timed_without_ci]:
        offset = 240 if issue >= measured[7] else 0
        dispatched_at = T0 + timedelta(seconds=offset)
        pr = 100 + issue
        item = GithubWorkItem(
            scope_id=scope_id, issue_number=issue, issue_title=f"Issue {issue}",
            issue_url=f"https://github.com/o/a1/issues/{issue}", github_updated_at=T0, pr_number=pr, created_at=T0,
        )
        db.add(item)
        await db.flush()
        nonce = f"fixture-2038-{issue}"
        await _dispatch(db, item, launch.id, dispatched_at, current_nonce=nonce)
        if issue in measured:
            db.add(GithubRequiredCheckWatch(
                work_item_id=item.id, dispatch_nonce=nonce, scope_revision=0, pr_number=pr, head_sha="a" * 40,
                owner_slot_id=1, policy_digest=nonce, observed_at=dispatched_at, changed_at=dispatched_at,
            ))
            db.add(_ci_run(world, issue, pr=pr, queued=offset + 30, started=offset + 40, completed=offset + 60))
        merged_at = dispatched_at + timedelta(seconds=120)
        await _record_merge_fixture(db, item.id, observed_at=merged_at, fact_time=merged_at,
                                    artifact=f"o/a1/pull/{pr}", launch_attempt=audit.launch_attempt_key(item.id, launch.id))
    marker_at = T0 + timedelta(seconds=180)
    await audit.record_event(
        db, event_kind="policy_change", source="agent_teams.update_github_scope", occurred_at=marker_at,
        actor=OPERATOR, team_preset_id=world.team, scope_id=scope_id,
        before_values={"max_approval_rounds": 3}, after_values={"max_approval_rounds": 2},
        operation_id="fixture-2038-policy-marker", action_outcome="applied",
    )
    await db.commit()

    async def build(issues):
        github = FakeGithub(labelled={"a1": [_issue("a1", issue) for issue in issues]})
        return await snapshots.build_snapshot(db, campaign, github, as_of=AS_OF, cached=False)

    for issues, value, coverage, count, unknown, reason in (
        (measured, 0.25, "full", 14, 0, None),
        ([*measured, unmeasured], 0.25, "partial", 14, 1, "no_attempt_recorded"),
        ([unmeasured], None, "unavailable", 0, 1, "no_attempt_recorded"),
        ([*measured[:4], unmeasured], None, "partial", 4, 1, "small_sample"),
    ):
        snapshot = await build(issues)
        sample = snapshot.ci.item_time_share
        assert (sample.coverage, sample.sample_count, sample.unknown_count) == (coverage, count, unknown)
        if reason is None:
            assert sample.unknown_reasons == []
        else:
            assert reason in sample.unknown_reasons
        if value is None:
            assert sample.value is None
        else:
            required = sum(row.share_seconds for row in snapshot.time_went.stages if row.stage == "required_check")
            assert snapshot.time_went.total_seconds == count * 120
            assert sample.value == pytest.approx(value)
            assert sample.value == pytest.approx(required / snapshot.time_went.total_seconds)
        assert next(row.ci_share for row in snapshot.repositories if row.repo == "o/a1") == sample

    missing_ci = await build([*measured, timed_without_ci, unmeasured])
    assert (missing_ci.time_went.items, missing_ci.time_went.total_seconds) == (15, 15 * 120)
    sample = missing_ci.ci.item_time_share
    assert (sample.coverage, sample.sample_count, sample.unknown_count) == ("partial", 14, 2)
    assert sample.value == pytest.approx((14 * 30) / (14 * 120))
    assert "ci_time_not_measured_for_item" in sample.unknown_reasons
    [marker] = missing_ci.flow.markers
    assert (marker.before.items, marker.after.items) == (7, 8)
    for side in (marker.ci_share.before, marker.ci_share.after):
        assert (side.share, side.coverage) == (None, "unavailable")
        assert "ci_time_not_measured_for_item" in side.unknown_reasons

    # Each gapped item still has some placed CI. An unmatched check or a clipped check makes the whole item
    # unsuitable for the share, including its already credited CI and its item time.
    gapped, clean = measured[:3], measured[3:]
    for issue in gapped[:2]:
        db.add(_ci_run(world, 30 + issue, pr=100 + issue, head="b" * 40, queued=65, completed=90))
        db.add(_ci_run(world, 50 + issue, pr=100 + issue, queued=65, completed=90))
    db.add(_ci_run(world, 50 + gapped[2], pr=100 + gapped[2], queued=105, completed=140))
    await db.commit()

    for clean_count, gap_items, value, reason in (
        (7, gapped[:1], 0.25, None),
        (7, gapped[-1:], 0.25, None),
        (3, gapped[:2], None, "small_sample"),
        (6, gapped, None, "ci_check_gaps_too_many"),
        (6, gapped[1:], 0.25, None),  # exactly 25% excluded remains eligible
    ):
        snapshot = await build([*clean[:clean_count], *gap_items])
        sample = snapshot.ci.item_time_share
        assert (sample.coverage, sample.sample_count, sample.unknown_count, sample.excluded_count) == (
            "partial", clean_count, 0, len(gap_items))
        assert "required_checks_not_reconciled_with_attempt_intervals" in sample.unknown_reasons
        if reason:
            assert sample.value is None
            assert reason in sample.unknown_reasons
        else:
            assert sample.value == pytest.approx(value)
            assert "ci_check_gaps_too_many" not in sample.unknown_reasons
        assert next(row.ci_share for row in snapshot.repositories if row.repo == "o/a1") == sample

    zero_second, zero_second_with_gap = 26, 27
    at = T0 + timedelta(seconds=480)
    for issue in (zero_second, zero_second_with_gap):
        pr = 100 + issue
        item = GithubWorkItem(
            scope_id=scope_id, issue_number=issue, issue_title=f"Issue {issue}",
            issue_url=f"https://github.com/o/a1/issues/{issue}", github_updated_at=T0, pr_number=pr, created_at=T0,
        )
        db.add(item)
        await db.flush()
        await _dispatch(db, item, launch.id, at, current_nonce=f"fixture-2115-{issue}")
        await _record_merge_fixture(db, item.id, observed_at=at, fact_time=at,
                                    artifact=f"o/a1/pull/{pr}", launch_attempt=audit.launch_attempt_key(item.id, launch.id))
    db.add(_ci_run(world, 89, pr=100 + zero_second_with_gap, queued=480, started=490, completed=510))
    await db.commit()

    # A recorded zero-second item counts for exclusion coverage, although it cannot add measured time.
    at_limit = await build([*clean[:5], *gapped[:2], zero_second])
    sample = at_limit.ci.item_time_share
    assert at_limit.time_went.items == 8
    assert (sample.sample_count, sample.unknown_count, sample.excluded_count) == (5, 1, 2)
    assert sample.value == pytest.approx(0.25)

    above_limit = await build([*clean[:7], *gapped[:2], zero_second_with_gap])
    sample = above_limit.ci.item_time_share
    assert above_limit.time_went.items == 10
    assert (sample.sample_count, sample.unknown_count, sample.excluded_count) == (7, 0, 3)
    assert sample.value is None
    assert "ci_check_gaps_too_many" in sample.unknown_reasons

    db.add(_ci_run(world, 90, pr=100 + clean[0], observed=AS_OF + timedelta(seconds=1)))
    await db.commit()
    earlier = (await build([*clean[:7], gapped[0]])).ci.item_time_share
    assert earlier.value is None
    assert "required_check_evidence_after_cutoff" in earlier.unknown_reasons


@pytest.mark.invariant
async def test_friction_uses_scoped_merge_path_waits_and_errors_through_the_cutoff(db, world, monkeypatch):
    from app.services import retro_attempt_collector
    campaign = await _ci_campaign(db, world)
    item = await db.get(GithubWorkItem, world.items["a1", 1])
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash="fixture-1247")
    db.add(launch)
    for member_id in (60, 61):
        db.add(MailTeamMember(id=member_id, identity_key=f"fixture-{member_id}", repo_id="a1",
                              repo_path="/r", repo_name="a1", display_name=f"Member {member_id}"))
    await db.flush()
    await _dispatch(db, item, launch.id, T0, current_nonce="fixture-1247")
    request = await _request(db, item, "fixture-1247", T0)
    await _wait(db, "decision", f"request:{request.id}", T0, T0 + timedelta(seconds=20), item=item,
                request_id=request.id, after={"awaited_role": "leader"})
    await _wait(db, "mail", "message:1247", T0 + timedelta(seconds=20), T0 + timedelta(seconds=30),
                team=world.team, after={"owner_member_id": request.owner_member_id, "awaited_member_id": 60})
    # V2 review (PR #1566): a second decision (an effort extension, 40 s), so the median and the longest differ
    await _wait(db, "effort", "message:1248", T0 + timedelta(seconds=60), T0 + timedelta(seconds=100), item=item,
                after={"awaited_role": "leader"})
    db.add(GithubRequiredCheckWatch(
        work_item_id=item.id, dispatch_nonce="fixture-1247", scope_revision=0, pr_number=101, head_sha="a" * 40,
        owner_slot_id=1, policy_digest="fixture-1247", observed_at=T0, changed_at=T0))
    db.add(_ci_run(world, 1, queued=30, started=40, completed=60))
    member = audit.derive_actor(actor_kind="member", member_id=61)
    for item_id, actor, when in ((item.id, member, T0), (world.items["b1", 9], member, T0),
                                 (item.id, SYSTEM, T0), (item.id, member, AS_OF + timedelta(seconds=1))):
        await audit.record_event(db, event_kind="owner_status_report", source="test", occurred_at=when,
                                 actor=actor, item_id=item_id, action_outcome="rejected")
    merged_at = T0 + timedelta(seconds=120)
    await _record_merge_fixture(
        db, item.id, observed_at=merged_at, fact_time=merged_at, artifact="o/a1/pull/101",
        launch_attempt=audit.launch_attempt_key(item.id, launch.id))
    fact = await audit.record_event(
        db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=merged_at, fact_time=merged_at, actor=SYSTEM,
        scope_id=world.scopes["a1"], context_snapshot={"artifact": "o/a1/pull/101"},
        after_values={"merge_path": "unknown", "merged_by": "Integration Bot", "merged_by_type": "Bot"})
    await db.commit()

    before = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert before.friction.hand_merges.value is None
    # v4.4.1: the Leader's two decisions (20 s and 40 s) are decision waits; the Mail wait (10 s) is waiting on
    # someone in where the time went, not a decision
    assert before.friction.decision_waits.value == 2 and before.friction.decision_wait_seconds.value == 60
    assert any(stage.stage == "mail" for stage in before.time_went.stages)
    # #1565 item 15 (audit T4): the median and the longest wait, with the same n and coverage as the total
    friction = before.friction
    assert (friction.decision_wait_median_seconds.value, friction.decision_wait_longest_seconds.value) == (30, 40)
    for sample in (friction.decision_wait_median_seconds, friction.decision_wait_longest_seconds):
        assert (sample.sample_count, sample.coverage, sample.unknown_reasons) == (
            2, friction.decision_wait_seconds.coverage, friction.decision_wait_seconds.unknown_reasons)
    payload = before.model_dump(mode="json")
    payload["friction"].pop("decision_wait_median_seconds")
    payload["friction"].pop("decision_wait_longest_seconds")
    assert snapshots.Snapshot.model_validate(payload).friction.decision_wait_median_seconds is None
    assert before.friction.agent_errors.value == 1 and before.friction.agent_errors.sample_count == 1
    assert before.friction.rate_limited_time == _measures(before)["rate_limited_seconds"]

    single_member = FakeGithub(labelled={"a1": [_issue("a1", 1)]})
    share = await snapshots.build_snapshot(db, campaign, single_member, as_of=AS_OF, cached=False)
    assert share.ci.item_time_share.value == pytest.approx(30 / 120)

    collect = retro_attempt_collector.collect_team_attempts

    async def replace_placed_identity(*args, **kwargs):
        collected = await collect(*args, **kwargs)
        (attempt,) = (a for a in collected.attempts if a.item_id == item.id)
        attempt.placed_required_runs.remove(("o/a1", 1))
        attempt.placed_required_runs.add(("o/a1", 999))
        return collected

    with monkeypatch.context() as patch:
        patch.setattr(retro_attempt_collector, "collect_team_attempts", replace_placed_identity)
        missing_identity = await snapshots.build_snapshot(db, campaign, single_member, as_of=AS_OF, cached=False)
    assert missing_identity.ci.item_time_share.value is None
    assert "required_checks_not_reconciled_with_attempt_intervals" in missing_identity.ci.item_time_share.unknown_reasons

    db.add(_ci_run(world, 4, name="Zero-duration check", queued=50, started=50, completed=50))
    await db.commit()
    with_zero_duration = await snapshots.build_snapshot(db, campaign, single_member, as_of=AS_OF, cached=False)
    assert with_zero_duration.ci.item_time_share.value == pytest.approx(30 / 120)
    zero_duration = next(r for r in with_zero_duration.ci.required_checks if r.check_name == "Zero-duration check")
    assert zero_duration.median_seconds.value == 0 and zero_duration.median_seconds.sample_count == 1

    db.add(_ci_run(world, 3, head="b" * 40, completed=70))
    await db.commit()
    unwatched = await snapshots.build_snapshot(db, campaign, single_member, as_of=AS_OF, cached=False)
    assert unwatched.ci.item_time_share.value is None
    assert "required_checks_not_reconciled_with_attempt_intervals" in unwatched.ci.item_time_share.unknown_reasons
    db.add(_ci_run(world, 2, observed=AS_OF + timedelta(seconds=1)))
    await db.commit()
    earlier = await snapshots.build_snapshot(db, campaign, single_member, as_of=AS_OF, cached=False)
    assert earlier.ci.item_time_share.value is None
    assert "required_check_evidence_after_cutoff" in earlier.ci.item_time_share.unknown_reasons

    await audit.record_event(
        db, event_kind=audit.MERGE_PATH_KIND, source="test", occurred_at=merged_at + timedelta(seconds=1), actor=SYSTEM,
        team_context_key=fact.team_context_key, scope_context_key=fact.scope_context_key,
        context_snapshot={"artifact": "o/a1/pull/101"}, after_values={"merge_path": "outside"})
    await db.commit()
    after = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    (outside,) = after.friction.outside_merges
    assert after.friction.hand_merges.value == 1 and after.friction.hand_merges.coverage == "partial"
    assert (outside.artifact, outside.merged_by, outside.merged_by_type) == ("o/a1/pull/101", "Integration Bot", "Bot")


@pytest.mark.invariant
@pytest.mark.parametrize(("version", "sections_to_omit"), [
    ("campaign-snapshot-v4", {"bottlenecks", "flow", "size"}),
    ("campaign-snapshot-v7", set()),
])
async def test_ci_friction_are_additive_to_older_frozen_snapshots(db, world, version, sections_to_omit):
    campaign = await _campaign(db, world, recording=None)
    new = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    assert new.calculation_version == snapshots.CALCULATION_VERSION
    assert new.size is not None
    assert new.ci.item_time_share.value is None
    assert new.friction.decision_waits.value is None and new.friction.agent_errors.value is None
    assert new.cost is not None
    old = new.model_dump(exclude={"ci", "friction", "cost", *sections_to_omit})
    old["calculation_version"] = version
    restored = snapshots.Snapshot.model_validate(old)
    assert restored.calculation_version == version
    assert restored.ci is None and restored.friction is None
    assert restored.cost is None
    assert restored.size == (None if "size" in sections_to_omit else new.size)


@pytest.mark.invariant
async def test_friction_reconciles_the_automatic_merge_fallback_by_pr_and_item(tmp_path, monkeypatch):
    # Scenario: a recorded merge time, then none, each on its own database and audit clock patch (was 2 parametrized
    # cases).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_friction_reconciles_the_automatic_merge_fallback_by_pr_and_item, {"recorded_merge_time": recorded})
        for recorded in [True, False]])


async def _case_friction_reconciles_the_automatic_merge_fallback_by_pr_and_item(
        db, world, recorded_merge_time, monkeypatch):
    class AuditClockAfterCutoff(datetime):
        @classmethod
        def utcnow(cls):
            return AS_OF + timedelta(days=1)

    monkeypatch.setattr(audit, "datetime", AuditClockAfterCutoff)
    campaign = await _ci_campaign(db, world)
    item = await db.get(GithubWorkItem, world.items["a1", 1])
    when = T0 + timedelta(minutes=2)
    await _record_merge_fixture(
        db, item.id, observed_at=when, fact_time=when if recorded_merge_time else None,
        artifact="o/a1/pull/101", source=audit.AUTOMATIC_MERGE_SOURCE)
    await audit.record_event(
        db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=when, fact_time=when,
        actor=SYSTEM, scope_id=world.scopes["a1"], context_snapshot={"artifact": "o/a1/pull/101"},
        after_values={"merge_path": "automatic"})
    item.auto_merged_at = when + timedelta(microseconds=1)
    await db.commit()
    client = FakeGithub(labelled={"a1": [_issue("a1", 1, state="closed")]})
    result = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    count = result.friction.hand_merges
    assert (count.value, count.sample_count, count.unknown_count, count.coverage) == (0, 1, 0, "full")

    item.pr_number = 999  # the current row cannot bind its fallback to this recorded PR any more
    await db.commit()
    result = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    assert result.friction.hand_merges.value is None
    assert "merge_path_unknown" in result.friction.hand_merges.unknown_reasons


@pytest.mark.invariant
@pytest.mark.parametrize("rows", [
    [(["before_recording", "before_recording"], 0, "partial")],  # the merge-path and PR-facts recorders' own reason
    [([], 0, "full")],
    [(["before_recording", "merge_path_unknown"], None, "unavailable"),
     (["delivery_history_missing"], None, "unavailable")],
], ids=["lower_bound", "full", "unknown"])
def test_a_measured_zero_is_a_lower_bound_only_when_its_one_gap_is_before_recording(rows):
    # Scenario: the two gap sets that leave a zero unknown share one case; the lower-bound and full outcomes stay
    # separate (was 4 parametrized cases).
    _run_rows(_case_a_measured_zero_is_a_lower_bound_only_when_its_one_gap_is_before_recording,
              [{"gaps": gaps, "value": value, "coverage": coverage} for gaps, value, coverage in rows])


def _case_a_measured_zero_is_a_lower_bound_only_when_its_one_gap_is_before_recording(gaps, value, coverage):
    """#1565 (the Director's decision, audit C-1 option 3): zero over a population whose only gap is the time before its
    recording began is that zero, partial; any other gap leaves it unknown, never zero."""
    sample = snapshots._retro_population_sample("hand_merges", "pull_request", 0, 123, "pull_request_facts", gaps,
                                                missing=21)
    assert (sample.value, sample.coverage, sample.sample_count, sample.unknown_count) == (value, coverage, 123, 21)


@pytest.mark.invariant
@pytest.mark.parametrize("unknown_after_recording", [False, True])
async def test_hand_merges_reruns_and_rate_limit_measured_since_recording_began_are_lower_bounds(
        db, world, unknown_after_recording):
    """#1565: recorders that began an hour into the campaign. A merge before them is the "before recording" gap they
    report; an unclassified merge after them is a gap of its own, so hand merges stay unknown then."""
    began = T0 + timedelta(hours=1)
    db.add_all([CampaignUpgradeCoverage(id=1, started_at=began), GithubCheckRunHistoryCoverage(id=1, started_at=began),
                GithubMergeAttemptCoverage(id=1, started_at=began), GithubRateLimitHistoryCoverage(id=1, started_at=began)])
    await audit.install_forward_coverage(await db.connection(), installed_at=T0 - timedelta(days=1))
    for scope_id in world.scopes.values():
        (await db.get(TeamGithubScope, scope_id)).created_at = T0 - timedelta(days=1)
    classified, other = world.items["a1", 1], world.items["a1", 2]
    merged = T0 + timedelta(hours=2)
    await _record_merge_fixture(db, classified, observed_at=merged, fact_time=merged, artifact="o/a1/pull/101",
                                source=audit.AUTOMATIC_MERGE_SOURCE)
    await audit.record_event(
        db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=merged, fact_time=merged, actor=SYSTEM,
        scope_id=world.scopes["a1"], context_snapshot={"artifact": "o/a1/pull/101"},
        after_values={"merge_path": "automatic"})
    unclassified = T0 + timedelta(hours=3 if unknown_after_recording else 0, minutes=30)
    await _record_merge_fixture(db, other, observed_at=unclassified, fact_time=unclassified, artifact="o/a1/pull/102")
    db.add(_ci_run(world, 1, completed=2 * 3600, observed=merged))
    await db.commit()
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    client = FakeGithub(labelled={"a1": [_issue("a1", 1, state="closed"), _issue("a1", 2, state="closed")]})
    snapshot = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    hand = snapshot.friction.hand_merges
    if unknown_after_recording:
        assert (hand.value, hand.coverage) == (None, "unavailable")
        assert "merge_path_unknown" in hand.unknown_reasons
    else:
        assert (hand.value, hand.sample_count, hand.unknown_count, hand.coverage) == (0, 1, 1, "partial")
        assert hand.unknown_reasons == ["before_recording"]  # #1565 item 15: each reason once, not one per recorder
    (outcome,) = snapshot.ci.check_outcomes
    assert (outcome.reruns.value, outcome.reruns.coverage, outcome.flaky_heads.value) == (0, "partial", 0)
    rate = snapshot.friction.rate_limited_time
    assert (rate.value, rate.coverage, rate.unknown_reasons) == (0.0, "partial", ["before_recording"])


@pytest.mark.invariant
async def test_ci_groups_a_missing_app_id_only_when_the_slug_is_unambiguous(db, world):
    campaign = await _ci_campaign(db, world)
    first = _ci_run(world, 11, app="buildbot", outcome="failure", queued=None)
    first.app_id = None
    db.add_all([first, _ci_run(world, 12, app="buildbot", queued=None, started=41, completed=50)])
    await db.commit()
    client = FakeGithub(labelled={"a1": [_issue("a1", 1)]})
    result = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    (outcome,) = result.ci.check_outcomes
    assert (outcome.app_id, outcome.reruns.value, outcome.flaky_heads.value) == (404, 1, 1)
    assert outcome.flaky_heads.coverage == "full"

    other_app = _ci_run(world, 13, app="buildbot", head="b" * 40, queued=None, completed=80)
    other_app.app_id = 505
    db.add(other_app)
    await db.commit()
    ambiguous = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    assert {row.app_id for row in ambiguous.ci.check_outcomes} == {404, 505}
    assert all(row.flaky_heads.value is None for row in ambiguous.ci.check_outcomes)
    assert "check_app_identity_ambiguous" in ambiguous.ci.observed_checks.unknown_reasons


@pytest.mark.invariant
async def test_campaign_ci_counts_a_shared_pr_once_when_all_its_issues_are_members(db, world):
    campaign = await _ci_campaign(db, world)
    second = await db.get(GithubWorkItem, world.items["a1", 2])
    second.pr_number = 101
    db.add(_ci_run(world, 20))
    await db.commit()
    result = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)
    assert (result.ci.observed_checks.value, result.ci.observed_checks.sample_count) == (1, 1)
    assert result.ci.required_checks[0].median_seconds.sample_count == 1

    mixed = FakeGithub(labelled={"a1": [_issue("a1", 1)]})
    uncertain = await snapshots.build_snapshot(db, campaign, mixed, as_of=AS_OF, cached=False)
    assert uncertain.ci.observed_checks.value is None
    assert "check_attribution_missing" in uncertain.ci.observed_checks.unknown_reasons
    assert uncertain.ci.required_checks == []


@pytest.mark.invariant
async def test_exact_credits_reach_the_diagnosis_but_never_the_stored_snapshot(db, world):
    """#1495: the exact item time and queue medians are kept on the built sections only."""
    import json
    from fractions import Fraction

    campaign = await _ci_campaign(db, world)
    for number in (3, 4):  # PRs 103 and 104 are campaign PRs too
        db.add(GithubWorkItem(scope_id=world.scopes["a1"], issue_number=number, issue_title=f"Issue {number}",
                              issue_url=f"https://x/a1/{number}", github_updated_at=T0, pr_number=100 + number,
                              created_at=T0))
    client = _client()
    client.labelled["a1"].extend([_issue("a1", 3), _issue("a1", 4)])
    # Quiet queues of 0.1 s and 0.2 s; four PRs at once queue 0.1, 0.2, 0.4 and 0.5 s. Float medians aren't exact.
    db.add_all([_ci_run(world, 1, queued=0, started=0.1, completed=0.5), _ci_run(world, 2, queued=1, started=1.2,
                                                                                completed=1.5),
                *[_ci_run(world, 3 + n, pr=101 + n, queued=10, started=10 + queue, completed=20)
                  for n, queue in enumerate((0.1, 0.2, 0.4, 0.5))]])
    await db.commit()
    built = await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False)
    load = built.ci.queue_under_load
    assert (load.quiet_exact, load.loaded_exact) == (Fraction(3, 20), Fraction(3, 10))
    payload = built.model_dump(mode="json")
    assert "exact" not in json.dumps(payload)
    readback = snapshots.Snapshot.model_validate(payload)
    assert readback.ci.queue_under_load.quiet_exact is None and readback.time_went.total_exact is None


@pytest.mark.invariant
async def test_the_exact_item_time_sums_recorded_microseconds(db, world, monkeypatch):
    """#1495: two attempts of 0.1 s and 0.2 s are 3/10 s exactly; their float sum is 0.30000000000000004 s."""
    from fractions import Fraction

    from app.services import retro_attempt_collector as collector
    from app.services.retro_stage_engine import AttemptWindow

    campaign = await _ci_campaign(db, world)
    identity = {world.items["a1", 1]: ("o/a1", 1), world.items["a1", 2]: ("o/a1", 2)}
    attempts = [collector.CollectedAttempt(item_id=item_id, launch_attempt=f"fixture-{n}", dispatched_at=T0,
                                           window=AttemptWindow(T0 + timedelta(seconds=n),
                                                                T0 + timedelta(seconds=n + length)))
                for n, (item_id, length) in enumerate(zip(identity, (0.1, 0.2), strict=True))]

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=attempts, item_identity=identity)

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    section, *_ = await snapshots._time_went(db, campaign, list(identity.values()), [], AS_OF, [])
    assert section.total_seconds == 0.1 + 0.2
    assert section.total_exact == Fraction(3, 10)
    assert section.waiting_exact is None  # #1496: the waits' recording isn't installed, so waiting time isn't full


async def _waiting(db, world, monkeypatch, *, ambiguous=False, checks_late=False, gaps=(), lost_provider=False):
    """#1496: two members each wait 40 minutes on the leader; optionally a third lifetime tracks issue 1 at once."""
    from app.services import retro_attempt_collector as collector
    from app.services.retro_stage_engine import AttemptWindow, StageInterval

    campaign = await _ci_campaign(db, world)
    start = T0 + timedelta(minutes=10)
    items = [(world.items["a1", 1], ("o/a1", 1)), (world.items["a1", 2], ("o/a1", 2))]
    if ambiguous:
        items.append((world.items["b1", 9], ("o/a1", 1)))
    attempts = [collector.CollectedAttempt(item_id=item_id, launch_attempt=f"fixture-{n}", dispatched_at=start,
                                           window=AttemptWindow(start, start + timedelta(minutes=40)),
                                           intervals=[StageInterval("waiting", "decision", "leader", start,
                                                                    start + timedelta(minutes=40))])
                for n, (item_id, _) in enumerate(items)]

    lost = [collector.Unattributed("provider", items[0][0], start, start + timedelta(minutes=5), "attempt_not_recorded")
            ] if lost_provider else []

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=attempts, item_identity=dict(items), unattributed=lost)

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    coverage = [snapshots.MeasureCoverageEntry(measure="check_runs", covered=True, reason=None,
                                               started_at=start + timedelta(minutes=5) if checks_late else T0),
                snapshots.MeasureCoverageEntry(measure="decision_waits", started_at=T0, covered=True, reason=None)]
    section, *_ = await snapshots._time_went(db, campaign, [("o/a1", 1), ("o/a1", 2)], coverage, AS_OF, list(gaps))
    return section


@pytest.mark.invariant
async def test_a_membership_gap_leaves_the_waiting_denominator_unknown(db, world, monkeypatch):
    """Every member is timed, but the membership read has a gap: members may be missing from the population."""
    section = await _waiting(db, world, monkeypatch, gaps=["github_membership_unavailable"])
    assert (section.unknown_items, section.group_coverage["waiting"], section.waiting_exact) == (0, "full", None)


@pytest.mark.invariant
async def test_an_unplaced_provider_interval_keeps_the_waiting_denominator(db, world, monkeypatch):
    """V1 review 527: the same population with a provider interval whose launch can't be placed: process evidence is
    partial, but every member and its waits are known."""
    from fractions import Fraction

    section = await _waiting(db, world, monkeypatch, lost_provider=True)
    assert ("attempt_not_recorded" in section.unknown_reasons, section.group_coverage["process"]) == (True, "partial")
    assert (section.group_coverage["waiting"], section.waiting_exact) == ("full", 2 * Fraction(40 * 60))


@pytest.mark.invariant
async def test_the_waiting_denominator_covers_the_whole_population(db, world, monkeypatch):
    from fractions import Fraction

    section = await _waiting(db, world, monkeypatch)
    assert (section.group_coverage["waiting"], section.waiting_exact) == ("full", 2 * Fraction(40 * 60))


@pytest.mark.invariant
async def test_an_ambiguous_member_leaves_the_waiting_denominator_unknown(db, world, monkeypatch):
    """V1 review 523: an item with overlapping lifetimes is left out, so the campaign's waiting time isn't known."""
    section = await _waiting(db, world, monkeypatch, ambiguous=True)
    assert (section.unknown_items, "ambiguous_tracking" in section.unknown_reasons) == (1, True)
    assert section.waiting_exact is None


@pytest.mark.invariant
async def test_a_process_only_gap_keeps_the_waiting_denominator(db, world, monkeypatch):
    from fractions import Fraction

    section = await _waiting(db, world, monkeypatch, checks_late=True)
    assert "check_runs: recording_started_late" in section.unknown_reasons
    assert section.waiting_exact == 2 * Fraction(40 * 60)


@pytest.mark.invariant
async def test_factory_time_is_the_union_of_an_attempts_spans_up_to_its_limit(db, world, monkeypatch):
    """#1497: overlapping sources count once, and nothing after the limit was reached counts."""
    from fractions import Fraction

    from app.services import retro_attempt_collector as collector
    from app.services.retro_stage_engine import AttemptWindow

    campaign = await _ci_campaign(db, world)
    item_id = world.items["a1", 1]
    start = T0 + timedelta(minutes=10)

    def at(minutes):
        return start + timedelta(minutes=minutes)
    reached = collector.CollectedAttempt(item_id=item_id, launch_attempt="fixture-1", dispatched_at=start,
                                         window=AttemptWindow(start, at(80)), limit_reached_at=at(50), factory_spans=[
        ("provider_blocked", at(10), at(20)), ("poll_rolled_back", at(15), at(25)),
        ("observation_waiting", at(45), at(60))])  # 15 minutes once, then 5 before the limit
    other = collector.CollectedAttempt(item_id=world.items["a1", 2], launch_attempt="fixture-2", dispatched_at=start,
                                       window=AttemptWindow(start, at(30)))  # never reached its limit

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=[reached, other], item_identity={item_id: ("o/a1", 1),
                                                                               other.item_id: ("o/a1", 2)})

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    section, *_ = await snapshots._time_went(db, campaign, [("o/a1", 1), ("o/a1", 2)], [], AS_OF, [])
    assert section.factory_results == [(("o/a1", 1), Fraction(20 * 60), Fraction(50 * 60), 3)]
    assert "factory" not in section.model_dump_json()


@pytest.mark.invariant
async def test_factory_time_runs_from_the_recorded_dispatch(db, world, monkeypatch):
    """V1 review 6100372271: 12 blocked minutes in the hour from dispatch to the limit, whatever the wider window, and
    a rollback wholly before the dispatch doesn't count."""
    from fractions import Fraction

    from app.services import retro_attempt_collector as collector
    from app.services.retro_stage_engine import AttemptWindow

    campaign = await _ci_campaign(db, world)
    item_id = world.items["a1", 1]
    dispatched = T0 + timedelta(minutes=20)

    def at(minutes):
        return dispatched + timedelta(minutes=minutes)
    attempt = collector.CollectedAttempt(item_id=item_id, launch_attempt="fixture-1", dispatched_at=dispatched,
                                         window=AttemptWindow(at(-10), at(80)), limit_reached_at=at(60), factory_spans=[
        ("poll_rolled_back", at(-9), at(-2)), ("provider_blocked", at(10), at(22))])

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=[attempt], item_identity={item_id: ("o/a1", 1)})

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    section, *_ = await snapshots._time_went(db, campaign, [("o/a1", 1)], [], AS_OF, [])
    assert section.factory_results == [(("o/a1", 1), Fraction(12 * 60), Fraction(60 * 60), 1)]


async def _case_factory_evidence_changes_miss_the_snapshot_cache(db, world):
    """V1 review 6100372271: a poll rollback or an owner-observation row, inserted or updated, rebuilds the snapshot."""
    from app.models.database import GithubOwnerObservationPause, OperationsFinding

    campaign = await _ci_campaign(db, world)
    first = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is first  # cached
    db.add(OperationsFinding(kind="poll_rolled_back", subject="repo:elsewhere/unwatched", detail="d", status="open",
                             occurrences=1, first_seen_at=T0, last_seen_at=T0))
    await db.commit()
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is first  # not this campaign's
    finding = OperationsFinding(kind="poll_rolled_back", subject="repo:o/a1", detail="d", status="open", occurrences=1,
                                first_seen_at=T0, last_seen_at=T0)
    db.add(finding)
    await db.commit()
    second = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert second is not first
    finding.resolved_at = T0 + timedelta(minutes=20)
    await db.commit()
    third = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert third is not second
    pause = GithubOwnerObservationPause(work_item_id=world.items["a1", 1], wait_key="k", authority_sha256="a",
                                        status="waiting", deadline=T0 + timedelta(hours=1), notice_status="sent",
                                        created_at=T0)
    db.add(pause)
    await db.commit()
    fourth = await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF)
    assert fourth is not third
    pause.paused_at, pause.status = T0 + timedelta(minutes=5), "paused"
    await db.commit()
    assert await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF) is not fourth


# v4.4.1: "Waits on a decision" counts decisions, not Mail replies or answers on screen
@pytest.mark.invariant
@pytest.mark.parametrize(("stages", "counted"), [
    (["decision", "effort", "ceiling", "hold"], True),
    (["mail", "input", "dispatch", "pause", "pending", "a_new_stage"], False),
], ids=["counted", "not_counted"])
def test_only_a_wait_for_a_decision_counts_as_a_decision_wait(stages, counted):
    # Scenario: every stage of each outcome, keeping both checks per stage (was 10 parametrized cases).
    _run_rows(_case_only_a_wait_for_a_decision_counts_as_a_decision_wait,
              [{"stage": stage, "counted": counted} for stage in stages])


def _case_only_a_wait_for_a_decision_counts_as_a_decision_wait(stage, counted):
    from types import SimpleNamespace
    assert snapshots._is_decision_wait(SimpleNamespace(group="waiting", stage=stage)) is counted
    assert snapshots._is_decision_wait(SimpleNamespace(group="process", stage=stage)) is False


def _suite_time(at):
    return at.replace(tzinfo=UTC).isoformat()


def _suite_commit(sha, at, *parents):
    return {"sha": sha, "commit": {"committer": {"date": _suite_time(at)}},
            "parents": [{"sha": parent} for parent in parents]}


class _SuiteHistory(FakeGithub):
    def __init__(self):
        super().__init__(labelled=_client().labelled)
        self.cutoff = T0 + timedelta(days=5)
        self.tip, self.merge, self.base, self.side = (character * 40 for character in "abcd")
        self.merge_time = self.cutoff - timedelta(hours=8)
        self.history = [
            _suite_commit(self.tip, self.cutoff + timedelta(hours=1), self.merge),
            _suite_commit(self.merge, self.merge_time, self.base, self.side),
            _suite_commit(self.side, self.cutoff - timedelta(days=2), self.base),
            _suite_commit(self.base, T0 - timedelta(hours=2)),
        ]
        self.push_queries = []
        self.pull_numbers = {42}
        self.linked_checks = {104: (self.side, 200)}
        self.workflow_path = ".github/workflows/build.yml"
        self.push_runs = [
            (100, T0 - timedelta(hours=1), self.base, self.workflow_path),
            (101, T0 + timedelta(hours=1), self.base, self.workflow_path),
            (102, self.merge_time + timedelta(hours=1), self.merge, self.workflow_path),
            (103, self.cutoff + timedelta(hours=2), self.tip, self.workflow_path),
        ]

    @asynccontextmanager
    async def test_evidence_session(self):
        yield self

    async def get_ref(self, owner, repo, branch, *, token):
        assert (owner, repo, branch) == ("o", "a1", "release/historical")
        return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": self.tip}}

    async def read_suite_commit_page(self, owner, repo, head_sha, *, token):
        assert (owner, repo, head_sha) == ("o", "a1", self.tip)
        return self.history

    async def get_pull(self, owner, repo, number):
        pull = await self.read_test_evidence_object(f"/repos/{owner}/{repo}/pulls/{number}", token=None)
        return {**pull, "state": "closed"}

    async def read_test_evidence_object(self, endpoint, *, token, params=None):
        if endpoint.startswith("/repos/o/a1/pulls/"):
            number = int(endpoint.rsplit("/", 1)[1])
            assert number in self.pull_numbers
            return {"number": number, "merged": True, "merged_at": _suite_time(self.merge_time),
                    "merge_commit_sha": self.merge, "commits": 2, "additions": 75, "deletions": 25,
                    "base": {"ref": "release/historical", "sha": self.side, "repo": {"full_name": "o/a1"}}}
        if endpoint.startswith("/repos/o/a1/check-runs/"):
            check_id = int(endpoint.rsplit("/", 1)[1])
            sha, run_id = self.linked_checks[check_id]
            return {"id": check_id, "head_sha": sha, "name": "unit", "status": "completed",
                    "app": {"id": ACTIONS_APP_ID, "slug": "github-actions"},
                    "details_url": f"https://github.com/o/a1/actions/runs/{run_id}/job/{check_id}"}
        assert endpoint == "/repos/o/a1/actions/runs"
        assert params["branch"] == "release/historical" and params["event"] == "push"
        assert params["status"] == "completed" and params["per_page"] == 100
        self.push_queries.append(params)
        lower, upper = [datetime.fromisoformat(value) for value in params["created"].split("..")]
        runs = []
        for identity, at, sha, workflow_path in self.push_runs:
            if lower <= at.replace(tzinfo=UTC) <= upper:
                runs.append({"id": identity, "run_attempt": 1, "head_sha": sha, "created_at": _suite_time(at),
                             "name": "Build", "path": workflow_path, "event": "push",
                             "head_branch": "release/historical", "status": "completed",
                             "repository": {"full_name": "o/a1"}})
        offset = (params["page"] - 1) * params["per_page"]
        return {"workflow_runs": runs[offset:offset + params["per_page"]], "total_count": len(runs)}


async def test_suite_growth_resolves_first_parent_anchors_at_the_historical_cutoff():
    client = _SuiteHistory()
    history = await suite_metrics._first_parent_history(client, "o", "a1", "release/historical", T0, None)
    assert [commit.sha for commit in history] == [client.tip, client.merge, client.base]
    assert suite_metrics._anchor(history, T0).sha == client.base
    assert suite_metrics._anchor(history, client.cutoff).sha == client.merge
    assert suite_metrics._anchor(history, T0 - timedelta(days=1)) is None
    pull = await suite_metrics._read_pull(client, "o/a1", 42, T0, client.cutoff, None)
    assert pull.base_sha == client.side
    assert suite_metrics._previous_base(pull, {commit.sha: commit for commit in history}, client.cutoff) == client.base
    one_parent = suite_metrics._Commit(client.merge, client.merge_time, (client.base,))
    assert suite_metrics._previous_base(pull, {client.merge: one_parent}, client.cutoff) is None
    assert await suite_metrics._read_pull(client, "o/a1", 42, client.merge_time + timedelta(seconds=1),
                                          client.cutoff, None) is None
    assert await suite_metrics._read_pull(client, "o/a1", 42, T0, client.merge_time - timedelta(seconds=1), None) is None

    client.history[1] = _suite_commit(client.merge, client.cutoff + timedelta(hours=2), client.base, client.side)
    skewed = await suite_metrics._first_parent_history(client, "o", "a1", "release/historical", T0, None)
    assert skewed == []


async def _suite_review_result(client, names):
    scope = SimpleNamespace(
        repo_owner="o", repo_name="a1", base_ref="origin/release/historical", github_auth_mode="ambient",
        delivery_policy={},
        test_suites=[{"name": name, "workflow": "Build", "job": name,
                      "detector": "pytest", "source_globs": ["tests/test_*.py"]} for name in names],
    )
    merges = {("o/a1", number): (f"o/a1/pull/{number}", client.merge_time) for number in client.pull_numbers}
    growth = await suite_metrics.collect_campaign_suite_growth(
        client, ["o/a1"], {"o/a1": [scope]}, merges, [], 0, T0, client.cutoff, membership_complete=True,
    )
    return growth.repositories[0]


async def test_suite_growth_keeps_missing_and_incompatible_counts_explicit(monkeypatch):
    before, after = "a" * 40, "b" * 40
    reported = suite_metrics.SuiteCount(value=12, unit="test_cases", source="report", sha=before)
    old = suite_metrics.SuiteCount(value=0, unit="test_definitions", source="source", sha=before)
    new = suite_metrics.SuiteCount(value=20, unit="test_definitions", source="source", sha=after)
    measured = {before: [(T0, reported)]}
    assert suite_metrics._count_pair(measured, {after: new}, before, after, T0, AS_OF) == (reported, new)
    assert suite_metrics._count_pair(measured, {before: old, after: new}, before, after, T0, AS_OF) == (old, new)
    assert suite_metrics._count_pair({}, {}, before, after, T0, AS_OF) == (None, None)
    assert suite_metrics._size_totals([old, None])[1].model_dump() == {
        "unit": "test_definitions", "value": 0, "known_suites": 1, "expected_suites": 2,
    }
    daily = suite_metrics._size_totals([old, reported, None])
    assert [(row.unit, row.value, row.known_suites, row.expected_suites) for row in daily] == [
        ("test_cases", 12, 1, 3), ("test_definitions", 0, 1, 3),
    ]
    end_report = suite_metrics.SuiteCount(value=35, unit="test_cases", source="check_output", sha=after)
    suites = [suite_metrics.SuiteGrowth(
        name=name, workflow="Build", job=name, required=False, start=start, end=end,
        first_two_days=suite_metrics.RuntimeSummary(), last_two_days=suite_metrics.RuntimeSummary(),
    ) for name, start, end in [("cases", reported, end_report), ("definitions", old, new), ("mixed", reported, new)]]
    totals = suite_metrics._growth_totals(suites)
    assert [(row.unit, row.start, row.end, row.change, row.known_suites, row.expected_suites) for row in totals] == [
        ("test_cases", 12, 35, 23, 1, 3), ("test_definitions", 0, 20, 20, 1, 3),
    ]
    unknown = suite_metrics._pull_summary({}, 2)[0]
    assert (unknown.bands, unknown.median, unknown.known_pulls, unknown.expected_pulls) == (None, None, 0, 2)

    async def evidence(reader, owner, repo, suite, sha, *, token, run_id=None, run_attempt=None, source_cache=None):
        source, count, started = "unknown", None, None
        if run_id is None:
            if suite.name == "definitions" or suite.name == "mixed" and sha == reader.merge:
                source, count = "source", 5 if sha == reader.base else 15
        elif suite.name == "cases" or suite.name == "mixed" and sha == reader.base:
            source, count = "report", 6 if sha == reader.base else 30
            started = next(at for identity, at, _, _ in reader.push_runs if identity == run_id).replace(tzinfo=UTC)
        return RepositoryTestEvidence(
            "o/a1", suite.workflow, suite.job, sha, source, SuiteCounts(count) if count is not None else None,
            job_seconds=30 if started else None, job_started_at=started,
            job_completed_at=started + timedelta(seconds=30) if started else None,
        )

    monkeypatch.setattr(suite_metrics, "observe_repository_test_evidence", evidence)
    for names in [("mixed",), ("cases", "absent"), ("cases", "definitions")]:
        row = await _suite_review_result(_SuiteHistory(), names)
        assert [(pull.known_pulls, pull.expected_pulls, pull.bands) for pull in row.pulls] == [(0, 1, None)] * 2, names
        if names == ("mixed",):
            suite = row.suites[0]
            assert (suite.start.unit, suite.end.unit, suite.change) == ("test_cases", "test_definitions", None)

    client = _SuiteHistory()
    row = await _suite_review_result(client, ("cases",))
    assert row.pulls[0].known_pulls == 1
    client.pull_numbers.add(43)
    row = await _suite_review_result(client, ("cases",))
    assert [(pull.known_pulls, pull.expected_pulls) for pull in row.pulls] == [(0, 2)] * 2
    assert "previous_merge_base_unknown" in row.unknown_reasons

    client = _SuiteHistory()
    client.push_runs.append((106, client.merge_time + timedelta(hours=2), client.merge, ".github/workflows/other.yml"))
    row = await _suite_review_result(client, ("cases",))
    assert "workflow_name_ambiguous" in row.unknown_reasons
    assert (row.suites[0].start, row.suites[0].end, row.suites[0].last_two_days.n) == (None, None, 0)


async def test_suite_growth_prioritizes_anchors_and_both_windows_in_a_large_run_pool(monkeypatch):
    import asyncio

    client = _SuiteHistory()
    shards = [f"Test shard {number} of 4" for number in range(1, 5)]
    static = "Browser tests"
    recent = client.merge_time + timedelta(hours=2)
    client.history[1] = _suite_commit(client.merge, client.merge_time, client.side)
    client.push_runs.extend([
        (104, recent - timedelta(hours=12), client.side, client.workflow_path),
        (105, recent, client.merge, client.workflow_path),
        *((identity, T0 + timedelta(hours=2, seconds=identity), client.base, client.workflow_path)
          for identity in range(1000, 1000 + suite_metrics._MAX_RUNS + 1)),
    ])
    push_times = {identity: at for identity, at, _, _ in client.push_runs}
    headline_reads = set()
    stalled = asyncio.Event()

    async def evidence(reader, owner, repo, suite, sha, *, token, run_id=None, run_attempt=None, source_cache=None):
        if run_id is None:
            assert suite.name == static
            if sha in {reader.base, reader.merge}:
                headline_reads.add((static, sha))
            return RepositoryTestEvidence("o/a1", suite.workflow, suite.job, sha, "source",
                                          SuiteCounts(120 if sha == reader.base else 122))
        if run_id >= 1000:
            assert headline_reads == {(name, head) for name in [*shards, static]
                                      for head in [reader.base, reader.merge]}
            await stalled.wait()
        if suite.name == static:
            if run_id not in {101, 104}:
                return RepositoryTestEvidence("o/a1", suite.workflow, suite.job, sha, "unknown", None)
            source, count, seconds = "check_output", 7, 42
        else:
            shard = shards.index(suite.name) + 1
            if run_id in {100, 102, 105}:
                headline_reads.add((suite.name, sha))
            source, count, seconds = "report", (1000 if sha == reader.base else 900) + shard, 50 + shard
        at = push_times[run_id].replace(tzinfo=UTC)
        return RepositoryTestEvidence("o/a1", suite.workflow, suite.job, sha, source, SuiteCounts(count),
                                      job_seconds=seconds, job_started_at=at,
                                      job_completed_at=at + timedelta(seconds=seconds))

    monkeypatch.setattr(suite_metrics, "observe_repository_test_evidence", evidence)
    monkeypatch.setattr(suite_metrics, "_SUITE_HISTORY_RUN_SECONDS", 0.2)
    scope = SimpleNamespace(
        repo_owner="o", repo_name="a1", base_ref="origin/release/historical", github_auth_mode="ambient",
        delivery_policy={},
        test_suites=[
            *({"name": name, "workflow": "Build", "job": name, "artifact_glob": f"test-shard-{i}-attempt-*",
               "report_glob": f"**/junit-{i}.xml"} for i, name in enumerate(shards, 1)),
            {"name": static, "workflow": "Build", "job": static, "detector": "playwright",
             "source_globs": ["browser/**/*.spec.ts"]},
        ],
    )
    growth = await suite_metrics.collect_campaign_suite_growth(
        client, ["o/a1"], {"o/a1": [scope]}, {}, [], 0, T0, client.cutoff, membership_complete=True,
    )
    row = growth.repositories[0]
    for i, suite in enumerate(row.suites[:4], 1):
        assert (suite.start.value, suite.start.sha, suite.start.source) == (1000 + i, client.base, "report")
        assert (suite.end.value, suite.end.sha, suite.end.source) == (900 + i, client.merge, "report")
        assert (suite.first_two_days.n, suite.first_two_days.median_seconds) == (1, 50 + i)
        assert suite.first_two_days.unknown > 0
        assert (suite.last_two_days.n, suite.last_two_days.median_seconds) == (3, 50 + i)
    browser = row.suites[-1]
    assert (browser.start.value, browser.end.value, browser.end.unit) == (120, 122, "test_definitions")
    assert (browser.first_two_days.n, browser.last_two_days.n, browser.last_two_days.median_seconds) == (1, 1, 42)
    assert {"suite_run_observation_limit", "suite_run_history_observation_limit"} <= set(row.unknown_reasons)


async def test_suite_runtime_excludes_zero_and_source_counts(monkeypatch):
    at = T0 + timedelta(hours=1)
    sha = "a" * 40
    rows = []
    positive = [("report", 3, seconds) for seconds in (10, 20, 30, 40, 50, 60, 70)]
    for identity, (source, value, seconds) in enumerate(
        [*positive, ("check_output", 12, 120), ("report", 0, 999), ("source", 200, None)], 1,
    ):
        run = suite_metrics._Run(identity, 1, sha, at, "Build", ".github/workflows/build.yml")
        rows.append((run, RepositoryTestEvidence("o/a1", "Build", "unit", sha, source, SuiteCounts(value),
                                                job_seconds=seconds, job_started_at=at.replace(tzinfo=UTC))))
    assert suite_metrics._runtime(rows, T0, AS_OF).model_dump() == {
        "median_seconds": 45, "p85_seconds": 70, "n": 8, "unknown": 1,
    }
    assert suite_metrics._runtime(rows, T0, at, end_exclusive=True).n == 0

    async def crosses_cutoff(*args, **kwargs):
        return RepositoryTestEvidence(
            "o/a1", "Build", "unit", sha, "report", SuiteCounts(15), job_seconds=120,
            job_started_at=(AS_OF - timedelta(minutes=1)).replace(tzinfo=UTC),
            job_completed_at=(AS_OF + timedelta(minutes=1)).replace(tzinfo=UTC),
        )

    monkeypatch.setattr(suite_metrics, "observe_repository_test_evidence", crosses_cutoff)
    scope = SimpleNamespace(repo_owner="o", repo_name="a1")
    suite = RepositoryTestSuite(name="unit", workflow="Build", job="unit")
    run = suite_metrics._Run(12, 1, sha, AS_OF - timedelta(minutes=1), "Build", ".github/workflows/build.yml")
    assert await suite_metrics._observe_run(_SuiteHistory(), scope, suite, run, AS_OF, None) is None


async def test_suite_growth_bands_use_net_counts_and_link_the_top_five():
    pulls = [suite_metrics.PullGrowth(url=f"https://github.com/o/a1/pull/{i}", merge_sha="a" * 40,
                                     previous_base_sha="b" * 40, net_tests=count, changed_lines=100)
             for i, count in enumerate((-2, 0, 1, 5, 6, 20, 21, 51), 1)]
    summary = suite_metrics._pull_summary({"test_cases": pulls}, 9)[0]
    assert summary.bands == {"below 0": 1, "0": 1, "1–5": 2, "6–20": 2, "over 20": 2}
    assert summary.median == 5.5
    assert [pull.url.rsplit("/", 1)[1] for pull in summary.top] == ["8", "7", "6", "5", "4"]
    assert summary.net_tests_per_100_lines == 12.75
    assert (summary.known_pulls, summary.expected_pulls, summary.pulls_with_changed_lines) == (8, 9, 8)


async def test_frozen_snapshot_adds_suite_growth_and_retains_original_payload(db, world, monkeypatch):
    client = _SuiteHistory()
    check_line_at = client.merge_time + timedelta(hours=2)
    late_pull_at = client.merge_time + timedelta(hours=3)
    client.push_runs.append((106, check_line_at, client.merge, client.workflow_path))
    client.linked_checks[105] = (client.merge, 201)
    scope = await db.get(TeamGithubScope, world.scopes["a1"])
    scope.created_at = T0 - timedelta(days=1)
    scope.base_ref = "origin/release/current"
    scope.test_suites = [{"name": name, "workflow": "Build", "job": name} for name in ("unit", "optional")]
    scope.delivery_policy = {"required_checks": [{"name": "unit"}]}
    unconfigured = await db.get(TeamGithubScope, world.scopes["a2"])
    unconfigured.created_at = scope.created_at
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    await _record_merge_fixture(db, world.items[("a1", 2)], observed_at=client.merge_time,
                                fact_time=client.merge_time, artifact="o/a1/pull/42")
    for check_id, started in ((104, 7200), (105, int((late_pull_at - T0).total_seconds()))):
        check = _ci_run(world, check_id, pr=42, head=client.linked_checks[check_id][0], name="unit", started=started,
                        completed=started + 45, workflow=client.workflow_path)
        check.workflow_name = "Build"
        check.run_attempt = 1
        db.add(check)
    await db.commit()

    async def observe(reader, owner, repo, suite, sha, *, token, run_id, run_attempt):
        assert reader is client and (owner, repo, run_attempt) == ("o", "a1", 1)
        count, seconds, started = {
            100: (6, 30, T0 - timedelta(hours=1)), 101: (0, None, T0 + timedelta(hours=1)),
            102: (30, 45, client.merge_time + timedelta(hours=1)),
            106: (90, 45, check_line_at),
            200: (12, 20, T0 + timedelta(hours=2)),
            201: (80, 45, late_pull_at),
        }[run_id]
        if suite.name == "optional":
            count, seconds = 2, 480
        check_id = {200: 104, 201: 105}.get(run_id)
        return RepositoryTestEvidence(
            "o/a1", "Build", suite.job, sha, "check_output" if run_id == 106 else "report", SuiteCounts(count),
            job_seconds=seconds, job_id=check_id, check_run_id=check_id,
            job_started_at=started.replace(tzinfo=UTC),
            job_completed_at=(started + timedelta(seconds=seconds or 1)).replace(tzinfo=UTC),
        )

    monkeypatch.setattr(suite_metrics, "observe_repository_test_evidence", observe)
    assert (await snapshots.build_snapshot(db, campaign, client)).ci.suite_growth is None
    first = await freeze_snapshot(db, campaign, client, actor=OPERATOR, as_of=client.cutoff)
    growth = first.ci.suite_growth
    row, missing = growth.repositories
    assert (row.branch, row.start_sha, row.end_sha) == ("release/historical", client.base, client.merge)
    assert missing.unknown_reasons == ["suites_not_configured"]
    suite, optional = row.suites
    assert (suite.start.value, suite.end.value, suite.change, suite.change_percent) == (6, 30, 24, 400)
    assert suite.end.source == "report"
    assert (suite.first_two_days.n, suite.first_two_days.median_seconds) == (1, 20)
    assert (suite.last_two_days.n, suite.last_two_days.median_seconds) == (3, 45)
    assert suite.required and not optional.required
    assert optional.last_two_days.median_seconds == 480
    assert growth.pulls[0].bands["over 20"] == 1
    assert growth.pulls[0].top[0].previous_base_sha == client.base
    slowest = growth.daily[-1].slowest_required_suite
    assert (slowest.suite, slowest.median_seconds) == ("unit", 45)
    assert row.daily[-1].suite_counts["unit"] == suite.end
    assert (growth.repositories_with_counts, growth.expected_repositories) == (1, 2)
    assert client.push_queries

    frozen = await snapshots._first(db, campaign.id)
    old_payload = {**frozen.payload, "ci": dict(frozen.payload["ci"])}
    old_payload["ci"].pop("suite_growth")
    assert snapshots.metrics_digest(frozen.payload) == snapshots.metrics_digest(old_payload)
    frozen.payload = old_payload
    await db.commit()  # represent a version frozen before suite growth existed
    assert snapshots.Snapshot.model_validate(old_payload).ci.suite_growth is None
    recomputed = await snapshots.recompute(db, campaign, client, actor=OPERATOR, observed_at=client.cutoff)
    assert recomputed.ci.suite_growth == growth
    assert (await snapshots._first(db, campaign.id)).payload == old_payload
