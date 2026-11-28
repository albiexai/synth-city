"""#1258 (part 1 of 4): the diagnosis on each ranked bottleneck stage, "Investigate" and rule 4 (design §5).

Every ranked stage in both windows, and each window's largest observed stage, carries a diagnosis: the outcome of each
rule that applies to its stage (fired, not fired, or not evaluable with a reason, never a negative it can't show), and,
when no rule fired, "Investigate" naming the stage's responsible actor. A rule gives evidence and a lever, never a value
or a repository-specific change. Rule 4 (flaky check) is implemented; rules 1, 2, 3 and 5 are pending (#1496, #1497,
#1495). Rule 4's evidence is campaign-wide, so the last-4-hours window never borrows it.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

from app.models.schemas import FactoryMetricSample
from app.services import campaign_snapshot_service as snapshots
from app.services import retro_diagnosis_service as diagnosis
from app.services.retro_bottleneck_service import RankingAttempt, build_bottlenecks
from app.services.retro_stage_engine import AttemptWindow, StageInterval

START = datetime(2026, 11, 26)
AS_OF = START + timedelta(hours=10)
CHECK = "o/a1[github-actions]:Compile"  # the collector's actor for a required check (#1418)


def _at(minutes):
    return START + timedelta(minutes=minutes)


def _rankings(*, items=5):
    """Five issues whose decision wait, required check and review all fall in both windows."""
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(_at(0), _at(600)), [
        StageInterval("waiting", "decision", "leader", _at(400), _at(470)),
        StageInterval("process", "required_check", CHECK, _at(470), _at(540)),
        StageInterval("process", "review", "V1", _at(540), _at(590)),
    ]) for issue in range(items)]
    return build_bottlenecks(attempts, start=START, as_of=AS_OF, group_coverage={"waiting": "full", "process": "full"},
                             unknown_reasons=[])


def _sample(value, *, count=10, coverage="full", reasons=()):
    return FactoryMetricSample(name="flaky_heads", counting_unit="pull_request_head", value=value, sample_count=count,
                               coverage=coverage, unknown_reasons=list(reasons))


def _outcome(flaky, *, repository="o/a1", app_slug="github-actions", name="Compile", app_id=15368):
    return snapshots.CheckOutcomeRow(repository=repository, app_id=app_id, app_slug=app_slug, check_name=name,
                                     reruns=_sample(0), flaky_heads=flaky)


def _stage(result, window, stage):
    return next(row for row in getattr(result, window).stages if row.stage == stage)


def _rule(stage_row, rule):
    return next(outcome for outcome in stage_row.diagnosis.rules if outcome.rule == rule)


# Rule 4: flaky check
def test_rule_4_fires_at_three_flaky_heads_with_its_evidence_and_lever():
    result = diagnosis.diagnose(_rankings(), [_outcome(_sample(3, count=12))])
    check = _stage(result, "whole_campaign", "required_check")
    flaky = _rule(check, "flaky_check")
    assert flaky.state == "fired"
    assert flaky.condition == ("3 or more distinct pull-request heads each show a failure followed by a pass for the "
                               "same check.")
    assert (flaky.lever, flaky.lever_name) == ("repository_change", "known-flakes policy")
    [evidence] = flaky.evidence
    assert (evidence.measure, evidence.count, evidence.sample_count, evidence.unit, evidence.window,
            evidence.coverage) == ("flaky_heads", 3, 12, "pull_request_head", "whole_campaign", "full")
    assert check.diagnosis.investigate_actor is None  # a rule fired


def test_rule_4_does_not_fire_below_three_with_full_coverage():
    result = diagnosis.diagnose(_rankings(), [_outcome(_sample(2))])
    check = _stage(result, "whole_campaign", "required_check")
    assert (_rule(check, "flaky_check").state, _rule(check, "flaky_check").reason) == ("not_fired", None)
    assert check.diagnosis.investigate_actor == CHECK


def test_rule_4_fires_on_a_partial_count_that_already_reaches_three():
    flaky = _rule(_stage(diagnosis.diagnose(_rankings(), [_outcome(_sample(4, coverage="partial",
                                                                            reasons=["gap"]))]),
                         "whole_campaign", "required_check"), "flaky_check")
    assert (flaky.state, flaky.evidence[0].coverage) == ("fired", "partial")  # a lower bound


@pytest.mark.parametrize(("outcomes", "reason"), [
    ([_outcome(_sample(2, coverage="partial", reasons=["gap"]))], "flaky_heads_partial"),
    ([_outcome(_sample(None, coverage="unavailable", reasons=["gap"]))], "flaky_heads_unknown"),
    ([_outcome(_sample(5), name="Other")], "check_outcomes_not_recorded"),
    (None, "ci_not_recorded")])
def test_rule_4_is_not_evaluable_rather_than_negative_when_its_evidence_is_incomplete(outcomes, reason):
    check = _stage(diagnosis.diagnose(_rankings(), outcomes), "whole_campaign", "required_check")
    flaky = _rule(check, "flaky_check")
    assert (flaky.state, flaky.reason) == ("not_evaluable", reason)
    assert check.diagnosis.investigate_actor == CHECK
    if reason == "flaky_heads_unknown":
        assert flaky.evidence[0].count is None  # unknown, never zero
        assert flaky.evidence[0].coverage == "unavailable"  # as recorded, never relabelled partial (V1 review 499)


def test_rule_4_never_pools_apps_that_share_the_stage_s_actor():
    """V1 review 499: per-app counts can't show how many distinct heads the stage covers."""
    rows = [_outcome(_sample(3), app_id=1), _outcome(_sample(3), app_id=2)]  # one actor, two recorded apps
    flaky = _rule(_stage(diagnosis.diagnose(_rankings(), rows), "whole_campaign", "required_check"), "flaky_check")
    assert (flaky.state, flaky.reason, flaky.evidence) == ("not_evaluable", "check_identity_ambiguous", [])


def test_rule_4_keeps_the_row_s_partial_coverage():
    flaky = _rule(_stage(diagnosis.diagnose(_rankings(), [_outcome(_sample(1, coverage="partial", reasons=["g"]))]),
                         "whole_campaign", "required_check"), "flaky_check")
    assert (flaky.state, flaky.evidence[0].count, flaky.evidence[0].coverage) == ("not_evaluable", 1, "partial")


def test_rule_4_matches_a_check_without_an_app_by_the_collector_s_actor():
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(_at(0), _at(600)), [
        StageInterval("process", "required_check", "o/a1:Compile", _at(470), _at(540))]) for issue in range(5)]
    result = diagnosis.diagnose(build_bottlenecks(attempts, start=START, as_of=AS_OF, unknown_reasons=[],
                                                  group_coverage={"waiting": "full", "process": "full"}),
                                [_outcome(_sample(3), app_slug=None)])
    assert _rule(_stage(result, "whole_campaign", "required_check"), "flaky_check").state == "fired"


def test_the_last_four_hours_never_borrow_whole_campaign_evidence():
    result = diagnosis.diagnose(_rankings(), [_outcome(_sample(9))])
    check = _stage(result, "last_four_hours", "required_check")
    flaky = _rule(check, "flaky_check")
    assert (flaky.state, flaky.reason, flaky.evidence) == ("not_evaluable", "evidence_whole_campaign_only", [])
    assert check.diagnosis.investigate_actor == CHECK


# The pending rules
def test_the_pending_rules_are_not_evaluable_with_their_issue_in_both_windows():
    result = diagnosis.diagnose(_rankings(), [_outcome(_sample(0))])
    for window in ("whole_campaign", "last_four_hours"):
        check = _stage(result, window, "required_check")
        assert {(o.rule, o.state, o.reason) for o in check.diagnosis.rules if o.rule != "flaky_check"} == {
            ("required_check_dominates", "not_evaluable", "rule_pending:#1495"),
            ("queue_under_load", "not_evaluable", "rule_pending:#1495")}
        decision = _stage(result, window, "decision")
        assert [(o.rule, o.state, o.reason) for o in decision.diagnosis.rules] == [
            ("correction_batches_wait", "not_evaluable", "rule_pending:#1496")]
        assert decision.diagnosis.investigate_actor == "leader"


def test_the_pending_conditions_follow_their_defining_issues():
    conditions = {rule.rule: rule.condition for rule in diagnosis.RULES}
    assert conditions["effort_ceiling_factory"] == (  # #1497
        "An item that reached its effort limit or ceiling has 20% or more of its measured effort overlapping recorded "
        "factory-caused intervals.")
    assert "25% or more of waiting time across 5 or more items" in conditions["correction_batches_wait"]  # #1496


def test_the_effort_and_ceiling_stages_carry_rule_2_pending():
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(_at(0), _at(600)), [
        StageInterval("waiting", "ceiling", "supervisor", _at(400), _at(470)),
        StageInterval("waiting", "effort", "leader", _at(470), _at(540))]) for issue in range(5)]
    result = diagnosis.diagnose(build_bottlenecks(attempts, start=START, as_of=AS_OF, unknown_reasons=[],
                                                  group_coverage={"waiting": "full", "process": "full"}), [])
    for stage in ("ceiling", "effort"):
        row = _stage(result, "whole_campaign", stage)
        assert [(o.rule, o.state, o.reason) for o in row.diagnosis.rules] == [
            ("effort_ceiling_factory", "not_evaluable", "rule_pending:#1497")]


# Investigate
def test_a_stage_no_rule_covers_says_investigate_with_its_actor_in_both_windows():
    result = diagnosis.diagnose(_rankings(), [])
    for window in ("whole_campaign", "last_four_hours"):
        review = _stage(result, window, "review")
        assert (review.diagnosis.rules, review.diagnosis.investigate_actor) == ([], "V1")


def test_every_ranked_stage_and_the_largest_observed_carry_a_diagnosis():
    result = diagnosis.diagnose(_rankings(), [])
    for window in (result.whole_campaign, result.last_four_hours):
        assert window.stages and all(stage.diagnosis is not None for stage in window.stages)
        assert window.largest_observed.diagnosis is not None
    quiet = diagnosis.diagnose(_rankings(items=2), [])  # below the thresholds: only the largest observed
    assert quiet.whole_campaign.stages == [] and quiet.whole_campaign.largest_observed.diagnosis is not None


# No value, no repository-specific change
@pytest.mark.parametrize("flaky", [_sample(3), _sample(2), _sample(None, coverage="unavailable", reasons=["gap"])])
def test_no_rule_outcome_carries_a_value_or_a_repository_specific_change(flaky):
    result = diagnosis.diagnose(_rankings(), [_outcome(flaky)])
    outcomes = [outcome for window in (result.whole_campaign, result.last_four_hours)
                for stage in [*window.stages, window.largest_observed] for outcome in stage.diagnosis.rules]
    assert {o.rule for o in outcomes} == {"flaky_check", "required_check_dominates", "queue_under_load",
                                          "correction_batches_wait"}
    for outcome in outcomes:
        assert set(type(outcome).model_fields) == {"rule", "condition", "state", "lever", "lever_name", "evidence",
                                                   "reason"}  # no value or prescription field
        assert outcome.lever in ("standing_decision", "setting", "repository_change")
        assert not re.search(r"\d", outcome.lever_name)  # the lever names no value
        assert "o/a1" not in outcome.lever_name and "Compile" not in outcome.lever_name  # nor this repository


# The snapshot
def test_a_frozen_v8_stage_without_a_diagnosis_reads_back_as_none():
    stored = _rankings().model_dump(mode="json")
    for window in ("whole_campaign", "last_four_hours"):
        for stage in [*stored[window]["stages"], stored[window]["largest_observed"]]:
            stage.pop("diagnosis")
    restored = type(_rankings()).model_validate(stored)
    assert all(stage.diagnosis is None for stage in restored.whole_campaign.stages)


def test_the_calculation_version_includes_the_v9_diagnosis():
    prefix, version = snapshots.CALCULATION_VERSION.rsplit("-v", 1)
    assert prefix == "campaign-snapshot" and int(version) >= 9


from tests.agent_teams.test_campaign_record import db, world  # noqa: F401  (fixtures)
from tests.agent_teams.test_campaign_snapshot import AS_OF as SNAPSHOT_AS_OF
from tests.agent_teams.test_campaign_snapshot import _ci_campaign, _ci_run, _client


async def _built(db, world, monkeypatch, runs):
    """The real build over ``runs``; the stub only supplies the ranked stage for o/a1 Compile."""
    campaign = await _ci_campaign(db, world)
    db.add_all(runs)
    await db.commit()
    original = snapshots._time_went

    async def ranked(*args, **kwargs):
        section, _, waits, placed = await original(*args, **kwargs)
        attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(SNAPSHOT_AS_OF - timedelta(hours=3),
                                                                  SNAPSHOT_AS_OF), [
            StageInterval("process", "required_check", CHECK, SNAPSHOT_AS_OF - timedelta(hours=2),
                          SNAPSHOT_AS_OF)]) for issue in range(5)]
        return section, build_bottlenecks(attempts, start=SNAPSHOT_AS_OF - timedelta(days=1), as_of=SNAPSHOT_AS_OF,
                                          group_coverage={"waiting": "full", "process": "full"},
                                          unknown_reasons=[]), waits, placed

    monkeypatch.setattr(snapshots, "_time_went", ranked)
    snapshots.clear_cache()
    built = await snapshots.build_snapshot(db, campaign, _client(), as_of=SNAPSHOT_AS_OF, cached=False)
    return [_stage(built.bottlenecks, w, "required_check") for w in ("whole_campaign", "last_four_hours")]


def _fail_then_pass(world, base, head, *, app_id=None):
    runs = [_ci_run(world, base, head=head * 40, outcome="failure", completed=40),
            _ci_run(world, base + 1, head=head * 40, queued=40, started=60, completed=130)]
    for run in runs:
        run.app_id = run.app_id if app_id is None else app_id
    return runs


@pytest.mark.asyncio
async def test_a_snapshot_diagnoses_both_windows_from_its_own_ci_section(db, world, monkeypatch):
    """Three distinct heads fail then pass, one of them twice: three heads, not four."""
    runs = [*_fail_then_pass(world, 1, "a"), *_fail_then_pass(world, 3, "b"), *_fail_then_pass(world, 5, "c"),
            *_fail_then_pass(world, 7, "a")]  # a second cycle on head a counts once
    whole, recent = await _built(db, world, monkeypatch, runs)
    assert (_rule(whole, "flaky_check").state, _rule(whole, "flaky_check").evidence[0].count) == ("fired", 3)
    assert _rule(recent, "flaky_check").reason == "evidence_whole_campaign_only"


@pytest.mark.asyncio
async def test_a_snapshot_never_fires_on_one_head_seen_through_three_apps(db, world, monkeypatch):
    """V1 review 499: three app ids with one slug, each failing then passing on the same head."""
    runs = [run for app_id, base in ((1, 1), (2, 3), (3, 5)) for run in _fail_then_pass(world, base, "a", app_id=app_id)]
    whole, _ = await _built(db, world, monkeypatch, runs)
    assert (_rule(whole, "flaky_check").state, _rule(whole, "flaky_check").reason) == (
        "not_evaluable", "check_identity_ambiguous")


@pytest.mark.asyncio
async def test_a_snapshot_keeps_unavailable_flaky_evidence_unavailable(db, world, monkeypatch):
    """V1 review 499: a failure and a success at the same time leave the order, and the count, unknown."""
    runs = [_ci_run(world, 1, outcome="failure", completed=40), _ci_run(world, 2, completed=40)]
    whole, _ = await _built(db, world, monkeypatch, runs)
    flaky = _rule(whole, "flaky_check")
    assert (flaky.state, flaky.reason, flaky.evidence[0].count, flaky.evidence[0].coverage) == (
        "not_evaluable", "flaky_heads_unknown", None, "unavailable")
