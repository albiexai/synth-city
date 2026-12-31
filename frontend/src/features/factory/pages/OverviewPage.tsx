import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { usePermissions } from "@/features/auth/usePermissions";
import type { AgentTeamPresetListResponse, AgentTeamSummary } from "@/types/agentTeams";
import type { CampaignHealthResponse, CampaignListResponse, OverviewResponse, RepositoryListResponse, WorkListResponse } from "@/types/factory";
import type { CampaignHealthRead } from "../components/overview/CampaignProgress";
import { NeedsYou } from "../components/overview/NeedsYou";
import { OperationsFindings } from "../components/OperationsFindings";
import { HostProblemCard, type HostProblem } from "../components/overview/HostProblemCard";
import { needsYouRows } from "../components/overview/needsYou";
import { StatusLine } from "../components/overview/StatusLine";
import { StatusTiles } from "../components/overview/StatusTiles";
import { TeamRows } from "../components/overview/TeamRows";
import { ReadStatus } from "../components/ReadStatus";
import { RelativeTime } from "../components/RelativeTime";
import { anchor, destination, panel } from "../components/styles";
import { Time } from "../components/Time";
import { factoryQuery } from "../filterHelpers";
import { FactoryFilters } from "../filters";
import { useFactoryFilters } from "../filterOptions";
import { useObservation, useObservations } from "../reads";

const PERSON_INPUT = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
// After every read that fills the sections above the details has answered, the last render needs a moment to land.
const SETTLE_MS = 1500;
const waiting = (read: { data: unknown; error: unknown }) => read.data === null && read.error === null;

export function OverviewPage() {
  const { params, ready } = useFactoryFilters();
  const query = factoryQuery(params);
  const state = useObservation<OverviewResponse>(
    ready ? `factory/overview${query ? `?${query}` : ""}` : null,
  );
  const { role, rolePending } = usePermissions();
  const admin = role === "admin" && !rolePending;
  const hostHealth = useObservation<{ health: string; host_problem?: HostProblem }>(state.data ? "health" : null);
  const hostProblem = hostHealth.error ? undefined : hostHealth.data?.host_problem;
  const hostDetails = useObservation<unknown>(admin && hostProblem ? "health/host?summary=true" : null);
  const filtered = Boolean(query);
  // The status line opens the Automation details and moves focus to their summary.
  const [automationOpen, setAutomationOpen] = useState(false);
  const [detailsAsked, setDetailsAsked] = useState(0);
  const detailsSummary = useRef<HTMLElement>(null);
  const stopKeepInView = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (detailsAsked === 0) return;
    const summary = detailsSummary.current;
    if (!summary) return;
    summary.focus();
    const reveal = () => summary.scrollIntoView?.({ block: "nearest" });
    reveal();
    // The sections above the summary load after the press and push it down. Keep it in view while they load. There is
    // no clock: it stops when the person scrolls, touches or types, when focus leaves the summary, when the details
    // close, when the page goes away, or a moment after the last read has answered (the effect below).
    const area = summary.closest("section");
    const observer = typeof ResizeObserver === "undefined" || !area ? null : new ResizeObserver(reveal);
    if (observer && area) observer.observe(area);
    const left = () => { if (document.activeElement !== summary) stop(); }; // not when only the window lost focus
    const stop = () => {
      observer?.disconnect();
      summary.removeEventListener("blur", left);
      for (const type of PERSON_INPUT) window.removeEventListener(type, stop);
      stopKeepInView.current = null;
    };
    summary.addEventListener("blur", left);
    for (const type of PERSON_INPUT) window.addEventListener(type, stop, { passive: true });
    stopKeepInView.current = stop;
    return stop;
  }, [detailsAsked]);
  // The same reads as the team cards below, so they add no request.
  const teamId = params.get("team_id");
  const presetList = useObservation<AgentTeamPresetListResponse>("agent-teams/presets");
  const presets = (presetList.data?.presets ?? []).filter(
    (preset) => !teamId || String(preset.id) === teamId,
  );
  // Needs you, Progress and the team cards share the same filtered summaries.
  const needsQuery = new URLSearchParams();
  for (const key of ["scope_id", "provider"]) {
    const value = params.get(key);
    if (value) needsQuery.set(key, value);
  }
  const needsFilter = needsQuery.toString();
  const maintainerAfter = params.get("maintainer_after");
  const maintainerTeam = maintainerAfter ? params.get("maintainer_team") : null;
  // Which teams the filter keeps, without a new wire field: a harness filter needs a slot of that harness, a
  // repository filter needs the team that owns it (the shared repository list). A list that cannot prove the
  // owner (not loaded, or longer than one page) keeps every team rather than guess.
  const repositories = useObservation<RepositoryListResponse>("factory/repositories?limit=100");
  const scopeFilter = params.get("scope_id");
  const providerFilter = params.get("provider");
  const owningTeam =
    scopeFilter && repositories.data && !repositories.data.has_more
      ? repositories.data.repositories.find((row) => String(row.scope_id) === scopeFilter)?.team.id
      : undefined;
  const matching = needsFilter
    ? presets.filter(
        (preset) =>
          (!providerFilter || preset.slots.some((slot) => slot.provider === providerFilter)) &&
          (owningTeam === undefined || preset.id === owningTeam),
      )
    : presets;
  // Keep inactive team details on first load and Refresh. Pausing intake alone leaves recurring reads on.
  // A scoped read waits for the names, so a scope value that no repository has is never sent.
  const { states: needsReads, refresh: refreshSummaries } = useObservations<AgentTeamSummary>(
    needsFilter && !ready ? [] : matching.map((preset) => {
      const selected = new URLSearchParams(needsFilter);
      if (maintainerAfter && String(preset.id) === maintainerTeam) selected.set("maintainer_after", maintainerAfter);
      return {
        endpoint: `agent-teams/presets/${preset.id}/summary${selected.size ? `?${selected}` : ""}`,
        poll: preset.autonomy_enabled,
      };
    }),
  );
  const summaries = needsReads.map((item) => item.data);
  // Read campaign health only after the Overview loads. The first campaign for each team is the newest.
  const liveList = useObservation<CampaignListResponse>(
    state.data && matching.length ? "factory/campaigns?limit=100&status=live" : null,
  );
  const liveByTeam = new Map<number, number>();
  for (const campaign of liveList.data?.campaigns ?? []) {
    if (campaign.team && !liveByTeam.has(campaign.team.id)) liveByTeam.set(campaign.team.id, campaign.id);
  }
  // A team missing from a truncated global page may have a live campaign on a later page (review 489).
  const fallbackTeams = liveList.data?.has_more ? matching.filter((preset) => !liveByTeam.has(preset.id)) : [];
  const { states: fallbackStates, refresh: refreshFallback } = useObservations<CampaignListResponse>(
    fallbackTeams.map((preset) => `factory/campaigns?status=live&team_id=${preset.id}&limit=5`),
  );
  fallbackTeams.forEach((preset, index) => {
    const row = fallbackStates[index]?.data?.campaigns?.find((campaign) => campaign.team?.id === preset.id);
    if (row) liveByTeam.set(preset.id, row.id);
  });
  const liveTeams = matching.flatMap((preset) => {
    const campaignId = liveByTeam.get(preset.id);
    return campaignId === undefined ? [] : [{ preset, campaignId }];
  });
  const { states: healthStates, refresh: refreshHealth } = useObservations<CampaignHealthResponse>(
    liveTeams.map(({ campaignId }) => `factory/campaigns/${campaignId}/health`),
  );
  const health: Record<number, CampaignHealthRead> = {};
  liveTeams.forEach(({ preset, campaignId }, index) => {
    health[preset.id] = { campaignId, state: healthStates[index] };
  });
  const rows = needsYouRows(matching, summaries, liveByTeam, needsFilter, { teamId, maintainerTeam });
  const selectedTeam = teamId ? Number(teamId) : owningTeam;
  const campaignId = selectedTeam === undefined ? undefined : liveByTeam.get(selectedTeam);
  const tileQuery = new URLSearchParams(query);
  if (campaignId !== undefined) tileQuery.set("campaign_id", String(campaignId));
  tileQuery.set("limit", "1");
  const campaignTiles = useObservation<WorkListResponse>(
    campaignId === undefined ? null : `factory/work-items?${tileQuery}`,
  );
  const summariesLoading =
    presetList.data === null || needsReads.some((item) => item.data === null && item.error === null);
  // Every read that fills the sections above the Automation details. A read that failed has answered.
  const layoutPending = summariesLoading || Boolean(state.data && waiting(hostHealth)) ||
    Boolean(admin && hostProblem && waiting(hostDetails)) ||
    (matching.length > 0 && (waiting(liveList) || fallbackStates.some(waiting) || healthStates.some(waiting)));
  useEffect(() => {
    if (detailsAsked === 0 || layoutPending) return;
    const timer = window.setTimeout(() => stopKeepInView.current?.(), SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [detailsAsked, layoutPending]);
  // A failed read is not an empty list: say so instead of "Nothing needs you right now."
  // A failed refresh keeps the earlier data and sets the error, so the error alone decides.
  const needsFailed = needsFilter !== "" && needsReads.some((item) => item.error !== null);
  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-baseline gap-3">
          <h2 className="text-2xl font-semibold">Overview</h2>
          {state.data && (
            <span className="text-sm text-muted-foreground">
              Updated <RelativeTime value={state.data.generated_at} />
            </span>
          )}
        </div>
        <Button
          variant="outline"
          onClick={() => void Promise.all([
            state.refresh(), presetList.refresh(), refreshSummaries(),
            liveList.refresh(), refreshFallback(), refreshHealth(), campaignTiles.refresh(),
            hostHealth.refresh(), hostDetails.refresh(),
          ])}
        >
          Refresh
        </Button>
      </div>
      <FactoryFilters />
      <ReadStatus state={state} />
      {state.data && (
        <StatusLine
          data={state.data}
          teams={presetList.data ? presets.length : null}
          detailsOpen={automationOpen}
          onDetails={() => { setAutomationOpen(true); setDetailsAsked((count) => count + 1); }}
        />
      )}
      {/* Read only after the overview itself loaded, so a failing overview stays one request. */}
      {hostProblem && <HostProblemCard problem={hostProblem} admin={admin} details={hostDetails} />}
      {state.data && <OperationsFindings hideHost={Boolean(hostHealth.data?.health && !hostHealth.error)} />}
      {state.data && (
        <>
          {needsFailed && (
            <p role="alert" className="rounded-lg border border-destructive px-4 py-2.5 text-sm">
              Could not read what needs you for these filters. Refresh to try again.
            </p>
          )}
          {!(needsFailed && rows.length === 0) && <NeedsYou rows={rows} loading={summariesLoading} />}
          <TeamRows presets={matching} reads={needsReads} health={health} />
          <ReadStatus state={presetList} />
          {presetList.data && !presetList.error && matching.length === 0 && <p>No teams to show.</p>}
          {campaignId === undefined ? <StatusTiles counts={state.data.counts} params={params} /> : (
            <>
              <ReadStatus state={campaignTiles} />
              {campaignTiles.data && (
                <StatusTiles counts={campaignTiles.data.counts} params={params} campaignId={campaignId} />
              )}
            </>
          )}
          <details id="automation-details" open={automationOpen} onToggle={(event) => {
              const open = event.currentTarget.open;
              setAutomationOpen(open);
              if (!open) stopKeepInView.current?.();
            }}
            className={`${panel} space-y-2 py-3`}>
            <summary ref={detailsSummary} className="cursor-pointer font-semibold">Automation details</summary>
            <p>
              Runtime {state.data.automation.runtime.mode.replaceAll("_", " ")}{" "}
              · scheduler {state.data.automation.runtime.scheduler_state}
            </p>
            <Time
              value={state.data.automation.runtime.observed_at}
              label="Runtime checked"
            />
            {state.data.automation.runtime.mode === "recovery_only" && (
              <p>
                Recovery-only mode blocks normal intake for all
                repositories that are switched on. Details of the recovery
                target stay in Director recovery.
              </p>
            )}
            {state.data.automation.runtime.scheduler_state === "stopped" && (
              <p>Scheduler stopped: normal intake is blocked.</p>
            )}
            {state.data.automation.runtime.mode === "unknown" && (
              <p>
                Runtime evidence is unknown; configuration alone does not
                establish intake health.
              </p>
            )}
            <p>
              {state.data.automation.configured_scopes} repositories set up ·{" "}
              {state.data.automation.enabled_scopes} switched on ·{" "}
              {state.data.automation.paused_scopes} paused
            </p>
            <p>
              Intake: {state.data.automation.intake_eligible_scopes} ready ·{" "}
              {state.data.automation.intake_blocked_scopes} blocked ·{" "}
              {state.data.automation.intake_unknown_scopes} not known
            </p>
            <p>
              Repositories ready for intake: {state.data.automation.stale_scopes} with
              an old GitHub check · {state.data.automation.never_polled_scopes} never
              checked. Intake still depends on access, readiness and capacity.
            </p>
          </details>
          {state.data.automation.configured_scopes === 0 && (
            <div className={panel}>
              <h3 className="font-semibold">
                {filtered
                  ? "No scopes match these filters"
                  : "No watched repositories yet"}
              </h3>
              <div className="flex flex-wrap gap-4">
                {filtered ? (
                  <Link className={anchor} to="/">
                    Clear filters
                  </Link>
                ) : (
                  <Link className={destination} to="/repositories/new">
                    Add a repository
                  </Link>
                )}
                <Link className={destination} to="/agent-bridge">
                  Open live sessions
                </Link>
                <Link className={destination} to="/harnesses">
                  Open Harnesses and configuration
                </Link>
              </div>
              <p>
                Native configuration remains available without setting up a
                factory.
              </p>
            </div>
          )}
        </>
      )}
    </section>
  );
}
