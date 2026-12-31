// Generated from accepted P01 schema1; provenance: tests/fixtures/factory/PROVENANCE.md.
import type { AgentStatus } from './agentStatus';
import type { RequiredCIUnreadableSignal } from './agentTeams';
import type { CampaignBacklogRepository, CampaignCounts, CampaignNote } from "./agentTeams";
export type FactoryErrorDetail = {
  code:
    | "invalid_filter"
    | "invalid_cursor"
    | "resource_not_found"
    | "projection_failed";
  message: string;
};

export type FactoryErrorResponse = {
  detail: FactoryErrorDetail;
};

export type AutomationSummary = {
  configured_scopes: number;
  enabled_scopes: number;
  intake_blocked_scopes: number;
  intake_eligible_scopes: number;
  intake_unknown_scopes: number;
  never_polled_scopes: number;
  paused_scopes: number;
  runtime: RuntimeObservation;
  stale_scopes: number;
};

export type FactoryCounts = {
  active: number;
  attention: number;
  finished: number;
  queued: number;
  review: number;
  // #1905: a split parent and a deliberate hold are counted apart from attention. Absent when zero.
  // #1937: so is a deferred item (ended by a milestone move).
  deferred?: number;
  split?: number;
  total: number;
  unknown: number;
  waiting?: number;
};

export type FactoryFilters = {
  provider: string | null;
  scope_id: number | null;
  team_id: number | null;
};

export type RuntimeObservation = {
  mode: "normal" | "recovery_only" | "unknown";
  observed_at: string | null;
  reason_code: string | null;
  scheduler_state: "running" | "stopped" | "unknown";
};

export type OverviewResponse = {
  automation: AutomationSummary;
  counts: FactoryCounts;
  filters: FactoryFilters;
  generated_at: string;
  schema_version: 1;
};

export type GithubIdentity = {
  name: string;
  owner: string;
};

export type IntakeProjection = {
  reason_code: string;
  state: "eligible" | "blocked" | "unknown";
  summary: string;
};

export type OverlapObservation = {
  other_scope_ids: number[];
  state: "none" | "warning" | "unknown";
};

export type PollObservation = {
  freshness: "fresh" | "stale" | "never_polled" | "suspended" | "unknown";
  interval_seconds: number;
  last_polled_at: string | null;
};

export type RepositoryProjection = {
  configured_enabled: boolean;
  github: GithubIdentity;
  intake: IntakeProjection;
  overlap: OverlapObservation;
  poll: PollObservation;
  scope_enabled: boolean;
  scope_id: number;
  team: TeamReference;
  team_automation_enabled: boolean;
};

export type TeamReference = {
  id: number;
  name: string;
};

export type RepositoryDetailResponse = {
  generated_at: string;
  repository: RepositoryProjection;
  schema_version: 1;
};

export type RepositoryListResponse = {
  filters: FactoryFilters;
  generated_at: string;
  has_more: boolean;
  next_cursor: string | null;
  repositories: RepositoryProjection[];
  schema_version: 1;
  total: number;
};

export type ApproverReference = {
  member_id: number | null;
  slot_id: number | null;
  source: "first_enabled_slot" | "explicit_assignment" | "unknown";
};

export type BridgeTarget = {
  member_id: number;
  session_id: number;
  slot_id: number;
  team_id: number;
};

export type FactoryAction = {
  block_code: string | null;
  name:
    | "retry"
    | "resume_attempt"
    | "escalate_attempt"
    | "cancel_continuation_request"
    | "cancel_active_revision"
    | "release_recovery_checkpoint";
  reason: string;
  required_actor: "leader" | "owner" | "operator" | "unknown";
  state: "eligible" | "blocked" | "unknown";
};

export type LaunchPlanHint = {
  slot_id: number;
  team_id: number;
};

export type LinkHints = {
  bridge_target: BridgeTarget | null;
  launch_plan: LaunchPlanHint | null;
  mail: MailHint | null;
};

export type MailHint = {
  member_id: number;
  slot_id: number;
  team_id: number;
};

export type OwnerReference = {
  configured_provider: string | null;
  member_id: number | null;
  name: string;
  provider_label: string | null;
  slot_id: number;
};

export type SafeWorkItem = {
  difficulty_provenance?: {
    difficulty: "low" | "medium" | "high";
    source: "leader" | "director" | "supervisor" | "github";
    actor_reference: string | null;
  };
  active_scope_revision: number;
  active_scope_status: string | null;
  approval_round_count: number;
  attempt_phase: string;
  created_at: string;
  diagnostic_retry_count: number;
  dispatch_status: string;
  github_updated_at: string;
  id: number;
  issue_number: number;
  issue_title: string;
  issue_type: string;
  last_verified_sha: string | null;
  checks_unavailable_since?: string | null;
  checks_unavailable_reason?: RequiredCIUnreadableSignal['reason'] | null;
  required_ci_unreadable?: RequiredCIUnreadableSignal | null;
  pending_approval_kind: string | null;
  pending_approval_status: string | null;
  pr_number: number | null;
  retry_count: number;
  scope_id: number;
  scope_default_effort_limit_minutes?: number | null;
  plan_estimate_minutes?: number | null;
  plan_limit_minutes?: number | null;
  approximate_effort_used_minutes?: number | null;
  approximate_effort_left_minutes?: number | null;
  plan_refusal?: PlanRefusal | null;
  updated_at: string;
};

export type PlanRefusal = {
  code: "plan_estimate_exceeds_limit";
  estimate_minutes: number;
  limit_minutes: number;
  split_suggestion: string;
};

export type SessionAssociation = {
  /** Display facts for the member (#1073). The strict state below stays what it is; these only add evidence. */
  agent_status?: AgentStatus | null;
  bridge_target: BridgeTarget | null;
  observed_provider: string | null;
  state: "bound" | "offline" | "ambiguous" | "unknown";
};

export type WaitingActor = {
  actor: "owner" | "leader" | "operator" | "human" | "ci" | "controller" | "verifier" | "unknown";
  reason_code: string;
  summary: string;
  name?: string | null;
};

export type WorkHeadReview = {
  review_kind: "general" | "security";
  reviewer_member_id: number;
  reviewer_name: string | null;
  verdict: "accepted" | "changes_required";
};

export type WorkPolicy = {
  continuation_enabled: boolean;
  max_approval_rounds: number;
  max_verification_retries: number;
  merge_policy: string;
};

// #1905: what a split parent or a held item shows instead of an attention state.
export type WorkItemDisplayState =
  | { kind: "split"; part_issue_numbers: number[]; merged_count: number; total_count: number; ready_to_end: boolean }
  | { kind: "waiting"; dependency_issue_number: number }
  // The repository is the one that the stored issue URL records. It is null when that URL does not prove the issue.
  | { kind: "deferred"; target_milestone: string | null; repository: GithubIdentity | null };

/** An undone blocker. One that the reader may not see is `hidden` and names nothing. */
export type DependencyBlocker = {
  repository?: string;
  number?: number;
  title?: string;
  url?: string;
  reason: string;
  text: string;
  hidden: boolean;
};

/** #2710: what work waits for, for this reader. `action`: it waits for nothing, but someone must act. */
export type DependencyInfo = {
  state: "held" | "warning" | "action";
  reason: string;
  text: string;
  blockers: DependencyBlocker[];
  cycle?: { text: string; issues: { repository: string; number: number; url: string }[]; hidden: boolean };
  read_at: string | null;
};

/** What someone must do about a dependency. A cycle is one entry. */
export type DependencyProblem = {
  scope_id: number;
  repository: string;
  reason: string;
  issue_numbers: number[];
  work_item_id?: number;
  blocker?: DependencyBlocker;
  text: string;
  action?: "retry" | "add_label" | "change_link";
};

export type WorkProjection = {
  actions: FactoryAction[];
  approver: ApproverReference | null;
  approver_session: SessionAssociation;
  category:
    "queued" | "active" | "review" | "attention" | "split" | "waiting" | "deferred" | "finished" | "unknown";
  // Missing on an older server, and when there is nothing to say.
  dependencies?: DependencyInfo;
  display_state?: WorkItemDisplayState;
  item: SafeWorkItem;
  links: LinkHints;
  owner: OwnerReference | null;
  owner_queue_position?: number;
  policy: WorkPolicy;
  repository: WorkRepository;
  review_facts?: WorkHeadReview[];
  session: SessionAssociation;
  team: TeamReference;
  waiting: WaitingActor | null;
  workspace: WorkspaceAssociation | null;
};

export type WorkRepository = {
  display_name: string;
  github: GithubIdentity;
  scope_id: number;
};

export type WorkspaceAssociation = {
  id: number;
  state: "leased" | "released" | "unknown";
};

export type WorkDetailResponse = {
  generated_at: string;
  schema_version: 1;
  work_item: WorkProjection;
  initial_path_comparison?: {
    head_sha: string;
    base_sha: string;
    in_scope: string[];
    approved_companions: string[];
    outside_scope: string[];
    note: string | null;
  };
};

export type WorkFilters = {
  campaign_id?: number;
  owner_slot_id?: number;
  category:
    | "all"
    | "open"
    | "queued"
    | "active"
    | "review"
    | "attention"
    | "split"
    | "waiting"
    | "finished"
    | "unknown";
  provider: string | null;
  scope_id: number | null;
  team_id: number | null;
};

export type WaitingIssue = {
  issue_number: number;
  milestone: string;
  observed_at: string;
  // A wait without a repository stamp has no issue link.
  repository: WorkRepository | null;
};

export type DeferredIssue = {
  deferred_at: string;
  issue_number: number;
  issue_title: string;
  previous_branch: string | null;
  repository: WorkRepository;
  target_milestone: string | null;
  team: TeamReference;
  work_item_id: number;
};

export type MilestoneStatesResponse = {
  deferred: DeferredIssue[];
  deferred_truncated: boolean;
  filters: WorkFilters;
  generated_at: string;
  schema_version: 1;
  waiting: WaitingIssue[];
  waiting_truncated: boolean;
};

export type WorkNotStartedIssue = {
  issue_number: number;
  title: string;
  repository: GithubIdentity;
  labels: string[];
  reason: "scope_filtered" | "design_label" | "dispatch_label_missing" | "waiting_for_builder" | "ready";
  lanes: string[];
  dependencies?: DependencyInfo;
};

export type WorkCampaign = {
  id: number;
  selector: string;
  in_scope: number | null;
  done: number;
  not_started?: WorkNotStartedIssue[];
  /** As on TeamCampaignSummary; "not_recorded" is a finished campaign with nothing stored to count. */
  counts?: CampaignCounts | null;
  note?: CampaignNote | "not_recorded" | null;
  repositories?: CampaignBacklogRepository[];
  uncertain_closed_count?: number;
  observed_at?: string | null;
};

export type WorkListResponse = {
  campaign?: WorkCampaign;
  counts: FactoryCounts;
  filters: WorkFilters;
  generated_at: string;
  has_more: boolean;
  items: WorkProjection[];
  next_cursor: string | null;
  schema_version: 1;
  total: number;
};

// #1252: the campaigns list (GET /factory/campaigns). A count that is not recorded is null with a reason, never 0.
export type CampaignStatus = "active" | "finishing" | "finished";
// ``coverage``, ``unknown_count`` and ``reasons`` are the snapshot's own: a known value can still be partial.
export type CampaignMeasure = {
  value: number | null;
  reason: string | null;
  coverage?: string | null;
  unknown_count?: number | null;
  reasons?: string[];
};
export type CampaignRepositoryCount = { repo: string; issues: number | null; reason: string | null };
export type CampaignRow = {
  id: number;
  team: TeamReference | null;
  selector: string;
  status: CampaignStatus;
  started_at: string;
  finished_at: string | null;
  merged: CampaignMeasure;
  in_scope: CampaignMeasure;
  repositories: CampaignRepositoryCount[];
  repositories_unknown_reason: string | null;
  // ``as_of`` is the cutoff that the counts describe. ``frozen_at`` is when a frozen version was stored.
  source: { kind: "frozen" | "live"; as_of: string; frozen_at?: string | null } | null;
};
// #1256: GET /factory/campaigns/{id}/health. A number that is not recorded is null with a reason, never 0.
export type HealthCoverage = "full" | "partial" | "unavailable";
export type HealthItemTimeBand = {
  band: string;
  items: number;
  timed: number;
  median_seconds: number | null;
  p85_seconds: number | null;
  small_sample: boolean;
  coverage: string;
  unknown_reasons: string[];
};
export type HealthItemTime = {
  items: number;
  timed: number;
  coverage: string;
  unknown_reasons: string[];
  bands: HealthItemTimeBand[];
};
export type HealthCost = {
  value_usd: number | null;
  coverage: HealthCoverage;
  members_total: number | null;
  members_known: number | null;
  unknown_members: { member: string; reason: string }[];
  prices_as_of: string | null;
  reasons: string[];
  unattributed?: { events: number | null; value_usd: number | null; reasons: string[] };
};
// The snapshot's cost section: the headline plus each member's subtotal. #1565: ``current_session_only`` is true when a
// member's current session was read, whether an amount is known or not.
export type CampaignCost = HealthCost & {
  members?: { slot_id: number; member: string; provider: string; value_usd: number | null; reasons: string[] }[];
  current_session_only?: boolean;
};
export type HealthBottleneckStage = {
  key: string;
  group: "waiting" | "process";
  stage: string;
  actor: string;
  credited_seconds: number;
  share: number;
  items: number;
  median_seconds: number;
  small_sample: boolean;
  coverage: HealthCoverage;
  queue_unknown_share?: number | null; // #1906: the free-builder wait's unknown queue time, as a share of the queue
};
export type HealthBottleneckWindow = {
  window: "whole_campaign" | "last_four_hours";
  label: string;
  started_at: string;
  as_of: string;
  coverage: HealthCoverage;
  unknown_reasons: string[];
  items: number | null;
  credited_seconds: number | null;
  state: "ranked" | "below_thresholds" | "unknown";
  stages: HealthBottleneckStage[];
  largest_observed: HealthBottleneckStage | null;
};
export type CampaignHealthResponse = {
  schema_version: 1;
  campaign_id: number;
  source: "live" | "frozen" | "building" | "unavailable";
  as_of: string | null;
  item_time: HealthItemTime | null;
  item_time_reason: string | null;
  cost: HealthCost;
  bottleneck: HealthBottleneckWindow | null;
  bottleneck_reason: string | null;
  actor_labels?: Record<string, string>; // #1565: the snapshot's names of its member actors
};
// #1253 piece 1: GET /factory/campaigns/{id}/snapshot. A number that is not recorded is null with reasons, never 0.
// The page reads only the sections that it shows. ``cost`` is optional: the cost headline (#1488) adds it.
export type SnapshotMetric = {
  name: string;
  counting_unit: string;
  value: number | null;
  sample_count: number;
  unknown_count: number;
  excluded_count?: number;
  unknown_reasons: string[];
  source: string;
  coverage: string;
};
export type SnapshotRecordedCoverage = { measure: string; started_at: string | null; covered: boolean; reason: string | null };
export type SnapshotFriction = {
  hand_merges: SnapshotMetric;
  decision_waits: SnapshotMetric;
  decision_wait_seconds: SnapshotMetric;
  decision_wait_median_seconds?: SnapshotMetric | null; // #1565; absent before v4.4.1
  decision_wait_longest_seconds?: SnapshotMetric | null;
  outside_merges?: { artifact: string; merged_by: string | null; merged_by_type: string | null }[];
  rate_limited_time?: SnapshotMetric;
  agent_errors?: SnapshotMetric;
};
export type SnapshotCheckIdentity = {
  repository: string;
  app_id: number | null;
  app_slug: string | null;
  check_name: string;
};
export type SnapshotCheckMeasure = SnapshotCheckIdentity & {
  workflow_path?: string | null; // #1565: its runs' workflow file; absent before v4.4.1
  median_seconds: SnapshotMetric;
  p85_seconds: SnapshotMetric;
  queue_seconds: SnapshotMetric;
  runner_seconds: SnapshotMetric;
};
export type SnapshotCheckOutcome = SnapshotCheckIdentity & {
  reruns: SnapshotMetric;
  flaky_heads: SnapshotMetric;
};
export type SnapshotCI = {
  observed_checks: SnapshotMetric;
  required_checks: SnapshotCheckMeasure[];
  non_required_checks: SnapshotCheckMeasure[];
  check_outcomes: SnapshotCheckOutcome[];
  slowest_required_check: SnapshotCheckMeasure | null;
  item_time_share: SnapshotMetric;
  queue_under_load: {
    quiet_queue_seconds: SnapshotMetric;
    loaded_queue_seconds: SnapshotMetric;
  };
  suite_growth?: CampaignSuiteGrowth | null; // #1580: only a frozen or recomputed snapshot measures it
};
// #1580 part 4a: the growth of each repository's test suites from the campaign start to its end.
export type SuiteCountUnit = "test_cases" | "test_definitions";
export type SuiteCount = { value: number; unit: SuiteCountUnit; source: "report" | "check_output" | "source"; sha: string };
// #1889: the CI time of a suite job in the first or the last two days of the campaign. Only runs with tests count.
export type RuntimeSummary = { median_seconds: number | null; p85_seconds: number | null; n: number; unknown: number };
export type SuiteGrowth = {
  name: string;
  workflow: string;
  job: string;
  required: boolean;
  start: SuiteCount | null;
  end: SuiteCount | null;
  change: number | null;
  change_percent: number | null;
  first_two_days?: RuntimeSummary; // absent in a snapshot from before #1859 part 4b
  last_two_days?: RuntimeSummary;
};
export type SuiteGrowthTotal = {
  unit: SuiteCountUnit;
  start: number | null;
  end: number | null;
  change: number | null;
  change_percent: number | null;
  known_suites: number;
  expected_suites: number;
};
export type PullGrowth = { url: string; net_tests: number };
export type PullGrowthSummary = {
  unit: SuiteCountUnit;
  bands: Record<string, number> | null;
  median: number | null;
  top: PullGrowth[];
  known_pulls: number;
  expected_pulls: number;
  net_tests_per_100_lines?: number | null;
  pulls_with_changed_lines?: number; // the pull requests that have both a count and their changed lines
};
export type RepositoryGrowth = {
  repository: string;
  suites: SuiteGrowth[];
  size: SuiteGrowthTotal[];
  pulls: PullGrowthSummary[];
  daily?: SuiteDay[];
  unknown_reasons: string[];
};
// #1924: one UTC day of the campaign: the size of the suites and the slowest required suite's CI time that day.
export type SlowestSuite = { repository: string; suite: string; median_seconds: number; n: number };
export type SuiteDay = {
  date: string;
  size: { unit: SuiteCountUnit; value: number | null; known_suites: number; expected_suites: number }[];
  suite_counts?: Record<string, SuiteCount | null> | null;
  slowest_required_suite: SlowestSuite | null;
  known_required_suites: number;
  expected_required_suites: number;
};
export type CampaignSuiteGrowth = {
  repositories: RepositoryGrowth[];
  size: SuiteGrowthTotal[];
  pulls: PullGrowthSummary[];
  daily?: SuiteDay[]; // absent in a snapshot from before the daily series was recorded
  expected_repositories: number;
  repositories_with_counts: number;
  unknown_reasons: string[];
};
export type TimeWentGroup = "waiting" | "process" | "active";
export type TimeWentStage = {
  group: TimeWentGroup;
  stage: string;
  actor: string;
  share_seconds: number;
  attempts: number;
  coverage: HealthCoverage;
};
export type SnapshotTimeWent = {
  items: number;
  attempts: number;
  unknown_items: number;
  total_seconds: number | null;
  groups: Partial<Record<TimeWentGroup, number | null>>;
  group_coverage?: Partial<Record<TimeWentGroup, HealthCoverage>>;
  unaccounted_seconds: number | null;
  unaccounted_by_reason?: Record<string, number> | null; // #1564: sums to unaccounted_seconds; absent before v16
  stages: TimeWentStage[];
  changes_required?: number | null; // #1565: changes-required review verdicts in the attempts; absent before v4.4.1
  coverage: HealthCoverage;
  unknown_reasons: string[];
};
export type SnapshotMarkerSide = { items: number; median_seconds: number | null; small_sample: boolean };
// #1565: a changed field's recorded values. ``recorded`` is false when the ledger did not keep them (free text).
export type SnapshotFieldValue = boolean | number | string | string[] | null;
export type SnapshotFieldChange = { field: string; before: SnapshotFieldValue; after: SnapshotFieldValue; recorded: boolean };
// #1570: a ranked stage's wait, or the CI share, on one side of a change marker. Absent before v19.
export type SnapshotMarkerStageSide = {
  items: number; median_seconds: number | null; coverage: HealthCoverage; unknown_reasons?: string[];
};
export type SnapshotMarkerStage = {
  stage: string; // review, required_check, decision or rework
  before: SnapshotMarkerStageSide;
  after: SnapshotMarkerStageSide;
  changed: boolean; // moved by at least 20% and 5 minutes
  mapped: boolean; // a changed field is about this stage
  shown: boolean; // changed or mapped; every stage stays in the data
};
export type SnapshotMarkerShareSide = { items: number; share: number | null; coverage: HealthCoverage; unknown_reasons?: string[] };
// #1565: an operator pause of the team (autonomy off, or the dispatch limit at 0), from start to end (null: still paused).
export type SnapshotPausedSpan = { field: string; source: string; start: string; end: string | null };
// #1852: the queue's time by why it waited; unknown is never counted as either side of the limit. Absent before v18.
export type SnapshotQueueSplit = {
  at_limit_seconds: number; below_limit_seconds: number; paused_seconds: number; unknown_seconds: number;
  unknown_reasons: string[];
};
// #1569: from admission to each member's first dispatch, outside item time.
export type SnapshotQueueMeasure = {
  items: number; median_seconds: number | null; p85_seconds: number | null; small_sample: boolean;
  open: number; unknown: number; coverage: HealthCoverage; unknown_reasons: string[]; basis?: string;
  split?: SnapshotQueueSplit | null;
};
export type SnapshotFlow = {
  merges: number;
  unknown_merges: number;
  weeks: { week_start: string; merges: number; partial: boolean }[];
  days?: { day: string; merges: number; partial: boolean }[]; // #1565: per UTC day; absent before v4.4.1
  paused?: SnapshotPausedSpan[];
  markers: {
    at: string;
    source: string;
    fields: string[];
    changes?: SnapshotFieldChange[];
    before: SnapshotMarkerSide;
    after: SnapshotMarkerSide;
    straddling: number;
    unknown: number;
    stages?: SnapshotMarkerStage[]; // #1570: absent before v19
    ci_share?: { before: SnapshotMarkerShareSide; after: SnapshotMarkerShareSide } | null; // #1570
  }[];
  marker_coverage: string;
  marker_limits?: string[]; // #1570: the comparison's disclosed limits; absent before v19
  queued?: SnapshotQueueMeasure | null; // #1569: the backlog queue before each first dispatch; absent before v17
  coverage: string;
  unknown_reasons: string[];
};
export type CampaignLessons = {
  changes: SnapshotFlow["markers"] | null;
  change_coverage: string;
  timing_coverage: string;
  timing_unknown_reasons: string[];
  unacted_suggestions: { id: number; text: string }[];
  views: {
    request_id: number;
    role: "leader" | "supervisor" | "verifier";
    agent_label: string;
    status: "received" | "not_received";
    body: string | null;
  }[];
};
export type SnapshotSizeMeasure = {
  items: number;
  median: number | null;
  largest: number | null;
  unknown: number;
  coverage: string;
  unknown_reasons: string[];
};
export type SnapshotSize = {
  prs_merged: number | null;
  prs_coverage: string;
  unknown_prs: number;
  lines: SnapshotSizeMeasure;
  files: SnapshotSizeMeasure;
  pull_line_sizes?: {
    artifact: string;
    all_lines: number | null;
    counted_lines: number | null;
    excluded_lines: number | null;
    filtered: boolean;
    reason: string | null;
  }[] | null;
  team_size: number | null;
  team_size_basis?: string;
  model_changes: number | null;
  harness_changes?: number | null;
  member_changes: number | null;
  changes_reason: string | null;
  mail_messages: number | null;
  mail_by_role: { role: string; messages: number }[];
  mail_scope?: string;
  mail_excludes?: string;
  coverage: string;
  unknown_reasons: string[];
};
export type SnapshotRepositoryBottleneck = {
  state: HealthBottleneckWindow["state"];
  coverage: HealthCoverage;
  sample_count: number | null;
  stage: HealthBottleneckStage | null;
  unknown_reasons: string[];
};
// Older snapshots may provide only the legacy count and completeness fields.
export type SnapshotRepositoryRow = {
  repo: string;
  issues?: number | null;
  complete?: boolean;
  reason?: string | null;
  issue_count?: SnapshotMetric | null;
  merged?: SnapshotMetric | null;
  item_time?: SnapshotMetric | null;
  ci_share?: SnapshotMetric | null;
  top_bottleneck?: SnapshotRepositoryBottleneck | null;
};
export type SnapshotReviewRound = "0" | "1" | "2" | "3+";
export type SnapshotReviewBand = "0-100" | "101-400" | "over-400" | "unknown";
export type SnapshotReviewStats = {
  items: number;
  unknown_items?: number;
  rounds: Record<SnapshotReviewRound, number>;
  median_rounds: number | null;
  first_pass_accepted: number;
  first_pass_rate: number | null;
  causes: { cause: string | null; count: number }[];
};
export type SnapshotReviews = {
  overall: SnapshotReviewStats;
  by_size: (SnapshotReviewStats & { band: SnapshotReviewBand })[];
  coverage: string;
  unknown_reasons: string[];
};

export type CampaignSnapshot = {
  repositories?: SnapshotRepositoryRow[];
  campaign_id: number;
  started_at: string;
  as_of: string;
  calculation_version?: string;
  metrics: SnapshotMetric[];
  recorded_coverage: SnapshotRecordedCoverage[];
  item_time: HealthItemTime | null;
  time_went?: SnapshotTimeWent | null;
  friction: SnapshotFriction | null;
  ci?: SnapshotCI | null;
  cost?: CampaignCost | null;
  bottlenecks?: CampaignBottlenecksSection | null;
  flow?: SnapshotFlow | null;
  size?: SnapshotSize | null;
  reviews?: SnapshotReviews | null;
  lessons?: CampaignLessons | null;
  design_reviews?: CampaignDesignReview[] | null;
  design_review_notes?: CampaignDesignNote[] | null;
  actor_labels?: Record<string, string>; // #1565: "member:57" -> its slot's display name; absent before v4.4.1
};
// #1257: the ranking in two labelled windows. The page of #1493 shows the whole-campaign one.
export type CampaignBottlenecksSection = {
  whole_campaign: HealthBottleneckWindow;
  last_four_hours: HealthBottleneckWindow;
  minimum_share: number;
  minimum_items: number;
  new_since_last_visit: boolean | null;
};
// #1502: the Director-only finish preview and its result. Open issues are frozen as open when the campaign finishes.
// #1541: #1530's read-only finishing status, set only for a finishing campaign's campaign-wide read.
export type CampaignFinishingView = {
  role: "leader" | "supervisor" | "verifier";
  name: string;
  answered: boolean;
  status?: "pending" | "answered" | "superseded";
};
export type CampaignFinishingStatus = { snapshot_taken_at: string; deadline_at: string; views: CampaignFinishingView[] };
/** `other_factory` (#2901): only in the finish preview, for an issue that another factory has. */
export type CampaignOpenIssue = { repo: string; issue_number: number; title: string; state: string; other_factory?: true };
export type CampaignDesignFinding = {
  id: number;
  element: string;
  detail: string;
  kind: "differs" | "missing";
  severity: "minor" | "major" | "blocking";
  followup_issue_number: number | null;
  accepted_at: string | null;
  acceptance_reason: string | null;
};
export type CampaignDesignReview = {
  id: number;
  repo_owner: string;
  repo_name: string;
  source_issue_number: number;
  verdict: "matches" | "differs" | "missing";
  reviewed_head_sha: string;
  evidence: Array<{ kind: "screenshot" | "output"; url: string; viewport: number | null }>;
  findings: CampaignDesignFinding[];
};
export type CampaignDesignBlocker = {
  repo: string;
  source_issue_number: number | null;
  reason: "design_evidence_unavailable" | "design_delivery_pending" | "design_verdict_required"
    | "design_followup_unlinked" | "design_followup_open" | "design_followup_unavailable";
  finding: CampaignDesignFinding | null;
  delivery?: { scope_id: number; source_issue_number: number; feature_digest: string };
};
export type CampaignDesignNote = {
  repo: string;
  issue_number: number;
  kind: "closed_without_reference" | "delivery_accepted";
  acceptance_reason: string | null;
};
export type CampaignFinishState = {
  campaign_id: number;
  status: CampaignStatus;
  open_issues: CampaignOpenIssue[];
  design_blockers?: CampaignDesignBlocker[];
  design_review_notes?: CampaignDesignNote[];
  staged_snapshot_id: number | null;
};
export type CampaignPageResponse = {
  schema_version: 1;
  // #1501: true only while the campaign is active and every member issue is merged, closed, deferred or superseded.
  ready_to_finish?: boolean | null;
  finishing?: CampaignFinishingStatus | null;
  campaign: {
    id: number;
    selector: string;
    status: CampaignStatus;
    started_at: string;
    finished_at: string | null;
    team: TeamReference | null;
  };
  // #1254: what the read covers. ``team_wide`` lists the field paths that a repository read does not split.
  scope?: { kind: "campaign" | "repository"; repository: string | null; team_wide: string[] };
  source: "live" | "frozen" | "building" | "unavailable";
  frozen_at: string | null;
  snapshot_version?: number | null;
  snapshot: CampaignSnapshot | null;
  reason: string | null;
};
// #1260: one ask of an agent about a campaign, from GET agent-teams/campaigns/{id}/asks. ``stale`` is null when it is unknown.
export type CampaignPaceFigure = {
  path: string;
  value: number | string;
  unit: string;
  coverage: string;
  sample_count: number | null;
  /** #2037: the short label from the catalog; the path when the catalog does not know it. */
  label?: string;
};

export type CampaignPaceSummary = {
  snapshot_version_id: number;
  snapshot_version: number;
  author_role: "leader" | "supervisor";
  author_label: string;
  findings: { title: string; figures: CampaignPaceFigure[]; reading: string; links: string[] }[];
  created_at: string;
  stale: boolean;
};

export type CampaignPaceRead = {
  status: "not_requested" | "due" | "no_author" | "open" | "answered" | "closed";
  author_role: "leader" | "supervisor" | null;
  pace_summary: CampaignPaceSummary | null;
};

export type CampaignAsk = {
  id: number;
  campaign_id: number;
  role: "leader" | "supervisor" | "verifier";
  agent_key: string;
  agent_label: string;
  // "superseded": the finish or the freeze closed the request without a reply. A reply that came later is still in ``reply``.
  status: "open" | "answered" | "superseded";
  kind?: "director" | "finish"; // #1575: a finish request is one of the campaign's finish run
  role_question?: string | null; // #1575: the standard question that the request stored; null for an older format
  director_question: string | null;
  created_at: string;
  referenced_version_id: number;
  referenced_version: number;
  page_link: string;
  calculation_version: string;
  version_changed: boolean | null;
  stale: boolean | null;
  metrics_unchanged: boolean | null; // detail only: it never changes ``stale``
  state: "known" | "unknown";
  unknown_reason: string | null;
  reply: { id: number; body: string; created_at: string; snapshot_version_id: number } | null;
  lesson: { id: number; text: string; created_at: string; snapshot_version_id: number } | null;
};
export type CampaignListResponse = {
  schema_version: 1;
  generated_at: string;
  campaigns: CampaignRow[];
  startable_teams: { id: number; name: string }[];
  total: number;
  counts: { live: number; finished: number };
  hidden_unknown_repositories: number;
  finished_before_recording: number;
  recording_began_at: string | null;
  has_more: boolean;
  next_cursor: string | null;
};

// #2714: the chain of a campaign (GET /factory/campaigns/{id}/chain). Only the fields that the web app reads.
export type ChainState =
  "delivered" | "under_way" | "ready" | "blocked" | "label_missing" | "needs_attention" | "with_another_factory";

export type ChainIssue = { issue_number: number; title: string; url: string; state: ChainState };

/** An issue with a place in the graph. */
export type ChainStation = ChainIssue & {
  states: ChainState[];
  column: number;
  lane: string;
  row: number;
  owner: string | null;
  delivery_note?: "closed_without_delivery";
  pull?: { number: number; url: string; state: "open" | "merged" };
  /** Ids of the outside blockers that hold this issue. */
  outside: string[];
  /** What it waits for, as this reader may see it. */
  dependencies?: { blockers: { hidden: boolean; reason: string; text: string; url?: string }[] };
};

/** An undone blocker from outside the campaign. A hidden one names nothing. */
export type ChainOutside = {
  id: string;
  hidden: boolean;
  repository?: string;
  issue_number?: number;
  title?: string;
  url?: string;
  reason: string;
  holds: number[];
};

export type ChainProblem = {
  reason: "cycle" | "links_unread" | "blocker_unknown" | "blocker_cancelled";
  text: string;
  issue_numbers: number[];
  /** A cancelled blocker. One that the reader may not see has no address. */
  blocker?: { url?: string };
};

export type CampaignChainResponse = {
  repositories: { scope_id: number; repository: string }[];
  /** Null: the team has several repositories and none is chosen. */
  scope_id: number | null;
  note: CampaignNote | "not_recorded" | null;
  /** Null: nothing has been read, so the lists say nothing. */
  observed_at: string | null;
  lanes: string[];
  stations: ChainStation[];
  /** From the blocker to the issue that waits. */
  links: { from: number; to: number; longest: boolean }[];
  outside: ChainOutside[];
  longest: { issue_numbers: number[]; length: number; incomplete: boolean };
  problems: ChainProblem[];
  unplaced: ChainIssue[];
};
