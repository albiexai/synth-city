import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { formatServerTime, parseServerTime } from "@/lib/serverTime";
import type { CampaignChainResponse } from "@/types/factory";
import type { FilterOption } from "../../filterOptions";
import { NameSelect } from "../../filters";
import { useObservation } from "../../reads";
import { WORK_FILTER_CHANGE } from "../../rememberedWorkFilters";
import { ReadStatus } from "../ReadStatus";
import { ChainProblems } from "./ChainProblems";
import { ChainStrip } from "./ChainStrip";

// The response does not say that a reading is stale. From this age, the view gives its time.
const OLD_AFTER_MS = 5 * 60_000;

const notes: Record<NonNullable<CampaignChainResponse["note"]>, string> = {
  reading: "Reading the backlog",
  no_scope: "No campaign scope set",
  not_recorded: "The backlog of this campaign was not recorded",
  too_large: "This campaign has more than 1,000 issues. The chain is not complete",
  failed: "The backlog could not be read",
  partial: "Not all repositories of this campaign are read",
  not_found: "A repository of this campaign no longer exists",
};

function oldReading({ observed_at, generated_at, note }: CampaignChainResponse) {
  if (!observed_at) return null;
  const age = parseServerTime(generated_at).getTime() - parseServerTime(observed_at).getTime();
  if (note !== "not_found" && note !== "failed" && age < OLD_AFTER_MS) return null;
  const today = parseServerTime(observed_at).toDateString() === new Date().toDateString();
  return formatServerTime(observed_at, {
    ...(today ? {} : { month: "short", day: "numeric" }), hour: "2-digit", minute: "2-digit",
  });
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
  const age = data && oldReading(data);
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
      {age && <p className="text-sm text-muted-foreground">Backlog as of {age}</p>}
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
          </>
        ) : data.note === null && <p className="text-sm">This campaign has no issues in this repository.</p>
      )}
    </div>
  );
}
