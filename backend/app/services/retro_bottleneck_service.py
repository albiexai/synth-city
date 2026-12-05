"""Rank recorded waiting and process time for a campaign (#1257)."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from hashlib import sha256
import json
from math import fsum, isclose
from statistics import median
from typing import Literal

from pydantic import BaseModel, PrivateAttr

from app.services.retro_diagnosis_service import StageDiagnosis
from app.services.retro_stage_engine import AttemptStages, AttemptWindow, StageInterval, breakdown, exact_seconds

MINIMUM_SHARE = 0.10
MINIMUM_ITEMS = 5
PANEL_WINDOW = timedelta(hours=4)
RANKED_GROUPS = ("waiting", "process")
Coverage = Literal["full", "partial", "unavailable"]
StageKey = tuple[str, str, str]
IssueKey = tuple[str, int]  # canonical repository and issue number, shared across retries
# #1853: "Waiting for dispatch (a builder was free)", the backlog queue before a member's first dispatch while a slot
# was free (#1852's below-the-limit pieces). Outside item time, it still joins the ranking's denominator (Supervisor
# 42910). Time at the limit, paused or unknown is never ranked. The re-dispatch wait inside item time stays the
# separate ("waiting", "dispatch", "dispatch") stage.
BUILDER_FREE: StageKey = ("waiting", "dispatch_builder_free", "dispatch")


@dataclass(frozen=True)
class RankingAttempt:
    issue: IssueKey
    window: AttemptWindow
    intervals: list[StageInterval]
    full_breakdown: AttemptStages | None = None


class BottleneckStage(BaseModel):
    key: str
    group: Literal["waiting", "process"]
    stage: str
    actor: str
    credited_seconds: float
    share: float
    items: int
    median_seconds: float
    small_sample: bool
    coverage: Coverage
    diagnosis: StageDiagnosis | None = None  # additive (#1258): None in snapshots frozen before v9
    # additive (#1906): on the free-builder wait, the window's queue time with an unknown limit or occupancy, as a
    # share of all its queue time; None when none is unknown, and on any other stage
    queue_unknown_share: float | None = None
    # #1495: the credit from recorded microseconds, exactly, for the diagnosis's thresholds. Never serialized, so a
    # stored or frozen snapshot reads back without it.
    _credited_exact: Fraction | None = PrivateAttr(default=None)
    # #1496: the exact credit by wait correction class, and how many items carry each class.
    _class_exact: dict[str, Fraction] | None = PrivateAttr(default=None)
    _class_items: dict[str, int] | None = PrivateAttr(default=None)

    @property
    def credited_exact(self) -> Fraction | None:
        return self._credited_exact

    @property
    def class_exact(self) -> dict[str, Fraction] | None:
        return self._class_exact

    @property
    def class_items(self) -> dict[str, int] | None:
        return self._class_items


class BottleneckWindow(BaseModel):
    window: Literal["whole_campaign", "last_four_hours"]
    label: str
    started_at: datetime
    as_of: datetime
    coverage: Coverage
    unknown_reasons: list[str]
    items: int | None
    credited_seconds: float | None
    state: Literal["ranked", "below_thresholds", "unknown"]
    stages: list[BottleneckStage]
    largest_observed: BottleneckStage | None


class CampaignBottlenecks(BaseModel):
    whole_campaign: BottleneckWindow
    last_four_hours: BottleneckWindow
    minimum_share: float = MINIMUM_SHARE
    minimum_items: int = MINIMUM_ITEMS
    new_since_last_visit: bool | None = None

    def with_previous_top(self, previous_top: str | None) -> CampaignBottlenecks:
        """An empty key means a prior complete visit with no qualifying stage."""
        current = self.whole_campaign
        changed = None
        if previous_top is not None and current.coverage == "full":
            changed = bool(current.stages and current.stages[0].key != previous_top)
        return self.model_copy(update={"new_since_last_visit": changed})


class CampaignBottleneckResponse(BaseModel):
    campaign_id: int
    source: Literal["live", "frozen", "unavailable"]
    bottlenecks: CampaignBottlenecks


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def rank_window(attempts: list[RankingAttempt], *, start: datetime, as_of: datetime,
                window: Literal["whole_campaign", "last_four_hours"],
                group_coverage: dict[str, Coverage], unknown_reasons: list[str],
                queue: Iterable = ()) -> BottleneckWindow:
    """Clip before applying the shared stage credits. Samples are distinct issues with credited time. ``queue`` holds
    #1852's queue pieces (``member``, ``start``, ``end``, ``kind``); only below-the-limit ones are credited (#1853)."""
    label = "Whole campaign" if window == "whole_campaign" else "Last 4 hours"
    included_groups = {group for group in RANKED_GROUPS if group_coverage[group] != "unavailable"}
    by_stage: dict[StageKey, dict[IssueKey, list[float]]] = defaultdict(lambda: defaultdict(list))
    exact: dict[StageKey, Fraction] = defaultdict(Fraction)
    classes: dict[StageKey, dict[str, Fraction]] = defaultdict(lambda: defaultdict(Fraction))
    class_issues: dict[StageKey, dict[str, set[IssueKey]]] = defaultdict(lambda: defaultdict(set))
    observed_items = set()
    for attempt in attempts:
        left, right = max(start, attempt.window.start), min(as_of, attempt.window.end)
        if left >= right:
            continue
        observed_items.add(attempt.issue)
        result = attempt.full_breakdown if (left, right) == (attempt.window.start, attempt.window.end) else None
        if result is None:
            result = breakdown(AttemptWindow(left, right), attempt.intervals)
        for row in result.stages:
            if row.group in included_groups and row.share_seconds > 0:
                by_stage[row.group, row.stage, row.actor][attempt.issue].append(row.share_seconds)
                exact[row.group, row.stage, row.actor] += row.share_exact
                for correction, part in row.class_exact.items():
                    if part > 0:
                        classes[row.group, row.stage, row.actor][correction] += part
                        class_issues[row.group, row.stage, row.actor][correction].add(attempt.issue)
    queued_seconds = unknown_seconds = 0.0  # #1906: all the window's queue time, and the part of it that is unknown
    for piece in queue:  # #1853: clipped to the window like an attempt
        left, right = max(start, piece.start), min(as_of, piece.end)
        if left >= right:
            continue
        queued_seconds += (right - left).total_seconds()
        if piece.kind == "unknown":
            unknown_seconds += (right - left).total_seconds()
        if piece.kind != "below_limit" or BUILDER_FREE[0] not in included_groups:
            continue
        observed_items.add(piece.member)
        by_stage[BUILDER_FREE][piece.member].append((right - left).total_seconds())
        exact[BUILDER_FREE] += exact_seconds(right - left)

    samples = {key: [fsum(parts) for parts in issues.values()] for key, issues in by_stage.items()}
    totals = {key: fsum(times) for key, times in samples.items()}
    denominator = fsum(totals.values())
    reasons = set(unknown_reasons)
    named = [key for key in totals if key[2] != "unknown"]
    if len(named) != len(totals):
        reasons.add("actor_unavailable")
    coverage: Coverage = "unavailable"
    if not reasons and all(group_coverage[group] == "full" for group in RANKED_GROUPS):
        coverage = "full"
    elif observed_items and included_groups:
        coverage = "partial"
    if not observed_items and coverage != "full":
        reasons.add("no_attempts_in_window")
    # Partial history needs recorded evidence before it can report a number.
    known_time = coverage == "full" or bool(totals)
    ordered = sorted(named, key=lambda key: (-totals[key], RANKED_GROUPS.index(key[0]), key[1], key[2]))
    rows = []
    for key in ordered:
        group, stage, actor = key
        times = samples[key]
        # #1906: unknown queue time is never counted below the limit, so the free-builder wait is a lower bound then
        unknown_queue = key == BUILDER_FREE and unknown_seconds > 0
        row = BottleneckStage(
            key=sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest(),
            group=group, stage=stage, actor=actor, credited_seconds=totals[key],
            share=totals[key] / denominator, items=len(times), median_seconds=median(times),
            small_sample=len(times) < MINIMUM_ITEMS,
            coverage="partial" if unknown_queue and coverage == "full" else coverage,
            queue_unknown_share=unknown_seconds / queued_seconds if unknown_queue else None)
        row._credited_exact = exact[key]
        row._class_exact = dict(classes[key])
        row._class_items = {correction: len(issues) for correction, issues in class_issues[key].items()}
        rows.append(row)
    def qualifies(items: int, share: float) -> bool:
        return items >= MINIMUM_ITEMS and (share >= MINIMUM_SHARE or isclose(share, MINIMUM_SHARE, rel_tol=1e-12))

    ranked = [row for row in rows if qualifies(row.items, row.share)]
    # #1565 audit B3 (design §5): under partial coverage the recorded stages are lower bounds; when none of them, nor
    # time whose actor is unknown, reaches the thresholds, the window says so and names its largest stage, with its
    # coverage. Nothing recorded, or unnamed time that would qualify, stays unknown.
    # V2 review (PR #1566): a ranked group whose recorder is not installed is never ranked, so "none above the
    # thresholds" would be "none" where the truth is unknown; every ranked group must be in the ranking.
    below = coverage == "full" or bool(rows) and included_groups == set(RANKED_GROUPS) and not any(
        qualifies(len(samples[key]), totals[key] / denominator) for key in totals if key[2] == "unknown")
    return BottleneckWindow(
        window=window, label=label, started_at=_utc(start), as_of=_utc(as_of), coverage=coverage,
        unknown_reasons=sorted(reasons),
        items=len(observed_items) if known_time else None, credited_seconds=denominator if known_time else None,
        state="ranked" if ranked else ("below_thresholds" if below else "unknown"),
        stages=ranked, largest_observed=rows[0] if rows else None)


def build_bottlenecks(attempts: list[RankingAttempt], *, start: datetime, as_of: datetime,
                      group_coverage: dict[str, Coverage], unknown_reasons: list[str],
                      queue: Iterable = ()) -> CampaignBottlenecks:
    """Recalculate the recent window's stage credits after clipping its intervals and queue pieces."""
    start, queue = min(start, as_of), list(queue)
    return CampaignBottlenecks(
        whole_campaign=rank_window(attempts, start=start, as_of=as_of, window="whole_campaign",
                                   group_coverage=group_coverage, unknown_reasons=unknown_reasons, queue=queue),
        last_four_hours=rank_window(attempts, start=max(start, as_of - PANEL_WINDOW), as_of=as_of,
                                    window="last_four_hours", group_coverage=group_coverage,
                                    unknown_reasons=unknown_reasons, queue=queue))
