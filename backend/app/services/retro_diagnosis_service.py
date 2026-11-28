"""#1258 (part 1 of 4): the diagnosis on each ranked bottleneck stage (design §5, "Diagnosis: a few rules").

Each rule is code with a stated condition, used only where its evidence is unambiguous. A stage carries the outcome
of every rule that applies to it: fired, not fired, or not evaluable with a reason; an incomplete count is never shown
as a negative. When no rule fired, the stage says "Investigate" and names its responsible actor; the Ask buttons are
the page's (#1260). A rule gives the evidence and the lever (the kind of change and what it acts on), never a value or
a repository-specific change: the prescription comes from the Director or an agent.

Rule 4 (flaky check) is implemented here. Rules 1, 2, 3 and 5 are not evaluable until their parts land (#1496, #1497,
#1495). Rule 4's evidence is the campaign's (#1247's check outcomes), so the last-4-hours window never borrows it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from app.services.retro_bottleneck_service import (
        BottleneckStage,
        BottleneckWindow,
        CampaignBottlenecks,
    )

FLAKY_HEADS_MINIMUM = 3  # a configurable default: the same check fails then passes on one head this many times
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


RULES = (
    _Rule("correction_batches_wait",
          "Small correction batches after a changes-required review take 25% or more of waiting time across 5 or "
          "more items.", "standing_decision", "a standing decision", frozenset({"decision"}), "#1496"),
    _Rule("effort_ceiling_factory",
          "Recorded factory-caused intervals overlap 20% or more of measured effort on 2 or more items over the "
          "item effort ceiling.", "setting", "the item effort ceiling", frozenset({"ceiling", "effort"}), "#1497"),
    _Rule("required_check_dominates", "One required check takes 25% or more of item time across 10 or more items.",
          "repository_change", "the check's workflow", frozenset({"required_check"}), "#1495"),
    _Rule("flaky_check",
          f"The same check name fails then passes on the same head {FLAKY_HEADS_MINIMUM} or more times.",
          "repository_change", "known-flakes policy", frozenset({"required_check"})),
    _Rule("queue_under_load",
          "The median queue time is twice its quiet-time value or more when 3 or more pull requests run checks at "
          "once.", "repository_change", "non-required jobs on pull requests", frozenset({"required_check"}),
          "#1495"),
)


def diagnose(bottlenecks: CampaignBottlenecks, check_outcomes: list | None) -> CampaignBottlenecks:
    """Both windows' ranked stages and largest observed stage, each with its diagnosis."""
    return bottlenecks.model_copy(update={
        "whole_campaign": _window(bottlenecks.whole_campaign, check_outcomes),
        "last_four_hours": _window(bottlenecks.last_four_hours, check_outcomes)})


def _window(window: BottleneckWindow, check_outcomes: list | None) -> BottleneckWindow:
    def diagnosed(stage: BottleneckStage) -> BottleneckStage:
        return stage.model_copy(update={"diagnosis": diagnose_stage(stage, window.window, check_outcomes)})

    return window.model_copy(update={
        "stages": [diagnosed(stage) for stage in window.stages],
        "largest_observed": diagnosed(window.largest_observed) if window.largest_observed is not None else None})


def diagnose_stage(stage: BottleneckStage, window: Window, check_outcomes: list | None) -> StageDiagnosis:
    outcomes = [_evaluate(rule, stage, window, check_outcomes) for rule in RULES if stage.stage in rule.stages]
    fired = any(outcome.state == "fired" for outcome in outcomes)
    return StageDiagnosis(rules=outcomes, investigate_actor=None if fired else stage.actor)


def _evaluate(rule: _Rule, stage: BottleneckStage, window: Window, check_outcomes: list | None) -> RuleOutcome:
    def outcome(state, evidence=(), reason=None) -> RuleOutcome:
        return RuleOutcome(rule=rule.rule, condition=rule.condition, state=state, lever=rule.lever,
                           lever_name=rule.lever_name, evidence=list(evidence), reason=reason)

    if rule.pending is not None:
        return outcome("not_evaluable", reason=f"rule_pending:{rule.pending}")
    if window != "whole_campaign":
        return outcome("not_evaluable", reason="evidence_whole_campaign_only")  # the check outcomes are the campaign's
    if check_outcomes is None:
        return outcome("not_evaluable", reason="ci_not_recorded")
    # The stage is one check as the collector names it, so it covers every recorded app row with that name.
    samples = [row.flaky_heads for row in check_outcomes if _check_actor(row) == stage.actor]
    if not samples:
        return outcome("not_evaluable", reason="check_outcomes_not_recorded")
    known = sum(sample.value for sample in samples if sample.value is not None)
    complete = all(sample.value is not None for sample in samples)
    coverage = "full" if complete and all(sample.coverage == "full" for sample in samples) else "partial"
    evidence = [RuleEvidence(measure="flaky_heads", count=known if complete or known else None,
                             sample_count=sum(sample.sample_count for sample in samples), unit="pull_request_head",
                             window=window, coverage=coverage)]
    if known >= FLAKY_HEADS_MINIMUM:
        return outcome("fired", evidence)  # a partial count that already reaches the minimum is a lower bound
    if coverage == "full":
        return outcome("not_fired", evidence)
    return outcome("not_evaluable", evidence, "flaky_heads_partial" if complete else "flaky_heads_unknown")


def _check_actor(row) -> str:
    """The collector's actor for a required check: repository, recorded app and name (#1418)."""
    app = f"[{row.app_slug}]" if row.app_slug else ""
    return f"{row.repository}{app}:{row.check_name}"
