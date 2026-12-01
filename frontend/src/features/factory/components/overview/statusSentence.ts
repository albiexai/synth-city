import type { OverviewResponse } from "@/types/factory";

// One sentence that answers "Is anyone watching?". The detail is behind a disclosure.
export function statusSentence(data: OverviewResponse, teams: number | null) {
  const { automation, counts } = data;
  const open = counts.active + counts.review + counts.attention + counts.queued;
  const repos = (n: number) => `${n} ${n === 1 ? "repository" : "repositories"}`;
  if (automation.configured_scopes === 0)
    return { tone: "off", text: "No repositories are set up yet." };
  // With every repository off, nothing is taking in work, so "paused" comes first.
  // The scheduler and recovery-only details stay in the automation details.
  if (automation.enabled_scopes > 0 && automation.runtime.mode === "recovery_only")
    return { tone: "warn", text: "Recovery-only mode. Synth City blocks normal intake." };
  if (automation.enabled_scopes > 0 && automation.runtime.scheduler_state === "stopped")
    return { tone: "warn", text: "The scheduler is stopped. Synth City blocks normal intake." };
  // A paused scope or team is always intake blocked (#1104), and intake_blocked_scopes counts it. So the blocked scopes
  // that are switched on are the blocked ones minus the paused ones, and never more than the scopes that are on.
  const blockedOn = Math.max(0, automation.intake_blocked_scopes - automation.paused_scopes);
  if (automation.enabled_scopes > 0 && blockedOn > 0) {
    const on = automation.enabled_scopes;
    return { tone: "warn", text: `Intake is blocked for ${blockedOn} of ${on} ${on === 1 ? "repository that is" : "repositories that are"} on.` };
  }
  if (automation.enabled_scopes === 0) {
    const all = automation.configured_scopes === 1 ? "The" : "All";
    return {
      tone: "off",
      text: open === 0
        ? `Factory idle and paused. ${all} ${repos(automation.configured_scopes)} ${automation.configured_scopes === 1 ? "is" : "are"} off. Nothing is queued.`
        : `Factory paused. ${all} ${repos(automation.configured_scopes)} ${automation.configured_scopes === 1 ? "is" : "are"} off. ${open} ${open === 1 ? "item is" : "items are"} still open.`,
    };
  }
  return {
    tone: "on",
    text: `Factory running. ${teams === null ? "" : `${teams} ${teams === 1 ? "team" : "teams"} · `}${automation.enabled_scopes} of ${repos(automation.configured_scopes)} on.`,
  };
}
