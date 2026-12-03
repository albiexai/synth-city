import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { RetrospectivesList } from "../src/features/factory/RetrospectivesList";
import { OverviewPage } from "../src/features/factory/pages/OverviewPage";
import { resetFactoryReads } from "../src/features/factory/reads";
import type { AgentTeamPreset, AgentTeamSummary, TeamCampaignSummary } from "../src/types/agentTeams";
import type { CampaignHealthResponse, CampaignListResponse, CampaignRow } from "../src/types/factory";
import overview from "./fixtures/factory/v1-p04/overview.json";
import work from "./fixtures/factory/v1-p04/work-items.json";
import { fixtureFetch, jsonResponse, renderRoute, settle, visibility } from "./helpers/factory";

const stamp = "2026-11-30T12:00:00Z";
const minute = 60_000;
// Use the three current teams in scripts/e2e/scenarios.py, with a recorded live campaign for Release crew.
const seed = [
  { id: 1, name: "Release crew", repository: "sample-app" },
  { id: 2, name: "Quiet team", repository: "quiet-lib" },
  { id: 4, name: "Retired crew", repository: "retired-site" },
];
const release = seed[0];
const measure = { value: 0, reason: null };
const live: CampaignRow = {
  id: 41, team: { id: release.id, name: release.name }, selector: "label:release:v4.4.2", status: "active",
  started_at: stamp, finished_at: null, merged: measure, in_scope: measure, repositories: [],
  repositories_unknown_reason: null, source: { kind: "live", as_of: stamp },
};
const health: CampaignHealthResponse = {
  schema_version: 1, campaign_id: live.id, source: "live", as_of: stamp, item_time: null,
  item_time_reason: "not_read_yet", bottleneck: null, bottleneck_reason: "not_read_yet",
  cost: {
    value_usd: null, coverage: "unavailable", members_total: null, members_known: null,
    unknown_members: [], prices_as_of: null, reasons: [],
  },
};

function summary(presetId: number, intakePaused = false): AgentTeamSummary {
  const campaign: TeamCampaignSummary = {
    campaign_status: presetId === release.id ? "active" : null, backlog_state: "available",
    done_count: 0, latest_done: [], under_way_count: 0, under_way: [], queued_count: 0, queued: [],
    not_started_count: 0, not_started_groups: [], decisions_ahead: [],
  };
  return {
    preset_id: presetId, description: "", parent_issue_url: "", supervisor: "none", checked_at: stamp,
    valid_until: stamp, coverage_complete: true, hold_code: null, attention: [],
    human_actions: intakePaused ? [{
      scope_id: 2, issue_number: 47, work_item_id: 10, kind: "review_pr", state: "requested",
      assessment_current: true, source: "leader",
    }] : [],
    remaining_work: { state: "known", unfinished_items: 0, reported_items: 0, confidence: "unknown", reason: "complete" },
    next_actors: [], next_actor_coverage_complete: true, campaign,
  };
}

function serve(teamCount: number, intakePausedTeam?: number, retiredSummaryFails = () => false) {
  const teams = seed.slice(0, teamCount);
  const presets: AgentTeamPreset[] = teams.map(({ id, name }) => ({
    id, name, created_at: stamp, updated_at: stamp, slots: [],
    autonomy_enabled: id === release.id || id === intakePausedTeam,
    dispatch_paused: id === intakePausedTeam,
  }));
  return fixtureFetch((path, query) => {
    switch (path) {
      case "factory/overview":
        return jsonResponse(overview.normal.response);
      case "agent-teams/presets":
        return jsonResponse({ presets });
      case "factory/repositories":
        return jsonResponse({
          repositories: teams.map(({ id, name, repository }) => ({
            scope_id: id, team: { id, name }, github: { owner: "example-org", name: repository },
          })),
          has_more: false,
        });
      case "health/findings":
        return jsonResponse({ findings: [] });
      case "factory/work-items":
        return jsonResponse(work.empty.response);
      case "factory/campaigns": {
        const teamId = query.get("team_id");
        const campaigns = !teamId || Number(teamId) === release.id ? [live] : [];
        const list: CampaignListResponse = {
          schema_version: 1, generated_at: stamp, campaigns, total: campaigns.length,
          startable_teams: teams.slice(1), counts: { live: campaigns.length, finished: 0 },
          hidden_unknown_repositories: 0, finished_before_recording: 0, recording_began_at: null, has_more: false, next_cursor: null,
        };
        return jsonResponse(list);
      }
      case `factory/campaigns/${live.id}/health`:
        return jsonResponse(health);
      default: {
        const match = path.match(/^agent-teams\/presets\/(\d+)\/summary$/);
        if (match) {
          const id = Number(match[1]);
          if (id === 4 && retiredSummaryFails()) return jsonResponse({ detail: "unavailable" }, 503);
          return jsonResponse(summary(id, id === intakePausedTeam));
        }
        throw new Error(`Unexpected request in the fixture: ${path}`);
      }
    }
  });
}

afterEach(() => {
  cleanup();
  resetFactoryReads();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([
  { page: "Overview", teams: 1, total: 16, campaignLists: 2 },
  { page: "Overview", teams: 3, total: 16, campaignLists: 2 },
  { page: "Campaigns", teams: 1, total: 3, campaignLists: 2 },
  { page: "Campaigns", teams: 3, total: 3, campaignLists: 2 },
])("polls $page with $teams team(s) within its measured request count", async ({ page, teams, total, campaignLists }) => {
  vi.useFakeTimers({ now: new Date(stamp) });
  await visibility("visible");
  const { requests, optionRequests } = serve(teams);
  if (page === "Overview") renderRoute(<OverviewPage />, "/", "/");
  else renderRoute(<RetrospectivesList />, "/insights/retrospectives", "/insights/retrospectives");
  await settle();
  await settle();
  // Finish mounting and let every endpoint reach its normal cadence before the measured minute.
  await act(async () => { await vi.advanceTimersByTimeAsync(minute); });
  const observed = requests.length;
  const optionsObserved = optionRequests.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(minute); });
  const polls = [...requests.slice(observed), ...optionRequests.slice(optionsObserved)];
  expect(polls.every(({ method }) => method === "GET")).toBe(true);
  expect(polls.filter(({ path }) => path === "factory/campaigns")).toHaveLength(campaignLists);
  expect(polls).toHaveLength(total);
});

it("polls only autonomy-enabled summaries and keeps reviews visible while intake is paused", async () => {
  vi.useFakeTimers({ now: new Date(stamp) });
  await visibility("visible");
  let retiredFailed = false;
  const { requests } = serve(3, 2, () => retiredFailed);
  renderRoute(<OverviewPage />, "/", "/");
  await settle();
  await settle();
  const rows = within(screen.getByRole("heading", { name: "Teams at a glance" }).closest("section")!);
  expect(rows.getByRole("link", { name: "Retired crew" })).toHaveAttribute("href", "/teams/4");
  expect(screen.getByRole("link", { name: /Open #47/ })).toHaveAttribute("href", "/work/10");
  const summaryPaths = () => requests.map(({ path }) => path).filter((path) => path.endsWith("/summary"));
  const activePaths = ["agent-teams/presets/1/summary", "agent-teams/presets/2/summary"];
  const allPaths = [...activePaths, "agent-teams/presets/4/summary"];
  expect(summaryPaths().sort()).toEqual(allPaths);

  await act(async () => { await vi.advanceTimersByTimeAsync(minute); });
  const polled = summaryPaths().slice(allPaths.length);
  expect([...new Set(polled)].sort()).toEqual(activePaths);

  retiredFailed = true;
  const beforeRefresh = summaryPaths().length;
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await settle();
  expect(summaryPaths().slice(beforeRefresh).sort()).toEqual(allPaths);
  await act(async () => { await vi.advanceTimersByTimeAsync(minute); });
  expect([...new Set(summaryPaths().slice(beforeRefresh + allPaths.length))].sort()).toEqual(activePaths);
});
