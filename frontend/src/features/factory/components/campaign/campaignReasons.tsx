// What a reason code means to a person. Unknown is never shown as zero. The campaign views share this one list, so a
// code that one of them can show reads the same on all of them (#1663).
const REASONS: Record<string, string> = {
  cost_not_recorded: "the cost is not recorded yet",
  cost_section_invalid: "the recorded cost could not be read",
  no_snapshot: "no snapshot recorded",
  snapshot_invalid: "the stored snapshot cannot be read",
  snapshot_without_item_time: "the snapshot has no item time",
  snapshot_without_bottlenecks: "the snapshot has no ranking",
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
};

// eslint-disable-next-line react-refresh/only-export-components
export const reasonText = (reason: string) => REASONS[reason] ?? reason.replaceAll("_", " ");

// #1565: each reason once. A snapshot from before 4.4.1 can repeat one that two recorders both report.
// eslint-disable-next-line react-refresh/only-export-components
export const reasonsText = (reasons: string[]) =>
  reasons.length ? [...new Set(reasons.map(reasonText))].join(", ") : "not recorded";

export function Unknown({ reasons }: { reasons: string[] }) {
  return (
    <span className="text-muted-foreground">
      <em>unknown</em> · {reasonsText(reasons)}
    </span>
  );
}
