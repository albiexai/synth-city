"""#1258 (part 1 of 4): the diagnosis on each ranked bottleneck stage (design §5, "Diagnosis: a few rules").

Each rule is code with a stated condition, used only where its evidence is unambiguous. A stage carries the outcome
of every rule that applies to it: fired, not fired, or not evaluable with a reason; an incomplete count is never shown
as a negative. When no rule fired, the stage says "Investigate" and names its responsible actor; the Ask buttons are
the page's (#1260). A rule gives the evidence and the lever (the kind of change and what it acts on), never a value or
a repository-specific change: the prescription comes from the Director or an agent.

Rules 1 (small correction batches waiting, #1496), 2 (effort limit reached for factory reasons, #1497), 3 (one check
dominates, #1495), 4 (flaky check) and 5 (queue under load, #1495) are implemented here. Their evidence is the
campaign's (#1247's CI section, #1419's item time and its waiting time, the attempts' factory-caused spans), so the
last-4-hours window never borrows it.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.retro_ci_status import STATUS_SOURCE, status_actor

if TYPE_CHECKING:
    from app.services.retro_bottleneck_service import (
        BottleneckStage,
        BottleneckWindow,
        CampaignBottlenecks,
    )

FLAKY_HEADS_MINIMUM = 3  # a configurable default: the same check fails then passes on one head this many times
CHECK_SHARE_MINIMUM = 0.25  # a configurable default: one required check's share of the campaign's item time
CHECK_ITEMS_MINIMUM = 10  # a configurable default: ... across at least this many items
QUEUE_LOAD_FACTOR = 2  # a configurable default: the loaded queue median over the quiet one
CORRECTION_SHARE_MINIMUM = 0.25  # a configurable default: small correction batches' share of waiting time (#1496)
CORRECTION_ITEMS_MINIMUM = 5  # a configurable default: ... across at least this many items
FACTORY_SHARE_MINIMUM = 0.20  # a configurable default: factory-caused time in an attempt that reached its limit (#1497)
ACTIONS_APP_SLUG = "github-actions"  # with ACTIONS_APP_ID: the queue-load section's only source (#1247)
Window = Literal["whole_campaign", "last_four_hours"]
Lever = Literal["standing_decision", "setting", "repository_change"]


class RuleEvidence(BaseModel):
    """A count from recorded data, with its n, unit, window and coverage. ``count`` is None when unknown."""
    measure: str
    count: float | None
    sample_count: int
    unit: str
    window: Window
    coverage: str


class RuleOutcome(BaseModel):
    rule: str
    condition: str  # shown when the rule fires
    state: Literal["fired", "not_fired", "not_evaluable"]
    lever: Lever  # the kind of fix
    lever_name: str  # what it acts on, never a value or a repository-specific change
    evidence: list[RuleEvidence] = []
    reason: str | None = None  # why it can't be evaluated


class StageDiagnosis(BaseModel):
    rules: list[RuleOutcome]
    investigate_actor: str | None  # when no rule fired: "Investigate", with the stage's responsible actor


@dataclass(frozen=True)
class _Rule:
    rule: str
    condition: str
    lever: Lever
    lever_name: str
    stages: frozenset[str]
    pending: str | None = None  # the issue that implements it


@dataclass(frozen=True)
class _CampaignEvidence:
    """The campaign's recorded CI and item time; None where the snapshot has no such section."""
    check_outcomes: list | None
    required_checks: list | None = None
    queue_under_load: object | None = None
    item_time_share: object | None = None
    item_time_seconds: float | None = None
    item_time_exact: Fraction | None = None  # from recorded microseconds (#1495)
    waiting_exact: Fraction | None = None  # the campaign's waiting-on-someone time, when fully recorded (#1496)
    factory_results: list | None = None  # per attempt that reached its limit: (issue, factory, attempt, spans) (#1497)


RULES = (
    _Rule("correction_batches_wait",
          f"Small correction batches (2 or fewer paths added after a changes-required review) take "
          f"{CORRECTION_SHARE_MINIMUM:.0%} or more of waiting time across {CORRECTION_ITEMS_MINIMUM} or more items.",
          "standing_decision", "decision latency for small corrections", frozenset({"decision"})),
    _Rule("effort_ceiling_factory",
          f"Recorded factory-caused intervals take {FACTORY_SHARE_MINIMUM:.0%} or more of the attempt time of an item "
          "that reached its effort limit or ceiling.", "setting", "the item effort ceiling",
          frozenset({"ceiling", "effort"})),
    _Rule("required_check_dominates",
          f"One required check takes {CHECK_SHARE_MINIMUM:.0%} or more of item time across {CHECK_ITEMS_MINIMUM} or "
          "more items.", "repository_change", "the check's workflow", frozenset({"required_check"})),
    _Rule("flaky_check",
          f"{FLAKY_HEADS_MINIMUM} or more distinct pull-request heads each show a failure followed by a pass for the "
          "same check.",
          "repository_change", "known-flakes policy", frozenset({"required_check"})),
    _Rule("queue_under_load",
          "The median queue time is twice its quiet-time value or more when 3 or more pull requests run checks at "
          "once.", "repository_change", "non-required jobs on pull requests", frozenset({"required_check"})),
)


def diagnose(bottlenecks: CampaignBottlenecks, check_outcomes: list | None, *, required_checks: list | None = None,
             queue_under_load=None, item_time_share=None, item_time_seconds: float | None = None,
             item_time_exact: Fraction | None = None, waiting_exact: Fraction | None = None,
             factory_results: list | None = None) -> CampaignBottlenecks:
    """Both windows' ranked stages and largest observed stage, each with its diagnosis.

    The inputs are the snapshot's CI section (check outcomes, required-check measures, queue under load and the
    required checks' item-time share) and the campaign's item time; each is None when the snapshot has none. Rules 3
    and 5 compare the exact values from recorded microseconds (``item_time_exact``, each stage's ``credited_exact``,
    the queue section's exact medians): floats can't keep equality without admitting a genuinely lower value.
    """
    evidence = _CampaignEvidence(check_outcomes, required_checks, queue_under_load, item_time_share,
                                 item_time_seconds, item_time_exact, waiting_exact, factory_results)
    return bottlenecks.model_copy(update={
        "whole_campaign": _window(bottlenecks.whole_campaign, evidence),
        "last_four_hours": _window(bottlenecks.last_four_hours, evidence)})


def _window(window: BottleneckWindow, evidence: _CampaignEvidence) -> BottleneckWindow:
    def diagnosed(stage: BottleneckStage) -> BottleneckStage:
        return stage.model_copy(update={"diagnosis": diagnose_stage(stage, window.window, evidence)})

    return window.model_copy(update={
        "stages": [diagnosed(stage) for stage in window.stages],
        "largest_observed": diagnosed(window.largest_observed) if window.largest_observed is not None else None})


def diagnose_stage(stage: BottleneckStage, window: Window, evidence: _CampaignEvidence) -> StageDiagnosis:
    outcomes = [_evaluate(rule, stage, window, evidence) for rule in RULES if stage.stage in rule.stages]
    fired = any(outcome.state == "fired" for outcome in outcomes)
    return StageDiagnosis(rules=outcomes, investigate_actor=None if fired else stage.actor)


def _evaluate(rule: _Rule, stage: BottleneckStage, window: Window, campaign: _CampaignEvidence) -> RuleOutcome:
    def outcome(state, evidence=(), reason=None) -> RuleOutcome:
        return RuleOutcome(rule=rule.rule, condition=rule.condition, state=state, lever=rule.lever,
                           lever_name=rule.lever_name, evidence=list(evidence), reason=reason)

    if rule.pending is not None:
        return outcome("not_evaluable", reason=f"rule_pending:{rule.pending}")
    if window != "whole_campaign":
        return outcome("not_evaluable", reason="evidence_whole_campaign_only")  # the CI and item time are the campaign's
    if rule.rule == "required_check_dominates":
        return _check_dominates(stage, window, campaign, outcome)
    if rule.rule == "queue_under_load":
        return _queue_under_load(stage, window, campaign, outcome)
    if rule.rule == "correction_batches_wait":
        return _correction_batches_wait(stage, window, campaign, outcome)
    if rule.rule == "effort_ceiling_factory":
        return _effort_ceiling_factory(window, campaign, outcome)
    return _flaky_check(stage, window, campaign.check_outcomes, outcome)


def _check_dominates(stage: BottleneckStage, window: Window, campaign: _CampaignEvidence, outcome) -> RuleOutcome:
    """Rule 3: only on a full item-time share (#1247), so a share of partial item time is never used either way."""
    share, total = campaign.item_time_share, campaign.item_time_seconds
    if share is None or share.value is None or share.coverage != "full" or not total:
        reasons = ",".join(sorted(share.unknown_reasons)) if share is not None else ""
        return outcome("not_evaluable", reason="item_time_share_unavailable" + (f":{reasons}" if reasons else ""))
    if (unmatched := _one_required_check(stage, campaign, outcome)) is not None:
        return unmatched  # the stage's credited time and items would pool apps sharing its actor (V1 review 505)
    evidence = [RuleEvidence(measure="check_item_time_share", count=stage.credited_seconds / total,
                             sample_count=stage.items, unit="fraction", window=window, coverage="full"),
                RuleEvidence(measure="item_time_seconds", count=total, sample_count=share.sample_count, unit="second",
                             window=window, coverage="full")]
    credited, total_exact = stage.credited_exact, campaign.item_time_exact
    if credited is None or total_exact is None:
        return outcome("not_evaluable", evidence, "exact_credit_unavailable")
    fired = credited >= Fraction(CHECK_SHARE_MINIMUM) * total_exact and stage.items >= CHECK_ITEMS_MINIMUM
    return outcome("fired" if fired else "not_fired", evidence)


def _queue_under_load(stage: BottleneckStage, window: Window, campaign: _CampaignEvidence, outcome) -> RuleOutcome:
    """Rule 5: the queue medians come from GitHub Actions jobs only, so they speak only for an Actions check."""
    if campaign.required_checks is None or campaign.queue_under_load is None:
        return outcome("not_evaluable", reason="ci_not_recorded")
    rows = _matching_rows(stage, campaign.required_checks)
    if not rows:
        return outcome("not_evaluable", reason="check_measures_not_recorded")
    if any((row.app_id, row.app_slug) != (ACTIONS_APP_ID, ACTIONS_APP_SLUG) for row in rows):
        return outcome("not_evaluable", reason="queue_not_reported_by_check_app")
    quiet, loaded = campaign.queue_under_load.quiet_queue_seconds, campaign.queue_under_load.loaded_queue_seconds
    evidence = [RuleEvidence(measure=sample.name, count=sample.value, sample_count=sample.sample_count, unit="second",
                             window=window, coverage=sample.coverage) for sample in (quiet, loaded)]  # as recorded
    if quiet.value is None or loaded.value is None:
        return outcome("not_evaluable", evidence, "queue_load_unknown")
    if quiet.coverage != "full" or loaded.coverage != "full":  # a median of partial data is no bound either way
        return outcome("not_evaluable", evidence, "queue_load_partial")
    quiet_exact, loaded_exact = campaign.queue_under_load.quiet_exact, campaign.queue_under_load.loaded_exact
    if quiet_exact is None or loaded_exact is None:
        return outcome("not_evaluable", evidence, "exact_queue_unavailable")
    fired = loaded_exact > quiet_exact and loaded_exact >= QUEUE_LOAD_FACTOR * quiet_exact  # 0 s and 0 s: no growth
    return outcome("fired" if fired else "not_fired", evidence)


def _correction_batches_wait(stage: BottleneckStage, window: Window, campaign: _CampaignEvidence,
                             outcome) -> RuleOutcome:
    """Rule 1 (#1496): the Leader's waits on small correction batches against all waiting-on-someone time, exactly.
    A wait of unrecorded kind or path baseline can only add to the share, so a recorded share that already reaches
    the threshold fires; otherwise it leaves the rule not evaluable, never negative."""
    if stage.actor != "leader":
        return outcome("not_evaluable", reason="not_a_leader_decision")
    waiting, classes, items = campaign.waiting_exact, stage.class_exact, stage.class_items
    if not waiting:  # None when not recorded in full, and nothing to share when zero
        return outcome("not_evaluable", reason="waiting_time_unavailable")
    if classes is None or items is None:
        return outcome("not_evaluable", reason="exact_credit_unavailable")
    small, unknown = classes.get("small", Fraction(0)), classes.get("unknown", Fraction(0))
    evidence = [RuleEvidence(measure="small_correction_wait_share", count=float(small / waiting),
                             sample_count=items.get("small", 0), unit="fraction", window=window, coverage="full"),
                RuleEvidence(measure="unknown_kind_wait_share", count=float(unknown / waiting),
                             sample_count=items.get("unknown", 0), unit="fraction", window=window, coverage="full")]
    if small >= Fraction(CORRECTION_SHARE_MINIMUM) * waiting and items.get("small", 0) >= CORRECTION_ITEMS_MINIMUM:
        return outcome("fired", evidence)
    if unknown:
        return outcome("not_evaluable", evidence, "wait_kind_not_recorded")
    return outcome("not_fired", evidence)


def _effort_ceiling_factory(window: Window, campaign: _CampaignEvidence, outcome) -> RuleOutcome:
    """Rule 2 (#1497): an item that reached its effort limit or ceiling with recorded factory-caused time (provider
    blocks, observation pauses, poll rollbacks; counted once) of 20% or more of its attempt time, exactly. An item
    with no factory interval recorded in its window leaves the rule not evaluable unless another item fires."""
    results = campaign.factory_results
    if results is None:
        return outcome("not_evaluable", reason="exact_credit_unavailable")
    if not results:
        return outcome("not_evaluable", reason="limit_not_reached")
    over = {issue for issue, factory, attempt, spans in results
            if spans and attempt and factory >= Fraction(str(FACTORY_SHARE_MINIMUM)) * attempt}  # 0.2 is not binary
    reached = {issue for issue, *_ in results}
    unrecorded = {issue for issue, _, _, spans in results if not spans}
    evidence = [RuleEvidence(measure=measure, count=len(items), sample_count=len(reached), unit="item", window=window,
                             coverage="full")
                for measure, items in (("items_over_factory_share", over), ("items_reaching_limit", reached),
                                       ("items_without_factory_intervals", unrecorded))]
    if over:
        return outcome("fired", evidence)
    if unrecorded:
        return outcome("not_evaluable", evidence, "factory_intervals_not_recorded")
    return outcome("not_fired", evidence)


def _one_required_check(stage: BottleneckStage, campaign: _CampaignEvidence, outcome) -> RuleOutcome | None:
    """None when exactly one required-check identity is behind the stage's actor; otherwise why the rule can't use it."""
    if campaign.required_checks is None:
        return outcome("not_evaluable", reason="ci_not_recorded")
    rows = _matching_rows(stage, campaign.required_checks)
    if not rows:
        return outcome("not_evaluable", reason="check_measures_not_recorded")
    if len(rows) > 1:
        return outcome("not_evaluable", reason="check_identity_ambiguous")
    return None


def _matching_rows(stage: BottleneckStage, rows: list) -> list:
    return [row for row in rows if _check_actor(row) == stage.actor]


def _flaky_check(stage: BottleneckStage, window: Window, check_outcomes: list | None, outcome) -> RuleOutcome:
    """Rule 4."""
    if check_outcomes is None:
        return outcome("not_evaluable", reason="ci_not_recorded")
    samples = [row.flaky_heads for row in check_outcomes if _check_actor(row) == stage.actor]
    if not samples:
        return outcome("not_evaluable", reason="check_outcomes_not_recorded")
    if len(samples) > 1:  # apps sharing the actor: their per-app counts can't show the distinct heads (V1 review 499)
        return outcome("not_evaluable", reason="check_identity_ambiguous")
    [sample] = samples
    evidence = [RuleEvidence(measure="flaky_heads", count=sample.value, sample_count=sample.sample_count,
                             unit="pull_request_head", window=window, coverage=sample.coverage)]  # as recorded
    if sample.value is None:
        return outcome("not_evaluable", evidence, "flaky_heads_unknown")
    if sample.value >= FLAKY_HEADS_MINIMUM:
        return outcome("fired", evidence)  # a partial count that already reaches the minimum is a lower bound
    if sample.coverage == "full":
        return outcome("not_fired", evidence)
    return outcome("not_evaluable", evidence, "flaky_heads_partial")


def _check_actor(row) -> str:
    """The collector's actor for a required check: repository, recorded app and name (#1418)."""
    sample = getattr(row, "median_seconds", None) or getattr(row, "reruns", None)
    if getattr(sample, "source", None) == STATUS_SOURCE:
        return status_actor(row.repository, row.check_name)
    app = f"[{row.app_slug}]" if row.app_slug else ""
    return f"{row.repository}{app}:{row.check_name}"
