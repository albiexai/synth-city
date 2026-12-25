import { Link } from "react-router-dom";
import { NEXT_ACTOR_TEXT } from "@/features/agent-teams/summaryText";
import type { AgentTeamPreset, AgentTeamSummary } from "@/types/agentTeams";
import type { ReadState } from "../../reads";
import { Section } from "../campaign/SectionShell";
import { anchor } from "../styles";
import { campaignCount, campaignProgress, campaignShown } from "./campaign";
import { CampaignBar } from "./CampaignBar";
import { FinishedCampaigns } from "./FinishedCampaigns";
import type { CampaignHealthRead } from "./CampaignProgress";

// #1647 part 2: one compact row for each team. It answers "what is each team doing?" in one line, from the summary reads that
// Needs you makes. Unknown is never shown as zero: a summary that is not read says so.
function Progress({ summary, retrospective }: { summary: AgentTeamSummary; retrospective?: number }) {
  const campaign = summary.campaign;
  // #2683: a team with nothing to select says so here; it is often idle, so this comes before campaignShown.
  if (!campaign || !campaignShown(campaign)) {
    const idle = campaign?.backlog_note === "no_scope" ? campaignCount(campaign) : "No active campaign";
    return <span className="text-sm text-muted-foreground">{idle}</span>;
  }
  const { text, backlogUnknown } = campaignProgress(campaign);
  const closed = campaign.closed_without_delivery_count ?? 0;
  return (
    <div className="min-w-0 space-y-1">
      <p className="text-sm wrap-anywhere">
        {retrospective === undefined ? text : <Link className={anchor} to={`/insights/retrospectives/${retrospective}`}>{text}</Link>}
        {backlogUnknown && <span className="ml-2 rounded border px-2 text-xs font-medium">backlog unknown</span>}
      </p>
      {campaign.selector && <p className="text-xs text-muted-foreground wrap-anywhere">{campaign.selector}</p>}
      <CampaignBar campaign={campaign} />
      {closed > 0 && <p className="text-xs text-muted-foreground">{closed} closed without delivery</p>}
    </div>
  );
}

/** One team's row, a list item in the Overview's list. */
export function TeamRow({ preset, read, health }: {
  preset: AgentTeamPreset; read: ReadState<AgentTeamSummary> | undefined; health?: CampaignHealthRead;
}) {
  const summary = read?.data ?? null;
  const attention = summary?.attention.length ?? 0;
  // A refresh that failed keeps the last good data on screen. The row says so: it does not look current.
  const stale = summary !== null && Boolean(read?.error);
  // The parts wrap by the space the row has, not by the width of the window: the row is also the header of a half-width card.
  return (
    <li className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2 py-3 first:pt-0 last:pb-0">
      <div className="flex min-w-0 max-w-full flex-wrap items-center gap-2">
        <Link className={`${anchor} font-semibold wrap-anywhere`} to={`/teams/${preset.id}`}>{preset.name}</Link>
        <span className={`rounded border px-2 text-xs font-medium ${preset.autonomy_enabled ? "border-success/60 text-success" : "text-muted-foreground"}`}>
          {preset.autonomy_enabled ? "Running" : "Paused"}
        </span>
      </div>
      <div className="min-w-0 flex-1 basis-48">
        {summary ? <Progress summary={summary} retrospective={health?.campaignId} /> : (
          <span className="text-sm text-muted-foreground">{read?.error ? "Could not be read" : "Not read yet"}</span>
        )}
      </div>
      <div className="flex min-w-0 max-w-full flex-wrap items-center gap-2 text-sm">
        {attention > 0 && (
          <span className="rounded-full bg-amber-500 px-2 text-xs font-semibold text-black">{attention} need attention</span>
        )}
        {summary && (
          <span className="text-muted-foreground">
            Next: {summary.next_actors.length ? summary.next_actors.map((actor) => NEXT_ACTOR_TEXT[actor]).join(", ")
              : summary.next_actor_coverage_complete ? "none" : "unknown"}
          </span>
        )}
      </div>
      {summary && !summary.coverage_complete && (
        <p className="basis-full text-xs text-muted-foreground">
          This summary may be incomplete: Synth City did not read every item.
        </p>
      )}
      {stale && (
        <p className="basis-full text-xs text-amber-800 dark:text-amber-300">
          May be out of date: the last refresh of this team failed, so the figures are from an earlier read.
        </p>
      )}
    </li>
  );
}

export function TeamRows({ presets, reads, health }: {
  presets: AgentTeamPreset[];
  reads: ReadState<AgentTeamSummary>[];
  health?: Record<number, CampaignHealthRead>;
}) {
  if (presets.length === 0) return null;
  return (
    <Section id="team-rows-heading" title="Teams at a glance" summary={`${presets.length} ${presets.length === 1 ? "team" : "teams"}`} surface="overview">
      <ul className="divide-y">
        {presets.map((preset, index) => <TeamRow key={preset.id} preset={preset} read={reads[index]} health={health?.[preset.id]} />)}
      </ul>
      <FinishedCampaigns presets={presets} summaries={reads.map((read) => read?.data)} />
    </Section>
  );
}
