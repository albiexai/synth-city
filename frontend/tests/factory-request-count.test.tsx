import { act, cleanup } from "@testing-library/react";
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

function summary(presetId: number): AgentTeamSummary {
  const campaign: TeamCampaignSummary = {
    campaign_status: presetId === release.id ? "active" : null, backlog_state: "available",
    done_count: 0, latest_done: [], under_way_count: 0, under_way: [], queued_count: 0, queued: [],
    not_started_count: 0, not_started_groups: [], decisions_ahead: [],
  };
  return {
    preset_id: presetId, description: "", parent_issue_url: "", supervisor: "none", checked_at: stamp,
    valid_until: stamp, coverage_complete: true, hold_code: null, attention: [], human_actions: [],
    remaining_work: { state: "known", unfinished_items: 0, reported_items: 0, confidence: "unknown", reason: "complete" },
    next_actors: [], next_actor_coverage_complete: true, campaign,
  };
}

function serve(teamCount: number) {
  const teams = seed.slice(0, teamCount);
  const presets: AgentTeamPreset[] = teams.map(({ id, name }) => ({
    id, name, created_at: stamp, updated_at: stamp, autonomy_enabled: id === release.id, slots: [],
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
          hidden_unknown_repositories: 0, finished_before_recording: 0, has_more: false, next_cursor: null,
        };
        return jsonResponse(list);
      }
      case `factory/campaigns/${live.id}/health`:
        return jsonResponse(health);
      default: {
        const match = path.match(/^agent-teams\/presets\/(\d+)\/summary$/);
        if (match) return jsonResponse(summary(Number(match[1])));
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
  { page: "Overview", teams: 1, total: 20, campaignLists: 2 },
  { page: "Overview", teams: 3, total: 28, campaignLists: 2 },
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
