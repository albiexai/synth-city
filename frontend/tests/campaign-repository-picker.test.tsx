import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "../src/contexts/ThemeContext";
import { resetFactoryReads } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock("../src/features/factory/AuditMetricsPanel", () => ({ AuditMetricsPage: () => <h2>Audit page stub</h2> }));

import App from "../src/App";

// #1520 (#1254 part 3): the repository picker on the live campaign page. The choice is kept in the URL. Every section
// reads the per-repository snapshot (#1254 part 1). Cost and Agent Mail stay team-wide.
const AS_OF = "2026-11-28T14:20:00";
const SNAPSHOT = "factory/campaigns/41/snapshot";
const metric = (name: string, value: number | null) => ({
  name, counting_unit: "issue", value, sample_count: 63, unknown_count: value === null ? 1 : 0,
  unknown_reasons: value === null ? ["delivery_history_missing"] : [], source: "github_membership", coverage: "full",
});
const repoRow = (repo: string, issues: number) => ({ repo, issues, complete: true, reason: null, cutoff_gaps: [] });
const stage = { key: "waiting:decision:the Leader", group: "waiting", stage: "decision", actor: "the Leader", credited_seconds: 3600,
  share: 0.5, items: 6, median_seconds: 600, small_sample: false, coverage: "full" };
const ranking = (over = {}) => ({ window: "whole_campaign", label: "Whole campaign", started_at: "2026-11-26T08:00:00", as_of: AS_OF,
  coverage: "full", unknown_reasons: [], items: 6, credited_seconds: 7200, state: "ranked", stages: [stage], largest_observed: null, ...over });
function snapshot(merged: number, scope: number, repos: ReturnType<typeof repoRow>[], bottlenecks: unknown = null) {
  return {
    campaign_id: 41, started_at: "2026-11-26T08:00:00", as_of: AS_OF,
    metrics: [metric("issues_in_scope", scope), metric("merged", merged), metric("deferred", 0), metric("closed_without_delivery", 0)],
    recorded_coverage: [], repositories: repos, item_time: null, friction: null, bottlenecks,
  };
}
const TEAM_WIDE = ["cost", "size.mail_messages", "size.team_size"];
const header = { id: 41, selector: "label:release:v4.4", status: "active", started_at: "2026-11-26T08:00:00", finished_at: null,
  team: { id: 9, name: "synth-city-v4.4" } };
const both = [repoRow("o/a1", 40), repoRow("o/a2", 23)];
const whole = { schema_version: 1, source: "live", frozen_at: null, reason: null, campaign: header,
  scope: { kind: "campaign", repository: null, team_wide: [] }, snapshot: snapshot(41, 63, both) };
const view = (repo: string, merged: number, scope: number) => ({ schema_version: 1, source: "live", frozen_at: null, reason: null,
  campaign: header, scope: { kind: "repository", repository: repo, team_wide: TEAM_WIDE },
  snapshot: snapshot(merged, scope, [repoRow(repo, scope)], { whole_campaign: ranking(), last_four_hours: ranking({ window: "last_four_hours" }),
    minimum_share: 0.1, minimum_items: 5, new_since_last_visit: null }) });
const VIEWS: Record<string, unknown> = { "o/a1": view("o/a1", 30, 40), "o/a2": view("o/a2", 11, 23) };
const detail = (owner: string, name: string, scope: number) => ({ schema_version: 1, generated_at: AS_OF,
  repository: { github: { owner, name }, scope_id: scope, team: { id: 9, name: "synth-city-v4.4" } } });

type Handler = (path: string, query: URLSearchParams) => Response | Promise<Response> | undefined;
function serve(over: Handler = () => undefined, body: unknown = whole, url = "/insights/retrospectives/41") {
  window.history.replaceState({}, "", url);
  return fixtureFetch((path, query) => {
    const special = over(path, query);
    if (special) return special;
    if (path === SNAPSHOT) {
      const repo = query.get("repository");
      if (repo === null) return jsonResponse(body);
      const found = Object.entries(VIEWS).find(([name]) => name.toLowerCase() === repo.toLowerCase());
      return found ? jsonResponse(found[1]) : jsonResponse({ detail: "repository_not_in_campaign" }, 404);
    }
    if (path === "factory/repositories/7") return jsonResponse(detail("o", "a1", 7));
    return jsonResponse({ projects: [], rows: [], items: [], repositories: [], presets: [], providers: [] });
  });
}
const mount = () => render(<ThemeProvider><App /></ThemeProvider>);
const picker = () => screen.findByRole("combobox", { name: "Repository" });
const tiles = () => screen.getByRole("group", { name: "Headline" });
const merged = () => within(tiles()).getByText("Merged against scope").closest("div")!;
const search = () => window.location.search;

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

describe("the picker", () => {
  it("lists the campaign's repositories after All, from the campaign-wide read, and adds no Ask, Finish or other new control", async () => { // invariant
    serve();
    mount();
    const select = await picker();
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual(
      ["All repositories in this campaign (2)", "o/a1", "o/a2"]);
    expect(select).toHaveValue("");
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    // The picker adds no Ask, Finish or other new control.
    expect(screen.queryByRole("button", { name: /ask|finish/i })).not.toBeInTheDocument();
  });

  it("is not shown for a campaign of one repository, and no repository is requested", async () => { // invariant
    const one = { ...whole, snapshot: snapshot(41, 63, [repoRow("o/a1", 63)]) };
    const fixture = serve(() => undefined, one);
    mount();
    await screen.findByRole("group", { name: "Headline" });
    expect(screen.queryByRole("combobox", { name: "Repository" })).not.toBeInTheDocument();
    expect(fixture.requests.some((r) => r.query.has("repository"))).toBe(false);
  });

});

describe("selecting and clearing", () => {
  it("selecting a repository keeps it in the URL, reads that repository and changes every section", async () => { // invariant
    const fixture = serve();
    mount();
    fireEvent.change(await picker(), { target: { value: "o/a1" } });
    await waitFor(() => expect(search()).toBe("?repository=o%2Fa1"));
    await waitFor(() => expect(merged()).toHaveTextContent("30"))
    expect(merged()).toHaveTextContent(/of 40/);
    expect(fixture.requests.some((r) => r.path === SNAPSHOT && r.query.get("repository") === "o/a1")).toBe(true);
    // The ranking comes from the repository read: the campaign-wide read has none.
    expect(await screen.findByRole("region", { name: "Top bottlenecks" })).toHaveTextContent(/Waiting for the Leader/);
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("o/a1");
  });

  it("switching to another repository shows that repository's numbers", async () => { // invariant
    serve();
    mount();
    const select = await picker();
    fireEvent.change(select, { target: { value: "o/a1" } });
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    fireEvent.change(select, { target: { value: "o/a2" } });
    await waitFor(() => expect(merged()).toHaveTextContent("11"));
    expect(search()).toBe("?repository=o%2Fa2");
  });

  it("clearing returns to the campaign, removes the parameter and keeps other parameters", async () => { // invariant
    serve(() => undefined, whole, "/insights/retrospectives/41?x=1&repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    fireEvent.change(await picker(), { target: { value: "" } });
    await waitFor(() => expect(search()).toBe("?x=1"));
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("");
  });

  it("says that it is recalculating, and shows no other view's number, while the repository read is pending", async () => { // invariant
    let release: (response: Response) => void = () => undefined;
    const pending = new Promise<Response>((resolve) => { release = resolve; });
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === "o/a1" ? pending : undefined));
    mount();
    fireEvent.change(await picker(), { target: { value: "o/a1" } });
    expect(await screen.findByRole("status", { name: "" })).toBeTruthy();
    expect(screen.getByText(/Recalculating for o\/a1/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    await act(async () => { release(jsonResponse(VIEWS["o/a1"])); await Promise.resolve(); });
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(screen.queryByText(/Recalculating/)).not.toBeInTheDocument();
  });
});

describe("a URL that names a repository", () => {
  it("selects it on arrival, whatever its case", async () => { // invariant
    serve(() => undefined, whole, "/insights/retrospectives/41?repository=O/A2");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("11"));
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("o/a2");
  });

  it("ignores a malformed value with a visible note, sends no repository request and shows the campaign", async () => { // invariant
    const fixture = serve(() => undefined, whole, "/insights/retrospectives/41?repository=not-a-repository");
    mount();
    expect(await screen.findByText(/The repository in the address is not valid/)).toBeInTheDocument();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(fixture.requests.some((r) => r.query.has("repository"))).toBe(false);
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("");
  });

  it("says when the campaign does not include the repository, and shows the whole campaign", async () => { // invariant
    serve(() => undefined, whole, "/insights/retrospectives/41?repository=o/zzz");
    mount();
    expect(await screen.findByText(/This campaign does not include o\/zzz\. Showing the whole campaign\./)).toBeInTheDocument();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("");
  });
});

describe("arriving from a repository filter", () => {
  it("resolves the scope to its repository, selects it and replaces the address", async () => { // invariant
    const fixture = serve(() => undefined, whole, "/insights/retrospectives/41?scope_id=7");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("o/a1");
    expect(search()).toBe("?repository=o%2Fa1");
    expect(fixture.requests.filter((r) => r.path === "factory/repositories/7")).toHaveLength(1);
  });

  it("shows the whole campaign with a note when the scope cannot be resolved", async () => { // invariant
    serve((path) => (path === "factory/repositories/8" ? jsonResponse({ detail: "resource_not_found" }, 404) : undefined),
      whole, "/insights/retrospectives/41?scope_id=8");
    mount();
    expect(await screen.findByText(/The repository of this filter could not be found\. Showing the whole campaign\./)).toBeInTheDocument();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
  });

  it("does not read the repository detail when no filter named one", async () => { // invariant
    const fixture = serve();
    mount();
    await picker();
    expect(fixture.requests.some((r) => r.path.startsWith("factory/repositories/"))).toBe(false);
  });
});

// Review 543 on 0562b6aa: a pending filter arrival, a transient outage against a membership refusal, and a picker whose
// campaign-wide list is unavailable.
describe("review 543: what the page shows while the repository is not yet known", () => { // invariant
  it("a filtered arrival shows a resolving state, never the campaign-wide totals, until the repository is read", async () => {
    let release: (response: Response) => void = () => undefined;
    const pending = new Promise<Response>((resolve) => { release = resolve; });
    serve((path) => (path === "factory/repositories/7" ? pending : undefined), whole, "/insights/retrospectives/41?scope_id=7");
    mount();
    expect(await screen.findByText(/Resolving the repository of this filter/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    expect(screen.queryByText("41")).not.toBeInTheDocument();
    await act(async () => { release(jsonResponse(detail("o", "a1", 7))); await Promise.resolve(); });
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(screen.queryByText(/Resolving the repository/)).not.toBeInTheDocument();
  });

  it("a filter lookup that fails with 503 stays resolving, shows no campaign-wide totals and claims no missing repository", async () => {
    serve((path) => (path === "factory/repositories/7" ? jsonResponse({ detail: "unavailable" }, 503) : undefined), whole,
      "/insights/retrospectives/41?scope_id=7");
    mount();
    expect(await screen.findByText(/Resolving the repository of this filter/)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/could not be found/)).not.toBeInTheDocument());
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    expect(search()).toBe("?scope_id=7");
  });

  it("a first scoped read that fails with 503 says it could not be read, keeps the choice and does not claim a refusal", async () => {
    let failing = true;
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === "o/a1" && failing
      ? jsonResponse({ detail: "unavailable" }, 503) : undefined), whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    expect(await screen.findByText(/The snapshot of o\/a1 could not be read/)).toBeInTheDocument();
    expect(screen.queryByText(/does not include/)).not.toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("o/a1");
    expect(search()).toBe("?repository=o/a1"); // the address is not rewritten by a failed read
    failing = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
  });

  it("a refresh that returns the membership refusal after a good read says so and shows the whole campaign", async () => {
    let refused = false;
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === "o/a1" && refused
      ? jsonResponse({ detail: "repository_not_in_campaign" }, 404) : undefined), whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    refused = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText(/This campaign does not include o\/a1\. Showing the whole campaign\./)).toBeInTheDocument();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(merged()).not.toHaveTextContent("30");
  });

  it("a refresh that fails with 503 after a good read keeps the repository figures and offers a retry", async () => {
    let failing = false;
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === "o/a1" && failing
      ? jsonResponse({ detail: "unavailable" }, 503) : undefined), whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    failing = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(merged()).toHaveTextContent("30");
    expect(screen.queryByText(/does not include/)).not.toBeInTheDocument();
  });

  it("keeps the active repository as an option, and the clear action, when only the repository read succeeds", async () => {
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === null ? jsonResponse({ detail: "unavailable" }, 503) : undefined),
      whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    const select = await picker();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(select).toHaveValue("o/a1");
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual(["All repositories in this campaign", "o/a1"]);
    fireEvent.change(select, { target: { value: "" } });
    await waitFor(() => expect(search()).toBe(""));
  });
});

// Review 544 on c73f083b: the snapshot time follows the figures on screen, and Refresh also reads the filter lookup.
describe("review 544: the snapshot time and the refresh of the filter lookup", () => {
  const AT_REPO = "2026-11-28T14:21:00";
  const shownAt = () => document.querySelector("header time")?.getAttribute("datetime") ?? null;
  const later = (repo: string) => {
    const body = VIEWS[repo] as { snapshot: { as_of: string } };
    return { ...body, snapshot: { ...body.snapshot, as_of: AT_REPO } };
  };
  const serveLater = (url: string) => serve((path, query) => {
    const repo = query.get("repository");
    return path === SNAPSHOT && repo ? jsonResponse(later(repo)) : undefined;
  }, whole, url);

  it("shows the time of the snapshot that supplied the figures, when selecting and when clearing", async () => { // invariant
    serveLater("/insights/retrospectives/41");
    mount();
    const select = await picker();
    await waitFor(() => expect(shownAt()).toBe(AS_OF));
    fireEvent.change(select, { target: { value: "o/a1" } });
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(shownAt()).toBe(AT_REPO);
    fireEvent.change(select, { target: { value: "" } });
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(shownAt()).toBe(AS_OF);
  });

  it("shows the repository snapshot's time on arrival, although the campaign-wide read is older", async () => { // invariant
    serveLater("/insights/retrospectives/41?repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    expect(shownAt()).toBe(AT_REPO);
  });

  it("shows no snapshot time while the repository read is pending", async () => { // invariant
    serve((path, query) => (path === SNAPSHOT && query.get("repository") === "o/a1" ? new Promise<Response>(() => undefined) : undefined),
      whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    expect(await screen.findByText(/Recalculating for o\/a1/)).toBeInTheDocument();
    expect(shownAt()).toBeNull();
  });

  it("a filter that resolves to a repository the campaign does not include says so and shows the whole campaign, with its own time", async () => { // invariant
    serve((path) => (path === "factory/repositories/9" ? jsonResponse(detail("o", "zzz", 9)) : undefined), whole,
      "/insights/retrospectives/41?scope_id=9");
    mount();
    expect(await screen.findByText(/This campaign does not include o\/zzz\. Showing the whole campaign\./)).toBeInTheDocument();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(shownAt()).toBe(AS_OF);
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("");
  });

  it("Refresh reads the filter lookup again, and shows the scoped figures before the automatic retry", async () => { // invariant
    let failing = true;
    const fixture = serve((path) => (path === "factory/repositories/7" && failing ? jsonResponse({ detail: "unavailable" }, 503) : undefined),
      whole, "/insights/retrospectives/41?scope_id=7");
    mount();
    expect(await screen.findByText(/Resolving the repository of this filter/)).toBeInTheDocument();
    await waitFor(() => expect(fixture.requests.filter((r) => r.path === "factory/repositories/7")).toHaveLength(1));
    failing = false;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(merged()).toHaveTextContent("30"), { timeout: 3000 });
    expect(fixture.requests.filter((r) => r.path === "factory/repositories/7")).toHaveLength(2);
    expect(search()).toBe("?repository=o%2Fa1");
  });
});

describe("team-wide fields", () => { // invariant
  it("marks cost as team-wide for a repository and says why, and shows no team-wide tag and no note for the whole campaign", async () => {
    serve(() => undefined, whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    const cost = within(tiles()).getByText("Cost so far (API-equivalent)").closest("div")!;
    expect(cost).toHaveTextContent(/team-wide, not split by repository/);
    expect(screen.getByText(/Cost and Agent Mail stay team-wide: they belong to members, not repositories/)).toBeInTheDocument();
    cleanup();
    resetFactoryReads();

    // The whole campaign shows no team-wide tag and no note.
    serve();
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("41"));
    expect(screen.queryByText(/team-wide, not split by repository/)).not.toBeInTheDocument();
    expect(screen.queryByText(/stay team-wide: they belong to members/)).not.toBeInTheDocument();
  });
});

describe("a finished campaign", () => { // invariant
  it("says that the repository view is not stored and still lets the Director clear the choice", async () => {
    const finished = { ...whole, source: "frozen", campaign: { ...header, status: "finished", finished_at: "2026-11-27T09:00:00" } };
    const unavailable = { schema_version: 1, source: "unavailable", frozen_at: null, snapshot: null, reason: "repository_view_not_stored",
      campaign: finished.campaign, scope: { kind: "repository", repository: "o/a1", team_wide: TEAM_WIDE } };
    serve((path, query) => (path === SNAPSHOT && query.get("repository") ? jsonResponse(unavailable) : undefined), finished,
      "/insights/retrospectives/41?repository=o/a1");
    mount();
    expect(await screen.findByText(/The repository view is not stored for a finished campaign/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Headline" })).not.toBeInTheDocument();
    fireEvent.change(await picker(), { target: { value: "" } });
    await waitFor(() => expect(search()).toBe(""));
    expect(await screen.findByRole("group", { name: "Headline" })).toBeInTheDocument();
  });
});

describe("reads", () => {
  it("Refresh reads the campaign and the repository again", async () => { // invariant
    const fixture = serve(() => undefined, whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    await waitFor(() => expect(merged()).toHaveTextContent("30"));
    const count = (whole_: boolean) => fixture.requests.filter((r) => r.path === SNAPSHOT && (r.query.get("repository") === null) === whole_).length;
    const before = [count(true), count(false)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect([count(true), count(false)]).toEqual([before[0] + 1, before[1] + 1]));
  });

  it("reads the repository snapshot every 30 seconds, like the campaign snapshot, not every 15", async () => { // invariant
    vi.useFakeTimers();
    const fixture = serve(() => undefined, whole, "/insights/retrospectives/41?repository=o/a1");
    mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    const reads = () => fixture.requests.filter((r) => r.path === SNAPSHOT && r.query.get("repository") === "o/a1").length;
    expect(reads()).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(16000); });
    expect(reads()).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
    expect(reads()).toBe(2);
  });
});
