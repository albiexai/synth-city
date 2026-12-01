// What a reason code means to a person. Unknown is never shown as zero. The campaign views share this one list, so a
// code that one of them can show reads the same on all of them (#1663).
const REASONS: Record<string, string> = {
  cost_not_recorded: "the cost is not recorded yet",
  cost_section_invalid: "the recorded cost could not be read",
  no_snapshot: "no snapshot recorded",
  snapshot_invalid: "the stored snapshot cannot be read",
  snapshot_without_item_time: "the snapshot has no item time",
  snapshot_without_bottlenecks: "the snapshot has no ranking",
  snapshot_without_size: "the snapshot has no size measures",
  snapshot_without_flow: "the snapshot has no flow measures",
  snapshot_without_ci: "the snapshot has no CI measures",
  snapshot_without_friction: "the snapshot has no friction measures",
  snapshot_without_repository_counts: "the snapshot has no repository counts",
  no_timed_items: "no item has a recorded time",
  no_attempts_in_window: "no work in the window",
  actor_unavailable: "the actor is not known",
  harness_not_read: "its harness is not read yet",
  current_session_only: "current sessions only",
  agent_user_unavailable: "the agents' OS account is unavailable",
  unattributed_workspace_shared: "another team shares the workspace",
  before_recording: "ran before recording began",
  recording_not_installed: "recording is not installed",
  not_read_yet: "not read yet",
  incomplete_read: "could not be read",
  repository_added_after_snapshot: "added after the last count",
  no_repositories_watched: "the team watched no repositories",
  membership_read_after_cutoff: "read after the cutoff",
  departure_after_cutoff: "a departure after the cutoff",
  delivery_after_cutoff: "a delivery after the cutoff",
  delivery_history_missing: "delivery history missing",
  delivery_identity_unknown: "delivery identity unknown",
  // The codes that the snapshot, cost and list services write (#1803). Each one reads as a sentence part, not a code.
  ambiguous_tracking: "more than one work item tracks one issue at once, so its time is not counted",
  item_lifetime_changed_during_read: "an item changed while it was read",
  no_attempt_recorded: "no attempt is recorded for the item",
  no_forward_coverage_marker: "no marker shows when recording began",
  dispatch_before_instrumentation: "an earlier dispatch may be missing",
  conclusion_or_order_not_recorded: "a check run has no recorded conclusion, or the order of its runs is unclear",
  merge_time_not_recorded: "the merge time is not recorded",
  membership_unavailable: "the issues in scope could not be read",
  rate_limit_history_incomplete: "the rate limit history is incomplete",
  slot_history_not_recorded: "slot changes are not recorded yet",
  no_observations: "nothing was observed",
  change_comparison_not_recorded: "no before-and-after comparison is recorded",
  binding_unverified: "the member's session could not be verified",
  competing_binding: "more than one member claims the same session",
  no_native_session: "no usage log was found for this session",
  session_files_ambiguous: "more than one file matches the session",
  session_mismatch: "the session log does not match the member's session or workspace",
  no_members: "the team has no members",
  team_retired: "the team is no longer the one that ran this campaign",
};

// eslint-disable-next-line react-refresh/only-export-components
export const reasonText = (reason: string) => REASONS[reason] ?? reason.replaceAll("_", " ");

// #1565: each reason once. A snapshot from before 4.4.1 can repeat one that two recorders both report.
// eslint-disable-next-line react-refresh/only-export-components
export const reasonsText = (reasons: string[]) =>
  reasons.length ? [...new Set(reasons.map(reasonText))].join(", ") : "not recorded";

/** "unknown" is a dashed chip and its reason is visible text beside it, never a hover text (#1803). Dashed means nothing is known. */
export function Unknown({ reasons }: { reasons: string[] }) {
  return (
    <span className="text-muted-foreground">
      <em className="rounded border border-dashed px-1.5 text-xs not-italic">unknown</em> · {reasonsText(reasons)}
    </span>
  );
}
