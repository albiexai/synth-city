import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { clearOperatorToken, getOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import lessonRoute from "./fixtures/factory/campaign-ask-lesson-route.json";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1537 (#1475 part 4): the Director records a lesson from an answered ask, once. The lesson shows on the card and, after
// the finish, in the frozen page's lessons. A frozen page is read-only. The request is checked against the route fixture.
const LESSON = lessonRoute.path.replace("/api/v1/", "").replace("{campaign_id}", "41").replace("{request_id}", "10");
const campaign = { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
  team: { id: 9, name: "synth-city-v4.4" } };
const metric = (name: string, value: number) => ({ name, counting_unit: "issue", value, sample_count: 63, unknown_count: 0,
  unknown_reasons: [], source: "github_membership", coverage: "full" });
const snapshot = { campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: "2026-11-28T14:20:00", item_time: null, friction: null,
  metrics: [metric("issues_in_scope", 63), metric("merged", 41), metric("deferred", 0), metric("closed_without_delivery", 0)],
  recorded_coverage: [], repositories: [{ repo: "o/a1", issues: 40, complete: true, reason: null }] };
const live = { schema_version: 1, source: "live", frozen_at: null, reason: null, campaign, snapshot, scope: { kind: "campaign", repository: null, team_wide: [] } };
const finishing = { ...live, campaign: { ...campaign, status: "finishing" } };
const frozen = { ...live, source: "frozen", frozen_at: "2026-11-29T10:00:00", campaign: { ...campaign, status: "finished", finished_at: "2026-11-29T09:00:00" },
  snapshot: { ...snapshot, lessons: { changes: [], change_coverage: "full", timing_coverage: "full", timing_unknown_reasons: [],
    unacted_suggestions: [{ id: 2001, text: "Batch the approvals." }], views: [] } } };
const ask = (id: number, key: string, label: string, role: string, over: Record<string, unknown> = {}) => ({
  id, campaign_id: 41, role, agent_key: key, agent_label: label, status: "answered", director_question: null, created_at: "2026-11-28T14:05:00",
  referenced_version_id: 7, referenced_version: 3, page_link: "/x", calculation_version: "v12", current_version_id: 7, version_changed: false,
  stale: false, metrics_unchanged: true, state: "known", unknown_reason: null,
  reply: { id: id + 1000, body: `  ${label} says: batch the approvals.  `, created_at: "2026-11-28T14:11:00", snapshot_version_id: 7 }, lesson: null, ...over });
const LEADER = ask(10, "member:1", "L1", "leader");
const RECORDED = { id: 2001, text: "Batch the approvals.", created_at: "2026-11-28T14:30:00", snapshot_version_id: 7 };

type Posted = { path: string; body: Record<string, unknown>; key: string | null };
// ``other`` is a second campaign (42) with its own page and asks.
function serve(opts: { asks?: () => unknown; post?: (body: Record<string, unknown>) => Response | Promise<Response>; page?: unknown | (() => unknown);
  other?: { page: unknown; asks: unknown[] } } = {}) {
  const posted: Posted[] = [];
  window.history.replaceState({}, "", "/insights/retrospectives/41");
  const fixture = fixtureFetch((path, _query, options) => {
    if (path === "factory/campaigns/41/snapshot") return jsonResponse((typeof opts.page === "function" ? (opts.page as () => unknown)() : opts.page) ?? live);
    if (opts.other && path === "factory/campaigns/42/snapshot") return jsonResponse(opts.other.page);
    if (opts.other && path === "agent-teams/campaigns/42/asks") return jsonResponse(opts.other.asks);
    if (/^agent-teams\/campaigns\/4[12]\/asks\/\d+\/lesson$/.test(path) && options?.method === "POST") {
      const body = JSON.parse(String(options.body));
      posted.push({ path, body, key: new Headers(options.headers).get("X-Synth-City-Operator-Token") });
      return (opts.post ?? (() => jsonResponse({ ...LEADER, lesson: RECORDED })))(body);
    }
    if (path === "agent-teams/campaigns/41/asks") return jsonResponse((opts.asks ?? (() => [LEADER]))());
    if (path === "agent-teams/presets/9/summary") return jsonResponse({ preset_id: 9, supervisor_observation: null });
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
  });
  const reads = () => fixture.requests.filter((r) => r.path === "agent-teams/campaigns/41/asks" && r.method === "GET").length;
  return { ...fixture, posted, reads };
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const card = (name: string) => screen.findByRole("article", { name });
const RECORD = { name: "Record a lesson…" };
async function openDialog(name = "Leader's view") {
  fireEvent.click(within(await card(name)).getByRole("button", RECORD));
  return screen.findByRole("dialog");
}
const text = (dlg: HTMLElement) => within(dlg).getByLabelText("Lesson");
const record = (dlg: HTMLElement) => within(dlg).getByRole("button", { name: "Record" });

beforeEach(() => {
  resetFactoryReads();
  localStorage.setItem("theme", "dark");
  vi.stubGlobal("APP_VERSION", "0.0.0-test");
  setOperatorToken("director-key");
});
afterEach(() => {
  cleanup();
  clearOperatorToken();
  resetFactoryReads();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

describe("where Record a lesson shows", () => { // invariant
  it("shows on an answered card without a lesson, also for a verifier, and not on an open card or one with a lesson", async () => {
    serve({ asks: () => [LEADER, ask(11, "supervisor:6", "Supervisor", "supervisor", { status: "open", reply: null }),
      ask(12, "member:3", "V1", "verifier", { lesson: RECORDED }), ask(13, "member:4", "V2", "verifier")] });
    mount();
    expect(within(await card("Leader's view")).getByRole("button", RECORD)).toBeEnabled();
    expect(within(await card("V2's view")).getByRole("button", RECORD)).toBeEnabled();
    expect(within(await card("Supervisor's view")).queryByRole("button", RECORD)).not.toBeInTheDocument();
    const recorded = await card("V1's view");
    expect(recorded).toHaveTextContent("Lesson recorded");
    expect(within(recorded).queryByRole("button", RECORD)).not.toBeInTheDocument();
  });

  it("shows on a finishing campaign, and not without a Director key", async () => { // invariant
    serve({ page: finishing });
    mount();
    expect(within(await card("Leader's view")).getByRole("button", RECORD)).toBeInTheDocument();
    act(() => clearOperatorToken());
    await waitFor(() => expect(screen.queryByRole("button", RECORD)).not.toBeInTheDocument());
  });

  it("turns Record off, with a reason, when a fresh read freezes the campaign while the dialog is open, and posts nothing", async () => { // invariant
    let current: unknown = live;
    const fixture = serve({ page: () => current });
    mount();
    const dlg = await openDialog();
    current = frozen;
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(await within(dlg).findByText("This campaign is frozen. A lesson can no longer be recorded.")).toBeInTheDocument();
    expect(record(dlg)).toBeDisabled();
    expect(fixture.posted).toEqual([]);
  });

  it("keeps a frozen page read-only, and lists the recorded lesson in its lessons", async () => { // invariant
    serve({ page: frozen, asks: () => [{ ...LEADER, lesson: RECORDED }, ask(13, "member:4", "V2", "verifier")] });
    mount();
    const lessons = await screen.findByRole("region", { name: "Lessons" });
    expect(within(lessons).getByText("Batch the approvals.")).toBeInTheDocument();
    expect(await card("V2's view")).toBeInTheDocument();
    expect(screen.queryByRole("button", RECORD)).not.toBeInTheDocument();
  });
});

describe("recording", () => { // invariant
  it("sends the trimmed, edited text with the Director key to the fixture's route, and the card then shows the lesson", async () => { // invariant
    let list = [LEADER];
    const fixture = serve({ asks: () => list, post: () => { list = [{ ...LEADER, lesson: RECORDED }]; return jsonResponse(list[0]); } });
    mount();
    const dlg = await openDialog();
    expect(text(dlg)).toHaveValue("  L1 says: batch the approvals.  ");
    const before = fixture.reads();
    fireEvent.change(text(dlg), { target: { value: `  ${lessonRoute.body.text}\n` } });
    fireEvent.click(record(dlg));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted).toEqual([{ path: LESSON, body: lessonRoute.body, key: "director-key" }]);
    expect(lessonRoute.method).toBe("POST");
    await waitFor(() => expect(fixture.reads()).toBeGreaterThan(before));
    const leader = await card("Leader's view");
    await waitFor(() => expect(leader).toHaveTextContent("Lesson recorded"));
    expect(leader).toHaveTextContent("Batch the approvals.");
    expect(within(leader).queryByRole("button", RECORD)).not.toBeInTheDocument();
  });

  it("turns Record off for an empty text and above 2,000 characters, and Cancel sends nothing", async () => {
    const fixture = serve();
    mount();
    const dlg = await openDialog();
    fireEvent.change(text(dlg), { target: { value: "   " } });
    expect(record(dlg)).toBeDisabled();
    fireEvent.change(text(dlg), { target: { value: "x".repeat(2000) } });
    expect(record(dlg)).toBeEnabled();
    expect(dlg).toHaveTextContent("2000 / 2000");
    fireEvent.change(text(dlg), { target: { value: "x".repeat(2001) } });
    expect(record(dlg)).toBeDisabled();
    fireEvent.click(within(dlg).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fixture.posted).toEqual([]);
  });
});

describe("the stale state", () => { // invariant
  it("says that a stale ask's pinned snapshot is out of date and names the version that the lesson is recorded against", async () => {
    serve({ asks: () => [ask(10, "member:1", "L1", "leader", { stale: true, version_changed: true, current_version_id: 9 })] });
    mount();
    const dlg = await openDialog();
    expect(dlg).toHaveTextContent("Stale: the pinned snapshot is out of date. The lesson is recorded against snapshot version 3.");
  });

  it("says unknown, never current, when staleness is unknown", async () => {
    serve({ asks: () => [ask(10, "member:1", "L1", "leader", { state: "unknown", stale: null, unknown_reason: "version_unreadable" })] });
    mount();
    const dlg = await openDialog();
    expect(dlg).toHaveTextContent("Unknown whether the pinned snapshot is current · version unreadable.");
    expect(dlg).not.toHaveTextContent(/Stale:|is current\./);
  });

  it("shows neither note for a current ask", async () => {
    serve();
    mount();
    const dlg = await openDialog();
    expect(dlg).toHaveTextContent("The lesson is recorded against snapshot version 3.");
    expect(dlg).not.toHaveTextContent(/Stale:|Unknown whether/);
  });
});

// Revision review 142: the draft has an identity, and the dialog follows the current ask.
describe("the draft and the current ask", () => { // invariant
  const goTo = (path: string) => act(() => { window.history.pushState({}, "", path); window.dispatchEvent(new PopStateEvent("popstate")); });

  it("keeps the next campaign's open draft and its text when an earlier campaign's save succeeds late", async () => {
    let release: (response: Response) => void = () => undefined;
    const other = { ...live, campaign: { ...campaign, id: 42, selector: "label:other" }, snapshot: { ...snapshot, campaign_id: 42 } };
    const fixture = serve({ other: { page: other, asks: [ask(30, "member:1", "L1", "leader", { campaign_id: 42 })] },
      post: () => new Promise<Response>((resolve) => { release = resolve; }) });
    mount();
    fireEvent.click(record(await openDialog()));
    await waitFor(() => expect(fixture.posted).toHaveLength(1));
    goTo("/insights/retrospectives/42");
    expect(await screen.findByRole("heading", { name: /label:other/ })).toBeInTheDocument();
    const dlg = await openDialog();
    fireEvent.change(text(dlg), { target: { value: "The lesson for the second campaign" } });
    await act(async () => { release(jsonResponse({ ...LEADER, lesson: RECORDED })); await Promise.resolve(); });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(text(screen.getByRole("dialog"))).toHaveValue("The lesson for the second campaign");
    expect(fixture.posted).toHaveLength(1);
  });

  it("updates the note when a refresh turns the ask stale, and keeps the edited text", async () => {
    let list = [LEADER];
    serve({ asks: () => list });
    mount();
    const dlg = await openDialog();
    fireEvent.change(text(dlg), { target: { value: "My edited lesson" } });
    expect(dlg).not.toHaveTextContent("Stale:");
    list = [ask(10, "member:1", "L1", "leader", { stale: true, version_changed: true, current_version_id: 9 })];
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    await waitFor(() => expect(dlg).toHaveTextContent("Stale: the pinned snapshot is out of date."));
    expect(text(dlg)).toHaveValue("My edited lesson");
  });

  it("shows the lesson and turns Record off when a 409 and the next read show that it is recorded already", async () => {
    let list = [LEADER];
    const fixture = serve({ asks: () => list, post: () => {
      list = [{ ...LEADER, lesson: { ...RECORDED, text: "Recorded in another tab." } }];
      return jsonResponse({ detail: { code: "campaign_ask_lesson_recorded", message: "A lesson is already recorded for this ask." } }, 409);
    } });
    mount();
    const dlg = await openDialog();
    fireEvent.click(record(dlg));
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The lesson was refused: A lesson is already recorded for this ask.");
    await waitFor(() => expect(dlg).toHaveTextContent("A lesson is already recorded for this ask: Recorded in another tab."));
    expect(record(dlg)).toBeDisabled();
    fireEvent.click(record(dlg));
    expect(fixture.posted).toHaveLength(1);
  });

  it("does the same, without a 409, when a refresh shows a lesson recorded in another tab", async () => {
    let list = [LEADER];
    const fixture = serve({ asks: () => list });
    mount();
    const dlg = await openDialog();
    list = [{ ...LEADER, lesson: { ...RECORDED, text: "Recorded in another tab." } }];
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    await waitFor(() => expect(dlg).toHaveTextContent("A lesson is already recorded for this ask: Recorded in another tab."));
    expect(record(dlg)).toBeDisabled();
    expect(fixture.posted).toEqual([]);
  });
});

// Revision review 143: Record waits for the Director key, and the campaign can freeze, or a lesson can be recorded
// elsewhere, meanwhile. The check right before the write uses what the page shows then.
describe("a change while Record waits for the Director key", () => { // invariant
  async function waitForKey(change: () => void) {
    const dlg = await openDialog();
    fireEvent.change(text(dlg), { target: { value: "My edited lesson" } });
    act(() => clearOperatorToken()); // another tab cleared the key: Record asks for it
    fireEvent.click(record(dlg));
    const key = within(await screen.findByRole("dialog", { name: "Director key" }));
    change();
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    return { dlg, key };
  }
  const enter = (key: ReturnType<typeof within>) => {
    fireEvent.change(key.getByLabelText(/^Director key/), { target: { value: "director-key" } });
    fireEvent.click(key.getByRole("button", { name: "Use key" }));
  };

  it("sends nothing when the campaign freezes meanwhile, and keeps the text with the frozen reason", async () => {
    let current: unknown = live;
    const fixture = serve({ page: () => current });
    mount();
    const { dlg, key } = await waitForKey(() => { current = frozen; });
    await waitFor(() => expect(dlg).toHaveTextContent("This campaign is frozen. A lesson can no longer be recorded."));
    enter(key);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Director key" })).not.toBeInTheDocument());
    await act(async () => { await Promise.resolve(); });
    expect(fixture.posted).toEqual([]);
    expect(text(dlg)).toHaveValue("My edited lesson");
    expect(record(dlg)).toBeDisabled();
  });

  it("sends nothing when a lesson is recorded elsewhere meanwhile, and shows that lesson", async () => {
    let list = [LEADER];
    const fixture = serve({ asks: () => list });
    mount();
    const { dlg, key } = await waitForKey(() => { list = [{ ...LEADER, lesson: { ...RECORDED, text: "Recorded in another tab." } }]; });
    await waitFor(() => expect(dlg).toHaveTextContent("A lesson is already recorded for this ask: Recorded in another tab."));
    enter(key);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Director key" })).not.toBeInTheDocument());
    await act(async () => { await Promise.resolve(); });
    expect(fixture.posted).toEqual([]);
    expect(text(dlg)).toHaveValue("My edited lesson");
    expect(record(dlg)).toBeDisabled();
  });

  it("still records when nothing changed meanwhile, with the text and the key just entered", async () => {
    const fixture = serve();
    mount();
    const { key } = await waitForKey(() => undefined);
    enter(key);
    await waitFor(() => expect(fixture.posted).toEqual([{ path: LESSON, body: { text: "My edited lesson" }, key: "director-key" }]));
  });
});

describe("refusals and unknown outcomes", () => { // invariant
  it("shows the reason when a lesson is already recorded, and reads the asks again", async () => {
    const fixture = serve({ post: () => jsonResponse({ detail: { code: "campaign_ask_lesson_recorded", message: "A lesson is already recorded for this ask." } }, 409) });
    mount();
    const dlg = await openDialog();
    const before = fixture.reads();
    fireEvent.click(record(dlg));
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The lesson was refused: A lesson is already recorded for this ask.");
    await waitFor(() => expect(fixture.reads()).toBeGreaterThan(before));
  });

  it("says that the Director key was rejected on a 401, and clears the key", async () => {
    serve({ post: () => jsonResponse({ detail: "operator_token_invalid" }, 401) });
    mount();
    const dlg = await openDialog();
    fireEvent.click(record(dlg));
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The Director key was rejected.");
    expect(getOperatorToken()).toBeNull();
  });

  it("says that the outcome is unknown after a 5xx, reads the asks again and keeps Record off", async () => {
    const fixture = serve({ post: () => jsonResponse({ detail: "boom" }, 503) });
    mount();
    const dlg = await openDialog();
    const before = fixture.reads();
    fireEvent.click(record(dlg));
    expect(await within(dlg).findByRole("alert")).toHaveTextContent("The outcome of the lesson is unknown. The asks are read again. Check the card before you record it again.");
    await waitFor(() => expect(fixture.reads()).toBeGreaterThan(before));
    expect(record(dlg)).toBeDisabled();
    fireEvent.click(record(dlg));
    expect(fixture.posted).toHaveLength(1);
  });
});
