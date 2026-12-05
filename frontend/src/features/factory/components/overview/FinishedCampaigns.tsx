import { Link, useSearchParams } from "react-router-dom";
import type { AgentTeamPreset, AgentTeamSummary } from "@/types/agentTeams";
import { workLink } from "../../filterHelpers";
import { anchor } from "../styles";
import { finishedCampaigns } from "./campaign";

/**
 * The link to a team's finished campaigns (#1415). Work filters one team at a time, so each team with finished campaigns gets
 * its own link, with the page's filters. The Overview and the Teams page row both show it.
 */
export function FinishedCampaigns({ presets, summaries }: { presets: AgentTeamPreset[]; summaries: (AgentTeamSummary | null | undefined)[] }) {
  const [params] = useSearchParams();
  const finished = presets.flatMap((preset, index) => {
    const count = finishedCampaigns(summaries[index]?.campaign);
    if (count === 0) return [];
    const query = new URLSearchParams(params);
    query.set("team_id", String(preset.id));
    return [{ preset, count, href: workLink(query, "finished", "all") }];
  });
  if (finished.length === 0) return null;
  const total = finished.reduce((sum, team) => sum + team.count, 0);
  const label = `${total} finished ${total === 1 ? "campaign" : "campaigns"}`;
  if (finished.length === 1) {
    return (
      <p className="text-sm" data-testid="finished-campaigns">
        <Link className={anchor} to={finished[0].href}>{label} ›</Link>
      </p>
    );
  }
  return (
    <p className="flex flex-wrap gap-x-3 gap-y-1 text-sm" data-testid="finished-campaigns">
      <span>{label}:</span>
      {finished.map(({ preset, href }) => (
        <Link key={preset.id} className={anchor} to={href}>{preset.name} ›</Link>
      ))}
    </p>
  );
}
