import { useSearchParams } from "react-router-dom";
import type { CampaignListResponse } from "@/types/factory";
import { ChainView } from "../components/chain/ChainView";
import { WaitingNotice } from "../components/WaitingNotice";
import { ReadStatus } from "../components/ReadStatus";
import { WorkResults } from "../components/WorkResults";
import { factoryQuery, isCampaignId } from "../filterHelpers";
import { FactoryFilters } from "../filters";
import { useFactoryFilters } from "../filterOptions";
import { useObservation } from "../reads";
import { useRememberedWorkFilters, WORK_FILTER_CHANGE } from "../rememberedWorkFilters";

export function WorkPage() {
  const restoring = useRememberedWorkFilters();
  const [, setParams] = useSearchParams();
  const { params, ready, selectedTeam, teams } = useFactoryFilters(true);
  const choice = params.get("campaign_id");
  const chain = params.get("view") === "chain";
  // A chain belongs to one team. With only one team, no choice is necessary.
  const team = chain && !selectedTeam && teams.length === 1 ? teams[0].value : selectedTeam;
  const live = useObservation<CampaignListResponse>(
    ready && !restoring && team ? `factory/campaigns?status=live&team_id=${team}&limit=1` : null,
  );
  const active = live.data?.campaigns?.find((row) => String(row.team?.id) === team);
  const activeId = active ? String(active.id) : null;
  const campaignId = choice === "all" ? null : isCampaignId(choice) ? choice : activeId;
  const waitingForCampaign = Boolean(selectedTeam) && !isCampaignId(choice) &&
    (choice !== "all" || !params.get("category")) &&
    live.data === null && live.error === null;
  const canList = ready && !restoring && !waitingForCampaign;
  // A campaign view starts with the complete progress scope. An unscoped visit still shows Active work by default.
  const defaultCategory = activeId || campaignId ? "all" : "open";
  const withDefault = new URLSearchParams(params);
  const category = params.get("category") || defaultCategory;
  withDefault.set("category", category);
  if (campaignId) withDefault.set("campaign_id", campaignId);
  else withDefault.delete("campaign_id");
  const query = factoryQuery(withDefault, true);
  const owner = params.get("owner_slot_id");
  // The team summary counts the work of all time and the not-started issues of the live campaign. No one read has both.
  // The API lists such issues only for these categories, and not for an owner or a harness.
  const dependency = params.get("dependency") === "true";
  const withIssues = dependency && !owner && !params.get("provider") && ["all", "open"].includes(category);
  const issues = new URLSearchParams(query);
  issues.set("campaign_id", activeId ?? "");
  issues.set("limit", "1");
  // null: the issues are not known, because the live campaign is not known yet or cannot be read.
  const campaignQuery = activeId ? issues.toString() : team && !live.data ? null : undefined;
  // A chain is always of one campaign, so "All time" means the live one there.
  const chainId = ready && !restoring ? (isCampaignId(choice) ? choice : activeId) : null;
  const show = (view: "table" | "chain") => {
    const next = new URLSearchParams(params);
    if (view === "chain") next.set("view", view);
    else next.delete("view");
    setParams(next);
  };
  return (
    <section className="space-y-5">
      <h2 className="text-2xl font-semibold">Work</h2>
      <p className="text-muted-foreground">
        Work across your teams. Open an item to see its history and actions.
      </p>
      <div className="flex flex-wrap items-end gap-3">
        {(active || campaignId) && (
          <label className="grid w-fit min-w-0 max-w-full gap-1 text-sm">
            Work scope
            <select
              className="h-9 min-w-0 max-w-full rounded-md border bg-background px-2"
              value={(chain ? chainId : campaignId) ?? "all"}
              onChange={(event) => {
                const next = new URLSearchParams(params);
                next.set("campaign_id", event.target.value);
                next.set("category", category);
                next.delete("cursor");
                setParams(next, { state: WORK_FILTER_CHANGE });
              }}
            >
              {active && <option value={String(active.id)}>{`This campaign (${active.selector})`}</option>}
              {campaignId && campaignId !== activeId && <option value={campaignId}>Campaign #{campaignId}</option>}
              {!chain && <option value="all">All time</option>}
            </select>
          </label>
        )}
        <div role="group" aria-label="View" className="flex gap-1 rounded-md border bg-card p-0.5">
          {(["table", "chain"] as const).map((view) => (
            <button
              key={view}
              type="button"
              aria-pressed={chain === (view === "chain")}
              onClick={() => show(view)}
              className="h-7.5 rounded px-3 text-sm aria-pressed:bg-accent aria-pressed:font-semibold"
            >
              {view === "table" ? "Table" : "Chain"}
            </button>
          ))}
        </div>
      </div>
      {live.error && <ReadStatus state={live} />}
      {chain ? (
        <ChainView
          params={params}
          teams={teams}
          teamId={team}
          campaignId={chainId}
          noCampaign={Boolean(team) && !chainId && live.data !== null}
        />
      ) : (<>
      <FactoryFilters work defaultWorkCategory={defaultCategory} />
      {waitingForCampaign && <p role="status" className="text-sm text-muted-foreground">Checking campaign scope…</p>}
      {canList && !owner && (
        <WaitingNotice
          teamId={Number(params.get("team_id")) || undefined}
          scopeId={Number(params.get("scope_id")) || undefined}
        />
      )}
      {canList && (
        <WorkResults key={query} query={query}
          withIssues={withIssues}
          campaignQuery={withIssues && !campaignId ? campaignQuery : undefined}
          showCampaignTotal={!owner && !dependency && category === "all"}
          showOwnerQueue={Boolean(owner) && category === "queued"} />
      )}
      </>)}
    </section>
  );
}
