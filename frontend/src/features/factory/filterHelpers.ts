import type { WorkItemDisplayState } from "@/types/factory";

export const categories = {
  all: "All work",
  queued: "Queued",
  active: "In progress",
  review: "Needs review",
  attention: "Needs attention",
  split: "Split",
  waiting: "Waiting",
  deferred: "Deferred",
  finished: "Finished",
  unknown: "Unknown",
};
// The plain word for the state of one work item. Merged work reads "Merged".
export function stateLabel(work: {
  category: keyof typeof categories;
  display_state?: WorkItemDisplayState;
  item: { dispatch_status: string };
}) {
  const state = work.display_state;
  if (state?.kind === "split") {
    return `Split into ${state.total_count} ${state.total_count === 1 ? "part" : "parts"} · ${state.merged_count} merged`;
  }
  if (state?.kind === "waiting") return `Waiting for #${state.dependency_issue_number}`;
  if (state?.kind === "deferred") return `Moved to ${state.target_milestone ?? "another milestone"}`;
  return work.item.dispatch_status === "merged"
    ? "Merged"
    : categories[work.category];
}
export const harnesses = {
  "claude-code": "Claude Code",
  "codex-cli": "Codex CLI",
  "copilot-cli": "Copilot CLI",
  "opencode-cli": "OpenCode",
  "pi-cli": "Pi",
  "muse-cli": "Muse Code",
  "antigravity-cli": "Antigravity CLI",
  "omp-cli": "oh-my-pi",
};
export const isCampaignId = (value: string | null): value is string =>
  value !== null && /^[1-9]\d{0,15}$/.test(value);

export function factoryQuery(params: URLSearchParams, category = false) {
  const result = new URLSearchParams();
  for (const key of [
    "team_id",
    "scope_id",
    "provider",
    ...(category ? ["category", "owner_slot_id"] : []),
  ]) {
    const value = params.get(key);
    if (value) result.set(key, value);
  }
  const campaign = params.get("campaign_id");
  if (category && isCampaignId(campaign)) result.set("campaign_id", campaign);
  if (category && params.get("dependency") === "true") result.set("dependency", "true");
  return result.toString();
}
export function workLink(params: URLSearchParams, category?: string, campaign?: number | "all") {
  const next = new URLSearchParams(factoryQuery(params));
  if (category) next.set("category", category);
  if (campaign !== undefined) next.set("campaign_id", String(campaign));
  return next.size ? `/work?${next}` : "/work";
}

// The plain state of a watched repository: On, Off or Needs attention. The
// reason is the one line that Albiex Synth City gives for the intake state.
export function repositoryState(r: {
  configured_enabled: boolean;
  team_automation_enabled: boolean;
  intake: { state: string; summary: string };
}): { label: "On" | "Off" | "Needs attention"; reason: string } {
  if (!r.configured_enabled || !r.team_automation_enabled)
    return { label: "Off", reason: r.intake.summary };
  if (r.intake.state === "eligible") return { label: "On", reason: r.intake.summary };
  return { label: "Needs attention", reason: r.intake.summary };
}
