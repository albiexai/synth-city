import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { formatServerTime, parseServerTime } from "@/lib/serverTime";
import type { CampaignChainResponse } from "@/types/factory";
import type { FilterOption } from "../../filterOptions";
import { NameSelect } from "../../filters";
import { useObservation } from "../../reads";
import { WORK_FILTER_CHANGE } from "../../rememberedWorkFilters";
import { ReadStatus } from "../ReadStatus";
import { ChainGraph } from "./ChainGraph";
import { ChainProblems } from "./ChainProblems";
import { ChainStrip } from "./ChainStrip";

const notes: Record<NonNullable<CampaignChainResponse["note"]>, string> = {
  reading: "Reading the backlog",
  no_scope: "No campaign scope set",
  not_recorded: "The backlog of this campaign was not recorded",
  too_large: "This campaign has more than 1,000 issues. The chain is not complete",
  failed: "The backlog could not be read",
  partial: "Not all repositories of this campaign are read",
  not_found: "The label or milestone of this campaign was not found",
};

/** The time of the reading, in the form of #2683. The response does not say whether a reading is stale. */
function readAt(value: string) {
  const today = parseServerTime(value).toDateString() === new Date().toDateString();
  return formatServerTime(value, { ...(today ? {} : { month: "short", day: "numeric" }), hour: "2-digit", minute: "2-digit" });
}

export function ChainView({ params, teams, teamId, campaignId, noCampaign }: {
  params: URLSearchParams;
  teams: FilterOption[];
  teamId: string | undefined;
  campaignId: string | null;
  noCampaign: boolean;
}) {
  const [, setParams] = useSearchParams();
  const scopeId = params.get("scope_id");
  const chain = useObservation<CampaignChainResponse>(
    campaignId ? `factory/campaigns/${campaignId}/chain${scopeId ? `?scope_id=${scopeId}` : ""}` : null,
  );
  const choose = (name: "team_id" | "scope_id", value: string) => {
    const next = new URLSearchParams(params);
    next.delete("cursor");
    // The repository and the campaign belong to the earlier team.
    if (name === "team_id") {
      next.delete("scope_id");
      next.delete("campaign_id");
    }
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next, { state: WORK_FILTER_CHANGE });
  };
  const data = chain.data;
  const choosing = data && data.scope_id === null && data.repositories.length > 1;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3">
        {teams.length > 1 && (
          <NameSelect label="Team" all="Choose a team" options={teams} value={teamId ?? ""}
            onChange={(value) => choose("team_id", value)} />
        )}
        {data && !choosing && data.repositories.length > 1 && (
          <NameSelect label="Repository" all="Choose a repository" value={String(data.scope_id ?? "")}
            options={data.repositories.map((each) => ({ value: String(each.scope_id), label: each.repository }))}
            onChange={(value) => choose("scope_id", value)} />
        )}
      </div>
      {!teamId && !campaignId && teams.length > 1 && <p className="text-sm">Choose a team to see its chain.</p>}
      {noCampaign && (
        <section className="rounded-lg border bg-card p-6 text-center text-sm">
          <p className="font-semibold">This team has no campaign.</p>
          <p className="text-muted-foreground">A campaign selects the issues that the chain shows.</p>
        </section>
      )}
      {campaignId && <ReadStatus state={chain} />}
      {data?.note && <p role="status" className="text-sm text-muted-foreground">{notes[data.note]}</p>}
      {data?.observed_at && <p className="text-xs text-muted-foreground">Backlog as of {readAt(data.observed_at)}</p>}
      {choosing && (
        <section className="space-y-2 rounded-lg border bg-card p-6 text-center text-sm">
          <p className="font-semibold">This team works in {data.repositories.length} repositories.</p>
          <p className="text-muted-foreground">A chain shows one repository. Choose one.</p>
          <div className="flex flex-wrap justify-center gap-2">
            {data.repositories.map((each) => (
              <Button key={each.scope_id} type="button" variant="outline" className="h-auto whitespace-normal break-all"
                onClick={() => choose("scope_id", String(each.scope_id))}>
                {each.repository}
              </Button>
            ))}
          </div>
        </section>
      )}
      {data && !choosing && !data.observed_at && !data.note && (
        <p className="text-sm">No reading of this repository is available.</p>
      )}
      {data && !choosing && data.observed_at && (
        data.stations.length || data.unplaced.length ? (
          <>
            <ChainProblems data={data} />
            <ChainStrip data={data} />
            {/* A new key opens the graph again; a refresh keeps it, and the reader's place. */}
            {data.stations.length > 0 && <ChainGraph key={`${campaignId}:${data.scope_id}`} data={data} />}
          </>
        ) : data.note === null && <p className="text-sm">This campaign has no issues in this repository.</p>
      )}
    </div>
  );
}
