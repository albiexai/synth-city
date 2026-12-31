import type { AgentProviderId } from './providers'
import type { AgentStatus } from './agentStatus'
import type { DependencyProblem } from './factory'

export type AgentTeamProvider = AgentProviderId
export type AgentTeamLaunchAction = 'reuse' | 'adopt' | 'spawn' | 'skip' | 'blocked'
export type AgentTeamLaunchStatus =
  | 'ready'
  | 'blocked'
  | 'skipped'
  | 'skipped_disabled'
  | 'reused'
  | 'spawned'
  | 'pending_registration'
  | 'failed'
  | 'blocked_provider_unavailable'
  | 'blocked_agent_mail_not_configured'
  | 'blocked_opencode_version_unsupported'

export interface SlotLaunchOptions {
  model?: string
  profile?: string
  profile_v2?: string
  sandbox?: string
  approval_policy?: string
  search?: boolean
  no_alt_screen?: boolean
  dangerously_bypass_approvals_and_sandbox?: boolean
  use_last?: boolean
  session_id?: string
  platform?: 'anthropic' | 'bedrock' | string
  aws_region?: string
  aws_profile?: string
  bedrock_model?: string
  agent?: string
  context_tier?: string
  reasoning_effort?: string
  plan?: boolean
  remote?: boolean
  allow_all?: boolean
  no_ask_user?: boolean
  skip_permissions?: boolean
  prompt?: string
  [key: string]: unknown
}

export type CapabilityTier = 'low' | 'medium' | 'high'

export interface AgentTeamSlot {
  id: number
  preset_id: number
  position: number
  display_name: string
  provider: AgentTeamProvider | string
  repo_id: string
  repo_path: string
  repo_name: string
  role?: string | null
  charter?: string | null
  ui_color?: string | null
  bootstrap_prompt?: string | null
  controlled_language_enabled?: boolean
  launch_mode: string
  launch_options: SlotLaunchOptions
  area_labels?: string[] | null
  expertise?: string | null
  capability_tier?: CapabilityTier | null
  warnings?: string[]
  workspace_trust_status?: 'pending' | 'ready' | 'failed' | null
  /** Why the last start ended at once; absent when there is nothing to say. */
  last_start_notice?: string
  enabled: boolean
  created_at: string
  updated_at: string
}

export interface AgentTeamPreset {
  id: number
  name: string
  description?: string | null
  parent_issue_url?: string | null
  created_by?: string | null
  created_at: string
  updated_at: string
  autonomy_enabled: boolean
  dispatch_paused?: boolean
  dispatch_pause_reason?: string | null
  dispatch_paused_by?: string | null
  leader_slot_id?: number | null
  slots: AgentTeamSlot[]
}

export type TeamSummaryAttentionCode =
  | 'attempt_stopped' | 'recovery_decision' | 'human_review' | 'owner_stalled'
  | 'observation_pause' | 'hold' | 'recovery_only' | 'hold_unavailable' | 'team_idle'
  | 'unanswered_request' | 'unanswered_request_incomplete' | 'milestone_routing_conflict'

// Why the unanswered-request view is not complete (#752). A fixed word, never free text.
export type UnansweredRequestReason =
  | 'candidate_limit' | 'native_unknown' | 'ambiguous_legacy_request' | 'reply_scan_limit' | 'entry_limit'
  | 'stall_timeout' | 'inputs_changing' | 'fence_changed'

export interface TeamSummaryAttention {
  code: TeamSummaryAttentionCode
  reason?: 'plan_unacknowledged' | null
  work_item_id?: number | null
  scope_id?: number | null
  issue_number?: number | null
  pause_id?: number | null
  observed_at?: string | null
  resume_deadline?: string | null
  last_actor?: string | null
  last_progress_at?: string | null
  request_id?: number | null
  requester?: string | null
  recipient?: string | null
  unanswered_seconds?: number | null
  coverage_reason?: UnansweredRequestReason | null
  omitted_count?: number | null
}

export interface TeamSummaryHumanAction {
  scope_id: number
  issue_number: number
  work_item_id?: number | null
  kind: 'review_pr' | 'merge_pr' | 'inspect_attempt' | 'inspect_checkpoint' | 'milestone_acceptance'
    | 'pilot_decision' | 'scope_clarification' | 'provide_evidence'
  state: 'requested' | 'context_pending' | 'waiting_for_prerequisites' | 'historical' | 'resolved'
    | 'head_changed' | 'pr_unavailable' | 'pr_identity_unavailable'
  source: 'leader' | 'dispatch' | 'unknown'
  assessment_current: boolean
  pull_request_number?: number | null
  escalation_reason?: string | null
}

export interface RequiredCIUnreadableSignal {
  code: 'required_ci_unreadable'
  label: 'Required CI cannot be read'
  since: string
  reason: 'permission_missing' | 'workflow_missing' | 'api_error' | 'unknown'
  next_steps: string[]
}

export interface TeamRequiredCIUnreadable extends RequiredCIUnreadableSignal {
  work_item_id: number
  scope_id: number
  issue_number: number
}

export interface TeamRemainingWork {
  state: 'known' | 'unknown'
  unfinished_items: number
  reported_items: number
  effort_low_minutes?: number | null
  effort_high_minutes?: number | null
  confidence: 'unknown' | 'low' | 'medium' | 'high'
  reason: 'complete' | 'report_unknown' | 'observation_incomplete' | 'context_changed'
}

export interface CampaignDoneItem { title: string; merged_at: string | null }
export interface CampaignUnderWayItem {
  title: string
  owner_short_name: string | null
  state_phrase: 'building it' | 'reviewing it' | 'waiting for checks' | 'waiting for you'
}
export interface CampaignDecision { text: string; state: 'later' | 'now' | 'done' }

// The exact count (#2621): the five groups of the repositories that are read, and why they may not be the whole truth.
export interface CampaignCounts {
  done: number
  under_way: number
  attention: number
  held_or_queued: number
  not_started: number
  total: number
  /** Issues that another factory has, beside the total (#2901). Absent: none. */
  with_another_factory?: number
}
export type CampaignNote = 'reading' | 'no_scope' | 'partial' | 'not_found' | 'too_large' | 'failed'
export interface CampaignBacklogRepository {
  scope_id: number
  repository: string
  state: 'read' | 'unread' | 'not_found' | 'too_large'
  missing?: string | null
  observed_at?: string | null
  stale?: boolean
}

// The progress of one team's campaign (#548, #587). Counts come from the server.
export interface TeamCampaignSummary {
  /** The open campaign's ID and selector. Older responses omit these fields. */
  campaign_id?: number | null
  selector?: string | null
  backlog_state: 'available' | 'backlog unavailable'
  backlog_observed_at?: string | null
  backlog_stale?: boolean
  /** Older controllers omit these four fields. */
  counts?: CampaignCounts | null
  backlog_note?: CampaignNote | null
  backlog_repositories?: CampaignBacklogRepository[]
  uncertain_closed_count?: number
  done_count: number
  in_scope_count?: number | null
  closed_without_delivery_count?: number | null
  /** The part of done_count merged into a branch other than the scope's base (#1106). */
  done_on_other_branch_count?: number
  latest_done: CampaignDoneItem[]
  under_way_count: number
  /** Escalated or failed items; older responses omit it (#1129). */
  attention_count?: number
  under_way: CampaignUnderWayItem[]
  queued_count: number
  queued: { title: string }[]
  dispatch_order?: { title: string; scope_id: number; repository: string; issue_number: number; priority: number | null; dispatch_position: number }[]
  not_started_count: number | null
  not_started_groups: { area: string; count: number }[]
  decisions_ahead: CampaignDecision[]
  /** The team's recorded campaign: open, else finished; null without a record. Older responses omit it (#1415). */
  campaign_status?: 'active' | 'finishing' | 'finished' | null
  /** Every recorded finish in the team's current lifetime, for the finished-campaigns line (#1415). */
  finished_campaign_count?: number
}

// The status that the controller derives from the clock and the stored promise (#549).
export interface SupervisorAddress {
  actor_id: number
  address: string
  display_name?: string | null
}

// PUT agent-teams/presets/{id}/supervisor. The actor id is always sent: null removes the supervisor.
// Left out, the grace is unchanged; null returns it to the default; a number sets it.
export interface SupervisorBindingUpdate {
  actor_id: number | null
  grace_seconds?: number | null
  // The binding version that the operator reviewed. The server refuses the write (409) when the binding has changed since.
  expected_binding_version?: number
  // The team context key that the operator reviewed. It comes with the version: a numeric team id can be reused, a key is not.
  expected_team_context_key?: string
}

export interface SupervisorObservation {
  status: 'none' | 'healthy' | 'late' | 'absent'
  actor_id: number | null
  address?: SupervisorAddress | null
  // Counts the binding writes of the team. Missing on an older server.
  binding_version?: number
  // The active context key of the team: it names the team lifetime. Missing on an older server; null means the team has none yet.
  team_context_key?: string | null
  checked_at: string | null
  next_check_at: string | null
  grace_seconds: number
  note: string | null
  attention: 'Supervisor check-in overdue' | null
  team_idle?: { work_item_id: number; scope_id: number; issue_number: number; last_actor: string; last_progress_at: string }[]
  // Explicit requests that an idle member has not answered (#752). Absent on an older server.
  unanswered_requests?: UnansweredRequestView | null
}

export interface UnansweredRequestItem {
  request_id: number
  kind: 'context_request' | 'handoff'
  requester: string
  recipient: string
  requested_at: string
  unanswered_seconds: number
  threshold_seconds: number
  text: string
}

export interface UnansweredRequestView {
  items: UnansweredRequestItem[]
  complete: boolean
  reason: UnansweredRequestReason | null
  omitted_count: number
}

// A member waits at an interactive screen, or is blocked by a provider refusal. Only the fixed reason is on the wire.
export interface TeamWaitingInput {
  slot_id: number
  reason: 'question' | 'trust' | 'sign_in' | 'provider_refusal'
  label: 'Waiting for input' | 'Blocked: provider refusal'
}

// One unanswered-reminder signal (#528). Read it through parseReminders: the wire is not trusted.
export interface ReminderAttention {
  kind: 'workspace_release' | 'backlog_reconcile'
  scope_id: number
  work_item_id?: number | null
  issue_number?: number | null
  issue_numbers?: number[]
  owner_slot_id?: number | null
  owner_name?: string | null
  reminder_count: number
  reminder_cap: number
  waiting_since?: string | null
  elapsed_seconds?: number | null
  notification_budget_resets_at?: string | null
  retries_by_itself?: boolean
}

export interface TeamSummaryCoverageReason {
  code:
    | 'work_item_limit' | 'scope_limit' | 'approval_limit' | 'native_unknown' | 'dispatch_incomplete'
    | 'pause_limit' | 'human_actions_incomplete' | 'human_action_invalid' | 'human_action_limit'
    | 'progress_missing' | 'observation_timeout' | 'observation_failed' | 'fence_changed'
    | 'source_changed' | 'window_expired'
  source?: 'native' | 'dispatch' | 'pauses' | 'human_actions' | 'progress' | null
  slot_id?: number | null
  work_item_id?: number | null
  activity_reason?:
    | 'restart_needed_for_observation' | 'no_native_event' | 'completion_unconfirmed'
    | 'session_identity_unavailable' | 'native_identity_unavailable' | 'native_log_unavailable'
    | 'native_log_unreadable' | 'binding_changed' | 'session_mismatch' | 'observation_unavailable'
    | 'history_window_exceeded' | 'no_current_binding' | 'ambiguous_binding' | 'duplicate_native_identity'
    | 'native_event_before_process' | 'native_event_stale' | 'native_event_unsupported' | 'native_history_limit'
    | 'native_identity_mismatch' | 'native_progress_without_start' | 'native_session_ended' | 'native_wait_unconfirmed'
    | 'observation_incomplete' | 'observation_invalid' | 'provider_unsupported' | null
}

// GET agent-teams/presets/{id}/summary. A display-only read: it grants no action.
export interface AgentTeamSummary {
  maintainer_attention?: { kind: 'urgent' | 'rate_limit'; key: string }[]
  maintainer_attention_next?: string
  preset_id: number
  description: string | null
  parent_issue_url: string | null
  supervisor: 'none'
  supervisor_source?: 'team' | 'factory' | null
  // Missing on an older server. Null means Albiex Synth City could not read it.
  supervisor_observation?: SupervisorObservation | null
  waiting_input?: TeamWaitingInput[] | null
  // Missing on an older server. A row that cannot be read is ignored.
  reminder_attention?: ReminderAttention[]
  reminder_attention_complete?: boolean
  release_retries?: ReminderAttention[]
  checked_at: string
  valid_until: string
  coverage_complete: boolean
  coverage_reason?: TeamSummaryCoverageReason[]
  hold_code: 'hold' | 'recovery_only' | 'hold_unavailable' | null
  attention: TeamSummaryAttention[]
  required_ci_unreadable?: TeamRequiredCIUnreadable[]
  // Missing on an older server, and when they could not be read. The list has the first 64, the count has all.
  dependency_problems?: DependencyProblem[]
  dependency_problem_count?: number
  human_actions: TeamSummaryHumanAction[]
  remaining_work: TeamRemainingWork
  next_actors: ('owner' | 'leader' | 'operator' | 'controller' | 'reviewer')[]
  next_actor_coverage_complete: boolean
  campaign?: TeamCampaignSummary
}

export interface AgentTeamPresetListResponse {
  presets: AgentTeamPreset[]
}

export interface AgentTeamSlotInput {
  display_name: string
  provider: AgentTeamProvider | string
  repo_path: string
  role?: string | null
  charter?: string | null
  ui_color?: string | null
  bootstrap_prompt?: string | null
  controlled_language_enabled?: boolean
  launch_mode?: string
  launch_options?: SlotLaunchOptions
  area_labels?: string[] | null
  expertise?: string | null
  capability_tier?: CapabilityTier | null
  enabled?: boolean
  position?: number | null
}

// Every input field can change. A slot's position never clears, so it cannot be null here.
export interface AgentTeamSlotUpdate extends Omit<Partial<AgentTeamSlotInput>, 'position'> {
  position?: number
}

export interface AgentTeamPresetInput {
  name: string
  description?: string | null
  created_by?: string | null
  autonomy_enabled?: false
  slots?: AgentTeamSlotInput[]
}

export interface TeamWorkSettings {
  mail_request_unanswered_seconds: number | null
  github_team_idle_timeout_seconds: number | null
  github_publish_summaries_enabled: boolean | null
  github_owner_idle_timeout_seconds: number | null
  github_nudge_grace_seconds: number | null
  wake_followup_enabled: boolean | null
  wake_followup_delay_seconds: number | null
}

export interface AgentTeamPresetUpdate extends Partial<TeamWorkSettings> {
  name?: string
  description?: string | null
  autonomy_enabled?: boolean
}

export interface AgentTeamCreateFromMailRequest {
  name: string
  description?: string | null
  member_ids?: number[] | null
  include_offline?: boolean
}

export interface AgentTeamCreateFromBridgeRequest {
  name: string
  description?: string | null
}

export interface AgentTeamLaunchRequest {
  requested_by?: string | null
  slot_ids?: number[] | null
  reuse_existing?: boolean
  adopt_unbound_sessions?: boolean
  include_disabled?: boolean
  confirm_plan_hash?: string | null
  skip_plan_confirmation?: boolean
  repo_path_override?: string | null
  slot_prompt_overrides?: Record<number, string> | null
}

export type TeamGithubMergePolicy = 'human' | 'auto'

/** One CI check that a merge needs. The identity is the name and the app together (#1345). */
export interface DeliveryRequiredCheck { name: string; app_slug: string }
/** The delivery policy of a repository. The server replaces the whole policy on every save. */
export interface DeliveryPolicy {
  required_checks: DeliveryRequiredCheck[]
  owner_contact: 'reports' | 'native'
  owner_idle_seconds: number | null
  owner_nudge_grace_seconds: number | null
  owner_observation_wait_seconds: number | null
  owner_observation_resume_seconds: number
  accepted_base_update: 'disabled' | 'fast_forward' | 'merge'
  broad_checks: 'local' | 'hosted'
  checkpoint_delay_report_seconds: number | null
  caller_inventory_required: boolean
  regression_proof_required: boolean
}
export interface DeliveryPolicyUpdate { expected_revision: number; policy: DeliveryPolicy; reason: string }
export interface DeliveryPolicyEvent {
  id: number
  scope_id: number
  work_item_id: number | null
  revision: number
  policy: DeliveryPolicy
  reason: string | null
  actor: string | null
  created_at: string
}
export interface DeliveryPolicyHistoryResponse { events: DeliveryPolicyEvent[] }

export interface TeamGithubScopeSafetyBounds {
  continuation_allowed_reasons?: string[] | null
  verifier_roles?: string[] | null
  max_scope_amendments?: number
  max_scope_amendment_requests?: number
  max_amendment_added_paths?: number
  max_companion_paths?: number
}

export type RepositoryTestDetector =
  | 'pytest' | 'unittest' | 'javascript' | 'playwright' | 'google_test' | 'catch2'
  | 'check' | 'go' | 'rust' | 'junit' | 'xunit' | 'regex'

export interface RepositoryTestSuite {
  name: string
  workflow: string
  job: string
  report_glob?: string | null
  artifact_glob?: string | null
  source_globs?: string[]
  detector?: RepositoryTestDetector | null
  source_regex?: string | null
}

export interface RepositoryDesignReviewSettings {
  reference_heading: string
  reference_label: string | null
  preview_command: string | null
  seed_command: string | null
  viewports: number[]
}

export const DEFAULT_REPOSITORY_DESIGN_REVIEW: RepositoryDesignReviewSettings = {
  reference_heading: 'Design',
  reference_label: null,
  preview_command: null,
  seed_command: null,
  viewports: [1440, 390],
}

export interface TeamGithubScope extends TeamGithubScopeSafetyBounds {
  test_suites?: RepositoryTestSuite[]
  review_causes?: string[]
  design_review?: RepositoryDesignReviewSettings
  size_exclusion_globs?: string[]
  other_ready_labels?: string[]
  id: number
  preset_id: number
  repo_owner: string
  repo_name: string
  repo_path: string
  dispatch_label: string
  design_label: string
  merge_policy: TeamGithubMergePolicy | string
  github_auth_mode: 'unknown' | 'ambient' | 'app' | string
  github_auth_configured: boolean
  github_poll_token_configured: boolean
  max_approval_rounds: number
  max_concurrent_dispatched: number
  max_verification_retries: number
  max_review_rounds?: number | null
  max_auto_merges_per_day: number
  auto_merges_last_24h?: number | null
  base_ref: string
  builds_out_of_tree: boolean
  build_dir_template?: string | null
  build_command_hint?: string | null
  max_build_parallelism: number
  continuation_enabled: boolean
  max_continuation_revisions: number
  max_continuation_failed_heads: number
  max_failed_heads_per_revision: number
  max_scope_paths: number
  max_scope_commands: number
  review_hold_label?: string | null
  max_item_effort_minutes?: number
  max_plan_estimate_minutes?: number
  initial_paths_required?: boolean
  delivery_policy?: DeliveryPolicy
  delivery_policy_revision?: number
  enabled: boolean
  last_polled_at?: string | null
  created_at: string
  updated_at: string
}

export interface TeamGithubScopeInput {
  test_suites?: RepositoryTestSuite[]
  review_causes?: string[] | null
  design_review?: RepositoryDesignReviewSettings
  size_exclusion_globs?: string[]
  other_ready_labels?: string[]
  repo_owner: string
  repo_name: string
  repo_path: string
  dispatch_label?: string
  design_label?: string
  merge_policy?: TeamGithubMergePolicy
  max_approval_rounds?: number
  max_concurrent_dispatched?: number
  max_verification_retries?: number
  max_review_rounds?: number | null
  max_auto_merges_per_day?: number
  initial_paths_required?: boolean
  base_ref?: string
  github_auth_mode?: 'unknown' | 'ambient' | 'app'
  builds_out_of_tree?: boolean
  build_dir_template?: string
  build_command_hint?: string | null
  max_build_parallelism?: number
  enabled?: boolean
}

export interface TeamGithubScopeUpdate extends TeamGithubScopeSafetyBounds, Partial<TeamGithubScopeInput> {
  // null clears the hold label; an empty string is invalid.
  review_hold_label?: string | null
  max_item_effort_minutes?: number
  confirm?: string
  reason?: string
}

export interface ScopeSettingDefinition { type?: string; minimum?: number; maximum?: number; default?: unknown; choices?: string[]; default_head_roles?: string[] }
export interface ScopeSettingChange { before: unknown; after: unknown }
export interface ScopeSettingsHistoryEntry {
  event_id: number
  occurred_at: string
  actor_kind: string
  actor_reference: string | null
  via: string | null
  reason: string | null
  changes: Record<string, ScopeSettingChange>
  redacted_fields: string[]
}
export interface ScopeSettingsResponse {
  definitions: Record<string, ScopeSettingDefinition>
  required: string[]
  history: ScopeSettingsHistoryEntry[]
  next_before_id: number | null
}

export interface TeamWorkSettingsResponse {
  overrides: TeamWorkSettings
  defaults: TeamWorkSettings
  history: ScopeSettingsHistoryEntry[]
  next_before_id: number | null
}

export interface TeamGithubScopeListResponse {
  scopes: TeamGithubScope[]
}

export interface TeamGithubContinuationPolicyUpdate {
  continuation_enabled: boolean
  max_continuation_revisions: number
  max_continuation_failed_heads: number
  max_failed_heads_per_revision: number
  max_scope_paths: number
  max_scope_commands: number
}

export type GithubApprovalRequestStatus = 'pending' | 'approved' | 'rejected' | 'superseded' | 'expired' | string

export interface GithubApprovalRequest {
  id: number
  work_item_id: number
  request_kind: 'initial_plan' | 'continuation' | string
  dispatch_nonce: string
  approval_round: number
  owner_member_id: number
  leader_member_id: number
  request_message_id?: number | null
  decision_message_id?: number | null
  scope_revision_id?: number | null
  status: GithubApprovalRequestStatus
  reason?: string | null
  created_at: string
  decided_at?: string | null
  superseded_at?: string | null
}

export type GithubAttemptPhase = 'implementation' | 'diagnostic' | string
export type GithubScopeRevisionStatus =
  | 'proposed'
  | 'approved'
  | 'active'
  | 'submitted'
  | 'completed'
  | 'rejected'
  | 'superseded'
  | 'expired'
  | 'exhausted'
  | string

export interface GithubScopeRevision {
  id: number
  work_item_id: number
  dispatch_nonce: string
  dispatch_generation?: string | null
  revision: number
  owner_slot_id: number
  owner_member_id: number
  phase: GithubAttemptPhase
  execution_target: string
  summary: string
  allowed_paths: string[]
  allowed_actions: string[]
  allowed_commands: string[]
  prohibited_actions: string[]
  /** #1185: true only while the revision is active or submitted. */
  prohibitions_in_force?: boolean
  tool_fallbacks: Record<string, unknown>
  baseline_head_sha: string
  baseline_tree_sha: string
  originating_escalation_reason: string
  expected_workspace_id: number
  max_failed_heads: number
  failed_head_count: number
  last_failed_head_sha?: string | null
  status: GithubScopeRevisionStatus
  recovery_checkpoint_stage?: string | null
  approval_request_id?: number | null
  delivery_message_id?: number | null
  approved_at?: string | null
  delivered_at?: string | null
  acknowledged_at?: string | null
  last_delivery_attempt_at?: string | null
  delivery_attempt_count: number
  last_ack_nudge_at?: string | null
  result_summary?: string | null
  evidence?: Record<string, unknown> | null
  submitted_head_sha?: string | null
  submitted_at?: string | null
  completed_at?: string | null
  cancelled_at?: string | null
  cancellation_reason?: string | null
  expires_at?: string | null
  created_at: string
  approval_request?: GithubApprovalRequest | null
}

export interface AgentActivityObservation {
  slot_id: number
  state: 'working' | 'idle' | 'stopped' | 'unknown'
  reason: string
  observed_at: string | null
  agent_status?: AgentStatus | null
}

export interface AgentTeamActivityResponse {
  preset_id: number
  checked_at: string
  valid_until: string
  slots: AgentActivityObservation[]
}

export interface GithubWorkItem {
  id: number
  scope_id: number
  repo_owner: string
  repo_name: string
  issue_number: number
  issue_title: string
  issue_url: string
  github_updated_at: string
  issue_type: 'code' | 'design' | string
  dispatch_status: string
  pending_reason?: string | null
  launch_id?: number | null
  owner_slot_id?: number | null
  routing_method?: string | null
  handoff_state?: string | null
  handoff_target_slot_id?: number | null
  handoff_queued_at?: string | null
  handoff_expires_at?: string | null
  approval_round_count: number
  dispatch_nonce?: string | null
  dispatch_generation?: string | null
  ack_evidence_message_id?: number | null
  dispatch_head_ref?: string | null
  pr_number?: number | null
  retry_count: number
  last_verified_sha?: string | null
  retry_requested_at?: string | null
  escalation_reason?: string | null
  status_note?: string | null
  checks_unavailable_since?: string | null
  checks_unavailable_reason?: RequiredCIUnreadableSignal['reason'] | null
  required_ci_unreadable?: RequiredCIUnreadableSignal | null
  auto_merged_at?: string | null
  active_scope_revision: number
  active_scope_summary?: string | null
  active_scope_status?: string | null
  pending_approval_request_id?: number | null
  pending_approval_kind?: string | null
  pending_approval_status?: string | null
  recovery_checkpoint_stage?: string | null
  attempt_phase: GithubAttemptPhase
  diagnostic_retry_count: number
  diagnostic_last_verified_sha?: string | null
  revision_failed_head_count?: number | null
  revision_failed_head_budget?: number | null
  revision_approved_at?: string | null
  revision_delivered_at?: string | null
  revision_acknowledged_at?: string | null
  continuation_block_code?: string | null
  retry_allowed: boolean
  retry_block_code?: string | null
  continuation_nudged_at?: string | null
  continuation_activated_at?: string | null
  workspace_path?: string | null
  created_at: string
  updated_at: string
}

export interface GithubWorkItemListResponse {
  items: GithubWorkItem[]
  total?: number | null
}

export interface GithubWorkspace {
  id: number
  scope_id: number
  path: string
  kind: string
  lease_state: string
  leased_item_id?: number | null
  leased_at?: string | null
  enabled: boolean
  provision_error?: string | null
}

export interface GithubRecoveryGate {
  active: boolean
  scope_id?: number
  work_item_id?: number
  pr_number?: number
  identity_matches?: boolean
  scheduler_running?: boolean
  job_scheduled?: boolean
}

export interface AgentTeamLaunchPlanItem {
  slot_id: number
  slot_name: string
  provider: string
  repo_id: string
  repo_path: string
  repo_name: string
  action: AgentTeamLaunchAction
  status: string
  reasons: string[]
  matching_session?: Record<string, unknown> | null
  block_code?: string | null
  warnings?: string[]
  model?: string | null
  reasoning_effort?: string | null
}

export interface AgentTeamLaunchPlan {
  preset_id: number
  preset_name: string
  plan_hash: string
  generated_at: string
  can_launch: boolean
  /** A problem of the host holds new work (#3705). The launch can go on. An older factory does not send it. */
  host_warning?: string | null
  items: AgentTeamLaunchPlanItem[]
  reuse_count: number
  adopt_count: number
  spawn_count: number
  skipped_count: number
  blocked_count: number
}

export interface AgentTeamLaunchResultItem {
  slot_id: number
  slot_name: string
  action: AgentTeamLaunchAction
  status: AgentTeamLaunchStatus
  provider: string
  repo_path: string
  session_name?: string | null
  tmux_target?: string | null
  agent_mail_member_id?: number | null
  message?: string | null
  block_code?: string | null
  error?: string | null
  warnings?: string[]
  workspace_trust_changed?: boolean
}

export interface AgentTeamLaunchResult {
  launch_id: number
  preset_id: number
  preset_name: string
  plan_hash: string
  status: string
  launched_at: string
  completed_at: string
  items: AgentTeamLaunchResultItem[]
}
