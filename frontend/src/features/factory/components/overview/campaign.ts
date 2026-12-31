import { formatServerTime, parseServerTime } from "@/lib/serverTime";
import type { TeamCampaignSummary } from "@/types/agentTeams";
import type { WorkCampaign } from "@/types/factory";

/** #1415: a team's Progress card shows while its recorded campaign is active or finishing. A finished campaign has
 * no card. A team without a campaign record shows only while work is under way, queued or needs attention: done
 * work, backlog or planned decisions alone never bring a card back, and "finished" is never inferred from counts. */
export function campaignShown(campaign: TeamCampaignSummary | undefined) {
  if (!campaign) return false;
  if (campaign.campaign_status === "active" || campaign.campaign_status === "finishing") return true;
  if (campaign.campaign_status === "finished") return false;
  // The observed dispatch order is queued work too.
  return campaign.under_way_count + campaign.queued_count + (campaign.attention_count ?? 0) > 0 ||
    (campaign.dispatch_order?.length ?? 0) > 0;
}

/** How many of the team's campaigns have finished: each finish counts, whatever runs now (#1415). */
export function finishedCampaigns(campaign: TeamCampaignSummary | undefined) {
  return campaign?.finished_campaign_count ?? 0;
}

/** The parts of the bar. An older controller, or a count with no repository read, sends no `counts`. */
export function campaignParts(c: TeamCampaignSummary) {
  const counts = c.counts;
  return counts
    ? { done: counts.done, underWay: counts.under_way, attention: counts.attention, todo: counts.held_or_queued + counts.not_started }
    : { done: c.done_count, underWay: c.under_way_count, attention: c.attention_count ?? 0,
      todo: c.queued_count + (c.not_started_count ?? 0) };
}

export function campaignBarLabel(c: TeamCampaignSummary) {
  const { done, underWay, attention, todo } = campaignParts(c);
  const needs = attention > 0 ? `${attention} need attention, ` : "";
  // With a note the words are "count not complete": the note says why, so the backlog is not called unknown (#2683).
  const backlog = c.backlog_state === "available" ? "backlog known" : c.backlog_note ? "count not complete" : "backlog unknown";
  return `${done} done, ${underWay} under way, ${needs}${todo} still to do, ${backlog}`;
}

/** The time of an old reading, with the date when it is not today. */
function readAt(value: string) {
  const today = parseServerTime(value).toDateString() === new Date().toDateString();
  return formatServerTime(value, { ...(today ? {} : { month: "short", day: "numeric" }), hour: "2-digit", minute: "2-digit" });
}

/**
 * #2683: the count and its notes, in the words that the card, the team row and the Work page share. It reads the fields of the
 * team summary or of the Work campaign. Null: the controller sent neither a count nor a note, so the older words stay.
 */
export function campaignCount(c: TeamCampaignSummary | WorkCampaign): string | null {
  const [note, repositories, observed, stale] = "in_scope" in c
    ? [c.note, c.repositories ?? [], c.observed_at, c.repositories?.some((r) => r.stale)]
    : [c.backlog_note, c.backlog_repositories ?? [], c.backlog_observed_at, c.backlog_stale];
  if (note === "reading") return "Reading the backlog";
  if (note === "no_scope") return "No campaign scope set";
  if (note === "not_recorded") return "The backlog of this campaign was not recorded";
  if (note === "too_large") return "This campaign has more than 1,000 issues. The count is not complete";
  const missing = [...new Set(repositories.flatMap((r) => (r.state === "not_found" && r.missing ? [r.missing] : [])))];
  const gone = missing.map((name) => `${name} no longer exists`).join(" · ");
  if (!c.counts) {
    if (gone) return gone.charAt(0).toUpperCase() + gone.slice(1);
    return note ? "The backlog could not be read" : null;
  }
  const old = note === "not_found" || stale;
  // A repository without a stored reading is not in the counts.
  const unread = repositories.filter((r) => r.state !== "read" && !r.observed_at).map((r) => r.repository);
  const uncertain = c.uncertain_closed_count ?? 0;
  let text = `${c.counts.done} of ${c.counts.total} done`;
  if (old && observed) text += `, as of ${readAt(observed)}`;
  if (unread.length) text += `, without ${unread.join(", ")}`;
  // A finished campaign can miss a repository that left the team since: there is no name to give.
  else if (note === "partial") text += ", not all repositories are counted";
  if (gone) text += ` · ${gone}`;
  const theirs = c.counts.with_another_factory ?? 0;
  if (theirs > 0) text += ` · ${theirs} with another factory, not counted`;
  if (uncertain > 0) text += ` · ${uncertain} closed ${uncertain === 1 ? "issue" : "issues"} could not be matched`;
  return text;
}

/**
 * A team's progress in words: "9 of 65 done · 4 under way". With a backlog that cannot be read, the total is only the work
 * that Synth City has seen, and the words say so. Unknown is never shown as a count of zero.
 */
export function campaignProgress(c: TeamCampaignSummary) {
  const count = campaignCount(c);
  if (count !== null) return { text: `${count} · ${c.under_way_count} under way`, backlogUnknown: false };
  const known = c.done_count + c.under_way_count + (c.attention_count ?? 0) + c.queued_count;
  const backlogUnknown = c.backlog_state !== "available" || c.in_scope_count === null;
  const done = !backlogUnknown ? `${c.done_count} of ${c.in_scope_count ?? (known + (c.not_started_count ?? 0))} done`
    : known > 0 ? `${c.done_count} of ${known} known ${known === 1 ? "item" : "items"} done` : `${c.done_count} done`;
  return { text: `${done} · ${c.under_way_count} under way`, backlogUnknown };
}
