import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { AgentViews } from "../src/features/factory/components/campaign/AgentViews";
import { resetFactoryReads } from "../src/features/factory/reads";
import askListRoute from "./fixtures/factory/campaign-asks-route.json";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1475 (#1260 part 2, part 1 of the split): the agents' views of the campaign page. One read-only card per asked agent
// shows its latest ask, its reply marked as judgement, whether it is stale, and its lesson. Unknown is never "current".
const SNAPSHOT = "factory/campaigns/41/snapshot";
const AS_OF = "2026-11-28T14:20:00";
const campaign = { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
  team: { id: 9, name: "synth-city-v4.4" } };
const ASKS = askListRoute.path.replace("/api/v1/", "").replace("{campaign_id}", String(campaign.id));
const metric = (name: string, value: number) => ({ name, counting_unit: "issue", value, sample_count: 63, unknown_count: 0,
  unknown_reasons: [], source: "github_membership", coverage: "full" });
const snapshot = { campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: AS_OF, item_time: null, friction: null,
  metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 0), metric("closed_without_delivery", 0)],
  recorded_coverage: [], repositories: [{ repo: "o/a1", issues: 40, complete: true, reason: null }] };
const live = { schema_version: 1, source: "live", frozen_at: null, reason: null, campaign, snapshot,
  scope: { kind: "campaign", repository: null, team_wide: [] } };
const ask = (id: number, key: string, label: string, role: string, over: Record<string, unknown> = {}) => ({
  id, campaign_id: 41, role, agent_key: key, agent_label: label, status: "answered", director_question: null,
  created_at: "2026-11-28T14:05:00", referenced_version_id: 7, referenced_version: 3, page_link: "/insights/retrospectives/41?version=7",
  calculation_version: "v12", current_version_id: 7, version_changed: false, stale: false, metrics_unchanged: true,
  state: "known", unknown_reason: null,
  reply: { id: id + 1000, body: `${label} says the queue was the limit.`, created_at: "2026-11-28T14:11:00", snapshot_version_id: 7 },
  lesson: null, ...over,
});
const LEADER = ask(10, "member:1", "L1", "leader");
const SUPERVISOR = ask(11, "supervisor:6", "Supervisor", "supervisor", {
  stale: true, version_changed: true, current_version_id: 9, director_question: "Why did hand merges rise?",
  lesson: { id: 2001, text: "Raise the hand-merge quota.", created_at: "2026-11-28T14:30:00", snapshot_version_id: 7 } });
const VERIFIER = ask(12, "member:3", "V1", "verifier", { status: "open", reply: null });

const frozenPage = (views: unknown[]) => ({ ...live, source: "frozen", frozen_at: "2026-11-27T10:00:00",
  snapshot: { ...snapshot, lessons: { changes: [], change_coverage: "full", timing_coverage: "full", timing_unknown_reasons: [], unacted_suggestions: [], views } },
  campaign: { ...campaign, status: "finished", finished_at: "2026-11-27T09:00:00" } });

type Handler = (path: string, query: URLSearchParams) => Response | undefined;
function serve(asks: unknown = [LEADER, SUPERVISOR, VERIFIER], body: unknown = live, url = "/insights/retrospectives/41", over: Handler = () => undefined) {
  window.history.replaceState({}, "", url);
  return fixtureFetch((path, query, options) => {
    const special = over(path, query);
    if (special) return special;
    if (path === SNAPSHOT) return jsonResponse(body);
    if (path === ASKS && (options?.method ?? "GET") === askListRoute.method) return jsonResponse(asks);
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
  });
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const section = () => screen.findByRole("region", { name: "Agents' views" });
const card = async (title: string) => within(await section()).getByRole("article", { name: title });

beforeEach(() => {
  resetFactoryReads();
  localStorage.setItem("theme", "dark");
  vi.stubGlobal("APP_VERSION", "0.0.0-test");
});
afterEach(() => {
  cleanup();
  resetFactoryReads();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  window.history.replaceState({}, "", "/");
});

describe("the cards", () => { // invariant
  it("shows a reply, a stale ask and a lesson, each on its own card", async () => {
    serve();
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent("L1 says the queue was the limit.");
    expect(leader).toHaveTextContent("Answered");
    expect(leader).toHaveTextContent("Judgement");
    const supervisor = await card("Supervisor's view");
    expect(supervisor).toHaveTextContent("Stale: the pinned snapshot is out of date.");
    expect(supervisor).toHaveTextContent("Why did hand merges rise?");
    expect(supervisor).toHaveTextContent("Lesson recorded");
    expect(supervisor).toHaveTextContent("Raise the hand-merge quota.");
    const verifier = await card("V1's view");
    expect(verifier).toHaveTextContent("Open · waiting for a reply");
    expect(verifier).not.toHaveTextContent("Judgement");
  });

  it("orders the cards Leader, Supervisor, then verifiers by label, one card per agent, with the agent's asks newest first", async () => {
    const v2 = ask(13, "member:4", "V2", "verifier");
    const older = ask(5, "member:1", "L1", "leader", { created_at: "2026-11-28T13:00:00", reply: { ...LEADER.reply, body: "An older view." } });
    const a1 = ask(19, "member:6", "A1", "verifier");
    serve([v2, VERIFIER, a1, older, SUPERVISOR, LEADER]);
    mount();
    await section();
    const titles = within(await section()).getAllByRole("article").map((a) => a.getAttribute("aria-label"));
    expect(titles).toEqual(["Leader's view", "Supervisor's view", "A1's view", "V1's view", "V2's view"]);
    const leader = await card("Leader's view");
    expect(leader.textContent!.indexOf("L1 says the queue was the limit.")).toBeLessThan(leader.textContent!.indexOf("An older view."));
  });

  it("shows a Director question and the later finish lesson request of one Leader, each with its question and answer", async () => {
    const director = ask(20, "member:1", "L1", "leader", { kind: "director", created_at: "2026-11-28T07:11:00",
      role_question: "Coordination and flow: what did the queue do?", director_question: "How many tests did the campaign add?", reply: { ...LEADER.reply!, body: "Forty." } });
    const finish = ask(21, "member:1", "L1", "leader", { kind: "finish", created_at: "2026-11-28T08:14:00",
      role_question: "Coordination and flow: what held items up?", reply: { ...LEADER.reply!, body: "The queue was the limit." } });
    serve([director, finish]);
    mount();
    const leader = await card("Leader's view");
    expect(within(await section()).getAllByRole("article")).toHaveLength(1);
    for (const text of ["Your question", "Question: Coordination and flow: what did the queue do?", "How many tests did the campaign add?", "Forty.",
      "Finish lesson", "Question: Coordination and flow: what held items up?", "The queue was the limit."]) {
      expect(leader).toHaveTextContent(text);
    }
    expect(leader.textContent!.indexOf("Finish lesson")).toBeLessThan(leader.textContent!.indexOf("Your question"));
    // #1992: the newest ask shows; the earlier one is behind a toggle and stays in the DOM.
    expect(within(leader).getByText("The queue was the limit.")).toBeVisible();
    expect(within(leader).getByText("Forty.")).not.toBeVisible();
    const toggle = within(leader).getByRole("button", { name: "Show 1 earlier ask" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(within(leader).getByText("Forty.")).toBeVisible();
    expect(within(leader).getByRole("button", { name: "Hide 1 earlier ask" })).toHaveAttribute("aria-expanded", "true");
  });

  it("shows a request that the finish closed as closed, keeps a late reply, and offers no lesson for it", () => {
    const state = { error: null, refreshing: false, retrying: false, stopped: false, data: [
      ask(30, "supervisor:6", "Supervisor", "supervisor", { kind: "finish", status: "superseded", role_question: "The factory and the process.",
        reply: { ...LEADER.reply!, body: "A process view after the freeze." } }),
      ask(31, "member:3", "V1", "verifier", { kind: "finish", status: "superseded", reply: null, created_at: "2026-11-28T08:00:00" }),
      ask(32, "member:3", "V1", "verifier", { kind: "director", created_at: "2026-11-28T09:00:00", director_question: null,
        role_question: "Quality and rework: what was wrong in submissions?" }),
    ] };
    render(<MemoryRouter><AgentViews state={state} onRetry={() => undefined} wholeCampaign={false} onAsk={() => undefined}
      onLesson={() => undefined} supervisor /></MemoryRouter>);
    const supervisor = screen.getByRole("article", { name: "Supervisor's view" });
    expect(supervisor).toHaveTextContent("Not answered before the freeze · replied later");
    expect(supervisor).toHaveTextContent("A process view after the freeze.");
    expect(supervisor).toHaveTextContent("Question: The factory and the process.");
    expect(within(supervisor).queryByRole("button", { name: /Record a lesson/ })).toBeNull();
    const verifier = screen.getByRole("article", { name: "V1's view" });
    expect(verifier).toHaveTextContent("Not answered before the freeze");
    // A Director ask with no text of its own still shows the standard question that its request stored.
    expect(verifier).toHaveTextContent("Question: Quality and rework: what was wrong in submissions?");
    expect(verifier).not.toHaveTextContent("Director's question:");
    expect(within(verifier).getAllByRole("button", { name: /Record a lesson/ })).toHaveLength(1);
  });

  it("says Current for a current ask, Stale for a moved one and Unknown, with its reason, for an unknown one", async () => {
    const unknown = ask(14, "member:5", "V3", "verifier", { stale: null, state: "unknown", unknown_reason: "version_missing", metrics_unchanged: null });
    serve([LEADER, SUPERVISOR, unknown]);
    mount();
    expect(await card("Leader's view")).toHaveTextContent(/Current/);
    expect(await card("Supervisor's view")).toHaveTextContent(/Stale/);
    const v3 = await card("V3's view");
    expect(v3).toHaveTextContent("Unknown whether stale");
    expect(v3).toHaveTextContent("version missing");
    expect(v3).not.toHaveTextContent(/Current/);
  });

  it.each([
    [true, "The recorded numbers are unchanged."],
    [false, "The recorded numbers have changed."],
    [null, "The recorded numbers could not be compared."],
  ])("keeps Stale and the out-of-date pin when the metric comparison is %s, and says what it recorded", async (same, sentence) => {
    serve([ask(15, "member:1", "L1", "leader", { stale: true, version_changed: true, metrics_unchanged: same })]);
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent("Stale: the pinned snapshot is out of date.");
    expect(leader).toHaveTextContent(sentence);
    for (const other of ["The recorded numbers are unchanged.", "The recorded numbers have changed.", "The recorded numbers could not be compared."]) {
      if (other !== sentence) expect(leader).not.toHaveTextContent(other);
    }
    expect(leader).not.toHaveTextContent(/numbers have moved/);
    expect(leader).not.toHaveTextContent(/Current/);
  });

  it("says nothing about the recorded numbers on a current ask or an unknown one", async () => {
    const unknown = ask(16, "member:3", "V1", "verifier", { stale: null, state: "unknown", unknown_reason: "version_missing", metrics_unchanged: null });
    serve([LEADER, unknown]);
    mount();
    expect(await card("Leader's view")).not.toHaveTextContent("recorded numbers");
    expect(await card("V1's view")).not.toHaveTextContent("recorded numbers");
  });

  // #2114: the freeze writes a final version with the same numbers over a pin to the staged one. On a finished campaign
  // an unchanged comparison is not a stale view.
  const finished = (extra: Record<string, unknown> = {}) => ({ ...live, source: "frozen", campaign: { ...campaign, status: "finished" }, ...extra });
  it("drops the Stale banner on a finished campaign when the recorded numbers are unchanged", async () => {
    serve([ask(15, "member:1", "L1", "leader", { stale: true, version_changed: true, metrics_unchanged: true })], finished());
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent("Current · the final snapshot has the same numbers");
    expect(leader).not.toHaveTextContent("Stale");
    expect(leader).not.toHaveTextContent("out of date");
  });

  it.each([
    [false, "The recorded numbers have changed."],
    [null, "The recorded numbers could not be compared."],
  ])("keeps the Stale banner on a finished campaign when the comparison is %s", async (same, sentence) => {
    serve([ask(15, "member:1", "L1", "leader", { stale: true, version_changed: true, metrics_unchanged: same })], finished());
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent("Stale: the pinned snapshot is out of date.");
    expect(leader).toHaveTextContent(sentence);
    expect(leader).not.toHaveTextContent("Current");
  });

  it("links each sent ask to its own pin and keeps frozen cards read-only", async () => {
    const supervisor = { ...SUPERVISOR, referenced_version_id: 9, referenced_version: 4, page_link: "/insights/retrospectives/41?version=9" };
    serve([LEADER, supervisor], { ...live, source: "frozen", campaign: { ...campaign, status: "finished" } });
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent(/Asked .* · pinned to snapshot version 3/);
    expect(within(leader).getByRole("link", { name: "snapshot version 3" })).toHaveAttribute("href", LEADER.page_link);
    expect(within(await card("Supervisor's view")).getByRole("link", { name: "snapshot version 4" })).toHaveAttribute("href", supervisor.page_link);
    expect(within(await section()).queryAllByRole("button")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /ask|finish|lesson/i })).not.toBeInTheDocument();
  });

  it("shows a reply as text, never as markup", async () => {
    const hostile = ask(18, "member:1", "L1", "leader", { reply: { ...LEADER.reply, body: "<b>bold</b><img src=x onerror=alert(1)>" } });
    serve([hostile]);
    mount();
    const leader = await card("Leader's view");
    expect(leader).toHaveTextContent("<b>bold</b><img src=x onerror=alert(1)>");
    expect(leader.querySelector("b, img")).toBeNull();
  });

  // #1992: a reply is Markdown. Raw HTML stays text (above), and a script link has no target.
  it("renders a reply's Markdown: a heading, a list, a code block and a link", async () => {
    const body = "## Findings\n\n- The queue\n- The reviews\n\n```python\nprint('rerun')\n```\n\nSee [the run](https://example.com/run) and [this](javascript:alert(1)).";
    serve([ask(18, "member:1", "L1", "leader", { reply: { ...LEADER.reply, body } })]);
    mount();
    const leader = await card("Leader's view");
    expect(within(leader).getByRole("heading", { name: "Findings" })).toBeInTheDocument();
    expect(within(leader).getAllByRole("listitem").map((item) => item.textContent)).toEqual(["The queue", "The reviews"]);
    expect([...leader.querySelectorAll("code")].some((code) => code.textContent?.includes("print('rerun')"))).toBe(true);
    expect(within(leader).getByRole("link", { name: "the run" })).toHaveAttribute("href", "https://example.com/run");
    expect(within(leader).getByText("this").getAttribute("href") ?? "").not.toContain("javascript");
    expect(leader).not.toHaveTextContent("## Findings");
  });

  it("caps a reply taller than twelve rendered lines, measured again when it becomes visible, keeping the full text", () => {
    // jsdom has no layout: the stubs give a wrapped paragraph (one source line) a rendered height above the cap, a short
    // reply a small one, and a hidden tab no height at all.
    let visible = false;
    const callbacks: (() => void)[] = [];
    vi.stubGlobal("ResizeObserver", class {
      constructor(private readonly callback: () => void) {}
      observe() { callbacks.push(this.callback); this.callback(); }
      disconnect() {}
      unobserve() {}
    });
    const height = (element: HTMLElement) => (!visible ? 0 : (element.textContent ?? "").length > 500 ? 900 : 40);
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) { return height(this); });
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) { return Math.min(height(this), 288); });
    const wrapped = `The queue held ${"every item behind the previous review, ".repeat(28)}until the end.`; // about 1,100 characters, no line break
    const state = { error: null, refreshing: false, retrying: false, stopped: false, data: [
      ask(40, "member:1", "L1", "leader", { reply: { ...LEADER.reply!, body: wrapped } }),
      ask(41, "supervisor:6", "Supervisor", "supervisor", { reply: { ...LEADER.reply!, body: "A short view." } }),
    ] };
    render(<MemoryRouter><AgentViews state={state} onRetry={() => undefined} wholeCampaign={false} /></MemoryRouter>);
    const leader = screen.getByRole("article", { name: "Leader's view" });
    expect(within(leader).queryByRole("button", { name: "Show more" })).toBeNull(); // hidden: nothing to measure yet
    visible = true;
    act(() => callbacks.forEach((callback) => callback()));
    const more = within(leader).getByRole("button", { name: "Show more" });
    const text = document.getElementById(more.getAttribute("aria-controls")!)!;
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(text).toHaveClass("max-h-72", "overflow-hidden");
    expect(text).toHaveTextContent("until the end."); // clipped, never removed
    fireEvent.click(more);
    expect(within(leader).getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
    expect(text).not.toHaveClass("max-h-72");
    fireEvent.click(within(leader).getByRole("button", { name: "Show less" }));
    expect(within(leader).getByRole("button", { name: "Show more" })).toHaveAttribute("aria-expanded", "false");
    expect(within(screen.getByRole("article", { name: "Supervisor's view" })).queryByRole("button", { name: "Show more" })).toBeNull();
    vi.restoreAllMocks();
  });
});

describe("the pinned snapshot route", () => { // invariant
  it.each(["", "not-an-id", "7&version=8"])("fails closed for an invalid or ambiguous pin (%s)", async (version) => {
    const fixture = serve([], live, `/insights/retrospectives/41?version=${version}`);
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("This snapshot pin is unknown.");
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    expect(fixture.requests.filter(({ path }) => path.startsWith(SNAPSHOT) || path === ASKS)).toHaveLength(0);
  });
});

describe("what is not known", () => { // invariant
  it("says that no asks are available to display, for an empty list", async () => {
    serve([]);
    mount();
    expect(await section()).toHaveTextContent("No asks are available to display.");
    expect(await section()).not.toHaveTextContent("No agent has been asked");
  });

  it.each([["a failed read", () => jsonResponse({ detail: "boom" }, 500)], ["an answer that is not a list", () => jsonResponse({ rows: [] })]])(
    "says Unknown, never 'no asks', for %s, and Retry reads again", async (_name, failure) => {
      let failing = true;
      serve([LEADER], live, "/insights/retrospectives/41", (path) => (path === ASKS && failing ? failure() : undefined));
      mount();
      const region = await section();
      expect(await within(region).findByText(/Unknown · the asks could not be read/)).toBeInTheDocument();
      expect(region).not.toHaveTextContent("No asks are available");
      failing = false;
      fireEvent.click(within(region).getByRole("button", { name: "Retry reading the agents' views" }));
      expect(await card("Leader's view")).toBeInTheDocument();
    });

  it("keeps the earlier cards, says that the latest read failed and offers Retry, when a later read fails", async () => {
    let failing = false;
    serve([LEADER], live, "/insights/retrospectives/41", (path) => (path === ASKS && failing ? jsonResponse({ detail: "boom" }, 500) : undefined));
    mount();
    await card("Leader's view");
    failing = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await within(await section()).findByText(/The latest read of the asks failed/)).toBeInTheDocument();
    expect(await card("Leader's view")).toBeInTheDocument();
    failing = false;
    fireEvent.click(within(await section()).getByRole("button", { name: "Retry reading the agents' views" }));
    await waitFor(() => expect(within(screen.getByRole("region", { name: "Agents' views" })).queryByText(/latest read of the asks failed/)).not.toBeInTheDocument());
  });

  it("shows no section, and reads no asks, when the campaign has no snapshot", async () => {
    const fixture = serve([LEADER], { ...live, source: "unavailable", snapshot: null, reason: "no_snapshot" });
    mount();
    expect(await screen.findByText(/No snapshot is available for this campaign/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Agents' views" })).not.toBeInTheDocument();
    expect(fixture.requests.some((r) => r.path === ASKS)).toBe(false);
  });
});

describe("hosts", () => { // invariant
  it("on a frozen campaign with a stored view that was not received and no listed asks, keeps its card and claims no agent was never asked", async () => {
    serve([], frozenPage([{ request_id: 31, role: "leader", agent_label: "L1", status: "not_received", body: null }]));
    mount();
    expect(await screen.findByRole("region", { name: "Lessons" })).toHaveTextContent("0 of 1 finish views received before the freeze");
    const view = await card("Leader's frozen view");
    expect(view).toHaveTextContent("Not received");
    expect(view).not.toHaveTextContent("Frozen in the final snapshot"); // the badge marks only a reply that the freeze kept
    expect(await section()).not.toHaveTextContent("No asks are available to display.");
    expect(await section()).not.toHaveTextContent("No agent has been asked");
  });

  // #1992: the live list is the one list of the agents' views. The freeze's own copy marks the replies that it kept.
  it("badges a finish reply that the freeze kept, never a view frozen as not received, and keeps a frozen view whose ask is not listed", async () => {
    serve([{ ...LEADER, kind: "finish" }, { ...SUPERVISOR, kind: "finish" }], frozenPage([
      { request_id: LEADER.id, role: "leader", agent_label: "L1", status: "received", body: "L1 says the queue was the limit." },
      { request_id: SUPERVISOR.id, role: "supervisor", agent_label: "Supervisor", status: "not_received", body: null },
      { request_id: 40, role: "verifier", agent_label: "V2", status: "received", body: "V2 says the reviews were late." },
    ]));
    mount();
    expect(await card("Leader's view")).toHaveTextContent("Frozen in the final snapshot");
    expect(await card("Supervisor's view")).not.toHaveTextContent("Frozen in the final snapshot");
    const unlisted = await card("V2's frozen view");
    expect(unlisted).toHaveTextContent("V2 says the reviews were late.");
    expect(unlisted).toHaveTextContent("Frozen in the final snapshot");
    expect(within(unlisted).queryByRole("button")).toBeNull();
    expect(screen.getByRole("region", { name: "Lessons" })).toHaveTextContent("2 of 3 finish views received before the freeze");
    expect(screen.getByRole("region", { name: "Lessons" })).not.toHaveTextContent("V2 says the reviews were late.");
  });

  it("says in a repository view that asks cover the whole campaign and leaves the cards unchanged, and does not say it for the whole campaign", async () => {
    const view = { ...live, scope: { kind: "repository", repository: "o/a1", team_wide: ["cost"] } };
    serve([LEADER], view, "/insights/retrospectives/41?repository=o/a1");
    mount();
    expect(await section()).toHaveTextContent("Asks cover the whole campaign, not the chosen repository.");
    expect(await card("Leader's view")).toHaveTextContent("L1 says the queue was the limit.");
    cleanup();
    resetFactoryReads();

    serve();
    mount();
    expect(await section()).not.toHaveTextContent("Asks cover the whole campaign");
  });
});

describe("reads", () => { // invariant
  it("Refresh reads the asks again", async () => {
    const fixture = serve();
    mount();
    await card("Leader's view");
    const reads = () => fixture.requests.filter((r) => r.path === ASKS).length;
    const before = reads();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(reads()).toBe(before + 1));
  });

  it("reads and polls the registered Ask list route every 30 seconds", async () => {
    vi.useFakeTimers();
    const fixture = serve();
    mount();
    const reads = () => fixture.requests.filter(({ path }) => path.endsWith("/asks"));
    const expectedRead = { path: ASKS, method: askListRoute.method, query: new URLSearchParams() };

    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(reads()).toEqual([expectedRead]);
    expect(screen.getByRole("article", { name: "Leader's view" })).toHaveTextContent("L1 says the queue was the limit.");

    await act(async () => { await vi.advanceTimersByTimeAsync(16000); });
    expect(reads()).toEqual([expectedRead]);
    await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
    expect(reads()).toEqual([expectedRead, expectedRead]);
  });
});
