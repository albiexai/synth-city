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
from fractions import Fraction

import pytest

from app.models.database import GithubWorkItem
from app.models.schemas import FactoryMetricSample
from app.services import campaign_snapshot_service as snapshots
from app.services import retro_diagnosis_service as diagnosis
from app.services.retro_bottleneck_service import RankingAttempt, build_bottlenecks
from app.services.retro_stage_engine import AttemptWindow, StageInterval, WaitFacts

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


# Rule 3: one required check dominates (#1495)
SHARE_FULL = FactoryMetricSample(name="ci_item_time_share", counting_unit="fraction", value=0.3, sample_count=10)


def _dominates(*, items=10, total, exact="from_total", share=SHARE_FULL, window="whole_campaign", rows=None,
               rankings=None):
    exact = (Fraction(total) if total is not None else None) if exact == "from_total" else exact
    result = diagnosis.diagnose(rankings or _rankings(items=items), [], item_time_share=share, item_time_seconds=total,
                                item_time_exact=exact, required_checks=[_measure()] if rows is None else rows)
    return _rule(_stage(result, window, "required_check"), "required_check_dominates")


def test_rule_3_fires_when_one_check_takes_a_quarter_of_item_time_across_ten_items():
    rule = _dominates(total=10 * 4200 / 0.25)  # ten items, 70 minutes of the check each
    assert (rule.state, rule.lever, rule.lever_name) == ("fired", "repository_change", "the check's workflow")
    assert rule.condition == "One required check takes 25% or more of item time across 10 or more items."
    share, total = rule.evidence
    assert (share.measure, share.count, share.sample_count, share.unit, share.coverage) == (
        "check_item_time_share", pytest.approx(0.25), 10, "fraction", "full")
    assert (total.measure, total.count, total.unit) == ("item_time_seconds", 168000, "second")


@pytest.mark.parametrize(("items", "total"), [(10, 175000), (9, 9 * 4200 / 0.25)])
def test_rule_3_does_not_fire_below_a_quarter_or_below_ten_items(items, total):
    assert _dominates(items=items, total=total).state == "not_fired"


@pytest.mark.parametrize(("share", "total"), [
    (FactoryMetricSample(name="ci_item_time_share", counting_unit="fraction", value=None, coverage="unavailable"), 1e6),
    (FactoryMetricSample(name="ci_item_time_share", counting_unit="fraction", value=0.3, coverage="partial"), 1e6),
    (FactoryMetricSample(name="ci_item_time_share", counting_unit="fraction", value=None), 1e6),  # unknown, not full
    (SHARE_FULL, None), (SHARE_FULL, 0), (None, 1e6)])
def test_rule_3_is_not_evaluable_unless_the_item_time_share_is_full(share, total):
    rule = _dominates(total=total, share=share)
    assert (rule.state, rule.reason, rule.evidence) == ("not_evaluable", "item_time_share_unavailable", [])


@pytest.mark.parametrize(("rows", "reason"), [
    ("two_apps", "check_identity_ambiguous"), ("other_check", "check_measures_not_recorded"),
    ("none", "ci_not_recorded")])
def test_rule_3_needs_one_required_check_identity_behind_the_stage(rows, reason):
    """V1 review 505: two app ids with one slug, 12.5% each on five items, must not pool into a 25%, ten-item positive."""
    rows = {"two_apps": [_measure(), _measure(app_id=404)], "other_check": [_measure(name="Other")], "none": None}[rows]
    result = diagnosis.diagnose(_rankings(items=10), [], item_time_share=SHARE_FULL, item_time_seconds=168000,
                                item_time_exact=Fraction(168000), required_checks=rows)
    rule = _rule(_stage(result, "whole_campaign", "required_check"), "required_check_dominates")
    assert (rule.state, rule.reason, rule.evidence) == ("not_evaluable", reason, [])


def _millisecond_rankings(check_ms):
    """Ten 240.016 s attempts, each crediting ``check_ms`` to the check: V1 review 505's threshold case."""
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(START, START + timedelta(milliseconds=240016)), [
        StageInterval("process", "required_check", CHECK, START, START + timedelta(milliseconds=check_ms))])
        for issue in range(10)]
    return build_bottlenecks(attempts, start=START, as_of=AS_OF, group_coverage={"waiting": "full", "process": "full"},
                             unknown_reasons=[])


@pytest.mark.parametrize(("check_ms", "state"), [(60004, "fired"), (60003, "not_fired")])
def test_rule_3_keeps_exactly_a_quarter_through_floating_point_sums(check_ms, state):
    total = 0.0
    for _ in range(10):  # the item time as the collector sums it: 2400.1600000000003 s
        total += timedelta(milliseconds=240016).total_seconds()
    rule = _dominates(total=total, exact=10 * Fraction(240016, 1000), rankings=_millisecond_rankings(check_ms))
    assert rule.state == state


def _hours_rankings(short_ms):
    """V1 review 506: 100 twelve-hour attempts; the check takes 3 h on 99 and 3 h minus ``short_ms`` on one."""
    def check_end(issue):
        return START + timedelta(hours=3, milliseconds=-short_ms if issue == 0 else 0)
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(START, START + timedelta(hours=12)), [
        StageInterval("process", "required_check", CHECK, START, check_end(issue))]) for issue in range(100)]
    return build_bottlenecks(attempts, start=START, as_of=START + timedelta(hours=12),
                             group_coverage={"waiting": "full", "process": "full"}, unknown_reasons=[])


@pytest.mark.parametrize(("short_ms", "state"), [(0, "fired"), (1, "not_fired"), (2, "not_fired")])
def test_rule_3_tells_a_recorded_millisecond_below_a_quarter_from_a_quarter(short_ms, state):
    rule = _dominates(total=100 * 43200.0, rankings=_hours_rankings(short_ms))
    assert rule.state == state


def _overlap_rankings(short_us):
    """V1 review 506: fixed 100 s attempts; the check runs alone for 21 s, then shares 64 s with 15 other checks. The
    first item's shared stretch is ``short_us`` shorter: 1/16 us less credit in all, below any float tolerance."""
    def attempt(issue):
        end = START + timedelta(seconds=85, microseconds=-short_us if issue == 0 else 0)
        return RankingAttempt(("o/a1", issue), AttemptWindow(START, START + timedelta(seconds=100)), [
            StageInterval("process", "required_check", CHECK, START, end),
            *[StageInterval("process", "required_check", f"o/a1[github-actions]:Other {n}",
                            START + timedelta(seconds=21), end) for n in range(15)]])
    return build_bottlenecks([attempt(issue) for issue in range(10)], start=START, as_of=START + timedelta(seconds=100),
                             group_coverage={"waiting": "full", "process": "full"}, unknown_reasons=[])


@pytest.mark.parametrize(("short_us", "state"), [(0, "fired"), (1, "not_fired")])
def test_rule_3_tells_a_sixteenth_of_a_microsecond_below_a_quarter_from_a_quarter(short_us, state):
    """The check's credit is exactly a quarter of the item time, or 1/16 us less: the attempt length stays 100 s."""
    assert _dominates(total=1000.0, rankings=_overlap_rankings(short_us)).state == state


def test_rule_3_is_not_evaluable_without_exact_credits():
    rule = _dominates(total=168000, exact=None)
    assert (rule.state, rule.reason) == ("not_evaluable", "exact_credit_unavailable")


def test_rule_3_names_the_recorded_reasons_its_share_is_unavailable():
    share = FactoryMetricSample(name="ci_item_time_share", counting_unit="fraction", value=None, coverage="unavailable",
                                unknown_reasons=["required_checks_not_reconciled_with_attempt_intervals",
                                                 "required_check_runtime_not_recorded"])
    assert _dominates(total=1e6, share=share).reason == (
        "item_time_share_unavailable:required_check_runtime_not_recorded,"
        "required_checks_not_reconciled_with_attempt_intervals")


def test_rule_3_never_uses_campaign_item_time_in_the_last_four_hours():
    rule = _dominates(total=168000, window="last_four_hours")
    assert (rule.state, rule.reason) == ("not_evaluable", "evidence_whole_campaign_only")


# Rule 5: queue grows under load (#1495)
def _queue(sample_name, value, *, coverage="full", count=6):
    return FactoryMetricSample(name=sample_name, counting_unit="second", value=value, sample_count=count,
                               coverage=coverage)


def _measure(*, app_id=15368, app_slug="github-actions", name="Compile"):
    return snapshots.CheckMeasureRow(repository="o/a1", app_id=app_id, app_slug=app_slug, check_name=name,
                                     median_seconds=_sample(1), p85_seconds=_sample(1), queue_seconds=_sample(1),
                                     runner_seconds=_sample(1))


def _load(quiet, loaded, *, quiet_coverage="full", loaded_coverage="full", rows=None, window="whole_campaign",
          exact="from_values"):
    queue = snapshots.QueueLoadSection(quiet_queue_seconds=_queue("quiet_queue_seconds", quiet, coverage=quiet_coverage),
                                       loaded_queue_seconds=_queue("loaded_queue_seconds", loaded,
                                                                   coverage=loaded_coverage))
    if exact == "from_values":  # the recorded decimal seconds, exactly
        exact = tuple(Fraction(str(value)) if value is not None else None for value in (quiet, loaded))
    queue._quiet_exact, queue._loaded_exact = exact
    result = diagnosis.diagnose(_rankings(), [], required_checks=[_measure()] if rows is None else rows,
                                queue_under_load=queue)
    return _rule(_stage(result, window, "required_check"), "queue_under_load")


def test_rule_5_fires_when_the_loaded_queue_median_is_twice_the_quiet_one():
    rule = _load(10, 20)
    assert (rule.state, rule.lever, rule.lever_name) == (
        "fired", "repository_change", "non-required jobs on pull requests")
    assert [(e.measure, e.count, e.sample_count, e.unit, e.coverage) for e in rule.evidence] == [
        ("quiet_queue_seconds", 10, 6, "second", "full"), ("loaded_queue_seconds", 20, 6, "second", "full")]


@pytest.mark.parametrize(("quiet", "loaded"), [(10, 19), (0, 0)])  # under 2x; no queue at all is no growth
def test_rule_5_does_not_fire_below_twice_the_quiet_median(quiet, loaded):
    assert _load(quiet, loaded).state == "not_fired"


@pytest.mark.parametrize(("loaded", "state"), [(1800, "fired"), (1799.999999, "not_fired")])  # V1 review 506
def test_rule_5_tells_a_recorded_microsecond_below_twice_from_twice(loaded, state):
    assert _load(900, loaded).state == state


@pytest.mark.parametrize(("loaded_us", "state"), [(1, "fired"), (0, "not_fired")])
def test_rule_5_keeps_a_half_microsecond_median_exact(loaded_us, state):
    """The quiet median of 900 s and 900.000001 s is 900.0000005 s; twice it is 1800.000001 s."""
    quiet = Fraction(900) + Fraction(1, 2_000_000)
    loaded = Fraction(1800) + Fraction(loaded_us, 1_000_000)
    assert _load(float(quiet), float(loaded), exact=(quiet, loaded)).state == state


def test_rule_5_compares_exactly_below_any_float_tolerance():
    loaded = Fraction(1800) - Fraction(1, 10**8)
    assert _load(900, float(loaded), exact=(Fraction(900), loaded)).state == "not_fired"


def test_rule_5_is_not_evaluable_without_exact_medians():
    rule = _load(10, 40, exact=(None, None))
    assert (rule.state, rule.reason) == ("not_evaluable", "exact_queue_unavailable")


def test_rule_5_fires_on_any_loaded_queue_over_a_zero_quiet_one():
    assert _load(0, 5).state == "fired"


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"quiet": None, "loaded": 20}, "queue_load_unknown"),
    ({"quiet": 10, "loaded": None}, "queue_load_unknown"),
    ({"quiet": 10, "loaded": 40, "loaded_coverage": "partial"}, "queue_load_partial"),
    ({"quiet": 10, "loaded": 15, "quiet_coverage": "partial"}, "queue_load_partial"),
    ({"quiet": 10, "loaded": 40, "rows": [_measure(app_id=404)]}, "queue_not_reported_by_check_app"),
    ({"quiet": 10, "loaded": 40, "rows": [_measure(), _measure(app_id=404)]}, "queue_not_reported_by_check_app"),
    ({"quiet": 10, "loaded": 40, "rows": [_measure(name="Other")]}, "check_measures_not_recorded")])
def test_rule_5_is_not_evaluable_without_full_queue_medians_for_an_actions_check(kwargs, reason):
    rule = _load(**kwargs)
    assert (rule.state, rule.reason) == ("not_evaluable", reason)


def test_rule_5_shows_a_partial_median_as_recorded():
    rule = _load(10, 40, loaded_coverage="partial")
    assert [(e.count, e.coverage) for e in rule.evidence] == [(10, "full"), (40, "partial")]


def test_rule_5_is_not_evaluable_without_required_check_measures():
    queue = snapshots.QueueLoadSection(quiet_queue_seconds=_queue("quiet_queue_seconds", 10),
                                       loaded_queue_seconds=_queue("loaded_queue_seconds", 40))
    check = _stage(diagnosis.diagnose(_rankings(), [], queue_under_load=queue), "whole_campaign", "required_check")
    assert _rule(check, "queue_under_load").reason == "ci_not_recorded"


def test_rule_5_never_uses_campaign_queues_in_the_last_four_hours():
    rule = _load(10, 40, window="last_four_hours")
    assert (rule.state, rule.reason) == ("not_evaluable", "evidence_whole_campaign_only")


def test_rules_3_and_5_are_not_evaluable_without_their_ci_inputs():
    check = _stage(diagnosis.diagnose(_rankings(), []), "whole_campaign", "required_check")
    assert {(o.rule, o.reason) for o in check.diagnosis.rules if o.rule != "flaky_check"} == {
        ("required_check_dominates", "item_time_share_unavailable"), ("queue_under_load", "ci_not_recorded")}


# Rule 1: small correction batches waiting on a decision (#1496)
SMALL, OTHER, UNKNOWN = (WaitFacts("continuation", "approved", "small"), WaitFacts("initial_plan", "approved", "other"),
                         WaitFacts(None, None, "unknown"))


def _waits(*, items=5, small=25, other=75, unknown=0, actor="leader", as_of=AS_OF):
    """Each 100-minute attempt waits on ``actor``: ``small`` minutes on a small correction batch, then ``unknown``
    minutes on a wait of unrecorded kind, then ``other`` minutes on another request."""
    def intervals():
        spans, at = [], 0
        for minutes, facts in ((small, SMALL), (unknown, UNKNOWN), (other, OTHER)):
            if minutes:
                spans.append(StageInterval("waiting", "decision", actor, _at(at), _at(at + minutes), wait=facts))
                at += minutes
        return spans
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(_at(0), _at(100)), intervals()) for issue in range(items)]
    rankings = build_bottlenecks(attempts, start=START, as_of=as_of, group_coverage={"waiting": "full", "process": "full"},
                                 unknown_reasons=[])
    return rankings, items * Fraction((small + other + unknown) * 60)


def _corrections(*, window="whole_campaign", waiting="from_waits", **kwargs):
    rankings, total = _waits(**kwargs)
    result = diagnosis.diagnose(rankings, [], waiting_exact=total if waiting == "from_waits" else waiting)
    stage = next(row for row in [*getattr(result, window).stages, getattr(result, window).largest_observed]
                 if row.stage == "decision")
    return _rule(stage, "correction_batches_wait")


def test_rule_1_fires_when_small_correction_batches_take_a_quarter_of_waiting_time_across_five_items():
    rule = _corrections()
    assert (rule.state, rule.lever, rule.lever_name) == (
        "fired", "standing_decision", "decision latency for small corrections")
    share, unknown = rule.evidence
    assert (share.measure, share.count, share.sample_count, share.unit, share.coverage) == (
        "small_correction_wait_share", 0.25, 5, "fraction", "full")
    assert (unknown.measure, unknown.count) == ("unknown_kind_wait_share", 0)


@pytest.mark.parametrize("kwargs", [{"small": 24, "other": 76}, {"items": 4}])
def test_rule_1_does_not_fire_below_a_quarter_or_below_five_items(kwargs):
    assert _corrections(**kwargs).state == "not_fired"


def test_rule_1_is_not_evaluable_when_waits_of_unrecorded_kind_could_change_it():
    rule = _corrections(small=20, unknown=10, other=70)
    assert (rule.state, rule.reason) == ("not_evaluable", "wait_kind_not_recorded")  # never negative


def test_rule_1_fires_when_the_recorded_share_already_reaches_a_quarter():
    assert _corrections(small=30, unknown=10, other=60).state == "fired"  # unknown waits can only add


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"actor": "supervisor"}, "not_a_leader_decision"),
    ({"window": "last_four_hours", "as_of": _at(100)}, "evidence_whole_campaign_only"),  # the waits are recent
    ({"waiting": None}, "waiting_time_unavailable"),
    ({"waiting": Fraction(0)}, "waiting_time_unavailable")])
def test_rule_1_is_not_evaluable_without_its_evidence(kwargs, reason):
    rule = _corrections(**kwargs)
    assert (rule.state, rule.reason) == ("not_evaluable", reason)


def test_rule_1_is_not_evaluable_without_exact_wait_classes():
    rankings, total = _waits()
    stage = next(row for row in rankings.whole_campaign.stages if row.stage == "decision")
    stage._class_exact = None  # e.g. a stored snapshot read back
    result = diagnosis.diagnose(rankings, [], waiting_exact=total)
    rule = _rule(_stage(result, "whole_campaign", "decision"), "correction_batches_wait")
    assert (rule.state, rule.reason) == ("not_evaluable", "exact_credit_unavailable")


# The pending rules
def test_the_pending_rules_are_not_evaluable_with_their_issue_in_both_windows():
    result = diagnosis.diagnose(_rankings(), [_outcome(_sample(0))])
    for window in ("whole_campaign", "last_four_hours"):
        check = _stage(result, window, "required_check")  # rules 3 and 5 landed in #1495
        assert not [o for o in check.diagnosis.rules if (o.reason or "").startswith("rule_pending")]
        decision = _stage(result, window, "decision")  # rule 1 landed in #1496
        assert [o.rule for o in decision.diagnosis.rules] == ["correction_batches_wait"]
        assert decision.diagnosis.rules[0].reason != "rule_pending:#1496"
        assert decision.diagnosis.investigate_actor == "leader"


def test_the_pending_conditions_follow_their_defining_issues():
    conditions = {rule.rule: rule.condition for rule in diagnosis.RULES}
    assert conditions["effort_ceiling_factory"] == (  # #1497, as the Supervisor revised it
        "Recorded factory-caused intervals take 20% or more of the attempt time of an item that reached its effort "
        "limit or ceiling.")
    assert conditions["correction_batches_wait"] == (  # #1496, as the Supervisor revised it
        "Small correction batches (2 or fewer paths added after a changes-required review) take 25% or more of "
        "waiting time across 5 or more items.")


# Rule 2: an effort limit or ceiling reached for factory reasons (#1497)
def _limit_rankings():
    attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(_at(0), _at(600)), [
        StageInterval("waiting", "ceiling", "supervisor", _at(400), _at(470)),
        StageInterval("waiting", "effort", "leader", _at(470), _at(540))]) for issue in range(5)]
    return build_bottlenecks(attempts, start=START, as_of=AS_OF, unknown_reasons=[],
                             group_coverage={"waiting": "full", "process": "full"})


def _factory_rule(results, *, stage="effort", window="whole_campaign"):
    result = diagnosis.diagnose(_limit_rankings(), [], factory_results=results)
    return _rule(_stage(result, window, stage), "effort_ceiling_factory")


def _result(issue, factory_minutes, *, attempt_minutes=50, spans=1):
    return (("o/a1", issue), Fraction(factory_minutes * 60), Fraction(attempt_minutes * 60), spans)


@pytest.mark.parametrize("stage", ["effort", "ceiling"])
def test_rule_2_fires_when_factory_time_is_a_fifth_of_an_attempt_that_reached_its_limit(stage):
    rule = _factory_rule([_result(0, 10), _result(1, 2)], stage=stage)  # exactly 20%, and 4%
    assert (rule.state, rule.lever, rule.lever_name) == ("fired", "setting", "the item effort ceiling")
    over, reached, unrecorded = rule.evidence
    assert [(e.measure, e.count, e.sample_count) for e in rule.evidence] == [
        ("items_over_factory_share", 1, 2), ("items_reaching_limit", 2, 2), ("items_without_factory_intervals", 0, 2)]


def test_rule_2_does_not_fire_below_a_fifth():
    assert _factory_rule([_result(0, 9.5), _result(1, 2)]).state == "not_fired"  # 19%


def test_rule_2_is_not_evaluable_when_no_factory_interval_is_recorded():
    rule = _factory_rule([_result(0, 0, spans=0), _result(1, 2)])
    assert (rule.state, rule.reason) == ("not_evaluable", "factory_intervals_not_recorded")  # never negative


def test_rule_2_fires_on_one_item_whatever_the_others_record():
    assert _factory_rule([_result(0, 0, spans=0), _result(1, 15)]).state == "fired"


@pytest.mark.parametrize(("results", "window", "reason"), [
    ([], "whole_campaign", "limit_not_reached"),
    (None, "whole_campaign", "exact_credit_unavailable"),
    ([_result(0, 25)], "last_four_hours", "evidence_whole_campaign_only")])
def test_rule_2_is_not_evaluable_without_its_evidence(results, window, reason):
    rule = _factory_rule(results, window=window)
    assert (rule.state, rule.reason) == ("not_evaluable", reason)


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
    queue = snapshots.QueueLoadSection(quiet_queue_seconds=_queue("quiet_queue_seconds", 10),
                                       loaded_queue_seconds=_queue("loaded_queue_seconds", 20))
    queue._quiet_exact, queue._loaded_exact = Fraction(10), Fraction(20)
    result = diagnosis.diagnose(_rankings(items=10), [_outcome(flaky)], required_checks=[_measure()],
                                queue_under_load=queue, item_time_share=SHARE_FULL, item_time_seconds=168000,
                                item_time_exact=Fraction(168000))
    check = _stage(result, "whole_campaign", "required_check")
    assert {o.rule for o in check.diagnosis.rules if o.state == "fired"} >= {"required_check_dominates",
                                                                              "queue_under_load"}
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


def test_the_calculation_version_is_v20():
    # v20 (#1853): the ranking credits the free-builder queue wait. v19 (#1570): stage waits and the CI share at change markers. v18 (#1852): the queue split at the dispatch limit. v17 (#1569): the queue before dispatch. v16 (#1564): the unaccounted time by reason. v15 (#1765): exact-head commit status timing and CI source provenance.
    assert snapshots.CALCULATION_VERSION == "campaign-snapshot-v20"


from tests.agent_teams.test_campaign_record import _issue, db, world  # noqa: F401  (fixtures)
from tests.agent_teams.test_campaign_snapshot import AS_OF as SNAPSHOT_AS_OF
from tests.agent_teams.test_campaign_snapshot import T0, _ci_campaign, _ci_run, _client


async def _built(db, world, monkeypatch, runs, client=None):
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
    built = await snapshots.build_snapshot(db, campaign, client or _client(), as_of=SNAPSHOT_AS_OF, cached=False)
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
@pytest.mark.parametrize(("loaded_start", "state"), [(130, "fired"), (129.999999, "not_fired")])  # V1 review 506
async def test_a_snapshot_evaluates_rule_5_from_its_own_queue_load(db, world, monkeypatch, loaded_start, state):
    """One PR alone queues 15 s; three at once queue 30 s each, or 1 us less, from the stored timestamps.
    Issues 3 and 4 make PRs 103 and 104 campaign PRs."""
    client = _client()
    client.labelled["a1"].extend([_issue("a1", 3), _issue("a1", 4)])
    items = [GithubWorkItem(scope_id=world.scopes["a1"], issue_number=n, issue_title=f"Issue {n}",
                            issue_url=f"https://x/a1/{n}", github_updated_at=T0, pr_number=100 + n, created_at=T0)
             for n in (3, 4)]
    runs = [_ci_run(world, 1, pr=101, queued=0, started=15, completed=20),
            *[_ci_run(world, 2 + i, pr=102 + i, queued=100, started=loaded_start, completed=200) for i in range(3)]]
    whole, _ = await _built(db, world, monkeypatch, items + runs, client)
    queue = _rule(whole, "queue_under_load")
    assert (queue.state, [e.count for e in queue.evidence]) == (state, [15, pytest.approx(loaded_start - 100)])
    dominates = _rule(whole, "required_check_dominates")  # this build records no attempts: no item time to share
    assert (dominates.state, dominates.reason.split(":")[0]) == ("not_evaluable", "item_time_share_unavailable")


@pytest.mark.parametrize(("app_ids", "state", "reason"), [
    ((None,), "fired", None), ((None, 404), "not_evaluable", "check_identity_ambiguous")])  # V1 review 505
@pytest.mark.asyncio
async def test_a_snapshot_evaluates_rule_3_from_its_own_item_time_and_share(db, world, monkeypatch, app_ids, state,
                                                                            reason):
    """The build's time-went total and CI share, set full here, reach rule 3: ten 2-hour checks in 80 hours. Its
    required-check rows come from stored runs: one app, or two app ids with one slug behind the same actor."""
    original_time_went, original_ci = snapshots._time_went, snapshots._ci_measures

    async def time_went(*args, **kwargs):
        section, _, waits, placed = await original_time_went(*args, **kwargs)
        attempts = [RankingAttempt(("o/a1", issue), AttemptWindow(SNAPSHOT_AS_OF - timedelta(hours=3), SNAPSHOT_AS_OF), [
            StageInterval("process", "required_check", CHECK, SNAPSHOT_AS_OF - timedelta(hours=2), SNAPSHOT_AS_OF)])
            for issue in range(10)]
        section = section.model_copy(update={"total_seconds": 288000.0})
        section._total_exact = Fraction(288000)
        return section, build_bottlenecks(
            attempts, start=SNAPSHOT_AS_OF - timedelta(days=1), as_of=SNAPSHOT_AS_OF,
            group_coverage={"waiting": "full", "process": "full"}, unknown_reasons=[]), waits, placed

    async def ci_measures(*args, **kwargs):
        section = await original_ci(*args, **kwargs)
        return section.model_copy(update={"item_time_share": FactoryMetricSample(
            name="ci_item_time_share", counting_unit="fraction", value=0.25, sample_count=10)})

    campaign = await _ci_campaign(db, world)
    for run_id, app_id in enumerate(app_ids, start=1):
        run = _ci_run(world, run_id)
        run.app_id = run.app_id if app_id is None else app_id
        db.add(run)
    await db.commit()
    monkeypatch.setattr(snapshots, "_time_went", time_went)
    monkeypatch.setattr(snapshots, "_ci_measures", ci_measures)
    snapshots.clear_cache()
    built = await snapshots.build_snapshot(db, campaign, _client(), as_of=SNAPSHOT_AS_OF, cached=False)
    rule = _rule(_stage(built.bottlenecks, "whole_campaign", "required_check"), "required_check_dominates")
    assert (rule.state, rule.reason) == (state, reason)
    if state == "fired":
        assert [e.count for e in rule.evidence] == [pytest.approx(0.25), 288000.0]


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


@pytest.mark.parametrize(("minimum", "state"), [(5, "not_fired"), (3, "fired")])
@pytest.mark.asyncio
async def test_a_snapshot_evaluates_rule_1_from_its_own_waits(db, world, monkeypatch, minimum, state):
    """#1496: the build's collector waits, time-went total and bottleneck classes reach rule 1. Three members each
    wait 30 minutes on a small correction batch and 90 on another request: a quarter, across three items."""
    from app.services import retro_attempt_collector as collector

    campaign = await _ci_campaign(db, world)
    identity = {world.items[key]: key for key in (("a1", 1), ("a1", 2), ("a2", 3))}
    start = SNAPSHOT_AS_OF - timedelta(hours=2)
    attempts = [collector.CollectedAttempt(item_id=item_id, launch_attempt=f"fixture-{n}", dispatched_at=start,
                                           window=AttemptWindow(start, SNAPSHOT_AS_OF), intervals=[
        StageInterval("waiting", "decision", "leader", start, start + timedelta(minutes=30), wait=SMALL),
        StageInterval("waiting", "decision", "leader", start + timedelta(minutes=30), SNAPSHOT_AS_OF, wait=OTHER)])
        for n, item_id in enumerate(identity)]
    identity = {item_id: (f"o/{repo}", number) for item_id, (repo, number) in identity.items()}

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=attempts, item_identity=identity)

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    monkeypatch.setattr(diagnosis, "CORRECTION_ITEMS_MINIMUM", minimum)
    snapshots.clear_cache()
    built = await snapshots.build_snapshot(db, campaign, _client(), as_of=SNAPSHOT_AS_OF, cached=False)
    assert built.time_went.waiting_exact == 3 * Fraction(120 * 60)
    stage = built.bottlenecks.whole_campaign.largest_observed  # three items: below the ranking minimum
    assert (stage.stage, stage.actor) == ("decision", "leader")
    rule = _rule(stage, "correction_batches_wait")
    assert (rule.state, rule.evidence[0].count, rule.evidence[0].sample_count) == (state, 0.25, 3)



@pytest.mark.asyncio
async def test_a_snapshot_evaluates_rule_2_from_its_own_attempts(db, world, monkeypatch):
    """#1497: the build's collected limit times and factory spans reach rule 2: 12 of 60 minutes provider-blocked."""
    from app.services import retro_attempt_collector as collector

    campaign = await _ci_campaign(db, world)
    item_id = world.items["a1", 1]
    start = SNAPSHOT_AS_OF - timedelta(hours=2)

    def at(minutes):
        return start + timedelta(minutes=minutes)
    attempts = [collector.CollectedAttempt(item_id=item_id, launch_attempt="fixture-1", dispatched_at=start,
                                           window=AttemptWindow(start, SNAPSHOT_AS_OF), intervals=[
        StageInterval("process", "provider_blocked", "codex-cli", at(10), at(22)),
        StageInterval("waiting", "effort", "leader", at(60), at(90))], limit_reached_at=at(60),
        factory_spans=[("provider_blocked", at(10), at(22))])]

    async def collect(*args, **kwargs):
        return collector.TeamAttempts(attempts=attempts, item_identity={item_id: ("o/a1", 1)})

    monkeypatch.setattr(collector, "collect_team_attempts", collect)
    snapshots.clear_cache()
    built = await snapshots.build_snapshot(db, campaign, _client(), as_of=SNAPSHOT_AS_OF, cached=False)
    stage = next(row for row in [*built.bottlenecks.whole_campaign.stages, built.bottlenecks.whole_campaign.largest_observed]
                 if row.stage == "effort")
    rule = _rule(stage, "effort_ceiling_factory")
    assert (rule.state, rule.evidence[0].count) == ("fired", 1)
