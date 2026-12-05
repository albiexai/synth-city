import type { TeamCampaignSummary } from "@/types/agentTeams";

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

export function campaignBarLabel(c: TeamCampaignSummary) {
  const known = c.backlog_state === "available";
  const todo = c.queued_count + (c.not_started_count ?? 0);
  const attention = c.attention_count ?? 0;
  const needs = attention > 0 ? `${attention} need attention, ` : "";
  return `${c.done_count} done, ${c.under_way_count} under way, ${needs}${todo} still to do, backlog ${known ? "known" : "unknown"}`;
}

/**
 * A team's progress in words: "9 of 65 done · 4 under way". With a backlog that cannot be read, the total is only the work
 * that Synth City has seen, and the words say so. Unknown is never shown as a count of zero.
 */
export function campaignProgress(c: TeamCampaignSummary) {
  const known = c.done_count + c.under_way_count + (c.attention_count ?? 0) + c.queued_count;
  const backlogUnknown = c.backlog_state !== "available" || c.in_scope_count === null;
  const done = !backlogUnknown ? `${c.done_count} of ${c.in_scope_count ?? (known + (c.not_started_count ?? 0))} done`
    : known > 0 ? `${c.done_count} of ${known} known ${known === 1 ? "item" : "items"} done` : `${c.done_count} done`;
  return { text: `${done} · ${c.under_way_count} under way`, backlogUnknown };
}
