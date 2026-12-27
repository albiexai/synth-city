import { StrictMode } from "react";
import { MemoryRouter, Routes, Route, useNavigate } from "react-router-dom";
import {
  act,
  render,
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkPage } from "../src/features/factory/pages/WorkPage";
import { RepositoryPage } from "../src/features/factory/pages/RepositoryPage";
import { OverviewPage } from "../src/features/factory/pages/OverviewPage";
import { WorkDetailPage } from "../src/features/factory/pages/WorkDetailPage";
import { ReadStatus } from "../src/features/factory/components/ReadStatus";
import {
  resetFactoryReads,
  useObservation,
  markWorkListsDirty,
} from "../src/features/factory/reads";
import {
  clearOperatorToken,
  getOperatorToken,
  setOperatorToken,
} from "../src/features/agent-teams/operatorAuth";
import {
  fixtureFetch,
  jsonResponse,
  renderRoute,
  settle,
  visibility,
} from "./helpers/factory";
import work from "./fixtures/factory/v1-p04/work-items.json";
import detail from "./fixtures/factory/v1-p04/work-item.json";
import overview from "./fixtures/factory/v1-p04/overview.json";
import repositories from "./fixtures/factory/v1-p04/repositories.json";

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

beforeEach(async () => {
  resetFactoryReads();
  clearOperatorToken();
  localStorage.clear();
  await visibility("visible");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
const first = work.first_page.response;
// The Work page also reads the milestone list (#1337). These tests are about the work list.
const noMilestoneStates = {
  deferred: [],
  deferred_truncated: false,
  waiting: [],
  waiting_truncated: false,
};
const last = work.next_page.response;
function standard(path: string) {
  if (path === "factory/overview")
    return jsonResponse(overview.normal.response);
  if (path === "factory/repositories")
    return jsonResponse(repositories.last_page.response);
  if (path.startsWith("factory/work-items/"))
    return jsonResponse(detail.completed.response);
  return jsonResponse(first);
}

describe("delivery read authority and filters", () => {
  it("shares observations under StrictMode and pauses hidden polling", async () => { // invariant
    vi.useFakeTimers();
    function Observer() {
      const state = useObservation<{ generated_at: string }>(
        "factory/overview",
      );
      return <span>{state.data?.generated_at}</span>;
    }
    const { requests } = fixtureFetch(() =>
      jsonResponse(overview.normal.response),
    );
    renderRoute(
      <StrictMode>
        <Observer />
        <Observer />
      </StrictMode>,
    );
    await settle();
    expect(requests).toHaveLength(1);
    await act(async () => vi.advanceTimersByTimeAsync(30000));
    expect(requests).toHaveLength(2);
    await visibility("hidden");
    await act(async () => vi.advanceTimersByTimeAsync(60000));
    expect(requests).toHaveLength(2);
  });

  it.each([undefined, 51])("links Overview counts with URL filters and campaign %s", async (campaignId) => { // invariant
    localStorage.setItem("albiex-synth-city:selected-provider", "pi-cli");
    localStorage.setItem("claude-deck:active-project", "/native/project");
    const { requests } = fixtureFetch((path) => {
      if (campaignId !== undefined) {
        if (path === "agent-teams/presets")
          return jsonResponse({ presets: [{ id: 1, name: "Team", slots: [], autonomy_enabled: false }] });
        if (path === "agent-teams/presets/1/summary")
          return jsonResponse({
            attention: [{ code: "attempt_stopped", issue_number: 31, work_item_id: 47 }],
            human_actions: [], coverage_complete: true, next_actors: [], next_actor_coverage_complete: true,
          });
        if (path === "factory/campaigns")
          return jsonResponse({ campaigns: [{ id: campaignId, team: { id: 1 } }], has_more: false });
        if (path === "factory/work-items")
          return jsonResponse({ ...first, counts: { ...first.counts, finished: 2 } });
      }
      return standard(path);
    });
    renderRoute(<OverviewPage />, "/?team_id=1", "/");
    await settle();
    // The Overview no longer states the complete count in a sentence; the tiles carry it.
    expect(screen.queryByText(/matching work items/)).not.toBeInTheDocument();
    const context = campaignId === undefined ? "" : `&campaign_id=${campaignId}`;
    expect(screen.getByRole("link", { name: /^Finished/ })).toHaveAttribute(
      "href",
      `/work?team_id=1&category=finished${context}`,
    );
    expect(
      screen.getAllByRole("link", { name: /Needs attention/ })[0],
    ).toHaveAttribute("href", `/work?team_id=1&category=attention${context}`);
    if (campaignId !== undefined) {
      expect(screen.getByRole("link", { name: /Open #31/ })).toHaveAttribute("href", `/work/47?team_id=1${context}`);
      expect(screen.getByRole("link", { name: /^Finished/ })).toHaveTextContent("2");
    }
    expect(
      requests.every(
        (r) =>
          r.method === "GET" &&
          !r.query.has("project_path") &&
          !r.query.has("provider"),
      ),
    ).toBe(true);
    expect(
      requests.some((r) =>
        /operations|native_surfaces|inbox|claim/.test(r.path),
      ),
    ).toBe(false);
  });
  it("ignores an old filter response after a filter change", async () => { // invariant
    let release!: (response: Response) => void;
    fixtureFetch((path, q) =>
      path === "factory/repositories"
        ? jsonResponse(repositories.normal.response)
        : path === "factory/campaigns"
          ? jsonResponse({ campaigns: [] })
        : q.get("team_id") === "1"
          ? new Promise((resolve) => {
              release = resolve;
            })
          : jsonResponse(last),
    );
    renderRoute(<WorkPage />, "/work?team_id=1");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.change(screen.getByLabelText("Team"), {
      target: { value: "2" },
    });
    await settle();
    expect(screen.getAllByText(/Fixture issue/).length).toBe(last.items.length);
    await act(async () => release(jsonResponse(first)));
    await settle();
    expect(
      screen.queryByText(first.items[0].item.issue_title, { exact: false }),
    ).not.toBeInTheDocument();
  });
  it("preserves last good observations after failure instead of showing an empty factory", async () => { // invariant
    vi.useFakeTimers();
    let fail = false;
    fixtureFetch((path) =>
      path === "factory/milestone-states"
        ? jsonResponse(noMilestoneStates)
        : fail
        ? jsonResponse(
            {
              detail: {
                code: "projection_failed",
                message: "Projection unavailable",
              },
            },
            500,
          )
        : jsonResponse(first),
    );
    renderRoute(<WorkPage />);
    await settle();
    fail = true;
    await act(async () => vi.advanceTimersByTimeAsync(30000));
    expect(screen.getByRole("alert")).toHaveTextContent("Data may be out of date");
    expect(screen.getAllByText(/Fixture issue/)).toHaveLength(
      first.items.length,
    );
  });
  it("shows recovery-only/stopped observations without treating configuration as intake", async () => { // invariant
    fixtureFetch((path) =>
      path === "factory/overview"
        ? jsonResponse(overview.recovery_only.response)
        : standard(path),
    );
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    expect(
      screen.getByText(/Recovery-only mode blocks normal intake/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Intake: 0 ready · 3 blocked/),
    ).toBeInTheDocument();
  });
  it("keeps configuration-only empty factories useful", async () => { // invariant
    const empty = structuredClone(overview.normal.response);
    Object.keys(empty.counts).forEach((k) => {
      empty.counts[k as keyof typeof empty.counts] = 0;
    });
    Object.keys(empty.automation)
      .filter((k) => k !== "runtime")
      .forEach((k) => {
        (empty.automation as unknown as Record<string, unknown>)[k] = 0;
      });
    fixtureFetch((path) =>
      path === "factory/overview"
        ? jsonResponse(empty)
        : path === "factory/repositories"
          ? jsonResponse({
              ...repositories.last_page.response,
              repositories: [],
              total: 0,
            })
          : jsonResponse({
              ...first,
              items: [],
              total: 0,
              has_more: false,
              next_cursor: null,
            }),
    );
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    expect(
      screen.getByRole("link", { name: "Open Harnesses and configuration" }),
    ).toHaveAttribute("href", "/harnesses");
    expect(
      screen.getByRole("link", { name: "Open live sessions" }),
    ).toBeInTheDocument();
  });
});

describe("cursor browsing V26/V27", () => {
  it("clears older-page browsing on a filter change, including return to a previous URL", async () => { // invariant
    fixtureFetch((path, query) =>
      path === "factory/repositories"
        ? jsonResponse(repositories.normal.response)
        : jsonResponse(query.has("cursor") ? work.next_page.response : first),
    );
    renderRoute(<WorkPage />, "/work?team_id=1");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await settle();
    expect(screen.getByText(/Updates are paused while you browse older results/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.change(screen.getByLabelText("Team"), {
      target: { value: "2" },
    });
    await settle();
    fireEvent.change(screen.getByLabelText("Team"), {
      target: { value: "1" },
    });
    await settle();
    expect(screen.queryByText(/Updates are paused while you browse older results/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/Fixture issue/)).toHaveLength(2);
  });
  it("retains >100 paused rows, dirty state, return focus/scroll through real list/detail/action/Back routes", async () => { // invariant
    vi.useFakeTimers();
    const eligible = detail.operator_stop_retry_eligible.response;
    const rows = Array.from({ length: 132 }, (_, i) => ({
      ...structuredClone(first.items[i % first.items.length]),
      item: {
        ...first.items[0].item,
        id: 1000 + i,
        issue_title: `Navigation issue ${i}`,
      },
    }));
    rows[131].item.id = eligible.work_item.item.id;
    const { requests } = fixtureFetch((path, query) => {
      if (path.endsWith("/retry")) return jsonResponse(eligible.work_item.item);
      if (path.startsWith("factory/work-items/")) return jsonResponse(eligible);
      const cursor = query.get("cursor"),
        start = cursor === "second" ? 50 : cursor === "third" ? 100 : 0;
      return jsonResponse({
        ...first,
        items: rows.slice(start, start + 50),
        has_more: start !== 100,
        next_cursor: start === 0 ? "second" : start === 50 ? "third" : null,
      });
    });
    function Back() {
      const navigate = useNavigate();
      return <button onClick={() => navigate(-1)}>Browser Back</button>;
    }
    render(
      <MemoryRouter initialEntries={["/work?team_id=1"]}>
        <Back />
        <main>
          <Routes>
            <Route path="/work" element={<WorkPage />} />
            <Route path="/work/:workItemId" element={<WorkDetailPage />} />
          </Routes>
        </main>
      </MemoryRouter>,
    );
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await settle();
    expect(screen.getAllByText(/Navigation issue/)).toHaveLength(132);
    const main = document.querySelector("main")!,
      table = main.querySelector<HTMLElement>("[data-work-table]")!;
    main.scrollTop = 730;
    table.scrollLeft = 210;
    const link = screen.getByRole("link", { name: /Navigation issue 131/ });
    link.focus();
    fireEvent.click(link);
    await settle();
    expect(
      screen.queryByRole("button", { name: "No more results" }),
    ).not.toBeInTheDocument();
    main.scrollTop = 0;
    const listReads = requests.filter(
      (r) => r.path === "factory/work-items",
    ).length;
    setOperatorToken("synthetic-test-operator");
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    await act(async () => vi.advanceTimersByTimeAsync(15000));
    await visibility("hidden");
    await visibility("visible");
    fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));
    await settle();
    expect(screen.getAllByText(/Navigation issue/)).toHaveLength(132);
    expect(
      screen.getByText(/The data changed\. Refresh to see it/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "No more results" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(main.scrollTop).toBe(730);
    expect(
      main.querySelector<HTMLElement>("[data-work-table]")!.scrollLeft,
    ).toBe(210);
    expect(
      screen.getByRole("link", { name: /Navigation issue 131/ }),
    ).toHaveFocus();
    await act(async () => vi.advanceTimersByTimeAsync(15000));
    expect(
      requests.filter((r) => r.path === "factory/work-items"),
    ).toHaveLength(listReads);
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Refresh from start" }));
    await settle();
    expect(screen.getAllByText(/Navigation issue/)).toHaveLength(50);
    expect(screen.queryByText(/Updates are paused while you browse older results/)).not.toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(30000));
    expect(
      requests.filter((r) => r.path === "factory/work-items").length,
    ).toBeGreaterThan(listReads);
  });

  it("preserves >100 derived rows, focus and scroll after old responses, polling, final page, visibility and detail actions", async () => { // invariant
    vi.useFakeTimers();
    // Explicit P02 derivation: duplicate accepted row structure with distinct safe IDs/titles.
    const rows = Array.from({ length: 132 }, (_, i) => ({
      ...structuredClone(first.items[i % first.items.length]),
      item: {
        ...first.items[0].item,
        id: 1000 + i,
        issue_title: `Derived issue ${i}`,
      },
    }));
    let old!: (response: Response) => void;
    let firstReads = 0;
    const { requests } = fixtureFetch((path, query) => {
      if (path === "factory/repositories")
        return jsonResponse(repositories.normal.response);
      if (path === "factory/milestone-states")
        return jsonResponse(noMilestoneStates);
      if (path === "agent-teams/presets") return jsonResponse({ presets: [] });
      const cursor = query.get("cursor");
      if (!cursor && ++firstReads === 2)
        return new Promise((resolve) => {
          old = resolve;
        });
      const start = cursor === "second" ? 50 : cursor === "third" ? 100 : 0;
      return jsonResponse({
        ...first,
        items: rows.slice(start, start + 50),
        next_cursor: start === 0 ? "second" : start === 50 ? "third" : null,
        has_more: start !== 100,
      });
    });
    const { container } = renderRoute(<WorkPage />);
    await settle();
    await act(async () => vi.advanceTimersByTimeAsync(30000));
    const load = screen.getByRole("button", { name: "Load more" });
    load.focus();
    container.scrollTop = 91;
    fireEvent.click(load);
    await settle();
    expect(screen.getAllByText(/Derived issue/)).toHaveLength(100);
    await act(async () => old(jsonResponse({ ...first, items: [], total: 0 })));
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await settle();
    expect(screen.getAllByText(/Derived issue/)).toHaveLength(132);
    const reads = requests.length;
    await act(async () => vi.advanceTimersByTimeAsync(20000));
    await visibility("hidden");
    await visibility("visible");
    await act(async () => markWorkListsDirty());
    await settle();
    expect(requests).toHaveLength(reads);
    expect(
      screen.getByText(/The data changed\. Refresh to see it/),
    ).toBeInTheDocument();
    expect(container.scrollTop).toBe(91);
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "No more results" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Refresh from start" }));
    await settle();
    expect(screen.getAllByText(/Derived issue/)).toHaveLength(50);
    expect(screen.queryByText(/Updates are paused while you browse older results/)).not.toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(30000));
    expect(requests.length).toBeGreaterThan(reads);
  });
});

describe("work details and protected controls", () => {
  it.each([ // invariant
    ["supervisor", "external_actor:6", "external_actor:6"],
    ["github", null, "GitHub · author not recorded"],
  ])("shows difficulty and the %s source", async (source, actor_reference, attribution) => {
    const response = detail.completed.response;
    fixtureFetch(path => path === "factory/work-items/9" ? jsonResponse({
      ...response,
      work_item: {
        ...response.work_item,
        item: {
          ...response.work_item.item,
          difficulty_provenance: { difficulty: "high", source, actor_reference },
        },
      },
    }) : standard(path));
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    expect(await screen.findByText(/Difficulty high/)).toBeInTheDocument();
    expect(screen.getByText(attribution, { exact: false })).toBeInTheDocument();
  });

  it("shows the compared files and outside-scope note only when the comparison is present", async () => { // invariant
    const comparison = {
      head_sha: "a".repeat(40),
      base_sha: "b".repeat(40),
      in_scope: ["src/in.py"],
      approved_companions: ["tests/test_in.py"],
      outside_scope: ["src/out.py"],
      note: "initial_paths_out_of_scope: 'src/out.py'",
    };
    fixtureFetch(path => jsonResponse(path.endsWith("/9")
      ? { ...detail.completed.response, initial_path_comparison: comparison }
      : detail.completed.response));
    const view = renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    const region = within(await screen.findByRole("region", { name: "First-plan path comparison" }));
    for (const [heading, path] of [
      ["In scope", "src/in.py"], ["Approved companions", "tests/test_in.py"], ["Outside scope", "src/out.py"],
    ]) {
      expect(region.getByRole("heading", { name: heading })).toBeInTheDocument();
      expect(region.getByText(path)).toBeInTheDocument();
    }
    expect(region.getByText(comparison.note)).toBeInTheDocument();
    view.unmount();
    renderRoute(<WorkDetailPage />, "/work/4", "/work/:workItemId");
    await settle();
    expect(screen.queryByRole("region", { name: "First-plan path comparison" })).not.toBeInTheDocument();
  });

  it("does not prompt for safe detail, distinguishes completed and preserves offline actor slot links", async () => { // invariant
    const record = detail.completed.response.work_item.item;
    const { requests } = fixtureFetch((path) =>
      path === `agent-teams/presets/${detail.completed.response.work_item.team.id}/github-work-items`
        ? jsonResponse({
            items: [{
              id: record.id, scope_id: record.scope_id, repo_owner: "fixture", repo_name: "shared",
              issue_number: record.issue_number, issue_title: record.issue_title, issue_url: "https://github.com/fixture/shared/issues/1",
              github_updated_at: record.updated_at, issue_type: "code", dispatch_status: "completed", dispatch_generation: "a".repeat(64), approval_round_count: 0,
              retry_count: 0, active_scope_revision: 0, attempt_phase: "implementation", diagnostic_retry_count: 0,
              retry_allowed: false, created_at: record.created_at, updated_at: record.updated_at,
            }],
          })
        : standard(path));
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(
      screen.getByText(/delivery and human review are unconfirmed/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Review launch for Leader" }),
    ).toHaveAttribute("href", "/teams/1?slot_id=1&review_launch=1");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(requests.map((r) => `${r.method} ${r.path}`)).toEqual([
      "GET factory/work-items/9",
      "GET agent-teams/github-work-items/9/progress",
    ]);
    // Recovery history is on the same page now. It asks for the Director key
    // only when the person asks to load it.
    expect(
      await screen.findByText("Enter the Director key to load recovery history."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading history" }));
    await settle();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(requests.map((r) => `${r.method} ${r.path}`)).toEqual([
      "GET factory/work-items/9",
      "GET agent-teams/github-work-items/9/progress",
    ]);
  });
  it("uses the existing operator header, preserves denial and refreshes detail without browser agent approval", async () => { // invariant
    const eligible = structuredClone(detail.escalated.response);
    eligible.work_item.actions[0].state = "eligible";
    const { requests } = fixtureFetch((path, _query, options) =>
      path.endsWith("/retry")
        ? options?.headers &&
          new Headers(options.headers).get("X-Synth-City-Operator-Token") ===
            "test-operator"
          ? jsonResponse(
              {
                detail: {
                  block_code: "state_changed",
                  message: "Current eligibility changed",
                },
              },
              409,
            )
          : jsonResponse({}, 401)
        : jsonResponse(eligible),
    );
    renderRoute(<WorkDetailPage />, "/work/6", "/work/:workItemId");
    await settle();
    expect(
      screen.queryByRole("button", { name: /Approve/ }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("Director key"), {
      target: { value: "test-operator" },
    });
    fireEvent.submit(
      within(dialog)
        .getByRole("button", { name: "Authorize retry" })
        .closest("form")!,
    );
    await settle();
    expect(screen.getAllByRole("alert")[0]).toHaveTextContent(
      "Current eligibility changed",
    );
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(1);
    expect(requests.filter((r) => r.path.startsWith("factory/"))).toHaveLength(
      2,
    );
  });
  it.each([false, true])("cancel leaves retry untouched with cached credential=%s", async (cached) => { // invariant
    const eligible = detail.operator_stop_retry_eligible.response;
    const { requests } = fixtureFetch(() => jsonResponse(eligible));
    if (cached) setOperatorToken("synthetic-operator");
    renderRoute(<WorkDetailPage />, "/work/6", "/work/:workItemId");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    const warning = screen.getByRole("alertdialog");
    expect(within(warning).getByText(/discard prior PR, handoff, and attempt markers/)).toBeInTheDocument();
    expect(within(warning).getByText(/until the current owner releases it/)).toBeInTheDocument();
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(0);
    expect(screen.queryByLabelText("Director key")).not.toBeInTheDocument();
    fireEvent.click(within(warning).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Director key")).not.toBeInTheDocument();
    expect(requests).toHaveLength(1);
  });

  it.each(["deferred", "pending", "retained"])("confirms cached retry once and reports %s without claiming dispatch", async (status) => { // invariant
    const eligible = detail.operator_stop_retry_eligible.response;
    // Explicit P02 derivation of the legacy retry response, not a new P01 fixture.
    const response = { ...eligible.work_item.item,
      dispatch_status: status === "pending" ? "pending" : "escalated",
      retry_requested_at: status === "deferred" ? "2026-09-30T12:01:00Z" : null,
      status_note: status === "deferred" ? "Waiting for current owner release." : null,
    };
    const credentials: (string | null)[] = [];
    const { requests } = fixtureFetch((path, _query, options) => {
      if (!path.endsWith("/retry")) return jsonResponse(eligible);
      credentials.push(new Headers(options?.headers).get("X-Synth-City-Operator-Token"));
      return jsonResponse(response);
    });
    setOperatorToken("synthetic-operator");
    renderRoute(<WorkDetailPage />, "/work/6", "/work/:workItemId");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(1);
    expect(credentials).toEqual(["synthetic-operator"]);
    expect(requests.filter((r) => r.path.startsWith("factory/"))).toHaveLength(2);
    const message = screen.getByRole("status");
    expect(message).toHaveTextContent(status === "deferred" ? "re-dispatch is deferred" : "Synth City has not yet seen a new dispatch");
    if (status === "pending") expect(message).toHaveTextContent("reset this work item to pending");
    if (status === "retained") expect(message).toHaveTextContent("Retry response status: escalated");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Director key")).not.toBeInTheDocument();
  });

  it("requires a fresh confirmation after 401 before using a replacement credential", async () => { // invariant
    const eligible = detail.operator_stop_retry_eligible.response;
    let posts = 0;
    const credentials: (string | null)[] = [];
    const { requests } = fixtureFetch((path, _query, options) => {
      if (!path.endsWith("/retry")) return jsonResponse(eligible);
      credentials.push(new Headers(options?.headers).get("X-Synth-City-Operator-Token"));
      return ++posts === 1 ? jsonResponse({ detail: "Expired authorization" }, 401)
        : jsonResponse({ ...eligible.work_item.item, dispatch_status: "pending" });
    });
    setOperatorToken("synthetic-expired");
    renderRoute(<WorkDetailPage />, "/work/6", "/work/:workItemId");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    const auth = screen.getByRole("dialog");
    fireEvent.change(within(auth).getByLabelText("Director key"), { target: { value: "synthetic-replacement" } });
    fireEvent.click(within(auth).getByRole("button", { name: "Authorize retry" }));
    await settle();
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    expect(posts).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await settle();
    expect(posts).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    expect(posts).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(2);
    expect(credentials).toEqual(["synthetic-expired", "synthetic-replacement"]);
  });

  it("drops pending retry authorization when navigating to another work item", async () => { // invariant
    const eligible = detail.operator_stop_retry_eligible.response;
    const { requests } = fixtureFetch((path) => jsonResponse(path.endsWith("/9") ? detail.completed.response : eligible));
    let navigateAway!: () => void;
    function Navigate() {
      const navigate = useNavigate();
      navigateAway = () => navigate("/work/9");
      return null;
    }
    render(<MemoryRouter initialEntries={["/work/6"]}><Navigate /><Routes>
      <Route path="/work/:workItemId" element={<WorkDetailPage />} />
    </Routes></MemoryRouter>);
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    expect(screen.getByLabelText("Director key")).toBeInTheDocument();
    // Browser history navigation remains possible while modal focus is trapped.
    await act(async () => navigateAway());
    await settle();
    expect(screen.queryByLabelText("Director key")).not.toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(0);
  });

  it("ignores an old retry 401 after navigating and preserves the new context credential", async () => { // invariant
    const eligible = detail.operator_stop_retry_eligible.response;
    let finish!: (value: Response) => void;
    const { requests } = fixtureFetch((path) => path.endsWith("/retry")
      ? new Promise<Response>((resolve) => { finish = resolve; })
      : jsonResponse(path.endsWith("/9") ? detail.completed.response : eligible));
    function Navigate() {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/work/9")}>Other work</button>;
    }
    setOperatorToken("synthetic-old");
    render(<MemoryRouter initialEntries={["/work/6"]}><Navigate /><Routes>
      <Route path="/work/:workItemId" element={<WorkDetailPage />} />
    </Routes></MemoryRouter>);
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Retry issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm retry" }));
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Other work" }));
    await settle();
    setOperatorToken("synthetic-new-context");
    await act(async () => finish(jsonResponse({ detail: "Old denial" }, 401)));
    await settle();
    expect(getOperatorToken()).toBe("synthetic-new-context");
    expect(screen.queryByLabelText("Director key")).not.toBeInTheDocument();
    expect(screen.queryByText("Old denial")).not.toBeInTheDocument();
    expect(requests.filter((r) => r.path === "factory/work-items/6")).toHaveLength(1);
    expect(requests.filter((r) => r.method === "POST")).toHaveLength(1);
  });

});

describe("polling after errors", () => { // invariant
  const unprocessable = () =>
    jsonResponse({ detail: { code: "invalid_id", message: "Bad ID." } }, 422);
  const steps = async (ms: number) =>
    act(async () => vi.advanceTimersByTimeAsync(ms));

  it("stops an observation after a 422 and keeps a link back", async () => {
    vi.useFakeTimers();
    const { requests } = fixtureFetch(unprocessable);
    renderRoute(<RepositoryPage />, "/repositories/abc", "/repositories/:scopeId");
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent("This repository does not exist.");
    expect(screen.getByRole("link", { name: "Back to Repositories" })).toHaveAttribute(
      "href",
      "/repositories",
    );
    expect(screen.queryByText("Retrying…")).not.toBeInTheDocument();
    await steps(120000);
    await visibility("hidden");
    await visibility("visible");
    await steps(120000);
    expect(requests).toHaveLength(1);
  });

  it("stops after a 404 or a 401 and sends no further request", async () => {
    vi.useFakeTimers();
    const { requests } = fixtureFetch(() =>
      jsonResponse({ detail: "Work item not found" }, 404),
    );
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(screen.getByRole("link", { name: "Back to Work" })).toBeInTheDocument();
    await steps(120000);
    expect(requests).toHaveLength(1);
    cleanup();
    resetFactoryReads();
    const denied = fixtureFetch(() => jsonResponse({ detail: "Denied" }, 401));
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    await steps(120000);
    expect(denied.requests).toHaveLength(1);
  });

  it("stops a list after a 422", async () => {
    vi.useFakeTimers();
    const { requests } = fixtureFetch(unprocessable);
    renderRoute(<WorkPage />, "/work?team_id=bad");
    await settle();
    await steps(120000);
    expect(requests).toHaveLength(1);
  });

  it("resumes after a manual refresh that succeeds", async () => {
    vi.useFakeTimers();
    let broken = true;
    const { requests } = fixtureFetch((path) =>
      broken ? unprocessable() : standard(path),
    );
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    await steps(60000);
    expect(requests).toHaveLength(1);
    broken = false;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await settle();
    const reads = requests.length;
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await steps(30000);
    expect(requests.length).toBeGreaterThan(reads);
  });

  it("keeps the 30 s poll as the floor of a retry, backs off to 60 s after a transient error, then resets", async () => {
    vi.useFakeTimers();
    let broken = true;
    const { requests } = fixtureFetch((path) =>
      broken ? jsonResponse({ detail: "Unavailable" }, 503) : standard(path),
    );
    function Observer() {
      const state = useObservation<unknown>("factory/overview");
      return <ReadStatus state={state} />;
    }
    renderRoute(<Observer />);
    await settle();
    expect(screen.getByText("Retrying…")).toBeInTheDocument();
    for (const [wait, total] of [
      [30000, 2],
      [30000, 3],
      [30000, 4],
      [60000, 5],
      [60000, 6],
    ]) {
      await steps(wait - 1);
      expect(requests).toHaveLength(total - 1);
      await steps(1);
      expect(requests).toHaveLength(total);
    }
    broken = false;
    await steps(60000);
    expect(requests).toHaveLength(7);
    expect(screen.queryByText("Retrying…")).not.toBeInTheDocument();
    await steps(30000);
    expect(requests).toHaveLength(8);
  });
});

describe("name filters", () => {
  const withNames = (path: string, query: URLSearchParams) =>
    path === "factory/repositories" && query.get("limit") === "100"
      ? jsonResponse(repositories.normal.response)
      : path === "factory/overview"
        ? jsonResponse(overview.normal.response)
        : jsonResponse(first);
  const sent = (requests: { query: URLSearchParams }[], key: string) =>
    requests.map((r) => r.query.get(key)).filter((v) => v !== null);

  it("filters by team and repository name, with no ID inputs", async () => { // invariant
    const { requests } = fixtureFetch(withNames);
    renderRoute(<WorkPage />, "/work");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.queryByLabelText(/ID/)).not.toBeInTheDocument();
    const team = screen.getByLabelText("Team") as HTMLSelectElement;
    expect([...team.options].map((o) => o.text)).toEqual([
      "All teams",
      "Fixture team 1",
      "Fixture team 2",
    ]);
    const repository = screen.getByLabelText("Repository") as HTMLSelectElement;
    // One repository name in two scopes also shows the team.
    expect([...repository.options].map((o) => o.text)).toEqual([
      "All repositories",
      "fixture/paused",
      "fixture/shared · Fixture team 1",
      "fixture/shared · Fixture team 2",
    ]);
    fireEvent.change(team, { target: { value: "2" } });
    await settle();
    fireEvent.change(repository, { target: { value: "3" } });
    await settle();
    expect(sent(requests, "team_id")).toContain("2");
    expect(sent(requests, "scope_id")).toContain("3");
  });

  it("hides a select that has one option, and shows Reset only while a filter is active", async () => { // invariant
    fixtureFetch((path, query) =>
      path === "factory/repositories" && query.get("limit") === "100"
        ? jsonResponse(repositories.last_page.response)
        : jsonResponse(first),
    );
    renderRoute(<WorkPage />, "/work");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByLabelText("Assigned harness")).toBeInTheDocument();
    expect(screen.queryByLabelText("Team")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Repository")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Reset filters" })).not.toBeInTheDocument();
    cleanup();
    renderRoute(<WorkPage />, "/work?provider=codex-cli");
    await settle();
    expect(screen.getByRole("link", { name: "Reset filters" })).toHaveAttribute("href", "/work");
  });

  for (const value of ["abc", "999", "0", "1e3"]) {
    for (const key of ["team_id", "scope_id"]) {
      it(`keeps the page and sends nothing for an unknown ${key}=${value}`, async () => { // invariant
        const { requests } = fixtureFetch(withNames);
        renderRoute(<WorkPage />, `/work?${key}=${value}`);
        await settle();
        expect(screen.getByRole("status")).toHaveTextContent("was not found");
        expect(screen.getAllByRole("link", { name: "Reset filters" })).toHaveLength(1);
        expect(screen.getAllByText(/Fixture issue/).length).toBeGreaterThan(0);
        expect(sent(requests, key)).toEqual([]);
        cleanup();
        resetFactoryReads();
        const overviewReads = fixtureFetch(withNames);
        renderRoute(<OverviewPage />, `/?${key}=${value}`, "/");
        await settle();
        expect(screen.getByRole("status")).toHaveTextContent("was not found");
        expect(screen.getByRole("link", { name: /Needs attention/ })).toBeInTheDocument();
        expect(sent(overviewReads.requests, key)).toEqual([]);
      });
    }
  }

  it("holds a numeric filter until the names are known", async () => { // invariant
    let release!: (response: Response) => void;
    const { requests } = fixtureFetch((path, query) =>
      path === "factory/repositories" && query.get("limit") === "100"
        ? new Promise((resolve) => {
            release = resolve;
          })
        : jsonResponse(first),
    );
    renderRoute(<WorkPage />, "/work?team_id=999");
    await settle();
    expect(requests).toHaveLength(0);
    await act(async () => release(jsonResponse(repositories.normal.response)));
    await settle();
    expect(sent(requests, "team_id")).toEqual([]);
    expect(requests.length).toBeGreaterThan(0);
  });

  it("reads no team summary while the scope value is unconfirmed", async () => { // invariant
    let release!: (response: Response) => void;
    const presetList = {
      presets: [{ id: 1, name: "Release crew", autonomy_enabled: false, slots: [] }],
    };
    const { requests, optionRequests } = fixtureFetch((path, query) => {
      if (path === "factory/repositories" && query.get("limit") === "100")
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      if (path === "agent-teams/presets") return jsonResponse(presetList);
      if (path.startsWith("agent-teams/presets/"))
        return jsonResponse({ detail: "Unknown scope" }, 404);
      return withNames(path, query);
    });
    renderRoute(<OverviewPage />, "/?scope_id=999", "/");
    await waitFor(() =>
      expect(optionRequests.map((r) => r.path)).toContain("agent-teams/presets"),
    );
    await settle();
    expect(requests.filter((r) => r.path.startsWith("agent-teams/presets/"))).toEqual([]);
    await act(async () => release(jsonResponse(repositories.normal.response)));
    await settle();
    expect(sent(requests, "scope_id")).toEqual([]);
  });

  it("sends a valid-looking value when the names cannot be read, and still drops text", async () => { // invariant
    const { requests } = fixtureFetch((path, query) =>
      path === "factory/repositories" && query.get("limit") === "100"
        ? jsonResponse({ detail: "Unavailable" }, 500)
        : jsonResponse(first),
    );
    renderRoute(<WorkPage />, "/work?team_id=1&scope_id=abc");
    await settle();
    expect(sent(requests, "team_id")).toContain("1");
    expect(sent(requests, "scope_id")).toEqual([]);
  });
});

describe("work item page", () => {
  const itemFor = (response: unknown) => fixtureFetch(() => jsonResponse(response));

  it("shows the default effort limit on Work and on the work detail", async () => { // invariant
    const response = structuredClone(first);
    Object.assign(response.items[0].item, { scope_default_effort_limit_minutes: 75 });
    fixtureFetch((path) => path === "factory/work-items" ? jsonResponse(response) : standard(path));
    renderRoute(<WorkPage />);
    await settle();
    expect(screen.getAllByText("Limit: scope ceiling (no estimate) · 75 min")).toHaveLength(1);
    cleanup();
    resetFactoryReads();

    const detailResponse = structuredClone(detail.completed.response);
    Object.assign(detailResponse.work_item.item, { scope_default_effort_limit_minutes: 75 });
    itemFor(detailResponse);
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(screen.getByText("Limit: scope ceiling (no estimate) · 75 min")).toBeInTheDocument();
  });

  it("shows the accepted estimate, the plan limit and the approximate minutes on Work and on the work detail", async () => { // invariant
    const effort = { approximate_effort_used_minutes: 12, approximate_effort_left_minutes: 38 };
    const used = "Effort: about 12 min used · about 38 min left";
    const response = structuredClone(first);
    Object.assign(response.items[0].item, { plan_estimate_minutes: 40, plan_limit_minutes: 45, ...effort });
    fixtureFetch((path) => path === "factory/work-items" ? jsonResponse(response) : standard(path));
    renderRoute(<WorkPage />);
    await settle();
    expect(screen.getAllByText("Plan estimate: 40 min · plan limit: 45 min")).toHaveLength(1);
    expect(screen.getAllByText(used)).toHaveLength(1);
    cleanup();
    resetFactoryReads();

    const detailResponse = structuredClone(detail.completed.response);
    Object.assign(detailResponse.work_item.item, { plan_estimate_minutes: 40, plan_limit_minutes: 45, ...effort });
    itemFor(detailResponse);
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(screen.getByText("Plan estimate: 40 min · plan limit: 45 min")).toBeInTheDocument();
    expect(screen.getByText(used)).toBeInTheDocument();
  });

  it("shows no plan line without an accepted estimate", async () => { // invariant
    itemFor(detail.completed.response);
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(screen.queryByText(/Plan estimate/)).not.toBeInTheDocument();
  });

  it.each(["list", "detail"])("shows the plan-limit refusal on Work %s", async (view) => { // invariant
    const refusal = {
      code: "plan_estimate_exceeds_limit",
      estimate_minutes: 60.5,
      limit_minutes: 45,
      split_suggestion: "Split the issue into parts estimated at 45 active minutes or less.",
    };
    if (view === "list") {
      const response = structuredClone(first);
      Object.assign(response.items[0].item, { plan_refusal: refusal });
      fixtureFetch((path) => path === "factory/work-items" ? jsonResponse(response) : standard(path));
      renderRoute(<WorkPage />);
    } else {
      const response = structuredClone(detail.completed.response);
      Object.assign(response.work_item.item, { plan_refusal: refusal });
      itemFor(response);
      renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    }
    await settle();
    expect(screen.getByText(refusal.code)).toBeInTheDocument();
    expect(screen.getByText("Estimate up to 60.5 min · plan limit 45 min")).toBeInTheDocument();
    expect(screen.getByText(refusal.split_suggestion)).toBeInTheDocument();
  });

  it("shows a plan at or under its limit, and an older plan over it, with no warning", async () => { // invariant
    for (const [estimate, limit] of [[45, 45], [30, 45], [80, 60]]) {
      const response = structuredClone(detail.completed.response);
      Object.assign(response.work_item.item, { plan_estimate_minutes: estimate, plan_limit_minutes: limit });
      itemFor(response);
      const { unmount } = renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
      await settle();
      const line = screen.getByText(`Plan estimate: ${estimate} min · plan limit: ${limit} min`);
      expect(line).not.toHaveAttribute("role");
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.queryByText(/exceed|warning|near/i)).not.toBeInTheDocument();
      unmount();
    }
  });

  it("links back to Work from a breadcrumb, titles the page with the issue, shows the two update times as separate labels and uses one style for every context link", async () => { // invariant
    itemFor(detail.completed.response);
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    const crumbs = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(within(crumbs).getByRole("link", { name: "Work" })).toHaveAttribute("href", "/work");
    const title = `#${detail.completed.response.work_item.item.issue_number} ${detail.completed.response.work_item.item.issue_title}`;
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(title);
    expect(within(crumbs).getByText(title)).toBeInTheDocument();
    expect(screen.queryByText(/scope ceiling \(no estimate\)/)).not.toBeInTheDocument();

    // The two update times are separate labels.
    const record = screen.getByText(/Synth City record updated:/);
    const observed = screen.getByText(/Details updated:/);
    expect(record).not.toBe(observed);
    expect(record.textContent).not.toMatch(/Details updated/);

    // One style for every context link.
    const links = within(screen.getByRole("navigation", { name: "Work context" })).getAllByRole("link");
    expect(links.length).toBeGreaterThan(3);
    for (const link of links) expect(link.className).toContain("underline");
    expect(screen.queryByRole("link", { name: /Back to Work/ })).not.toBeInTheDocument();
  });

  it("shows a merged item with an outcome, no recovery, and unknowns only in Technical details", async () => { // invariant
    itemFor(detail.merged.response);
    const { container } = renderRoute(<WorkDetailPage />, "/work/4", "/work/:workItemId");
    await settle();
    expect(screen.getByText("Merged", { selector: "strong" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Outcome" })).toBeInTheDocument();
    expect(screen.queryByText("Protected recovery")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry issue|protected revision history/ })).not.toBeInTheDocument();
    const details = container.querySelector("details")!;
    expect(details.querySelector("summary")).toHaveTextContent("Technical details");
    const outside = container.cloneNode(true) as HTMLElement;
    outside.querySelector("details")!.remove();
    expect(outside.textContent).not.toMatch(/unknown|Unconfirmed|raw status|Approver slot/i);
    expect(details.textContent).toContain("Status merged");
  });

  it("keeps recovery for work that is not merged, with no doubled full stop", async () => { // invariant
    const retryable = structuredClone(detail.escalated.response);
    retryable.work_item.actions[0].reason = "Only escalated work can be retried.";
    itemFor(retryable);
    renderRoute(<WorkDetailPage />, "/work/6", "/work/:workItemId");
    await settle();
    expect(screen.getByText("Protected recovery")).toBeInTheDocument();
    expect(screen.getByText(/Only escalated work can be retried\. Retrying may reset/)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("..");
  });

  for (const [id, status, code] of [
    ["abc", 422, "invalid_filter"],
    ["99999", 404, "resource_not_found"],
  ] as const) {
    it(`/work/${id} shows one plain message and a link back, with no ID in the heading`, async () => { // invariant
      fixtureFetch(() => jsonResponse({ detail: { code, message: "Select valid compatible filters." } }, status));
      renderRoute(<WorkDetailPage />, `/work/${id}`, "/work/:workItemId");
      await settle();
      expect(screen.getByRole("alert")).toHaveTextContent("This work item does not exist.");
      expect(document.body.textContent).not.toMatch(/invalid_filter|resource_not_found|compatible filters/);
      expect(screen.getByRole("link", { name: "Back to Work" })).toHaveAttribute("href", "/work");
      expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/^Work item$/);
    });

    it(`/repositories/${id} shows one plain message and a link back, with no ID in the heading`, async () => { // invariant
      fixtureFetch(() => jsonResponse({ detail: { code, message: "Select valid compatible filters." } }, status));
      renderRoute(<RepositoryPage />, `/repositories/${id}`, "/repositories/:scopeId");
      await settle();
      expect(screen.getByRole("alert")).toHaveTextContent("This repository does not exist.");
      expect(document.body.textContent).not.toMatch(/invalid_filter|resource_not_found|compatible filters/);
      expect(screen.getByRole("link", { name: "Back to Repositories" })).toHaveAttribute("href", "/repositories");
      expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/^Repository$/);
    });
  }
});
