import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { clearOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";
import v44 from "./fixtures/campaign/v44-campaign-page.json";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1565 (v4.4.1): the v4.4 campaign page as the fixed backend reads it. The fixture is the live page response of the
// v4.4 campaign (snapshot campaign-snapshot-v14), trimmed: the metrics' calculation version, source and excluded count,
// the bottleneck diagnosis, the non-required checks' medians, the token counts and the model ids' platform prefix are
// dropped. Fields added after it was read (change values, daily counts, actor labels, workflow paths, wait median and
// longest) are added by each test that needs them.

type Json = Record<string, unknown>;
const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T;
function page(edit: (snapshot: Json) => void = () => {}) {
  const body = clone(v44) as unknown as Json & { snapshot: Json };
  edit(body.snapshot);
  return body;
}
function open(body: unknown) {
  window.history.replaceState({}, "", "/insights/retrospectives/1");
  return fixtureFetch((requested) => requested === "factory/campaigns/1/snapshot"
    ? jsonResponse(body)
    : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }));
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const region = async (name: string) => within(await screen.findByRole("region", { name }));
const side = (items: number, median: number | null = items ? 3600 : null) =>
  ({ items, median_seconds: median, small_sample: items > 0 && items < 5 });
const marker = (at: string, over: Json = {}) => ({
  at, source: "agent_teams.update_github_scope", fields: ["max_concurrent_dispatched"],
  before: side(20), after: side(30), straddling: 0, unknown: 0, ...over,
});

beforeEach(() => {
  resetFactoryReads();
  localStorage.setItem("theme", "dark");
  vi.stubGlobal("APP_VERSION", "0.0.0-test");
});
afterEach(() => {
  cleanup();
  clearOperatorToken();
  resetFactoryReads();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

describe("before and after each change (#1565 item 8)", () => {
  it("lists the v4.4 pauses as paused spans, not as changes, and marks them on the chart", async () => {
    open(page());
    mount();
    const flow = await region("Flow");
    const paused = within(flow.getByRole("list", { name: "Paused" })).getAllByRole("listitem");
    expect(paused).toHaveLength(6);
    expect(paused[0]).toHaveTextContent(/^Paused · autonomy off/);
    expect(paused[0]).toHaveTextContent("13 min");
    expect(paused[5]).toHaveTextContent("still paused at the snapshot");
    expect(flow.getByText(/Shaded spans mark when the team was paused/)).toBeInTheDocument();
    // The eleven remaining markers are changes, each with enough items on both sides to be listed.
    expect(within(flow.getByRole("list", { name: "Changes" })).getAllByRole("listitem")).toHaveLength(11);
    expect(flow.queryByText(/autonomy enabled/)).not.toBeInTheDocument();
  });

  it("shows each change's recorded before and after values in plain words", async () => {
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [
        marker("2026-11-26T01:32:31", { fields: ["max_concurrent_dispatched", "review_hold_label", "wake_followup_enabled"],
          changes: [
            { field: "max_concurrent_dispatched", before: 4, after: 3, recorded: true },
            { field: "review_hold_label", before: null, after: "hold", recorded: true },
            { field: "wake_followup_enabled", before: true, after: false, recorded: true },
          ] }),
        marker("2026-11-26T11:10:39", { fields: ["build_command_hint"],
          changes: [{ field: "build_command_hint", before: null, after: null, recorded: false }] }),
      ];
    }));
    mount();
    const changes = within((await region("Flow")).getByRole("list", { name: "Changes" })).getAllByRole("listitem");
    expect(changes[0]).toHaveTextContent("Max concurrent dispatched: 4 → 3");
    expect(changes[0]).toHaveTextContent("Review hold label: none → hold");
    expect(changes[0]).toHaveTextContent("Wake followup enabled: on → off");
    expect(changes[1]).toHaveTextContent("Build command hint: value not recorded");
  });

  it("says no item was dispatched since a change instead of an unknown after with n = 0", async () => {
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [marker("2026-11-29T08:53:00", { before: side(140), after: side(0) })];
    }));
    mount();
    const flow = await region("Flow");
    fireEvent.click(flow.getByRole("button", { name: "Show the change" }));
    const item = within(flow.getByRole("list", { name: "Changes" })).getByRole("listitem");
    expect(item).toHaveTextContent("No item dispatched since");
    expect(item).not.toHaveTextContent("n = 0");
    expect(item).not.toHaveTextContent("Unknown");
  });

  it("keeps the list short: a change with a small sample on either side is behind Show all", async () => {
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [
        marker("2026-11-26T01:00:00"),
        marker("2026-11-26T02:00:00", { before: side(4) }),
        marker("2026-11-26T03:00:00", { after: side(0) }),
        marker("2026-11-26T04:00:00", { before: side(5), after: side(5) }),
      ];
    }));
    mount();
    const flow = await region("Flow");
    const listed = () => within(flow.getByRole("list", { name: "Changes" })).getAllByRole("listitem");
    expect(listed()).toHaveLength(2);
    expect(flow.getByText("2 changes with fewer than 5 items on a side are hidden.")).toBeInTheDocument();
    fireEvent.click(flow.getByRole("button", { name: "Show all 4 changes" }));
    expect(listed()).toHaveLength(4);
    expect(flow.getByRole("button", { name: "Show fewer" })).toBeInTheDocument();
  });
});

describe("throughput by the campaign's length (#1565 item 9)", () => {
  const days = [["2026-11-25", 3, true], ["2026-11-26", 40, false], ["2026-11-27", 38, false], ["2026-11-28", 41, false],
    ["2026-11-29", 22, true]].map(([day, merges, partial]) => ({ day, merges, partial }));

  it("counts a four-day campaign per day", async () => {
    open(page((snapshot) => { (snapshot.flow as Json).days = days; }));
    mount();
    const flow = await region("Flow");
    expect(flow.getByRole("figure", { name: "Daily merges with configuration change markers" })).toBeInTheDocument();
    fireEvent.click(flow.getByText("Daily merge counts"));
    const counts = flow.getAllByText(/observed merges?/).filter((node) => node.tagName === "LI");
    expect(counts).toHaveLength(5);
    expect(counts[1]).toHaveTextContent("40 observed merges");
    expect(counts[0]).toHaveTextContent("partial day");
    expect(flow.queryByText("Weekly merge counts")).not.toBeInTheDocument();
  });

  it("counts a campaign of three weeks or more per week", async () => {
    open(page((snapshot) => {
      snapshot.started_at = "2026-11-01T09:00:00";
      (snapshot.flow as Json).days = days;
    }));
    mount();
    const flow = await region("Flow");
    expect(flow.getByText("Weekly merge counts")).toBeInTheDocument();
    expect(flow.queryByText("Daily merge counts")).not.toBeInTheDocument();
  });

  it("reads a snapshot without daily counts per week", async () => {
    open(page());
    mount();
    expect((await region("Flow")).getByText("Weekly merge counts")).toBeInTheDocument();
  });
});

describe("reviewer and actor names (#1565 item 11)", () => {
  const labels = { "member:57": "V1 GPT-6.2 Astra reviewer", "member:58": "V2 Claude Opus 5.5 reviewer",
    "member:60": "B4 Claude Sonnet 5.5 builder (UI)" };

  it("names member actors by their slot in the stages, the bottlenecks and the copied evidence", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    open(page((snapshot) => { snapshot.actor_labels = labels; }));
    mount();
    const went = await region("Where the time went");
    expect(went.getByRole("row", { name: /^Review.*V1 GPT-6\.2 Astra reviewer/ })).toBeInTheDocument();
    expect(went.getByRole("row", { name: /^Review.*V2 Claude Opus 5\.5 reviewer/ })).toBeInTheDocument();
    const top = await region("Top bottlenecks");
    expect(top.getByRole("heading", { name: /^3\.\s?Review: V2 Claude Opus 5\.5 reviewer$/ })).toBeInTheDocument();
    fireEvent.click(top.getAllByRole("button", { name: "Copy evidence" })[2]);
    await vi.waitFor(() => expect(writeText).toHaveBeenCalled());
    expect(writeText.mock.calls[0][0]).toContain("Actor: V2 Claude Opus 5.5 reviewer");
    expect(document.body.textContent).not.toMatch(/member:\d|Member #\d/);
    expect(writeText.mock.calls[0][0]).not.toMatch(/member:\d/);
  });

  it("falls back to the member number, never the raw actor key, for a snapshot without names", async () => {
    open(page());
    mount();
    const went = await region("Where the time went");
    expect(went.getAllByText("Member #58").length).toBeGreaterThan(0);
    expect((await region("Top bottlenecks")).getByRole("heading", { name: /^3\.\s?Review: Member #58$/ })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/member:\d/);
  });
});

describe("the cost tile (#1565 item 13)", () => {
  const tile = async () => {
    const tiles = within(await screen.findByRole("group", { name: "Headline" }));
    return tiles.getByText("Cost so far (API-equivalent)").closest("div")!;
  };

  it("says the v4.4 cost covers the current session only, how many members it covers and the price date", async () => {
    open(page());
    mount();
    const cost = await tile();
    expect(cost).toHaveTextContent("≈ $1,348");
    expect(cost).toHaveTextContent("covers 6 of 7 members · prices as of 2026-11-29");
    expect(cost).toHaveTextContent("current session only");
  });

  it("prints no price date without an applied price, and still says the session was read", async () => {
    open(page((snapshot) => {
      const cost = snapshot.cost as Json & { members: Json[] };
      Object.assign(cost, { value_usd: null, coverage: "unavailable", members_known: 0, prices_as_of: null,
        reasons: ["price_unknown"] });
      cost.members.forEach((member) => { member.value_usd = null; });
    }));
    mount();
    const cost = await tile();
    expect(cost).not.toHaveTextContent("prices as of");
    expect(cost).toHaveTextContent("covers 0 of 7 members");
    expect(cost).toHaveTextContent("current session only");
  });

  it("counts the priced members when the snapshot does not, and says nothing of a session that was not read", async () => {
    open(page((snapshot) => {
      Object.assign(snapshot.cost as Json, { members_known: null, current_session_only: false });
    }));
    mount();
    const cost = await tile();
    expect(cost).toHaveTextContent("covers 6 of 7 members");
    expect(cost).not.toHaveTextContent("current session only");
  });
});
