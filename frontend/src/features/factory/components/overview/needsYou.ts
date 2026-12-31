import { ACTION_TEXT, ATTENTION_TEXT, escalationReasonLabel } from "@/features/agent-teams/summaryText";
import { parseReminders, reminderAge, reminderSentence } from "@/features/agent-teams/reminderText";
import { waitingText } from "@/features/agent-teams/supervisorText";
import type { AgentTeamPreset, AgentTeamSummary } from "@/types/agentTeams";

export interface NeedsYouRow {
  key: string;
  title: string;
  detail: string;
  team: string;
  href: string;
  cta: string;
  /** For how many things the row stands. */
  count?: number;
}

// Each row is one thing that a team summary reports as waiting for the Director.
// The Overview adds no action of its own.
export function needsYouRows(
  presets: AgentTeamPreset[],
  summaries: (AgentTeamSummary | null)[],
  liveCampaigns?: ReadonlyMap<number, number>,
  filter = "", // the repository and harness that the summaries were read with
  pageContext?: { teamId: string | null; maintainerTeam: string | null },
): NeedsYouRow[] {
  const rows: NeedsYouRow[] = [];
  presets.forEach((preset, index) => {
    const summary = summaries[index];
    if (!summary) return;
    const campaign = liveCampaigns?.get(preset.id);
    const team = `team_id=${preset.id}`;
    const context = campaign === undefined ? "" : `?${team}&campaign_id=${campaign}`;
    const work = (id?: number | null) => id ? `/work/${id}${context}` : `/work${context || `?${team}`}`;
    const actions = summary.human_actions.filter(
      (action) => action.state === "requested" || action.state === "context_pending",
    );
    for (const action of actions) {
      const reason = action.kind === "inspect_attempt" && action.escalation_reason
        ? escalationReasonLabel(action.escalation_reason)
        : null;
      const status = reason ?? (action.state === "context_pending" ? "details pending" : null);
      rows.push({
        key: `${preset.id}-action-${action.kind}-${action.scope_id}-${action.issue_number}`,
        title: `${ACTION_TEXT[action.kind]}${action.pull_request_number ? ` #${action.pull_request_number}` : ""}`,
        detail: `on #${action.issue_number}${status ? ` · ${status}` : ""}`,
        team: preset.name,
        href: work(action.work_item_id),
        cta: `Open #${action.issue_number}`,
      });
    }
    for (const item of summary.attention) {
      if (!item.issue_number) continue;
      // An action for the same issue is already a row above: one row for each issue and reason.
      if (actions.some((action) => action.issue_number === item.issue_number)) continue;
      if (!["attempt_stopped", "recovery_decision", "human_review"].includes(item.code)) continue;
      rows.push({
        key: `${preset.id}-attention-${item.code}-${item.work_item_id ?? item.issue_number}`,
        title: ATTENTION_TEXT[item.code],
        detail: `on #${item.issue_number}`,
        team: preset.name,
        href: work(item.work_item_id),
        cta: `Open #${item.issue_number}`,
      });
    }
    // A member waits at an interactive screen. Only the fixed reason is shown.
    const names = Object.fromEntries(preset.slots.map((slot) => [slot.id, slot.display_name]));
    for (const entry of summary.waiting_input ?? []) {
      rows.push({
        key: `${preset.id}-waiting-${entry.slot_id}`,
        title: "Waiting for input",
        detail: waitingText(entry, names),
        team: preset.name,
        href: "/agent-bridge",
        cta: "Open live sessions",
      });
    }
    for (const notice of summary.maintainer_attention ?? []) {
      rows.push({
        key: `${preset.id}-maintainer-${notice.kind}-${notice.key}`,
        title: notice.kind === "urgent" ? "Urgent maintainer message unread" : "Maintainer message rate limit reached",
        detail: notice.kind === "urgent" ? "Unread for at least 30 minutes" : "A message was refused",
        team: preset.name,
        href: `/teams/${preset.id}`,
        cta: "Open the team",
      });
    }
    const onLaterPage = String(preset.id) === pageContext?.maintainerTeam;
    for (const cursor of [summary.maintainer_attention_next, onLaterPage ? "" : undefined]) {
      if (cursor === undefined) continue;
      const page = new URLSearchParams(filter);
      if (pageContext?.teamId) page.set("team_id", pageContext.teamId);
      if (cursor) {
        page.set("maintainer_team", String(preset.id));
        page.set("maintainer_after", cursor);
      }
      rows.push({
        key: `${preset.id}-maintainer-page-${cursor}`,
        title: cursor ? "More overdue urgent messages" : "First page of overdue urgent messages",
        detail: "Maintainer messages",
        team: preset.name,
        href: `/?${page}`,
        cta: cursor ? "Next urgent page" : "First urgent page",
        count: 0,
      });
    }
    const overdue = summary.supervisor_observation?.attention;
    if (overdue) {
      rows.push({
        key: `${preset.id}-supervisor`,
        title: overdue,
        detail: `supervisor is ${summary.supervisor_observation!.status}`,
        team: preset.name,
        href: `/teams/${preset.id}`,
        cta: "Open the team",
      });
    }
    // One row for each unanswered-reminder signal. The wire is parsed defensively.
    for (const row of [...parseReminders(summary.reminder_attention), ...parseReminders(summary.release_retries)]) {
      rows.push({
        key: `${preset.id}-reminder-${row.kind}-${row.workItemId ?? row.issueNumbers.join("-")}`,
        title: reminderSentence(row),
        detail: `${row.count === 0 ? "no reminder was sent" : `reminder ${Math.min(row.count, row.cap)} of ${row.cap}`}${row.elapsedSeconds !== null ? ` · waiting ${reminderAge(row.elapsedSeconds)}` : ""}`,
        team: preset.name,
        href: row.kind === "workspace_release" && row.workItemId ? work(row.workItemId) : `/teams/${preset.id}`,
        cta: row.kind === "workspace_release" && row.issueNumber ? `Open #${row.issueNumber}` : "Open the team",
      });
    }
    for (const item of summary.required_ci_unreadable ?? []) {
      rows.push({
        key: `${preset.id}-ci-${item.work_item_id}`,
        title: item.label,
        detail: `on #${item.issue_number} · check GitHub access`,
        team: preset.name,
        href: work(item.work_item_id),
        cta: `Open #${item.issue_number}`,
      });
    }
    const problems = summary.dependency_problems ?? [];
    problems.forEach((problem, index) => {
      const [first] = problem.issue_numbers;
      const onGithub = !problem.work_item_id;
      rows.push({
        // Two hidden blockers of one issue look the same, so the place in the list is part of the key.
        key: `${preset.id}-dependency-${problem.scope_id}-${problem.reason}-${first}-${index}`,
        title: problem.text,
        detail: `on ${problem.issue_numbers.map((number) => `#${number}`).join(", ")}`,
        team: preset.name,
        href: onGithub ? `https://github.com/${problem.repository}/issues/${first}` : work(problem.work_item_id),
        cta: `Open #${first}${onGithub ? " on GitHub" : ""}`,
      });
    });
    const more = (summary.dependency_problem_count ?? 0) - problems.length;
    if (more > 0) {
      rows.push({
        key: `${preset.id}-dependency-more`,
        title: `And ${more} more`,
        detail: "dependency problems",
        team: preset.name,
        // All time: the summary counts work outside the campaign too.
        href: `/work?${team}${filter && `&${filter}`}&campaign_id=all&category=all&dependency=true`,
        cta: "Open Work",
        count: more,
      });
    }
  });
  return rows;
}
