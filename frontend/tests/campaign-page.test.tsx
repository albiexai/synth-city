import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { clearOperatorToken, getOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";
import askListRoute from "./fixtures/factory/campaign-asks-route.json";
import { formatServerTime } from "../src/lib/serverTime";
import { CampaignRecompute } from "../src/features/factory/components/campaign/CampaignRecompute";
import { clearUserSession, setUserSession } from "../src/lib/authHeaders";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

// #1491 (#1253 piece 2): the live campaign page shell and its five headline tiles. Unknown is never shown as zero.
const AS_OF = "2026-11-28T14:20:00";
const metric = (name: string, value: number | null, over = {}) => ({
  name, counting_unit: "issue", value, sample_count: 63, unknown_count: value === null ? 1 : 0,
  unknown_reasons: value === null ? ["delivery_history_missing"] : [], source: "github_membership", coverage: "full", ...over,
})
const band = (over = {}) => ({ band: "0-100", items: 41, timed: 41, median_seconds: 2280, p85_seconds: 4260, small_sample: false,
  coverage: "full", unknown_reasons: [], ...over })
const friction = (over = {}) => ({
  hand_merges: metric("hand_merges", 2, { counting_unit: "merge" }),
  decision_waits: metric("decision_waits", 23, { counting_unit: "wait" }),
  decision_wait_seconds: metric("decision_wait_seconds", 24480, { counting_unit: "second" }), ...over,
})
const stage = (group: string, name: string, actor: string, seconds: number, attempts: number, coverage = "full") => ({
  group, stage: name, actor, share_seconds: seconds, wall_seconds: seconds * 2, attempts, coverage, basis: null,
})
const timeWent = (over = {}) => ({
  items: 3, attempts: 4, unknown_items: 0, unattributed: 0, total_seconds: 14400,
  groups: { waiting: 3600, process: 1800, active: 7200 },
  group_coverage: { waiting: "full", process: "full", active: "full" },
  unaccounted_seconds: 1800, overlap_seconds: 1200, coverage: "full", unknown_reasons: [],
  stages: [
    stage("waiting", "decision", "leader", 3600, 2),
    stage("process", "required_check", "org/repo:Product CI gate", 1800, 4),
    stage("active", "building", "owner", 7200, 3),
  ],
  ...over,
})
function snapshot(over: Record<string, unknown> = {}) {
  return {
    campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: AS_OF,
    metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 3), metric("closed_without_delivery", 1)],
    recorded_coverage: [{ measure: "decision_waits", started_at: "2026-11-20T00:00:00", covered: true, reason: null }],
    item_time: { items: 41, timed: 41, coverage: "full", unknown_reasons: [], bands: [band()] },
    friction: friction(), ...over,
  }
}
function page(over: Record<string, unknown> = {}) {
  return {
    schema_version: 1, source: "live", frozen_at: null, reason: null, snapshot: snapshot(),
    campaign: { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
      team: { id: 9, name: "synth-city-v4.4" } }, ...over,
  }
}
let failing = false
function open(body: unknown, path = "/insights/retrospectives/41") {
  window.history.replaceState({}, "", path)
  return fixtureFetch((requested) => requested === "factory/campaigns/41/snapshot"
    ? (failing ? jsonResponse({ detail: "boom" }, 500) : jsonResponse(body))
    : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }))
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>)
const tiles = () => screen.getByRole("group", { name: "Headline" })
const tile = (name: string) => within(tiles()).getByText(name).closest("div")!

beforeEach(() => {
  failing = false
  resetFactoryReads()
  localStorage.setItem("theme", "dark")
  vi.stubGlobal("APP_VERSION", "0.0.0-test")
})
afterEach(() => {
  cleanup()
  clearUserSession()
  clearOperatorToken()
  resetFactoryReads()
  vi.unstubAllGlobals()
  window.history.replaceState({}, "", "/")
})

describe("the campaign page header", () => {
  it("opens at /insights/retrospectives/:campaignId and reads the snapshot route once", async () => {
    const fixture = open(page())
    mount()
    expect(await screen.findByRole("heading", { name: /label:release:v4\.4/ })).toBeInTheDocument()
    expect(fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot")).toHaveLength(1)
    expect(screen.getByText("Live")).toBeInTheDocument()
    expect(screen.getByText(/synth-city-v4\.4/)).toBeInTheDocument()
    const crumbs = screen.getByRole("navigation", { name: "Breadcrumb" })
    expect(within(crumbs).getByRole("link", { name: "Retrospectives" })).toHaveAttribute("href", "/insights/retrospectives")
  })

  it("shows a corrected selector after the Director confirms it", async () => {
    setOperatorToken("director-key");
    const original = "milestone:v4.6";
    const corrected = "milestone:v4.6 -label:clients";
    let selector = original;
    const sent: unknown[] = [];
    window.history.replaceState({}, "", "/insights/retrospectives/41");
    fixtureFetch((requested, _query, options) => {
      if (requested === "agent-teams/campaigns/41/selector" && options?.method === "PATCH") {
        sent.push(JSON.parse(String(options.body)));
        selector = corrected;
        return jsonResponse({ campaign_id: 41, selector });
      }
      if (requested === "factory/campaigns/41/snapshot") {
        return jsonResponse(page({ campaign: { ...page().campaign, selector } }));
      }
      return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Correct selector" }));
    fireEvent.change(screen.getByLabelText("New selector"), { target: { value: corrected } });
    const save = screen.getByRole("button", { name: "Save selector" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Type CORRECT to confirm"), { target: { value: "CORRECT" } });
    fireEvent.click(save);
    expect(await screen.findByRole("heading", { name: /milestone:v4\.6 -label:clients/ })).toBeInTheDocument();
    expect(sent).toEqual([{ selector: corrected, expected_selector: original, confirm: "CORRECT" }]);
  });

  it("shows a cold snapshot being built and displays its figures after polling", async () => {
    vi.useFakeTimers()
    let building = true
    window.history.replaceState({}, "", "/insights/retrospectives/41")
    const fixture = fixtureFetch((requested) => requested === "factory/campaigns/41/snapshot"
      ? jsonResponse(building ? page({ source: "building", snapshot: null, reason: "snapshot_building" }) : page())
      : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }))
    try {
      mount()
      await act(async () => { await vi.advanceTimersByTimeAsync(100) })
      expect(screen.getByText("Building the campaign snapshot…")).toHaveAttribute("role", "status")
      expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument()

      building = false
      await act(async () => { await vi.advanceTimersByTimeAsync(30000) })
      expect(screen.getByRole("group", { name: "Headline" })).toBeInTheDocument()
      expect(screen.queryByText("Building the campaign snapshot…")).not.toBeInTheDocument()
      expect(fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot")).toHaveLength(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it("has Refresh and, without the Director key, no Ask, Finish or repository picker", async () => { // invariant
    open(page())
    mount()
    await screen.findByRole("heading", { name: /label:release/ })
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /ask/i })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /finish/i })).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/repository/i)).not.toBeInTheDocument()
  })

  it("says Finished and shows the frozen date for a frozen campaign", async () => {
    open(page({ source: "frozen", frozen_at: "2026-11-27T10:00:00",
      campaign: { id: 41, selector: "label:release:v4.4", status: "finished", started_at: "2026-11-26T08:00:00",
        finished_at: "2026-11-27T09:00:00", team: null } }))
    mount()
    expect(await screen.findByText("Finished")).toBeInTheDocument()
    expect(screen.getByText(/Frozen/)).toBeInTheDocument()
    expect(screen.queryByText(/synth-city-v4\.4/)).not.toBeInTheDocument()
  })

  it("reads a bad campaign id as not found and sends no request", async () => { // invariant
    const fixture = open(page(), "/insights/retrospectives/abc")
    mount()
    expect(await screen.findByText(/does not exist/)).toBeInTheDocument()
    expect(fixture.requests.filter((r) => r.path.startsWith("factory/campaigns/"))).toHaveLength(0)
  })
})

describe("the sections", () => {
  it("gives every section an h3 title outside its surface, and nests no card in a card", async () => {
    open(page({ snapshot: snapshot({ time_went: timeWent() }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const sections = [...document.querySelectorAll("section[aria-labelledby]")]
    expect(sections.length).toBeGreaterThanOrEqual(6)
    for (const section of sections) {
      const title = within(section as HTMLElement).getAllByRole("heading", { level: 3 })[0]
      expect(section.children[0].contains(title), `${title.textContent} sits in the header row`).toBe(true)
    }
    const nested = [...document.querySelectorAll(".bg-card")].filter((card) => card.parentElement?.closest(".bg-card"))
    expect(nested.map((card) => card.textContent?.slice(0, 40))).toEqual([])
  })
})

describe("the CI header", () => {
  it("states a count only as far as the snapshot records the check history", async () => { // invariant
    const ci = (coverage: string) => ({
      observed_checks: metric("observed_checks", coverage === "unavailable" ? null : 0, { coverage }),
      item_time_share: metric("ci_share", null, { coverage }), slowest_required_check: null,
      queue_under_load: { quiet_queue_seconds: metric("quiet", null), loaded_queue_seconds: metric("loaded", null) },
      required_checks: [], non_required_checks: [], check_outcomes: [],
    })
    for (const [coverage, header] of [["unavailable", "CI"], ["partial", "CI0 required checks · 0 other, as observed"], ["full", "CI0 required checks · 0 other"]]) {
      cleanup()
      resetFactoryReads()
      open(page({ snapshot: snapshot({ ci: ci(coverage) }) }))
      mount()
      const section = await screen.findByRole("region", { name: "CI" })
      expect(section.children[0].textContent, coverage).toBe(header)
    }
  })
})

describe("where the time went", () => {
  const section = () => screen.findByRole("region", { name: "Where the time went" })
  const stageRow = (name: RegExp) => screen.getByRole("row", { name })

  it.each(["live", "frozen"])("reconciles the split and compares the credited stages on one scale in a %s snapshot", async (source) => { // invariant
    open(page({ source, snapshot: snapshot({ time_went: timeWent() }) }))
    mount()
    const view = within(await section())
    expect(view.getByText(/4 h of recorded item time/)).toBeInTheDocument()
    const split = view.getByRole("img", { name: "Recorded item time by group" })
    expect(Array.from(split.children, (segment) => (segment as HTMLElement).style.width))
      .toEqual(["25%", "12.5%", "50%", "12.5%"])

    const decisions = stageRow(/Leader decisions/)
    const checks = stageRow(/Required checks/)
    const building = stageRow(/Building/)
    expect(decisions.querySelector("[style]")).toHaveStyle({ width: "50%" })
    expect(checks.querySelector("[style]")).toHaveStyle({ width: "25%" })
    expect(building.querySelector("[style]")).toHaveStyle({ width: "100%" })
    expect(within(decisions).getByRole("cell", { name: "1 h" })).toBeInTheDocument()
    expect(within(checks).getByRole("cell", { name: "org/repo:Product CI gate" })).toBeInTheDocument()
    expect(within(checks).getByRole("cell", { name: "4" })).toBeInTheDocument()
    expect(within(building).getByRole("cell", { name: "50%" })).toBeInTheDocument()
    expect(building).not.toHaveTextContent("partial") // a full row of a full total is never marked partial (#2114)
    expect(stageRow(/Unaccounted/)).toHaveTextContent("30 min")
    fireEvent.click(view.getByRole("link", { name: "Audit log" }))
    expect(await screen.findByRole("heading", { name: "Audit page stub" })).toBeInTheDocument()
  })

  it("keeps partial timings explicit and suppresses unavailable stage values", async () => { // invariant
    open(page({ snapshot: snapshot({ time_went: timeWent({
      coverage: "partial", unknown_items: 1, unknown_reasons: ["decision_waits: recording_started_late"],
      groups: { waiting: 3600, process: null, active: 0 },
      group_coverage: { waiting: "partial", process: "unavailable", active: "partial" },
      stages: [stage("waiting", "decision", "leader", 3600, 2, "partial"),
        stage("process", "required_check", "albiexai/synth-city[github-actions]:Full backend regression tests", 28800, 1, "unavailable"),
        stage("active", "building", "owner", 0, 0, "partial")],
    }) }) }))
    mount()
    const view = within(await section())
    expect(view.getByText(/partial coverage/i)).toHaveTextContent(/1 item.*recording started late/i)
    expect(stageRow(/Leader decisions/)).toHaveTextContent(/1 h.*partial/i)
    expect(stageRow(/Leader decisions/).querySelector("[style]")).toHaveStyle({ width: "100%" })
    expect(stageRow(/Required checks/)).toHaveTextContent(/unknown/i)
    // #2114 item 3c: a required check is named by its check name in the figure, never by its raw actor key
    expect(within(stageRow(/Required checks/)).getByRole("cell", { name: "Full backend regression tests" })).toBeInTheDocument()
    expect(view.queryByText(/\[github-actions\]/)).not.toBeInTheDocument()
    expect(stageRow(/Required checks/)).not.toHaveTextContent("8 h")
    expect(stageRow(/Required checks/).querySelector("[style]")).toBeNull()
    expect(stageRow(/Building/)).toHaveTextContent(/partial/i)
    expect(stageRow(/Building/)).not.toHaveTextContent("under 1 min")
    expect(view.queryByText("25%")).not.toBeInTheDocument() // a share of a partial total is never bare
    expect(stageRow(/Leader decisions/)).toHaveTextContent("25% (partial)")
    expect(Array.from(view.getByRole("img").children, (segment) => (segment as HTMLElement).style.width))
      .toEqual(["25%", "12.5%"])
    expect(view.getByText(/unfilled part of the bar has unavailable stage attribution/)).toBeInTheDocument()
  })

  it("fills the Share column against a partial total, marked partial, and keeps a dash only for an unknown stage", async () => { // invariant
    open(page({ snapshot: snapshot({ time_went: timeWent({
      coverage: "partial", unknown_items: 1, unknown_reasons: ["decision_waits: recording_started_late"],
      stages: [stage("waiting", "decision", "leader", 3600, 2), // full row, partial total: this row showed a dash
        stage("process", "required_check", "org/repo:Product CI gate", 1800, 4, "unavailable"),
        stage("active", "building", "owner", 7200, 3, "partial")],
    }) }) }))
    mount()
    await section()
    const share = (name: RegExp) => within(stageRow(name)).getAllByRole("cell").map((cell) => cell.textContent).find((text) => /%|—/.test(text ?? "") && !/^\d+$/.test(text ?? ""))
    expect(share(/Leader decisions/)).toBe("25% (partial)")
    expect(share(/Building/)).toBe("50% (partial)")
    expect(stageRow(/Required checks/)).not.toHaveTextContent("%")
    expect(within(stageRow(/Required checks/)).getAllByRole("cell").some((cell) => cell.textContent === "—")).toBe(true)
  })

  it.each([
    { time_went: undefined },
    { time_went: timeWent({ coverage: "unavailable", total_seconds: null, groups: {}, unaccounted_seconds: null,
      stages: [], unknown_items: 1, unknown_reasons: ["no_attempt_recorded"] }) },
  ])("shows unknown without a chart when item time is missing", async ({ time_went }) => { // invariant
    open(page({ source: "frozen", snapshot: snapshot({ time_went }) }))
    mount()
    const view = within(await section())
    expect(view.getByText(/unknown.*item time/i)).toBeInTheDocument()
    expect(view.queryByRole("img")).not.toBeInTheDocument()
    expect(view.queryByText(/under 1 min|0 s/)).not.toBeInTheDocument()
    expect(view.getByRole("link", { name: "Audit log" })).toHaveAttribute("href", "/insights/audit")
    if (time_went) {
      expect(view.getByRole("table")).toHaveTextContent(/Waiting on someone\s*Unknown.*Process\s*Unknown.*Active\s*Unknown/)
      expect(stageRow(/Unaccounted/)).toHaveTextContent("Unknown")
    }
  })

  // #1563: the totals are sums over the items, so they say so and give each total its average per item.
  const legend = (view: ReturnType<typeof within>, name: string) =>
    view.getAllByRole("listitem").find((item) => item.textContent?.startsWith(name))

  it("says the totals are summed across the items and gives each one its average per item", async () => {
    open(page({ snapshot: snapshot({ time_went: timeWent({ items: 2, attempts: 3 }) }) }))
    mount()
    const view = within(await section())
    expect(view.getByText("4 h of recorded item time, summed across 2 items · 2 h per item on average · 3 attempts")).toBeInTheDocument()
    expect(legend(view, "Waiting on someone")).toHaveTextContent(/^Waiting on someone 1 h · 25% · 30 min per item$/)
    expect(legend(view, "Process")).toHaveTextContent(/^Process 30 min · 12\.5% · 15 min per item$/)
    expect(legend(view, "Active")).toHaveTextContent(/^Active 2 h · 50% · 1 h per item$/)
    expect(legend(view, "Unaccounted")).toHaveTextContent(/^Unaccounted 30 min · 12\.5% · 15 min per item$/)
    expect(stageRow(/^Waiting on someone/)).toHaveTextContent(/1 h · 30 min per item$/)
    expect(stageRow(/^Active/)).toHaveTextContent(/2 h · 1 h per item$/)
    expect(view.getByText("Times are summed across items. Stage bars share one scale across groups.")).toBeInTheDocument()
    // #1845: a snapshot without the reasons (before v16) shows Unaccounted alone, with no empty breakdown
    expect(view.getByRole("table").querySelectorAll("tfoot tr")).toHaveLength(1)
  })

  it("lists why the unaccounted time is unaccounted, largest first, never as a stage", async () => { // #1845
    open(page({ snapshot: snapshot({ time_went: timeWent({
      unaccounted_by_reason: { "decision_waits: recording_started_late": 600, no_recorded_interval: 1200 },
    }) }) }))
    mount()
    const view = within(await section())
    const rows = Array.from(view.getByRole("table").querySelectorAll("tfoot tr"))
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringMatching(/^Unaccounted30 min/), "No recorded interval20 min", "Decision waits: recording started late10 min"])
    for (const row of rows.slice(1)) {
      expect(row.querySelector("[style]")).toBeNull()  // no bar
      expect(row.textContent).not.toMatch(/%|per item/)  // no share, no average
    }
  })

  it("keeps a partial average a lower bound and gives an unknown or empty partial group no average", async () => {
    open(page({ snapshot: snapshot({ time_went: timeWent({
      items: 2, coverage: "partial", unknown_items: 1, unknown_reasons: ["check_runs: recording_not_installed"],
      groups: { waiting: 3600, process: null, active: 0 },
      group_coverage: { waiting: "partial", process: "unavailable", active: "partial" },
    }) }) }))
    mount()
    const view = within(await section())
    expect(legend(view, "Waiting on someone")).toHaveTextContent(/^Waiting on someone 1 h \(partial\) · 30 min per item \(partial\)$/)
    expect(legend(view, "Process")).toHaveTextContent(/^Process Unknown$/)
    expect(legend(view, "Active")).toHaveTextContent(/^Active Partial · no time recorded$/)
    expect(stageRow(/^Process/)).not.toHaveTextContent(/per item/)
    expect(stageRow(/^Active/)).not.toHaveTextContent(/per item/)
    expect(view.getByText(/1 item has unknown time/)).toBeInTheDocument()
  })
})

describe("the five headline tiles", () => {
  it("shows merged against scope with its percent, deferred and closed without delivery", async () => { // invariant
    open(page())
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const merged = within(tile("Merged against scope"))
    expect(merged.getByText("41")).toBeInTheDocument()
    expect(merged.getByText(/of 63/)).toBeInTheDocument()
    expect(merged.getByText(/65%/)).toBeInTheDocument()
    expect(merged.getByText(/3 deferred/)).toBeInTheDocument()
    expect(merged.getByText(/1 closed without delivery/)).toBeInTheDocument()
    expect(merged.queryByText(/another factory/)).not.toBeInTheDocument()
  })

  it("shows the issues of another factory beside the scope", async () => { // invariant
    open(page({ snapshot: snapshot({ metrics: [metric("issues_in_scope", 39), metric("merged", 12),
      metric("with_another_factory", 24)] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Merged against scope")).toHaveTextContent("24 with another factory, not counted")
  })

  it("shows an unknown merged count with its reason and never a zero", async () => { // invariant
    open(page({ snapshot: snapshot({ metrics: [metric("issues_in_scope", 63), metric("merged", null),
      metric("deferred", 3), metric("closed_without_delivery", 1)] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const merged = tile("Merged against scope")
    expect(merged).toHaveTextContent("unknown")
    expect(merged).toHaveTextContent("delivery history missing")
    expect(within(merged).queryByText(/^0$/)).not.toBeInTheDocument()
    expect(merged).not.toHaveTextContent("%")
  })

  it("marks a partial count and says how many outcomes are unknown", async () => { // invariant
    open(page({ snapshot: snapshot({ metrics: [metric("issues_in_scope", 63),
      metric("merged", 41, { coverage: "partial", unknown_count: 2, unknown_reasons: ["delivery_history_missing"] }),
      metric("deferred", 3), metric("closed_without_delivery", 1)] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Merged against scope")).toHaveTextContent(/partial/)
    expect(tile("Merged against scope")).toHaveTextContent(/2 unknown/)
    expect(tile("Merged against scope")).not.toHaveTextContent("%") // a partial count gives no percent
  })

  it("shows item time by size band with its n, p85 and small sample label", async () => { // invariant
    open(page({ snapshot: snapshot({ item_time: { items: 5, timed: 4, coverage: "partial", unknown_reasons: ["delivery_history_missing"],
      bands: [band({ items: 5, timed: 4, small_sample: true }), band({ band: "101-400", items: 0, timed: 0, median_seconds: null, p85_seconds: null })] } }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const time = tile("Item time, dispatch to merge")
    expect(time).toHaveTextContent("38 min")
    expect(time).toHaveTextContent(/0-100 lines · p85 1 h 11 min · n = 4 · small sample/)
    expect(time).toHaveTextContent(/partial/)
  })

  it("shows item time as unknown with its reason when the snapshot has none", async () => { // invariant
    open(page({ snapshot: snapshot({ item_time: null }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Item time, dispatch to merge")).toHaveTextContent(/unknown · the snapshot has no item time/)
  })

  it("shows cost as unknown with cost_not_recorded when the snapshot has no cost section", async () => { // invariant
    open(page())
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Cost so far (API-equivalent)")).toHaveTextContent(/unknown · the cost is not recorded yet/)
  })

  it("shows a recorded partial cost with its coverage, unknown member and price date", async () => { // invariant
    open(page({ snapshot: snapshot({ cost: { value_usd: 412.4, coverage: "partial", members_total: 7, members_known: 6,
      unknown_members: [{ member: "B3", reason: "harness_not_read" }], prices_as_of: "2026-11-15", reasons: [] } }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const cost = tile("Cost so far (API-equivalent)")
    expect(cost).toHaveTextContent(/≈ \$412/)
    expect(cost).toHaveTextContent("partial")
    expect(cost).toHaveTextContent(/covers 6 of 7 members · prices as of 2026-11-15/)
    expect(cost).toHaveTextContent(/B3 unknown: its harness is not read yet/)
  })

  it.each([[2, 39], [0, 9]])("shows hand merges against the classified pull requests, not the delivered issues: %i of %i", async (merges, classified) => { // invariant, #2114
    open(page({ snapshot: snapshot({ friction: friction({ hand_merges: metric("hand_merges", merges, { counting_unit: "pull_request", sample_count: classified }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const sentence = `${merges} of ${classified} classified pull requests were merged by hand` // never "none classified"
    expect(tile("Hand merges")).toHaveTextContent(new RegExp(`${merges}\\s*of ${classified} classified pull requests were merged by hand`))
    expect(screen.getByRole("group", { name: /^Hand merges:/ }).getAttribute("aria-label")).toContain(sentence)
    expect(tile("Hand merges")).toHaveTextContent(/merged outside Synth City, by a person or a bot/)
    expect(tile("Hand merges")).not.toHaveTextContent(/of 41/) // 41 is the delivered issues: two can share one pull request
    expect(tile("Waits on a decision")).toHaveTextContent(/23/)
    expect(tile("Waits on a decision")).toHaveTextContent(/6 h 48 min/)
  })
  it("says how many pull requests are classified and how many are unknown when hand merges are partial", async () => { // invariant
    open(page({ snapshot: snapshot({ friction: friction({ hand_merges: metric("hand_merges", 1, {
      counting_unit: "pull_request", sample_count: 3, coverage: "partial", unknown_count: 2, unknown_reasons: ["merge_path_unknown"] }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Hand merges")).toHaveTextContent(/1\s*partial\s*of 3 classified pull requests were merged by hand/)
    expect(tile("Hand merges")).not.toHaveTextContent("pull requests classified")
    expect(tile("Hand merges")).toHaveTextContent(/partial/)
    expect(tile("Hand merges")).toHaveTextContent(/2 unknown · merge path unknown/)
  })
  it("keeps an occupied size band whose timing is unknown, with its n and its reason", async () => { // invariant
    open(page({ snapshot: snapshot({ item_time: { items: 2, timed: 1, coverage: "partial", unknown_reasons: ["delivery_history_missing"],
      bands: [band({ items: 1, timed: 1 }), band({ band: "101-400", items: 1, timed: 0, median_seconds: null, p85_seconds: null,
        coverage: "partial", unknown_reasons: ["delivery_history_missing"] })] } }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const time = tile("Item time, dispatch to merge")
    expect(time).toHaveTextContent("38 min")
    expect(time).toHaveTextContent(/101-400 lines: unknown · delivery history missing · 0 of 1 timed/)
    // #1571 part 3: one summary line gives each band's median or "unknown", and the details sit behind it.
    expect(within(time).getByText("0-100 lines 38 min · 101-400 lines unknown").closest("details")).not.toHaveAttribute("open")
  })

  it("keeps every occupied band with its n and reason when no band has a timing", async () => { // invariant
    open(page({ snapshot: snapshot({ item_time: { items: 3, timed: 0, coverage: "unavailable", unknown_reasons: ["dispatch_not_recorded"],
      bands: [band({ items: 2, timed: 0, median_seconds: null, p85_seconds: null, coverage: "unavailable" }),
        band({ band: "101-400", items: 1, timed: 0, median_seconds: null, p85_seconds: null, coverage: "unavailable" })] } }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const time = tile("Item time, dispatch to merge")
    expect(time).toHaveTextContent(/0-100 lines: unknown · dispatch not recorded · 0 of 2 timed/)
    expect(time).toHaveTextContent(/101-400 lines: unknown · dispatch not recorded · 0 of 1 timed/)
    // The section says unavailable, so the tile says unavailable: "partial" is for partial coverage only.
    expect(time).toHaveTextContent(/unavailable/)
    expect(time).not.toHaveTextContent(/partial/)
  })

  it("labels an unavailable figure unavailable and a partial one partial", async () => { // invariant
    const unavailable = { coverage: "unavailable", unknown_count: 3 }
    open(page({ snapshot: snapshot({ metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 3),
      metric("closed_without_delivery", 1, unavailable)] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Merged against scope")).toHaveTextContent(/1 closed without delivery \(unavailable, 3 unknown\)/)
    expect(tile("Merged against scope")).not.toHaveTextContent(/partial/)
  })

  it("shows the generic unknown state when no band holds an item", async () => { // invariant
    open(page({ snapshot: snapshot({ item_time: { items: 0, timed: 0, coverage: "full", unknown_reasons: [],
      bands: [band({ items: 0, timed: 0, median_seconds: null, p85_seconds: null })] } }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Item time, dispatch to merge")).toHaveTextContent(/unknown · no item has a recorded time/)
    expect(tile("Item time, dispatch to merge")).not.toHaveTextContent(/lines:/)
  })

  it("keeps the coverage and the unknown count with each secondary figure", async () => { // invariant
    const partial = { coverage: "partial", unknown_count: 2, unknown_reasons: ["delivery_history_missing"] }
    open(page({ snapshot: snapshot({ metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 3),
      metric("closed_without_delivery", 1, partial)],
    friction: friction({ decision_wait_seconds: metric("decision_wait_seconds", 24480, { coverage: "partial", unknown_count: 1,
      unknown_reasons: ["wait_attribution_incomplete"] }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Merged against scope")).toHaveTextContent(/1 closed without delivery \(partial, 2 unknown\)/)
    expect(tile("Merged against scope")).toHaveTextContent(/3 deferred(?! \()/) // a full count carries no note
    expect(tile("Waits on a decision")).toHaveTextContent(/6 h 48 min \(partial, 1 unknown\)/)
    // The spoken name says which part is partial: the count is full, the time is not.
    expect(screen.getByRole("group", { name: "Waits on a decision: 23 waits, 6 h 48 min, time partial" })).toBeInTheDocument()
  })

  it("says the wait time is unknown, with its reason, when the count is known and the duration is not", async () => { // invariant
    open(page({ snapshot: snapshot({ friction: friction({ decision_wait_seconds: metric("decision_wait_seconds", null,
      { unknown_reasons: ["wait_attribution_incomplete"] }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Waits on a decision")).toHaveTextContent(/23/)
    expect(tile("Waits on a decision")).toHaveTextContent(/time unknown · wait attribution incomplete/)
    expect(screen.getByRole("group", { name: "Waits on a decision: 23 waits, time unknown" })).toBeInTheDocument()
  })

  it("shows both friction tiles as unknown, never zero, for a version that has no friction section", async () => { // invariant
    open(page({ snapshot: snapshot({ friction: null }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    for (const name of ["Hand merges", "Waits on a decision"]) {
      expect(tile(name)).toHaveTextContent(/unknown · the snapshot has no friction measures/)
      expect(within(tile(name)).queryByText(/^0$/)).not.toBeInTheDocument()
    }
  })

  it("shows an unknown friction value with its reason", async () => { // invariant
    open(page({ snapshot: snapshot({ friction: friction({ hand_merges: metric("hand_merges", null, { unknown_reasons: ["merge_path_not_recorded"] }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(tile("Hand merges")).toHaveTextContent(/unknown · merge path not recorded/)
  })
})

describe("the page states", () => {
  it("says what is loading while the first read runs", async () => {
    open(page())
    mount()
    expect(screen.getByRole("status")).toHaveTextContent("Reading the campaign snapshot…")
    await screen.findByRole("group", { name: "Headline" })
  })

  it("keeps the last snapshot and offers Retry when a later read fails", async () => { // invariant
    const fixture = open(page())
    mount()
    await screen.findByRole("group", { name: "Headline" })
    failing = true
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }))
    const note = await screen.findByText(/The latest read failed/)
    expect(note).toHaveTextContent(/Showing the snapshot of/)
    expect(tiles()).toBeInTheDocument()
    failing = false
    const before = fixture.requests.length
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(fixture.requests.length).toBeGreaterThan(before))
    await waitFor(() => expect(screen.queryByText(/The latest read failed/)).not.toBeInTheDocument())
  })

  it("reads the snapshot every 30 seconds, as any live read, not every 15", async () => { // invariant
    vi.useFakeTimers()
    try {
      const fixture = open(page())
      mount()
      await act(async () => { await vi.advanceTimersByTimeAsync(100) })
      const reads = () => fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length
      expect(reads()).toBe(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(16000) })
      expect(reads()).toBe(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(reads()).toBe(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it("says a campaign that does not exist does not exist", async () => { // invariant
    window.history.replaceState({}, "", "/insights/retrospectives/41")
    fixtureFetch(() => jsonResponse({ detail: "resource_not_found" }, 404))
    mount()
    expect(await screen.findByText(/does not exist/)).toBeInTheDocument()
  })

  it("keeps the header and shows the reason when no snapshot is stored", async () => { // invariant
    open(page({ source: "unavailable", snapshot: null, reason: "no_snapshot",
      campaign: { id: 41, selector: "label:release:v4.4", status: "finished", started_at: "2026-11-26T08:00:00",
        finished_at: "2026-11-27T09:00:00", team: null } }))
    mount()
    expect(await screen.findByRole("heading", { name: /label:release/ })).toBeInTheDocument()
    expect(screen.getByText(/No snapshot is available/)).toHaveTextContent("no snapshot recorded")
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument()
  })

  it("explains an unreadable stored version with its own reason", async () => { // invariant
    open(page({ source: "unavailable", snapshot: null, reason: "snapshot_invalid" }))
    mount()
    expect(await screen.findByText(/No snapshot is available/)).toHaveTextContent("the stored snapshot cannot be read")
  })

  it("names only the measures that were not recorded, in one notice", async () => { // invariant
    const entry = (measure: string, covered: boolean, reason: string | null) => ({ measure, started_at: "2026-11-20T00:00:00", covered, reason })
    open(page({ snapshot: snapshot({ recorded_coverage: [entry("check_runs", true, null), entry("decision_waits", true, null),
      entry("rate_limit_windows", false, "before_recording")] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const note = screen.getByRole("note")
    expect(screen.getAllByRole("note")).toHaveLength(1)
    // #1565: one plain sentence that says when recording began and for which measures
    expect(note).toHaveTextContent(new RegExp(`^Recording began during this campaign: rate limits on ${formatServerTime(
      "2026-11-20T00:00:00", { dateStyle: "medium", timeStyle: "short" })}, so the figures that use them cover only the time since\\.$`))
    expect(note).not.toHaveTextContent(/check runs|waits on decisions/)
    expect(screen.queryByText(/before 4\.4/)).not.toBeInTheDocument()
  })

  it("names the measures whose recording began after the campaign, not a version", async () => { // invariant
    const entry = (measure: string, covered: boolean) => ({ measure, started_at: "2026-11-27T00:00:00", covered, reason: covered ? null : "before_recording" })
    open(page({ snapshot: snapshot({ recorded_coverage: [entry("check_runs", true), entry("pull_request_facts", false),
      entry("decision_waits", false), entry("rate_limit_windows", false)] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(screen.getByRole("note")).toHaveTextContent(
      /^Recording began during this campaign: pull request facts, waits on decisions and rate limits on .+, so the figures that use them cover only the time since\.$/)
    expect(screen.getByRole("note")).not.toHaveTextContent(/4\.4/)
  })

  it("says that a recorder that is not installed is not recorded, with no start time", async () => { // invariant
    open(page({ snapshot: snapshot({ recorded_coverage: [
      { measure: "merge_path", started_at: null, covered: false, reason: "recording_not_installed" }] }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(screen.getByRole("note")).toHaveTextContent(
      "Merge path is not recorded (recording is not installed), so the figures that use them show unknown.")
    expect(screen.queryByText(/began during/)).not.toBeInTheDocument()
  })

  it("gives one note for a campaign whose recording began during it and keeps the counts", async () => { // invariant
    open(page({ snapshot: snapshot({ recorded_coverage: [
      { measure: "decision_waits", started_at: "2026-11-27T00:00:00", covered: false, reason: "before_recording" }],
      friction: friction({ hand_merges: metric("hand_merges", null, { unknown_reasons: ["before_recording"] }),
        decision_waits: metric("decision_waits", null, { unknown_reasons: ["before_recording"] }),
        decision_wait_seconds: metric("decision_wait_seconds", null, { unknown_reasons: ["before_recording"] }) }) }) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    expect(screen.getAllByText(/Recording began during this campaign/)).toHaveLength(1)
    expect(tile("Merged against scope")).toHaveTextContent("41")
    expect(tile("Waits on a decision")).toHaveTextContent(/unknown · ran before recording began/)
  })
})

describe("flow and size", () => {
  it.each(["live", "frozen"])("shows weeks, marker samples, size coverage and team-wide Mail on %s reads", async (source) => { // invariant
    const flow = {
      merges: 2, unknown_merges: 1, coverage: "partial", marker_coverage: "partial",
      unknown_reasons: ["merge_time_not_recorded"],
      weeks: [{ week_start: "2026-11-23", merges: 2, partial: true }],
      markers: [{ at: "2026-11-27T10:00:00Z", source: "test", fields: ["effort_limit_minutes"],
        before: { items: 2, median_seconds: 1800, small_sample: true },
        after: { items: 0, median_seconds: null, small_sample: false }, straddling: 1, unknown: 1 }],
    };
    const measure = { items: 2, median: 12.5, largest: 20, unknown: 1, coverage: "partial",
      unknown_reasons: ["pull_request_facts_missing"] };
    const size = { prs_merged: 2, prs_coverage: "partial", unknown_prs: 1, lines: measure,
      files: { ...measure, items: 0, median: null, largest: null, coverage: "unavailable" },
      team_size: 6, team_size_basis: "current_configured_slots_including_disabled",
      model_changes: null, member_changes: null, changes_reason: "slot_history_not_recorded",
      mail_messages: 3, mail_by_role: [{ role: "leader", messages: 3 }],
      mail_scope: "team", mail_excludes: "campaign_asks_and_replies",
      coverage: "partial", unknown_reasons: [] };
    open(page({ source, frozen_at: source === "frozen" ? AS_OF : null, snapshot: snapshot({ flow, size }) }));
    mount();
    const flowRegion = await screen.findByRole("region", { name: "Flow" });
    fireEvent.click(within(flowRegion).getByText("Weekly merge counts"));
    expect(flowRegion).toHaveTextContent("2 observed merges · partial week");
    expect(flowRegion).toHaveTextContent("1 merge without a recorded week");
    // #1565: a change with a small sample on a side waits behind Show all
    expect(flowRegion).not.toHaveTextContent("30 min · n = 2");
    fireEvent.click(within(flowRegion).getByRole("button", { name: "Show the change" }));
    expect(flowRegion).toHaveTextContent("30 min · n = 2");
    expect(flowRegion).toHaveTextContent("Small sample");
    expect(flowRegion).toHaveTextContent("AfterNo item dispatched and merged since");
    expect(flowRegion).toHaveTextContent("Excluded 1 across the change and 1 with unknown time");
    const href = within(flowRegion).getByRole("link", { name: "Audit log for configuration changes" }).getAttribute("href")!;
    expect(new URL(href, window.location.origin).searchParams.get("campaignTeam")).toBe("9");
    const sizeRegion = screen.getByRole("region", { name: "Size" });
    expect(sizeRegion).toHaveTextContent("2 · lower bound · 1 unresolved");
    expect(sizeRegion).toHaveTextContent("Median 12.5 · largest 20");
    expect(sizeRegion).toHaveTextContent("Median unknown · largest unknown");
    expect(sizeRegion).toHaveTextContent("6 · includes disabled slots");
    expect(sizeRegion).not.toHaveTextContent("Recorded queue time at the dispatch limit");
    expect(sizeRegion).toHaveTextContent("slot changes are not recorded yet");
    expect(sizeRegion).toHaveTextContent("3 · team-wide · excludes campaign asks and replies");
    expect(within(sizeRegion).getByRole("list", { name: "Agent Mail by sender role" })).toHaveTextContent("leader 3");
  });

  // #1570 / #1883: each marker shows its stages past the threshold, its mapped stage and the CI share, before and after
  const side = (items: number, median: number | null, coverage = "full", reasons: string[] = []) => ({
    items, median_seconds: median, coverage, unknown_reasons: reasons });
  const shareSide = (items: number, share: number | null, coverage = "full", reasons: string[] = []) => ({
    items, share, coverage, unknown_reasons: reasons });
  const stage = (name: string, before: object, after: object, changed: boolean, mapped = false) => ({
    stage: name, before, after, changed, mapped, shown: changed || mapped }); // shown as the backend sets it
  const marker = (fields: string[], extra: object) => ({
    at: "2026-11-27T10:00:00Z", source: "agent_teams.update_github_scope", fields,
    before: { items: 6, median_seconds: 7200, small_sample: false },
    after: { items: 6, median_seconds: 3600, small_sample: false }, straddling: 0, unknown: 0, ...extra });
  const flowOf = (markers: object[], extra: object = {}) => ({
    merges: 12, unknown_merges: 0, coverage: "full", marker_coverage: "full", unknown_reasons: [],
    weeks: [{ week_start: "2026-11-23", merges: 12, partial: true }], markers, ...extra });
  const openFlow = async (flow: object) => {
    open(page({ snapshot: snapshot({ flow }) }));
    mount();
    return screen.findByRole("region", { name: "Flow" });
  };

  it("a review-setting marker reads its review waits and the CI share before and after, with n", async () => {
    const region = await openFlow(flowOf([marker(["max_approval_rounds"], {
      stages: [
        stage("review", side(2, 1800), side(2, 600), true, true), // changed and the setting's stage
        stage("required_check", side(2, 600), side(2, 600), false),
        stage("decision", side(2, 0), side(2, 0), false),
        stage("rework", side(0, null, "unavailable", ["stage_not_recorded"]),
          side(0, null, "unavailable", ["stage_not_recorded"]), false),
      ],
      ci_share: { before: shareSide(2, 0.18), after: shareSide(2, 0.29) },
    })]));
    expect(region).toHaveTextContent("Item time · median 2 h → 1 h (n 6 → 6)"); // compact on a v19 marker (#1848's target)
    fireEvent.click(within(region).getByText("Stage waits and CI share (2)")); // a closed details control
    const rows = within(region).getByRole("list", { name: "Stage waits and CI share" });
    expect(within(rows).getAllByRole("listitem").map((row) => row.textContent)).toEqual([
      "Review · median 30 min → 10 min (n 2 → 2)", "CI share · 18% → 29% (n 2 → 2)"]);
    expect(rows).not.toHaveTextContent(/Required checks|Decisions|Rework/); // not past the threshold, not mapped
  });

  it("an unrecorded stage and an empty side read as recorded, never as 0", async () => {
    const region = await openFlow(flowOf([marker(["max_continuation_revisions"], {
      after: { items: 0, median_seconds: null, small_sample: false },
      stages: [
        stage("review", side(6, 1800), side(0, null, "unavailable", ["no_item_dispatched_and_merged_since"]), true),
        // V1 review 6149310325: an incomplete sample can move either way, so it is observed, never a lower bound
        stage("decision", side(6, 2400, "partial", ["no_attempt_recorded"]),
          side(0, null, "unavailable", ["no_item_dispatched_and_merged_since"]), true),
        stage("rework", side(0, null, "unavailable", ["stage_not_recorded"]),
          side(0, null, "unavailable", ["stage_not_recorded"]), false, true),
      ],
      ci_share: { before: shareSide(0, null, "unavailable", ["required_checks_not_reconciled_with_attempt_intervals"]),
        after: shareSide(0, null, "unavailable", ["no_item_dispatched_and_merged_since"]) },
    })]));
    fireEvent.click(within(region).getByRole("button", { name: "Show the change" }));
    expect(region).toHaveTextContent("Item time · median 2 h → no item dispatched and merged since (n 6 → 0)");
    fireEvent.click(within(region).getByText("Stage waits and CI share (4)"));
    const rows = within(region).getByRole("list", { name: "Stage waits and CI share" });
    const [review, decision, rework, share] = within(rows).getAllByRole("listitem").map((row) => row.textContent ?? "");
    expect(review).toBe("Review · median 30 min → no item dispatched and merged since (n 6 → 0)");
    expect(decision).toBe("Decisions · median 40 min (observed, partial coverage) → no item dispatched and merged since (n 6 → 0)");
    expect(rework).toBe("Rework · not recorded (stage not recorded) · n 0 → 0"); // the counts kept (V1 review 6149310325)
    expect(rows).not.toHaveTextContent("lower bound");
    expect(share).toBe("CI share · not recorded (required checks not reconciled with attempt intervals) → no item dispatched "
      + "and merged since (n 0 → 0)");
    expect(rows).not.toHaveTextContent(/\b0 min|\b0%/);
  });

  // V1 review 6149310325: the frozen snapshot endpoint normalizes an older marker to stages [] and ci_share null
  it.each([["without the fields", {}], ["as the API normalizes it", { stages: [], ci_share: null }]])(
    "a marker from before the stage fields renders as before, %s", async (_, fields) => {
    const region = await openFlow(flowOf([marker(["max_approval_rounds"], fields)]));
    expect(within(region).queryByRole("list", { name: "Stage waits and CI share" })).toBeNull();
    expect(within(region).queryByText(/Item time ·/)).toBeNull(); // the two-column comparison, as before
    expect(region).toHaveTextContent("2 h · n = 6");
    expect(region).toHaveTextContent("1 h · n = 6");
  });

  it.each([["with", true], ["without", false]])("the comparison's limits are disclosed %s marker_limits", async (_, limited) => {
    const region = await openFlow(flowOf([marker(["max_approval_rounds"], {})], limited ? {
      marker_limits: ["required_check_changes_not_marker_sources", "decision_waits_share_pause_overlap"] } : {}));
    const disclosure = "Required-check changes are not recorded as change markers yet. A decision wait shares any overlap with a pause.";
    if (limited) expect(region).toHaveTextContent(disclosure);
    else expect(region).not.toHaveTextContent("Required-check changes are not recorded");
  });

  // #1854: the queue before dispatch, outside item time, and its four-way split (#1852)
  const queuedOf = (extra: object = {}) => ({
    items: 12, median_seconds: 10800, p85_seconds: 18000, small_sample: false, open: 2, unknown: 1, coverage: "full",
    unknown_reasons: [], basis: "from admission to the first dispatch; outside item time",
    split: { at_limit_seconds: 14400, below_limit_seconds: 7200, paused_seconds: 0, unknown_seconds: 1800,
      unknown_reasons: ["before_lease_coverage"] }, ...extra });

  it("the queue measure shows its median, p85 and n outside item time, and each part of the split with its time", async () => {
    const region = await openFlow(flowOf([], { queued: queuedOf() }));
    const summary = within(region).getByText(/^Queued before dispatch/);
    expect(summary).toHaveTextContent("Queued before dispatch · median 3 h · p85 5 h · n 12 · outside item time");
    fireEvent.click(summary); // a closed details control (#1848's length target)
    const split = within(region).getByRole("list", { name: "Queue split" });
    expect(within(split).getAllByRole("listitem").map((row) => row.textContent)).toEqual([
      "At the dispatch limit · 4 h", "Below the limit (a builder was free) · 2 h", "Paused · 0 min",
      "Unknown · 30 min (before lease coverage)"]);
    expect(region).toHaveTextContent("2 still queued at the snapshot, not in the median · 1 with unknown queue time");
  });

  it("unknown queue time is never 0 and never styled as either side of the limit", async () => {
    const region = await openFlow(flowOf([], { queued: queuedOf({
      items: 0, median_seconds: null, p85_seconds: null, coverage: "unavailable", unknown_reasons: ["no_marker"] }) }));
    const summary = within(region).getByText(/^Queued before dispatch/);
    expect(summary).toHaveTextContent("median unknown · p85 unknown · n 0");
    fireEvent.click(summary);
    const rows = within(within(region).getByRole("list", { name: "Queue split" })).getAllByRole("listitem");
    const unknown = rows[3];
    expect(unknown.className).toBe("text-muted-foreground wrap-anywhere"); // its own plain style
    for (const side of rows.slice(0, 2)) expect(side.className).not.toBe(unknown.className);
  });

  it.each([["no queue", {}], ["a queue without its split", { queued: queuedOf({ split: null }) }]])(
    "a snapshot with %s renders without empty rows", async (_, extra) => {
    const region = await openFlow(flowOf([], extra));
    expect(within(region).queryByRole("list", { name: "Queue split" })).toBeNull();
    if ("queued" in extra) expect(region).toHaveTextContent("Queued before dispatch · median 3 h");
    else expect(within(region).queryByText(/Queued before dispatch/)).toBeNull();
  });

  it("labels old snapshots unknown without generating zero counts", async () => { // invariant
    open(page({ source: "frozen", snapshot: snapshot({ flow: null }) }));
    mount();
    const flow = await screen.findByRole("region", { name: "Flow" });
    expect(flow).toHaveTextContent("unknown · the snapshot has no flow measures");
    expect(within(flow).queryByRole("figure")).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Size" })).toHaveTextContent("unknown · the snapshot has no size measures");
  });
});

describe("CI and friction", () => {
  const seconds = (name: string, value: number | null, over = {}) =>
    metric(name, value, { counting_unit: "second", sample_count: 8, ...over });
  const check = (over = {}) => ({
    repository: "team/app", app_id: 15368, app_slug: "github-actions", check_name: "Pipeline",
    median_seconds: seconds("median_seconds", 180), p85_seconds: seconds("p85_seconds", 240),
    queue_seconds: seconds("median_queue_seconds", 60), runner_seconds: seconds("runner_seconds", 600), ...over,
  });

  it("explains which CI-share items were left out of the measured cohort", async () => {
    open(page({ snapshot: snapshot({ ci: {
      observed_checks: metric("observed_checks", 8, { counting_unit: "check_run" }),
      required_checks: [], non_required_checks: [], slowest_required_check: null, check_outcomes: [],
      item_time_share: metric("ci_item_time_share", 0.25, {
        counting_unit: "fraction", sample_count: 7, coverage: "partial", excluded_count: 1,
        unknown_reasons: ["required_checks_not_reconciled_with_attempt_intervals"],
      }),
      queue_under_load: null,
    } }) }));
    mount();

    const ciSummary = within(await screen.findByRole("region", { name: "CI" }));
    expect(ciSummary.getByText("25%")).toBeInTheDocument();
    expect(ciSummary.getByText(
      "7 of 8 items · partial coverage · 1 left out: required checks not reconciled with attempt intervals",
    )).toBeInTheDocument();
  });

  it.each(["live", "frozen"])("renders source-qualified CI and friction on %s reads", async (source) => { // invariant
    const required = check();
    const nonRequired = check({ repository: "team/site", app_id: 23, app_slug: "cloudflare-pages",
      queue_seconds: seconds("median_queue_seconds", null, { sample_count: 0, unknown_count: 8,
        unknown_reasons: ["ci_does_not_report_queue_time"], coverage: "unavailable" }) });
    const commitStatus = check({
      app_id: null, app_slug: null,
      median_seconds: seconds("median_seconds", 300, { source: "github_commit_status_history" }),
      p85_seconds: seconds("p85_seconds", 360, { source: "github_commit_status_history" }),
      queue_seconds: seconds("median_queue_seconds", null, { source: "github_commit_status_history" }),
    });
    const ci = {
      observed_checks: metric("observed_checks", 16, { counting_unit: "check_run", sample_count: 16 }),
      required_checks: source === "live" ? [required, commitStatus] : [required],
      non_required_checks: [nonRequired], slowest_required_check: required,
      check_outcomes: [
        { ...required, reruns: metric("reruns", 2), flaky_heads: metric("flaky_heads", 1) },
        { ...nonRequired, reruns: metric("reruns", 0), flaky_heads: metric("flaky_heads", 0) },
      ],
      item_time_share: metric("ci_item_time_share", 0.19, {
        counting_unit: "fraction", sample_count: 14,
        ...(source === "live" && {
          coverage: "partial", unknown_count: 1, unknown_reasons: ["no_attempt_recorded"],
        }),
      }),
      queue_under_load: { quiet_queue_seconds: seconds("quiet_queue_seconds", 0),
        loaded_queue_seconds: seconds("loaded_queue_seconds", null,
          { sample_count: 0, coverage: "unavailable", unknown_reasons: ["no_observations"] }) },
    };
    const frictionData = friction({
      outside_merges: [{ artifact: "team/app/pull/23", merged_by: "reviewer", merged_by_type: "User" },
        { artifact: "javascript:alert(1)", merged_by: null, merged_by_type: null }],
      rate_limited_time: seconds("rate_limited_seconds", 0),
      agent_errors: metric("agent_errors", 2, { coverage: "partial", unknown_count: 1,
        unknown_reasons: ["blocking_audit_event_unattributed"] }),
    });
    const body = page({ source, frozen_at: source === "frozen" ? AS_OF : null, snapshot: snapshot({ ci, friction: frictionData }) });
    open(body);
    mount();
    const frictionRegion = within(await screen.findByRole("region", { name: "Friction" }));
    expect(frictionRegion.getByText("0 min")).toBeInTheDocument();
    expect(frictionRegion.getByText(/partial coverage · 1 unknown · blocking audit event unattributed/)).toBeInTheDocument();
    expect(frictionRegion.getByRole("link", { name: "team/app#23" })).toHaveAttribute("href", "https://github.com/team/app/pull/23");
    expect(frictionRegion.getByText("Pull request link unavailable")).toBeInTheDocument();
    expect(frictionRegion.getAllByRole("link")).toHaveLength(1);
    // The summary keeps the share of item time; the per-check detail is on its own page.
    const ciSummary = within(await screen.findByRole("region", { name: "CI" }));
    expect(ciSummary.getByText("19%")).toBeInTheDocument();
    expect(ciSummary.getByText(source === "live"
      ? "14 of 15 items · partial coverage · 1 unknown · no attempt recorded"
      : "n = 14 · full coverage")).toBeInTheDocument();

    // #1571 part 4: the per-check CI detail is on its own page, with the same numbers.
    cleanup();
    resetFactoryReads();
    const statusLink = encodeURIComponent("team/app[commit status]:Pipeline");
    open(body, source === "live" ? `/insights/retrospectives/41/ci?check=${statusLink}` : "/insights/retrospectives/41/ci");
    mount();
    const ciRegion = within(await screen.findByRole("region", { name: "CI" }));
    expect(ciRegion.getByText(/Inferred from overlapping/)).toBeInTheDocument();
    expect(ciRegion.getByText("0 min")).toBeInTheDocument();
    const requiredList = within(ciRegion.getByRole("list", { name: "Required checks" }));
    expect(requiredList.getByText("team/app · github-actions · App ID 15368 · GitHub Actions check run")).toBeInTheDocument();
    expect(requiredList.getByText("3 min")).toBeInTheDocument();
    expect(requiredList.getByText("4 min")).toBeInTheDocument();
    if (source === "live") {
      expect(requiredList.getByText("team/app · Commit status").closest("li")).toHaveAttribute("aria-current", "true");
      expect(requiredList.getByText("5 min")).toBeInTheDocument();
    } else {
      expect(requiredList.queryByText(/Commit status/)).toBeNull();
    }
    const optionalList = within(ciRegion.getByRole("list", { name: "Non-required checks" }));
    expect(optionalList.getByText("team/site · cloudflare-pages · App ID 23 · GitHub check run")).toBeInTheDocument();
    expect(optionalList.getByText("10 min")).toBeInTheDocument();
    expect(optionalList.getByText("Unknown", { exact: true })).toBeInTheDocument();
    expect(optionalList.getByText(/n = 0 · unavailable coverage · 8 unknown · ci does not report queue time/)).toBeInTheDocument();
    expect(within(ciRegion.getByRole("list", { name: "Check outcomes" })).getAllByText("Flaky heads")).toHaveLength(2);
  });

  // #1571 part 4: the summary on the retrospective names the flakiest check: the most flaky heads, the first on a tie.
  // Nothing recorded is "none recorded", and records that are not complete are "unknown", never zero. A winner of an
  // incomplete population is only the most observed so far, with its sample size and coverage.
  type Outcome = [name: string, heads: number | null, coverage?: string];
  it.each([
    ["the most flaky heads", [["Alpha", 1], ["Beta", 3]], "Beta", /3 flaky heads/, false],
    ["the first of a tie", [["Alpha", 2], ["Beta", 2]], "Alpha", /2 flaky heads/, false],
    ["none recorded when no check has a flaky head", [["Alpha", 0], ["Beta", 0]], null, /None recorded/, false],
    ["unknown when the counts are not recorded", [["Alpha", null], ["Beta", null]], null, /Unknown/, false],
    ["most observed so far when another count is not recorded", [["Alpha", 2], ["Beta", null]], "Alpha", /2 flaky heads[\s\S]*n = 63 · full coverage · 1 check has no recorded count/, true],
    ["most observed so far when the winner's own count is partial", [["Alpha", 1], ["Beta", 4, "partial"]], "Beta", /4 flaky heads[\s\S]*n = 63 · partial coverage/, true],
  ] as [string, Outcome[], string | null, RegExp, boolean][])("names the flakiest check: %s", async (_name, flaky, expected, line, incomplete) => {
    cleanup();
    resetFactoryReads();
    const outcome = ([name, heads, coverage]: Outcome) => ({
      ...check({ check_name: name }), reruns: metric("reruns", 0), flaky_heads: metric("flaky_heads", heads, coverage ? { coverage } : {}),
    });
    open(page({ snapshot: snapshot({ ci: {
      observed_checks: metric("observed_checks", 16, { counting_unit: "check_run" }),
      required_checks: [], non_required_checks: [], slowest_required_check: null, check_outcomes: flaky.map(outcome),
      item_time_share: metric("ci_item_time_share", 0.19, { counting_unit: "fraction" }),
      queue_under_load: { quiet_queue_seconds: seconds("quiet_queue_seconds", 0), loaded_queue_seconds: seconds("loaded_queue_seconds", 0) },
    } }) }));
    mount();
    const ci = await screen.findByRole("region", { name: "CI" });
    const flakiest = within(ci).getByText("Flakiest check").parentElement!;
    expect(flakiest).toHaveTextContent(line);
    if (expected) expect(flakiest).toHaveTextContent(expected);
    else expect(flakiest).not.toHaveTextContent(/Alpha|Beta/);
    if (incomplete) expect(flakiest).toHaveTextContent("Most observed so far");
    else expect(flakiest).not.toHaveTextContent("Most observed so far");
  });

  // #1571 part 4: a bottleneck names a check by its identity, "owner/repo[app]:name". The CI page marks exactly the checks
  // of that identity: the name holds punctuation, two repositories can use one name, and an older bare name marks by name.
  // Two App IDs under one identity are ambiguous: none is marked, and the page says so.
  it.each([
    ["a qualified identity with punctuation", "org/app[build-app]:Compile: release", ["org/app"], false, false],
    ["the same name in the other repository", "org/web[build-app]:Compile: release", ["org/web"], false, false],
    ["a bare older name", "Compile: release", ["org/app", "org/web"], false, false],
    ["an identity that no check has", "org/app[other-app]:Compile: release", [], false, false],
    ["an identity that two App IDs share", "org/app[build-app]:Compile: release", [], true, true],
  ] as [string, string, string[], boolean, boolean][])("marks the linked required check: %s", async (_name, linked, marked, twin, ambiguous) => {
    cleanup();
    resetFactoryReads();
    const required = ["org/app", "org/web", ...(twin ? ["org/app"] : [])].map((repository, index) =>
      check({ repository, app_id: 100 + index, app_slug: "build-app", check_name: "Compile: release" }));
    open(page({ snapshot: snapshot({ ci: {
      observed_checks: metric("observed_checks", 16, { counting_unit: "check_run" }),
      required_checks: required, non_required_checks: [], slowest_required_check: null, check_outcomes: [],
      item_time_share: metric("ci_item_time_share", 0.19, { counting_unit: "fraction" }),
      queue_under_load: { quiet_queue_seconds: seconds("quiet_queue_seconds", 0), loaded_queue_seconds: seconds("loaded_queue_seconds", 0) },
    } }) }), `/insights/retrospectives/41/ci?check=${encodeURIComponent(linked)}`);
    mount();
    const list = await screen.findByRole("list", { name: "Required checks" });
    const current = [...list.querySelectorAll('[aria-current="true"]')].map((item) => item.textContent ?? "");
    expect(current).toHaveLength(marked.length);
    marked.forEach((repository, index) => expect(current[index]).toContain(repository));
    if (ambiguous) expect(screen.getByRole("note")).toHaveTextContent("None is marked");
    else expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  // #1571 part 4: a pinned snapshot has no CI page of its own, so its recorded per-check detail follows the summary, from
  // the pinned snapshot, and it offers no link to the live page.
  it("shows the recorded per-check CI detail of a pinned snapshot in place, on its own tabs that keep the pin", async () => {
    cleanup();
    resetFactoryReads();
    window.history.replaceState({}, "", "/insights/retrospectives/41?version=7&tab=quality");
    const pinnedCi = {
      observed_checks: metric("observed_checks", 16, { counting_unit: "check_run" }),
      required_checks: [check({ check_name: "Pinned gate" })], non_required_checks: [], slowest_required_check: null,
      check_outcomes: [{ ...check({ check_name: "Pinned gate" }), reruns: metric("reruns", 2), flaky_heads: metric("flaky_heads", 1) }],
      item_time_share: metric("ci_item_time_share", 0.19, { counting_unit: "fraction" }),
      queue_under_load: { quiet_queue_seconds: seconds("quiet_queue_seconds", 0), loaded_queue_seconds: seconds("loaded_queue_seconds", 0) },
    };
    fixtureFetch((requested) => requested === "factory/campaigns/41/snapshot/versions/7"
      ? jsonResponse({ snapshot_version_id: 7, snapshot_version: 3, calculation_version: "v4.4.2", cutoff: AS_OF, snapshot: snapshot({ ci: pinnedCi }) })
      : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }));
    mount();
    const detail = await screen.findByRole("region", { name: "CI checks" });
    expect(within(within(detail).getByRole("list", { name: "Required checks" })).getByText("Pinned gate")).toBeInTheDocument();
    expect(within(detail).getByRole("list", { name: "Check outcomes" })).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "CI" })).queryByRole("link", { name: /All CI checks/ })).not.toBeInTheDocument();
    // #1992: the pinned page has the campaign tabs. The CI detail is on Quality, and every tab link keeps the pin.
    expect(detail.closest("[data-tab]")).toHaveAttribute("data-tab", "quality");
    const strip = screen.getByRole("navigation", { name: "Campaign sections" });
    const link = (name: string) => within(strip).getByRole("link", { name: new RegExp(`^${name}`) });
    expect(link("Quality")).toHaveAttribute("aria-current", "page");
    expect(link("Overview")).toHaveAttribute("href", "/insights/retrospectives/41?version=7");
    expect(link("Lessons")).toHaveAttribute("href", "/insights/retrospectives/41?version=7&tab=lessons");
    fireEvent.click(link("Lessons"));
    expect(window.location.search).toBe("?version=7&tab=lessons");
    expect(link("Lessons")).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("region", { name: "CI" }).closest("[data-tab]")).toHaveClass("hidden");
    // #1839 then #1992: the tab names the section, so the Overview heading is for screen readers, as on the live page.
    expect(screen.getByRole("heading", { level: 3, name: "Overview" })).toHaveClass("sr-only");
    // The former ?tab=details opens Quality on a pinned snapshot too.
    cleanup();
    resetFactoryReads();
    window.history.replaceState({}, "", "/insights/retrospectives/41?version=7&tab=details");
    mount();
    expect(within(await screen.findByRole("navigation", { name: "Campaign sections" })).getByRole("link", { name: /^Quality/ }))
      .toHaveAttribute("aria-current", "page");
  });

  it("labels CI and friction unknown on a snapshot that lacks the sections", async () => { // invariant
    open(page({ source: "frozen", snapshot: snapshot({ friction: null }) }));
    mount();
    expect(await screen.findByRole("region", { name: "CI" })).toHaveTextContent("unknown · the snapshot has no CI measures");
    expect(screen.getByRole("region", { name: "Friction" })).toHaveTextContent("unknown · the snapshot has no friction measures");
  });
});

describe("the frozen campaign page", () => {
  function frozen(version: number, over: Record<string, unknown> = {}) {
    return page({ source: "frozen", frozen_at: AS_OF, snapshot_version: version,
      campaign: { ...page().campaign, status: "finished", finished_at: AS_OF },
      snapshot: snapshot({ calculation_version: "campaign-snapshot-v13", ...over }) });
  }

  it("puts stored lessons on the Lessons tab, counts the frozen views and shows both versions", async () => { // invariant
    open(frozen(7, { lessons: {
      change_coverage: "full", timing_coverage: "partial", timing_unknown_reasons: ["merge_time_not_recorded"],
      changes: [{ at: AS_OF, source: "policy_change", fields: ["effort_limit"],
        before: { items: 2, median_seconds: 1800, small_sample: true },
        after: { items: 0, median_seconds: null, small_sample: false }, straddling: 0, unknown: 1 }],
      unacted_suggestions: [{ id: 11, text: "<b>Review the queue</b>" }],
      views: [{ request_id: 30, role: "leader", agent_label: "L1", status: "received", body: "A recorded view." },
        { request_id: 31, role: "verifier", agent_label: "V1", status: "not_received", body: null }],
    } }));
    mount();
    const lessons = await screen.findByRole("region", { name: "Lessons" });
    expect(screen.getByText(/Snapshot version 7 · Calculation version campaign-snapshot-v13/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Top bottlenecks" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /ask|finish/i })).not.toBeInTheDocument();
    expect(lessons).toHaveTextContent("30 min · n = 2");
    expect(lessons).toHaveTextContent("AfterNo item dispatched and merged since"); // #1565: not "Unknown · n = 0"
    expect(lessons).toHaveTextContent("Timing coverage partial · merge time not recorded");
    expect(within(lessons).getByText("<b>Review the queue</b>")).toBeInTheDocument(); // Markdown, never markup
    // #1992: the frozen views belong to the one list of the agents' views; Lessons counts them and links there.
    expect(within(lessons).getByRole("link", { name: "1 of 2 finish views received before the freeze" })).toHaveAttribute("href", "#agents-views");
    const views = screen.getByRole("region", { name: "Agents' views" });
    expect(await within(views).findByText("A recorded view.")).toBeInTheDocument();
    expect(within(views).getByText("Not received")).toBeInTheDocument();
    expect(lessons.closest("[data-tab]")).toHaveAttribute("data-tab", "lessons");
    expect(views.closest("[data-tab]")).toHaveAttribute("data-tab", "lessons");
    expect(screen.getByRole("region", { name: "CI" }).closest("[data-tab]")).toHaveAttribute("data-tab", "quality");
    expect(views.compareDocumentPosition(lessons) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("reports old frozen lessons as unknown", async () => { // invariant
    open(frozen(1));
    mount();
    expect(await screen.findByRole("region", { name: "Lessons" })).toHaveTextContent("Unknown · lessons were not stored");
  });

  it("shows frozen lessons and recompute only in the campaign-wide view", async () => { // invariant
    const repositories = ["o/app", "o/docs"].map((repo) => ({ repo, issues: 1, complete: true, reason: null }));
    const whole = frozen(3, { repositories });
    const selected = page({ source: "unavailable", snapshot: null, reason: "repository_view_not_stored",
      campaign: whole.campaign, scope: { kind: "repository", repository: "o/app", team_wide: [] } });
    window.history.replaceState({}, "", "/insights/retrospectives/41");
    fixtureFetch((path, query) => {
      if (path === "factory/campaigns/41/snapshot") return jsonResponse(query.get("repository") ? selected : whole);
      return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
    });
    mount();
    const picker = await screen.findByRole("combobox", { name: "Repository" });
    expect(screen.getByRole("region", { name: "Lessons" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Recompute…" })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: "o/app" } });
    expect(await screen.findByText(/The repository view is not stored for a finished campaign/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Lessons" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Recompute…" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Snapshot version 3/)).not.toBeInTheDocument();
    fireEvent.change(picker, { target: { value: "" } });
    expect(await screen.findByText(/Snapshot version 3/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Lessons" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Recompute…" })).toBeInTheDocument();
  });

  it.each(["session", "key"])("explains snapshot recompute with a %s", (mode) => {
    if (mode === "session") setUserSession("session-fixture");
    else setOperatorToken("key-fixture");
    render(<CampaignRecompute campaignId={41} />);
    fireEvent.click(screen.getByRole("button", { name: "Recompute…" }));
    const dialog = screen.getByRole("alertdialog", { name: "Recompute the frozen snapshot?" });
    expect(dialog).toHaveTextContent("a new version alongside earlier versions");
    if (mode === "session") expect(dialog).not.toHaveTextContent(/Director key/);
    else expect(dialog).toHaveTextContent(/Director key/);
  });

  it("confirms recompute, requires the Director key and refreshes to the new version", async () => { // invariant
    let version = 1;
    let sentKey: string | null = null;
    const endpoint = "agent-teams/campaigns/41/snapshot/recompute";
    window.history.replaceState({}, "", "/insights/retrospectives/41");
    const fixture = fixtureFetch((path, _query, options) => {
      if (path === "factory/campaigns/41/snapshot") return jsonResponse(frozen(version));
      if (path === endpoint) {
        sentKey = new Headers(options?.headers).get("X-Synth-City-Operator-Token");
        version++;
        return new Response(null, { status: 204 });
      }
      return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Recompute…" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(fixture.requests.filter((r) => r.method === "POST")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Recompute…" }));
    fireEvent.click(screen.getByRole("button", { name: "Save new version" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Director key" }));
    expect(fixture.requests.filter((r) => r.method === "POST")).toHaveLength(0);
    fireEvent.change(dialog.getByLabelText(/^Director key/), { target: { value: "synthetic-recompute-key" } });
    fireEvent.click(dialog.getByRole("button", { name: "Use key" }));
    expect(await screen.findByText(/Snapshot version 2/)).toBeInTheDocument();
    expect(fixture.requests.filter((r) => r.path === endpoint && r.method === "POST")).toHaveLength(1);
    expect(sentKey).toBe("synthetic-recompute-key");
  });

  it("clears a refused Director key and leaves the recorded version visible", async () => { // invariant
    setOperatorToken("synthetic-refused-key");
    window.history.replaceState({}, "", "/insights/retrospectives/41");
    const fixture = fixtureFetch((path) => {
      if (path === "factory/campaigns/41/snapshot") return jsonResponse(frozen(1));
      if (path.endsWith("/recompute")) return jsonResponse({ detail: "operator_token_invalid" }, 401);
      return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Recompute…" }));
    fireEvent.click(screen.getByRole("button", { name: "Save new version" }));
    expect(await screen.findByText("The Director key was rejected.")).toBeInTheDocument();
    expect(screen.getByText(/Snapshot version 1/)).toBeInTheDocument();
    expect(fixture.requests.filter((r) => r.method === "POST")).toHaveLength(1);
    expect(getOperatorToken()).toBeNull();
  });
});

// #1502: the finish prompt and Finish with confirmation; Director-only
const FINISH = "agent-teams/campaigns/41/finish"
const OPEN_ISSUES = [{ repo: "o/a1", issue_number: 7, title: "Open thing", state: "open" },
  { repo: "o/b2", issue_number: 3, title: "Another open thing", state: "open" }]
function finishing(handler: (method: string, options?: RequestInit) => Response, body = page()) {
  window.history.replaceState({}, "", "/insights/retrospectives/41")
  return fixtureFetch((path, _query, options) => {
    if (path === "factory/campaigns/41/snapshot") return jsonResponse(body)
    if (path === FINISH) return handler(options?.method ?? "GET", options)
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] })
  })
}
const preview = (open_issues = OPEN_ISSUES) => jsonResponse({ campaign_id: 41, status: "active", open_issues, staged_snapshot_id: null })

describe("finishing the campaign", () => {
  it("prompts to finish when every member issue is finished", async () => { // invariant
    open(page({ ready_to_finish: true }))
    mount()
    expect(await screen.findByRole("status", { name: "Ready to finish" }))
      .toHaveTextContent("Every member issue is merged, closed, deferred or superseded.")
  })

  it("has no prompt while issues remain open", async () => { // invariant
    open(page({ ready_to_finish: false }))
    mount()
    await screen.findByRole("heading", { name: /label:release/ })
    expect(screen.queryByRole("status", { name: "Ready to finish" })).not.toBeInTheDocument()
  })

  it("hides Finish from anyone without the Director key and offers the key instead", async () => { // invariant
    const fixture = finishing(() => preview(), page({ ready_to_finish: true }))
    mount()
    await screen.findByRole("status", { name: "Ready to finish" })
    expect(screen.queryByRole("button", { name: /^Finish campaign/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getAllByRole("button", { name: "Enter the Director key" })[0])
    const dialog = within(await screen.findByRole("dialog", { name: "Director key" }))
    fireEvent.change(dialog.getByLabelText(/^Director key/), { target: { value: "synthetic-finish-key" } })
    fireEvent.click(dialog.getByRole("button", { name: "Use key" }))
    expect((await screen.findAllByRole("button", { name: "Finish campaign…" })).length).toBeGreaterThan(0)
    expect(fixture.requests.filter((r) => r.path === FINISH)).toHaveLength(0)
  })

  it("offers Finish with a session alone", async () => {
    setUserSession("session-fixture");
    finishing(() => preview(), page({ ready_to_finish: true }));
    mount();
    expect((await screen.findAllByRole("button", { name: "Finish campaign…" })).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: "Enter the Director key" })).not.toBeInTheDocument();
  });

  it("confirms an early finish listing the open issues, frozen as open", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    let sent: { key: string | null; body: unknown } | null = null
    let previewKey: string | null = null
    const fixture = finishing((method, options) => {
      if (method === "GET") {
        previewKey = new Headers(options?.headers).get("X-Synth-City-Operator-Token")
        return preview()
      }
      sent = { key: new Headers(options?.headers).get("X-Synth-City-Operator-Token"), body: JSON.parse(String(options?.body)) }
      return jsonResponse({ campaign_id: 41, status: "finishing", open_issues: OPEN_ISSUES, staged_snapshot_id: 5 })
    })
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    const dialog = within(await screen.findByRole("alertdialog", { name: "Finish the campaign?" }))
    expect(previewKey).toBe("synthetic-finish-key")
    expect(dialog.getByText("2 issues are still open. They are frozen as open, not as deferred.")).toBeInTheDocument()
    const listed = dialog.getByRole("list", { name: "Open issues" })
    expect(within(listed).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "o/a1#7 Open thing", "o/b2#3 Another open thing"])
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }))
    expect(fixture.requests.filter((r) => r.path === FINISH && r.method === "POST")).toHaveLength(0)
    fireEvent.click(screen.getByRole("button", { name: "Finish campaign…" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Finish campaign" }))
    await waitFor(() => expect(sent).not.toBeNull())
    expect(sent).toEqual({ key: "synthetic-finish-key", body: { confirm: "FINISH", expected_open_issues: [["o/a1", 7], ["o/b2", 3]] } })
    expect(await screen.findByRole("status", { name: "Finish" })).toHaveTextContent("Finishing")
  })

  it("says how many open issues belong to another factory and stay open", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    let sent: unknown = null
    finishing((method, options) => {
      if (method === "GET") return preview([OPEN_ISSUES[0], { ...OPEN_ISSUES[1], other_factory: true }])
      sent = JSON.parse(String(options?.body))
      return jsonResponse({ campaign_id: 41, status: "finishing", open_issues: OPEN_ISSUES, staged_snapshot_id: 5 })
    })
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    const dialog = within(await screen.findByRole("alertdialog", { name: "Finish the campaign?" }))
    expect(dialog.getByText("1 open issue belongs to another factory and stays open.")).toBeInTheDocument()
    expect(dialog.getByText("1 issue is still open. They are frozen as open, not as deferred.")).toBeInTheDocument()
    const listed = dialog.getByRole("list", { name: "Open issues" })
    expect(within(listed).getAllByRole("listitem").map((item) => item.textContent)).toEqual(["o/a1#7 Open thing"])
    fireEvent.click(dialog.getByRole("button", { name: "Finish campaign" }))
    await waitFor(() => expect(sent).toEqual({ confirm: "FINISH", expected_open_issues: [["o/a1", 7], ["o/b2", 3]],
      expected_other_factory_issues: [["o/b2", 3]] }))
  })

  it("confirms a finish with nothing open without listing issues", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    finishing(() => preview([]), page({ ready_to_finish: true }))
    mount()
    fireEvent.click((await screen.findAllByRole("button", { name: "Finish campaign…" }))[0])
    const dialog = within(await screen.findByRole("alertdialog", { name: "Finish the campaign?" }))
    expect(dialog.queryByRole("list", { name: "Open issues" })).not.toBeInTheDocument()
    expect(dialog.getByText(/This cannot be undone/)).toBeInTheDocument()
  })

  it("shows the server's reason when Finish is refused", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    finishing((method) => method === "GET" ? preview()
      : jsonResponse({ detail: { code: "director_action_not_via_mail", message: "Director actions are not available through Mail." } }, 403))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Finish campaign" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Finish was refused: Director actions are not available through Mail.")
    expect(getOperatorToken()).toBe("synthetic-finish-key")
  })

  it("clears a rejected Director key", async () => { // invariant
    setOperatorToken("synthetic-rejected-key")
    finishing(() => jsonResponse({ detail: "operator_token_invalid" }, 401))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("The Director key was rejected.")
    expect(getOperatorToken()).toBeNull()
  })

  // V1 review 550
  it("has no whole-campaign Finish while a selected repository cannot be read", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    const repositories = ["o/app", "o/docs"].map((repo) => ({ repo, issues: 1, complete: true, reason: null }))
    window.history.replaceState({}, "", "/insights/retrospectives/41?repository=o/app")
    fixtureFetch((path, query) => {
      if (path === "factory/campaigns/41/snapshot") return query.get("repository")
        ? jsonResponse({ detail: "unavailable" }, 503) : jsonResponse(page({ snapshot: snapshot({ repositories }) }))
      return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] })
    })
    mount()
    expect(await screen.findByText(/The snapshot of o\/app could not be read/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /^Finish campaign/ })).not.toBeInTheDocument()
  })

  it.each(["finishing", "finished"])("reports a preview that is already %s and refreshes instead of confirming", async (status) => { // invariant
    setOperatorToken("synthetic-finish-key")
    const fixture = finishing((method) => method === "GET"
      ? jsonResponse({ campaign_id: 41, status, open_issues: OPEN_ISSUES, staged_snapshot_id: 5 }) : jsonResponse({}, 500))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    expect(await screen.findByRole("status", { name: "Finish" })).toHaveTextContent(`The campaign is already ${status}.`)
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument()
    await waitFor(() => expect(fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length).toBeGreaterThan(1))
    expect(fixture.requests.filter((r) => r.path === FINISH && r.method === "POST")).toHaveLength(0)
  })

  it("reports a finished result without assuming why it froze", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    finishing((method) => method === "GET" ? preview()
      : jsonResponse({ campaign_id: 41, status: "finished", open_issues: OPEN_ISSUES, staged_snapshot_id: 5 }))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Finish campaign" }))
    const done = await screen.findByRole("status", { name: "Finish" })
    expect(done).toHaveTextContent("Finished: the snapshot is frozen.")
    expect(done).not.toHaveTextContent(/session/)
  })

  it("reports an unknown outcome when the confirmed Finish times out, and refreshes", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    const fixture = finishing((method) => method === "GET" ? preview() : jsonResponse({ detail: "gateway timeout" }, 504))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Finish campaign…" }))
    const reads = fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Finish campaign" }))
    const unknown = await screen.findByRole("alert")
    expect(unknown).toHaveTextContent("The outcome of Finish is unknown.")
    expect(unknown).not.toHaveTextContent(/refused/)
    await waitFor(() => expect(fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length).toBeGreaterThan(reads))
  })

  it("has no Finish once the campaign is finishing or finished", async () => { // invariant
    setOperatorToken("synthetic-finish-key")
    for (const status of ["finishing", "finished"]) {
      cleanup()
      resetFactoryReads()
      open(page({ campaign: { ...page().campaign, status } }))
      mount()
      await screen.findByRole("heading", { name: /label:release/ })
      expect(screen.queryByRole("button", { name: /^Finish campaign/ })).not.toBeInTheDocument()
    }
  })
});

// #1541 (design §7): while finishing, the status from #1530's read, the deadline and the Director's Freeze now.
const FREEZE = "agent-teams/campaigns/41/finish/freeze-now"
const TIME: Intl.DateTimeFormatOptions = { dateStyle: "medium", timeStyle: "short" }
const VIEWS = [
  { role: "leader", name: "L1", answered: true, status: "answered" },
  { role: "supervisor", name: "Supervisor", answered: false, status: "pending" },
  { role: "verifier", name: "V1", answered: true, status: "answered" },
  { role: "verifier", name: "V2", answered: true, status: "answered" },
]
const FINISHING = { snapshot_taken_at: "2026-11-29T16:40:00", deadline_at: "2026-11-29T18:40:00", views: VIEWS }
const finishingPage = (over: Record<string, unknown> = {}) =>
  page({ campaign: { ...page().campaign, status: "finishing" }, finishing: FINISHING, ...over })
function freezing(handler: (method: string, options?: RequestInit) => Response, body: unknown = finishingPage()) {
  window.history.replaceState({}, "", "/insights/retrospectives/41")
  return fixtureFetch((path, _query, options) => {
    if (path === "factory/campaigns/41/snapshot") return jsonResponse(body)
    if (path === FREEZE) return handler(options?.method ?? "GET", options)
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] })
  })
}
const frozen = () => jsonResponse({ campaign_id: 41 })

describe("the finishing campaign", () => {
  it("shows all four request states, with the Supervisor pending", async () => { // invariant
    freezing(() => frozen())
    mount()
    const status = await screen.findByRole("status", { name: "Finishing" })
    expect(status).toHaveTextContent("3 of 4 views received. The page freezes when Supervisor answers, or at")
    expect(within(status).getByRole("list", { name: "Views" }).querySelectorAll("li")).toHaveLength(4)
    expect(within(status).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "L1 (Leader): answered", "Supervisor (Supervisor): pending", "V1 (Verifier): answered", "V2 (Verifier): answered"])
  })

  it("shows the snapshot time and the freeze deadline", async () => { // invariant
    freezing(() => frozen())
    mount()
    const status = await screen.findByRole("status", { name: "Finishing" })
    expect(status).toHaveTextContent(`Final snapshot taken ${formatServerTime(FINISHING.snapshot_taken_at, TIME)}.`)
    expect(status).toHaveTextContent(`or at ${formatServerTime(FINISHING.deadline_at, TIME)}.`)
  })

  // V1 review 559: the issued deadline stays visible until the freeze, and a missing reply status stays unknown.
  it("all replies received shows the deadline, not an imminent freeze", async () => { // invariant
    freezing(() => frozen(), finishingPage({ finishing: { ...FINISHING,
      views: VIEWS.map((view) => ({ ...view, answered: true, status: "answered" })) } }))
    mount()
    const status = await screen.findByRole("status", { name: "Finishing" })
    expect(status).toHaveTextContent(`4 of 4 views received. The page freezes at ${formatServerTime(FINISHING.deadline_at, TIME)} at the latest.`)
    expect(status).not.toHaveTextContent(/shortly/)
  })

  it("an empty batch shows 0 of 0 and the deadline", async () => { // invariant
    setOperatorToken("synthetic-freeze-key")
    freezing(() => frozen(), finishingPage({ finishing: { ...FINISHING, views: [] } }))
    mount()
    const status = await screen.findByRole("status", { name: "Finishing" })
    expect(status).toHaveTextContent(`No views were requested (0 of 0). The page freezes at ${formatServerTime(FINISHING.deadline_at, TIME)} at the latest.`)
    expect(status).not.toHaveTextContent(/shortly/)
    fireEvent.click(screen.getByRole("button", { name: "Freeze now…" }))
    expect(await screen.findByRole("alertdialog", { name: "Freeze now?" })).toHaveTextContent("The snapshot freezes at once. No views were requested.")
  })

  it("a finishing campaign without the reply status keeps it unknown in the confirmation", async () => { // invariant
    setOperatorToken("synthetic-freeze-key")
    freezing(() => frozen(), finishingPage({ finishing: null }))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Freeze now…" }))
    expect(screen.queryByRole("status", { name: "Finishing" })).not.toBeInTheDocument()
    const dialog = await screen.findByRole("alertdialog", { name: "Freeze now?" })
    expect(dialog).toHaveTextContent("The snapshot freezes at once. The reply status is not available. Any view not received yet is shown as not received.")
    expect(dialog).not.toHaveTextContent(/Every view is received/)
  })

  it("offers Freeze now with a session alone", async () => {
    setUserSession("session-fixture");
    freezing(() => frozen());
    mount();
    expect(await screen.findByRole("button", { name: "Freeze now…" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Enter the Director key" })).not.toBeInTheDocument();
  });

  it("Freeze now confirms, posts with the Director key and reports Frozen", async () => { // invariant
    const fixture = freezing(() => frozen())
    mount()
    await screen.findByRole("status", { name: "Finishing" })
    expect(screen.queryByRole("button", { name: /^Freeze now/ })).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Enter the Director key" })).toBeInTheDocument()
    cleanup()
    resetFactoryReads()
    setOperatorToken("synthetic-freeze-key")
    const keys: (string | null)[] = []
    const keyed = freezing((_method, options) => {
      keys.push(new Headers(options?.headers).get("X-Synth-City-Operator-Token"))
      return frozen()
    })
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Freeze now…" }))
    let dialog = await screen.findByRole("alertdialog", { name: "Freeze now?" })
    expect(dialog).toHaveTextContent("The snapshot freezes at once. 1 request unanswered: Supervisor.")
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument())
    expect(keyed.requests.filter((r) => r.path === FREEZE)).toHaveLength(0)
    const reads = keyed.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length
    fireEvent.click(screen.getByRole("button", { name: "Freeze now…" }))
    dialog = await screen.findByRole("alertdialog", { name: "Freeze now?" })
    fireEvent.click(within(dialog).getByRole("button", { name: "Freeze now" }))
    expect(await screen.findByRole("status", { name: "Freeze now" })).toHaveTextContent("Frozen: the snapshot is final.")
    const posts = keyed.requests.filter((r) => r.path === FREEZE)
    expect(posts).toHaveLength(1)
    expect(posts[0].method).toBe("POST")
    expect(keys).toEqual(["synthetic-freeze-key"])
    await waitFor(() => expect(keyed.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length).toBeGreaterThan(reads))
    expect(fixture.requests.filter((r) => r.path === FREEZE)).toHaveLength(0)
  })

  it("a refused Freeze now shows the server's reason", async () => { // invariant
    setOperatorToken("synthetic-freeze-key")
    freezing(() => jsonResponse({ detail: { code: "director_action_not_via_mail", message: "Director actions are not available through Mail." } }, 403))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Freeze now…" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Freeze now" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Freeze now was refused: Director actions are not available through Mail.")
    expect(getOperatorToken()).toBe("synthetic-freeze-key")
    cleanup()
    resetFactoryReads()
    freezing(() => jsonResponse({ detail: "operator_token_required" }, 401))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Freeze now…" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Freeze now" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("The Director key was rejected.")
    expect(getOperatorToken()).toBeNull()
  })

  it.each([200, 503])("no finishing status or Freeze now in a repository view (repository read %s)", async (code) => { // invariant
    setOperatorToken("synthetic-freeze-key")
    const repositories = ["o/app", "o/docs"].map((repo) => ({ repo, issues: 1, complete: true, reason: null }))
    window.history.replaceState({}, "", "/insights/retrospectives/41?repository=o/app")
    fixtureFetch((path, query) => {
      if (path !== "factory/campaigns/41/snapshot") return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] })
      if (!query.get("repository")) return jsonResponse(finishingPage({ snapshot: snapshot({ repositories }) }))
      return code === 503 ? jsonResponse({ detail: "unavailable" }, 503)
        : jsonResponse(finishingPage({ finishing: null, scope: { kind: "repository", repository: "o/app", team_wide: [] } }))
    })
    mount()
    await screen.findByRole("heading", { name: /label:release/ })
    await waitFor(() => expect(screen.queryByText(/Recalculating for/)).not.toBeInTheDocument())
    expect(screen.queryByRole("status", { name: "Finishing" })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /^Freeze now/ })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Enter the Director key" })).not.toBeInTheDocument()
  })

  it("a 504 after confirming reports an unknown outcome, never Frozen, and refreshes", async () => { // invariant
    setOperatorToken("synthetic-freeze-key")
    const fixture = freezing(() => jsonResponse({ detail: "gateway timeout" }, 504))
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Freeze now…" }))
    const reads = fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Freeze now" }))
    const unknown = await screen.findByRole("alert")
    expect(unknown).toHaveTextContent("The outcome of Freeze now is unknown.")
    expect(unknown).not.toHaveTextContent(/refused|Frozen/)
    await waitFor(() => expect(fixture.requests.filter((r) => r.path === "factory/campaigns/41/snapshot").length).toBeGreaterThan(reads))
  })
})

// #1571 part 5: the page has tabs, chosen by ?tab= in the URL. Overview is the default, and a value that is not a tab
// opens it. A tab link keeps the other query values. A tab label carries a dot only when the snapshot's or the asks' own
// field says that something needs a look; an unknown field gives no dot. #1992: Details became Quality and Lessons, and
// the former ?tab=details opens Quality.
describe("the campaign tabs", () => {
  const stageRow = { key: "waiting:decision:the Leader", group: "waiting", stage: "decision", actor: "the Leader", credited_seconds: 15120,
    share: 0.27, items: 14, median_seconds: 540, small_sample: false, coverage: "full" }
  const window = (state: string, stages: unknown[]) => ({ window: "whole_campaign", label: "Whole campaign", started_at: "2026-11-26T08:00:00",
    as_of: AS_OF, coverage: "full", unknown_reasons: [], items: 41, credited_seconds: 55800, state, stages, largest_observed: null })
  const bottlenecks = (state: string, stages: unknown[]) => ({ whole_campaign: window(state, stages),
    last_four_hours: window(state, stages), minimum_share: 0.1, minimum_items: 5, new_since_last_visit: null })
  const outcome = (heads: number | null) => ({ repository: "o/a1", app_id: 1, app_slug: "github-actions", check_name: "e2e",
    reruns: metric("reruns", 0), flaky_heads: metric("flaky_heads", heads) })
  const ci = (heads: number | null) => ({ observed_checks: metric("observed_checks", 4), item_time_share: metric("share", 0.1),
    slowest_required_check: null, required_checks: [], non_required_checks: [], check_outcomes: [outcome(heads)],
    queue_under_load: { quiet_queue_seconds: metric("quiet", 0), loaded_queue_seconds: metric("loaded", 0) } })

  const BASE = "/insights/retrospectives/41"
  const ASKS = askListRoute.path.replace("/api/v1/", "").replace("{campaign_id}", "41")
  const ask = (status: string, lesson: unknown = null) => ({ id: 5, campaign_id: 41, role: "leader", agent_key: "member:1", agent_label: "L1",
    status, kind: "director", director_question: "Why?", created_at: AS_OF, referenced_version_id: 7, referenced_version: 1,
    page_link: `${BASE}?version=7`, calculation_version: "v13", version_changed: false, stale: false, metrics_unchanged: true,
    state: "known", unknown_reason: null, reply: status === "open" ? null : { id: 6, body: "The queue.", created_at: AS_OF, snapshot_version_id: 7 }, lesson })
  type Case = [name: string, path: string, current: string, over: Record<string, unknown>, marked: string[], pageOver?: Record<string, unknown>, asks?: unknown[]]
  it.each([
    ["no tab opens Overview", BASE, "Overview", {}, []],
    ["the analysis tab", `${BASE}?tab=analysis`, "Analysis", {}, []],
    ["a value that is not a tab opens Overview", `${BASE}?tab=nothing`, "Overview", {}, []],
    ["the quality tab keeps the repository in every link", `${BASE}?tab=quality&repository=o%2Fa1`, "Quality", {}, []],
    ["the former details tab opens Quality", `${BASE}?tab=details`, "Quality", {}, []],
    ["the lessons tab", `${BASE}?tab=lessons`, "Lessons", {}, []],
    ["a ranked bottleneck marks Analysis", BASE, "Overview", { bottlenecks: bottlenecks("ranked", [stageRow]) }, ["Analysis"]],
    ["a ranked bottleneck on a frozen page marks nothing, as the page omits the diagnosis", BASE, "Overview", { bottlenecks: bottlenecks("ranked", [stageRow]) }, [],
      { source: "frozen", frozen_at: AS_OF }],
    ["the Finish prompt is a section of Overview", BASE, "Overview", {}, [], { ready_to_finish: true }],
    ["an unknown ranking marks nothing", BASE, "Overview", { bottlenecks: bottlenecks("unknown", []) }, []],
    ["no stage above the thresholds marks nothing", BASE, "Overview", { bottlenecks: bottlenecks("none", []) }, []],
    ["a flaky check marks Quality", BASE, "Overview", { ci: ci(2) }, ["Quality"]],
    ["a check with no flaky head marks nothing", BASE, "Overview", { ci: ci(0) }, []],
    ["a flaky count that is not recorded marks nothing", BASE, "Overview", { ci: ci(null) }, []],
    ["an ask that waits for its reply marks Lessons", BASE, "Overview", {}, ["Lessons"], {}, [ask("open")]],
    ["an answered ask without a lesson marks Lessons", BASE, "Overview", {}, ["Lessons"], {}, [ask("answered")]],
    ["an answered ask with its lesson marks nothing", BASE, "Overview", {}, [], {},
      [ask("answered", { id: 8, text: "Shorten the queue.", created_at: AS_OF, snapshot_version_id: 7 })]],
  ] as Case[])("chooses the tab from the URL and marks a tab only when the snapshot or the asks say so: %s", async (_name, path, current, over, marked, pageOver, asks) => {
    cleanup()
    resetFactoryReads()
    const body = page({ ...pageOver, snapshot: snapshot({ bottlenecks: null, ci: null, ...over }) })
    if (asks) {
      globalThis.history.replaceState({}, "", path) // ``window`` is this block's bottleneck window
      fixtureFetch((requested) => requested === "factory/campaigns/41/snapshot" ? jsonResponse(body)
        : requested === ASKS ? jsonResponse(asks) : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }))
    } else open(body, path)
    mount()
    const strip = await screen.findByRole("navigation", { name: "Campaign sections" })
    const link = (name: string) => within(strip).getByRole("link", { name: new RegExp(`^${name}`) })
    for (const name of ["Overview", "Analysis", "Quality", "Lessons"]) {
      if (name === current) expect(link(name)).toHaveAttribute("aria-current", "page")
      else expect(link(name)).not.toHaveAttribute("aria-current")
    }
    // The Finish prompt is the first section of Overview, not of the header that every tab shares.
    if (pageOver?.ready_to_finish) {
      expect(screen.getByRole("status", { name: "Ready to finish" }).closest("[data-tab]")).toHaveAttribute("data-tab", "overview")
    }
    const marks = (name: string) => /needs a look/.test(link(name).textContent ?? "")
    if (asks) await screen.findByRole("article", { name: "Leader's view" }) // the asks are read before a mark is judged
    expect(["Overview", "Analysis", "Quality", "Lessons"].filter(marks)).toEqual(marked)
    if (path.includes("repository")) {
      // The other query values stay, and the default tab has no tab value.
      expect(link("Overview")).toHaveAttribute("href", `${BASE}?repository=o%2Fa1`)
      expect(link("Analysis")).toHaveAttribute("href", `${BASE}?repository=o%2Fa1&tab=analysis`)
    }
  })

  // The Overview says in one line how much of the campaign the recorded measures cover. No record is never "full".
  it.each([
    ["every measure covers the whole campaign", [{ measure: "check_runs", started_at: null, covered: true, reason: null }], "Coverage: full"],
    ["five measures with no recorder installed are not recorded, never partial", ["check_runs", "merge_path", "rate_limit_windows", "pull_request_facts", "decision_waits"]
      .map((measure) => ({ measure, started_at: null, covered: false, reason: "recording_not_installed" })),
      "Coverage: not recorded — none of the 5 recorded measures has data for this snapshot"],
    ["a mix of covered, partial and not recorded (also a recorder that began after the cutoff)", [
      { measure: "check_runs", started_at: "2026-11-27T00:00:00", covered: false, reason: null },
      { measure: "merge_path", started_at: null, covered: false, reason: "recording_not_installed" },
      { measure: "rate_limit_windows", started_at: "2026-11-29T00:00:00", covered: false, reason: null },
      { measure: "decision_waits", started_at: null, covered: true, reason: null }],
      "Coverage: partial — 1 of 4 recorded measures covers only part of this campaign; 2 of 4 are not recorded"],
    ["one measure that is not recorded has no data, it never says that it has", [{ measure: "check_runs", started_at: null, covered: false, reason: "recording_not_installed" }],
      "Coverage: not recorded — the one recorded measure has no data for this snapshot"],
    ["one measure that covers only part", [{ measure: "check_runs", started_at: "2026-11-27T00:00:00", covered: false, reason: null }],
      "Coverage: partial — 1 of 1 recorded measure covers only part of this campaign"],
    ["the snapshot records no coverage", [], "Coverage: unknown — the snapshot records no coverage"],
  ] as [string, unknown[], string][])("says the coverage in one line: %s", async (_name, recorded, line) => {
    cleanup()
    resetFactoryReads()
    open(page({ snapshot: snapshot({ recorded_coverage: recorded }) }))
    mount()
    expect(await screen.findByText(line)).toBeInTheDocument()
  })
})

// #1571 part 6: a project that is not Synth City, a campaign with no CI records and a campaign with one repository. The page
// states what the snapshot has and nothing else: no empty section, no Repositories section for one repository, and no
// repository, label, workflow, suite or language name of Synth City.
describe("the campaign page for any project", () => {
  const tizonia = (over: Record<string, unknown> = {}) => page({
    campaign: { id: 41, selector: "milestone:1.0", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null, team: null },
    snapshot: snapshot({
      repositories: [{ repo: "tizonia/tizonia", issues: 12, complete: true, reason: null }],
      ci: {
        observed_checks: metric("observed_checks", 30, { counting_unit: "check_run" }), item_time_share: metric("share", 0.3, { counting_unit: "fraction" }),
        slowest_required_check: { repository: "tizonia/tizonia", app_id: 7, app_slug: "travis", check_name: "build (gcc 13, autotools)",
          median_seconds: metric("median", 600, { counting_unit: "second" }), p85_seconds: metric("p85", 900, { counting_unit: "second" }),
          queue_seconds: metric("queue", 20, { counting_unit: "second" }), runner_seconds: metric("runner", 5000, { counting_unit: "second" }) },
        required_checks: [], non_required_checks: [], check_outcomes: [],
        queue_under_load: { quiet_queue_seconds: metric("quiet", 5, { counting_unit: "second" }), loaded_queue_seconds: metric("loaded", 9, { counting_unit: "second" }) },
      },
      ...over,
    }),
  })
  const MINE = /synth-city|synth_city|release:v4|Product CI gate|Rename old-name|Backend shard|Python|TypeScript|pytest|vitest/i
  it.each([
    ["a project that is not Synth City shows its own names only", {}, "build (gcc 13, autotools)", true],
    ["no CI records say unknown, not zero, and leave no empty section", { ci: null }, "unknown · the snapshot has no CI measures", false],
    ["one repository has no Repositories section", { repositories: [{ repo: "tizonia/tizonia", issues: 12, complete: true, reason: null }] }, null, false],
  ] as [string, Record<string, unknown>, string | null, boolean][])("%s", async (_name, over, text, named) => {
    cleanup()
    resetFactoryReads()
    open(tizonia(over), "/insights/retrospectives/41?tab=analysis")
    mount()
    await screen.findByRole("group", { name: "Headline" })
    const body = document.querySelector("main")!.textContent ?? ""
    if (text) expect(body).toContain(text)
    if (named) expect(body).toContain("tizonia/tizonia")
    expect(body).not.toMatch(MINE)
    expect(screen.getByRole("link", { name: /^Analysis/ })).toHaveAttribute("aria-current", "page")
    expect(screen.queryByRole("region", { name: "By repository" })).not.toBeInTheDocument()
    expect(screen.queryByRole("table")).not.toBeInTheDocument()
    // No section is only a heading: each has text of its own beyond its title.
    for (const section of document.querySelectorAll("main section[aria-labelledby]")) {
      const heading = section.querySelector("h3")?.textContent ?? ""
      expect((section.textContent ?? "").replace(heading, "").trim(), `the ${heading} section has content`).not.toBe("")
    }
  })
})

// #1571 part 7a (#1839): the Overview keeps its Recording notice and the per-member costs behind a disclosure, so the tiles and
// Size fit in the first screen. Both stay in the page for a keyboard and a screen reader: a summary opens each one.
describe("the Overview disclosures", () => {
  const entry = { measure: "rate_limit_windows", started_at: "2026-11-20T00:00:00", covered: false, reason: "before_recording" }
  const cost = { value_usd: 412.4, coverage: "partial", members_total: 7, members_known: 6,
    unknown_members: [{ member: "B3", reason: "harness_not_read" }], prices_as_of: "2026-11-15", reasons: [] }
  it.each([
    ["the Recording notice sits behind the coverage line", { recorded_coverage: [entry] }, () => screen.getByRole("note", { hidden: true }),
      (line: HTMLElement) => line.closest("summary"), "Recording began during this campaign"],
    ["the per-member costs sit behind a Per-member details summary in the cost tile", { cost }, () => within(tile("Cost so far (API-equivalent)")).getByText(/B3 unknown/),
      () => within(tile("Cost so far (API-equivalent)")).getByText("Per-member details").closest("summary"), "B3 unknown"],
  ] as [string, Record<string, unknown>, () => HTMLElement, (line: HTMLElement) => Element | null, string][])("%s", async (_name, over, body, summaryOf, text) => {
    open(page({ snapshot: snapshot(over) }))
    mount()
    await screen.findByRole("group", { name: "Headline" })
    // The tabbed Overview says Overview in its tab, so its heading is for assistive technology only.
    expect(screen.getByRole("heading", { level: 3, name: "Overview" })).toHaveClass("sr-only")
    const content = body()
    expect(content).toHaveTextContent(text)
    const details = content.closest("details")
    expect(details, "the text is the body of a details element").not.toBeNull()
    expect(details).not.toHaveAttribute("open")
    const summary = summaryOf(screen.queryByText(/^Coverage: /) as HTMLElement)
    expect(summary?.parentElement).toBe(details)
    fireEvent.click(summary!)
    expect(details).toHaveAttribute("open")
  })
})
