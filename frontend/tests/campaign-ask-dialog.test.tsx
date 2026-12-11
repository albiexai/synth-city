import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { clearOperatorToken, getOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import { clearUserSession, setUserSession } from "../src/lib/authHeaders";
import askListRoute from "./fixtures/factory/campaign-asks-route.json";
import askCreateRoute from "./fixtures/factory/campaign-ask-create-route.json";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1535 (#1475 part 2): Ask the Leader or the Supervisor from the agents' views and from a bottleneck card. The Director
// key shows the controls; a frozen page shows none. The request is checked against the shared route fixture.
const route = (fixture: { path: string }) => fixture.path.replace("/api/v1/", "").replace("{campaign_id}", "41");
const ASKS = route(askListRoute);
const campaign = { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
  team: { id: 9, name: "synth-city-v4.4" } };
const metric = (name: string, value: number) => ({ name, counting_unit: "issue", value, sample_count: 63, unknown_count: 0,
  unknown_reasons: [], source: "github_membership", coverage: "full" });
const stage = { key: "waiting:decision:the Leader", group: "waiting", stage: "decision", actor: "the Leader", credited_seconds: 3600,
  share: 0.5, items: 6, median_seconds: 600, small_sample: false, coverage: "full" };
const ranking = (over = {}) => ({ window: "whole_campaign", label: "Whole campaign", started_at: "2026-11-26T08:00:00", as_of: "2026-11-28T14:20:00",
  coverage: "full", unknown_reasons: [], items: 6, credited_seconds: 7200, state: "ranked", stages: [stage], largest_observed: null, ...over });
const snapshot = { campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: "2026-11-28T14:20:00", item_time: null, friction: null,
  metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 0), metric("closed_without_delivery", 0)],
  recorded_coverage: [], repositories: [{ repo: "o/a1", issues: 40, complete: true, reason: null }, { repo: "o/a2", issues: 23, complete: true, reason: null }],
  bottlenecks: { whole_campaign: ranking(), last_four_hours: ranking({ window: "last_four_hours" }), minimum_share: 0.1, minimum_items: 5, new_since_last_visit: null } };
const live = { schema_version: 1, source: "live", frozen_at: null, reason: null, campaign, snapshot, scope: { kind: "campaign", repository: null, team_wide: [] } };
const ask = (id: number, key: string, label: string, role: string, over: Record<string, unknown> = {}) => ({
  id, campaign_id: 41, role, agent_key: key, agent_label: label, status: "answered", director_question: null, created_at: "2026-11-28T14:05:00",
  referenced_version_id: 7, referenced_version: 3, page_link: "/x", calculation_version: "v12", current_version_id: 7, version_changed: false,
  stale: false, metrics_unchanged: true, state: "known", unknown_reason: null,
  reply: { id: id + 1000, body: `${label} replied.`, created_at: "2026-11-28T14:11:00", snapshot_version_id: 7 }, lesson: null, ...over });
const LEADER = ask(10, "member:1", "L1", "leader");
const OPEN_SUPERVISOR = ask(11, "supervisor:6", "Supervisor", "supervisor", { status: "open", reply: null });

const bound = (id: number) => jsonResponse({ preset_id: id, supervisor_observation: { status: "healthy", actor_id: 6 } });
const unbound = (id: number) => jsonResponse({ preset_id: id, supervisor_observation: { status: "none", actor_id: null } });
const SNAPSHOT_OF = /^factory\/campaigns\/(\d+)\/snapshot$/;
const ASKS_OF = /^agent-teams\/campaigns\/(\d+)\/asks$/;
const SUMMARY_OF = /^agent-teams\/presets\/(\d+)\/summary$/;
const PRESET_OF = /^agent-teams\/presets\/(\d+)$/;
const member = (id: number, name: string, role: string, team = 9) => ({ id, display_name: name, role, team_preset_id: team, team_slot_id: id });
const ROSTER = [member(1, "L1", "leader"), member(3, "V1", "verifier"), member(4, "V2", "Verifier"), member(5, "B1", "builder"), member(6, "V9", "verifier", 12)];
const rosterOf = (members: unknown[] = ROSTER) => jsonResponse({ members });
// The slots of the preset (the endpoint decides from the slot, not from the member): by default one enabled slot per member of team 9.
const slotOf = (id: number, role: string, enabled?: boolean) => ({ id, role, ...(enabled === undefined ? {} : { enabled }) });
const presetOf = (slots: unknown[] = ROSTER.filter((m) => m.team_preset_id === 9).map((m) => slotOf(m.team_slot_id, m.role))) => jsonResponse({ id: 9, slots });
const scopesOf = (roles: string[] = []) => jsonResponse({ scopes: [{ id: 1, verifier_roles: roles }] });
const WARNING = "This request takes the verifier from review. Review is often the busiest lane.";
type Posted = { method: string; path: string; body: Record<string, unknown> };
// ``post`` answers the write; ``asks`` is the list that the page reads (a function, so a send can change it).
function serve(opts: { asks?: () => unknown; post?: (body: Record<string, unknown>) => Response | Promise<Response>; page?: unknown | (() => unknown);
  pages?: Record<number, unknown>; summary?: (id: number) => Response | Promise<Response>; url?: string;
  roster?: () => Response | Promise<Response>; scopes?: () => Response | Promise<Response>; preset?: () => Response | Promise<Response> } = {}) {
  const posted: Posted[] = [];
  window.history.replaceState({}, "", opts.url ?? "/insights/retrospectives/41");
  const fixture = fixtureFetch((path, _query, options) => {
    const snapshotOf = SNAPSHOT_OF.exec(path);
    if (snapshotOf) {
      const id = Number(snapshotOf[1]);
      const page = opts.pages?.[id] ?? (id === 41 ? (typeof opts.page === "function" ? (opts.page as () => unknown)() : opts.page ?? live) : null);
      if (page instanceof Response) return page;
      return page ? jsonResponse(page) : jsonResponse({ detail: "campaign_not_found" }, 404);
    }
    if (ASKS_OF.test(path) && options?.method === "POST") {
      const body = JSON.parse(String(options.body));
      posted.push({ method: "POST", path, body });
      return (opts.post ?? (() => jsonResponse(ask(20, "member:1", "L1", "leader", { status: "open", reply: null }), 201)))(body);
    }
    if (ASKS_OF.test(path)) return jsonResponse((opts.asks ?? (() => []))());
    if (path === "agent-teams/campaigns/41/pace-summary") {
      return jsonResponse({ status: "not_requested", author_role: null, pace_summary: null });
    }
    if (path === "agent-mail/team") return (opts.roster ?? rosterOf)();
    if (/^agent-teams\/presets\/\d+\/github-scopes$/.test(path)) return (opts.scopes ?? scopesOf)();
    if (PRESET_OF.test(path)) return (opts.preset ?? presetOf)();
    const summaryOf = SUMMARY_OF.exec(path);
    if (summaryOf) return (opts.summary ?? bound)(Number(summaryOf[1]));
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
  });
  return { ...fixture, posted };
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const section = () => screen.findByRole("region", { name: "Agents' views" });
const dialog = () => screen.findByRole("dialog");
const type = (dlg: HTMLElement, text: string) => fireEvent.change(within(dlg).getByLabelText("Your question (optional)"), { target: { value: text } });

beforeEach(() => {
  resetFactoryReads();
  localStorage.setItem("theme", "dark");
  vi.stubGlobal("APP_VERSION", "0.0.0-test");
  setOperatorToken("director-key");
});
afterEach(() => {
  cleanup();
  clearUserSession();
  clearOperatorToken();
  resetFactoryReads();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

describe("where Ask shows", () => { // invariant
  it("shows no Ask control without a Director key, and shows it when the key is entered elsewhere", async () => {
    clearOperatorToken();
    serve();
    mount();
    expect(await section()).not.toHaveTextContent("Not asked yet");
    expect(screen.queryByRole("button", { name: /^Ask/ })).not.toBeInTheDocument();
    act(() => setOperatorToken("director-key"));
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
  });

  it("offers the frozen pace request with a session alone", async () => {
    clearOperatorToken();
    setUserSession("session-fixture");
    const frozen = { ...live, source: "frozen", campaign: { ...campaign, status: "finished" } };
    serve({ page: frozen });
    mount();
    const pace = within(await screen.findByRole("region", { name: "Pace at a glance" }));
    expect(await pace.findByRole("button", { name: "Ask", exact: true })).toBeVisible();
  });

  it("keeps the frozen Agents' views read-only even with a Director key", async () => {
    const frozen = { ...live, source: "frozen", frozen_at: "2026-11-27T10:00:00", campaign: { ...campaign, status: "finished", finished_at: "2026-11-27T09:00:00" } };
    serve({ page: frozen, asks: () => [LEADER] });
    mount();
    const views = within(await section());
    expect(await views.findByRole("article", { name: "Leader's view" })).toHaveTextContent("L1 replied.");
    expect(views.queryByRole("button", { name: /^Ask/ })).not.toBeInTheDocument();
    const pace = within(await screen.findByRole("region", { name: "Pace at a glance" }));
    expect(await pace.findByRole("button", { name: "Ask", exact: true })).toBeVisible();
  });

  it("shows a Leader row and a Supervisor row with Ask, for roles not asked yet", async () => {
    serve();
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask the Supervisor" })).toBeInTheDocument();
    expect(await section()).toHaveTextContent("Not asked yet");
  });

  it("offers Ask again for an answered ask, and a disabled Waiting for the reply for an open one", async () => {
    serve({ asks: () => [LEADER, OPEN_SUPERVISOR] });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader again" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Waiting for the reply" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Ask the Supervisor" })).not.toBeInTheDocument();
  });

  it("takes the controls away when the key is cleared elsewhere", async () => {
    serve();
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    act(() => clearOperatorToken());
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Ask/ })).not.toBeInTheDocument());
  });

  it("allows a lesson on an answered verifier card when the roster no longer lists the verifier", async () => {
    serve({ roster: () => rosterOf([]), asks: () => [ask(12, "member:3", "V1", "verifier", { status: "answered" })] });
    mount();
    const card = await screen.findByRole("article", { name: "V1's view" });
    expect(within(card).queryByRole("button", { name: /^Ask|Waiting/ })).not.toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Record a lesson…" })).toBeInTheDocument(); // #1537: any answered ask
    expect(screen.getByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
  });

  it("shows no Ask control in the agents' views while the asks cannot be read: whether an ask is open is unknown", async () => {
    serve({ asks: () => ({ rows: [] }) });
    mount();
    const region = await section();
    expect(await within(region).findByText(/Unknown · the asks could not be read/)).toBeInTheDocument();
    expect(within(region).queryByRole("button", { name: /^Ask/ })).not.toBeInTheDocument();
  });
});

describe("sending", () => { // invariant
  it("sends an Ask with a session alone without the key-entry recheck", async () => {
    clearOperatorToken();
    setUserSession("session-fixture");
    const fixture = serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const dlg = await dialog();
    const readsBefore = fixture.requests.filter((request) => request.path === "factory/campaigns/41/snapshot").length;
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fixture.posted).toHaveLength(1));
    const post = fixture.requests.findIndex((request) => request.method === "POST" && request.path === ASKS);
    expect(post).toBeGreaterThanOrEqual(0);
    expect(fixture.requests.slice(0, post).filter((request) => request.path === "factory/campaigns/41/snapshot")).toHaveLength(readsBefore);
    expect(screen.queryByRole("dialog", { name: "Director key" })).not.toBeInTheDocument();
  });

  it("sends the request that the shared route fixture names, then reads the asks again and shows the new card", async () => {
    let list: unknown[] = [];
    const reads = () => fixture.requests.filter((r) => r.path === ASKS && r.method === "GET").length;
    const fixture = serve({ asks: () => list, post: () => { list = [ask(20, "member:1", "L1", "leader", { status: "open", reply: null, director_question: "Why?" })]; return jsonResponse(list[0], 201); } });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const readsBefore = reads();
    const dlg = await dialog();
    expect(dlg).toHaveTextContent("Synth City saves the current snapshot as a version");
    expect(dlg).toHaveTextContent("The campaign keeps running.");
    expect(dlg).not.toHaveTextContent(/freez|frozen/i);
    type(dlg, "Why?");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted).toEqual([{ method: askCreateRoute.method, path: route(askCreateRoute), body: askCreateRoute.body }]);
    await waitFor(() => expect(reads()).toBeGreaterThan(readsBefore));
    const card = await screen.findByRole("article", { name: "Leader's view" });
    expect(card).toHaveTextContent("Open · waiting for a reply");
    expect(card).toHaveTextContent("pinned to snapshot version 3");
    expect(screen.getByRole("button", { name: "Waiting for the reply" })).toBeDisabled();
  });

  it("sends only the role when the question is empty, to the Supervisor", async () => {
    const fixture = serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Supervisor" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fixture.posted).toEqual([{ method: "POST", path: ASKS, body: { role: "supervisor" } }]));
  });

  it("Cancel sends nothing", async () => {
    const fixture = serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted).toEqual([]);
  });

  it("takes at most 2,000 characters: Send is off above the limit and the counter says so", async () => {
    serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const dlg = await dialog();
    type(dlg, "x".repeat(2000));
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeEnabled();
    expect(dlg).toHaveTextContent("2000 / 2000");
    type(dlg, "x".repeat(2001));
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled();
    expect(dlg).toHaveTextContent("2001 / 2000");
  });

  it("keeps Cancel off while a send runs, so the refusal shows, and sends one request", async () => {
    let release: (response: Response) => void = () => undefined;
    const fixture = serve({ post: () => new Promise<Response>((resolve) => { release = resolve; }) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const dlg = await dialog();
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(within(dlg).getByRole("button", { name: "Cancel" })).toBeDisabled());
    fireEvent.click(within(dlg).getByRole("button", { name: "Cancel" }));
    fireEvent.keyDown(dlg, { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await act(async () => { release(jsonResponse({ detail: { code: "campaign_ask_open", message: "This agent has an open request in this campaign." } }, 409)); await Promise.resolve(); });
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The ask was refused: This agent has an open request in this campaign.");
    expect(within(dlg).getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(fixture.posted).toHaveLength(1);
  });

  it("sends once when Send is pressed twice while the first request runs", async () => {
    let release: (response: Response) => void = () => undefined;
    const fixture = serve({ post: () => new Promise<Response>((resolve) => { release = resolve; }) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const send = within(await dialog()).getByRole("button", { name: "Send" });
    // Both clicks land before React renders the disabled button: only the guard in the handler stops the second send.
    act(() => { fireEvent.click(send); fireEvent.click(send); });
    await waitFor(() => expect(fixture.posted).toHaveLength(1));
    await act(async () => { release(jsonResponse(ask(20, "member:1", "L1", "leader", { status: "open", reply: null }), 201)); await Promise.resolve(); });
    expect(fixture.posted).toHaveLength(1);
  });
});

describe("an ask waiting for the Director key", () => { // invariant
  const question = "What should we try next?";

  async function waitForKey(button: string) {
    fireEvent.click(await screen.findByRole("button", { name: button, exact: true }));
    const draft = await dialog();
    type(draft, question);
    act(() => clearOperatorToken());
    fireEvent.click(within(draft).getByRole("button", { name: "Send" }));
    const key = within(await screen.findByRole("dialog", { name: "Director key" }));
    return { draft, key };
  }

  async function enterKey(key: ReturnType<typeof within>) {
    fireEvent.change(key.getByLabelText(/^Director key/), { target: { value: "director-key" } });
    await act(async () => fireEvent.click(key.getByRole("button", { name: "Use key" })));
  }

  function expectCancelled(draft: HTMLElement, posted: Posted[], reason: string) {
    expect(posted).toEqual([]);
    expect(draft).toBeInTheDocument();
    expect(draft).toHaveTextContent(reason);
    expect(within(draft).getByLabelText("Your question (optional)")).toHaveValue(question);
  }

  it("cancels a pending verifier send when a read freezes the campaign while the key prompt is open", async () => {
    let current: unknown = live;
    const fixture = serve({ page: () => current });
    mount();
    const { draft, key } = await waitForKey("Ask V1");
    current = { ...live, source: "frozen", campaign: { ...campaign, status: "finished" } };
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(draft).toHaveTextContent("This campaign is frozen."));
    await enterKey(key);
    expectCancelled(draft, fixture.posted, "This campaign is frozen.");
  });

  it("reconfirms the selected verifier after the key prompt instead of sending to a removed slot", async () => {
    let enabled = true;
    const fixture = serve({ preset: () => enabled ? presetOf() : presetOf([slotOf(3, "verifier", false), slotOf(4, "verifier")]) });
    mount();
    const { draft, key } = await waitForKey("Ask V1");
    enabled = false;
    await enterKey(key);
    expectCancelled(draft, fixture.posted, "This verifier is not confirmed now.");
  });

  it("keeps the draft and sends nothing if the fresh campaign read fails after the key prompt", async () => {
    let readable = true;
    const fixture = serve({ page: () => readable ? live : jsonResponse({ detail: "snapshot unavailable" }, 503) });
    mount();
    const { draft, key } = await waitForKey("Ask V1");
    readable = false;
    await enterKey(key);
    expectCancelled(draft, fixture.posted, "The campaign could not be confirmed.");
  });

  it("reconfirms the Supervisor after the key prompt instead of sending after the binding is removed", async () => {
    let binding = bound;
    const fixture = serve({ summary: (id) => binding(id) });
    mount();
    const { draft, key } = await waitForKey("Ask the Supervisor");
    binding = unbound;
    await enterKey(key);
    expectCancelled(draft, fixture.posted, "The Supervisor binding is not confirmed now.");
  });

  it("sends once with the draft question when the verifier stays eligible", async () => {
    const fixture = serve();
    mount();
    const { key } = await waitForKey("Ask V1");
    await enterKey(key);
    expect(fixture.posted).toEqual([{ method: "POST", path: ASKS, body: { role: "verifier", member_id: 3, director_question: question } }]);
  });
});

// Review 562, finding 2: design section 6 limits the Supervisor button to a team with a binding. The binding comes from the
// current team's summary. Anything else (no team, no summary, a failed read, another team's summary) is unknown.
describe("the Supervisor needs a bound team", () => { // invariant
  const supervisorAsks = () => screen.queryAllByRole("button", { name: /Ask the Supervisor/ });
  const SUPERVISOR = ask(11, "supervisor:6", "Supervisor", "supervisor");

  it("offers it in the agents' views and on the bottleneck card when the team is bound, reading the route that the fixture names", async () => {
    const fixture = serve();
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Supervisor" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask the Supervisor about this" })).toBeInTheDocument();
    const expected = askCreateRoute.supervisor_read.path.replace("/api/v1/", "").replace("{preset_id}", "9");
    expect(fixture.requests.filter((r) => r.path.endsWith("/summary")).map((r) => [r.method, r.path]))
      .toContainEqual([askCreateRoute.supervisor_read.method, expected]);
  });

  it("offers no Supervisor Ask on either host when the team has no binding, and shows no empty row for it", async () => {
    serve({ summary: unbound });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Ask the Leader about this" })).toBeInTheDocument();
    expect(supervisorAsks()).toHaveLength(0);
    expect(screen.queryByRole("article", { name: "Supervisor's view" })).not.toBeInTheDocument();
  });

  it("keeps a historical Supervisor reply readable, without an Ask, when the team has no binding", async () => {
    serve({ summary: unbound, asks: () => [SUPERVISOR] });
    mount();
    const card = await screen.findByRole("article", { name: "Supervisor's view" });
    expect(card).toHaveTextContent("Supervisor replied.");
    expect(within(card).queryByRole("button", { name: /^Ask|Waiting/ })).not.toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Record a lesson…" })).toBeInTheDocument(); // #1537: any answered ask
    expect(supervisorAsks()).toHaveLength(0);
  });

  it.each([
    ["a failed read", () => jsonResponse({ detail: "boom" }, 500)],
    ["a summary without an observation", (id: number) => jsonResponse({ preset_id: id })],
    ["a null observation", (id: number) => jsonResponse({ preset_id: id, supervisor_observation: null })],
    ["the summary of another team", () => jsonResponse({ preset_id: 99, supervisor_observation: { status: "healthy", actor_id: 6 } })],
    ["an answer that is not a summary", () => jsonResponse({ rows: [] })],
  ])("is unknown for %s: no Supervisor Ask, but the Leader Ask stays", async (_name, summary) => {
    serve({ summary });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    await waitFor(() => expect(supervisorAsks()).toHaveLength(0));
    expect(screen.queryByRole("button", { name: "Ask the Supervisor about this" })).not.toBeInTheDocument();
  });

  it("reads no summary, and offers no Supervisor Ask, for a campaign without a team", async () => {
    const fixture = serve({ page: { ...live, campaign: { ...campaign, team: null } } });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(supervisorAsks()).toHaveLength(0);
    expect(fixture.requests.some((r) => r.path.endsWith("/summary"))).toBe(false);
  });

  it("reads no summary while no Director key is stored", async () => {
    clearOperatorToken();
    const fixture = serve();
    mount();
    expect(await section()).toBeInTheDocument();
    expect(fixture.requests.some((r) => r.path.endsWith("/summary"))).toBe(false);
  });

  it("does not carry the binding of one team to the next campaign, not even while the next team's summary is pending", async () => {
    let release: (response: Response) => void = () => undefined;
    const other = { ...live, campaign: { ...campaign, id: 42, selector: "label:other", team: { id: 12, name: "other-team" } }, snapshot: { ...snapshot, campaign_id: 42 } };
    serve({ pages: { 42: other }, summary: (id) => (id === 9 ? bound(id) : new Promise<Response>((resolve) => { release = resolve; })) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Supervisor" })).toBeInTheDocument();
    act(() => { window.history.pushState({}, "", "/insights/retrospectives/42"); window.dispatchEvent(new PopStateEvent("popstate")); });
    expect(await screen.findByRole("heading", { name: /label:other/ })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(supervisorAsks()).toHaveLength(0);
    await act(async () => { release(unbound(12)); await Promise.resolve(); });
    expect(supervisorAsks()).toHaveLength(0);
  });
});

// Review 562, finding 1: the draft belongs to the campaign where it opened.
describe("a draft belongs to the campaign where it opened", () => { // invariant
  it("goes away, and posts nothing, when the person goes to another campaign and back", async () => {
    const other = { ...live, campaign: { ...campaign, id: 42, selector: "label:other" }, snapshot: { ...snapshot, campaign_id: 42 } };
    const fixture = serve({ pages: { 42: other } });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    type(await dialog(), "A draft for campaign 41");
    act(() => { window.history.pushState({}, "", "/insights/retrospectives/42"); window.dispatchEvent(new PopStateEvent("popstate")); });
    expect(await screen.findByRole("heading", { name: /label:other/ })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    act(() => { window.history.pushState({}, "", "/insights/retrospectives/41"); window.dispatchEvent(new PopStateEvent("popstate")); });
    expect(await screen.findByRole("heading", { name: /label:release:v4.4/ })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(fixture.posted).toEqual([]);
  });

  it("turns Send off, with a reason, when a fresh read makes the campaign read-only, and posts nothing", async () => {
    let current: unknown = live;
    const fixture = serve({ page: () => current });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const dlg = await dialog();
    type(dlg, "A draft");
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeEnabled();
    current = { ...live, source: "frozen", frozen_at: "2026-11-27T10:00:00", campaign: { ...campaign, status: "finished", finished_at: "2026-11-27T09:00:00" } };
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    await waitFor(() => expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled());
    expect(dlg).toHaveTextContent("This campaign is frozen. Ask is not available.");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    expect(fixture.posted).toEqual([]);
  });

  it("sends to the campaign where the dialog opened", async () => {
    const fixture = serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fixture.posted.map((p) => p.path)).toEqual([ASKS]));
  });
});

// Revision review 140: a late send, a failed refresh of the binding, and an open Supervisor dialog after an unbinding.
describe("what a late answer and a changing binding do", () => { // invariant
  const supervisorAsks = () => screen.queryAllByRole("button", { name: /Ask the Supervisor/ });
  const refresh = async () => { await act(async () => { document.dispatchEvent(new Event("visibilitychange")); await Promise.resolve(); }); };
  const goTo = (path: string) => act(() => { window.history.pushState({}, "", path); window.dispatchEvent(new PopStateEvent("popstate")); });

  it("keeps the next campaign's open dialog and its text when an earlier campaign's send succeeds late", async () => {
    let release: (response: Response) => void = () => undefined;
    const other = { ...live, campaign: { ...campaign, id: 42, selector: "label:other" }, snapshot: { ...snapshot, campaign_id: 42 } };
    const fixture = serve({ pages: { 42: other }, post: () => new Promise<Response>((resolve) => { release = resolve; }) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fixture.posted).toHaveLength(1));
    goTo("/insights/retrospectives/42");
    expect(await screen.findByRole("heading", { name: /label:other/ })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    type(await dialog(), "The question for the second campaign");
    await act(async () => { release(jsonResponse(ask(20, "member:1", "L1", "leader", { status: "open", reply: null }), 201)); await Promise.resolve(); });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(within(screen.getByRole("dialog")).getByLabelText("Your question (optional)")).toHaveValue("The question for the second campaign");
    expect(fixture.posted).toHaveLength(1);
  });

  it("takes every Supervisor Ask away when a refresh of the binding fails, keeps the Leader Ask and brings them back on recovery", async () => {
    let answer: (id: number) => Response = bound;
    serve({ summary: (id) => answer(id) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Supervisor" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask the Supervisor about this" })).toBeInTheDocument();
    answer = () => jsonResponse({ detail: "unavailable" }, 503);
    await refresh();
    await waitFor(() => expect(supervisorAsks()).toHaveLength(0));
    expect(screen.getByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask the Leader about this" })).toBeInTheDocument();
    answer = bound;
    await refresh();
    await waitFor(() => expect(supervisorAsks()).toHaveLength(2));
  });

  it("turns Send off in an open Supervisor dialog when a refresh confirms that the team is unbound, and posts nothing", async () => {
    let answer: (id: number) => Response = bound;
    const fixture = serve({ summary: (id) => answer(id) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Supervisor" }));
    const dlg = await dialog();
    type(dlg, "A draft");
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeEnabled();
    answer = unbound;
    await refresh();
    await waitFor(() => expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled());
    expect(dlg).toHaveTextContent("The Supervisor binding is not confirmed now. Ask is not available.");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    expect(fixture.posted).toEqual([]);
  });

  it("does the same when a refresh of the binding fails, and leaves an open Leader dialog alone", async () => {
    let answer: (id: number) => Response = bound;
    const fixture = serve({ summary: (id) => answer(id) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Supervisor" }));
    const dlg = await dialog();
    answer = () => jsonResponse({ detail: "unavailable" }, 503);
    await refresh();
    await waitFor(() => expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled());
    expect(fixture.posted).toEqual([]);
    fireEvent.click(within(dlg).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const leader = await dialog();
    expect(within(leader).getByRole("button", { name: "Send" })).toBeEnabled();
    expect(leader).not.toHaveTextContent("binding is not confirmed");
  });
});

// #1536: the verifier roster, the verifier Ask in the agents' views and the warning flow.
describe("the verifier Ask", () => { // invariant
  const verifierAsks = () => within(screen.getByRole("region", { name: "Agents' views" }))
    .queryAllByRole("button", { name: /^Ask V\d|^Ask R\d/ });
  const V1 = ask(12, "member:3", "V1", "verifier");

  it("lists the team's verifiers by the default role and by a role that a scope configures, and no other member", async () => {
    const fixture = serve({ scopes: () => scopesOf(["Reviewer"]), roster: () => rosterOf([...ROSTER, member(7, "R1", "reviewer")]),
      preset: () => presetOf([...ROSTER.filter((m) => m.team_preset_id === 9).map((m) => slotOf(m.team_slot_id, m.role)), slotOf(7, "reviewer")]) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V1" })).toBeInTheDocument();
    for (const name of ["Ask V2", "Ask R1"]) expect(screen.getByRole("button", { name: name })).toBeInTheDocument();
    for (const name of ["Ask B1", "Ask V9", "Ask L1"]) expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    expect(await section()).toHaveTextContent("Not asked yet");
    const read = (path: string) => fixture.requests.filter((r) => r.path === path).map((r) => [r.method, r.query.get("sync")]);
    expect(read("agent-mail/team")).toContainEqual([askCreateRoute.verifier_roster_read.method, "false"]);
    // The helper files the scope reads of a team apart from the page reads.
    expect([...fixture.requests, ...fixture.optionRequests].map((r) => `${r.method} ${r.path}`))
      .toContain(`${askCreateRoute.verifier_roles_read.method} ${askCreateRoute.verifier_roles_read.path.replace("/api/v1/", "").replace("{preset_id}", "9")}`);
    expect([...fixture.requests, ...fixture.optionRequests].map((r) => `${r.method} ${r.path}`))
      .toContain(`${askCreateRoute.verifier_slots_read.method} ${askCreateRoute.verifier_slots_read.path.replace("/api/v1/", "").replace("{preset_id}", "9")}`);
  });

  // V1 of #1553: the endpoint decides from the member's team slot (enabled, and its role), not from the member's own role.
  it("decides from the slot of the member, as the endpoint does: a role edited on the member alone changes nothing", async () => {
    const edited = [member(1, "L1", "leader"), member(3, "V1", "builder"), member(4, "V2", "verifier"), member(7, "R1", "reviewer")];
    serve({ roster: () => rosterOf(edited), scopes: () => scopesOf(["Reviewer"]),
      preset: () => presetOf([slotOf(1, "leader"), slotOf(3, "verifier"), slotOf(4, " Builder "), slotOf(7, "REVIEWER")]) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask R1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Ask V2" })).not.toBeInTheDocument();
  });

  it("lists no verifier whose slot is disabled, one without a slot, or one whose slot is not in the preset, and counts a slot without the flag as enabled", async () => {
    const roster = [member(3, "V1", "verifier"), member(4, "V2", "verifier"), member(5, "V3", "verifier"), member(6, "V4", "verifier"), { ...member(7, "V5", "verifier"), team_slot_id: null }];
    serve({ roster: () => rosterOf(roster), preset: () => presetOf([slotOf(3, "verifier", false), slotOf(4, "verifier", true), slotOf(5, "verifier")]) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V2" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask V3" })).toBeInTheDocument();
    for (const name of ["Ask V1", "Ask V4", "Ask V5"]) expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  });

  it("keeps the card of an asked verifier readable, without an Ask, when its slot is disabled", async () => {
    serve({ asks: () => [V1], preset: () => presetOf([slotOf(3, "verifier", false), slotOf(4, "verifier")]) });
    mount();
    const card = await screen.findByRole("article", { name: "V1's view" });
    expect(card).toHaveTextContent("V1 replied.");
    expect(await screen.findByRole("button", { name: "Ask V2" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: /^Ask|Waiting/ })).not.toBeInTheDocument();
  });

  // V1 of #1553: the header Refresh reads every input of the roster again, not only the Mail members.
  it("reads the scopes and the slots again on Refresh: a removed role takes the Ask away, and it comes back", async () => {
    let roles: string[] = ["Reviewer"];
    let slots = [slotOf(3, "verifier"), slotOf(7, "reviewer")];
    const fixture = serve({ roster: () => rosterOf([member(3, "V1", "verifier"), member(7, "R1", "reviewer")]), scopes: () => scopesOf(roles), preset: () => presetOf(slots) });
    mount();
    expect(await screen.findByRole("button", { name: "Ask R1" })).toBeInTheDocument();
    const reads = (suffix: RegExp) => [...fixture.requests, ...fixture.optionRequests].filter((r) => suffix.test(r.path)).length;
    const [scopeReads, presetReads] = [reads(/github-scopes$/), reads(/^agent-teams\/presets\/9$/)];
    roles = [];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Ask R1" })).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Ask V1" })).toBeInTheDocument();
    expect(reads(/github-scopes$/)).toBeGreaterThan(scopeReads);
    expect(reads(/^agent-teams\/presets\/9$/)).toBeGreaterThan(presetReads);
    roles = ["Reviewer"];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Ask R1" })).toBeInTheDocument());
    slots = [slotOf(3, "verifier", false), slotOf(7, "reviewer")];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Ask V1" })).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Ask R1" })).toBeInTheDocument();
  });

  it("takes the verifier Ask away when a later read of the slots fails, and brings it back when it succeeds", async () => {
    let answer: () => Response = presetOf;
    serve({ preset: () => answer() });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V1" })).toBeInTheDocument();
    answer = () => jsonResponse({ detail: "unavailable" }, 503);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(verifierAsks()).toHaveLength(0));
    answer = presetOf;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(verifierAsks()).toHaveLength(2));
  });

  it("shows an Ask again for an answered verifier and a disabled Waiting for the reply for an open one", async () => {
    serve({ asks: () => [V1, ask(13, "member:4", "V2", "verifier", { status: "open", reply: null })] });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V1 again" })).toBeEnabled();
    expect(within(screen.getByRole("article", { name: "V2's view" })).getByRole("button", { name: "Waiting for the reply" })).toBeDisabled();
  });

  it.each([
    ["a failed roster read", { roster: () => jsonResponse({ detail: "boom" }, 500) }],
    ["a roster that is not a list of members", { roster: () => jsonResponse({ rows: [] }) }],
    ["a failed read of the scopes", { scopes: () => jsonResponse({ detail: "boom" }, 500) }],
    ["scopes that are not a list", { scopes: () => jsonResponse({ rows: [] }) }],
    ["a failed read of the slots", { preset: () => jsonResponse({ detail: "boom" }, 500) }],
    ["slots that are not a list", { preset: () => jsonResponse({ id: 9, slots: null }) }],
    ["a roster of another team only", { roster: () => rosterOf([member(9, "V9", "verifier", 12)]) }],
  ])("is unknown for %s: no verifier Ask, the Leader Ask stays and a historical card stays readable", async (_name, over) => {
    serve({ ...over, asks: () => [V1] });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    const card = await screen.findByRole("article", { name: "V1's view" });
    expect(card).toHaveTextContent("V1 replied.");
    await waitFor(() => expect(verifierAsks()).toHaveLength(0));
    expect(within(card).queryByRole("button", { name: /^Ask|Waiting/ })).not.toBeInTheDocument();
  });

  it("takes the verifier Ask away when a later read of the roster fails, and brings it back when it succeeds", async () => {
    let answer: () => Response = rosterOf;
    serve({ roster: () => answer() });
    mount();
    expect(await screen.findByRole("button", { name: "Ask V1" })).toBeInTheDocument();
    answer = () => jsonResponse({ detail: "unavailable" }, 503);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(verifierAsks()).toHaveLength(0));
    answer = rosterOf;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(verifierAsks()).toHaveLength(2));
  });

  it("reads neither the roster nor the scopes without a Director key or for a campaign without a team", async () => {
    clearOperatorToken();
    const keyless = serve();
    mount();
    expect(await section()).toBeInTheDocument();
    expect([...keyless.requests, ...keyless.optionRequests].some((r) => r.path === "agent-mail/team" || r.path.endsWith("/github-scopes"))).toBe(false);
    cleanup();
    resetFactoryReads();
    setOperatorToken("director-key");
    const teamless = serve({ page: { ...live, campaign: { ...campaign, team: null } } });
    mount();
    expect(await screen.findByRole("button", { name: "Ask the Leader" })).toBeInTheDocument();
    expect(verifierAsks()).toHaveLength(0);
    expect([...teamless.requests, ...teamless.optionRequests].some((r) => r.path === "agent-mail/team" || r.path.endsWith("/github-scopes"))).toBe(false);
  });

  it("sends the verifier body that the shared fixture names, with no warning when the server raises none", async () => {
    const fixture = serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask V1" }));
    const dlg = await dialog();
    expect(dlg).toHaveTextContent("Ask V1");
    type(dlg, "Why?");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted).toEqual([{ method: "POST", path: ASKS, body: askCreateRoute.verifier_body }]);
  });

  it("shows the server's warning only after the server raises it, sends again only after the box is checked, and with the flag", async () => {
    const fixture = serve({ post: (body) => (body.acknowledge_verifier_warning === true
      ? jsonResponse(ask(20, "member:3", "V1", "verifier", { status: "open", reply: null }), 201)
      : jsonResponse({ detail: { code: "campaign_ask_verifier_warning", message: WARNING } }, 409)) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask V1" }));
    const dlg = await dialog();
    expect(dlg).not.toHaveTextContent("takes the verifier from review");
    expect(within(dlg).queryByRole("checkbox")).not.toBeInTheDocument();
    type(dlg, "Why?");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    expect(await within(dlg).findByText(WARNING)).toBeInTheDocument();
    expect(within(dlg).queryByRole("alert")).not.toBeInTheDocument();
    expect(within(dlg).getByLabelText("Your question (optional)")).toHaveValue("Why?");
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.click(within(dlg).getByRole("checkbox", { name: /takes the verifier from review/ }));
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted.map((p) => p.body)).toEqual([askCreateRoute.verifier_body, { ...askCreateRoute.verifier_body, acknowledge_verifier_warning: true }]);
  });

  it("shows another refusal of a verifier ask as a refusal, with no warning box", async () => {
    serve({ post: () => jsonResponse({ detail: { code: "campaign_ask_open", message: "This agent has an open request in this campaign." } }, 409) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask V1" }));
    const dlg = await dialog();
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The ask was refused: This agent has an open request in this campaign.");
    expect(within(dlg).queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("turns Send off in an open verifier dialog when the roster is no longer known, and posts nothing", async () => {
    let scopes: () => Response = scopesOf;
    const fixture = serve({ scopes: () => scopes() });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask V1" }));
    const dlg = await dialog();
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeEnabled();
    scopes = () => jsonResponse({ detail: "unavailable" }, 503);
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); await Promise.resolve(); });
    await waitFor(() => expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled());
    expect(dlg).toHaveTextContent("This verifier is not confirmed now. Ask is not available.");
    expect(fixture.posted).toEqual([]);
  });
});

describe("the dialog says what the ask covers", () => { // invariant
  it("names the whole campaign, not the chosen repository, in a repository view for the Leader and for a verifier, and says nothing of it otherwise", async () => {
    const view = { ...live, scope: { kind: "repository", repository: "o/a1", team_wide: ["cost"] } };
    serve({ page: view, url: "/insights/retrospectives/41?repository=o/a1" });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    expect(await dialog()).toHaveTextContent("You are viewing o/a1. This ask covers the whole campaign, not o/a1.");
    cleanup();
    resetFactoryReads();
    serve({ page: view, url: "/insights/retrospectives/41?repository=o/a1" });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask V1" }));
    expect(await dialog()).toHaveTextContent("You are viewing o/a1. This ask covers the whole campaign, not o/a1.");
    cleanup();
    resetFactoryReads();
    serve();
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    expect(await dialog()).not.toHaveTextContent("This ask covers the whole campaign");
  });
});

describe("a bottleneck card", () => { // invariant
  const firstCard = async () => within(within(await screen.findByRole("region", { name: "Top bottlenecks" })).getAllByRole("article")[0]);
  const evidence = askCreateRoute.bottleneck_question;
  const pin = "/insights/retrospectives/41?version=7";
  const evidenceBlock = (container: HTMLElement) => within(container).getByRole("region", { name: "Bottleneck evidence as selected" });
  const bodyFor = (text: string, question = "") => [
    askCreateRoute.bottleneck_marker,
    ...text.split("\n").map((line) => `> ${line}`),
    ...(question ? ["", question] : []),
  ].join("\n");

  it.each([
    { role: "leader", name: "the Leader", view: "Leader", key: "member:1" },
    { role: "supervisor", name: "the Supervisor", view: "Supervisor", key: "supervisor:6" },
    { role: "verifier", name: "V2", view: "V2", key: "member:4", memberId: 4 },
  ])("sends the selected evidence to the $role and shows its pin and reply as judgement", async ({ role, name, view, key, memberId }) => {
    let list: unknown[] = [];
    const question = role === "leader" ? "" : "What would help?";
    const stored = bodyFor(evidence, question);
    const answered = ask(20, key, view, role, { director_question: stored, page_link: pin });
    const fixture = serve({
      asks: () => list,
      post: (body) => {
        if (role === "verifier" && body.acknowledge_verifier_warning !== true) {
          return jsonResponse({ detail: { code: "campaign_ask_verifier_warning", message: WARNING } }, 409);
        }
        const open = { ...answered, status: "open", reply: null };
        list = [open];
        return jsonResponse(open, 201);
      },
    });
    mount();
    fireEvent.click(await (await firstCard()).findByRole("button", { name: `Ask ${name} about this` }));
    const dlg = await dialog();
    const draft = within(dlg);
    expect(evidenceBlock(dlg).textContent).toContain(evidence);
    expect(draft.getByLabelText("Your question (optional)")).toHaveValue("");
    type(dlg, "First draft of the question");
    type(dlg, question);
    expect(evidenceBlock(dlg).textContent).toContain(evidence);
    fireEvent.click(draft.getByRole("button", { name: "Send" }));
    const sent = { method: askCreateRoute.method, path: ASKS, body: { role, director_question: stored, ...(memberId && { member_id: memberId }) } };
    if (role === "verifier") {
      expect(await draft.findByText(WARNING)).toBeInTheDocument();
      expect(draft.getByRole("button", { name: "Send" })).toBeDisabled();
      expect(draft.getByLabelText("Your question (optional)")).toHaveValue(question);
      expect(evidenceBlock(dlg).textContent).toContain(evidence);
      fireEvent.click(draft.getByRole("checkbox", { name: /takes the verifier from review/ }));
      fireEvent.click(draft.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(fixture.posted).toEqual([sent, { ...sent, body: { ...sent.body, acknowledge_verifier_warning: true } }]));
    } else {
      await waitFor(() => expect(fixture.posted).toEqual([sent]));
    }
    await waitFor(() => expect(dlg).not.toBeInTheDocument());
    const answerCard = await screen.findByRole("article", { name: `${view}'s view` });
    const card = within(answerCard);
    expect(await card.findByRole("link", { name: "snapshot version 3" })).toHaveAttribute("href", pin);
    expect(card.getByText("Open · waiting for a reply")).toBeInTheDocument();
    list = [answered];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await card.findByText("Judgement")).toBeInTheDocument();
    expect(card.getByText(`${view} replied.`)).toBeInTheDocument();
    expect(evidenceBlock(answerCard).textContent).toContain(evidence);
    if (question) expect(card.getByText(question)).toBeInTheDocument();
  });

  it("uses the selected card in a repository view and still sends a whole-campaign ask", async () => {
    const second = { ...stage, key: "process:required_check:e2e", group: "process", stage: "required_check", actor: "e2e", items: 5 };
    const page = { ...live, scope: { kind: "repository", repository: "o/a1", team_wide: ["cost"] },
      snapshot: { ...snapshot, bottlenecks: { ...snapshot.bottlenecks, whole_campaign: ranking({ stages: [stage, second] }) } } };
    const fixture = serve({ page, url: "/insights/retrospectives/41?repository=o/a1" });
    mount();
    const region = within(await screen.findByRole("region", { name: "Top bottlenecks" }));
    const [, card] = region.getAllByRole("article");
    fireEvent.click(within(card).getByRole("button", { name: "Ask the Leader about this" }));
    const dlg = await dialog();
    expect(dlg).toHaveTextContent("You are viewing o/a1. This ask covers the whole campaign");
    const expected = evidence.replace("bottleneck 1", "bottleneck 2").replace("decision (waiting on someone)", "required check (process)")
      .replace("Actor: the Leader", "Actor: e2e").replace("Items: 6", "Items: 5");
    expect(evidenceBlock(dlg).textContent).toContain(expected);
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fixture.posted).toEqual([{ method: "POST", path: ASKS, body: { role: "leader", director_question: bodyFor(expected) } }]));
  });

  it("shows the original evidence beside the new whole-campaign pin when the ranking changes before Send", async () => {
    let page = live;
    let list: unknown[] = [];
    const newPin = "/insights/retrospectives/41?version=8";
    const fixture = serve({ page: () => page, asks: () => list, post: (body) => {
      const record = ask(50, "member:1", "L1", "leader", { director_question: body.director_question,
        page_link: newPin, referenced_version: 4, referenced_version_id: 8, status: "open", reply: null });
      list = [record];
      return jsonResponse(record, 201);
    } });
    mount();
    const region = await screen.findByRole("region", { name: "Top bottlenecks" });
    fireEvent.click(await (await firstCard()).findByRole("button", { name: "Ask the Leader about this" }));
    const draft = await dialog();
    const other = { ...stage, key: "process:required_check:New gate", group: "process", stage: "required_check", actor: "New gate" };
    page = { ...live, snapshot: { ...snapshot, bottlenecks: { ...snapshot.bottlenecks, whole_campaign: ranking({ stages: [other] }) } } };
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    expect(await within(region).findByText("Required check: New gate")).toBeInTheDocument();
    fireEvent.click(within(draft).getByRole("button", { name: "Send" }));
    const answer = await screen.findByRole("article", { name: "Leader's view" });
    const link = await within(answer).findByRole("link", { name: "snapshot version 4" });
    expect(link).toHaveAttribute("href", newPin);
    const original = evidenceBlock(answer);
    expect(link.parentElement?.nextElementSibling).toBe(original);
    expect(original.textContent).toContain(evidence);
    expect(original).not.toHaveTextContent("New gate");
    expect(fixture.posted[0]?.body.director_question).toBe(bodyFor(evidence));
  });

  it("counts the complete stored message against the existing Ask limit", async () => {
    serve();
    mount();
    fireEvent.click(await (await firstCard()).findByRole("button", { name: "Ask the Leader about this" }));
    const draft = await dialog();
    const send = within(draft).getByRole("button", { name: "Send" });
    const allowed = "x".repeat(2000 - bodyFor(evidence).length - 2);
    type(draft, allowed);
    expect(send).toBeEnabled();
    type(draft, allowed + "x");
    expect(send).toBeDisabled();
  });

  it.each([evidence, `${askCreateRoute.bottleneck_marker}\nThis was a plain question.`,
    `${askCreateRoute.bottleneck_marker}\n> This old question merely looks quoted.`,
    askCreateRoute.plain_question_marker])("renders ordinary and malformed stored questions verbatim", async (question) => {
    serve({ asks: () => [ask(50, "member:1", "L1", "leader", { director_question: question })] });
    mount();
    const card = within(await screen.findByRole("article", { name: "Leader's view" }));
    const label = card.getByText("Director's question:");
    expect(label.parentElement?.textContent).toBe(`Director's question: ${question}`);
    expect(card.queryByRole("region", { name: "Bottleneck evidence as selected" })).not.toBeInTheDocument();
  });

  it("keeps a typed ordinary question that resembles a complete evidence block plain", async () => {
    const typed = bodyFor(evidence, "This is text in the ordinary question.");
    let list: unknown[] = [];
    const fixture = serve({ asks: () => list, post: (body) => {
      const record = ask(50, "member:1", "L1", "leader", { director_question: body.director_question, status: "open", reply: null });
      list = [record];
      return jsonResponse(record, 201);
    } });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Ask the Leader" }));
    const draft = await dialog();
    type(draft, typed);
    fireEvent.click(within(draft).getByRole("button", { name: "Send" }));
    const card = within(await screen.findByRole("article", { name: "Leader's view" }));
    expect(await card.findByText("Director's question:")).toBeInTheDocument();
    expect(card.getByText("Director's question:").parentElement?.textContent).toBe(`Director's question: ${typed}`);
    expect(card.queryByRole("region", { name: "Bottleneck evidence as selected" })).not.toBeInTheDocument();
    expect(fixture.posted[0]?.body.director_question).toBe(`${askCreateRoute.plain_question_marker}\n${typed}`);
  });

  it("keeps blank lines, quoted text and marker-like text inside evidence and the question", async () => {
    const marker = askCreateRoute.bottleneck_marker;
    const selected = evidence.replace("Actor: the Leader", `Actor: the Leader\n\n> a quoted line\n${marker}`);
    const question = `${marker}\n> a quoted question\n\nAnother paragraph`;
    serve({ asks: () => [ask(50, "member:1", "L1", "leader", { director_question: bodyFor(selected, question) })] });
    mount();
    const card = await screen.findByRole("article", { name: "Leader's view" });
    expect(evidenceBlock(card).textContent).toContain(selected);
    expect(within(card).getByText("Director's question:").parentElement?.textContent).toBe(`Director's question: ${question}`);
  });

  it("offers only the bound roles and eligible verifiers on the bottleneck card", async () => {
    let slots = [slotOf(3, "verifier", false), slotOf(4, "verifier")];
    serve({ summary: unbound, preset: () => presetOf(slots) });
    mount();
    const card = await firstCard();
    expect(await card.findByRole("button", { name: "Ask V2 about this" })).toBeEnabled();
    expect(card.getAllByRole("button", { name: /about this/ }).map((button) => button.textContent)).toEqual([
      "Ask the Leader about this", "Ask V2 about this",
    ]);
    slots = [slotOf(4, "verifier", false)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(card.queryByRole("button", { name: "Ask V2 about this" })).not.toBeInTheDocument());
  });

  it("offers no Ask on a bottleneck card without a Director key", async () => {
    clearOperatorToken();
    serve();
    mount();
    await screen.findByRole("region", { name: "Top bottlenecks" });
    expect(screen.queryByRole("button", { name: /about this/ })).not.toBeInTheDocument();
  });
});

describe("what a refusal or a failure says", () => { // invariant
  const send = async (role: string) => {
    fireEvent.click(await screen.findByRole("button", { name: `Ask the ${role}` }));
    const dlg = await dialog();
    type(dlg, "Keep this text");
    fireEvent.click(within(dlg).getByRole("button", { name: "Send" }));
    return dlg;
  };

  it("shows the server's reason for a refusal, keeps the dialog and the text", async () => {
    serve({ post: () => jsonResponse({ detail: { code: "campaign_ask_role_unavailable", message: "The team has no Supervisor binding." } }, 404) });
    mount();
    const dlg = await send("Supervisor");
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The ask was refused: The team has no Supervisor binding.");
    expect(within(dlg).getByLabelText("Your question (optional)")).toHaveValue("Keep this text");
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeEnabled();
  });

  it("says that the Director key was rejected on a 401, and clears the key", async () => {
    serve({ post: () => jsonResponse({ detail: "operator_token_invalid" }, 401) });
    mount();
    const dlg = await send("Leader");
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The Director key was rejected.");
    expect(getOperatorToken()).toBeNull();
  });

  it("says that the outcome is unknown after a 5xx, reads the asks again and does not allow an immediate second send", async () => {
    const fixture = serve({ post: () => jsonResponse({ detail: "boom" }, 500) });
    mount();
    const before = (await screen.findByRole("button", { name: "Ask the Leader" })) && fixture.requests.filter((r) => r.path === ASKS && r.method === "GET").length;
    const dlg = await send("Leader");
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The outcome of the ask is unknown");
    expect(within(dlg).getByRole("alert")).toHaveTextContent("check the cards before you ask again");
    await waitFor(() => expect(fixture.requests.filter((r) => r.path === ASKS && r.method === "GET").length).toBeGreaterThan(before));
    expect(within(dlg).getByRole("button", { name: "Send" })).toBeDisabled();
    expect(fixture.posted).toHaveLength(1);
  });
});
