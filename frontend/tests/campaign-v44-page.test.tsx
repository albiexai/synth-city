import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { clearOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";
import { formatServerTime } from "../src/lib/serverTime";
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
function open(body: unknown, path = "/insights/retrospectives/1") {
  window.history.replaceState({}, "", path);
  return fixtureFetch((requested) => requested === "factory/campaigns/1/snapshot"
    ? jsonResponse(body)
    : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }));
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const CI_PAGE = "/insights/retrospectives/1/ci"; // #1571 part 4: the per-check CI detail has its own page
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
  it("lists the v4.4 pauses as paused spans, not as changes, and marks them on the chart", async () => { // invariant
    open(page());
    mount();
    const flow = await region("Flow");
    const paused = within(flow.getByRole("list", { name: "Paused" })).getAllByRole("listitem");
    expect(paused).toHaveLength(6);
    expect(paused[0]).toHaveTextContent(/^Paused · autonomy off/);
    expect(paused[0]).toHaveTextContent("13 min");
    expect(paused[5]).toHaveTextContent("still paused at the snapshot");
    expect(flow.getByText(/Shaded spans mark when the team was paused/)).toBeInTheDocument();
    // The eleven remaining markers are changes, each with enough items on both sides to be listed. The list shows three
    // of them until Show all opens it (#1848).
    expect(within(flow.getByRole("list", { name: "Changes" })).getAllByRole("listitem")).toHaveLength(3);
    fireEvent.click(flow.getByRole("button", { name: "Show all 11 changes" }));
    expect(within(flow.getByRole("list", { name: "Changes" })).getAllByRole("listitem")).toHaveLength(11);
    expect(flow.queryByText(/autonomy enabled/)).not.toBeInTheDocument();
  });

  it("writes every date-time of the page in one format, with seconds only in a pause", async () => {
    const body = page() as Json;
    Object.assign(body, { source: "frozen", frozen_at: "2026-11-29T10:00:00" });
    open(body);
    mount();
    const flow = await region("Flow");
    const snapshot = (body.snapshot as { as_of: string });
    const minute = { dateStyle: "medium", timeStyle: "short" } as const;
    expect(await screen.findByText(/counts as of/)).toHaveTextContent(
      `Frozen ${formatServerTime("2026-11-29T10:00:00", { dateStyle: "medium" })} · counts as of ${formatServerTime(snapshot.as_of, minute)}`);
    const paused = within(flow.getByRole("list", { name: "Paused" })).getAllByRole("listitem")[0];
    expect(paused.textContent).toMatch(/\d:\d\d:\d\d/);
    expect(document.body.textContent).not.toMatch(/\d{1,2}\/\d{1,2}\/\d{4}/);
  });

  it("shows each change's recorded before and after values in plain words", async () => { // invariant
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [
        marker("2026-11-26T01:32:31", { fields: ["max_concurrent_dispatched", "max_plan_estimate_minutes", "continuation_allowed_reasons", "github_nudge_grace_seconds", "review_hold_label", "wake_followup_enabled"],
          changes: [
            { field: "max_concurrent_dispatched", before: 4, after: 3, recorded: true },
            { field: "review_hold_label", before: null, after: "hold", recorded: true },
            { field: "wake_followup_enabled", before: true, after: false, recorded: true },
            // #2037: an unset setting with a default shows the effective value; one without a default stays "none"
            { field: "max_plan_estimate_minutes", before: null, after: 240, recorded: true },
            // an unset list with a fixed default reads as that list; a work setting that inherits the installation's
            // configuration reads as unknown, because the audit does not record what it inherited
            { field: "continuation_allowed_reasons", before: null, after: ["plan_blocked"], recorded: true },
            { field: "github_nudge_grace_seconds", before: null, after: 300, recorded: true },
          ] }),
        marker("2026-11-26T11:10:39", { fields: ["build_command_hint"],
          changes: [{ field: "build_command_hint", before: null, after: null, recorded: false }] }),
      ];
    }));
    mount();
    const changes = within((await region("Flow")).getByRole("list", { name: "Changes" })).getAllByRole("listitem");
    expect(changes[0]).toHaveTextContent("Max concurrent dispatched: 4 → 3");
    expect(changes[0]).toHaveTextContent("Max plan estimate minutes: 60 (default) → 240");
    expect(changes[0]).toHaveTextContent(/Continuation allowed reasons: retry_count_exhausted, plan_blocked, .*integration_update_conflict \(default\) → plan_blocked/);
    expect(changes[0]).toHaveTextContent("Github nudge grace seconds: unknown (not set) → 300");
    expect(changes[0]).toHaveTextContent("Review hold label: none → hold");
    expect(changes[0]).toHaveTextContent("Wake followup enabled: on → off");
    expect(changes[1]).toHaveTextContent("Build command hint: value not recorded");
  });

  it("says no item was dispatched since a change instead of an unknown after with n = 0", async () => { // invariant
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [marker("2026-11-29T08:53:00", { before: side(140), after: side(0) })];
    }));
    mount();
    const flow = await region("Flow");
    fireEvent.click(flow.getByRole("button", { name: "Show the change" }));
    const item = within(flow.getByRole("list", { name: "Changes" })).getByRole("listitem");
    expect(item).toHaveTextContent("No item dispatched and merged since");
    expect(item).not.toHaveTextContent("n = 0");
    expect(item).not.toHaveTextContent("Unknown");
  });

  it("keeps the list short: a change with a small sample on either side is behind Show all", async () => { // invariant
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

  it("shows three changes by default, names what is hidden, and keeps focus on the button when Show all opens the list", async () => { // invariant
    open(page((snapshot) => {
      (snapshot.flow as Json).markers = [
        ...[1, 2, 3, 4, 5, 6].map((hour) => marker(`2026-11-26T0${hour}:00:00`)),
        marker("2026-11-26T07:00:00", { before: side(4) }),
        marker("2026-11-26T08:00:00", { after: side(0) }),
      ];
    }));
    mount();
    const flow = await region("Flow");
    const listed = () => within(flow.getByRole("list", { name: "Changes" })).getAllByRole("listitem");
    expect(listed()).toHaveLength(3);
    expect(flow.getByText("5 changes are hidden, 2 of them with fewer than 5 items on a side.")).toBeInTheDocument();
    const button = flow.getByRole("button", { name: "Show all 8 changes" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    button.focus();
    fireEvent.click(button);
    expect(listed()).toHaveLength(8);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(flow.getByRole("button", { name: "Show fewer" }));
    expect(listed()).toHaveLength(3);
  });
});

describe("throughput by the campaign's length (#1565 item 9)", () => { // invariant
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

  it("names member actors by their slot in the stages, the bottlenecks and the copied evidence", async () => { // invariant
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

  it("falls back to the member number, never the raw actor key, for a snapshot without names", async () => { // invariant
    open(page());
    mount();
    const went = await region("Where the time went");
    expect(went.getAllByText("Member #58").length).toBeGreaterThan(0);
    expect((await region("Top bottlenecks")).getByRole("heading", { name: /^3\.\s?Review: Member #58$/ })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/member:\d/);
  });
});

describe("the cost tile (#1565 item 13)", () => { // invariant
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

  // #1509: the unattributed usage stays in view on the tile, with its amount or its unknown reason; it is not behind the disclosure.
  it.each([
    ["unknown", (cost: Json) => { void cost }, "Unattributed: unknown cost · native log unreadable, another team shares the workspace"],
    ["available", (cost: Json) => { cost.unattributed = { value_usd: 12.5, events: 40, reasons: [] } }, "Unattributed: ≈ $12.50 · 40 usage records"],
  ] as [string, (cost: Json) => void, string][])("shows the %s unattributed usage in view, not behind Per-member details", async (_name, change, line) => {
    open(page((snapshot) => change(snapshot.cost as Json)))
    mount()
    const cost = await tile()
    const note = within(cost).getByText(line)
    expect(note.closest("details")).toBeNull()
    // The unknown members stay behind the disclosure.
    expect(within(cost).getByText(/L1 GPT-6.1 Terra Leader unknown/).closest("details")).not.toBeNull()
  })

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

describe("non-required checks by workflow (#1565 item 15)", () => {
  const files: Record<string, string> = {
    // CodeQL itself reports from its own app, not as an Actions job: no workflow file
    "Analyze (javascript-typescript)": ".github/workflows/codeql.yml", "Analyze (python)": ".github/workflows/codeql.yml",
    ...Object.fromEntries([1, 2, 3, 4].map((n) => [`Backend shard ${n} of 4`, ".github/workflows/ci.yml"])),
    ...Object.fromEntries([1, 2, 3, 4].map((n) => [`E2E shard ${n} of 4`, ".github/workflows/e2e.yml"])),
    "E2E change scope": ".github/workflows/e2e.yml",
  };
  const withPaths = (snapshot: Json) => {
    for (const row of (snapshot.ci as { non_required_checks: Json[] }).non_required_checks) {
      row.workflow_path = files[row.check_name as string] ?? null;
    }
  };

  it("shows one row per workflow with its jobs' runner time, expandable to the jobs", async () => { // invariant
    open(page(withPaths), CI_PAGE);
    mount();
    const ci = await region("CI");
    const rows = within(ci.getByRole("list", { name: "Non-required checks" })).getAllByRole("listitem")
      .filter((item) => item.parentElement?.getAttribute("aria-label") === "Non-required checks");
    expect(rows).toHaveLength(8); // three workflows and five checks without a recorded workflow file
    const backend = rows.find((row) => row.textContent?.includes(".github/workflows/ci.yml"))!;
    expect(backend).toHaveTextContent("4 jobs");
    expect(backend).toHaveTextContent("5 d 13 h"); // 110,016 + 119,015 + 121,862 + 131,114 s
    expect(backend).toHaveTextContent("n = 956");
    const jobs = within(backend).getByRole("list", { name: "Jobs of .github/workflows/ci.yml" });
    expect(within(jobs).getAllByRole("listitem")).toHaveLength(4);
    expect(backend.querySelector("details")).not.toHaveAttribute("open");
    expect(rows.find((row) => row.textContent?.includes("Hosted real-sudo attach"))).toHaveTextContent("1 h 53 min");
  });

  it("reads a workflow total as unknown when one of its jobs' runner time is unknown, never as a smaller sum", async () => { // invariant
    open(page((snapshot) => {
      withPaths(snapshot);
      const shard = (snapshot.ci as { non_required_checks: Json[] }).non_required_checks
        .find((row) => row.check_name === "Backend shard 2 of 4")!;
      shard.runner_seconds = { ...(shard.runner_seconds as Json), value: null, coverage: "unavailable", unknown_count: 238,
        unknown_reasons: ["runtime_not_recorded"] };
    }), CI_PAGE);
    mount();
    const backend = within((await region("CI")).getByRole("list", { name: "Non-required checks" })).getAllByRole("listitem")
      .find((row) => row.textContent?.includes(".github/workflows/ci.yml"))!;
    const total = backend.querySelector("summary")!;
    expect(total).toHaveTextContent("Unknown");
    expect(total).toHaveTextContent("unavailable coverage · 238 unknown · before recording, runtime not recorded");
    expect(total.textContent!.match(/before recording/g)).toHaveLength(1); // each reason once
  });

  it("never shows an unexpanded workflow expression in a check name", async () => { // invariant
    open(page((snapshot) => {
      const ci = snapshot.ci as { non_required_checks: Json[]; check_outcomes: Json[] };
      ci.non_required_checks[0].check_name = "E2E shard ${{ matrix.shard }} of ${{ strategy.job-total }}";
      ci.check_outcomes[0].check_name = "E2E shard ${{ matrix.shard }} of ${{ strategy.job-total }}";
    }), CI_PAGE);
    mount();
    const ci = await region("CI");
    expect(ci.getAllByText("E2E shard … of …").length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toContain("${{");
  });
});

describe("plain notes and friction (#1565 item 15)", () => { // invariant
  it("names each unknown reason once, also from a snapshot that repeats one", async () => {
    open(page()); // hand merges: before_recording twice (two recorders), delivery_history_missing
    mount();
    const tiles = within(await screen.findByRole("group", { name: "Headline" }));
    const hand = tiles.getByText("Hand merges").closest("div")!;
    expect(hand.textContent!.match(/ran before recording began/g)).toHaveLength(1);
    const friction = (await region("Friction")).getByText("Hand merges").closest("div")!;
    expect(friction).toHaveTextContent("before recording, delivery history missing");
    expect(friction.textContent!.match(/before recording/g)).toHaveLength(1);
  });
});

describe("the recording notice (#1565 item 15)", () => { // invariant
  it("says in one sentence when each recorder began and which measures it affects", async () => {
    open(page());
    mount();
    await screen.findByRole("group", { name: "Headline" });
    const at = (time: string) => formatServerTime(time, { dateStyle: "medium", timeStyle: "short" });
    expect(screen.getByRole("note")).toHaveTextContent(
      `Recording began during this campaign: check runs and rate limits on ${at("2026-11-26T05:48:18.382506")}, and `
      + `merge path, pull request facts and waits on decisions on ${at("2026-11-26T22:44:35.913256")}, `
      + "so the figures that use them cover only the time since.");
    expect(screen.queryByText(/before 4\.4|Recording is incomplete/)).not.toBeInTheDocument();
  });
});

describe("the recording notice for a recorder that began after the snapshot (V2 review, PR #1566)", () => { // invariant
  it("says the measure is not recorded instead of 'began during this campaign'", async () => {
    open(page((snapshot) => {
      const coverage = snapshot.recorded_coverage as Json[];
      coverage[0] = { ...coverage[0], covered: false, started_at: "2099-01-01T00:00:00", reason: null };
    }));
    mount();
    await screen.findByRole("group", { name: "Headline" });
    expect(screen.getByRole("note")).toHaveTextContent("not recorded (its recording began after this snapshot)");
  });
});

describe("waits on a decision (#1565 item 15)", () => {
  const wait = (name: string, value: number | null) => ({ name, counting_unit: "second", value, sample_count: value === null ? 0 : 666,
    unknown_count: 0, unknown_reasons: ["before_recording", "wait_attribution_incomplete"], coverage: value === null ? "unavailable" : "partial" });

  it("adds the median and the longest wait to the tile and to Friction", async () => { // invariant
    open(page((snapshot) => Object.assign(snapshot.friction as Json, {
      decision_wait_median_seconds: wait("decision_wait_median_seconds", 540),
      decision_wait_longest_seconds: wait("decision_wait_longest_seconds", 6480),
    })));
    mount();
    const tiles = within(await screen.findByRole("group", { name: "Headline" }));
    const tile = tiles.getByText("Waits on a decision").closest("div")!;
    expect(tile).toHaveTextContent("666");
    expect(tile).toHaveTextContent("22 h 42 min (partial)");
    expect(tile).toHaveTextContent("median 9 min · longest 1 h 48 min");
    const friction = await region("Friction");
    expect(friction.getByText("Median decision wait").closest("div")).toHaveTextContent("9 min");
    expect(friction.getByText("Longest decision wait").closest("div")).toHaveTextContent("n = 666 · partial coverage");
  });

  it("says nothing of a median or a longest wait that the snapshot does not have", async () => { // invariant
    open(page());
    mount();
    const tiles = within(await screen.findByRole("group", { name: "Headline" }));
    expect(tiles.getByText("Waits on a decision").closest("div")).not.toHaveTextContent(/median|longest/);
  });

  it("reads an unknown median as unknown, never as zero", async () => { // invariant
    open(page((snapshot) => Object.assign(snapshot.friction as Json, {
      decision_wait_median_seconds: wait("decision_wait_median_seconds", null),
      decision_wait_longest_seconds: wait("decision_wait_longest_seconds", null),
    })));
    mount();
    const tiles = within(await screen.findByRole("group", { name: "Headline" }));
    expect(tiles.getByText("Waits on a decision").closest("div")).toHaveTextContent("median unknown · longest unknown");
  });
});

describe("changes required where review is shown (#1565 item 15)", () => {
  it("says how often review asked for changes in the v4.4 attempts", async () => { // invariant
    open(page());
    mount();
    expect((await region("Where the time went")).getByText("Review asked for changes 181 times in 148 attempts."))
      .toBeInTheDocument();
  });

  it("says a counted zero as zero", async () => { // invariant
    open(page((snapshot) => { (snapshot.time_went as Json).changes_required = 0; }));
    mount();
    expect((await region("Where the time went")).getByText("Review asked for changes 0 times in 148 attempts."))
      .toBeInTheDocument();
  });

  it("reads a snapshot that did not count them as unknown, never zero", async () => { // invariant
    open(page((snapshot) => { delete (snapshot.time_went as Json).changes_required; }));
    mount();
    expect((await region("Where the time went")).getByText("Changes required in review: unknown, not counted in this snapshot."))
      .toBeInTheDocument();
  });
});

describe("the share column (#2114)", () => {
  it("fills each stage's share against the recorded total and marks it partial on a partial snapshot", async () => {
    open(page());
    mount();
    // Building: 267,309 s of 812,826 s recorded total
    expect((await region("Where the time went")).getByRole("row", { name: /^Building/ })).toHaveTextContent("32.9% (partial)");
  });
});
