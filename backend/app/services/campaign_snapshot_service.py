"""#1244: the campaign snapshot (design §3), its short cache, and frozen snapshot versions (design §9).

Separate from ``build_metrics_window``: that is a time-window summary of single-value samples. This reuses its
coverage helper and its ``FactoryMetricSample`` shape, so the coverage rules stay shared, and every sample names the
calculation that produced it. A snapshot is built from the campaign, its live membership and the recorded facts up to
``as_of``; it reads no clock, so the same inputs give the same snapshot. A partial history is unknown with a reason,
never zero. Later measures (#1245-#1250) add their samples here.

#1246 split 1 adds a structured section, the item time from the first dispatch in the campaign to a sourced merge in
the campaign, by size band. Bands are by lines changed (additions plus deletions) in R2, the PR facts recorded at
merge (#1238): 0-100, 101-400 and over 400 (the Supervisor's answers on #1246, 2026-11-27). Only a recorded PR merge
time (or a legacy automatic merge time) ends an interval. The dispatch is read from the item lifetime that recorded
the merge, between the later of campaign start and item creation and the merge, and only where the C12
forward-coverage marker is at or before that window's start, so no earlier dispatch in it can be missing; the first
recorded event never stands in for that (V1 review 448). The median is the middle value; p85 is the nearest rank (the smallest time
with at least 85% of times at or below it). Fewer than five timed items is a small sample, shown with its value and n.

#1419 (#1245 part 4) adds "where the time went". Its item time is Q1's, recorded on #1245: per attempt, from waiting
for dispatch to the merge, or ``as_of`` while open, and before the first attempt from campaign membership. That
differs from #1246's dispatch-to-merge median. One item's attempt windows are contiguous (each starts where the last
ended), so their sum is the item's campaign time; the stage engine splits each into waiting on someone, process,
active and an explicit unaccounted remainder, so the stages plus unaccounted equal item time. A member with no
recorded attempt is unknown, never zero time. #1564 splits the unaccounted remainder by why it is unaccounted: the
item's own evidence that couldn't be placed in an attempt, a recorder that wasn't recording yet, or no recorded
interval. Evidence bound to no item (a team wait) never explains an item's time. #1569 (part 1) adds the backlog
queue before each member's first dispatch as a Flow measure, outside item time (C-2 option A). #1852 (part 2)
splits that queue at the dispatch limit by held workspace leases; what the ledger cannot prove is unknown.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import uuid
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from itertools import groupby, pairwise
from statistics import median
from typing import Literal

import httpx
from pydantic import BaseModel, Field, PrivateAttr
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker
from sqlalchemy.orm import aliased

from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    Campaign,
    CampaignSnapshot,
    FactoryAuditEvent,
    FactoryContextKey,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubCheckRunHistory,
    GithubCommitStatusHistory,
    GithubHeadReview,
    GithubOwnerObservationPause,
    GithubRequiredCheckRecipient,
    GithubRequiredCheckWatch,
    GithubRevisionReview,
    GithubWorkItem,
    GithubWorkspace,
    MailExternalActor,
    MailMessage,
    MailReceipt,
    MailTeamMember,
    OperationsFinding,
    TeamGithubScope,
)
from app.models.schemas import FactoryMetricSample
from app.services.campaign_cost_service import CampaignCost, campaign_cost
from app.services import campaign_progress_service as progress
from app.services.campaign_progress_service import team_lifetime as _lifetime
from app.services import campaign_record_service as campaigns
from app.services import campaign_upgrade_service as upgrade
from app.services import factory_audit_service as audit
from app.services import retro_attempt_collector
from app.services import retro_diagnosis_service as diagnosis
from app.services.campaign_suite_metrics_service import CampaignSuiteGrowth, collect_campaign_suite_growth
from app.services.factory_metrics_service import _coverage, _naive_utc
from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.github_client import GithubClientResponseError
from app.services.github_pr_size import PullLineSize, observe_pull_size, unfiltered_size
from app.services.github_rate_limit_history import campaign_rate_limit_time
from app.services.retro_bottleneck_service import (
    BottleneckStage, CampaignBottleneckResponse, CampaignBottlenecks, RankingAttempt, build_bottlenecks,
)
from app.services.retro_ci_status import RequiredRunKey, STATUS_SOURCE, StatusRun, status_runs

FINAL, ASK = "final", "ask"  # #1260: the purpose of a stored version
# v2 (#1395): missing delivery history is unknown; v3 (#1246): item time; v4 (#1419): where the time went
# v5 (#1257): bottleneck windows; v6 (#1453): flow; v7 (#1454): size; v8 (#1483): CI and friction
# v9 (#1258): bottleneck diagnosis; v10 (#1495): diagnosis rules 3 and 5; v11 (#1496): diagnosis rule 1
# v12 (#1488, #1512): campaign cost; v13 (#1497): diagnosis rule 2
# v14 (#1565, 4.4.1 retrospective audit): an automatic merge's untimed fact is dated by its PR's facts or the item's
# auto_merged_at and joined to its PR, and ends its attempt; item time starts at the first dispatch; a required gate
# check counts from its workflow run's first job; skipped check runs are dropped; a measured zero whose only gap is
# the time before recording is a partial lower bound; a bottleneck window under partial coverage can be below the
# thresholds; time went counts the changes-required verdicts; pause and resume are paused spans, not change markers;
# a change marker carries its fields' recorded before and after values, and saves less than a second apart are one
# change; the flow also counts merges per UTC day; the snapshot names its member actors (outside the digest); a check
# row names its workflow file; a sample lists each unknown reason once; friction adds the median and the longest
# decision wait
# v15 (#1765): exact-head commit status timing and CI source provenance.
# v20 (#1853): the ranking credits the queue's below-the-limit time as "waiting for dispatch (a builder was free)".
# v21 (#2019): campaign progress separates closed issues without delivery from the in-scope totals.
# v23 (#2038): CI share can report a partial cohort against credited required-check stages.
# v24 (#2036): required-check completion, review intervals and current deferrals.
# v25 (#2115): CI share excludes timed items whose required checks cannot be reconciled.
CALCULATION_VERSION = "campaign-snapshot-v25"
SMALL_SAMPLE = 5
BANDS = (("0-100", 100), ("101-400", 400), ("over-400", None))  # by lines changed, upper bound inclusive
CACHE_SECONDS = 120.0  # the Overview panel polls; #1565: a page load, a Refresh and the Overview share one build
ASK_MEMBERSHIP_CACHE_SECONDS = 30.0
LIVE_RESPONSE_SECONDS = 1.0
_LIVE_WAITING_SECONDS = 60.0
_LIVE_WAITING_LIMIT = 16
_LIVE_FAILURE_SECONDS = 30.0
_LIVE_FAILURE_LIMIT = 16
_clock = time.monotonic
# The campaign-wide read is keyed by the campaign id. A repository read (#1254) has its own key, so it never replaces
# the campaign's entry that the Overview, the list and the asks read.
_cache: dict[int | tuple[int, str], tuple[float, tuple, Snapshot]] = {}
# #1565: the build running now for a cache key. A second live read of the same campaign waits for it instead of
# starting its own; before, every concurrent request built in parallel and they slowed each other down.
_building: dict[tuple[int | tuple[int, str], str, str], asyncio.Future] = {}
# Interactive reads share one worker. Waiting scopes retain only identity and worker arguments, once per scope.
_live_build: tuple[tuple, asyncio.Task[Snapshot | None]] | None = None
_live_waiting: OrderedDict[tuple, tuple[float, tuple]] = OrderedDict()
_live_failures: OrderedDict[tuple, tuple[float, bool]] = OrderedDict()
_item_keys = aliased(FactoryContextKey)


class MeasureCoverageEntry(BaseModel):
    measure: str
    started_at: datetime | None
    covered: bool
    reason: str | None = None


class RepositoryBottleneck(BaseModel):
    """The first qualifying stage, with its window's coverage and the number of measured items."""

    state: Literal["ranked", "below_thresholds", "unknown"]
    coverage: str
    sample_count: int | None
    stage: BottleneckStage | None = None
    unknown_reasons: list[str]


class SnapshotRepository(BaseModel):
    """The picker count and the optional measurements from the repository's own evidence."""

    repo: str
    issues: int | None
    complete: bool
    reason: str | None = None
    cutoff_gaps: list[str] = []  # why the count is unknown although the read was complete
    issue_count: FactoryMetricSample | None = None
    merged: FactoryMetricSample | None = None
    item_time: FactoryMetricSample | None = None
    ci_share: FactoryMetricSample | None = None
    top_bottleneck: RepositoryBottleneck | None = None


class BandRow(BaseModel):
    band: str  # 0-100, 101-400, over-400, or unknown when the lines changed are not known
    items: int  # delivered members in the band
    timed: int  # of those, with an evidenced first dispatch
    median_seconds: float | None
    p85_seconds: float | None
    small_sample: bool
    coverage: str  # full, partial or unavailable
    unknown_reasons: list[str]


class ItemTimeSection(BaseModel):
    """#1246: item time from first dispatch to merge, by size band. Absent in snapshots frozen before v3."""
    items: int
    timed: int
    coverage: str
    unknown_reasons: list[str]
    bands: list[BandRow]


class StageRow(BaseModel):
    group: str
    stage: str
    actor: str
    share_seconds: float  # its part of item time
    wall_seconds: float  # its own time, whatever else ran (Q2)
    attempts: int = 0  # the attempts it was recorded in
    coverage: str = "full"  # its group's recording coverage
    basis: str | None = None  # e.g. waiting for dispatch: from the previous attempt's end to the next dispatch (#1565)


class TimeWentSection(BaseModel):
    """#1419: where the campaign's item time went. Absent in snapshots frozen before v4."""
    items: int  # campaign members with at least one attempt
    attempts: int
    unknown_items: int  # members with no recorded attempt: unknown, never zero time
    unattributed: int  # recorded evidence the collector could not place in an attempt
    total_seconds: float | None
    groups: dict[str, float | None]
    group_coverage: dict[str, str] = {}  # per group: full, partial (a lower bound) or unavailable
    unaccounted_seconds: float | None
    overlap_seconds: float | None
    stages: list[StageRow]
    coverage: str
    unknown_reasons: list[str]
    # #1565 audit A2: changes-required verdicts (exact-head and revision reviews) in the members' attempts, the rework
    # inside one attempt; None in versions before it and when no attempt is known
    changes_required: int | None = None
    # #1564: the unaccounted time by reason; it sums to unaccounted_seconds. None in versions before it and when no
    # attempt is known
    unaccounted_by_reason: dict[str, float] | None = None
    _total_exact: Fraction | None = PrivateAttr(default=None)  # #1495: never serialized
    _waiting_exact: Fraction | None = PrivateAttr(default=None)  # #1496: never serialized
    _factory_results: list | None = PrivateAttr(default=None)  # #1497: never serialized
    _rankings_without_queue: CampaignBottlenecks | None = PrivateAttr(default=None)  # #1853: never serialized
    _member_stages: dict | None = PrivateAttr(default=None)  # #1570: never serialized

    @property
    def total_exact(self) -> Fraction | None:
        """The item time from recorded microseconds, exactly, for the diagnosis's thresholds (#1495)."""
        return self._total_exact

    @property
    def factory_results(self) -> list | None:
        """#1497: per attempt that reached its effort limit or ceiling, (issue, factory time, attempt time, spans):
        the union of its recorded factory-caused spans and its time from dispatch to the limit, exactly."""
        return self._factory_results

    @property
    def member_stages(self) -> dict[tuple[str, int], list[tuple[datetime, datetime, dict[str, float]]]] | None:
        """#1570: per timed member, each attempt's window with its share of each marker stage (``MARKER_STAGES`` but
        rework) and its time (``total``), so a marker side can keep only the attempts inside the item time."""
        return self._member_stages

    @property
    def rankings_without_queue(self) -> CampaignBottlenecks | None:
        """#1853 (V1 review 6146314067): the ranking without the queue before dispatch, as a repository row reads it in
        every view until #1906; None when no queue piece was ranked (the ranking is then the same) or from a double."""
        return self._rankings_without_queue

    @property
    def waiting_exact(self) -> Fraction | None:
        """The "waiting on someone" time, exactly, when its recording is full; otherwise None (#1496)."""
        return self._waiting_exact


class WeekRow(BaseModel):
    week_start: date  # the Monday of a UTC ISO week
    merges: int
    partial: bool  # the campaign start or the cutoff falls inside the week


class DayRow(BaseModel):
    """#1565 audit F1: merges per UTC day, so a campaign of a few days is not a single weekly bar."""
    day: date
    merges: int
    partial: bool  # the campaign start or the cutoff falls inside the day


class MarkerSide(BaseModel):
    items: int  # timed items wholly on this side of the marker
    median_seconds: float | None
    small_sample: bool


class FieldChange(BaseModel):
    """#1565 audit F3: one changed field's recorded value before and after the change. The ledger keeps only allowlisted
    values (``factory_audit_service.SAFE_VALUE_FIELDS``); a value it did not keep is ``recorded=False``, never guessed."""
    field: str
    before: bool | int | float | str | list[str] | None = None
    after: bool | int | float | str | list[str] | None = None
    recorded: bool = False  # both values are in the ledger


class MarkerStageSide(BaseModel):
    items: int  # the side's timed items with a recorded attempt
    median_seconds: float | None  # the median of their summed wait in the stage; None is "not recorded", never 0
    coverage: str  # full, partial (a lower bound) or unavailable
    unknown_reasons: list[str] = []


class MarkerStage(BaseModel):
    """#1570: one ranked stage's wait on each side of a marker, over the item-time comparison's items."""
    stage: str  # review, required_check, decision or rework
    before: MarkerStageSide
    after: MarkerStageSide
    changed: bool  # both medians known and moved by at least MARKER_STAGE_CHANGE and MARKER_STAGE_SECONDS
    mapped: bool  # a changed field is about this stage (``_MARKER_STAGE_FIELDS``)
    shown: bool  # changed or mapped; every stage stays in the copied evidence


class MarkerShareSide(BaseModel):
    items: int
    share: float | None  # the side's required-check seconds over its attempt seconds; None when unknown
    coverage: str
    unknown_reasons: list[str] = []


class MarkerShare(BaseModel):
    """#1570: the CI share on each side of a marker, by the headline's definition (pause waits included)."""
    before: MarkerShareSide
    after: MarkerShareSide


class ChangeMarker(BaseModel):
    """An applied configuration change, with the item time on each side of it. Never a verdict (design §8)."""
    at: datetime
    source: str  # the first save's source when saves less than a second apart make one change (#1565)
    fields: list[str]  # the changed field names
    changes: list[FieldChange] = []  # additive (#1565): per field, its recorded before and after values
    before: MarkerSide  # dispatched and merged before the marker
    after: MarkerSide  # dispatched at or after it
    straddling: int  # dispatched before it, merged at or after it: excluded (design answer Q3)
    unknown: int  # merged in the campaign with an unknown item time: excluded
    stages: list[MarkerStage] = []  # additive (#1570): none in versions before it
    ci_share: MarkerShare | None = None  # additive (#1570): None in versions before it


class PausedSpan(BaseModel):
    """#1565 (the Director's decision): an operator pause of the team, shown as a span, never as a configuration change
    with a before and an after. ``field`` is what paused it: autonomy off, or the dispatch limit at 0."""
    field: str  # autonomy_enabled or max_concurrent_dispatched
    source: str
    start: datetime  # the pause, or the campaign start when it was paused then
    end: datetime | None  # the resume; None while still paused at the cutoff


QUEUE_BASIS = "from admission (the later of the campaign start and item creation) to the first dispatch; outside item time"


class QueueSplit(BaseModel):
    """#1852: the queue's time by why it waited. At the limit: the held workspace leases filled the dispatch limit;
    below it: a slot was free; paused: the limit was 0 or autonomy off; unknown: the ledger cannot prove which."""
    at_limit_seconds: float
    below_limit_seconds: float
    paused_seconds: float
    unknown_seconds: float
    unknown_reasons: list[str]


class QueueMeasure(BaseModel):
    """#1569 part 1: the backlog queue before each member's first dispatch, outside item time (C-2 option A)."""
    items: int  # members whose queue time is known
    median_seconds: float | None
    p85_seconds: float | None
    small_sample: bool
    open: int  # admitted and not dispatched by the cutoff: still queued, so not in the median
    unknown: int  # members whose queue time is unknown, with the reasons
    coverage: str
    unknown_reasons: list[str]
    basis: str = QUEUE_BASIS
    split: QueueSplit | None = None  # additive (#1852): None in versions before it


class FlowSection(BaseModel):
    """#1453: merges per week and the change markers. Absent in snapshots frozen before v5."""
    merges: int  # members whose first merge in the campaign has a time
    unknown_merges: int  # PR merges GitHub gave no time: never placed in a week
    weeks: list[WeekRow]
    days: list[DayRow] = []  # additive (#1565): an older payload reads back with none
    markers: list[ChangeMarker]  # #1565: pause and resume are not markers; they are ``paused`` spans
    paused: list[PausedSpan] = []  # additive (#1565): an older payload reads back with none
    queued: QueueMeasure | None = None  # additive (#1569): None in versions before it
    marker_coverage: str  # partial when audit recording began after the campaign start, or isn't marked
    # additive (#1570): the comparison's disclosed limits (``MARKER_LIMITS``): required-check changes are in the
    # delivery policy, which is not a marker source, and a decision wait shares its overlap with a pause (#1885)
    marker_limits: list[str] = []
    coverage: str
    unknown_reasons: list[str]


class ReviewCauseCount(BaseModel):
    cause: str | None  # None marks a blocking round whose cause was not recorded.
    count: int


class ReviewRoundStats(BaseModel):
    items: int
    unknown_items: int = 0
    rounds: dict[str, int]
    median_rounds: float | None
    first_pass_accepted: int
    first_pass_rate: float | None
    causes: list[ReviewCauseCount]


class ReviewSizeBand(ReviewRoundStats):
    band: str


class CampaignReviews(BaseModel):
    overall: ReviewRoundStats
    by_size: list[ReviewSizeBand]
    coverage: str
    unknown_reasons: list[str]


class SizeMeasure(BaseModel):
    items: int  # merged PRs with a known value
    median: float | None
    largest: int | None
    unknown: int  # merged PRs whose value is unknown, with the reasons
    coverage: str
    unknown_reasons: list[str]


class MailRoleCount(BaseModel):
    role: str  # the sender's slot role, an external actor's kind, system, or unknown
    messages: int


class PullLineDetail(PullLineSize):
    artifact: str


class SizeSection(BaseModel):
    """#1454: the campaign's size. Absent in snapshots frozen before v7."""
    prs_merged: int | None  # distinct merged PRs of the members' sourced merges in the campaign; None if unreadable
    prs_coverage: str  # full: exact; partial: an observed lower bound; unavailable: no member could be read
    unknown_prs: int  # members' merges whose PR or time is unknown
    lines: SizeMeasure  # counted changed lines per merged PR, with unfiltered fallbacks identified in the detail
    files: SizeMeasure  # changed files per merged PR
    pull_line_sizes: list[PullLineDetail] | None = Field(default=None, exclude_if=lambda value: value is None)
    line_size_calculation_version: str | None = Field(default=None, exclude_if=lambda value: value is None)
    team_size: int | None
    # Today's configured slots include disabled ones; this is not a historical roster count.
    team_size_basis: str = "current_configured_slots_including_disabled"
    model_changes: int | None = None
    harness_changes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    member_changes: int | None = None
    changes_reason: str | None = "slot_history_not_recorded"
    mail_messages: int | None
    mail_by_role: list[MailRoleCount]
    mail_scope: str = "team"  # Agent Mail belongs to members, so it is team-wide, never per repository
    # Supervisor decision (#1454): campaign asks and their replies aren't counted, so an ask never changes its version
    mail_excludes: str = "campaign_asks_and_replies"
    coverage: str
    unknown_reasons: list[str]


class CheckIdentity(BaseModel):
    repository: str
    app_id: int | None
    app_slug: str | None
    check_name: str


class CheckMeasureRow(CheckIdentity):
    # #1565 item 15: the workflow file of its runs, so the page can group a workflow's jobs (shards); None when no run
    # recorded one or its runs name different files. Additive.
    workflow_path: str | None = None
    median_seconds: FactoryMetricSample
    p85_seconds: FactoryMetricSample
    queue_seconds: FactoryMetricSample
    runner_seconds: FactoryMetricSample


class CheckOutcomeRow(CheckIdentity):
    reruns: FactoryMetricSample
    flaky_heads: FactoryMetricSample


class QueueLoadSection(BaseModel):
    quiet_queue_seconds: FactoryMetricSample
    loaded_queue_seconds: FactoryMetricSample
    # #1495: the medians from recorded microseconds, exactly, for the diagnosis. Never serialized.
    _quiet_exact: Fraction | None = PrivateAttr(default=None)
    _loaded_exact: Fraction | None = PrivateAttr(default=None)

    @property
    def quiet_exact(self) -> Fraction | None:
        return self._quiet_exact

    @property
    def loaded_exact(self) -> Fraction | None:
        return self._loaded_exact


class CiSection(BaseModel):
    observed_checks: FactoryMetricSample
    required_checks: list[CheckMeasureRow]
    non_required_checks: list[CheckMeasureRow]
    check_outcomes: list[CheckOutcomeRow]
    slowest_required_check: CheckMeasureRow | None
    item_time_share: FactoryMetricSample
    queue_under_load: QueueLoadSection
    suite_growth: CampaignSuiteGrowth | None = None


class OutsideMerge(BaseModel):
    artifact: str
    merged_by: str | None
    merged_by_type: str | None


class FrictionSection(BaseModel):
    hand_merges: FactoryMetricSample
    outside_merges: list[OutsideMerge]
    decision_waits: FactoryMetricSample
    decision_wait_seconds: FactoryMetricSample
    # #1565 item 15 (audit T4): the median and the longest wait, as the mockup shows them. Additive.
    decision_wait_median_seconds: FactoryMetricSample | None = None
    decision_wait_longest_seconds: FactoryMetricSample | None = None
    rate_limited_time: FactoryMetricSample
    agent_errors: FactoryMetricSample


class FrozenLessonSuggestion(BaseModel):
    id: int
    text: str


class FrozenFinishView(BaseModel):
    request_id: int
    role: Literal["leader", "supervisor", "verifier"]
    agent_label: str
    status: Literal["received", "not_received"]
    body: str | None


class CampaignLessons(BaseModel):
    changes: list[ChangeMarker] | None
    change_coverage: str
    timing_coverage: str
    timing_unknown_reasons: list[str]
    unacted_suggestions: list[FrozenLessonSuggestion]
    views: list[FrozenFinishView]


class Snapshot(BaseModel):
    campaign_id: int
    selector: str
    started_at: datetime
    as_of: datetime
    calculation_version: str
    metrics: list[FactoryMetricSample]
    recorded_coverage: list[MeasureCoverageEntry]
    # Added by #1252. A snapshot stored before it has no such field and reads as an empty list.
    repositories: list[SnapshotRepository] = []
    repository_team_wide: list[str] = []  # snapshot field paths that the repository table does not apportion
    item_time: ItemTimeSection | None = None  # additive (#1246): an older frozen payload reads back unchanged
    time_went: TimeWentSection | None = None  # additive (#1419)
    bottlenecks: CampaignBottlenecks | None = None
    flow: FlowSection | None = None  # additive (#1453)
    size: SizeSection | None = None  # additive (#1454)
    reviews: CampaignReviews | None = Field(default=None, exclude_if=lambda value: value is None)
    ci: CiSection | None = None  # additive (#1247)
    friction: FrictionSection | None = None
    cost: CampaignCost | None = None
    early_open_issues: list[campaigns.CampaignMember] | None = None
    lessons: CampaignLessons | None = None  # captured on publication of the first final version
    design_reviews: list[dict] | None = None  # captured at Finish and carried into later versions
    design_review_notes: list[dict] | None = None
    # #1565 item 11: the name of each ``member:N`` actor in time went and the bottlenecks, its team slot's display name
    # (the member's own without a slot). Names, not measurements: outside the version digest. Additive.
    actor_labels: dict[str, str] = {}
    _ready_to_finish: bool | None = PrivateAttr(default=None)

    @property
    def ready_to_finish(self) -> bool | None:
        """Readiness belongs to the live membership observation, outside the frozen measurements."""
        return self._ready_to_finish


class RepositoryNotInCampaign(ValueError):
    """#1254: the chosen repository is not one of the campaign's repositories."""


def _cache_key(campaign: Campaign, repository: str | None) -> int | tuple[int, str]:
    return campaign.id if repository is None else (campaign.id, repository.lower())


def _restrict(membership, repository: str):
    """The membership of one repository (its spelling is not case-sensitive): the other repositories' members,
    departures and coverage are left out, so every section that reads the members is recalculated for it."""
    wanted = repository.lower()
    coverage = [row for row in membership.repositories if row.repo.lower() == wanted]
    if not coverage:
        raise RepositoryNotInCampaign(repository)
    return campaigns.CampaignMembership(
        members=[m for m in membership.members if m.repo.lower() == wanted],
        departures=[d for d in membership.departures if d.repo.lower() == wanted],
        repositories=coverage, unavailable=membership.unavailable,
        state_reasons={key: reason for key, reason in membership.state_reasons.items() if key[0] == wanted},
        departures_matching_selector={key: member for key, member in
                                      membership.departures_matching_selector.items() if key[0] == wanted})


def clear_cache() -> None:
    _cache.clear()
    _building.clear()
    _ask_membership_cache.clear()
    _live_waiting.clear()
    _live_failures.clear()


def cached_snapshot(campaign_id: int) -> Snapshot | None:
    """The last snapshot built for the campaign in this process, or None. Builds nothing and reads no GitHub (#1252).
    It may be older than the cache lifetime: its ``as_of`` says how old."""
    hit = _cache.get(campaign_id)
    return hit[2] if hit is not None else None


def _sample(name: str, unit: str, value: float | None, sample_count: int, *, source: str,
            reasons: list[str] | None = None, coverage: str = "full", unknown: int | None = None,
            excluded: int = 0) -> FactoryMetricSample:
    reasons = sorted(set(reasons or []))  # #1565: a reason once, also when two recorders give the same one
    unknown = unknown if unknown is not None else (1 if value is None else 0)
    return FactoryMetricSample(name=name, counting_unit=unit, value=value, sample_count=sample_count,
                               unknown_count=unknown, excluded_count=excluded, unknown_reasons=reasons, source=source,
                               coverage=coverage, calculation_version=CALCULATION_VERSION)


async def _team_events(db, campaign: Campaign):
    """The newest audit event that this team lifetime's measures can read (#1260 V1 review 128). The events are
    placed as ``_deliveries``, ``_markers`` and the pull facts place them: by the lifetime key, or, without a key,
    by a surviving reference to the lifetime's items, scopes or team. Another team's events never match."""
    key = campaign.team_context_key
    items = (select(GithubWorkItem.id).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
             .join(FactoryContextKey, _lifetime(key)))
    scopes = select(TeamGithubScope.id).join(FactoryContextKey, _lifetime(key))
    team = select(FactoryContextKey.numeric_id).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.context_key == key, FactoryContextKey.retired_at.is_(None))
    item_keys = select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "item", FactoryContextKey.numeric_id.in_(items))
    return await db.scalar(select(func.max(FactoryAuditEvent.id)).where(or_(
        FactoryAuditEvent.team_context_key == key, FactoryAuditEvent.item_context_key.in_(item_keys),
        FactoryAuditEvent.team_context_key.is_(None) & or_(
            FactoryAuditEvent.item_id.in_(items), FactoryAuditEvent.scope_id.in_(scopes),
            FactoryAuditEvent.team_preset_id.in_(team)))))


async def _fingerprint(db, campaign: Campaign, *, scoped: bool = False) -> tuple:
    """Everything the membership measures read from the database: any new or changed record misses the cache.
    The rate-limit measure is read again on every hit instead, with its windows, gaps and the recorder's state.

    The team lifetime's own repositories and work items are compared row by row (V1 review 6079984028): a newly
    watched repository, or a status change that leaves every maximum as it was, misses too.

    ``scoped`` (#1260) reads the audit events of this team lifetime only, for the identity of an ask version: another
    team's event never makes this campaign's ask stale. The cache keeps the global mark.
    """
    events = await (_team_events(db, campaign) if scoped else db.scalar(select(func.max(FactoryAuditEvent.id))))
    scopes = tuple((await db.execute(select(TeamGithubScope.id, TeamGithubScope.repo_owner, TeamGithubScope.repo_name,
                                            TeamGithubScope.created_at, AgentTeamPreset.parent_issue_url)
                                     .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
                                     .join(FactoryContextKey, _lifetime(campaign.team_context_key))
                                     .order_by(TeamGithubScope.id))).all())
    items = tuple((await db.execute(select(GithubWorkItem.id, GithubWorkItem.dispatch_status, GithubWorkItem.updated_at,
                                           GithubWorkItem.auto_merged_at, GithubWorkItem.pr_number,
                                           GithubWorkItem.created_at)
                                    .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
                                    .join(FactoryContextKey, _lifetime(campaign.team_context_key))
                                    .order_by(GithubWorkItem.id))).all())
    # #1852 (V1 review 729): acquiring a workspace changes its row before any audit event, and the queue split reads it
    leases = tuple((await db.execute(select(GithubWorkspace.id, GithubWorkspace.scope_id, GithubWorkspace.leased_item_id,
                                            GithubWorkspace.leased_at, GithubWorkspace.released_at)
                                     .join(TeamGithubScope, TeamGithubScope.id == GithubWorkspace.scope_id)
                                     .join(FactoryContextKey, _lifetime(campaign.team_context_key))
                                     .order_by(GithubWorkspace.id))).all())
    markers = tuple((entry.measure, entry.started_at) for entry in await upgrade.recorded_coverage(db, campaign))
    slot_recording = await audit.slot_change_recording_start(db)
    if slot_recording is not None:
        markers += (("slot_changes", slot_recording),)
    # Retiring the team ends the cache even with no repositories or work items (V1 review 6080664549).
    live = await audit.current_context_key(db, "team", campaign.preset_id) == campaign.team_context_key
    # #1246: installing the lifecycle coverage marker changes item time without any new event (V1 review 448).
    lifecycle = await audit.instrumentation_start(db)
    return (campaign.id, campaign.team_context_key, campaign.selector, campaign.status, campaign.started_at,
            campaign.finished_at, live, events, scopes, items, leases, markers, lifecycle, await _retro_rows(db, campaign),
            await _size_rows(db, campaign))


async def _retro_rows(db, campaign: Campaign) -> tuple:
    """#1419: every row "where the time went" reads that can change without an audit event, with its mutable fields,
    so an insert, update or deletion misses the cache (row by row, as for scopes and items above)."""
    items = (select(GithubWorkItem.id).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
             .join(FactoryContextKey, _lifetime(campaign.team_context_key)))
    scopes = select(TeamGithubScope.id).join(FactoryContextKey, _lifetime(campaign.team_context_key))
    watches = select(GithubRequiredCheckWatch.id).where(GithubRequiredCheckWatch.work_item_id.in_(items))
    reviewers = select(GithubHeadReview.reviewer_member_id).where(GithubHeadReview.work_item_id.in_(items)).union(
        select(GithubRevisionReview.reviewer_member_id).where(GithubRevisionReview.work_item_id.in_(items)))
    repositories = [f"repo:{owner}/{name}".lower() for owner, name in (await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
        .join(FactoryContextKey, _lifetime(campaign.team_context_key)))).all()]
    reads = [
        select(GithubCheckRunHistory.repository, GithubCheckRunHistory.check_run_id, GithubCheckRunHistory.head_sha,
               GithubCheckRunHistory.pr_number, GithubCheckRunHistory.check_name, GithubCheckRunHistory.app_slug,
               GithubCheckRunHistory.required, GithubCheckRunHistory.scope_id, GithubCheckRunHistory.app_id,
               GithubCheckRunHistory.conclusion, GithubCheckRunHistory.observed_at, GithubCheckRunHistory.job_created_at,
               GithubCheckRunHistory.started_at, GithubCheckRunHistory.completed_at,
               GithubCheckRunHistory.workflow_run_id, GithubCheckRunHistory.workflow_path,
               GithubCheckRunHistory.run_attempt)
        .where(GithubCheckRunHistory.scope_id.in_(scopes))
        .order_by(GithubCheckRunHistory.repository, GithubCheckRunHistory.check_run_id),
        select(*GithubCommitStatusHistory.__table__.c)
        .where(GithubCommitStatusHistory.scope_id.in_(scopes))
        .order_by(*GithubCommitStatusHistory.__table__.primary_key.columns),
        select(GithubHeadReview.id, GithubHeadReview.verdict, GithubHeadReview.status, GithubHeadReview.created_at,
               GithubHeadReview.ended_at, GithubHeadReview.head_sha, GithubHeadReview.pr_number,
               GithubHeadReview.scope_revision, GithubHeadReview.reviewer_member_id,
               GithubHeadReview.dispatch_nonce, GithubHeadReview.cause)
        .where(GithubHeadReview.work_item_id.in_(items)).order_by(GithubHeadReview.id),
        select(GithubRevisionReview.id, GithubRevisionReview.verdict, GithubRevisionReview.status,
               GithubRevisionReview.created_at, GithubRevisionReview.ended_at, GithubRevisionReview.watch_id,
               GithubRevisionReview.revision_id, GithubRevisionReview.reviewer_member_id,
               GithubRevisionReview.dispatch_nonce, GithubRevisionReview.head_sha, GithubRevisionReview.cause)
        .where(GithubRevisionReview.work_item_id.in_(items)).order_by(GithubRevisionReview.id),
        select(GithubRequiredCheckWatch.id, GithubRequiredCheckWatch.head_sha, GithubRequiredCheckWatch.pr_number,
               GithubRequiredCheckWatch.reviewer_member_id, GithubRequiredCheckWatch.completion_kind,
               GithubRequiredCheckWatch.changed_at, GithubRequiredCheckWatch.completed_at,
               GithubRequiredCheckWatch.scope_revision, GithubRequiredCheckWatch.observed_at,
               GithubRequiredCheckWatch.dispatch_nonce)
        .where(GithubRequiredCheckWatch.work_item_id.in_(items)).order_by(GithubRequiredCheckWatch.id),
        select(GithubRequiredCheckRecipient.id, GithubRequiredCheckRecipient.watch_id,
               GithubRequiredCheckRecipient.member_id, GithubRequiredCheckRecipient.message_id,
               MailMessage.recipient_member_id, MailMessage.delivery_key, MailMessage.created_at)
        .outerjoin(MailMessage, MailMessage.id == GithubRequiredCheckRecipient.message_id)
        .where(GithubRequiredCheckRecipient.watch_id.in_(watches)).order_by(GithubRequiredCheckRecipient.id),
        select(MailMessage.id, MailMessage.sender_member_id, MailMessage.recipient_member_id, MailMessage.created_at)
        .where(MailMessage.recipient_member_id.in_(reviewers), *retro_attempt_collector.historical_review_handoff_filter())
        .order_by(MailMessage.id),
        # #1497: the factory-caused spans rule 2 reads (V1 review 6100372271)
        select(GithubOwnerObservationPause.id, GithubOwnerObservationPause.status, GithubOwnerObservationPause.created_at,
               GithubOwnerObservationPause.paused_at, GithubOwnerObservationPause.resumed_at,
               GithubOwnerObservationPause.deadline)
        .where(GithubOwnerObservationPause.work_item_id.in_(items)).order_by(GithubOwnerObservationPause.id),
        select(OperationsFinding.id, OperationsFinding.subject, OperationsFinding.status, OperationsFinding.first_seen_at,
               OperationsFinding.resolved_at)
        .where(OperationsFinding.kind == "poll_rolled_back", func.lower(OperationsFinding.subject).in_(repositories))
        .order_by(OperationsFinding.id),  # this lifetime's repositories only (V1 review 6100440758)
        select(GithubApprovalRequest.id, GithubApprovalRequest.request_kind, GithubApprovalRequest.status,
               GithubApprovalRequest.created_at, GithubApprovalRequest.decided_at,
               GithubApprovalRequest.owner_member_id)
        .where(GithubApprovalRequest.work_item_id.in_(items)).order_by(GithubApprovalRequest.id),
        select(GithubAttemptScopeRevision.id, GithubAttemptScopeRevision.dispatch_nonce,
               GithubAttemptScopeRevision.owner_member_id, GithubAttemptScopeRevision.revision,
               GithubAttemptScopeRevision.phase, GithubAttemptScopeRevision.submitted_head_sha,
               GithubAttemptScopeRevision.submitted_at)
        .where(GithubAttemptScopeRevision.work_item_id.in_(items)).order_by(GithubAttemptScopeRevision.id),
    ]
    rows = []
    for read in reads:
        rows.append(tuple((await db.execute(read)).all()))
    return tuple(rows)


async def _reuse_snapshot(db, campaign, cache_key, key):
    hit = _cache.get(cache_key)
    if hit is None or hit[0] <= _clock():
        return None
    earlier_key = hit[1]
    live, as_of = key[3], key[1]
    same_live_cutoff = (live and earlier_key[3] and earlier_key[0] == key[0]
                        and 0 <= (as_of - hit[2].as_of).total_seconds() < CACHE_SECONDS)
    if earlier_key == key or same_live_cutoff:
        # A cache hit still reads pending rate-limit windows, which have no persisted revision.
        return await _refresh_rate_limited(db, campaign, hit, cache_key)
    return None


async def _build_live_read(engine, campaign_id, team_context_key, selector, client, repository):
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with sessions() as db:
        if engine.dialect.name == "sqlite":
            await db.execute(text("BEGIN"))
        campaign = await db.get(Campaign, campaign_id)
        if (campaign is None or campaign.team_context_key != team_context_key or campaign.selector != selector
                or campaign.status == "finished"):
            return None
        options = {} if repository is None else {"repository": repository}
        return await build_snapshot(db, campaign, client, **options)


def _start_live_read(key, args):
    global _live_build
    task = asyncio.create_task(_build_live_read(*args))
    _live_build = (key, task)
    task.add_done_callback(lambda done: _finish_live_read(key, done))
    return task


def _finish_live_read(key, task):
    global _live_build
    error = None if task.cancelled() else task.exception()
    if _live_build is None or _live_build[1] is not task:
        return
    _live_build = None
    if error is not None:
        # A detached failure marker must not retain an exception traceback or the worker's build.
        _live_failures[key] = (_clock() + _LIVE_FAILURE_SECONDS, isinstance(error, RepositoryNotInCampaign))
        _live_failures.move_to_end(key)
        if len(_live_failures) > _LIVE_FAILURE_LIMIT:
            _live_failures.popitem(last=False)
    while _live_waiting:
        next_key, (deadline, args) = _live_waiting.popitem(last=False)
        if deadline > _clock():
            _start_live_read(next_key, args)
            break


async def stop_live_snapshot_reads() -> None:
    _live_waiting.clear()
    active = _live_build
    if active is not None:
        active[1].cancel()
        await asyncio.gather(active[1], return_exceptions=True)
    _live_failures.clear()


def _previous_live_snapshot(campaign: Campaign, cache_key) -> Snapshot | None:
    hit = _cache.get(cache_key)
    identity = (campaign.id, campaign.team_context_key, campaign.selector)
    if hit is None or not hit[1][3] or hit[1][0][:3] != identity:
        return None
    previous = hit[2].model_copy()
    # Keep the old cutoff for the figures. Finishing needs a current readiness observation.
    previous._ready_to_finish = None
    return previous


async def read_live_snapshot(db, campaign: Campaign, client, *, repository: str | None = None) -> Snapshot | None:
    """Reuse a keyed snapshot during refresh. Return None while a cold key waits for its first build."""
    cache_key = _cache_key(campaign, repository)
    hit = _cache.get(cache_key)
    if hit is not None and hit[0] > _clock() and hit[1][3]:
        now = _naive_utc(datetime.now(UTC))
        fingerprint = await _fingerprint(db, campaign, scoped=True)
        snapshot = await _reuse_snapshot(db, campaign, cache_key, (fingerprint, now, now, True))
        if snapshot is not None:
            return snapshot
    bind = db.bind
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    key = (engine, cache_key, campaign.team_context_key, campaign.selector)
    failure = _live_failures.pop(key, None)
    if failure is not None and failure[0] > _clock():
        _, repository_missing = failure
        if repository_missing:
            raise RepositoryNotInCampaign(repository)
        raise RuntimeError("Campaign snapshot build failed")
    args = (engine, campaign.id, campaign.team_context_key, campaign.selector, client, repository)
    if _live_build is None:
        task = _start_live_read(key, args)
    elif _live_build[0] == key:
        task = _live_build[1]
    else:
        # Polling refreshes a scope's expiry without changing its place. An abandoned scope expires.
        now = _clock()
        for waiting_key, (deadline, _) in tuple(_live_waiting.items()):
            if deadline <= now:
                del _live_waiting[waiting_key]
        if key in _live_waiting or len(_live_waiting) < _LIVE_WAITING_LIMIT:
            _live_waiting[key] = (now + _LIVE_WAITING_SECONDS, args)
        return _previous_live_snapshot(campaign, cache_key)
    # A slow or disconnected reader must leave the one build running for the next poll.
    done, _ = await asyncio.wait((task,), timeout=LIVE_RESPONSE_SECONDS)
    if task not in done:
        return _previous_live_snapshot(campaign, cache_key)
    # This caller will see the original failure, so a later retry can build again.
    _live_failures.pop(key, None)
    return task.result()


async def build_snapshot(db, campaign: Campaign, client, *, as_of: datetime | None = None, observed_at: datetime | None = None,
                         cached: bool = True, membership=None, repository: str | None = None,
                         include_suite_growth: bool | None = None, historical_sizes: bool = False) -> Snapshot:
    """The campaign's snapshot up to ``as_of``; served from the cache while no record it reads has changed.

    Omit ``as_of`` for a current read that can reuse a fresh, matching live cutoff.
    ``observed_at`` is when the caller reads GitHub, ``as_of`` by default. GitHub reports the membership as it is
    then, so a read after the cutoff leaves the historical membership unknown (V1 review 6079984028).
    ``membership`` is a read that the caller already made (#1260): the snapshot is built from that one observation,
    never from a second read, and is not cached.
    ``repository`` (#1254) restricts the snapshot to one repository of the campaign, with every section recalculated
    for it. It has its own cache entry. A repository that the campaign does not watch raises RepositoryNotInCampaign.

    Freeze and recompute opt in to suite growth. The staged finish supplies its own membership, cutoff and uncached
    build. A live ask opts out even when it supplies an observation.
    """
    staged_finish = membership is not None and as_of is not None and not cached
    collect_suite_growth = staged_finish if include_suite_growth is None else include_suite_growth
    cached = cached and membership is None and not historical_sizes
    live_read = as_of is None and observed_at is None
    as_of = _naive_utc(as_of if as_of is not None else datetime.now(UTC))
    observed = _naive_utc(observed_at) if observed_at is not None else as_of
    cache_key = _cache_key(campaign, repository)
    if cached:
        # #1565: this team lifetime's own records key the cache. The factory-wide newest audit event changed on almost
        # every request, so the cache never hit; the ask identity already reads the team's events the same way.
        key = (await _fingerprint(db, campaign, scoped=True), as_of, observed, live_read)
        hit = await _reuse_snapshot(db, campaign, cache_key, key)
        if hit is not None:
            return hit
    single_flight = cached and live_read
    flight_key = (cache_key, campaign.team_context_key, campaign.selector)
    pending = _building.get(flight_key) if single_flight else None
    if pending is not None:
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if not pending.cancelled():
                raise  # this request itself was cancelled
            # V2 review (PR #1566): the building request was cancelled; this one builds instead of failing with it
    future = asyncio.get_running_loop().create_future() if single_flight else None
    if future is not None:
        _building[flight_key] = future
    try:
        # The sixth and seventh arguments are passed only when given, so a build double with five stays valid (#1484).
        args = (db, campaign, client, as_of, observed) + (() if membership is None else (membership,))
        options = {} if repository is None else {"repository": repository}
        if collect_suite_growth:
            options["collect_suite_growth"] = True
        if historical_sizes:
            options["historical_sizes"] = True
        snapshot = await _build(*args, **options)
    except BaseException as error:
        if future is not None:
            _building.pop(flight_key, None)
            if isinstance(error, asyncio.CancelledError):
                future.cancel()  # waiters see a cancelled build and build again themselves
            elif not future.done():
                future.set_exception(error)
                future.exception()  # marks it retrieved when no request is waiting
        raise
    if not live_read or repository is not None:
        snapshot._ready_to_finish = None
    if cached:
        _cache[cache_key] = (_clock() + CACHE_SECONDS, key, snapshot)
    if future is not None:
        _building.pop(flight_key, None)
        future.set_result(snapshot)
    return snapshot


async def _refresh_rate_limited(db, campaign: Campaign, hit: tuple, cache_key=None) -> Snapshot:
    """The caller's cached snapshot with its rate-limit sample read again. The cache entry is replaced only while it
    is still the one this caller read (V1 review 6080664549): a newer cutoff's entry that landed meanwhile stays."""
    snapshot = hit[2]
    coverage = await upgrade.recorded_coverage(db, campaign)
    fresh = await _rate_limited(db, coverage, snapshot.started_at, snapshot.as_of)
    metrics = sorted([m for m in snapshot.metrics if m.name != fresh.name] + [fresh], key=lambda m: m.name)
    if metrics == snapshot.metrics:
        return snapshot
    friction = snapshot.friction.model_copy(update={"rate_limited_time": fresh}) if snapshot.friction else None
    refreshed = snapshot.model_copy(update={"metrics": metrics, "friction": friction})
    cache_key = campaign.id if cache_key is None else cache_key
    if _cache.get(cache_key) is hit:
        _cache[cache_key] = (hit[0], hit[1], refreshed)
    return refreshed


@dataclass
class _ScopeMeasures:
    members: dict[tuple[str, int], campaigns.CampaignMember]
    campaign_progress: progress.CampaignProgress
    facts: _Deliveries
    coverage: str
    gaps: list[str]
    delivery_gaps: list[str]
    metrics: dict[str, FactoryMetricSample]
    item_time: ItemTimeSection
    spans: list[tuple[datetime | None, datetime | None, list[str]]]
    time_went: TimeWentSection
    bottlenecks: CampaignBottlenecks
    wait_durations: list[float]
    ci: CiSection
    ready_to_finish: bool | None
    item_bands: dict[tuple[str, int], str]
    span_members: list[tuple[str, int]] = field(default_factory=list)  # #1570: each span's member, in order


_READ = object()  # #1685: a reader not given the build's coverage marker reads it itself


def _latest_departures(membership, as_of):
    return {
        _identity(departure.repo, departure.issue_number): departure
        for departure in sorted(membership.departures, key=lambda entry: _naive_utc(entry.at))
        if _naive_utc(departure.at) <= as_of
    }


def _campaign_readmissions(membership, collected, as_of, observed):
    """Resolve later admissions only against a readable selector at the cutoff."""
    departures = _latest_departures(membership, as_of)
    readable = {row.repo.lower() for row in membership.repositories if row.complete}
    readmitted, unverified = set(), set()
    for item_id, issue in collected.item_identity.items():
        departure = departures.get(issue)
        if departure is None or departure.outcome != "deferred" or item_id in collected.unstable_items:
            continue
        if departure.work_item_id == item_id:
            continue
        admitted_at = collected.item_created[item_id]
        if not _naive_utc(departure.at) < admitted_at <= as_of:
            continue
        if departure.work_item_id is None or observed > as_of or issue[0] not in readable:
            unverified.add(issue)
        elif issue in membership.departures_matching_selector:
            readmitted.add(issue)
    restored = [membership.departures_matching_selector[key] for key in sorted(readmitted)]
    return replace(membership, members=[*membership.members, *restored]), readmitted, unverified


async def _measure_scope(db, campaign, membership, coverage, as_of, observed, collected,
                         only: str | None, pull_facts: dict[str, dict], *, facts: _Deliveries | None = None,
                         queue_pieces: list[QueuePiece] | None = None, marker=_READ,
                         merged_at: dict[str, datetime] | None = None,
                         done_work: dict[progress.IssueKey, datetime] | None = None,
                         readmitted: set[tuple[str, int]], unverified_readmissions: set[tuple[str, int]]) -> _ScopeMeasures:
    """The counts and timings used by both a snapshot and a row in its repository table. ``queue_pieces`` are the
    snapshot's queue split (#1853); a repository row passes none (#1906). A build passes its coverage ``marker`` and
    its PRs' ``merged_at`` once for every scope (#1685); each one not given is read by its reader."""
    gaps = [f"{repository.reason}: {repository.repo}" for repository in membership.repositories
            if not repository.complete]
    if membership.unavailable:
        gaps.append(membership.unavailable)
    complete = membership.complete
    # ``only`` is passed to the evidence readers only for a repository view, so a double with the old signature is valid.
    if facts is None:
        facts = await _deliveries(db, campaign, **({} if only is None else {"only": only}),
                                  **({} if merged_at is None else {"merged_at": merged_at}))
    # One member per GitHub issue: two scopes may spell the same repository differently (V1 review 6086115646).
    members: dict[tuple[str, int], campaigns.CampaignMember] = {}
    for m in membership.members:
        members.setdefault(_identity(m.repo, m.issue_number), m)
    if done_work is None:
        done_work = await progress.done_work_times(db, campaign.team_context_key)
    delivered = {key: facts.delivered[key] for key in members if key in facts.delivered}
    dated_work = {key for key, at in done_work.items() if key in members and _naive_utc(at) <= as_of}
    # The cutoff (V1 review 6079984028): only facts recorded by ``as_of`` count. GitHub reports today's membership,
    # so a later departure, a later delivery of a member, or a read after the cutoff leaves it unknown.
    if observed > as_of:
        gaps.append("membership_read_after_cutoff")
    if any(_naive_utc(d.at) > as_of for d in membership.departures):
        gaps.append("departure_after_cutoff")
    if any(at > as_of for times in delivered.values() for at in times):
        gaps.append("delivery_after_cutoff")
    known = complete and len(gaps) == 0
    label = "full" if known else ("partial" if any(r.complete for r in membership.repositories) else "unavailable")
    campaign_progress = progress.classify_progress(
        {key: member.state for key, member in members.items()}, delivered.keys() | dated_work,
        state_reasons=membership.state_reasons, unplaced_delivery=facts.unidentified,
    )

    def membership_sample(name: str, value: int) -> FactoryMetricSample:
        return _sample(name, "issue", value if known else None, len(members), source="github_membership",
                       reasons=gaps, coverage=label)

    def progress_sample(name: str, value: int) -> FactoryMetricSample:
        if not known or not campaign_progress.uncertain:
            return membership_sample(name, value)
        unavailable = not value and not campaign_progress.done
        return _sample(name, "issue", None if unavailable else value, len(members), source="github_membership",
                       reasons=["delivery_identity_unknown"], coverage="unavailable" if unavailable else "partial",
                       unknown=len(campaign_progress.uncertain))

    still_deferred = {issue for issue, departure in _latest_departures(membership, as_of).items()
                      if departure.outcome == "deferred" and issue not in readmitted
                      and not any(_naive_utc(departure.at) <= closed_at <= as_of
                                  for closed_at in (*facts.delivered.get(issue, ()), *facts.undelivered.get(issue, ())))}
    deferred_unknown = len(still_deferred & unverified_readmissions)
    deferred = len(still_deferred) - deferred_unknown
    metrics = {sample.name: sample for sample in (
        progress_sample("issues_in_scope", len(campaign_progress.in_scope)),
        progress_sample("merged", len(campaign_progress.done)),
        progress_sample("closed_without_delivery", len(campaign_progress.closed_without_delivery)),
        _sample("deferred", "issue", deferred if deferred or not deferred_unknown else None, deferred,
                source="factory_audit_events", coverage=("partial" if deferred else "unavailable")
                if deferred_unknown else "full",
                reasons=["readmission_selector_unavailable"] if deferred_unknown else [],
                unknown=deferred_unknown or None),
    )}
    # Timing and PR statistics still need historical evidence for delivery placement.
    closed_without_history = campaign_progress.closed_without_delivery
    delivery_gaps = []
    if campaign_progress.uncertain:
        delivery_gaps.append("delivery_identity_unknown")
    elif any(not any(at <= as_of for at in facts.undelivered.get(key, ())) for key in closed_without_history):
        delivery_gaps.append("delivery_history_missing")
    spans: list[tuple[datetime | None, datetime | None, list[str]]] = []
    span_members: list[tuple[str, int]] = []
    item_bands: dict[tuple[str, int], str] = {}
    item_time = await _item_time(db, campaign, list(members), facts, coverage, as_of,
                                 gaps + delivery_gaps, label, spans, span_members,
                                 pull_facts=pull_facts, item_bands=item_bands, marker=marker)
    time_went, bottlenecks, wait_durations, required_check_placement = await _time_went(
        db, campaign, list(members), coverage, as_of, gaps, collected=collected,
        **({} if queue_pieces is None else {"queue_pieces": queue_pieces}), **({} if marker is _READ else {"marker": marker}))
    scoped = {} if only is None else {"only": only}
    ci = await _ci_measures(db, campaign, members, facts, coverage, as_of, gaps, time_went,
                            required_check_placement, **scoped)
    ready = None
    if known:
        ready = bool(members or membership.departures) and not campaign_progress.remaining
    return _ScopeMeasures(members, campaign_progress, facts, label, gaps, delivery_gaps, metrics, item_time, spans, time_went,
                          bottlenecks, wait_durations, ci, ready, item_bands=item_bands, span_members=span_members)


@dataclass(frozen=True)
class _ItemReviews:
    rounds: int
    first_pass: bool
    causes: list[str | None]


def _review_stats(items: list[_ItemReviews], unknown_items: int) -> ReviewRoundStats:
    rounds = dict.fromkeys(("0", "1", "2", "3+"), 0)
    for item in items:
        rounds[str(item.rounds) if item.rounds < 3 else "3+"] += 1
    accepted = sum(item.first_pass for item in items)
    causes = Counter(cause for item in items for cause in item.causes)
    return ReviewRoundStats(
        items=len(items), unknown_items=unknown_items, rounds=rounds,
        median_rounds=median(item.rounds for item in items) if items else None,
        first_pass_accepted=accepted, first_pass_rate=accepted / len(items) if items else None,
        causes=[ReviewCauseCount(cause=cause, count=count)
                for cause, count in sorted(causes.items(), key=lambda entry: (entry[0] is None, entry[0] or ""))],
    )


def _member_attempts(collected: retro_attempt_collector.TeamAttempts, wanted: set[tuple[str, int]]):
    by_member: dict[tuple[str, int], list[retro_attempt_collector.CollectedAttempt]] = defaultdict(list)
    for attempt in collected.attempts:
        key = collected.item_identity.get(attempt.item_id)
        if key in wanted:
            by_member[key].append(attempt)
    # A positive-duration overlap from two item lifetimes leaves the issue's evidence ambiguous.
    ambiguous = {key for key, attempts in by_member.items()
                 if any(a.item_id != b.item_id and min(a.window.end, b.window.end) > max(a.window.start, b.window.start)
                        for a in attempts for b in attempts)}
    return by_member, ambiguous


def _campaign_reviews(measured: _ScopeMeasures, collected: retro_attempt_collector.TeamAttempts) -> CampaignReviews:
    """Use the already-bound reviews and the same changed-line bands as item time."""
    wanted = set(measured.members)
    by_member, ambiguous = _member_attempts(collected, wanted)
    unstable = {collected.item_identity[item_id] for item_id in collected.unstable_items
                if collected.item_identity.get(item_id) in wanted}
    missing = wanted - by_member.keys() - unstable
    unknown = missing | ambiguous | unstable
    reasons = set(measured.gaps) | (set(measured.time_went.unknown_reasons) & {
        "no_forward_coverage_marker", "dispatch_before_instrumentation"})
    if missing:
        reasons.add("no_attempt_recorded")
    if ambiguous:
        reasons.add("ambiguous_tracking")
    if unstable:
        reasons.add("item_lifetime_changed_during_read")
    for item_id, gaps in collected.review_gaps.items():
        key = collected.item_identity.get(item_id)
        if key in wanted:
            unknown.add(key)
            reasons.update(gaps)

    by_band: dict[str, list[_ItemReviews]] = {band: [] for band, _ in BANDS}
    by_band["unknown"] = []
    unknown_by_band = Counter(measured.item_bands.get(key, "unknown") for key in unknown)
    all_items: list[_ItemReviews] = []
    for key in wanted - unknown:
        heads = defaultdict(list)
        for attempt in by_member[key]:
            for review in attempt.reviews:
                heads[(review.pr_number, review.head_sha)].append(review)
        ordered = sorted(heads, key=lambda head: (min(review.at for review in heads[head]), head))
        first_pass = bool(ordered) and {review.verdict for review in heads[ordered[0]]} == {"accepted"}
        causes = []
        for reviews in heads.values():
            blocking = [review for review in reviews if review.verdict == "changes_required"]
            if blocking:
                recorded = min((review for review in blocking if review.cause),
                               key=lambda review: (review.at, review.cause), default=None)
                causes.append(recorded.cause if recorded else None)
        sample = _ItemReviews(len(heads), first_pass, causes)
        all_items.append(sample)
        by_band[measured.item_bands.get(key, "unknown")].append(sample)

    coverage = measured.coverage
    if unknown and not all_items:
        coverage = "unavailable"
    elif coverage == "full" and reasons:
        coverage = "partial"
    return CampaignReviews(
        overall=_review_stats(all_items, len(unknown)),
        by_size=[ReviewSizeBand(band=band, **_review_stats(items, unknown_by_band[band]).model_dump())
                 for band, items in by_band.items()],
        coverage=coverage, unknown_reasons=sorted(reasons),
    )


async def _build(db, campaign: Campaign, client, as_of: datetime, observed: datetime, membership=None,
                 repository: str | None = None, *, collect_suite_growth: bool = False,
                 historical_sizes: bool = False) -> Snapshot:
    started = _naive_utc(campaign.started_at)
    if membership is None:
        membership = await campaigns.members(db, campaign, client)
    if repository is not None:
        membership = _restrict(membership, repository)
    only = None if repository is None else repository.lower()
    collected = await retro_attempt_collector.collect_team_attempts(
        db, campaign.preset_id, campaign_start=started, as_of=as_of, team_context_key=campaign.team_context_key)
    membership, readmitted, unverified_readmissions = _campaign_readmissions(membership, collected, as_of, observed)
    coverage = await upgrade.recorded_coverage(db, campaign)
    # #1685: the team lifetime's PR facts are read once; the recorded facts, every merge time and friction share them
    pull_rows = await _pull_fact_rows(db, campaign.team_context_key)
    pull_facts = await _recorded_pull_facts(db, campaign.team_context_key, rows=pull_rows)
    merged_at = _pull_merged_at(pull_rows)
    done_work = await progress.done_work_times(db, campaign.team_context_key)
    facts = None
    members = {_identity(member.repo, member.issue_number) for member in membership.members}  # as _measure_scope
    if historical_sizes:
        facts = await _deliveries(db, campaign, **({} if only is None else {"only": only}), merged_at=merged_at)
        pull_facts.update(await _historical_pull_sizes(db, campaign, client, members, facts, as_of, pull_facts))
    # #1853: the queue and its split come first, so the ranking can credit the below-the-limit time. #1685: the build's
    # one read of the coverage marker, which every reader below shares
    marker = await audit.instrumentation_start(db)
    queue = queued_before_dispatch(collected, members, started, as_of, marker and _naive_utc(marker))
    scope_ids = {collected.item_scope[i.item_id] for i in queue if i.item_id in collected.item_scope}
    split, pieces = None, []
    if scope_ids:
        limits, autonomy, leases = await _queue_split_inputs(db, campaign, scope_ids, as_of)
        coverage_from = max(LEASE_AUDIT_SINCE, _naive_utc(marker)) if marker else as_of
        measurable = [i for i in queue if i.reason in (None, "open_at_cutoff") and i.start is not None]
        if measurable:  # V1 review 729: no measurable queue is unavailable, never four zero durations
            pieces = split_queue(measurable, collected.item_scope, limits, autonomy, leases, coverage_from, as_of)
            split = _queue_split(pieces)
    measured = await _measure_scope(db, campaign, membership, coverage, as_of, observed, collected, only,
                                    pull_facts, facts=facts, queue_pieces=pieces, marker=marker, merged_at=merged_at,
                                    done_work=done_work, readmitted=readmitted,
                                    unverified_readmissions=unverified_readmissions)
    gap_reasons = measured.gaps + measured.delivery_gaps
    rate_limit = await _rate_limited(db, coverage, started, as_of)
    flow = await _flow(db, campaign, measured.spans, as_of, gap_reasons, measured.coverage,
                       queued=_queue_measure(queue, measured.gaps, split),  # merge-history gaps don't bear on it
                       span_members=measured.span_members, time_went=measured.time_went,
                       ci_share=measured.ci.item_time_share if measured.ci is not None else None, recorded=coverage,
                       marker=marker)
    size = await _size(db, campaign, list(measured.members), measured.facts, coverage, as_of, gap_reasons,
                       measured.coverage, pull_facts)
    scoped = {} if only is None else {"only": only}
    ci, time_went = measured.ci, measured.time_went
    if collect_suite_growth:
        ci.suite_growth = await _suite_growth(db, campaign, client, membership, measured, started, as_of)
    friction = await _friction_measures(db, campaign, measured.members, measured.facts, coverage, as_of, measured.gaps,
                                        measured.delivery_gaps, time_went, measured.wait_durations, rate_limit, **scoped,
                                        marker=marker, pull_rows=pull_rows)
    bottlenecks = diagnosis.diagnose(  # #1258, #1495
        measured.bottlenecks, ci.check_outcomes if ci is not None else None,
        required_checks=ci.required_checks if ci is not None else None,
        queue_under_load=ci.queue_under_load if ci is not None else None,
        item_time_share=ci.item_time_share if ci is not None else None, item_time_seconds=time_went.total_seconds,
        item_time_exact=time_went.total_exact, waiting_exact=time_went.waiting_exact,
        factory_results=time_went.factory_results)
    cost_end = min(as_of, _naive_utc(campaign.finished_at)) if campaign.finished_at else as_of
    cost = await campaign_cost(db, campaign, started.replace(tzinfo=UTC), cost_end.replace(tzinfo=UTC))
    rows = _repositories(membership, measured.campaign_progress.in_scope, [
        gap for gap in measured.gaps if gap in _CUTOFF_GAPS
    ])
    repositories = []
    for row in rows:
        evidence = None
        if row.issues is not None:
            evidence = measured if only is not None else await _measure_scope(
                db, campaign, _restrict(membership, row.repo), coverage, as_of, observed, collected,
                row.repo.lower(), pull_facts, marker=marker, merged_at=merged_at, done_work=done_work,
                readmitted=readmitted, unverified_readmissions=unverified_readmissions)
        repositories.append(_repository_row(row, evidence))
    snapshot = Snapshot(
        campaign_id=campaign.id, selector=campaign.selector, started_at=started, as_of=as_of,
        calculation_version=CALCULATION_VERSION,
        metrics=sorted([*measured.metrics.values(), rate_limit], key=lambda sample: sample.name),
        recorded_coverage=[MeasureCoverageEntry(measure=c.measure, started_at=c.started_at, covered=c.covered,
                                                reason=c.reason) for c in coverage], item_time=measured.item_time,
        time_went=time_went, bottlenecks=bottlenecks, flow=flow, size=size,
        reviews=_campaign_reviews(measured, collected), ci=ci, friction=friction, cost=cost,
        repositories=repositories, repository_team_wide=["cost", "size.mail_messages", "size.mail_by_role"])
    snapshot.actor_labels = await _actor_labels(db, snapshot)
    snapshot._ready_to_finish = measured.ready_to_finish
    return snapshot


async def _suite_growth(db, campaign, client, membership, measured, began, as_of) -> CampaignSuiteGrowth:
    scopes = (await db.scalars(select(TeamGithubScope).join(FactoryContextKey, _lifetime(campaign.team_context_key))
                               .where(TeamGithubScope.created_at <= as_of))).all()
    by_repo = defaultdict(list)
    for scope in scopes:
        by_repo[f"{scope.repo_owner}/{scope.repo_name}".casefold()].append(scope)
    names = {coverage.repo.casefold(): coverage.repo for coverage in membership.repositories}
    merges, unknown = _friction_prs(measured.members, measured.facts, began, as_of)
    # A recorded PR can be discovered after a historical cutoff. Its provider merge time still binds the immutable
    # merge to the window. Membership acquired after the cutoff retains its independent coverage limitation.
    for member in measured.members:
        for at, artifact, _ in measured.facts.merges.get(member, ()):
            pull = _pull_identity(artifact)
            if pull and pull[0] == member[0] and began <= at <= as_of:
                merges.setdefault(pull, (artifact, at))
    checks = []
    if any(scope.test_suites for scope in scopes):
        checks, _, _, _, _ = await _campaign_checks(db, campaign, measured.members, measured.facts, began, as_of)
    return await collect_campaign_suite_growth(
        client, list(names.values()), by_repo, merges, checks, len(unknown), began, as_of,
        membership_complete=measured.coverage == "full",
    )


_MEMBER_ACTOR = re.compile(r"member:([1-9]\d{0,18})")


def _member_actors(snapshot: Snapshot) -> set[str]:
    actors = [row.actor for row in (snapshot.time_went.stages if snapshot.time_went else [])]
    sections = [snapshot.bottlenecks] if snapshot.bottlenecks else []
    for section in sections:
        for window in (section.whole_campaign, section.last_four_hours):
            stages = [*window.stages, *([window.largest_observed] if window.largest_observed else [])]
            actors += [stage.actor for stage in stages]  # a diagnosis investigates its own stage's actor
    for row in snapshot.repositories:
        if row.top_bottleneck is not None and row.top_bottleneck.stage is not None:
            actors.append(row.top_bottleneck.stage.actor)
    return {actor for actor in actors if _MEMBER_ACTOR.fullmatch(actor)}


async def _actor_labels(db, snapshot: Snapshot) -> dict[str, str]:
    """#1565 item 11: each member actor's slot display name, or the member's own name when it has no slot."""
    actors = _member_actors(snapshot)
    if not actors:
        return {}
    ids = [int(actor.split(":", 1)[1]) for actor in actors]
    rows = (await db.execute(
        select(MailTeamMember.id, MailTeamMember.display_name, AgentTeamSlot.display_name)
        .outerjoin(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
        .where(MailTeamMember.id.in_(ids)))).all()
    return {f"member:{member}": slot_name or member_name for member, member_name, slot_name in rows
            if slot_name or member_name}


_CUTOFF_GAPS = ("membership_read_after_cutoff", "departure_after_cutoff", "delivery_after_cutoff")


def _repositories(membership, members, cutoff: list[str]) -> list[SnapshotRepository]:
    """Each repository once (the spelling is not case-sensitive) with its issue count, unknown while any read of it
    is incomplete (#1252). The counts use the same members as ``issues_in_scope``. A gap at the cutoff leaves every
    count unknown, as it does the total (V1 review 114): today's membership is not the membership at ``as_of``."""
    per_repository: dict[str, int] = {}
    for repo, _number in members:
        per_repository[repo] = per_repository.get(repo, 0) + 1
    rows: dict[str, SnapshotRepository] = {}
    for coverage in membership.repositories:
        key = coverage.repo.lower()
        known = rows.get(key)
        complete = coverage.complete and (known is None or known.complete)
        reason = known.reason if known is not None and known.reason else coverage.reason
        counted = complete and not cutoff
        rows[key] = SnapshotRepository(repo=known.repo if known else coverage.repo,
                                       issues=per_repository.get(key, 0) if counted else None,
                                       complete=complete, reason=None if complete else reason,
                                       cutoff_gaps=cutoff)
    return list(rows.values())


def _repository_row(row: SnapshotRepository, measured: _ScopeMeasures | None) -> SnapshotRepository:
    if measured is None:
        reasons = row.cutoff_gaps or [row.reason or "membership_unavailable"]

        def unknown(name, unit):
            return _sample(name, unit, None, 0, source="repository_snapshot", reasons=reasons, coverage="unavailable")

        return row.model_copy(update={
            "issue_count": unknown("issues_in_scope", "issue"), "merged": unknown("merged", "issue"),
            "item_time": unknown("median_item_time_seconds", "second"), "ci_share": unknown("ci_item_time_share", "fraction"),
            "top_bottleneck": RepositoryBottleneck(state="unknown", coverage="unavailable", sample_count=None,
                                                   unknown_reasons=reasons),
        })

    spans = measured.spans
    durations = [(end - start).total_seconds() for start, end, _ in spans if start is not None and end is not None]
    timing_gaps = sorted(set(measured.gaps + measured.delivery_gaps)
                         | {reason for _, _, reasons in spans for reason in reasons}
                         | ({"merge_time_not_recorded"} if any(end is None for _, end, _ in spans) else set()))
    item_time = _retro_stat("median_item_time_seconds", "second", durations, "first_dispatch_to_merge",
                            timing_gaps, missing=len(spans) - len(durations))
    # #1853 (V1 review 6146314067): a row ranks without the queue in the whole and the filtered snapshot alike (#1906)
    window = (measured.time_went.rankings_without_queue or measured.bottlenecks).whole_campaign
    stage = window.stages[0] if window.stages else None
    top = RepositoryBottleneck(state=window.state, coverage=window.coverage,
                               sample_count=stage.items if stage is not None else window.items,
                               stage=stage, unknown_reasons=window.unknown_reasons)
    return row.model_copy(update={
        "issues": None if measured.campaign_progress.uncertain else row.issues,
        "reason": "delivery_identity_unknown" if measured.campaign_progress.uncertain else row.reason,
        "issue_count": measured.metrics["issues_in_scope"], "merged": measured.metrics["merged"],
        "item_time": item_time, "ci_share": measured.ci.item_time_share, "top_bottleneck": top,
    })


_LOST_GROUP = {source: "waiting" for source in ("dispatch", "decision", "effort", "ceiling", "hold", "pause", "mail",
                                                 "input")} | {
    source: "process" for source in ("required_check", "review", "check_watch", "head_review", "revision_review",
                                     "provider", "provider_blocked")} | {
    source: "active" for source in ("planning", "building", "approval_request")}


def _unaccounted_by_reason(gapped: list[tuple[int, list[tuple[datetime, datetime]]]], lost: list,
                           recorders: dict) -> dict[str, float]:
    """#1564: each attempt's unaccounted spans by why they are unaccounted, summed exactly; the first rule that holds:

    1. the item's own unattributed evidence covers the span: its reason (attempt_unproven, before_attempt_start, ...);
    2. a recorder wasn't recording yet, or isn't installed: decision waits first, then check runs (the engine's group
       precedence, waiting before process);
    3. otherwise no recorded interval.
    Evidence bound to no item (a team wait no attempt could take) never explains an item's time; it stays counted in
    ``unattributed`` and its reason."""
    from itertools import pairwise

    from app.services.retro_stage_engine import exact_seconds

    evidence: dict[int, list] = defaultdict(list)
    for record in lost:
        if record.item_id is not None and record.start is not None and record.end is not None \
                and record.start < record.end:
            evidence[record.item_id].append(record)
    late: list[tuple[str, datetime | None]] = []  # the label, and when the recorder started (None: never)
    for measure in ("decision_waits", "check_runs"):
        entry = recorders.get(measure)
        if entry is None or entry.started_at is None:
            late.append((f"{measure}: {entry.reason if entry else 'recording_not_installed'}", None))
        else:
            late.append((f"{measure}: recording_started_late", _naive_utc(entry.started_at)))
    sums: dict[str, Fraction] = defaultdict(Fraction)
    for item_id, spans in gapped:
        found = evidence.get(item_id, [])
        for start, end in spans:
            cuts = {start, end} | {t for record in found for t in (record.start, record.end) if start < t < end} | {
                at for _, at in late if at is not None and start < at < end}
            for left, right in pairwise(sorted(cuts)):
                reason = next((record.reason for record in found if record.start <= left and right <= record.end),
                              None) or next((label for label, at in late if at is None or right <= at),
                                            "no_recorded_interval")
                sums[reason] += exact_seconds(right - left)
    return {reason: float(seconds) for reason, seconds in sorted(sums.items())}


def _factory_time(attempt) -> tuple[Fraction, Fraction, int]:
    """#1497: the union of the attempt's factory-caused spans between dispatch and its limit, counted once, its time
    over that span, and how many spans it recorded there; exact, from recorded microseconds."""
    from app.services.retro_stage_engine import exact_seconds

    start, end = _naive_utc(attempt.dispatched_at), attempt.limit_reached_at  # the recorded dispatch (V1 6100372271)
    spans = sorted((max(s, start), min(e, end)) for _, s, e in attempt.factory_spans if max(s, start) < min(e, end))
    factory, cursor = Fraction(0), start
    for s, e in spans:
        if e > cursor:
            factory += exact_seconds(e - max(s, cursor))
            cursor = e
    return factory, exact_seconds(end - start) if end > start else Fraction(0), len(spans)


_POPULATION_GAPS = frozenset({"ambiguous_tracking", "item_lifetime_changed_during_read", "no_attempt_recorded",
                              "no_forward_coverage_marker", "dispatch_before_instrumentation"})


# v4.4.1: "Waits on a decision" counts the waits for someone to decide: a plan approval or continuation (decision), an
# effort extension (effort), a decision past the ceiling (ceiling) and a checkpoint hold, which the Supervisor or the
# Director releases (hold). A wait for a Mail reply or an answer on screen, for dispatch, or an observation pause is
# "waiting on someone" in where the time went, but not a decision; before, 469 short Mail waits on the Leader inflated
# the tile. An allowlist, so a new waiting stage is never counted as a decision by default (V2 review, PR #1566).
_DECISIONS = frozenset({"decision", "effort", "ceiling", "hold"})


def _is_decision_wait(span) -> bool:
    return span.group == "waiting" and span.stage in _DECISIONS


# #1570: the ranked stages a change marker compares, each with the recorder that feeds it. A decision is the "Waits on a
# decision" allowlist. Rework has no recorded duration yet (Supervisor 42060): it reads not recorded, never 0.
MARKER_STAGES = ("review", "required_check", "decision", "rework")
_RECORDED_MARKER_STAGES = {"review": ("process", "check_runs"), "required_check": ("process", "check_runs"),
                           "decision": ("waiting", "decision_waits")}
MARKER_STAGE_CHANGE = 0.2  # a stage is changed when its median moved by at least this share of before
MARKER_STAGE_SECONDS = 300.0  # and by at least this


def _marker_stage(row) -> str | None:
    if _is_decision_wait(row):
        return "decision"
    return row.stage if row.group == "process" and row.stage in ("review", "required_check") else None


@dataclass
class _RequiredCheckPlacement:
    runs_by_member: dict[tuple[str, int], Counter[RequiredRunKey]]
    gapped_members: set[tuple[str, int]]
    process_usable: bool


async def _time_went(db, campaign: Campaign, members: list[tuple[str, int]], coverage, as_of: datetime,
                     gaps: list[str], *, collected: retro_attempt_collector.TeamAttempts | None = None,
                     queue_pieces: list | None = None, marker=_READ
                     ) -> tuple[TimeWentSection, CampaignBottlenecks, list[float], _RequiredCheckPlacement]:
    """The campaign members' attempt time, split by the stage engine and summed; it reconciles with item time.

    A member whose attempts come from two overlapping item lifetimes (two rows tracking one issue) is ambiguous and
    unknown, never counted twice. Each group carries its recorder's coverage: a recorder not installed makes the group
    unknown, one that began inside the measured windows makes it a lower bound (V1 review 118)."""
    from app.services.retro_attempt_collector import DISPATCH_BASIS
    from app.services.retro_stage_engine import GROUPS, breakdown

    started = _naive_utc(campaign.started_at)
    wanted = set(members)
    if collected is None:
        collected = await retro_attempt_collector.collect_team_attempts(
            db, campaign.preset_id, campaign_start=started, as_of=as_of, team_context_key=campaign.team_context_key)
    # Members come from the collector's own lifetime-bound item read, never a separate one (V1 review 119).
    member_items = collected.item_identity
    by_member, ambiguous = _member_attempts(collected, wanted)
    reasons = set(gaps)
    if ambiguous:
        reasons.add("ambiguous_tracking")
    attempts = [attempt for key, found in by_member.items() if key not in ambiguous for attempt in found]
    lost = [u for u in collected.unattributed if u.item_id is None or member_items.get(u.item_id) in wanted]
    unstable = {member_items[i] for i in collected.unstable_items if member_items.get(i) in wanted}
    if unstable:  # their lifetime changed during the read: unknown, never another lifetime's time (V1 review 121)
        reasons.add("item_lifetime_changed_during_read")
    timed = {member_items[a.item_id] for a in attempts}
    groups = dict.fromkeys(GROUPS, 0.0)
    total = unaccounted = overlap = 0.0
    total_exact = waiting_exact = Fraction(0)
    factory_results = []
    stages: dict[tuple[str, str, str], list] = {}
    ranking_attempts = []
    wait_durations: list[float] = []
    gapped: list[tuple[int, list[tuple[datetime, datetime]]]] = []  # #1564: each attempt's unaccounted spans
    placed_required_runs: dict[tuple[str, int], Counter[RequiredRunKey]] = defaultdict(Counter)
    member_stages: dict[tuple[str, int], list[tuple[datetime, datetime, dict[str, float]]]] = {}  # #1570
    for attempt in attempts:
        wait_durations.extend((span.end - span.start).total_seconds() for span in attempt.intervals
                              if _is_decision_wait(span))
        member = member_items[attempt.item_id]
        if attempt.placed_required_runs:
            placed_required_runs[member].update(attempt.placed_required_runs)
        result = breakdown(attempt.window, attempt.intervals)
        gapped.append((attempt.item_id, result.gaps))
        summed = dict.fromkeys((*_RECORDED_MARKER_STAGES, "total"), 0.0)
        member_stages.setdefault(member, []).append((attempt.window.start, attempt.window.end, summed))
        summed["total"] = result.total_seconds
        for row in result.stages:
            if (stage := _marker_stage(row)) is not None:
                summed[stage] += row.share_seconds
        ranking_attempts.append(RankingAttempt(member_items[attempt.item_id], attempt.window, attempt.intervals, result))
        total, unaccounted, overlap = (total + result.total_seconds, unaccounted + result.unaccounted_seconds,
                                       overlap + result.overlap_seconds)
        total_exact += result.total_exact
        if attempt.limit_reached_at is not None:  # #1497
            factory_results.append((member_items[attempt.item_id], *_factory_time(attempt)))
        waiting_exact += result.groups_exact["waiting"]
        for group, seconds in result.groups.items():
            groups[group] += seconds
        for row in result.stages:
            sums = stages.setdefault((row.group, row.stage, row.actor), [0.0, 0.0, 0, False])
            sums[0], sums[1], sums[2] = sums[0] + row.share_seconds, sums[1] + row.wall_seconds, sums[2] + 1
            sums[3] = sums[3] or row.stage == "dispatch"  # #1565: only a re-dispatch wait is waiting for dispatch
    reasons |= {u.reason for u in lost}
    if wanted - set(by_member) - unstable:  # members with no recorded attempt; ambiguous or unstable ones say so
        reasons.add("no_attempt_recorded")
    earliest = min((a.window.start for a in attempts), default=None)
    marker = await audit.instrumentation_start(db) if marker is _READ else marker
    if marker is None:
        reasons.add("no_forward_coverage_marker")
    elif earliest is not None and _naive_utc(marker) > started:
        # An earlier dispatch in the campaign may be missing. The windows start at their dispatch now (#1565), so the
        # campaign start, not the earliest window, is where an unrecorded dispatch could lie.
        reasons.add("dispatch_before_instrumentation")
    recorders = {c.measure: c for c in coverage}
    group_coverage = dict.fromkeys(GROUPS, "full")
    for group, measure in (("process", "check_runs"), ("waiting", "decision_waits")):
        entry = recorders.get(measure)
        if entry is None or entry.started_at is None:
            group_coverage[group] = "unavailable"
            reasons.add(f"{measure}: {entry.reason if entry else 'recording_not_installed'}")
        elif earliest is not None and _naive_utc(entry.started_at) > earliest:
            group_coverage[group] = "partial"  # what was recorded is kept, as a lower bound
            reasons.add(f"{measure}: recording_started_late")
    # A recorded check loss can be assigned to an item. Other process losses or recorder gaps cannot be
    # repaired by excluding an individual member from the CI share.
    process_usable = group_coverage["process"] == "full"
    check_gap_members = set()
    for event in lost:
        if _LOST_GROUP.get(event.source) == "process":
            if event.source == "required_check" and (member := member_items.get(event.item_id)) is not None:
                check_gap_members.add(member)
            else:
                process_usable = False
    # Evidence the collector couldn't place makes the group it would have fed a lower bound (V1 review 119).
    for group in sorted({_LOST_GROUP[u.source] for u in lost if u.source in _LOST_GROUP}):
        if group_coverage[group] == "full":
            group_coverage[group] = "partial"
        reasons.add(f"{group}: unattributed_evidence")
    review_timing_gaps = {reason for item, missing in collected.review_timing_gaps.items()
                          if member_items.get(item) in wanted for reason in missing}
    if review_timing_gaps:
        reasons.update(review_timing_gaps)
        if group_coverage["process"] == "full":
            group_coverage["process"] = "partial"
    known = bool(attempts)
    recorded = dict(group_coverage)  # #1853: what the recorders cover, whether or not an attempt was seen
    if not known:
        group_coverage = dict.fromkeys(GROUPS, "unavailable")
    section = TimeWentSection(
        items=len(timed), attempts=len(attempts), unknown_items=len(wanted) - len(timed), unattributed=len(lost),
        total_seconds=total if known else None,
        groups={g: (v if group_coverage[g] != "unavailable" else None) for g, v in groups.items()},  # all with none
        group_coverage=group_coverage, unaccounted_seconds=unaccounted if known else None,
        overlap_seconds=overlap if known else None,
        stages=[StageRow(group=g, stage=st, actor=a, share_seconds=v[0], wall_seconds=v[1], attempts=v[2],
                         coverage=group_coverage[g], basis=DISPATCH_BASIS if v[3] else None)
                for (g, st, a), v in sorted(stages.items(), key=lambda kv: (GROUPS.index(kv[0][0]), kv[0][1:]))],
        coverage="unavailable" if not known else ("partial" if reasons else "full"), unknown_reasons=sorted(reasons),
        changes_required=sum(a.changes_required for a in attempts) if known else None,
        unaccounted_by_reason=_unaccounted_by_reason(gapped, lost, recorders) if known else None)
    section._total_exact = total_exact if known else None
    section._factory_results = factory_results if known else None
    section._member_stages = member_stages if known else None
    # The waiting denominator needs the whole population: every member timed, the membership read complete and no
    # earlier attempt possibly missing (V1 reviews 523, 527). The waiting group's coverage already carries its own
    # recording gaps and unplaced waits; process-only gaps don't bear on it.
    whole_population = len(timed) == len(wanted) and not gaps and not reasons & _POPULATION_GAPS
    section._waiting_exact = (waiting_exact if known and group_coverage["waiting"] == "full" and whole_population
                              else None)
    # #1853 (V1 review 6146314067): queue time measured before any dispatch still ranks under its recorders' coverage,
    # while item time stays unknown
    rankings = build_bottlenecks(ranking_attempts, start=started, as_of=as_of,
                                 group_coverage=recorded if queue_pieces else group_coverage,
                                 unknown_reasons=section.unknown_reasons, queue=queue_pieces or ())
    if queue_pieces:  # without a queue the rows read ``rankings`` itself; set only when it differs, like the others
        section._rankings_without_queue = build_bottlenecks(ranking_attempts, start=started, as_of=as_of,
                                                            group_coverage=group_coverage,
                                                            unknown_reasons=section.unknown_reasons)
    placement = _RequiredCheckPlacement(placed_required_runs, check_gap_members,
                                        process_usable and not review_timing_gaps)
    return section, rankings, wait_durations, placement


def _p85(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(0.85 * len(ordered)) - 1]


def _band_of(lines: int) -> str:
    return next(name for name, upper in BANDS if upper is None or lines <= upper)


async def _item_time(db, campaign: Campaign, members: list[tuple[str, int]], facts: _Deliveries, coverage,
                     as_of: datetime, gaps: list[str], membership: str,
                     spans: list | None = None, span_members: list | None = None, *,
                     pull_facts: dict[str, dict], item_bands: dict[tuple[str, int], str], marker=_READ) -> ItemTimeSection:
    """Each member delivered by the cutoff, from its evidenced first dispatch to its earliest merge, by size band.
    ``spans`` receives each merged member's (first dispatch or None, first merge or None when GitHub gave no time,
    why the start is unknown), and ``span_members`` the member of each, in the same order (#1570)."""
    marker = await audit.instrumentation_start(db) if marker is _READ else marker
    marker = marker and _naive_utc(marker)
    facts_entry = next(c for c in coverage if c.measure == "pull_request_facts")
    facts_from = facts_entry.started_at and _naive_utc(facts_entry.started_at)
    began = _naive_utc(campaign.started_at)
    # The live items of the team lifetime by their current item key: a merge's own lifetime finds its row, and a
    # replacement row (a new key) never stands in for an old merge (V1 review 448).
    live = {row.context_key: row for row in (await db.execute(
        select(GithubWorkItem.id, GithubWorkItem.created_at, FactoryContextKey.context_key)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .join(FactoryContextKey, _lifetime(campaign.team_context_key))
        .join(_item_keys, (_item_keys.key_kind == "item") & (_item_keys.numeric_id == GithubWorkItem.id)
              & _item_keys.retired_at.is_(None))
        .with_only_columns(GithubWorkItem.id, GithubWorkItem.created_at, _item_keys.context_key))).all()}
    rows: dict[str, list[tuple[float | None, list[str]]]] = {name: [] for name, _ in BANDS}
    rows["unknown"] = []
    for key in members:
        merges = [merge for merge in facts.merges.get(key, ()) if began <= merge[0] <= as_of]
        if not merges:
            # A PR merge GitHub gave no time is unknown; a non-merge delivery is outside this metric (V1 review 115).
            if any(began <= at <= as_of for at, _ in facts.untimed_prs.get(key, ())):
                rows["unknown"].append((None, ["merge_time_not_recorded"]))
                if spans is not None:
                    spans.append((None, None, []))
                if span_members is not None:
                    span_members.append(key)
            continue
        end = min(at for at, _, _ in merges)
        tied = [merge for merge in merges if merge[0] == end]
        artifacts = {artifact.lower() for _, artifact, _ in tied if artifact}
        lifetimes = {lifetime for _, _, lifetime in tied}
        if len(lifetimes) > 1:
            start, reasons = None, ["ambiguous_tracking"]
        else:
            start, reasons = await _first_dispatch(db, live, next(iter(lifetimes)), marker, began, end)
        size = pull_facts.get(next(iter(artifacts))) if len(artifacts) == 1 else None
        line_size, why = _pull_line_size(size, end, facts_from)
        if len(artifacts) > 1:
            band, why = "unknown", "conflicting_artifacts"
        elif not artifacts and why == "pull_request_facts_missing":
            band, why = "unknown", "artifact_not_recorded"
        elif line_size is None or line_size.counted_lines is None:
            band = "unknown"
        else:
            band = _band_of(line_size.counted_lines)
        item_bands[key] = band
        rows[band].append(((end - start).total_seconds() if start is not None else None,
                           reasons + ([why] if why else [])))
        if spans is not None:
            spans.append((start, end, reasons))
        if span_members is not None:
            span_members.append(key)
    bands = []
    for band, entries in rows.items():
        times = [seconds for seconds, _ in entries if seconds is not None]
        reasons = sorted({reason for _, why in entries for reason in why})
        bands.append(BandRow(
            band=band, items=len(entries), timed=len(times), median_seconds=median(times) if times else None,
            p85_seconds=_p85(times) if times else None, small_sample=0 < len(times) < SMALL_SAMPLE,
            coverage="full" if times and len(times) == len(entries) else ("partial" if times else "unavailable"),
            unknown_reasons=reasons))
    items = sum(row.items for row in bands)
    timed = sum(row.timed for row in bands)
    reasons = sorted({reason for row in bands for reason in row.unknown_reasons} | set(gaps))
    complete = timed == items and not rows["unknown"] and not gaps
    label = "full" if complete and items else ("unavailable" if not timed or membership == "unavailable"
                                               else "partial")
    return ItemTimeSection(items=items, timed=timed, coverage=label, unknown_reasons=reasons, bands=bands)


# #1453: the configuration sources of ``policy_change`` (the Supervisor's answers on #1246). The Supervisor's clock and
# registration transitions share the kind but are not settings, and a dispatch pause is an operator intervention.
_MARKER_SOURCES = ("agent_teams.update_github_scope", "agent_teams.update_github_scope_continuation_policy",
                   "agent_team_service.update_preset", "agent_team_service.update_work_settings")


# #1570 (Supervisor 41999): the explicit mapping of a changed field to the stage it is about; any other maps to none.
_MARKER_STAGE_FIELDS = {
    **dict.fromkeys(("review_hold_label", "max_approval_rounds", "verifier_roles"), "review"),
    **dict.fromkeys(("max_plan_estimate_minutes", "max_item_effort_minutes", "effort_extension_cap_minutes",
                     "effort_extension_cap_percent"), "decision"),
    **dict.fromkeys(("continuation_enabled", "max_continuation_revisions", "max_continuation_failed_heads",
                     "max_failed_heads_per_revision"), "rework"),
    "required_checks": "required_check",  # in the delivery policy, which no marker source records yet (#1885)
}
# The disclosed limits of the marker comparison, for the UI copy (#1883). The second (Supervisor 42189): a decision
# wait keeps the headline's equal split of any overlap with a pause; strict subtraction is follow-up #1885.
MARKER_LIMITS = ["required_check_changes_not_marker_sources", "decision_waits_share_pause_overlap"]


@dataclass(frozen=True)
class QueuedInterval:
    """#1569: one member's backlog queue, from admission to its first dispatch. #1852 splits it at the limit."""
    member: tuple[str, int]
    item_id: int | None
    start: datetime | None  # the admission: the later of the campaign start and the item's creation
    end: datetime | None  # the first dispatch; None while still queued at the cutoff, or when unknown
    reason: str | None  # None when known; open_at_cutoff while queued; else why it is unknown


def queued_before_dispatch(collected: retro_attempt_collector.TeamAttempts, members: set[tuple[str, int]],
                           campaign_start: datetime, as_of: datetime, marker: datetime | None) -> list[QueuedInterval]:
    """Each member's queue before its first dispatch, which is where its item time starts (#1565), so the two never
    overlap. A member first dispatched before its admission (before the campaign) has no queue in it and is left out,
    and so is one admitted after the cutoff. A row created after the cutoff is no evidence then (V1 review 176). The
    first recorded dispatch is the first only when the ledger covers the item's whole life, from its creation; else
    an earlier dispatch may be missing and the queue is unknown."""
    rows: dict[tuple[str, int], list[int]] = defaultdict(list)
    for item_id, key in collected.item_identity.items():
        if key in members:
            rows[key].append(item_id)
    found = []
    for key in sorted(members):
        ids = rows.get(key, [])
        created = collected.item_created
        if ids and all(item_id in created and created[item_id] > as_of for item_id in ids):
            continue  # admitted only after the cutoff
        ids = [item_id for item_id in ids if item_id not in created or created[item_id] <= as_of]
        readable = [item_id for item_id in ids if item_id in collected.item_created]
        if any(item_id in collected.unstable_items for item_id in ids):
            reason = "item_lifetime_changed_during_read"
        elif not readable:
            reason = "item_not_recorded"
        elif len(readable) > 1:
            reason = "several_item_rows"  # which row's admission starts the queue is not established
        else:
            (item_id,) = readable
            start = max(campaign_start, collected.item_created[item_id])
            end = collected.first_dispatched.get(item_id)
            if start > as_of or (end is not None and end < start):
                continue
            if marker is None or marker > collected.item_created[item_id]:
                found.append(QueuedInterval(key, item_id, start, None, "no_forward_coverage_marker" if marker is None
                                            else "dispatch_before_instrumentation"))
            else:
                found.append(QueuedInterval(key, item_id, start, end, None if end is not None else "open_at_cutoff"))
            continue
        found.append(QueuedInterval(key, None, None, None, reason))
    return found


# #1852: workspace releases are audited from this date (github_workspace_service._release_acquisition), so held leases
# are only provable from it on
LEASE_AUDIT_SINCE = datetime(2026, 10, 7)


@dataclass(frozen=True)
class QueuePiece:
    """#1852: a part of a member's queue, cut where the leases, the limit, a pause or the coverage change. #1853 ranks
    the below-the-limit pieces."""
    member: tuple[str, int]
    start: datetime
    end: datetime
    kind: str  # at_limit, below_limit, paused or unknown
    reason: str | None = None  # why an unknown piece is unknown


@dataclass(frozen=True)
class _Lease:
    item: str  # the item lifetime's context key (V1 review 729: a deleted row keeps its ledger identity)
    start: datetime | None  # leased_at; None when it was not recorded
    occupied_from: datetime | None  # the item's first recorded dispatch inside the lease; None when there is none
    end: datetime  # its release, or as_of while it is still held


def _value_at(changes: list[tuple[datetime, object]], at: datetime):
    """The after value of the latest recorded change at or before ``at``; None before the first one (Supervisor
    instruction on #1852: never inferred from a later change or from the current setting)."""
    value = None
    for changed, after in changes:
        if changed > at:
            break
        value = after
    return value


async def _queue_split_inputs(db, campaign: Campaign, scope_ids: set[int], as_of: datetime):
    """Each scope's recorded dispatch-limit changes, the team's autonomy changes, and each scope's workspace leases:
    released ones from their applied release (leased_at in its operation id), held ones from the workspace row."""
    limits: dict[int, list[tuple[datetime, int]]] = defaultdict(list)
    autonomy: list[tuple[datetime, bool]] = []
    for row in (await db.execute(
            select(FactoryAuditEvent.occurred_at, FactoryAuditEvent.scope_id, FactoryAuditEvent.team_context_key,
                   FactoryAuditEvent.after_values)
            .where(FactoryAuditEvent.event_kind == "policy_change", FactoryAuditEvent.action_outcome == "applied",
                   FactoryAuditEvent.occurred_at <= as_of,
                   or_(FactoryAuditEvent.scope_id.in_(scope_ids),
                       FactoryAuditEvent.team_context_key == campaign.team_context_key))
            .order_by(FactoryAuditEvent.occurred_at, FactoryAuditEvent.id))).all():
        after, at = row.after_values or {}, _naive_utc(row.occurred_at)
        if row.scope_id in scope_ids and isinstance(after.get("max_concurrent_dispatched"), int):
            limits[row.scope_id].append((at, after["max_concurrent_dispatched"]))
        if row.team_context_key == campaign.team_context_key and isinstance(after.get("autonomy_enabled"), bool):
            autonomy.append((at, after["autonomy_enabled"]))
    spans: dict[int, list[tuple[str, datetime | None, datetime]]] = defaultdict(list)
    for row in (await db.execute(
            select(FactoryAuditEvent.id, FactoryAuditEvent.occurred_at, FactoryAuditEvent.scope_id,
                   FactoryAuditEvent.item_context_key, FactoryAuditEvent.operation_id)
            .where(FactoryAuditEvent.event_kind == "workspace_release", FactoryAuditEvent.action_outcome == "applied",
                   FactoryAuditEvent.scope_id.in_(scope_ids)))).all():
        _, _, leased = (row.operation_id or "").rpartition(":leased_at:")
        try:
            start = _naive_utc(datetime.fromisoformat(leased))
        except ValueError:
            start = None
        if start is None or start <= as_of:
            spans[row.scope_id].append((row.item_context_key or f"release:{row.id}", start,
                                        min(_naive_utc(row.occurred_at), as_of)))
    held_keys = aliased(FactoryContextKey)
    for row in (await db.execute(
            select(GithubWorkspace.id, GithubWorkspace.scope_id, GithubWorkspace.leased_at, held_keys.context_key)
            .outerjoin(held_keys, (held_keys.key_kind == "item") & (held_keys.numeric_id == GithubWorkspace.leased_item_id)
                       & held_keys.retired_at.is_(None))
            .where(GithubWorkspace.scope_id.in_(scope_ids), GithubWorkspace.leased_item_id.is_not(None)))).all():
        start = _naive_utc(row.leased_at) if row.leased_at is not None else None  # V1 review 729: kept, unknown start
        if start is None or start <= as_of:
            spans[row.scope_id].append((row.context_key or f"workspace:{row.id}", start, as_of))
    keys = {key for scope in spans.values() for key, _, _ in scope}
    dispatches: dict[str, list[datetime]] = defaultdict(list)
    if keys:
        for row in (await db.execute(
                select(FactoryAuditEvent.item_context_key, FactoryAuditEvent.occurred_at)
                .where(FactoryAuditEvent.event_kind == "work_lifecycle", FactoryAuditEvent.item_context_key.in_(keys),
                       FactoryAuditEvent.after_values["dispatch_status"].as_string() == "dispatched"))).all():
            dispatches[row.item_context_key].append(_naive_utc(row.occurred_at))
    leases: dict[int, list[_Lease]] = defaultdict(list)
    for scope_id, found in spans.items():
        for key, start, end in found:
            first = min((at for at in dispatches.get(key, ()) if start is not None and start <= at <= end), default=None)
            leases[scope_id].append(_Lease(key, start, first, end))
    return limits, autonomy, leases  # query order: same-time events resolve by audit id (V1 review 729)


def split_queue(queue: list[QueuedInterval], item_scope: dict[int, int], limits, autonomy, leases,
                coverage_from: datetime, as_of: datetime) -> list[QueuePiece]:
    """#1852: each queued interval (an open one up to ``as_of``) cut and classed by the Supervisor's held-lease rule.

    A lease occupies a slot from its item's first recorded dispatch inside it to its release; the part before that
    dispatch is unknown, since the acquisition itself is not audited. A limit or autonomy value is known only from a
    recorded change at or before the instant. Unknown is never counted as at or below the limit."""
    pieces = []
    for interval in queue:
        if interval.reason not in (None, "open_at_cutoff") or interval.start is None:
            continue
        end = interval.end if interval.end is not None else as_of
        scope_id = item_scope.get(interval.item_id)
        held = leases.get(scope_id, [])
        changes = limits.get(scope_id, [])
        edges = {interval.start, end, coverage_from} | {at for at, _ in changes} | {at for at, _ in autonomy} | {
            t for lease in held for t in (lease.start, lease.occupied_from, lease.end) if t is not None}
        cuts = sorted(t for t in edges if interval.start <= t <= end)
        for left, right in pairwise(cuts):
            limit, enabled = _value_at(changes, left), _value_at(autonomy, left)
            if left < coverage_from:
                kind, reason = "unknown", "before_lease_coverage"
            elif any(lease.start is None and left < lease.end for lease in held):  # bounded by its release
                kind, reason = "unknown", "lease_start_not_recorded"
            elif limit is None:
                kind, reason = "unknown", "limit_before_first_policy_change"
            elif enabled is None:
                kind, reason = "unknown", "autonomy_before_first_policy_change"
            elif any(lease.start is not None and lease.start <= left and right <= (lease.occupied_from or lease.end)
                     for lease in held):
                kind, reason = "unknown", "lease_before_dispatch_record"
            elif limit == 0 or not enabled:
                kind, reason = "paused", None
            else:
                occupied = {lease.item for lease in held
                            if lease.occupied_from is not None and lease.occupied_from <= left and right <= lease.end}
                kind, reason = ("at_limit" if len(occupied) >= limit else "below_limit"), None
            pieces.append(QueuePiece(interval.member, left, right, kind, reason))
    return pieces


def _queue_split(pieces: list[QueuePiece]) -> QueueSplit:
    from app.services.retro_stage_engine import exact_seconds

    sums: dict[str, Fraction] = defaultdict(Fraction)
    for piece in pieces:
        sums[piece.kind] += exact_seconds(piece.end - piece.start)
    return QueueSplit(at_limit_seconds=float(sums["at_limit"]), below_limit_seconds=float(sums["below_limit"]),
                      paused_seconds=float(sums["paused"]), unknown_seconds=float(sums["unknown"]),
                      unknown_reasons=sorted({piece.reason for piece in pieces if piece.reason}))


def _queue_measure(queue: list[QueuedInterval], gaps: list[str], split: QueueSplit | None = None) -> QueueMeasure:
    times = [(interval.end - interval.start).total_seconds() for interval in queue if interval.reason is None]
    unknown = [interval for interval in queue if interval.reason not in (None, "open_at_cutoff")]
    reasons = sorted({interval.reason for interval in unknown} | set(gaps))
    return QueueMeasure(
        items=len(times), median_seconds=median(times) if times else None, p85_seconds=_p85(times) if times else None,
        small_sample=0 < len(times) < SMALL_SAMPLE, open=sum(i.reason == "open_at_cutoff" for i in queue),
        unknown=len(unknown), coverage=("partial" if reasons else "full") if times else "unavailable",
        unknown_reasons=reasons, split=split)


async def _flow(db, campaign: Campaign, spans: list, as_of: datetime, gaps: list[str], membership: str,
                *, queued: QueueMeasure | None = None, span_members: list | None = None,
                time_went: TimeWentSection | None = None, ci_share: FactoryMetricSample | None = None,
                recorded=(), marker=_READ) -> FlowSection:
    """Merges per UTC ISO week and per UTC day, each member once in its first merge's, and before-and-after at each
    marker: the item time and, given ``time_went``, its stage waits and CI share over the same items (#1570)."""
    began = _naive_utc(campaign.started_at)
    ends = [end for _, end, _ in spans if end is not None]
    unknown_merges = len(spans) - len(ends)
    weeks, monday = [], (began - timedelta(days=began.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    while monday <= as_of:
        following = monday + timedelta(days=7)
        weeks.append(WeekRow(week_start=monday.date(), merges=sum(monday <= end < following for end in ends),
                             partial=began > monday or as_of < following))
        monday = following
    days, midnight = [], began.replace(hour=0, minute=0, second=0, microsecond=0)
    while midnight <= as_of:
        following = midnight + timedelta(days=1)
        days.append(DayRow(day=midnight.date(), merges=sum(midnight <= end < following for end in ends),
                           partial=began > midnight or as_of < following))
        midnight = following
    keys = span_members if span_members is not None else [None] * len(spans)
    timed = [(start, end, key) for (start, end, _), key in zip(spans, keys, strict=True)
             if start is not None and end is not None]
    markers = []
    changes, paused = await _markers(db, campaign, began, as_of)
    for at, source, fields, values in changes:
        before = [(start, end, key) for start, end, key in timed if end < at]
        after = [(start, end, key) for start, end, key in timed if start >= at]
        markers.append(ChangeMarker(at=at, source=source, fields=fields, changes=values,
                                    before=_side([(end - start).total_seconds() for start, end, _ in before]),
                                    after=_side([(end - start).total_seconds() for start, end, _ in after]),
                                    straddling=sum(start < at <= end for start, end, _ in timed),
                                    unknown=len(spans) - len(timed),
                                    **_marker_measures(fields, before, after, time_went, ci_share, recorded)))
    # Changes before audit recording began are unknown, so the marker list is only complete from its start on
    # (V2 review 473); and an item whose time is unknown leaves the comparison incomplete with its reason.
    recording = await audit.instrumentation_start(db) if marker is _READ else marker
    recording = recording and _naive_utc(recording)
    marker_gap = ("no_forward_coverage_marker" if recording is None
                  else "change_markers_before_audit_recording" if recording > began else None)
    reasons = sorted(set(gaps) | ({"merge_time_not_recorded"} if unknown_merges else set())
                     | {why for start, _, whys in spans if start is None for why in whys}
                     | ({marker_gap} if marker_gap else set()))
    label = "unavailable" if membership == "unavailable" else ("partial" if reasons else "full")
    return FlowSection(merges=len(ends), unknown_merges=unknown_merges, weeks=weeks, days=days, markers=markers,
                       paused=paused, queued=queued, marker_limits=list(MARKER_LIMITS),
                       marker_coverage="partial" if marker_gap else "full", coverage=label, unknown_reasons=reasons)


def _side(seconds: list[float]) -> MarkerSide:
    return MarkerSide(items=len(seconds), median_seconds=median(seconds) if seconds else None,
                      small_sample=0 < len(seconds) < SMALL_SAMPLE)


_EMPTY_SIDES = ("no_item_merged_before", "no_item_dispatched_and_merged_since")


def _marker_measures(fields: list[str], before: list, after: list, time_went: TimeWentSection | None,
                     ci_share: FactoryMetricSample | None, recorded) -> dict:
    """#1570: each marker stage's median wait and the CI share over the marker's item-time sides. A stage is changed
    when both medians are known and moved by at least 20% and 5 minutes; it is shown when changed or when a changed
    field is about it."""
    if time_went is None:
        return {}
    recorders = {c.measure: c for c in recorded}
    members = time_went.member_stages or {}
    sides = [_within_item_time(side, members) for side in (before, after)]
    mapped = {_MARKER_STAGE_FIELDS.get(name) for name in fields}
    stages = []
    for stage in MARKER_STAGES:
        was, now = (_stage_side(stage, side, empty, recorders, time_went.unknown_reasons)
                    for side, empty in zip(sides, _EMPTY_SIDES, strict=True))
        moved = None if was.median_seconds is None or now.median_seconds is None else abs(
            now.median_seconds - was.median_seconds)
        changed = (moved is not None and moved >= MARKER_STAGE_SECONDS
                   and moved >= MARKER_STAGE_CHANGE * was.median_seconds)
        stages.append(MarkerStage(stage=stage, before=was, after=now, changed=changed, mapped=stage in mapped,
                                  shown=changed or stage in mapped))
    share = MarkerShare(before=_share_side(sides[0], _EMPTY_SIDES[0], ci_share),
                        after=_share_side(sides[1], _EMPTY_SIDES[1], ci_share))
    return {"stages": stages, "ci_share": share}


@dataclass
class _MarkerSideItems:
    timed: int  # the side's timed items
    rows: list[tuple[datetime, datetime, dict[str, float]]]  # each kept item's span and its attempts' sums inside it
    reasons: set[str]  # why an item was left out


def _within_item_time(side: list, members: dict) -> _MarkerSideItems:
    """#1570 (V1 review 6143436430): each item's attempts inside its item time, from its first dispatch to its first
    merge, summed. A later dispatch adds nothing to a completed span; an item with an attempt across the span's edge
    is left out with its reason, never clipped by a guess."""
    rows, reasons = [], set()
    for start, end, key in side:
        attempts = members.get(key)
        if attempts is None:
            reasons.add("no_attempt_recorded")
            continue
        inside = [sums for begun, ended, sums in attempts if start <= begun and ended <= end]
        if any(begun < end and not (start <= begun and ended <= end) for begun, ended, _ in attempts):
            reasons.add("attempt_outside_item_time")
            continue
        if not inside:
            reasons.add("no_attempt_recorded")
            continue
        rows.append((start, end, {name: sum(sums[name] for sums in inside) for name in inside[0]}))
    return _MarkerSideItems(timed=len(side), rows=rows, reasons=reasons)


def _stage_side(stage: str, side: _MarkerSideItems, empty: str, recorders: dict,
                section_reasons: list[str]) -> MarkerStageSide:
    """The side's median of each item's summed share of the stage over its attempts: the headline's stage allocation
    (Supervisor 42189). A pause is its own waiting stage, never summed into these: it takes all of an overlapping review
    or required check (waiting comes first) and shares an overlapping decision wait equally, a disclosed limit
    (``MARKER_LIMITS``; strict subtraction is #1885). Unknown is never 0."""
    def unknown(reason: str) -> MarkerStageSide:
        return MarkerStageSide(items=0, median_seconds=None, coverage="unavailable", unknown_reasons=[reason])

    if stage not in _RECORDED_MARKER_STAGES:
        return unknown("stage_not_recorded")
    if not side.timed:
        return unknown(empty)
    group, measure = _RECORDED_MARKER_STAGES[stage]
    entry = recorders.get(measure)
    if entry is None or entry.started_at is None:
        return unknown(f"{measure}: {entry.reason if entry else 'recording_not_installed'}")
    # V1 review 6143436430: an item that merged before the recorder started has no recorded wait: it leaves the
    # sample; one it started inside is kept as a lower bound; a recorded zero stays zero
    recording = _naive_utc(entry.started_at)
    late = f"{measure}: recording_started_late"
    reasons = set(side.reasons) | ({late} if any(end <= recording for _, end, _ in side.rows) else set())
    values = [sums[stage] for _, end, sums in side.rows if end > recording]
    if not values:  # nothing recorded on this side: unknown, so no change can be inferred from it
        return MarkerStageSide(items=0, median_seconds=None, coverage="unavailable",
                               unknown_reasons=sorted(reasons) or ["no_attempt_recorded"])
    if any(start < recording < end for start, end, _ in side.rows):
        reasons.add(late)  # what was recorded is kept, as a lower bound
    reasons |= {why for why in section_reasons if why == f"{group}: unattributed_evidence"}
    if stage == "review" and "review_start_not_recorded" in section_reasons:
        reasons.add("review_start_not_recorded")
    return MarkerStageSide(items=len(values), median_seconds=median(values),
                           coverage="partial" if reasons else "full", unknown_reasons=sorted(reasons))


def _share_side(side: _MarkerSideItems, empty: str, ci_share: FactoryMetricSample | None) -> MarkerShareSide:
    """The side's required-check seconds over its attempt seconds inside the items' item time, known only where the
    headline share is, so the two are on one basis (Supervisor 42131, option A)."""
    if not side.timed:
        return MarkerShareSide(items=0, share=None, coverage="unavailable", unknown_reasons=[empty])
    if ci_share is None or ci_share.value is None or ci_share.coverage != "full":
        return MarkerShareSide(items=0, share=None, coverage="unavailable",
                               unknown_reasons=sorted(ci_share.unknown_reasons) if ci_share else ["ci_not_measured"])
    total = sum(sums["total"] for _, _, sums in side.rows)
    if not total:
        return MarkerShareSide(items=0, share=None, coverage="unavailable",
                               unknown_reasons=sorted(side.reasons) or ["no_attempt_recorded"])
    return MarkerShareSide(items=len(side.rows), share=sum(sums["required_check"] for _, _, sums in side.rows) / total,
                           coverage="partial" if side.reasons else "full", unknown_reasons=sorted(side.reasons))


# #1565 (the Director's decision): pause and resume, not configuration changes. Each field's value when paused.
_PAUSE_FIELDS = {"autonomy_enabled": False, "max_concurrent_dispatched": 0}


def _pause_value(field: str, value) -> bool | None:
    """Whether the recorded value is the paused one; None when it isn't recorded."""
    if value is None:
        return None
    return value == _PAUSE_FIELDS[field] and type(value) is type(_PAUSE_FIELDS[field])


# #1565 audit F2: one operation writes its saves milliseconds apart (a scope save and a settings save). Saves less than
# this after the first save of a change are the same change.
_SAME_CHANGE = timedelta(seconds=1)


def _field_change(name: str, before: dict, after: dict) -> FieldChange:
    recorded = name in before and name in after
    return FieldChange(field=name, before=before.get(name), after=after.get(name), recorded=recorded)


def _same_change(found: list) -> list[tuple[datetime, str, list[str], list[FieldChange]]]:
    """Saves less than a second after a change's first save join it: their fields together, each field from its first
    recorded value to its last."""
    merged: list[tuple[datetime, str, dict[str, FieldChange]]] = []
    for at, source, fields, values in found:
        if merged and at - merged[-1][0] < _SAME_CHANGE:
            joined = merged[-1][2]
            for name in fields:
                now = values[name]
                kept = joined.get(name)
                joined[name] = now if kept is None else FieldChange(
                    field=name, before=kept.before, after=now.after, recorded=kept.recorded and now.recorded)
        else:
            merged.append((at, source, {name: values[name] for name in fields}))
    return [(at, source, sorted(joined), [joined[name] for name in sorted(joined)]) for at, source, joined in merged]


async def _markers(db, campaign: Campaign, began: datetime, as_of: datetime
                   ) -> tuple[list[tuple[datetime, str, list[str], list[FieldChange]]], list[PausedSpan]]:
    """The team lifetime's applied configuration changes in the campaign, with the fields they changed and each one's
    recorded before and after values. A save that changed nothing is not a change; saves less than a second apart are
    one change (#1565). A pause (autonomy off, the dispatch limit to 0) and its resume are not changes (#1565): they
    make the paused spans, from the pause (or the campaign start, when the first recorded event is a resume) to the
    resume, or open at the cutoff. A save that also changed other fields keeps those."""
    found, paused, open_since = [], [], {}
    for row in (await db.execute(
            select(FactoryAuditEvent.occurred_at, FactoryAuditEvent.source, FactoryAuditEvent.context_snapshot,
                   FactoryAuditEvent.before_values, FactoryAuditEvent.after_values)
            .where(FactoryAuditEvent.event_kind == "policy_change", FactoryAuditEvent.action_outcome == "applied",
                   FactoryAuditEvent.source.in_(_MARKER_SOURCES),
                   FactoryAuditEvent.team_context_key == campaign.team_context_key)
            .order_by(FactoryAuditEvent.occurred_at, FactoryAuditEvent.id))).all():
        at = _naive_utc(row.occurred_at)
        if not began <= at <= as_of:
            continue
        named = (row.context_snapshot or {}).get("scope_changed_fields")
        before, after = row.before_values or {}, row.after_values or {}
        fields = sorted(named) if named is not None else sorted(k for k in after if before.get(k) != after.get(k))
        for name in [f for f in fields if f in _PAUSE_FIELDS]:
            was, now = _pause_value(name, before.get(name)), _pause_value(name, after.get(name))
            if was is None or now is None or was == now:
                continue  # a change between two running values (dispatch limit 4 to 3) stays a change
            fields.remove(name)
            if now:
                open_since.setdefault(name, (at, row.source))
            else:
                start, source = open_since.pop(name, (began, row.source))
                paused.append(PausedSpan(field=name, source=source, start=start, end=at))
        if fields:
            found.append((at, row.source, fields, {name: _field_change(name, before, after) for name in fields}))
    paused += [PausedSpan(field=name, source=source, start=start, end=None)
               for name, (start, source) in open_since.items()]
    return _same_change(found), sorted(paused, key=lambda span: (span.start, span.field))


def _campaign_prs(members, facts: _Deliveries, began: datetime, as_of: datetime) -> tuple[dict[str, datetime], set[tuple]]:
    """Place each PR once, at its earliest known merge in the campaign's population."""
    merged: dict[str, datetime] = {}  # each PR once, at its earliest merge in the campaign
    # V1 reviews 480, 483: each PR's earliest known merge time from any tracked issue of the team lifetime places it,
    # before the campaign window is applied
    dated: dict[str, datetime] = {}
    for at, artifact, _ in (merge for merges in facts.merges.values() for merge in merges):
        if artifact:
            dated[artifact.lower()] = min(dated.get(artifact.lower(), at), at)
    unresolved: set[tuple] = set()  # each merge no record ties to a known PR, once, with its reason
    for key in members:
        recorded = facts.merges.get(key, ())
        for at, artifact, item_key in recorded:
            if artifact:  # V1 review 486: at its PR's earliest known merge, as an untimed record is, then the window
                if began <= (placed := dated[artifact.lower()]) <= as_of:
                    merged[artifact.lower()] = placed
            elif not began <= at <= as_of:
                continue  # a merge without its PR has only its own time
            elif (key, at) in facts.fallback:  # V1 review 483: an item's auto-merge is its lifetime's sourced merge
                if not any(name and k == item_key for _, name, k in recorded):
                    unresolved.add((key, at, "artifact_not_recorded"))
            elif not any(name and t == at for t, name, _ in recorded):  # a shared issue is no link; one time is
                unresolved.add((key, at, "artifact_not_recorded"))
        for at, artifact in facts.untimed_prs.get(key, ()):
            if at > as_of:
                continue  # recorded after the cutoff
            if artifact and (placed := dated.get(artifact.lower())) is not None:
                if began <= placed <= as_of:  # the earliest anywhere, so no merge here is earlier
                    merged[artifact.lower()] = placed
            elif at >= began:  # dated nowhere: its record time places it, unknown (V1 review 478: even beside a known
                unresolved.add((artifact.lower(), None, "merge_time_not_recorded") if artifact  # merge), once per PR
                               else (key, at, "merge_time_not_recorded"))
    return merged, unresolved


async def _slot_change_counts(db, campaign: Campaign, as_of: datetime) -> tuple[
        int | None, int | None, int | None, str | None]:
    recording_start = await audit.slot_change_recording_start(db)
    if recording_start is None:
        return None, None, None, "slot_history_not_recorded"
    began = _naive_utc(campaign.started_at)
    if min(began, as_of) < _naive_utc(recording_start):
        return None, None, None, "before_recording"
    recorded = (await db.scalars(select(FactoryAuditEvent.after_values).where(
        FactoryAuditEvent.event_kind == audit.SLOT_CHANGE_KIND,
        FactoryAuditEvent.action_outcome == "applied",
        FactoryAuditEvent.team_context_key == campaign.team_context_key,
        FactoryAuditEvent.occurred_at >= began,
        FactoryAuditEvent.occurred_at <= as_of,
    ))).all()
    counts = Counter(key for values in recorded for key in audit.SLOT_CHANGE_FIELDS if key in (values or {}))
    return counts["slot_model"], counts["provider"], counts["slot_member_id"], None


async def _size(db, campaign: Campaign, members: list[tuple[str, int]], facts: _Deliveries, coverage,
                as_of: datetime, gaps: list[str], membership: str, pull_facts: dict[str, dict]) -> SizeSection:
    """PRs merged, lines and files per merged PR, team size and team-wide Agent Mail by sender role (#1454)."""
    began = _naive_utc(campaign.started_at)
    facts_entry = next(c for c in coverage if c.measure == "pull_request_facts")
    facts_from = facts_entry.started_at and _naive_utc(facts_entry.started_at)
    merged, unresolved = _campaign_prs(members, facts, began, as_of)
    unknown_prs = len(unresolved)
    reasons = set(gaps) | {why for *_, why in unresolved}
    lines, files, detail = _pr_sizes(pull_facts, merged, facts_from)
    # V1 review 478: zero only for a complete, empty population; a lower bound while some members are unread
    prs_coverage = membership if membership != "full" else ("partial" if unknown_prs or set(gaps) else "full")
    if prs_coverage != "full":  # V1 reviews 478, 480: the PRs not counted are missing from the measures too
        lines, files = (measure.model_copy(update={
            "coverage": "partial" if measure.items else "unavailable",
            "unknown_reasons": sorted(set(measure.unknown_reasons) | reasons)}) for measure in (lines, files))
    reasons |= set(lines.unknown_reasons) | set(files.unknown_reasons)
    live = await audit.current_context_key(db, "team", campaign.preset_id) == campaign.team_context_key
    if live:
        team_size = await db.scalar(select(func.count()).select_from(AgentTeamSlot)
                                    .where(AgentTeamSlot.preset_id == campaign.preset_id))
        by_role = await _mail_by_role(db, campaign.preset_id, campaign.id, began, as_of)
    else:  # a replacement team may reuse the preset id: its slots and members are not this campaign's
        team_size, by_role = None, None
        reasons.add("team_retired")
    model_changes, harness_changes, member_changes, changes_reason = await _slot_change_counts(
        db, campaign, as_of)
    label = "unavailable" if membership == "unavailable" else ("partial" if reasons else "full")
    return SizeSection(prs_merged=None if membership == "unavailable" else len(merged), prs_coverage=prs_coverage,
                       unknown_prs=unknown_prs, lines=lines, files=files, team_size=team_size,
                       model_changes=model_changes, harness_changes=harness_changes, member_changes=member_changes,
                       changes_reason=changes_reason, pull_line_sizes=detail or None,
                       line_size_calculation_version="pull-file-exclusions-v1" if detail else None,
                       mail_messages=sum(row.messages for row in by_role) if by_role is not None else None,
                       mail_by_role=by_role or [], coverage=label, unknown_reasons=sorted(reasons))


async def _pull_fact_rows(db, team_context_key: str) -> list:
    """The team lifetime's PR facts rows, in id order: a build reads them once for all its readers (#1685)."""
    return (await db.execute(select(
        FactoryAuditEvent.id, FactoryAuditEvent.event_kind, FactoryAuditEvent.context_snapshot,
        FactoryAuditEvent.after_values, FactoryAuditEvent.fact_time, FactoryAuditEvent.occurred_at,
        FactoryAuditEvent.scope_context_key, FactoryAuditEvent.action_outcome).where(
            FactoryAuditEvent.event_kind == audit.PULL_FACTS_KIND,
            FactoryAuditEvent.team_context_key == team_context_key).order_by(FactoryAuditEvent.id))).all()


async def _recorded_pull_facts(db, team_context_key: str, *, rows: list | None = None) -> dict[str, dict]:
    recorded: dict[str, dict] = {}
    for row in rows if rows is not None else await _pull_fact_rows(db, team_context_key):
        recorded.setdefault(str((row.context_snapshot or {}).get("artifact") or "").lower(), row.after_values or {})
    return recorded


def _pull_merged_at(rows: list) -> dict[str, datetime]:
    """#1565: GitHub's merge time of each PR, from the facts the watcher records after the merge."""
    merged_at: dict[str, datetime] = {}
    for row in rows:
        if row.fact_time is not None and (name := str((row.context_snapshot or {}).get("artifact") or "").lower()):
            merged_at[name] = min(merged_at.get(name, _naive_utc(row.fact_time)), _naive_utc(row.fact_time))
    return merged_at


def _pull_line_size(facts: dict | None, at: datetime, facts_from: datetime | None) -> tuple[PullLineSize | None, str | None]:
    # Historical recomputation can observe a validated merged PR whose counts predate the original recorder.
    size = PullLineSize.from_audit(facts) if facts is not None else None
    if size is not None:
        return size, "pull_request_facts_incomplete" if size.counted_lines is None else None
    if facts_from is None:
        return None, "pull_facts_recording_not_installed"
    if at < facts_from:
        return None, "merged_before_pull_facts_recording"
    if facts is None:
        return None, "pull_request_facts_missing"
    size = unfiltered_size(facts.get("additions"), facts.get("deletions"), "filtering_not_recorded")
    return size, "pull_request_facts_incomplete" if size.counted_lines is None else None


def _pr_sizes(recorded: dict[str, dict], merged: dict[str, datetime],
              facts_from: datetime | None) -> tuple[SizeMeasure, SizeMeasure, list[PullLineDetail]]:
    """Report each PR's counted lines and original file count with the item-time evidence rules."""
    values: dict[str, list[int]] = {"lines": [], "files": []}
    missing: dict[str, list[str]] = {"lines": [], "files": []}
    detail: list[PullLineDetail] = []
    for artifact, at in sorted(merged.items()):
        facts = recorded.get(artifact)
        size, why = _pull_line_size(facts, at, facts_from)
        if size is not None:
            detail.append(PullLineDetail(artifact=artifact, **size.model_dump()))
        measured = (("lines", size.counted_lines if size else None),
                    ("files", facts.get("changed_files") if size is not None and facts is not None else None))
        for name, value in measured:
            if value is None:
                missing[name].append(why or "pull_request_facts_incomplete")
            else:
                values[name].append(value)
    lines, files = (SizeMeasure(
        items=len(values[name]), median=median(values[name]) if values[name] else None,
        largest=max(values[name]) if values[name] else None, unknown=len(missing[name]),
        coverage="full" if not missing[name] else ("partial" if values[name] else "unavailable"),
        unknown_reasons=sorted(set(missing[name]))) for name in ("lines", "files"))
    return lines, files, detail


_HISTORICAL_SIZE_LIMIT = 256
_HISTORICAL_SIZE_SECONDS = 45


async def _historical_pull_sizes(db, campaign, client, members, facts, as_of, recorded) -> dict[str, dict]:
    """Read immutable merged PRs for an explicit frozen recompute; never enrich a live page read."""
    merged, _ = _campaign_prs(members, facts, _naive_utc(campaign.started_at), as_of)
    if not merged:
        return {}
    rows = (await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.size_exclusion_globs)
                            .join(FactoryContextKey, _lifetime(campaign.team_context_key)))).all()
    scope_globs = {f"{owner}/{repo}".lower(): globs or [] for owner, repo, globs in rows}
    observations: dict[str, dict] = {}
    attribute_cache: dict[tuple[str, str, str], bytes] = {}
    concurrency = asyncio.Semaphore(4)

    async def read(artifact: str, merged_at: datetime):
        identity = _pull_identity(artifact)
        if identity is None or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", identity[0]):
            return
        repository, number = identity
        owner, repo = repository.split("/")
        async with concurrency:
            try:
                pull = await client.get_pull(owner, repo, number)
                base = pull.get("base")
                base_repo = base.get("repo") if isinstance(base, dict) else None
                full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
                if (pull.get("number") != number or pull.get("merged") is not True or pull.get("state") != "closed"
                        or not isinstance(full_name, str) or full_name.lower() != repository
                        or audit._parse_time(pull.get("merged_at")) != merged_at):
                    return
                line_size = await observe_pull_size(client, owner, repo, pull, scope_globs.get(repository, []),
                                                    attribute_cache=attribute_cache)
            except (GithubClientResponseError, httpx.HTTPError):
                return
        old = recorded.get(artifact, {})
        if not line_size.filtered and old.get("size_filtered") is True:
            return  # A failed fresh read does not discard an earlier exact-head observation.
        observations[artifact] = {**old, **line_size.audit_values(),
                                  "changed_files": audit._count(pull.get("changed_files"))}

    try:
        async with asyncio.timeout(_HISTORICAL_SIZE_SECONDS):
            await asyncio.gather(*(read(artifact, at) for artifact, at in sorted(merged.items())[:_HISTORICAL_SIZE_LIMIT]))
    except TimeoutError:
        pass  # Completed observations still count. Other PRs use the recorded evidence or remain unknown.
    return observations


def _not_an_ask(campaign_id: int):
    """Neither one of the campaign's own asks (#1260) nor a message in an ask's thread: asking about a campaign must
    not change the Mail it measures (Supervisor decision, #1454)."""
    asks = select(MailMessage.id).where(MailMessage.indexed_payload_key("kind").as_string() == "campaign_ask",
                                        MailMessage.indexed_payload_key("campaign_id").as_integer() == campaign_id)
    return and_(MailMessage.id.not_in(asks), or_(MailMessage.thread_root_id.is_(None),
                                                 MailMessage.thread_root_id.not_in(asks)))


def _team_mail(team, campaign_id: int, as_of: datetime | None = None):
    """A message is the team's when a team member sent it or it reached one: a receipt, which every delivered message
    has (direct, thread and broadcast alike), so a broadcast counts once and only where its audience held the team.
    With ``as_of``, only a receipt by the cutoff is delivery (V1 review 478). The campaign's own asks never count."""
    delivered = [MailReceipt.message_id == MailMessage.id, MailReceipt.member_id.in_(team)]
    if as_of is not None:
        delivered.append(MailReceipt.created_at <= as_of)
    return and_(or_(MailMessage.sender_member_id.in_(team), MailMessage.recipient_member_id.in_(team),
                    select(MailReceipt.id).where(*delivered).exists()), _not_an_ask(campaign_id))


async def _mail_by_role(db, preset_id: int, campaign_id: int, began: datetime,
                        as_of: datetime) -> list[MailRoleCount]:
    """Messages in the campaign sent by or delivered to the team's members, by the sender's role (a sender with no
    member or actor row by its sender type, such as system or director). Mail is team-wide."""
    team = select(MailTeamMember.id).where(MailTeamMember.team_preset_id == preset_id)
    sender = aliased(MailTeamMember)
    counts: dict[str, int] = {}
    for kind, role, actor_kind in (await db.execute(
            select(MailMessage.sender_type, sender.role, MailExternalActor.kind)
            .outerjoin(sender, sender.id == MailMessage.sender_member_id)
            .outerjoin(MailExternalActor, MailExternalActor.id == MailMessage.sender_actor_id)
            .where(MailMessage.created_at >= began, MailMessage.created_at <= as_of, _team_mail(team, campaign_id, as_of)))).all():
        name = (actor_kind or "unknown") if kind == "external_actor" else (role or "unknown") if kind == "member" else (
            kind or "unknown")
        counts[name] = counts.get(name, 0) + 1
    return [MailRoleCount(role=name, messages=n) for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


async def _size_rows(db, campaign: Campaign) -> tuple:
    """#1454: what the size section reads that changes without an audit event: the number and newest id of the team's
    messages (a member joining or leaving, or a new receipt, changes the number), each of those messages' senders with
    the role or actor kind it is counted by, inside the team or not (V1 review 478), each received message's earliest
    receipt by a current member (V1 review 480), and the team's slots; never the campaign's own asks."""
    team = select(MailTeamMember.id).where(MailTeamMember.team_preset_id == campaign.preset_id)
    mail = tuple((await db.execute(select(func.count(MailMessage.id), func.max(MailMessage.id))
                                   .where(_team_mail(team, campaign.id)))).one())
    # V1 review 480: each received message's earliest receipt by a current member decides it at any cutoff
    receipts = tuple((await db.execute(
        select(MailReceipt.message_id, func.min(MailReceipt.created_at))
        .join(MailMessage, MailMessage.id == MailReceipt.message_id)
        .where(MailReceipt.member_id.in_(team), _not_an_ask(campaign.id))
        .group_by(MailReceipt.message_id).order_by(MailReceipt.message_id))).all())
    sender = aliased(MailTeamMember)
    senders = tuple((await db.execute(
        select(MailMessage.sender_member_id, sender.role, MailMessage.sender_actor_id, MailExternalActor.kind).distinct()
        .outerjoin(sender, sender.id == MailMessage.sender_member_id)
        .outerjoin(MailExternalActor, MailExternalActor.id == MailMessage.sender_actor_id)
        .where(_team_mail(team, campaign.id))
        .order_by(MailMessage.sender_member_id, MailMessage.sender_actor_id))).all())
    slots = tuple((await db.scalars(select(AgentTeamSlot.id).where(AgentTeamSlot.preset_id == campaign.preset_id)
                                    .order_by(AgentTeamSlot.id))).all())
    return mail, receipts, senders, slots


async def _first_dispatch(db, live: dict, lifetime: str | None, marker: datetime | None, began: datetime,
                          end: datetime) -> tuple[datetime | None, list[str]]:
    """The first dispatch in the campaign of the lifetime that merged, only where the coverage marker spans the whole
    search window, from the later of campaign start and item creation to the merge; else unknown and why."""
    if marker is None:
        return None, ["no_forward_coverage_marker"]
    item = live.get(lifetime) if lifetime is not None else None
    if item is None:  # a lifetime without its live row: its creation, and so the window, is unknown
        return None, ["item_lifetime_unknown"]
    window = max(began, _naive_utc(item.created_at))
    if marker > window:
        return None, ["dispatch_before_instrumentation"]
    first = await db.scalar(select(func.min(FactoryAuditEvent.occurred_at)).where(
        FactoryAuditEvent.event_kind == "work_lifecycle", FactoryAuditEvent.item_context_key == lifetime,
        FactoryAuditEvent.after_values["dispatch_status"].as_string() == "dispatched",
        FactoryAuditEvent.occurred_at >= window, FactoryAuditEvent.occurred_at <= end))
    return (_naive_utc(first), []) if first is not None else (None, ["dispatch_not_recorded"])


@dataclass(frozen=True)
class _MergeEvidence:
    observed_at: datetime
    fact_time: datetime | None
    artifact: str | None
    item_context_key: str | None
    fallback: bool = False


@dataclass
class _Deliveries:
    delivered: dict[tuple[str, int], list[datetime]] = field(default_factory=dict)
    # #1246: each sourced merge with its PR artifact and the item lifetime that recorded it
    merges: dict[tuple[str, int], list[tuple[datetime, str | None, str | None]]] = field(default_factory=dict)
    # #1454: each untimed merge (one GitHub gave no time): its record time and PR artifact
    untimed_prs: dict[tuple[str, int], list[tuple[datetime, str | None]]] = field(default_factory=dict)
    fallback: set[tuple[tuple[str, int], datetime]] = field(default_factory=set)  # #1454: merges from auto_merged_at
    undelivered: dict[tuple[str, int], list[datetime]] = field(default_factory=dict)
    unidentified: bool = False  # a recorded delivery whose issue can't be derived
    merge_evidence: dict[tuple[str, int], list[_MergeEvidence]] = field(default_factory=dict)


def _identity(repo: str, number: int) -> tuple[str, int]:
    return repo.lower(), number  # GitHub's owner and repository names are case-insensitive


async def _deliveries(db, campaign: Campaign, only: str | None = None, *,
                      merged_at: dict[str, datetime] | None = None) -> _Deliveries:
    """Each issue's recorded delivery outcomes in the campaign team lifetime (#1395).

    A fact is read by the team, repository and issue it recorded (T05), so deleting the work item loses nothing; a row
    recorded before that snapshot falls back to its live item for the issue. A fact's recorded team key decides its
    lifetime, so another team's fact never counts here, whatever its item is now (V1 review 6086115646). Only a row
    without that key is placed by its surviving references: its live item, its live scope, or its team (the foreign
    keys are ``SET NULL``, so a value names the live resource). A legacy item's ``auto_merged_at`` is a merge. The time
    is the fact's own; when GitHub gave none, its PR's recorded ``merged_at`` or its item lifetime's ``auto_merged_at``
    (which is then the same merge, not a second one), else its record time, untimed (#1565). A build passes its PRs'
    ``merged_at`` (#1685); a direct call reads them.
    """
    key = campaign.team_context_key
    rows = await progress.delivery_rows(db, key, outcomes=("delivered", "closed_without_delivery"))
    facts = _Deliveries()
    scope_repos = await _scope_repositories(db) if only is not None else {}
    sourced: set[tuple[str, str | None]] = set()  # each sourced merge's (PR artifact, item lifetime)
    pending: list[tuple[tuple[str, int], datetime, str | None, str | None]] = []  # untimed sourced merges
    for row in rows:
        recorded = row.context_snapshot or {}
        if only is not None:  # a repository view: another repository's delivery is not this repository's evidence (#1254)
            hint = (f"{recorded['repo_owner']}/{recorded['repo_name']}" if recorded.get("repo_owner") and recorded.get("repo_name")
                    else f"{row.repo_owner}/{row.repo_name}" if row.repo_owner and row.repo_name
                    else scope_repos.get(row.scope_context_key))
            if hint is not None and hint.lower() != only:
                continue
        member = progress.delivery_issue(row)
        delivered = row.delivery_outcome == "delivered"
        if member is None:
            facts.unidentified = facts.unidentified or delivered
            continue
        outcomes = facts.delivered if delivered else facts.undelivered
        observed_at = _naive_utc(row.occurred_at)
        fact_time = _naive_utc(row.fact_time) if row.fact_time is not None else None
        at = fact_time or observed_at
        outcomes.setdefault(member, []).append(at)
        if delivered and row.fact_source == "github_pull_request_merged":
            artifact = recorded.get("artifact") or None
            evidence = _MergeEvidence(observed_at, fact_time, artifact, row.item_context_key)
            facts.merge_evidence.setdefault(member, []).append(evidence)
            if artifact:
                sourced.add((artifact.lower(), row.item_context_key))
            if fact_time is not None:
                facts.merges.setdefault(member, []).append((at, artifact, row.item_context_key))
            else:
                pending.append((member, at, artifact, row.item_context_key))
    if merged_at is None:  # #1565: GitHub's merge time of each PR, from the facts the watcher records after the merge
        merged_at = _pull_merged_at(await _pull_fact_rows(db, key))
    legacy = (await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
               GithubWorkItem.auto_merged_at, GithubWorkItem.id, GithubWorkItem.pr_number)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .join(FactoryContextKey, _lifetime(key))
        .where(GithubWorkItem.auto_merged_at.is_not(None)))).all()
    fallback_times: dict[tuple[str, str | None], datetime] = {}
    for row in legacy:
        member = _identity(f"{row.repo_owner}/{row.repo_name}", row.issue_number)
        at = _naive_utc(row.auto_merged_at)
        item_key = await audit.current_context_key(db, "item", row.id)
        artifact = f"{member[0]}/pull/{row.pr_number}" if row.pr_number is not None else None
        facts.delivered.setdefault(member, []).append(at)
        facts.merge_evidence.setdefault(member, []).append(_MergeEvidence(at, at, artifact, item_key, fallback=True))
        if artifact is not None and (artifact, item_key) in sourced:
            # #1565: the automatic merge records both its sourced fact and ``auto_merged_at``: one merge, counted once
            fallback_times[artifact, item_key] = min(fallback_times.get((artifact, item_key), at), at)
            continue
        facts.merges.setdefault(member, []).append((at, None, item_key))
        facts.fallback.add((member, at))
    # #1565: an untimed sourced merge (the automatic merge's) is dated by its PR's facts (GitHub's ``merged_at``), else
    # by the same item lifetime's ``auto_merged_at``, as hand merges are (``_friction_prs``); otherwise it stays untimed.
    for member, at, artifact, item_key in pending:
        name = artifact.lower() if artifact else None
        dated = name and (merged_at.get(name) or fallback_times.get((name, item_key)))
        if dated:
            facts.merges.setdefault(member, []).append((dated, artifact, item_key))
        else:
            facts.untimed_prs.setdefault(member, []).append((at, artifact))
    return facts


async def _rate_limited(db, coverage, started: datetime, as_of: datetime) -> FactoryMetricSample:
    entry = next(c for c in coverage if c.measure == "rate_limit_windows")
    recorded_from = entry.started_at and _naive_utc(entry.started_at)
    label, _available, missing = _coverage(recorded_from, started, as_of)
    late = entry.reason == BEFORE_RECORDING and label == "partial"  # recording began inside the campaign
    if (not entry.covered or label != "full") and not late:
        return _sample("rate_limited_seconds", "second", None, 0, source="github_rate_limit_windows",
                       reasons=[entry.reason or "before_recording", *missing], coverage=label)
    if as_of <= started:
        return _sample("rate_limited_seconds", "second", 0.0, 0, source="github_rate_limit_windows")
    # #1565 (the Director's decision): a late recording measures the time since it began, a lower bound with its start
    since = recorded_from if late else started
    measured = await campaign_rate_limit_time(db, since.replace(tzinfo=UTC), as_of.replace(tzinfo=UTC))
    if late:
        return _sample("rate_limited_seconds", "second", measured.seconds, measured.sample_count,
                       source="github_rate_limit_windows",
                       reasons=[BEFORE_RECORDING] if measured.seconds is not None
                       else [BEFORE_RECORDING, "rate_limit_history_incomplete"],
                       coverage="partial" if measured.seconds is not None else "unavailable")
    if measured.seconds is None:
        return _sample("rate_limited_seconds", "second", None, measured.sample_count,
                       source="github_rate_limit_windows", reasons=["rate_limit_history_incomplete"],
                       coverage="partial")
    return _sample("rate_limited_seconds", "second", measured.seconds, measured.sample_count,
                   source="github_rate_limit_windows")


# CI and friction (#1247)
# #1565 (the Director's decision, audit C-1 option 3): the reason a recorder gives for the time before it was installed
BEFORE_RECORDING = "before_recording"


def _retro_population_sample(name: str, unit: str, value: float, count: int, source: str, gaps: list[str],
                             *, missing: int = 0) -> FactoryMetricSample:
    # A positive observed population may be a lower bound. Zero requires complete coverage, or a population whose only
    # gap is the time before its recording began: then the measured zero is shown as a partial lower bound (#1565).
    known = value > 0 or not gaps or all(gap == BEFORE_RECORDING for gap in gaps)
    return _sample(name, unit, value if known else None, count, source=source, reasons=gaps,
                   coverage=("partial" if gaps else "full") if known else "unavailable", unknown=missing or None)


def _retro_stat(name: str, unit: str, values: list[float], source: str, gaps: list[str],
                *, reduce: Callable[[list[float]], float] = median, missing: int = 0) -> FactoryMetricSample:
    return _sample(name, unit, reduce(values) if values else None, len(values), source=source,
                   reasons=gaps or ([] if values else ["no_observations"]),
                   coverage=("partial" if gaps else "full") if values else "unavailable", unknown=missing or None)


def _recording_gaps(coverage: tuple[upgrade.MeasureCoverage, ...], measure: str) -> list[str]:
    return [c.reason for c in coverage if c.measure == measure and c.reason]


def _pull_identity(artifact: str | None) -> tuple[str, int] | None:
    repo, _, number = (artifact or "").lower().rpartition("/pull/")
    return (repo, int(number)) if repo and number.isascii() and number.isdigit() else None


async def _scope_repositories(db) -> dict[str, str]:
    """Each watched scope's repository (lower case), by its audit context key (#1254), in one read (#1946).

    Only a current key names its scope's repository. A retired key's numeric id may be reused by another repository,
    so its repository is not established and its evidence stays unknown (review 534)."""
    return {row.context_key: f"{row.repo_owner}/{row.repo_name}".lower() for row in (await db.execute(
        select(FactoryContextKey.context_key, TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
        .join(TeamGithubScope, TeamGithubScope.id == FactoryContextKey.numeric_id)
        .where(FactoryContextKey.key_kind == "scope", FactoryContextKey.retired_at.is_(None)))).all()}


@dataclass
class _RequiredCheckObservations:
    runs_by_member: dict[tuple[str, int], Counter[RequiredRunKey]] = field(default_factory=lambda: defaultdict(Counter))
    shared_pr_runs: list[tuple[RequiredRunKey, set[tuple[str, int]]]] = field(default_factory=list)
    after_cutoff: bool = False

    def record(self, candidates: set[tuple[str, int]], key: RequiredRunKey) -> None:
        if len(candidates) == 1:
            self.runs_by_member[next(iter(candidates))][key] += 1
        else:
            self.shared_pr_runs.append((key, candidates))


async def _campaign_checks(db, campaign: Campaign, members, facts: _Deliveries,
                           began: datetime, as_of: datetime, only: str | None = None
                           ) -> tuple[list[Row], list[StatusRun], int, int, _RequiredCheckObservations]:
    """Use the tracked PR, earlier watched PRs and durable deliveries. A run has one recorded scope and PR."""
    items = (await db.execute(
        select(TeamGithubScope.id.label("scope_id"), TeamGithubScope.repo_owner, TeamGithubScope.repo_name,
               TeamGithubScope.created_at,
               GithubWorkItem.issue_number, GithubWorkItem.pr_number, GithubRequiredCheckWatch.pr_number.label("watched"))
        .join(FactoryContextKey, _lifetime(campaign.team_context_key))
        .outerjoin(GithubWorkItem, (GithubWorkItem.scope_id == TeamGithubScope.id) & (GithubWorkItem.created_at <= as_of))
        .outerjoin(GithubRequiredCheckWatch, (GithubRequiredCheckWatch.work_item_id == GithubWorkItem.id)
                   & (GithubRequiredCheckWatch.observed_at <= as_of)))).all()
    scopes: dict[int, tuple[str, datetime]] = {}
    pulls: dict[tuple[int, int], set[tuple[str, int]]] = defaultdict(set)
    for row in items:
        repo = f"{row.repo_owner}/{row.repo_name}".lower()
        scopes[row.scope_id] = (repo, row.created_at)
        for pr in {row.pr_number, row.watched} - {None}:
            pulls[row.scope_id, pr].add((repo, row.issue_number))
    # The artifact supplies the PR number even if its tracked row or watch was removed.
    scopes_by_repo: dict[str, list[int]] = defaultdict(list)
    for scope_id, (repo, _) in scopes.items():
        scopes_by_repo[repo].append(scope_id)
    for member in members:
        for at, artifact, _ in facts.merges.get(member, ()):
            pull = _pull_identity(artifact)
            if pull and at <= as_of and pull[0] == member[0]:
                scope_ids = scopes_by_repo.get(pull[0], ())
                if len(scope_ids) == 1:
                    pulls[scope_ids[0], pull[1]].add(member)
    boundary = func.coalesce(GithubCheckRunHistory.completed_at, GithubCheckRunHistory.observed_at)
    first_time = func.coalesce(GithubCheckRunHistory.job_created_at, GithubCheckRunHistory.started_at,
                               GithubCheckRunHistory.observed_at)
    # Column reads see committed replacements without refreshing objects the caller may hold.
    rows = (await db.execute(select(*GithubCheckRunHistory.__table__.c)
                             .where(GithubCheckRunHistory.scope_id.in_(scopes), boundary >= began,
                                    first_time <= as_of)
                             .order_by(GithubCheckRunHistory.repository, GithubCheckRunHistory.check_run_id))).all()
    runs, unknown = [], 0
    required_checks = _RequiredCheckObservations()
    for run in rows:
        if run.conclusion == "skipped":
            continue  # #1565 audit C1: a job that never ran, e.g. a skipped matrix job under its unexpanded name
        repo, scope_started = scopes[run.scope_id]
        if repo != run.repository.lower() or run.observed_at < scope_started:
            continue  # history retains numeric scope ids after deletion
        if only is not None and repo != only:
            continue  # a repository view: another repository's run is not this repository's evidence (#1254)
        candidates = pulls.get((run.scope_id, run.pr_number), set()) if run.pr_number is not None else set()
        matching = not candidates.isdisjoint(members)
        if run.observed_at > as_of or (run.completed_at is not None and run.completed_at > as_of):
            required_checks.after_cutoff |= matching and run.required
        elif matching and candidates.issubset(members) and run.check_name and (run.app_id is not None or run.app_slug):
            runs.append(run)
            if run.required:
                required_checks.record(candidates, (repo, run.check_run_id))
        elif matching or run.pr_number is None:
            unknown += 1
    statuses = GithubCommitStatusHistory
    status_rows = (await db.execute(select(*statuses.__table__.c).where(
        statuses.scope_id.in_(scopes), statuses.pr_number.in_({pr for _, pr in pulls}), statuses.observed_at <= as_of,
    ))).all()
    scoped_rows = []
    for row in status_rows:
        repo, scope_started = scopes[row.scope_id]
        if row.repository.lower() == repo and row.observed_at >= scope_started and (only is None or repo == only):
            scoped_rows.append(row)
    status_attempts, unknown_statuses = [], 0
    for status in status_runs(scoped_rows, as_of):
        if (status.completed_at or status.observed_at) < began:
            continue
        candidates = pulls.get((status.scope_id, status.pr_number), set())
        if candidates and candidates.issubset(members):
            status_attempts.append(status)
            if status.required is True:
                required_checks.record(candidates, status.key)
        elif not candidates.isdisjoint(members):
            unknown_statuses += 1
    return runs, status_attempts, unknown, unknown_statuses, required_checks


def _elapsed(start: datetime | None, end: datetime | None) -> float | None:
    return (_naive_utc(end) - _naive_utc(start)).total_seconds() if start is not None and end is not None else None


def _is_actions(run: Row) -> bool:
    return run.app_id == ACTIONS_APP_ID and run.app_slug == "github-actions"


def _check_queue(run: Row) -> float | None:
    return _elapsed(run.job_created_at, run.started_at) if _is_actions(run) else None


def _check_row(identity: CheckIdentity, runs: list[Row] | list[StatusRun], gaps: list[str],
               *, source: str = "github_check_run_history",
               required_starts: dict[tuple, datetime] | None = None) -> CheckMeasureRow:
    runtimes = [v for run in runs if (v := _elapsed(run.started_at, run.completed_at)) is not None and v >= 0]
    durations = runtimes
    if required_starts is not None:
        durations = [v for run in runs
                     if (v := _elapsed(retro_attempt_collector.required_check_start(run, required_starts),
                                       run.completed_at)) is not None and v >= 0]
    from_status = source == STATUS_SOURCE
    queues = [] if from_status else [v for run in runs if (v := _check_queue(run)) is not None and v >= 0]
    missing_runtime = len(runs) - len(runtimes)
    runtime_gaps = gaps + (["runtime_not_recorded"] if missing_runtime else [])
    missing_duration = len(runs) - len(durations)
    duration_gaps = gaps + (["runtime_not_recorded"] if missing_duration else [])
    is_completion = required_starts is not None or (from_status and runs[0].required)
    known_app = identity.app_id is not None or identity.app_slug is not None
    if from_status or (known_app and not any(_is_actions(run) for run in runs)):
        queue_gaps = gaps + ["ci_does_not_report_queue_time"]
    else:
        queue_gaps = gaps + (["queue_time_not_recorded"] if len(queues) < len(runs) else [])
    paths = set() if from_status else {run.workflow_path for run in runs}
    return CheckMeasureRow(
        **identity.model_dump(), workflow_path=next(iter(paths)) if len(paths) == 1 else None,
        median_seconds=_retro_stat("median_completion_seconds" if is_completion else "median_seconds", "second",
                                   durations, source, duration_gaps, missing=missing_duration),
        p85_seconds=_retro_stat("p85_completion_seconds" if is_completion else "p85_seconds", "second",
                                durations, source, duration_gaps, reduce=_p85, missing=missing_duration),
        runner_seconds=_retro_stat("runner_seconds", "second", runtimes, source, runtime_gaps, reduce=sum,
                                   missing=missing_runtime),
        queue_seconds=_retro_stat("median_queue_seconds", "second", queues, source, queue_gaps,
                                  missing=len(runs) - len(queues)))


def _check_outcomes(identity: CheckIdentity, runs: list[Row] | list[StatusRun], gaps: list[str],
                    *, source: str = "github_check_run_history") -> CheckOutcomeRow:
    """One sequence per PR head, across observed policy changes and confined to one check app."""
    heads: dict[tuple[int | None, str], list[Row | StatusRun]] = defaultdict(list)
    for run in runs:
        heads[run.pr_number, run.head_sha].append(run)
    reruns = sum(len(values) - 1 for values in heads.values())
    flaky = incomplete = 0
    for values in heads.values():
        failures = [r.completed_at for r in values if r.conclusion in ("failure", "timed_out") and r.completed_at]
        successes = [r.completed_at for r in values if r.conclusion == "success" and r.completed_at]
        if failures and successes and min(failures) < max(successes):
            flaky += 1
        elif (any(not r.conclusion or r.completed_at is None for r in values)
              or (failures and successes and min(failures) == max(successes))):
            incomplete += 1
    reasons = gaps + (["conclusion_or_order_not_recorded"] if incomplete else [])
    return CheckOutcomeRow(
        **identity.model_dump(),
        reruns=_retro_population_sample("reruns", "check_run", reruns, len(runs), source, gaps),
        flaky_heads=_retro_population_sample("flaky_heads", "pull_request_head", flaky, len(heads) - incomplete,
                                             source, reasons, missing=incomplete))


def _queue_under_load(runs: list[Row], gaps: list[str]) -> QueueLoadSection:
    """Compare Actions queues with one versus at least three recorded overlapping PRs in the same repository."""
    from app.services.retro_stage_engine import exact_seconds

    events: dict[str, list[tuple[datetime, bool, int, float, Fraction]]] = defaultdict(list)
    missing = 0
    for run in runs:
        if not _is_actions(run):
            continue
        queue = _check_queue(run)
        queued, started, completed = run.job_created_at, run.started_at, run.completed_at
        if (queue is None or queue < 0 or queued is None or started is None or completed is None
                or started > completed or queued >= completed or run.pr_number is None):
            missing += 1
            continue
        exact = exact_seconds(_naive_utc(started) - _naive_utc(queued))  # #1495
        events[run.repository.lower()].extend(((queued, True, run.pr_number, queue, exact),
                                              (completed, False, run.pr_number, queue, exact)))
    quiet, loaded = [], []
    for repo_events in events.values():
        active: Counter[int] = Counter()
        # Remove completed jobs and add all new arrivals before sampling load at this timestamp.
        for _, at_time in groupby(sorted(repo_events), key=lambda event: event[0]):
            arrivals = []
            for _, arriving, pr, seconds, exact in at_time:
                if arriving:
                    active[pr] += 1
                    arrivals.append((seconds, exact))
                else:
                    active[pr] -= 1
                    if not active[pr]:
                        del active[pr]
            if len(active) == 1:
                quiet.extend(arrivals)
            elif len(active) >= 3:
                loaded.extend(arrivals)
    load_gaps = gaps + (["queue_or_runtime_not_recorded"] if missing else [])
    source = "inferred_from_github_actions_pr_overlap"
    section = QueueLoadSection(
        quiet_queue_seconds=_retro_stat("quiet_queue_seconds", "second", [seconds for seconds, _ in quiet], source,
                                        load_gaps, missing=missing),
        loaded_queue_seconds=_retro_stat("loaded_queue_seconds", "second", [seconds for seconds, _ in loaded], source,
                                         load_gaps, missing=missing))
    section._quiet_exact = median(exact for _, exact in quiet) if quiet else None  # Fractions: an exact median
    section._loaded_exact = median(exact for _, exact in loaded) if loaded else None
    return section


_CHECK_RECONCILIATION_GAP = "required_checks_not_reconciled_with_attempt_intervals"
_CHECK_RUNTIME_GAP = "required_check_runtime_not_recorded"


async def _ci_measures(db, campaign, members, facts, coverage, as_of, gaps, time_went: TimeWentSection,
                       placement: _RequiredCheckPlacement, only: str | None = None) -> CiSection:
    runs, statuses, unknown, unknown_statuses, required_observations = await _campaign_checks(
        db, campaign, members, facts, _naive_utc(campaign.started_at), as_of, only)
    check_gaps = gaps + _recording_gaps(coverage, "check_runs") + (["check_attribution_missing"] if unknown else [])
    ids_by_slug: dict[tuple[str, str], set[int]] = defaultdict(set)
    for run in runs:
        if run.app_slug and run.app_id is not None:
            ids_by_slug[run.repository.lower(), run.app_slug].add(run.app_id)
    groups: dict[tuple[str, str, int | None, str | None], list[Row]] = defaultdict(list)
    ambiguous_apps = 0
    for run in runs:
        repo, app_id = run.repository.lower(), run.app_id
        if app_id is None:
            candidates = ids_by_slug.get((repo, run.app_slug), set())
            if len(candidates) > 1:
                ambiguous_apps += 1
                continue
            app_id = next(iter(candidates), None)
        groups[repo, run.check_name, app_id, run.app_slug if app_id is None else None].append(run)
    if ambiguous_apps:
        check_gaps.append("check_app_identity_ambiguous")
    required: list[CheckMeasureRow] = []
    optional: list[CheckMeasureRow] = []
    outcomes = []
    workflow_starts = retro_attempt_collector.workflow_run_starts(runs)
    for (repo, name, app_id, _), checks in sorted(groups.items(), key=lambda pair: str(pair[0])):
        slug = next((run.app_slug for run in checks if run.app_slug), None)
        identity = CheckIdentity(repository=repo, check_name=name, app_id=app_id, app_slug=slug)
        for is_required, output in ((True, required), (False, optional)):
            cohort = [run for run in checks if run.required == is_required]
            if cohort:
                output.append(_check_row(identity, cohort, check_gaps,
                                         required_starts=workflow_starts if is_required else None))
        outcomes.append(_check_outcomes(identity, checks, check_gaps))
    status_groups: dict[tuple[str, str], list[StatusRun]] = defaultdict(list)
    for status in statuses:
        status_groups[status.repository, status.check_name].append(status)
    status_gaps = gaps + (["check_attribution_missing"] if unknown_statuses else [])
    for (repo, name), checks in sorted(status_groups.items()):
        identity = CheckIdentity(repository=repo, check_name=name, app_id=None, app_slug=None)
        group_gaps = status_gaps
        if any(run.required is None for run in checks):
            group_gaps = [*status_gaps, "commit_status_requirement_unknown"]
        for is_required, output in ((True, required), (False, optional)):
            cohort = [run for run in checks if run.required is is_required]
            if cohort:
                output.append(_check_row(identity, cohort, group_gaps, source=STATUS_SOURCE))
        outcomes.append(_check_outcomes(identity, checks, status_gaps, source=STATUS_SOURCE))
    unknown_requirements = sum(status.required is None for status in statuses)
    if unknown_requirements:
        status_gaps = [*status_gaps, "commit_status_requirement_unknown"]
    timed = [(row.median_seconds.value, row) for row in required if row.median_seconds.value is not None]
    slowest = max(timed, key=lambda pair: pair[0])[1] if timed else None
    check_share_gaps = set(check_gaps) | set(status_gaps)
    if not required:
        check_share_gaps.add("no_required_check_observations")
    if required_observations.after_cutoff:
        # The stage collector clips intervals to the attempt. Later observations must not inform an earlier share.
        check_share_gaps.add("required_check_evidence_after_cutoff")
    observed = required_observations.runs_by_member
    placed = placement.runs_by_member
    if required_observations.shared_pr_runs:
        # A shared PR can still have a run placed in only one member's exact-head attempt.
        placed_members: dict[RequiredRunKey, set[tuple[str, int]]] = defaultdict(set)
        for member, checks in placed.items():
            for key in checks:
                placed_members[key].add(member)
        for key, candidates in required_observations.shared_pr_runs:
            matching = candidates & placed_members.get(key, set())
            if len(matching) == 1:
                required_observations.record(matching, key)
            else:
                check_share_gaps.add("check_attribution_missing")
    gapped_members = placement.gapped_members | {
        member for member in observed.keys() | placed.keys() if observed.get(member) != placed.get(member)
    }
    if any(row.median_seconds.unknown_count for row in required):
        check_share_gaps.add(_CHECK_RUNTIME_GAP)
        missing_runtime: set[RequiredRunKey] = {
            (run.repository.lower(), run.check_run_id) for run in runs if run.required
            and ((seconds := _elapsed(retro_attempt_collector.required_check_start(run, workflow_starts),
                                      run.completed_at)) is None or seconds < 0)
        }
        missing_runtime.update(status.key for status in statuses if status.required is True
                               and ((seconds := _elapsed(status.started_at, status.completed_at)) is None or seconds < 0))
        gapped_members.update(member for member, checks in observed.items() if not missing_runtime.isdisjoint(checks))
    if gapped_members:
        check_share_gaps.add(_CHECK_RECONCILIATION_GAP)
    return CiSection(
        observed_checks=_retro_population_sample(
            "observed_checks", "check_run", len(runs) + len(statuses), len(runs) + len(statuses),
            "github_check_and_status_history" if statuses or unknown_statuses else "github_check_run_history",
            [*check_gaps, *status_gaps], missing=unknown + ambiguous_apps + unknown_statuses,
        ),
        required_checks=required, non_required_checks=optional, check_outcomes=outcomes, slowest_required_check=slowest,
        item_time_share=_ci_item_time_share(time_went, check_share_gaps, placement, gapped_members),
        queue_under_load=_queue_under_load(runs, check_gaps))


def _ci_item_time_share(time_went: TimeWentSection, check_gaps: set[str], placement: _RequiredCheckPlacement,
                        gapped_members: set[tuple[str, int]]) -> FactoryMetricSample:
    timing_gaps = set(time_went.unknown_reasons)
    reasons = check_gaps | timing_gaps
    process_complete = time_went.group_coverage["process"] == "full" and not check_gaps
    share = None
    measured, unknown = time_went.items, time_went.unknown_items
    excluded = 0
    coverage = "partial" if time_went.coverage == "partial" or gapped_members else "unavailable"
    if time_went.total_seconds and process_complete and time_went.coverage == "full" and not reasons:
        share = sum(row.share_seconds for row in time_went.stages if row.stage == "required_check") / time_went.total_seconds
        coverage = "full"
    elif (coverage == "partial" and placement.process_usable
          and not check_gaps - {_CHECK_RECONCILIATION_GAP, _CHECK_RUNTIME_GAP}
          and not timing_gaps & {"no_forward_coverage_marker", "dispatch_before_instrumentation"}):
        # A check gap excludes the member's whole contribution. A recorded zero-second attempt still counts
        # toward the cap. A measured item supplies positive time and at least one placed check.
        known_ci, known_time = [], []
        for member, attempts in (time_went.member_stages or {}).items():
            if member in gapped_members:
                excluded += 1
            elif member in placement.runs_by_member:
                item_seconds = sum(stages["total"] for _, _, stages in attempts)
                if item_seconds > 0:
                    known_time.append(item_seconds)
                    known_ci.append(sum(stages["required_check"] for _, _, stages in attempts))
        measured = len(known_time)
        unknown = time_went.items + time_went.unknown_items - measured - excluded
        if measured + excluded < time_went.items:
            reasons.add("ci_time_not_measured_for_item")
        if 0 < measured < SMALL_SAMPLE:
            reasons.add("small_sample")
        if excluded * 4 > time_went.items:
            reasons.add("ci_check_gaps_too_many")
        elif measured >= SMALL_SAMPLE:
            share = sum(known_ci) / sum(known_time)
    return _sample("ci_item_time_share", "fraction", share, measured, source="campaign_time_went",
                   reasons=sorted(reasons) or (["item_time_unavailable"] if share is None else []),
                   coverage=coverage, unknown=unknown if excluded else unknown or None, excluded=excluded)


def _friction_prs(members, facts: _Deliveries, began: datetime, as_of: datetime
                  ) -> tuple[dict[tuple[str, int], tuple[str, datetime]], list[datetime | None]]:
    """Use a fallback only with a recorded PR of the same issue and item lifetime. Each merged PR with its artifact and
    merge time, and each unknown merge's time (None when it has none), for the recording boundary (#1565)."""
    merges = {}
    unknown: list[datetime | None] = [None] if facts.unidentified else []
    for member in members:
        entries = []
        for event in facts.merge_evidence.get(member, ()):
            if event.observed_at <= as_of:
                pull = _pull_identity(event.artifact)
                entries.append((event, pull if pull and pull[0] == member[0] else None))
        audited = {(pull, e.item_context_key) for e, pull in entries
                   if not e.fallback and pull and e.item_context_key}
        timed = {(pull, e.item_context_key) for e, pull in entries
                 if not e.fallback and e.fact_time is not None and pull and e.item_context_key}
        fallback_times = {(pull, e.item_context_key): e.fact_time for e, pull in entries if e.fallback}
        for event, pull in entries:
            bound = (pull, event.item_context_key)
            when = event.fact_time
            if event.fallback:
                if bound not in audited and began <= event.observed_at <= as_of:
                    unknown.append(event.observed_at)
                continue
            if when is None:
                if bound in timed:
                    continue
                if bound in audited:
                    when = fallback_times.get(bound)
            if when is None or pull is None:
                if began <= (when or event.observed_at) <= as_of:
                    unknown.append(when or event.observed_at)
            elif began <= when <= as_of:
                merges[pull] = (f"{pull[0]}/pull/{pull[1]}", min(when, merges.get(pull, (None, when))[1]))
    return merges, unknown


_BLOCKING_AUDIT_OUTCOMES = ("rejected", "refused", "blocked", "error", "failed")


async def _friction_measures(db, campaign, members, facts, coverage, as_of, gaps, delivery_gaps,
                             time_went: TimeWentSection, wait_durations: list[float],
                             rate_limit: FactoryMetricSample, only: str | None = None, *, marker=_READ,
                             pull_rows: list | None = None) -> FrictionSection:
    """Count recorded member failures and outside merges, and use the attributed decision-wait intervals."""
    began = _naive_utc(campaign.started_at)
    ledger = FactoryAuditEvent
    at = func.coalesce(ledger.fact_time, ledger.occurred_at)
    scope_repos = await _scope_repositories(db) if only is not None else {}
    rows = (await db.execute(select(ledger.id, ledger.event_kind, ledger.context_snapshot, ledger.scope_context_key,
                                    ledger.after_values, ledger.action_outcome)
                             .where(ledger.team_context_key == campaign.team_context_key, ledger.occurred_at <= as_of,
                                    at >= began, at <= as_of,
                                    or_(ledger.event_kind == audit.MERGE_PATH_KIND,
                                        (ledger.event_kind != audit.PULL_FACTS_KIND) & (ledger.actor_kind == "member")
                                        & ledger.action_outcome.in_(_BLOCKING_AUDIT_OUTCOMES)))
                             .order_by(ledger.id))).all()
    # #1685: the PR facts rows are the build's one read, kept by the same times, in the same id order
    if pull_rows is None:
        pull_rows = await _pull_fact_rows(db, campaign.team_context_key)
    rows = sorted([*rows, *(row for row in pull_rows if row.occurred_at <= as_of
                            and began <= (row.fact_time if row.fact_time is not None else row.occurred_at) <= as_of)],
                  key=lambda row: row.id)
    observations: dict[tuple[str, int], dict[str | None, dict]] = defaultdict(dict)
    settlements = {}
    error_count = error_unknown = 0
    for row in rows:
        context = row.context_snapshot or {}
        identity = _pull_identity(context.get("artifact"))
        values = row.after_values or {}
        if row.event_kind == audit.PULL_FACTS_KIND and identity is not None:
            observations[identity][row.scope_context_key] = values
        elif row.event_kind == audit.MERGE_PATH_KIND and identity is not None:
            settlements[identity, row.scope_context_key] = values.get("merge_path")
        elif row.action_outcome in _BLOCKING_AUDIT_OUTCOMES:
            owner, name, issue = context.get("repo_owner"), context.get("repo_name"), context.get("issue_number")
            home = f"{owner}/{name}".lower() if owner and name else scope_repos.get(row.scope_context_key)
            if only is not None and home is not None and home != only:
                continue  # a repository view: an error that another repository recorded is not this one's (#1254)
            if owner and name and isinstance(issue, int):
                error_count += _identity(f"{owner}/{name}", issue) in members
            else:
                error_unknown += 1
    merges, unknown_times = _friction_prs(members, facts, began, as_of)
    outside = []
    classified = 0
    for identity, (artifact, merged) in sorted(merges.items()):
        paths = {}
        for scope, values in observations[identity].items():
            path = settlements.get((identity, scope), values.get("merge_path"))
            if path in ("automatic", "outside"):
                paths[path] = values
        if len(paths) != 1:
            unknown_times.append(merged)
            continue
        classified += 1
        if "outside" in paths:
            values = paths["outside"]
            outside.append(OutsideMerge(artifact=artifact, merged_by=values.get("merged_by"),
                                        merged_by_type=values.get("merged_by_type")))
    merge_gaps = [*gaps, *delivery_gaps, *_recording_gaps(coverage, "merge_path"),
                  *_recording_gaps(coverage, "pull_request_facts")]
    # #1565: a merge before both recorders began is the "before recording" gap they already report; any other unknown
    # merge is its own gap, so the measured count stays unknown
    starts = [c.started_at for c in coverage if c.measure in ("merge_path", "pull_request_facts")]
    recorded_from = max(map(_naive_utc, starts)) if starts and None not in starts else None
    unknown = len(unknown_times)
    if any(recorded_from is None or when is None or when >= recorded_from for when in unknown_times):
        merge_gaps.append("merge_path_unknown")
    wait_gaps = gaps + _recording_gaps(coverage, "decision_waits")
    if members and (time_went.unknown_items or time_went.group_coverage["waiting"] != "full"):
        wait_gaps.append("wait_attribution_incomplete")
    wait_gaps.extend(reason for reason in time_went.unknown_reasons
                     if reason in ("no_forward_coverage_marker", "dispatch_before_instrumentation"))
    marker = await audit.instrumentation_start(db) if marker is _READ else marker
    _, _, error_gaps = _coverage(marker and _naive_utc(marker), began, as_of)
    error_gaps = gaps + error_gaps + (["blocking_audit_event_unattributed"] if error_unknown else [])
    return FrictionSection(
        hand_merges=_retro_population_sample("hand_merges", "pull_request", len(outside), classified,
                                             "pull_request_facts", merge_gaps, missing=unknown),
        outside_merges=outside,
        decision_waits=_retro_population_sample("decision_waits", "wait", len(wait_durations), len(wait_durations),
                                                "campaign_attempt_waits", wait_gaps),
        decision_wait_seconds=_retro_population_sample("decision_wait_seconds", "second", sum(wait_durations),
                                                       len(wait_durations), "campaign_attempt_waits", wait_gaps),
        decision_wait_median_seconds=_retro_stat("decision_wait_median_seconds", "second", wait_durations,
                                                 "campaign_attempt_waits", wait_gaps),
        decision_wait_longest_seconds=_retro_stat("decision_wait_longest_seconds", "second", wait_durations,
                                                  "campaign_attempt_waits", wait_gaps, reduce=max),
        rate_limited_time=rate_limit,
        agent_errors=_retro_population_sample("agent_errors", "audit_event", error_count, error_count,
                                              "factory_audit_events", error_gaps, missing=error_unknown))


# Frozen snapshots
async def latest(db, campaign_id: int) -> CampaignSnapshot | None:
    return await db.scalar(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign_id,
                                                          CampaignSnapshot.purpose == FINAL)
                           .order_by(CampaignSnapshot.version.desc()).limit(1))


async def read_bottlenecks(db, campaign: Campaign, client, *, previous_top: str | None) -> CampaignBottleneckResponse:
    if campaign.status == "finished":
        stored = await latest(db, campaign.id)
        snapshot = Snapshot.model_validate(stored.payload) if stored is not None else None
        source = "frozen" if stored is not None else "unavailable"
    else:
        snapshot = await build_snapshot(db, campaign, client)
        source = "live"

    rankings = snapshot.bottlenecks if snapshot is not None else None
    if rankings is None:
        start = snapshot.started_at if snapshot is not None else campaign.started_at
        end = snapshot.as_of if snapshot is not None else campaign.finished_at or start
        reason = "snapshot_without_bottlenecks" if snapshot is not None else "no_snapshot"
        rankings = build_bottlenecks([], start=_naive_utc(start), as_of=_naive_utc(end),
                                     group_coverage={"waiting": "unavailable", "process": "unavailable"},
                                     unknown_reasons=[reason])
    return CampaignBottleneckResponse(campaign_id=campaign.id, source=source,
                                      bottlenecks=rankings.with_previous_top(previous_top))


async def _first(db, campaign_id: int) -> CampaignSnapshot | None:
    return await db.scalar(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign_id,
                                                          CampaignSnapshot.version == 1))


async def freeze(db, campaign: Campaign, client, *, actor: dict, as_of: datetime | None = None) -> Snapshot:
    """The campaign's first frozen snapshot; the finish flow (#1261) calls this.

    Idempotent (V1 review 6079984028): a repeated finish, or one racing it, returns the stored first version
    unchanged. Only the Director's recompute adds versions.
    """
    campaign_id = campaign.id
    stored = await _first(db, campaign_id)
    if stored is not None:
        return Snapshot.model_validate(stored.payload)
    end = as_of or campaign.finished_at or datetime.now(UTC).replace(tzinfo=None)
    snapshot = await build_snapshot(db, campaign, client, as_of=end, cached=False, include_suite_growth=True)
    db.add(CampaignSnapshot(campaign_id=campaign_id, version=1, calculation_version=CALCULATION_VERSION,
                            payload=snapshot.model_dump(mode="json"), created_by=actor["actor_kind"]))
    try:
        await db.commit()
    except IntegrityError:  # a concurrent finish stored version 1 first: return it
        await db.rollback()
        return Snapshot.model_validate((await _first(db, campaign_id)).payload)
    return snapshot


_RECOMPUTE_ATTEMPTS = 5


async def recompute(db, campaign: Campaign, client, *, actor: dict, as_of: datetime | None = None,
                    observed_at: datetime | None = None) -> Snapshot:
    """Only the Director recomputes a frozen snapshot (design §9); it adds the next version beside the old ones.

    By default, reuse version 1's cutoff so the Finish window never extends the measured period.
    Two concurrent recomputes each keep their version: a collision on the version takes the next one, reading
    nothing from the campaign after the rollback.
    """
    if actor.get("actor_kind") != "operator":
        raise campaigns.CampaignError("campaign_recompute_director_only")
    campaign_id = campaign.id
    previous = await latest(db, campaign_id)
    if previous is None:
        raise campaigns.CampaignError("campaign_snapshot_not_frozen")
    end = as_of
    if end is None:
        original = previous if previous.version == 1 else await _first(db, campaign_id)
        if original is None:
            raise campaigns.CampaignError("campaign_snapshot_cutoff_unavailable")
        try:
            end = datetime.fromisoformat(original.payload["as_of"])
        except (KeyError, TypeError, ValueError):
            raise campaigns.CampaignError("campaign_snapshot_cutoff_unavailable") from None
    now = datetime.now(UTC).replace(tzinfo=None)
    # GitHub is read now (V1 review 6080664549): today's membership is never attributed to an earlier cutoff.
    snapshot = await build_snapshot(db, campaign, client, as_of=end, observed_at=observed_at or now, cached=False,
                                    include_suite_growth=True, historical_sizes=True)
    if any(previous.payload.get(field) is not None for field in (
        "early_open_issues", "lessons", "design_reviews", "design_review_notes",
    )):
        frozen = Snapshot.model_validate(previous.payload)
        snapshot.early_open_issues = frozen.early_open_issues
        snapshot.lessons = frozen.lessons
        snapshot.design_reviews = frozen.design_reviews
        snapshot.design_review_notes = frozen.design_review_notes
    payload = snapshot.model_dump(mode="json")
    for _attempt in range(_RECOMPUTE_ATTEMPTS):
        version = (await db.scalar(select(func.max(CampaignSnapshot.version)).where(
            CampaignSnapshot.campaign_id == campaign_id)) or 0) + 1
        db.add(CampaignSnapshot(campaign_id=campaign_id, version=version, calculation_version=CALCULATION_VERSION,
                                payload=payload, created_by=actor["actor_kind"]))
        try:
            await db.commit()
            return snapshot
        except IntegrityError:  # another recompute took this version
            await db.rollback()
    raise campaigns.CampaignError("campaign_snapshot_version_conflict")


# #1260: the version that a Mail ask pins. An ask row is as immutable as a final one. Its version is negative (-1, -2,
# ...), so freeze (version 1) and recompute (the next final) never see it, and ``latest`` reads final rows only.
def _membership_part(membership) -> tuple:
    """What the membership observation says: the repositories read and whether completely, each member with its
    state (a closed issue is another measurement), and the departures."""
    return (membership.unavailable or "",
            tuple(sorted((r.repo.lower(), r.complete, r.reason or "") for r in membership.repositories)),
            tuple(sorted((_identity(m.repo, m.issue_number), m.state) for m in membership.members)),
            tuple(sorted(membership.state_reasons.items())),
            tuple((key, member.title, member.state) for key, member in
                  sorted(membership.departures_matching_selector.items())),
            tuple(sorted((_identity(d.repo, d.issue_number), d.outcome, d.destination, d.reason or "",
                          _naive_utc(d.at).isoformat(), d.work_item_id or 0) for d in membership.departures)))


def _rate_part(sample) -> tuple:
    """The measure's value, samples and coverage, and why it is unknown. A reason may start with the measured window
    (``START/END: text``): the end moves with the clock, so only the text counts."""
    reasons = (re.sub(r"^\d{4}-\d\d-\d\dT[0-9:.]+/\d{4}-\d\d-\d\dT[0-9:.]+: ", "", reason) for reason in sample.unknown_reasons)
    return (sample.value, sample.sample_count, sample.coverage, tuple(sorted(reasons)))


async def _rate_sample(db, campaign: Campaign) -> FactoryMetricSample:
    """The rate-limit measure now: recorded windows, gaps, the coverage start and the recorder's pending state all
    show in it, with no audit event (V1 review 129)."""
    return await _rate_limited(db, await upgrade.recorded_coverage(db, campaign), _naive_utc(campaign.started_at),
                               datetime.now(UTC).replace(tzinfo=None))


async def _identity_of(db, campaign: Campaign, membership, rate: tuple) -> str:
    """The identity of the records that a snapshot reads (V1 reviews 128 and 129): this team lifetime's database
    records, the one membership observation, and the rate-limit evidence. Nothing here reads GitHub."""
    records = await _fingerprint(db, campaign, scoped=True)
    return hashlib.sha256(repr((records, _membership_part(membership), rate)).encode()).hexdigest()


@dataclass
class _AskMembershipEntry:
    client: object  # Retain the client while its identity is part of the key.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expires_at: float = 0.0
    membership: campaigns.CampaignMembership | None = None


_ask_membership_cache: dict[tuple[int, str, str, datetime, datetime | None, int], _AskMembershipEntry] = {}


async def _cached_ask_membership(db, campaign: Campaign, client) -> campaigns.CampaignMembership:
    """Reuse a completed poll observation, including an incomplete one, for the same campaign and client."""
    key = (campaign.id, campaign.team_context_key, campaign.selector, campaign.started_at,
           campaign.finished_at, id(client))
    entry = _ask_membership_cache.get(key)
    if entry is None:
        now = _clock()
        for old_key, old_entry in list(_ask_membership_cache.items()):
            if old_entry.expires_at <= now and not old_entry.lock.locked():
                del _ask_membership_cache[old_key]
        entry = _ask_membership_cache[key] = _AskMembershipEntry(client)

    async with entry.lock:
        if entry.membership is None or _clock() >= entry.expires_at:
            entry.membership = await campaigns.members(db, campaign, client)
            entry.expires_at = _clock() + ASK_MEMBERSHIP_CACHE_SECONDS
        return entry.membership


async def _live_identity(
    db, campaign: Campaign, client, *, cache_membership: bool = False,
) -> tuple[str | None, str | None]:
    """The identity of the campaign's records now, and why it cannot be told. A membership that cannot be read
    completely gives no identity."""
    if client is None:
        return None, "membership_not_read"
    read_membership = _cached_ask_membership if cache_membership else campaigns.members
    membership = await read_membership(db, campaign, client)
    if not membership.complete:
        return None, membership.unavailable or "membership_incomplete"
    return await _identity_of(db, campaign, membership, _rate_part(await _rate_sample(db, campaign))), None


async def record_fingerprint(db, campaign: Campaign, client=None) -> str | None:
    """The hash of what the snapshot reads, or None when the live membership cannot be read. No clock."""
    return (await _live_identity(db, campaign, client))[0]


async def _ask_row(db, campaign_id: int, fingerprint: str) -> CampaignSnapshot | None:
    return await db.scalar(select(CampaignSnapshot).where(
        CampaignSnapshot.campaign_id == campaign_id, CampaignSnapshot.purpose == ASK,
        CampaignSnapshot.fingerprint == fingerprint, CampaignSnapshot.calculation_version == CALCULATION_VERSION))


async def ask_version(db, campaign: Campaign, client) -> CampaignSnapshot:
    """The ask version for the campaign's records now: the stored one for the same records, else a new one.

    GitHub is read once. That one membership observation gives the identity and builds the snapshot, so the stored
    payload and its identity cannot disagree. When the observation is not complete, the new version is stored with an
    ``incomplete`` fingerprint that no later read matches: the ask reads as stale, never as current.
    Flushes and leaves the commit to the caller, so a failed Mail send rolls the new row back with it.
    """
    campaign_id = campaign.id
    membership = await campaigns.members(db, campaign, client)
    fingerprint = None
    if membership.complete:
        fingerprint = await _identity_of(db, campaign, membership, _rate_part(await _rate_sample(db, campaign)))
        found = await _ask_row(db, campaign_id, fingerprint)
        if found is not None:
            return found
    snapshot = await build_snapshot(db, campaign, client, as_of=datetime.now(UTC).replace(tzinfo=None), cached=False,
                                    membership=membership, include_suite_growth=False)
    payload = snapshot.model_dump(mode="json")
    stored = f"incomplete:{uuid.uuid4().hex}"
    if fingerprint is not None:
        # The identity of what was built: the same observation, the rate-limit measure in the payload.
        rate = next(m for m in snapshot.metrics if m.name == "rate_limited_seconds")
        stored = await _identity_of(db, campaign, membership, _rate_part(rate))
    for _attempt in range(_RECOMPUTE_ATTEMPTS):
        lowest = await db.scalar(select(func.min(CampaignSnapshot.version)).where(
            CampaignSnapshot.campaign_id == campaign_id)) or 0
        row = CampaignSnapshot(campaign_id=campaign_id, version=min(lowest, 0) - 1, calculation_version=CALCULATION_VERSION,
                               payload=payload, created_by="operator", purpose=ASK, fingerprint=stored)
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
            return row
        except IntegrityError:  # another ask took this version, or stored the same records first
            found = await _ask_row(db, campaign_id, stored)
            if found is not None:
                return found
    raise campaigns.CampaignError("campaign_snapshot_version_conflict")


async def current_version(
    db, campaign: Campaign, client=None, *, cache_membership: bool = False,
) -> tuple[CampaignSnapshot | None, str | None]:
    """The campaign's current version and, when it cannot be told, why not. A frozen campaign's current version is
    its latest final row; a finished campaign without one is unknown (``final_version_missing``). A live campaign's
    is the ask row for its records and membership now, or None while no ask holds them."""
    final = await latest(db, campaign.id)
    if final is not None:
        return final, None
    if campaign.status == "finished":
        return None, "final_version_missing"
    if await audit.current_context_key(db, "team", campaign.preset_id) != campaign.team_context_key:
        return None, "team_lifetime_ended"
    fingerprint, reason = await _live_identity(db, campaign, client, cache_membership=cache_membership)
    if fingerprint is None:
        return None, reason
    return await _ask_row(db, campaign.id, fingerprint), None


_STAMP = r"\d{4}-\d\d-\d\dT[0-9:.]+"
# The two texts that ``_coverage`` writes with the calculation cutoff as the end of the window.
_GENERATED_REASON = re.compile(rf"^({_STAMP})/({_STAMP}): (no forward-coverage marker is installed|before instrumentation start)$")
_CUTOFF = "<cutoff>"


def _same_instant(text: str, other: str | None) -> bool:
    try:
        return other is not None and datetime.fromisoformat(text) == datetime.fromisoformat(other)
    except ValueError:
        return False


def _comparable(value, as_of: str | None, later_marker: bool, path: tuple = ()):
    """The payload as the comparison reads it: without the times that the calculation generates from its cutoff
    (V1 review 130). Those are every ``as_of`` key, the end of a coverage window in a generated unknown-reason text
    when it is the cutoff, and the start of the rolling four-hour bottleneck window (the cutoff minus four hours).
    Every time that was recorded is kept, also when it equals the cutoff."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key == "as_of" or (path == ("bottlenecks", "last_four_hours") and key == "started_at"):
                continue
            if path == ("ci",) and key == "suite_growth":
                # The live Ask comparison uses the measurements available on both versions.
                continue
            if key == "unknown_reasons" and isinstance(item, list):
                out[key] = [_generated_reason(text, as_of, later_marker) for text in item]
            else:
                out[key] = _comparable(item, as_of, later_marker, path + (key,))
        return out
    if isinstance(value, list):
        return [_comparable(item, as_of, later_marker, path) for item in value]
    return value


def _generated_reason(text, as_of: str | None, later_marker: bool):
    found = _GENERATED_REASON.match(text) if isinstance(text, str) else None
    if found is None or not _same_instant(found[2], as_of):
        return text
    # "before instrumentation start" has this form only when the recording marker is later than the cutoff. When a
    # marker equals the cutoff, the end is that recorded marker: it stays.
    if found[3] == "no forward-coverage marker is installed" or later_marker:
        return f"{found[1]}/{_CUTOFF}: {found[3]}"
    return text


def metrics_digest(payload: dict) -> str:
    """Whether two versions say the same: every reported measurement, with its counts and coverage. That is the
    metrics, the repository counts and the item time, time went, bottleneck and flow sections, and the calculation.
    Version metadata (ids) and the times generated from the cutoff are not compared; recorded times are."""
    as_of = payload.get("as_of")
    # The generated coverage-window text comes from the rate-limit recorder alone (``_rate_limited``), so only its
    # start decides how the text reads. Any other recorder's start is a recorded fact and is compared as it is
    # (V1 review 131).
    started = next((entry.get("started_at") for entry in payload.get("recorded_coverage") or []
                    if entry.get("measure") == "rate_limit_windows"), None)
    try:
        cutoff = datetime.fromisoformat(as_of) if as_of else None
        later_marker = cutoff is not None and started is not None and datetime.fromisoformat(started) > cutoff
    except ValueError:
        later_marker = False
    body = _comparable(payload, as_of, later_marker)
    body.pop("campaign_id", None)
    body.pop("lessons", None)  # The comparisons in Flow are measurements. The finish record also holds judgement.
    body.pop("actor_labels", None)  # #1565: names, not measurements; a renamed slot changes nothing measured
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
