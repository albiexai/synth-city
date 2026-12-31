"""Schema v1 for observational factory reads; private ORM fields never serialize."""
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field, model_validator
from app.models.api_model import ApiModel as BaseModel
from app.models.schemas import (
    AgentStatus, GithubWorkItemResponse, HeadReviewKind, InitialPathComparison, IssueDifficultyProvenance,
    RequiredCIUnreadableSignal, SupervisorObservation, UnansweredRequestReason, WorkItemDisplayState,
    wait_label_from_reason,
)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


Timestamp = Annotated[datetime, AfterValidator(_utc)]
PositiveId = Annotated[int, Field(gt=0)]
Category = Literal["queued", "active", "review", "attention", "split", "waiting", "deferred", "finished", "unknown"]
Eligibility = Literal["eligible", "blocked", "unknown"]


class FactoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FactoryFilters(FactoryModel):
    team_id: PositiveId | None = None
    scope_id: PositiveId | None = None
    provider: str | None = None


class WorkFilters(FactoryFilters):
    campaign_id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    owner_slot_id: PositiveId | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_number: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    category: Literal["all", "open", "queued", "active", "review", "attention", "split", "waiting", "deferred", "finished", "unknown"] = "all"
    sort: Literal["updated", "status", "priority"] = Field(default="updated", exclude_if=lambda value: value == "updated")
    # Only what dependency_projection.needs_attention lists. Not a category: released clients read that list.
    dependency: bool = Field(default=False, exclude_if=lambda value: not value)


class FactoryCounts(FactoryModel):
    total: int = 0
    queued: int = 0
    active: int = 0
    review: int = 0
    attention: int = 0
    split: int = Field(default=0, exclude_if=lambda value: value == 0)
    waiting: int = Field(default=0, exclude_if=lambda value: value == 0)
    deferred: int = Field(default=0, exclude_if=lambda value: value == 0)
    finished: int = 0
    unknown: int = 0


class RuntimeObservation(FactoryModel):
    mode: Literal["normal", "recovery_only", "unknown"]
    scheduler_state: Literal["running", "stopped", "unknown"]
    observed_at: Timestamp | None
    reason_code: str | None


class AutomationSummary(FactoryModel):
    configured_scopes: int = 0
    enabled_scopes: int = 0
    paused_scopes: int = 0
    never_polled_scopes: int = 0
    stale_scopes: int = 0
    intake_eligible_scopes: int = 0
    intake_blocked_scopes: int = 0
    intake_unknown_scopes: int = 0
    runtime: RuntimeObservation


class TeamReference(FactoryModel):
    id: PositiveId
    name: str


class GithubIdentity(FactoryModel):
    owner: str
    name: str


class WorkRepository(FactoryModel):
    scope_id: PositiveId
    github: GithubIdentity
    display_name: str


class OwnerReference(FactoryModel):
    slot_id: PositiveId
    member_id: PositiveId | None
    name: str
    configured_provider: str | None
    provider_label: str | None


class ApproverReference(FactoryModel):
    slot_id: PositiveId | None
    member_id: PositiveId | None
    source: Literal["first_enabled_slot", "explicit_assignment", "unknown"]


class BridgeTarget(FactoryModel):
    team_id: PositiveId
    slot_id: PositiveId
    member_id: PositiveId
    session_id: PositiveId


class SessionAssociation(FactoryModel):
    state: Literal["bound", "offline", "ambiguous", "unknown"]
    observed_provider: str | None = None
    bridge_target: BridgeTarget | None = None
    agent_status: AgentStatus | None = None


class MailHint(FactoryModel):
    team_id: PositiveId
    slot_id: PositiveId
    member_id: PositiveId


class LaunchPlanHint(FactoryModel):
    team_id: PositiveId
    slot_id: PositiveId


class LinkHints(FactoryModel):
    mail: MailHint | None = None
    launch_plan: LaunchPlanHint | None = None
    bridge_target: BridgeTarget | None = None


class WaitingActor(FactoryModel):
    actor: Literal["owner", "leader", "operator", "human", "ci", "controller", "verifier", "unknown"]
    reason_code: str
    summary: str
    name: str | None = None


class FactoryAction(FactoryModel):
    name: Literal["retry", "resume_attempt", "escalate_attempt", "cancel_continuation_request",
                  "cancel_active_revision", "release_recovery_checkpoint"]
    state: Eligibility
    block_code: str | None
    reason: str
    required_actor: Literal["leader", "owner", "operator", "unknown"]


class WorkPolicy(FactoryModel):
    merge_policy: str
    max_verification_retries: int
    max_approval_rounds: int
    continuation_enabled: bool


class WorkspaceAssociation(FactoryModel):
    id: PositiveId
    state: Literal["leased", "released", "unknown"]


class PlanRefusal(FactoryModel):
    code: Literal["plan_estimate_exceeds_limit"]
    estimate_minutes: float
    limit_minutes: int
    split_suggestion: str


class SafeWorkItem(FactoryModel):
    difficulty_provenance: IssueDifficultyProvenance | None = Field(default=None, exclude_if=lambda value: value is None)
    id: PositiveId
    scope_id: PositiveId
    issue_number: PositiveId
    issue_title: str
    issue_type: str
    dispatch_status: str
    dispatch_priority: int | None = Field(default=None, ge=1, le=9999, exclude_if=lambda value: value is None)
    attempt_phase: str
    pr_number: PositiveId | None
    retry_count: int
    approval_round_count: int
    diagnostic_retry_count: int
    active_scope_revision: int
    active_scope_status: str | None
    pending_approval_kind: str | None
    pending_approval_status: str | None
    created_at: Timestamp
    updated_at: Timestamp
    github_updated_at: Timestamp
    last_verified_sha: str | None
    checks_unavailable_since: Timestamp | None = None
    checks_unavailable_reason: Literal["permission_missing", "workflow_missing", "api_error", "unknown"] | None = None
    required_ci_unreadable: RequiredCIUnreadableSignal | None = None
    scope_default_effort_limit_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # The accepted plan estimate and the scope's plan limit. Both are left out when the item has no estimate.
    plan_estimate_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    plan_limit_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # The advisory ledger's minutes used and left, for an item with a limit. Both are approximate.
    approximate_effort_used_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    approximate_effort_left_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    plan_refusal: PlanRefusal | None = Field(default=None, exclude_if=lambda value: value is None)


class WorkHeadReview(FactoryModel):
    review_kind: HeadReviewKind
    reviewer_member_id: PositiveId
    reviewer_name: str | None
    verdict: Literal["accepted", "changes_required"]


class WorkProjection(FactoryModel):
    owner_queue_position: PositiveId | None = Field(default=None, exclude_if=lambda value: value is None)
    item: SafeWorkItem
    team: TeamReference
    repository: WorkRepository
    category: Category
    display_state: WorkItemDisplayState | None = Field(default=None, exclude_if=lambda value: value is None)
    owner: OwnerReference | None
    approver: ApproverReference | None
    waiting: WaitingActor | None
    review_facts: list[WorkHeadReview] = Field(default_factory=list, exclude_if=lambda value: not value)
    session: SessionAssociation
    approver_session: SessionAssociation
    policy: WorkPolicy
    workspace: WorkspaceAssociation | None
    actions: list[FactoryAction]
    links: LinkHints
    dependencies: "DependencyInfo | None" = Field(default=None, exclude_if=lambda value: value is None)


# The same words as dependency_rules.HoldReason.
DependencyReason = Literal[
    "links_unread", "blocker_unknown", "repository_unresolved", "blocker_cancelled", "blocker_reopened",
    "merge_unproven", "merge_not_in_base", "blocked",
]


class DependencyBlocker(FactoryModel):
    """An undone blocker. One that the reader may not see is ``hidden`` and names nothing."""
    repository: str | None = Field(default=None, exclude_if=lambda value: value is None)
    number: PositiveId | None = Field(default=None, exclude_if=lambda value: value is None)
    title: str | None = Field(default=None, exclude_if=lambda value: value is None)
    url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: DependencyReason
    text: str
    hidden: bool


class DependencyInfo(FactoryModel):
    """What an item waits for, for one reader. Only dependency_projection.py makes it.

    ``action``: it waits for nothing, but someone must act, for ``label_missing`` and ``dependency_done``.
    """
    state: Literal["held", "warning", "action"]
    reason: DependencyReason | Literal["cycle", "label_missing", "dependency_done"]
    text: str
    blockers: list[DependencyBlocker]
    cycle: "CycleInfo | None" = Field(default=None, exclude_if=lambda value: value is None)
    read_at: Timestamp | None  # None: the links could not be read


class CycleIssue(FactoryModel):
    repository: str
    number: PositiveId
    url: str


class CycleInfo(FactoryModel):
    """Issues that wait for each other. ``hidden``: there are more, which the reader may not see."""
    text: str
    issues: list[CycleIssue]
    hidden: bool


class ListedGithubWorkItem(GithubWorkItemResponse):
    """A row of the work item list, with what it waits for as this caller may know it."""
    dependencies: DependencyInfo | None = Field(default=None, exclude_if=lambda value: value is None)


class GithubWorkItemListResponse(BaseModel):
    items: list[ListedGithubWorkItem] = Field(default_factory=list)
    total: int | None = None


class DependencyProblem(FactoryModel):
    """What someone must do about a dependency. A cycle is one entry with its issues of this repository."""
    scope_id: PositiveId
    repository: str
    reason: DependencyReason | Literal["cycle", "label_missing", "dependency_done"]
    issue_numbers: list[PositiveId]
    work_item_id: PositiveId | None = Field(default=None, exclude_if=lambda value: value is None)
    blocker: DependencyBlocker | None = Field(default=None, exclude_if=lambda value: value is None)
    text: str
    action: Literal["retry", "add_label", "change_link"] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class IntakeProjection(FactoryModel):
    state: Eligibility
    reason_code: str
    summary: str


class PollObservation(FactoryModel):
    interval_seconds: int
    last_polled_at: Timestamp | None
    freshness: Literal["fresh", "stale", "never_polled", "suspended", "unknown"]


class OverlapObservation(FactoryModel):
    state: Literal["none", "warning", "unknown"]
    other_scope_ids: list[PositiveId]


class RepositoryProjection(FactoryModel):
    scope_id: PositiveId
    team: TeamReference
    github: GithubIdentity
    team_automation_enabled: bool
    scope_enabled: bool
    configured_enabled: bool
    intake: IntakeProjection
    poll: PollObservation
    overlap: OverlapObservation


class FactoryEnvelope(FactoryModel):
    schema_version: Literal[1] = 1
    generated_at: Timestamp


class ReminderAttention(FactoryModel):
    kind: Literal["workspace_release", "backlog_reconcile"]
    scope_id: PositiveId
    work_item_id: PositiveId | None = None
    issue_number: PositiveId | None = None
    issue_numbers: list[PositiveId] = Field(default_factory=list)
    owner_slot_id: PositiveId | None = None
    owner_name: str | None = Field(default=None, max_length=160)
    reminder_count: int = Field(ge=0)
    reminder_cap: int = Field(gt=0)
    waiting_since: Timestamp | None = None
    elapsed_seconds: int | None = Field(default=None, ge=0)
    notification_budget_resets_at: Timestamp | None = None
    retries_by_itself: bool = False  # a failed release that the factory repeats: nobody has to act


class OverviewResponse(FactoryEnvelope):
    filters: FactoryFilters
    counts: FactoryCounts
    automation: AutomationSummary
    reminder_attention: list[ReminderAttention] = Field(default_factory=list)
    reminder_attention_complete: bool = True
    # Retries that no reminder can report. A separate list: released clients refuse a count below the cap above.
    release_retries: list[ReminderAttention] = Field(default_factory=list)


class CampaignCounts(FactoryModel):
    done: int = Field(ge=0)
    under_way: int = Field(ge=0)
    attention: int = Field(ge=0)
    held_or_queued: int = Field(ge=0)
    not_started: int = Field(ge=0)
    total: int = Field(ge=0)
    # Open and closed issues that another factory has (#2901). Beside the total.
    with_another_factory: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)


class CampaignBacklogRepository(FactoryModel):
    scope_id: PositiveId
    repository: str
    # A repository with a stored reading and a newer not_found or too_large attempt keeps its count.
    state: Literal["read", "unread", "not_found", "too_large"]
    missing: str | None = None
    observed_at: Timestamp | None = None
    stale: bool = False


class WorkNotStartedIssue(FactoryModel):
    issue_number: PositiveId
    title: str
    repository: GithubIdentity
    labels: list[str]
    reason: Literal["scope_filtered", "design_label", "dispatch_label_missing", "waiting_for_builder", "ready"]
    lanes: list[str] = Field(default_factory=list)
    dependencies: "DependencyInfo | None" = Field(default=None, exclude_if=lambda value: value is None)


class WorkCampaign(FactoryModel):
    id: PositiveId
    selector: str
    in_scope: int | None
    done: int
    not_started: list[WorkNotStartedIssue] | None = Field(default=None, exclude_if=lambda value: value is None)
    # DP-C4. As on TeamCampaignSummary; "not_recorded" is a finished campaign with nothing stored to count.
    counts: CampaignCounts | None = Field(default=None, exclude_if=lambda value: value is None)
    note: Literal["reading", "no_scope", "partial", "not_found", "too_large", "failed", "not_recorded"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    repositories: list[CampaignBacklogRepository] = Field(default_factory=list, exclude_if=lambda value: not value)
    uncertain_closed_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    observed_at: Timestamp | None = Field(default=None, exclude_if=lambda value: value is None)


class WorkListResponse(FactoryEnvelope):
    filters: WorkFilters
    total: int
    has_more: bool
    next_cursor: str | None
    counts: FactoryCounts
    items: list[WorkProjection]
    campaign: WorkCampaign | None = Field(default=None, exclude_if=lambda value: value is None)


ChainStateName = Literal["delivered", "under_way", "ready", "blocked", "label_missing", "needs_attention",
                         "with_another_factory"]


class ChainCampaign(FactoryModel):
    id: PositiveId
    selector: str
    status: str


class ChainRepository(FactoryModel):
    scope_id: PositiveId
    repository: str


class ChainPull(FactoryModel):
    number: PositiveId
    url: str
    state: Literal["open", "merged"]


class ChainStation(FactoryModel):
    issue_number: PositiveId
    title: str
    url: str
    column: int
    lane: str
    row: int
    state: ChainStateName
    states: list[ChainStateName]
    delivery_note: Literal["closed_without_delivery"] | None = Field(default=None, exclude_if=lambda value: value is None)
    owner: str | None
    work_item_id: PositiveId | None
    pull: ChainPull | None = Field(default=None, exclude_if=lambda value: value is None)
    dependencies: DependencyInfo | None = Field(default=None, exclude_if=lambda value: value is None)
    waits_for: list[PositiveId]
    outside: list[str]  # ids in ``outside``


class ChainLink(FactoryModel):
    from_issue: PositiveId = Field(serialization_alias="from")  # the blocker
    to_issue: PositiveId = Field(serialization_alias="to")
    longest: bool


class ChainOutside(FactoryModel):
    """An undone blocker from outside the campaign. One that the reader may not see is ``hidden`` and names nothing."""
    id: str  # "outside-1", "outside-2": the order of this response, never the issue's number
    hidden: bool
    repository: str | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_number: PositiveId | None = Field(default=None, exclude_if=lambda value: value is None)
    title: str | None = Field(default=None, exclude_if=lambda value: value is None)
    url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: DependencyReason
    holds: list[PositiveId]


class ChainLongest(FactoryModel):
    issue_numbers: list[PositiveId]
    length: int = Field(ge=0)  # the issues on the path that are not done
    incomplete: bool


class ChainProblem(FactoryModel):
    reason: Literal["cycle", "links_unread", "blocker_unknown", "blocker_cancelled"]
    text: str
    issue_numbers: list[PositiveId]
    blocker: DependencyBlocker | None = Field(default=None, exclude_if=lambda value: value is None)


class ChainUnplaced(FactoryModel):
    """A campaign issue without a column: it is in a cycle, or behind one."""
    issue_number: PositiveId
    title: str
    url: str
    state: ChainStateName
    states: list[ChainStateName]
    problem: int = Field(ge=0)  # the cycle, as an index into ``problems``


class CampaignChainResponse(FactoryEnvelope):
    campaign: ChainCampaign
    repositories: list[ChainRepository]
    scope_id: PositiveId | None  # None: choose a repository; the lists below are then empty
    note: Literal["reading", "no_scope", "partial", "not_found", "too_large", "failed", "not_recorded"] | None
    observed_at: Timestamp | None
    links_read_at: Timestamp | None  # the oldest
    lanes: list[str]
    stations: list[ChainStation]
    links: list[ChainLink]
    outside: list[ChainOutside]
    longest: ChainLongest
    problems: list[ChainProblem]
    unplaced: list[ChainUnplaced]


class WorkDetailResponse(FactoryEnvelope):
    work_item: WorkProjection
    initial_path_comparison: InitialPathComparison | None = Field(default=None, exclude_if=lambda value: value is None)


class WaitingIssue(FactoryModel):
    """A ready issue whose milestone has no team. The wait stores no issue title.

    `repository` is None when the wait has no proven repository stamp.
    """

    repository: WorkRepository | None
    issue_number: PositiveId
    milestone: str
    observed_at: Timestamp


class DeferredIssue(FactoryModel):
    """An issue whose work item ended because its milestone moved to another team."""

    repository: WorkRepository
    team: TeamReference
    work_item_id: PositiveId
    issue_number: PositiveId
    issue_title: str
    target_milestone: str | None
    deferred_at: Timestamp
    previous_branch: str | None


class MilestoneStatesResponse(FactoryEnvelope):
    filters: FactoryFilters
    waiting: list[WaitingIssue]
    waiting_truncated: bool
    deferred: list[DeferredIssue]
    deferred_truncated: bool


class RepositoryListResponse(FactoryEnvelope):
    filters: FactoryFilters
    total: int
    has_more: bool
    next_cursor: str | None
    repositories: list[RepositoryProjection]


class RepositoryDetailResponse(FactoryEnvelope):
    repository: RepositoryProjection


class FactoryErrorDetail(FactoryModel):
    code: Literal["invalid_filter", "invalid_cursor", "resource_not_found", "projection_failed"]
    message: str


class FactoryErrorResponse(FactoryModel):
    detail: FactoryErrorDetail


class TeamSummaryAttention(FactoryModel):
    code: Literal["attempt_stopped", "recovery_decision", "human_review", "owner_stalled",
                  "observation_pause", "hold", "recovery_only", "hold_unavailable", "team_idle",
                  "unanswered_request", "unanswered_request_incomplete", "milestone_routing_conflict"]
    # A new reason, not a new code: released clients keep their text for the code (#2776).
    reason: Literal["plan_unacknowledged"] | None = None
    work_item_id: PositiveId | None = None
    scope_id: PositiveId | None = None
    issue_number: PositiveId | None = None
    pause_id: PositiveId | None = None
    observed_at: Timestamp | None = None
    resume_deadline: Timestamp | None = None
    last_actor: str | None = Field(default=None, max_length=80)
    last_progress_at: Timestamp | None = None
    # Unanswered explicit requests (#752): names and counts only, never a subject or body.
    request_id: PositiveId | None = None
    requester: str | None = Field(default=None, max_length=80)
    recipient: str | None = Field(default=None, max_length=80)
    unanswered_seconds: int | None = Field(default=None, ge=0)
    coverage_reason: UnansweredRequestReason | None = None
    omitted_count: int | None = Field(default=None, ge=0)


class TeamSummaryHumanAction(FactoryModel):
    scope_id: PositiveId
    issue_number: PositiveId
    work_item_id: PositiveId | None = None
    kind: Literal["review_pr", "merge_pr", "inspect_attempt", "inspect_checkpoint", "milestone_acceptance",
                  "pilot_decision", "scope_clarification", "provide_evidence"]
    state: Literal["requested", "context_pending", "waiting_for_prerequisites", "historical", "resolved",
                   "head_changed", "pr_unavailable", "pr_identity_unavailable"]
    source: Literal["leader", "dispatch", "unknown"]
    assessment_current: bool
    pull_request_number: PositiveId | None = None
    escalation_reason: str | None = None


class TeamRemainingWork(FactoryModel):
    state: Literal["known", "unknown"]
    unfinished_items: int = Field(ge=0)
    reported_items: int = Field(ge=0)
    effort_low_minutes: int | None = Field(default=None, ge=0)
    effort_high_minutes: int | None = Field(default=None, ge=0)
    confidence: Literal["unknown", "low", "medium", "high"] = "unknown"
    reason: Literal["complete", "report_unknown", "observation_incomplete", "context_changed"]


class CampaignDoneItem(FactoryModel):
    title: str
    merged_at: Timestamp | None


class CampaignDelivery(FactoryModel):
    issue_number: PositiveId
    title: str
    pull_number: PositiveId | None
    merged_at: Timestamp | None


class CampaignHourlyDeliveries(FactoryModel):
    # The end of the last full hour. The counts are by hour, the oldest first.
    until: Timestamp
    counts: list[int] = Field(max_length=12)
    incomplete: bool = Field(default=False, exclude_if=lambda value: not value)


class CampaignStartDeliveries(FactoryModel):
    count: int = Field(ge=0)
    incomplete: bool


class CampaignUnderWayItem(FactoryModel):
    title: str
    owner_short_name: str | None
    state_phrase: Literal["building it", "reviewing it", "waiting for checks", "waiting for you"]


class CampaignQueuedItem(FactoryModel):
    title: str


class CampaignDispatchItem(CampaignQueuedItem):
    scope_id: PositiveId
    repository: str
    issue_number: PositiveId
    priority: int | None = Field(default=None, ge=1, le=9999)
    dispatch_position: PositiveId


class CampaignDisposition(FactoryModel):
    title: str
    scope_id: PositiveId
    repository: str
    issue_number: PositiveId
    display_state: WorkItemDisplayState


class CampaignAreaGroup(FactoryModel):
    area: str
    count: int = Field(ge=0)


class CampaignDecision(FactoryModel):
    text: str
    state: Literal["later", "now", "done"]


class TeamCampaignSummary(FactoryModel):
    # Identity of the open campaign. Finished campaigns are represented by status and count below.
    campaign_id: PositiveId | None = None
    selector: str | None = None
    backlog_state: Literal["available", "backlog unavailable"]
    backlog_observed_at: Timestamp | None = None
    backlog_stale: bool = False
    done_count: int = Field(ge=0)
    in_scope_count: int | None = Field(default=None, ge=0)
    closed_without_delivery_count: int | None = Field(default=None, ge=0)
    # The part of done_count merged into a branch other than the scope's current base (#1106).
    done_on_other_branch_count: int = Field(default=0, ge=0)
    latest_done: list[CampaignDoneItem]
    under_way_count: int = Field(ge=0)
    under_way: list[CampaignUnderWayItem]
    # Escalated or failed items: they need someone's attention and are never under way (#1129).
    attention_count: int = Field(default=0, ge=0)
    queued_count: int = Field(ge=0)
    queued: list[CampaignQueuedItem]
    dispatch_order: list[CampaignDispatchItem] = Field(default_factory=list)
    dispositions: list[CampaignDisposition] = Field(default_factory=list, exclude_if=lambda value: not value)
    not_started_count: int | None = Field(ge=0)
    not_started_groups: list[CampaignAreaGroup]
    decisions_ahead: list[CampaignDecision]
    # The team's recorded campaign in its current lifetime: the open one, else the latest finished one, else None when
    # there is no record (#1415). Overview reads it instead of inferring "finished" from the counts.
    campaign_status: Literal["active", "finishing", "finished"] | None = None
    # Every recorded finish in the current lifetime, for the "N finished campaigns" line: a new campaign never hides an
    # earlier finish, and a team with two finishes counts two (V1 review 6089398890).
    finished_campaign_count: int = Field(default=0, ge=0)
    # DP-C3b. The five groups and their sum, for the repositories that have a stored reading.
    counts: CampaignCounts | None = Field(default=None, exclude_if=lambda value: value is None)
    backlog_note: Literal["reading", "no_scope", "partial", "not_found", "too_large", "failed"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    backlog_repositories: list[CampaignBacklogRepository] = Field(
        default_factory=list, exclude_if=lambda value: not value)
    # Closed issues that an unmatched delivery may belong to. They are beside the total, never in it.
    uncertain_closed_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    # #2869. The deliveries of done_count. All three are absent when the view has no repository, never zero.
    delivered_recent: list[CampaignDelivery] | None = Field(default=None, exclude_if=lambda value: value is None)
    delivered_per_hour: CampaignHourlyDeliveries | None = Field(default=None, exclude_if=lambda value: value is None)
    # Absent also without a known campaign start.
    delivered_since_start: CampaignStartDeliveries | None = Field(default=None, exclude_if=lambda value: value is None)


class TeamRequiredCIUnreadable(RequiredCIUnreadableSignal):
    work_item_id: PositiveId
    scope_id: PositiveId
    issue_number: PositiveId


class TeamWaitingInput(FactoryModel):
    slot_id: PositiveId
    reason: Literal["question", "trust", "sign_in", "provider_refusal"]
    label: Literal["Waiting for input", "Blocked: provider refusal"] = "Waiting for input"

    _label_follows_reason = model_validator(mode="before")(classmethod(lambda cls, values: wait_label_from_reason(values)))


TeamSummaryActivityReason = Literal[
    "restart_needed_for_observation", "no_native_event", "completion_unconfirmed",
    "session_identity_unavailable", "native_identity_unavailable", "native_log_unavailable", "native_log_unreadable",
    "binding_changed", "session_mismatch", "observation_unavailable", "history_window_exceeded",
    "no_current_binding", "ambiguous_binding", "duplicate_native_identity",
    "native_event_before_process", "native_event_stale", "native_event_unsupported", "native_history_limit",
    "native_identity_mismatch", "native_progress_without_start", "native_session_ended", "native_wait_unconfirmed",
    "observation_incomplete", "observation_invalid", "provider_unsupported",
]


class TeamSummaryCoverageReason(FactoryModel):
    code: Literal[
        "work_item_limit", "scope_limit", "approval_limit", "native_unknown", "dispatch_incomplete",
        "pause_limit", "human_actions_incomplete", "human_action_invalid", "human_action_limit",
        "progress_missing", "observation_timeout", "observation_failed", "fence_changed",
        "source_changed", "window_expired",
    ]
    source: Literal["native", "dispatch", "pauses", "human_actions", "progress"] | None = None
    slot_id: PositiveId | None = None
    work_item_id: PositiveId | None = None
    activity_reason: TeamSummaryActivityReason | None = None


class MaintainerAttention(FactoryModel):
    kind: Literal["urgent", "rate_limit"]
    key: str


class AgentTeamSummaryResponse(FactoryModel):
    preset_id: PositiveId
    description: str | None
    parent_issue_url: str | None
    supervisor: Literal["none"] = "none"
    supervisor_source: Literal["team", "factory"] | None = None
    supervisor_observation: SupervisorObservation | None = None
    waiting_input: list[TeamWaitingInput] | None = None
    maintainer_attention: list[MaintainerAttention] = Field(default_factory=list, exclude_if=lambda value: not value)
    maintainer_attention_next: str | None = Field(default=None, exclude_if=lambda value: value is None)
    checked_at: Timestamp
    valid_until: Timestamp
    coverage_complete: bool
    coverage_reason: list[TeamSummaryCoverageReason] = Field(default_factory=list)
    hold_code: Literal["hold", "recovery_only", "hold_unavailable"] | None
    attention: list[TeamSummaryAttention]
    required_ci_unreadable: list[TeamRequiredCIUnreadable] = Field(default_factory=list)
    reminder_attention: list[ReminderAttention] = Field(default_factory=list)
    reminder_attention_complete: bool = True
    # Retries that no reminder can report. A separate list: released clients refuse a count below the cap above.
    release_retries: list[ReminderAttention] = Field(default_factory=list)
    human_actions: list[TeamSummaryHumanAction]
    remaining_work: TeamRemainingWork
    next_actors: list[Literal["owner", "leader", "operator", "controller", "reviewer"]]
    next_actor_coverage_complete: bool
    # The first 64 problems, and the number of all. Absent: not read, which never means that there are none.
    dependency_problems: list[DependencyProblem] | None = Field(default=None, exclude_if=lambda value: value is None)
    dependency_problem_count: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    campaign: TeamCampaignSummary
