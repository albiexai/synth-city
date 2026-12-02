from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest

from app.services.campaign_snapshot_service import QueuePiece
from app.services.retro_bottleneck_service import RankingAttempt, build_bottlenecks
from app.services.retro_stage_engine import AttemptWindow, StageInterval, WaitFacts

START = datetime(2026, 11, 26)
AS_OF = START + timedelta(hours=10)
FULL = {"waiting": "full", "process": "full"}


def at(minutes):
    return START + timedelta(minutes=minutes)


def attempt(number, *stages, start=0, end=600):
    return RankingAttempt(("albiexai/repo", number), AttemptWindow(at(start), at(end)), [
        StageInterval(group, stage, actor, at(left), at(right)) for group, stage, actor, left, right in stages
    ])


def rankings(attempts, coverage=FULL, reasons=None):
    return build_bottlenecks(attempts, start=START, as_of=AS_OF, group_coverage=coverage,
                             unknown_reasons=reasons or [])


def test_rankings_clip_to_labelled_windows_and_keep_checks_and_verifiers_separate():
    source = [attempt(issue,
        ("waiting", "decision", "leader", 20, 400),
        ("process", "required_check", "e2e", 380, 480),
        ("process", "required_check", "backend", 400, 440),
        ("process", "review", "V2", 480, 510),
        ("process", "review", "V1", 510, 530),
        ("active", "building", "builder", 530, 600)) for issue in range(5)]
    result = rankings(source)
    whole, recent = result.whole_campaign, result.last_four_hours
    assert (whole.label, whole.started_at, whole.as_of) == (
        "Whole campaign", START.replace(tzinfo=UTC), AS_OF.replace(tzinfo=UTC))
    assert (recent.label, recent.started_at, recent.as_of) == (
        "Last 4 hours", at(360).replace(tzinfo=UTC), AS_OF.replace(tzinfo=UTC))
    assert whole.largest_observed.actor == "leader"
    assert recent.largest_observed.actor == "e2e"
    assert recent.credited_seconds == 5 * (40 + 80 + 30 + 20) * 60
    assert [(stage.actor, stage.credited_seconds) for stage in recent.stages] == [
        ("e2e", 5 * 60 * 60), ("leader", 5 * 40 * 60), ("V2", 5 * 30 * 60),
        ("backend", 5 * 20 * 60), ("V1", 5 * 20 * 60),
    ]
    assert all(stage.items == 5 and not stage.small_sample for stage in recent.stages)


def test_includes_exact_thresholds_and_counts_each_issue_once_across_attempts():
    source = [attempt(issue, ("waiting", "decision", "leader", 500, 510),
                      ("process", "required_check", "e2e", 510, 600)) for issue in range(5)]
    result = rankings(source).last_four_hours
    decision = result.stages[1]
    assert (decision.actor, decision.items, decision.share, decision.median_seconds) == (
        "leader", 5, 0.10, 10 * 60)

    retries = [attempt(9, ("process", "review", "V1", minute, minute + 5), start=minute, end=minute + 5)
               for minute in range(500, 550, 10)]
    retry_result = rankings(retries).last_four_hours
    assert retry_result.state == "below_thresholds" and retry_result.stages == []
    assert retry_result.largest_observed.items == 1
    assert retry_result.largest_observed.small_sample
    assert retry_result.largest_observed.median_seconds == 25 * 60


def test_largest_observed_and_deterministic_ties_are_stable_with_shuffled_input():
    source = [attempt(1, ("process", "required_check", "z", 500, 510)),
              attempt(2, ("process", "required_check", "a", 500, 510))]
    result = rankings(source).last_four_hours
    assert result == rankings(list(reversed(source))).last_four_hours
    assert result.state == "below_thresholds"
    assert result.largest_observed.actor == "a"


def test_excludes_time_taken_by_the_higher_group_from_process_sample_count():
    source = [attempt(issue, ("process", "review", "V1", 500, 510),
                      ("waiting", "decision", "leader", 500, 510)) for issue in range(5)]
    result = rankings(source).last_four_hours
    assert len(result.stages) == 1
    assert (result.stages[0].actor, result.stages[0].share) == ("leader", 1)


def test_incomplete_evidence_has_unknown_or_lower_bound_results():
    source = [attempt(1, ("process", "review", "V1", 500, 510))]
    result = rankings(source, {"waiting": "partial", "process": "full"}, ["late_wait_recording"]).last_four_hours
    # #1565 audit B3: recorded stages below the thresholds say so under partial coverage too, never "unknown"
    assert (result.coverage, result.state, result.credited_seconds) == ("partial", "below_thresholds", 600)
    assert result.largest_observed.actor == "V1"
    assert result.largest_observed.coverage == "partial"
    absent = rankings(source, {"waiting": "partial", "process": "unavailable"},
                      ["missing_process_recording"]).last_four_hours
    assert (absent.state, absent.items, absent.credited_seconds, absent.largest_observed) == (
        "unknown", None, None, None)
    unobserved = rankings([], {"waiting": "unavailable", "process": "unavailable"}).last_four_hours
    assert (unobserved.coverage, unobserved.credited_seconds, unobserved.unknown_reasons) == (
        "unavailable", None, ["no_attempts_in_window"])


def test_a_ranked_group_that_is_not_recorded_keeps_the_window_unknown():
    # V2 review (PR #1566): long decision waits with the waiting recorder not installed, beside five short reviews;
    # the waits are never ranked, so the window cannot say that nothing is above the thresholds
    source = [attempt(issue, ("waiting", "decision", "leader", 0, 500), ("process", "review", "V1", 500, 510))
              for issue in range(4)]  # four reviews: below the five-item minimum, so no recorded stage qualifies
    result = rankings(source, {"waiting": "unavailable", "process": "full"}, ["missing_wait_recording"]).whole_campaign
    assert result.state == "unknown"
    assert result.largest_observed.actor == "V1"


def test_unidentified_actor_contributes_to_total_without_becoming_a_ranked_actor():
    source = [attempt(issue, ("waiting", "decision", "unknown", 500, 595),
                      ("process", "review", "V1", 595, 600)) for issue in range(5)]
    result = rankings(source).last_four_hours
    # the unnamed waiting time would qualify, so the window can't say that nothing is above the thresholds
    assert (result.coverage, result.state, result.credited_seconds) == ("partial", "unknown", 5 * 6000)
    assert result.stages == []
    assert result.unknown_reasons == ["actor_unavailable"]
    assert result.largest_observed.actor == "V1"
    assert result.largest_observed.share == 0.05


def test_previous_top_comparison_respects_first_visit_and_incomplete_coverage():
    source = [attempt(issue, ("process", "review", "V1", 500, 510)) for issue in range(5)]
    result = rankings(source)
    top_key = result.whole_campaign.stages[0].key
    assert result.with_previous_top(None).new_since_last_visit is None
    assert result.with_previous_top(top_key).new_since_last_visit is False
    assert result.with_previous_top("").new_since_last_visit is True
    assert result.with_previous_top("other").new_since_last_visit is True
    assert result.new_since_last_visit is None  # caller-specific marker never modifies the snapshot
    assert rankings(source[:1]).with_previous_top(top_key).new_since_last_visit is False
    assert rankings(source, reasons=["membership_unknown"]).with_previous_top(top_key).new_since_last_visit is None


@pytest.mark.parametrize("elapsed", [0, 120])
def test_recent_window_never_starts_before_campaign(elapsed):
    result = build_bottlenecks([], start=START, as_of=at(elapsed), group_coverage=FULL, unknown_reasons=[])
    assert result.whole_campaign.started_at == result.last_four_hours.started_at == START.replace(tzinfo=UTC)


def test_exact_credit_sums_the_attempt_shares_after_clipping_and_is_never_serialized():
    """#1495: each stage carries its exact credit beside the float, for the diagnosis only."""
    source = [attempt(issue, ("process", "required_check", "e2e", 0, 600),
                      ("process", "review", "V1", 300, 600)) for issue in range(5)]
    result = rankings(source)
    whole = {row.actor: row for row in result.whole_campaign.stages}
    recent = {row.actor: row for row in result.last_four_hours.stages}
    assert whole["e2e"].credited_exact == 5 * (Fraction(300 * 60) + Fraction(300 * 60, 2))  # alone, then shared
    assert recent["e2e"].credited_exact == 5 * Fraction(240 * 60, 2)  # the last four hours: all shared
    assert float(whole["e2e"].credited_exact) == pytest.approx(whole["e2e"].credited_seconds)
    dumped = result.model_dump_json()
    assert "exact" not in dumped
    assert type(result).model_validate_json(dumped).whole_campaign.stages[0].credited_exact is None


def test_wait_classes_sum_per_stage_with_the_items_that_carry_them():
    """#1496: each decision stage carries its exact time per correction class and the items behind each."""
    small, other = WaitFacts("continuation", "approved", "small"), WaitFacts("initial_plan", "approved", "other")
    source = [RankingAttempt(("albiexai/repo", issue), AttemptWindow(at(0), at(600)), [
        StageInterval("waiting", "decision", "leader", at(100), at(130), wait=small if issue < 3 else other),
        StageInterval("waiting", "decision", "leader", at(200), at(260), wait=other)]) for issue in range(5)]
    stage = rankings(source).whole_campaign.stages[0]
    assert stage.class_exact == {"small": 3 * Fraction(30 * 60), "other": 2 * Fraction(30 * 60) + 5 * Fraction(60 * 60)}
    assert stage.class_items == {"small": 3, "other": 5}
    assert "class" not in rankings(source).model_dump_json()


# #1853: the queue's below-the-limit time ranks as "waiting for dispatch (a builder was free)"
def piece(number, left, right, kind="below_limit"):
    return QueuePiece(("albiexai/repo", number), at(left), at(right), kind)


def queued(attempts, queue):
    return build_bottlenecks(attempts, start=START, as_of=AS_OF, group_coverage=FULL, unknown_reasons=[], queue=queue)


def reviewed(issues):
    return [attempt(issue, ("waiting", "decision", "leader", 90, 150), ("process", "review", "V1", 150, 180),
                    start=90, end=180) for issue in issues]


def test_below_the_limit_queue_ranks_as_its_own_stage_inside_the_denominator():
    before = rankings(reviewed(range(5))).whole_campaign
    after = queued(reviewed(range(5)), [piece(issue, 0, 90) for issue in range(5)]).whole_campaign
    assert [(row.group, row.stage, row.actor, row.items, row.credited_seconds) for row in after.stages] == [
        ("waiting", "dispatch_builder_free", "dispatch", 5, 5 * 90 * 60),
        ("waiting", "decision", "leader", 5, 5 * 60 * 60), ("process", "review", "V1", 5, 5 * 30 * 60)]
    assert after.credited_seconds == before.credited_seconds + 5 * 90 * 60
    # Supervisor 42910: the other stages keep their relative ranks; only their shares fall
    assert [row.key for row in after.stages[1:]] == [row.key for row in before.stages]
    assert (before.stages[0].share, after.stages[1].share) == (pytest.approx(60 / 90), pytest.approx(60 / 180))


@pytest.mark.parametrize("kind", ["at_limit", "paused", "unknown"])
def test_queue_time_at_the_limit_paused_or_unknown_adds_nothing_to_the_ranking(kind):
    plain = rankings(reviewed(range(5)))
    assert queued(reviewed(range(5)), [piece(issue, 0, 90, kind) for issue in range(6)]) == plain


# #1906: queue time with an unknown limit or occupancy is never credited, and it leaves the free-builder wait partial
def test_unknown_queue_time_leaves_the_free_builder_wait_partial_with_its_share_of_the_queue():
    pieces = [piece(issue, 0, 90) for issue in range(5)] + [piece(0, 90, 120, "unknown")]
    whole = queued(reviewed(range(5)), pieces).whole_campaign
    rows = {row.stage: row for row in whole.stages}
    builder_free = rows["dispatch_builder_free"]
    assert (builder_free.credited_seconds, builder_free.coverage) == (5 * 90 * 60, "partial")
    assert builder_free.queue_unknown_share == pytest.approx(30 / (5 * 90 + 30))
    assert all((row.coverage, row.queue_unknown_share) == ("full", None)
               for row in whole.stages if row.stage != "dispatch_builder_free")
    known = queued(reviewed(range(5)), pieces[:-1]).whole_campaign.stages[0]
    assert (known.coverage, known.queue_unknown_share) == ("full", None)


def test_the_recent_window_clips_queue_time_to_its_start():
    # the last four hours start at minute 360: a piece across it counts from there, one before it only in the whole
    result = queued([], [piece(issue, 300, 420) for issue in range(5)] + [piece(5, 0, 100)])
    whole, recent = result.whole_campaign, result.last_four_hours
    assert [(row.stage, row.items, row.credited_seconds) for row in whole.stages] == [
        ("dispatch_builder_free", 6, (5 * 120 + 100) * 60)]
    assert [(row.stage, row.items, row.credited_seconds) for row in recent.stages] == [
        ("dispatch_builder_free", 5, 5 * 60 * 60)]
    assert (whole.items, recent.items) == (6, 5)
