import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { CampaignPaceSummary } from "../src/features/factory/components/campaign/CampaignPaceSummary";
import type { CampaignPaceRead, CampaignPaceSummary as PaceResult } from "../src/types/factory";

afterEach(cleanup);

const result: PaceResult = {
  snapshot_version_id: 7, snapshot_version: 1, author_role: "leader", author_label: "L1",
  created_at: "2026-12-05T00:00:00Z", stale: true, findings: [{
    title: "Queue delay", reading: "Evidence was **partial**.",
    figures: [{ path: "flow.queued.median_seconds", value: 542, unit: "seconds", coverage: "partial", sample_count: 5, label: "Flow, queued: median" }],
    links: ["#campaign-flow", "#campaign-friction", "#campaign-ci", "#agents-views"],
  }],
};

const cases: { data: CampaignPaceRead | null; failed?: boolean; pinned?: number; text: string; action?: string }[] = [
  { data: null, text: "Reading the pace summary" },
  { data: null, failed: true, text: "could not be read", action: "Retry" },
  { data: { status: "not_requested", author_role: null, pace_summary: null }, text: "No pace summary was requested", action: "Ask" },
  { data: { status: "no_author", author_role: null, pace_summary: null }, text: "No author was available", action: "Ask" },
  { data: { status: "due", author_role: null, pace_summary: null }, text: "Sending the pace summary request", action: "Ask again" },
  { data: { status: "open", author_role: "supervisor", pace_summary: null }, text: "Waiting for the Supervisor’s summary", action: "Ask again" },
  { data: { status: "closed", author_role: "leader", pace_summary: null }, text: "Closed without a reply", action: "Ask again" },
  { data: { status: "answered", author_role: "leader", pace_summary: result }, text: "Stale: the pinned snapshot is out of date", action: "Ask again" },
  { data: { status: "not_requested", author_role: null, pace_summary: null }, pinned: 7, text: "" },
];

it.each(cases)("shows the applicable pace summary evidence and action ($text)", ({ data, failed, pinned, text, action }) => {
  render(<MemoryRouter><CampaignPaceSummary campaignId={41} data={data} failed={Boolean(failed)}
    pinnedVersion={pinned} canAsk repositoryView onRefresh={vi.fn()} /></MemoryRouter>);
  if (pinned !== undefined) {
    expect(screen.queryByRole("region", { name: "Pace at a glance" })).toBeNull();
    return;
  }
  const card = within(screen.getByRole("region", { name: "Pace at a glance" }));
  expect(card.getByText(text, { exact: false })).toBeInTheDocument();
  if (action) expect(card.getByRole("button", { name: action })).toBeInTheDocument();
  if (data?.pace_summary) {
    expect(card.getByText("partial", { selector: "strong" })).toBeInTheDocument();
    // #2037: the short label is shown; the catalog path stays in the tooltip and in the Figure paths disclosure.
    expect(card.getByText("Flow, queued: median")).toHaveAttribute("title", "flow.queued.median_seconds");
    expect(card.getByText("flow.queued.median_seconds", { selector: "code" })).toBeInTheDocument();
    expect(card.getByText("The summary covers the whole campaign, not the chosen repository.")).toBeInTheDocument();
    expect(card.getByRole("link", { name: "Pinned to snapshot version 1" })).toHaveAttribute("href", "/insights/retrospectives/41?version=7");
    expect(card.getByRole("link", { name: "Flow" })).toHaveAttribute("href", "/insights/retrospectives/41?version=7&tab=analysis#campaign-flow");
    expect(card.getByRole("link", { name: "Friction" })).toHaveAttribute("href", "/insights/retrospectives/41?version=7&tab=quality#campaign-friction");
    expect(card.getByRole("link", { name: "CI", exact: true })).toHaveAttribute("href", "/insights/retrospectives/41?version=7&tab=quality#campaign-ci");
    expect(card.getByRole("link", { name: "Agents’ views" })).toHaveAttribute("href", "/insights/retrospectives/41?tab=lessons#agents-views");
  }
});
