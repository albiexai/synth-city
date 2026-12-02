import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { resetFactoryReads } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1493 (#1253 piece 4): the top bottlenecks of the live campaign page. The ranking and its thresholds come from the
// snapshot. The page shows them, with their evidence. It never applies anything. Unknown is never "none".
const AS_OF = "2026-11-28T14:20:00";
const KEY = "deck:campaign-top:41";
const stage = (over = {}) => ({
  key: "waiting:decision:the Leader", group: "waiting", stage: "decision", actor: "the Leader", credited_seconds: 15120, share: 0.27,
  items: 14, median_seconds: 540, small_sample: false, coverage: "full", ...over,
});
const ranked = [
  stage(),
  stage({ key: "process:required_check:e2e", group: "process", stage: "required_check", actor: "e2e", credited_seconds: 11160, share: 0.2, items: 41, median_seconds: 300 }),
  stage({ key: "waiting:decision:the Supervisor", actor: "the Supervisor", credited_seconds: 8280, share: 0.15, items: 8, median_seconds: 600 }),
  stage({ key: "process:review:V1", group: "process", stage: "review", actor: "V1", credited_seconds: 6840, share: 0.12, items: 41, median_seconds: 120 }),
];
const whole = (over = {}) => ({
  window: "whole_campaign", label: "Whole campaign", started_at: "2026-11-26T08:00:00", as_of: AS_OF, coverage: "full", unknown_reasons: [],
  items: 41, credited_seconds: 55800, state: "ranked", stages: ranked, largest_observed: null, ...over,
});
const bottlenecks = (over = {}) => ({
  whole_campaign: whole(over), last_four_hours: whole({ window: "last_four_hours", label: "Last 4 hours" }),
  minimum_share: 0.1, minimum_items: 5, new_since_last_visit: null,
});
const metric = (name: string, value: number) => ({ name, counting_unit: "issue", value, sample_count: 63, unknown_count: 0,
  unknown_reasons: [], source: "x", coverage: "full" });
function page(snapshotOver: Record<string, unknown> = {}, campaignOver: Record<string, unknown> = {}) {
  return {
    schema_version: 1, source: "live", frozen_at: null, reason: null,
    campaign: { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
      team: { id: 9, name: "synth-city-v4.4" }, ...campaignOver },
    snapshot: { campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: AS_OF,
      metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 3), metric("closed_without_delivery", 1)],
      recorded_coverage: [], item_time: null, friction: null, bottlenecks: bottlenecks(), ...snapshotOver },
  };
}
function open(body: unknown) {
  window.history.replaceState({}, "", "/insights/retrospectives/41");
  return fixtureFetch((path) => path === "factory/campaigns/41/snapshot"
    ? jsonResponse(body)
    : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }));
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const section = async () => screen.findByRole("region", { name: "Top bottlenecks" });
const card = (section_: HTMLElement, name: RegExp) => within(section_).getAllByRole("article").find((el) => name.test(el.textContent ?? ""))!;

let clipboard: { writeText: ReturnType<typeof vi.fn> };
beforeEach(() => {
  resetFactoryReads();
  localStorage.clear();
  localStorage.setItem("theme", "dark");
  vi.stubGlobal("APP_VERSION", "0.0.0-test");
  clipboard = { writeText: vi.fn().mockResolvedValue(undefined) };
  Object.defineProperty(navigator, "clipboard", { value: clipboard, configurable: true });
});
afterEach(() => {
  cleanup();
  resetFactoryReads();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

describe("the ranking", () => {
  it("shows the first three ranked stages in order with time, share, items and median, names the window, the other stages, what counts and each group, and sits after the headline tiles", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    const cards = within(top).getAllByRole("article");
    expect(cards).toHaveLength(3);
    expect(cards[0]).toHaveTextContent("Waiting for the Leader");
    expect(cards[0]).toHaveTextContent(/4 h 12 min · 27% of waiting and process time · 14 items/);
    expect(cards[0]).toHaveTextContent(/median 9 min per item/);
    expect(cards[1]).toHaveTextContent("Required check: e2e");
    expect(cards[2]).toHaveTextContent("Waiting for the Supervisor");
    expect(top).toHaveTextContent("Whole campaign");

    // The other stages above the thresholds are named in one line, not as cards.
    expect(within(top).queryByText("Review: V1", { selector: "h4" })).not.toBeInTheDocument();
    expect(top).toHaveTextContent(/Also above the thresholds: Review: V1 \(1 h 54 min · 12% · 41 items\)/);
    // What counts: the minimum share, the minimum items and the time they are measured against.
    expect(top).toHaveTextContent(/10% or more of waiting-and-process time \(15 h 30 min across 41 items\) and 5 or more items/);
    // Which group each stage is in.
    expect(card(top, /Leader/)).toHaveTextContent("Waiting on someone");
    expect(card(top, /e2e/)).toHaveTextContent("Process");
    // The section comes after the headline tiles on the page.
    const tiles = await screen.findByRole("group", { name: "Headline" });
    expect(tiles.compareDocumentPosition(top) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await act(async () => { await Promise.resolve(); });
  });

  it("labels a small sample, and a stage's own coverage word, never partial for unavailable", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ stages: [stage({ small_sample: true, items: 3, coverage: "partial" }),
      stage({ key: "k2", actor: "the Director", coverage: "unavailable" })] }) }));
    mount();
    const top = await section();
    expect(card(top, /Leader/)).toHaveTextContent(/small sample/);
    expect(card(top, /Leader/)).toHaveTextContent(/partial/);
    expect(card(top, /Director/)).toHaveTextContent(/unavailable/);
    expect(card(top, /Director/)).not.toHaveTextContent(/partial|small sample/);
  });
});

describe("the other states", () => { // invariant
  it("says none is above the thresholds, and names the largest stage anyway", async () => {
    open(page({ bottlenecks: bottlenecks({ state: "below_thresholds", stages: [], items: 3,
      largest_observed: stage({ actor: "e2e", group: "process", stage: "required_check", items: 3, small_sample: true, share: 0.08 }) }) }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/None above the thresholds/);
    expect(top).toHaveTextContent(/Largest so far: Required check: e2e/);
    expect(top).toHaveTextContent(/3 items/);
    expect(within(top).queryAllByRole("article")).toHaveLength(0);
  });

  it("says the ranking is unknown, with the reasons, and never says none", async () => {
    open(page({ bottlenecks: bottlenecks({ state: "unknown", stages: [], coverage: "partial", unknown_reasons: ["actor_unavailable"],
      largest_observed: stage() }) }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/Ranking unknown/);
    expect(top).toHaveTextContent(/the actor is not known/);
    expect(top).toHaveTextContent(/Largest observed so far: Waiting for the Leader/);
    expect(top).not.toHaveTextContent(/None above the thresholds/);
  });

  it("reads unknown, with the reason, when the snapshot has no ranking", async () => {
    open(page({ bottlenecks: null }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/unknown · the snapshot has no ranking/);
    expect(within(top).queryAllByRole("article")).toHaveLength(0);
  });

  it("says the total time is unknown when the window gives none, never zero", async () => {
    open(page({ bottlenecks: bottlenecks({ credited_seconds: null }) }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/waiting-and-process time \(unknown across 41 items\)/);
  });
});

describe("new since your last visit", () => { // invariant
  const badge = /New since your last visit/;

  it("shows no badge on the first visit, and remembers the top stage", async () => {
    open(page());
    mount();
    const top = await section();
    expect(within(top).queryByText(badge)).not.toBeInTheDocument();
    expect(localStorage.getItem(KEY)).toBe("waiting:decision:the Leader");
  });

  it("shows the badge on the top stage when it changed since the last visit and the coverage is full", async () => {
    localStorage.setItem(KEY, "process:review:V1");
    open(page());
    mount();
    const top = await section();
    expect(within(card(top, /Leader/)).getByText(badge)).toBeInTheDocument();
    expect(within(card(top, /e2e/)).queryByText(badge)).not.toBeInTheDocument();
  });

  it("shows no badge when the top stage is the same", async () => {
    localStorage.setItem(KEY, "waiting:decision:the Leader");
    open(page());
    mount();
    expect(within(await section()).queryByText(badge)).not.toBeInTheDocument();
  });

  it("shows no badge, and keeps the old key, when the coverage is not full", async () => {
    localStorage.setItem(KEY, "process:review:V1");
    open(page({ bottlenecks: bottlenecks({ coverage: "partial" }) }));
    mount();
    expect(within(await section()).queryByText(badge)).not.toBeInTheDocument();
    expect(localStorage.getItem(KEY)).toBe("process:review:V1");
  });

  it("works when the browser storage is blocked", async () => {
    // Only this page's key is blocked: the theme provider and the rest of the app read their own keys as before.
    const get = Storage.prototype.getItem;
    const set = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (this: Storage, key: string) {
      if (key.startsWith("deck:campaign-top:")) throw new Error("blocked");
      return get.call(this, key);
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith("deck:campaign-top:")) throw new Error("blocked");
      set.call(this, key, value);
    });
    open(page());
    mount();
    const top = await section();
    expect(within(top).getAllByRole("article")).toHaveLength(3);
    expect(within(top).queryByText(badge)).not.toBeInTheDocument();
  });
});

describe("copy evidence", () => {
  const expected = [
    "Top bottleneck 1 of the live campaign page", "Window: Whole campaign", "Stage: decision (waiting on someone)",
    "Actor: the Leader", "Time: 4 h 12 min · 27% of waiting and process time (15 h 30 min across 41 items)", "Items: 14", "Median per item: 9 min",
    "Counted at 10% or more and 5 or more items", "Coverage: full",
  ].join("\n");

  it("copies the evidence that the card shows, as plain text", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalledTimes(1));
    expect(clipboard.writeText).toHaveBeenCalledWith(expected);
    expect(await within(card(top, /Leader/)).findByText("Copied")).toBeInTheDocument();
  });

  it("copies the second card's own figures", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    fireEvent.click(within(card(top, /e2e/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    const text = clipboard.writeText.mock.calls[0][0] as string;
    expect(text).toContain("Top bottleneck 2 of the live campaign page");
    expect(text).toContain("Stage: required check (process)");
    expect(text).toContain("Actor: e2e");
    expect(text).toContain("Items: 41");
    expect(text).not.toContain("Leader");
  });

  it("shows a required check by name and copies its full identity", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ stages: [stage({ key: "process:required_check:o/a1[github-actions]:e2e",
      group: "process", stage: "required_check", actor: "o/a1[github-actions]:e2e", items: 41 })] }) }));
    mount();
    const top = await section();
    const shown = card(top, /e2e/);
    expect(shown.textContent).not.toContain("github-actions");
    fireEvent.click(within(shown).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).toContain("Actor: e2e (o/a1[github-actions]:e2e)");
  });

  it("shows the text to select when the clipboard is blocked", async () => { // invariant
    clipboard.writeText.mockRejectedValue(new Error("denied"));
    open(page());
    mount();
    const top = await section();
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    const box = await within(card(top, /Leader/)).findByRole("textbox", { name: "Evidence to copy" });
    expect(box).toHaveValue(expected);
    expect(box).toHaveAttribute("readonly");
    expect(within(card(top, /Leader/)).queryByText("Copied")).not.toBeInTheDocument();
  });

  it("holds no private value", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).not.toMatch(/token|nonce|lease|password|secret/i);
  });
});

describe("review 518", () => {
  const effort = stage({ key: "waiting:effort:the Leader", stage: "effort", credited_seconds: 9000, share: 0.16, items: 6 });

  it("tells two waits of the same actor apart, in the heading and in the copied identity", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ stages: [stage(), effort] }) }));
    mount();
    const top = await section();
    const headings = within(top).getAllByRole("heading", { level: 4 }).map((h) => h.textContent);
    expect(headings[0]).toContain("Waiting for the Leader (decision)");
    expect(headings[1]).toContain("Waiting for the Leader (effort)");
    fireEvent.click(within(within(top).getAllByRole("article")[1]).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).toContain("Stage: effort (waiting on someone)");
    expect(clipboard.writeText.mock.calls[0][0]).toContain("Actor: the Leader");
  });

  it("keeps the manual-copy text current when the snapshot refreshes with the fallback open", async () => { // invariant
    clipboard.writeText.mockRejectedValue(new Error("denied"));
    let items = 14;
    window.history.replaceState({}, "", "/insights/retrospectives/41");
    fixtureFetch((path) => path === "factory/campaigns/41/snapshot"
      ? jsonResponse(page({ bottlenecks: bottlenecks({ stages: [stage({ items })] }) }))
      : jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] }));
    mount();
    const top = await section();
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    const box = await within(card(top, /Leader/)).findByRole("textbox", { name: "Evidence to copy" });
    expect((box as HTMLTextAreaElement).value).toContain("Items: 14");
    items = 19;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(card(top, /Leader/)).toHaveTextContent(/19 items/));
    const after = (within(card(top, /Leader/)).getByRole("textbox", { name: "Evidence to copy" }) as HTMLTextAreaElement).value;
    expect(after).toContain("Items: 19");
    expect(after).not.toContain("Items: 14");
  });

  it("never rounds a share below the cutoff up to it, in the line and in nothing that implies it qualified", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ state: "below_thresholds", stages: [], items: 14,
      largest_observed: stage({ share: 0.0996, credited_seconds: 996, items: 14, small_sample: false }) }) }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/None above the thresholds/);
    expect(top).toHaveTextContent(/9\.9% of waiting and process time/);
    expect(top).not.toHaveTextContent(/\b10% of waiting and process time/);
  });

  it("shows a stage that the server qualified as the cutoff, even when its share serializes just under it", async () => { // invariant
    // Five items of 10.001 s of decision wait and 90.009 s of check time: exactly one tenth, serialized as 0.09999999999999999.
    open(page({ bottlenecks: bottlenecks({ stages: [stage({ key: "k1", actor: "e2e", group: "process", stage: "required_check", share: 0.9 }),
      stage({ share: 0.09999999999999999 })] }) }));
    mount();
    const top = await section();
    expect(card(top, /Leader/)).toHaveTextContent(/10% of waiting and process time/);
    expect(card(top, /Leader/)).not.toHaveTextContent(/9\.9%/);
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).toContain("· 10% of waiting and process time");
    expect(clipboard.writeText.mock.calls[0][0]).not.toContain("9.9%");
  });

  it("shows a qualified stage in the other-stages line as the cutoff too", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ stages: [stage({ key: "a", actor: "A" }), stage({ key: "b", actor: "B" }), stage({ key: "c", actor: "C" }),
      stage({ key: "d", actor: "D", share: 0.09999999999999999 })] }) }));
    mount();
    expect(await section()).toHaveTextContent(/Waiting for D \(decision\) \(.* · 10% · 14 items\)/);
  });

  it("shows a share exactly at the cutoff as the cutoff, and the card and the copied text agree", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ stages: [stage({ share: 0.1 })] }) }));
    mount();
    const top = await section();
    expect(card(top, /Leader/)).toHaveTextContent(/10% of waiting and process time/);
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).toContain("27%".replace("27", "10"));
  });

  it("shows each stage's coverage, also when it is full, and ties the total time to its own item count", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    expect(card(top, /Leader/)).toHaveTextContent(/coverage full/);
    expect(top).toHaveTextContent(/\(15 h 30 min across 41 items\)/);
    // The 14 items belong to the stage. The 41 belong to the window: the two are never mixed.
    expect(card(top, /Leader/)).toHaveTextContent(/14 items/);
    expect(card(top, /Leader/)).not.toHaveTextContent(/41 items/);
  });

  it("says the window item count is unknown, never a number, when the window gives none", async () => { // invariant
    open(page({ bottlenecks: bottlenecks({ items: null }) }));
    mount();
    const top = await section();
    expect(top).toHaveTextContent(/\(15 h 30 min across an unknown number of items\)/);
    fireEvent.click(within(card(top, /Leader/)).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalled());
    expect(clipboard.writeText.mock.calls[0][0]).toContain("across an unknown number of items");
  });
});

describe("the settings link", () => {
  it("links a waiting stage to the team page and a process stage to the repositories page, with no value, and offers no action that applies anything", async () => { // invariant
    open(page());
    mount();
    const top = await section();
    const waiting = within(card(top, /Leader/)).getByRole("link", { name: /settings/i });
    const process = within(card(top, /e2e/)).getByRole("link", { name: /settings/i });
    expect(waiting).toHaveAttribute("href", "/teams/9");
    expect(process).toHaveAttribute("href", "/repositories");
    for (const link of [waiting, process]) expect(link.getAttribute("href")).not.toMatch(/[?#=]/);
    // The section offers no action that applies anything.
    const names = within(top).getAllByRole("button").map((button) => button.textContent);
    expect(names.every((name) => name === "Copy evidence")).toBe(true);
    expect(top).not.toHaveTextContent(/apply|ask the|finish/i);
  });

  it("links a waiting stage to the teams list when the team was retired", async () => { // invariant
    open(page({}, { team: null }));
    mount();
    const top = await section();
    expect(within(card(top, /Leader/)).getByRole("link", { name: /settings/i })).toHaveAttribute("href", "/teams");
  });

});

// #1906: the free-builder wait (#1853) says that the queue is measured per team scope, and, under unknown queue time,
// what share of the queue it was; the copied evidence carries the same
describe("the free-builder wait", () => {
  // A share that rounds to 0% or 100% but is neither says so (V1 on #1931)
  it.each([["with unknown queue time", 0.0625, "6%"], ["with one unknown minute in 451", 1 / 451, "less than 1%"],
    ["with 30 known seconds in 2 hours", 7200 / 7230, "more than 99%"], ["fully known", null, null]])(
    "discloses the team scope and, %s, the unknown share, on the card and in the copied evidence", async (_, share, shown) => {
    const partial = shown !== null;
    const builderFree = stage({ key: "waiting:dispatch_builder_free:dispatch", stage: "dispatch_builder_free", actor: "dispatch",
      coverage: partial ? "partial" : "full", queue_unknown_share: share });
    open(page({ bottlenecks: bottlenecks({ stages: [builderFree, ...ranked.slice(0, 2)] }) }));
    mount();
    const top = await section();
    const builder = card(top, /dispatch builder free|a builder was free/); // the label as now, or as #1923 words it
    const unknownNote = `Partial: ${shown} of the queue had an unknown limit or occupancy`;
    expect(builder).toHaveTextContent("Queue measured per team scope, not per repository");
    if (partial) expect(builder).toHaveTextContent(unknownNote);
    else expect(builder).not.toHaveTextContent("Partial:");
    expect(card(top, /Leader/)).not.toHaveTextContent("Queue measured per team scope");  // other stages carry neither
    fireEvent.click(within(builder).getByRole("button", { name: "Copy evidence" }));
    await waitFor(() => expect(clipboard.writeText).toHaveBeenCalledTimes(1));
    const copied = clipboard.writeText.mock.calls[0][0] as string;
    expect(copied).toContain("Queue measured per team scope, not per repository");
    expect(copied.includes(unknownNote)).toBe(partial);
  });
});
