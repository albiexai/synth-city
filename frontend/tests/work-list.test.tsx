import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkDetailPage } from "../src/features/factory/pages/WorkDetailPage";
import { WorkPage } from "../src/features/factory/pages/WorkPage";
import { resetFactoryReads } from "../src/features/factory/reads";
import { clearOperatorToken } from "../src/features/agent-teams/operatorAuth";
import type { DependencyBlocker, DependencyInfo } from "../src/types/factory";
import work from "./fixtures/factory/v1-p04/work-items.json";
import workItem from "./fixtures/factory/v1-p04/work-item.json";
import repositories from "./fixtures/factory/v1-p04/repositories.json";
import { fixtureFetch, jsonResponse, renderRoute, settle, visibility } from "./helpers/factory";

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
const finished = work.finished.response;

function serve(page: unknown) {
  return fixtureFetch((path) =>
    path === "factory/repositories"
      ? jsonResponse(repositories.normal.response)
      : jsonResponse(page),
  );
}

describe("compact Work list", () => { // invariant
  it("shows one compact row per item with issue, repository, team, state, owner, PR and age, and uses one plain sentence as the intro", async () => {
    {
      const item = workItem.dispatched.response.work_item;
      serve({ ...first, items: [item, ...first.items.slice(1)] });
      renderRoute(<WorkPage />, "/work");
      await settle();
      const table = document.querySelector("[data-work-table]") as HTMLElement;
      const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
      expect(headers).toEqual(["Issue", "Team", "State", "Owner", "PR", "Updated"]);
      expect(within(table).queryByText(/Record observation|Open details|Stage|Actions/)).not.toBeInTheDocument();
      const row = within(table).getAllByRole("row")[1];
      expect(within(row).getByRole("link", { name: new RegExp(`^#${item.item.issue_number} `) })).toHaveAttribute("href", `/work/${item.item.id}`);
      expect(within(row).getByText(item.repository.display_name)).toBeInTheDocument();
      expect(within(row).getByText(item.team.name)).toBeInTheDocument();
      expect(within(row).getByText("In progress")).toBeInTheDocument();
      expect(within(row).queryByText(/raw status|phase|implementation/i)).not.toBeInTheDocument();
    }
    cleanup()

    {
      serve(first);
      renderRoute(<WorkPage />, "/work");
      await settle();
      expect(screen.getByText("Work across your teams. Open an item to see its history and actions.")).toBeInTheDocument();
      expect(screen.queryByText(/Assigned harness filters describe/)).not.toBeInTheDocument();
      await act(async () => undefined);
    }
  })

  it("shows Waiting for only while the work is not finished", async () => {
    const waitingFinished = structuredClone(finished);
    waitingFinished.items[0].waiting = { actor: "leader", reason_code: "x", summary: "Stale waiting text." };
    serve(waitingFinished);
    renderRoute(<WorkPage />, "/work?category=finished");
    await settle();
    expect(screen.queryByText(/Waiting for|No waiting actor established|Stale waiting text/)).not.toBeInTheDocument();
    cleanup();
    resetFactoryReads();
    serve(first);
    renderRoute(<WorkPage />, "/work");
    await settle();
    const active = first.items[0];
    expect(screen.getByText(`${active.waiting!.actor === "unknown" ? "Not determined" : `Waiting for ${active.waiting!.actor}`}: ${active.waiting!.summary}`)).toBeInTheDocument();
    const noWaiter = structuredClone(first);
    noWaiter.items[0].waiting = null;
    cleanup();
    resetFactoryReads();
    serve(noWaiter);
    renderRoute(<WorkPage />, "/work");
    await settle();
    expect(screen.queryByText(/No waiting actor established/)).not.toBeInTheDocument();
  });

  it("names the recorded security reviewer and omits the label for general reviews", async () => {
    const source = first.items[0];
    const general = { review_kind: "general", reviewer_member_id: 1, reviewer_name: "Verifier 1", verdict: "accepted" };
    const security = { review_kind: "security", reviewer_member_id: 2, reviewer_name: "Verifier 2", verdict: "accepted" };
    serve({ ...first, items: [
      { ...source, review_facts: [general, security] },
      { ...first.items[1], review_facts: [general] },
    ] });
    renderRoute(<WorkPage />, "/work");
    const [, reviewed, generalOnly] = await screen.findAllByRole("row");
    expect(within(reviewed).getByText("Security review accepted by Verifier 2.")).toBeInTheDocument();
    expect(within(generalOnly).queryByText(/security review/i)).not.toBeInTheDocument();
  });

  it("shows the approved-path refusal and who rechecks it", async () => {
    const page = structuredClone(first);
    page.items[0].waiting = {
      actor: "controller",
      reason_code: "initial_paths_base_unreadable",
      summary: "The PR base SHA could not be read. The controller will recheck on its next poll.",
    };
    serve(page);
    renderRoute(<WorkPage />, "/work");
    const reason = await screen.findByText(/The PR base SHA could not be read/);
    expect(reason.textContent).toMatchInlineSnapshot(
      '"Waiting for the controller: The PR base SHA could not be read. The controller will recheck on its next poll."',
    );
  });

  it("shows the age and keeps the exact local time in the hover text", async () => {
    vi.useFakeTimers();
    const aged = structuredClone(first);
    const now = new Date("2026-10-13T12:00:00Z");
    vi.setSystemTime(now);
    aged.items[0].item.updated_at = "2026-10-13T10:00:00Z";
    aged.items[1].item.updated_at = "2026-10-13T11:30:00Z";
    serve(aged);
    renderRoute(<WorkPage />, "/work");
    await settle();
    const hours = screen.getByText("2 h ago").closest("time")!;
    const minutes = screen.getByText("30 min ago").closest("time")!;
    expect(hours).toHaveAttribute("datetime", "2026-10-13T10:00:00Z");
    const exact = new Date("2026-10-13T10:00:00Z").toLocaleString();
    expect(hours.getAttribute("title")).toBe(exact);
    // The exact local time is also text, so one item reads the same on every screen (#533).
    expect(hours.textContent).toContain(exact);
    expect(minutes).toHaveAttribute("datetime", "2026-10-13T11:30:00Z");
  });

  it.each([
    ["a campaign that finished before the upgrade", { in_scope: null, note: "not_recorded" },
      "The backlog of this campaign was not recorded"],
    ["a repository that left the team", { in_scope: null, note: "partial",
      counts: { done: 12, under_way: 0, attention: 0, held_or_queued: 0, not_started: 28, total: 40 } },
      "12 of 40 done, not all repositories are counted"],
    ["a controller that sends no new field", { in_scope: null }, "Campaign total unavailable."],
  ])("words the count of %s", async (_case, facts, words) => {
    serve({ ...first, campaign: { id: 1, selector: "milestone:v4.6", done: 12, ...facts } });
    renderRoute(<WorkPage />, "/work?category=all");
    await settle();
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(screen.queryByText("Campaign total unavailable.") === null).toBe(words !== "Campaign total unavailable.");
  });

  // The shared words are the only campaign total: the list numbers say what they count.
  const unstarted = [1, 2].map((issue_number) => ({ issue_number, title: `Issue ${issue_number}`,
    repository: first.items[0].repository, labels: [], reason: "ready", lanes: [] }));
  const counts = { done: 0, under_way: 0, attention: 0, held_or_queued: 0, not_started: 2, total: 2 };
  it.each([
    ["before the first reading", [], { in_scope: null, note: "reading" }, "Reading the backlog", "0 matching work items"],
    ["with a repository unread", first.items.slice(0, 1), { in_scope: null, note: "partial", counts, not_started: unstarted,
      repositories: [{ scope_id: 2, repository: "o/shared", state: "unread" }] },
    "0 of 2 done, without o/shared", "1 matching work item · 2 not started"],
    ["with every repository read", first.items.slice(0, 2), { in_scope: 40, counts: { ...counts, done: 12, total: 40 } },
      "12 of 40 done", "2 matching work items"],
  ])("gives one campaign total %s", async (_case, items, facts, words, listed) => {
    serve({ ...first, items, total: items.length, has_more: false,
      campaign: { id: 1, selector: "milestone:v4.6", done: 0, ...facts } });
    renderRoute(<WorkPage />, "/work?category=all");
    await settle();
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(screen.getByText(listed)).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/\d+ (items? )?in milestone|tracked Work items match/);
  });

  it("defaults to active work, and Finished and All are one click away", async () => {
    const { requests } = serve(first);
    renderRoute(<WorkPage />, "/work");
    await settle();
    const categories = () => requests.filter((r) => r.path === "factory/work-items").map((r) => r.query.get("category"));
    expect(categories()).toEqual(["open"]);
    const chips = within(screen.getByRole("group", { name: "Category" }));
    expect(chips.getByRole("button", { name: "Active" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("link", { name: "Reset filters" })).not.toBeInTheDocument();
    fireEvent.click(chips.getByRole("button", { name: "Finished" }));
    await settle();
    expect(categories().at(-1)).toBe("finished");
    expect(chips.getByRole("button", { name: "Finished" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(chips.getByRole("button", { name: "All" }));
    await settle();
    expect(categories().at(-1)).toBe("all");
    fireEvent.click(chips.getByRole("button", { name: "Active" }));
    await settle();
    expect(categories().at(-1)).toBe("open");
    expect(screen.queryByRole("link", { name: "Reset filters" })).not.toBeInTheDocument();
  });

  it("keeps a link that names one category and shows it as a chip", async () => {
    const { requests } = serve(first);
    renderRoute(<WorkPage />, "/work?category=attention");
    await settle();
    expect(requests.find((r) => r.path === "factory/work-items")!.query.get("category")).toBe("attention");
    const chips = within(screen.getByRole("group", { name: "Category" }));
    expect(chips.getByRole("button", { name: "Needs attention" })).toHaveAttribute("aria-pressed", "true");
    expect(chips.getByRole("button", { name: "Active" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("link", { name: "Reset filters" })).toHaveAttribute("href", "/work");
  });

  it("keeps the owner and other filters in the URL and shows the ranked queue", async () => {
    const repo = repositories.normal.response.repositories[0];
    const queued = work.queued.response.items[0];
    const { requests } = fixtureFetch((path) => {
      if (path === "factory/repositories") return jsonResponse(repositories.normal.response);
      if (path === "agent-teams/presets") return jsonResponse({ presets: [
        { ...repo.team, slots: [{ id: 23, display_name: "Avery", role: "Builder" }] },
      ] });
      return jsonResponse({ ...first, items: [
        { ...queued, owner_queue_position: 1 },
        { ...queued, item: { ...queued.item, id: 900, issue_number: 900 }, owner_queue_position: 3 },
      ] });
    });
    const initial = `team_id=${repo.team.id}&scope_id=${repo.scope_id}&provider=codex-cli`;
    renderRoute(<WorkPage />, `/work?${initial}`);
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Owner" }), { target: { value: "23" } });
    fireEvent.click(screen.getByRole("button", { name: "Queued" }));
    await settle();
    const query = requests.filter((r) => r.path === "factory/work-items").at(-1)!.query;
    expect(Object.fromEntries(query)).toEqual({
      team_id: String(repo.team.id), scope_id: String(repo.scope_id), provider: "codex-cli",
      owner_slot_id: "23", category: "queued",
    });
    cleanup();
    resetFactoryReads();
    renderRoute(<WorkPage />, `/work?${query}`);
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("combobox", { name: "Owner" })).toHaveValue("23");
    expect(screen.getByRole("option", { name: "Avery · Builder" })).toBeInTheDocument();
    expect(screen.getByText(/Expected order, recomputed on each poll/)).toBeInTheDocument();
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
    for (const [index, label] of ["next", "3rd"].entries()) {
      const cells = within(rows[index]).getAllByRole("cell");
      expect(within(cells[0]).getByText(queued.repository.display_name)).toBeInTheDocument();
      expect(within(cells[2]).getByText(label, { exact: true })).toBeInTheDocument();
    }
  });
});

// #2710: the texts are those of the API. The page adds links, an icon and the way to the other blockers.
describe("why work waits", () => { // invariant
  const url = (number: number, repository = "fixture/paused") => `https://github.com/${repository}/issues/${number}`;
  const blocker = (number: number, reason = "blocked", text = `Waiting for #${number}`): DependencyBlocker =>
    ({ repository: "fixture/paused", number, title: `Title ${number}`, url: url(number), reason, text, hidden: false });
  const hidden: DependencyBlocker = { reason: "blocked", text: "Waiting for an issue in another repository", hidden: true };
  const info = (blockers: DependencyBlocker[], over: Partial<DependencyInfo> = {}): DependencyInfo =>
    ({ state: "held", reason: blockers[0]?.reason ?? "blocked", text: blockers[0]?.text ?? "", blockers, read_at: null, ...over });
  const cycle = { text: "#132 and #9 wait for each other", hidden: false,
    issues: [132, 9].map((number) => ({ repository: "fixture/paused", number, url: url(number) })) };
  const item = (dependencies?: DependencyInfo) => ({ ...first.items[0], category: "queued", dependencies, waiting:
    { actor: "unknown", reason_code: "dependency_hold", summary: dependencies?.text ?? "Waiting for #9", name: null } });
  const issue = (dependencies?: DependencyInfo, reason = "ready") => ({ issue_number: 7, title: "Not started yet",
    repository: first.items[0].repository.github, labels: [], lanes: [], reason, dependencies });

  async function open(items: unknown[], notStarted: unknown[] = []) {
    serve({ ...first, items, total: items.length, has_more: false,
      campaign: { id: 1, selector: "milestone:v4.7", in_scope: 9, done: 0, not_started: notStarted } });
    renderRoute(<WorkPage />, "/work");
    await settle();
  }
  const state = () => within(screen.getAllByRole("row")[1]).getAllByRole("cell")[2];
  const issues = () => within(screen.getByRole("region", { name: "Not started" })).getByRole("listitem");
  const links = (element: HTMLElement) =>
    within(element).queryAllByRole("link").map((link) => [link.textContent, link.getAttribute("href")]);

  it.each<[string, DependencyInfo, string, [string, string][]]>([
    ["open work", info([blocker(9)]), "Waiting for #9", [["#9", url(9)]]],
    ["two open issues", info([blocker(9), blocker(12)]), "Waiting for #9 and #12", [["#9", url(9)], ["#12", url(12)]]],
    ["an issue of another repository", info([{ ...blocker(9), repository: "o/api", url: url(9, "o/api"), text: "Waiting for o/api#9" }]),
      "Waiting for o/api#9", [["o/api#9", url(9, "o/api")]]],
    ["a cancelled blocker", info([blocker(9, "blocker_cancelled", "#9 was cancelled. Remove or replace the link")]),
      "#9 was cancelled. Remove or replace the link", [["#9", url(9)]]],
    ["a reopened blocker", info([blocker(9, "blocker_reopened", "#9 was reopened")]), "#9 was reopened", [["#9", url(9)]]],
    ["a merge that is not in the base", info([blocker(9, "merge_not_in_base", "#9 is merged, but not in main")]),
      "#9 is merged, but not in main", [["#9", url(9)]]],
    ["a renamed repository", info([blocker(9, "repository_unresolved",
      "The repository of #9 was renamed or moved, and its records cannot be matched yet")]),
      "The repository of #9 was renamed or moved, and its records cannot be matched yet", [["#9", url(9)]]],
    ["a blocker that its text does not name", info([blocker(9, "blocker_unknown", "Blocked by an issue that cannot be read")]),
      "Blocked by an issue that cannot be read: fixture/paused#9", [["fixture/paused#9", url(9)]]],
    ["a cycle", info([blocker(9)], { reason: "cycle", text: cycle.text, cycle }),
      "#132 and #9 wait for each other", [["#132", url(132)], ["#9", url(9)]]],
    ["links that were not read", info([], { reason: "links_unread", text: "Links not read" }), "Links not read", []],
    ["a hidden blocker", info([hidden]), "Waiting for an issue in another repository", []],
    ["a missing label", info([], { state: "action", reason: "label_missing", text: "#7 has no ready label and #1 waits for it" }),
      "#7 has no ready label and #1 waits for it", []],
    ["a finished dependency", info([], { state: "action", reason: "dependency_done", text: "#9 is done. This item can be retried" }),
      "#9 is done. This item can be retried", []],
    ["a link after the start", info([blocker(9, "blocked", "Started before #9 was linked")], { state: "warning" }),
      "Started before #9 was linked", [["#9", url(9)]]],
  ])("names %s for an item and for an issue without one", async (_case, dependencies, text, expected) => {
    await open([item(dependencies)], [issue(dependencies, "dispatch_label_missing")]);
    for (const element of [state(), issues()]) {
      const reason = element.querySelector<HTMLElement>("[data-dependency-reason]")!;
      expect(reason.textContent).toBe(text);
      expect(reason.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
      expect(links(reason)).toEqual(expected);
    }
    const reason = state().querySelector("[data-dependency-reason]")!.textContent!;
    expect(state().textContent!.replace(reason, "")).not.toContain(dependencies.text); // said once
    expect(issues()).toHaveTextContent("Not ready (missing dispatch label)");
  });

  it("opens the other blockers of a not-started issue in place, and the details page lists all of them", async () => {
    const many = info([hidden, ...[9, 12, 14].map((number) => blocker(number))]);
    await open([item(many)], [issue(many)]);
    expect(issues()).not.toHaveTextContent(/Ready for intake/); // it is held
    const more = within(issues()).getByRole("button", { name: "2 more" });
    expect(more.parentElement).toHaveTextContent("Waiting for #9, #12 and 2 more");
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(issues()).not.toHaveTextContent("Title 14");
    fireEvent.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    const rest = within(document.getElementById(more.getAttribute("aria-controls")!)!).getAllByRole("listitem");
    expect(rest.map((row) => row.textContent)).toEqual(["Waiting for #14 Title 14", hidden.text]);
    expect(links(rest[1])).toEqual([]);
    cleanup();
    resetFactoryReads();

    fixtureFetch((path) => jsonResponse(path === "factory/work-items/132"
      ? { ...workItem.dispatched.response, work_item: item(many) } : {}));
    renderRoute(<WorkDetailPage />, "/work/132", "/work/:workItemId");
    await settle();
    const list = screen.getByRole("list", { name: "All blockers" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(4);
    expect(screen.getAllByText(hidden.text, { exact: false })).toHaveLength(1); // no second waiting sentence
    expect(screen.queryByRole("button", { name: "2 more" })).not.toBeInTheDocument();
  });

  // Unread is not none: the filter reads the live campaign first, then its issues.
  const repo = repositories.normal.response.repositories[0];
  const live = { campaigns: [{ id: 51, team: repo.team, selector: "milestone:v4.7" }], has_more: false };
  const withIssue = { ...work.empty.response, campaign: { id: 51, selector: "milestone:v4.7", in_scope: 1, done: 0, not_started: [issue()] } };
  // An answer can be incomplete too: before the first reading, and with one repository unread.
  const incomplete = (not_started?: unknown[]) => ({ ...withIssue, campaign: { ...withIssue.campaign, in_scope: null, not_started } });
  async function filtered(answer: (path: string) => Response | Promise<Response> | null, items: unknown[] = [], scope = "&campaign_id=all") {
    fixtureFetch((path, query) => {
      if (path === "factory/repositories") return jsonResponse(repositories.normal.response);
      const special = path === "factory/campaigns" || query.has("campaign_id") ? answer(path) : null;
      return special ?? jsonResponse(path === "factory/campaigns" ? live : query.has("campaign_id")
        ? withIssue : { ...work.empty.response, items, total: items.length });
    });
    renderRoute(<WorkPage />, `/work?team_id=${repo.team.id}${scope}&category=all&dependency=true`);
    await settle();
  }

  it.each([
    ["factory/campaigns", "is slow", 0], ["factory/campaigns", "failed", 0], ["factory/campaigns", "failed", 1],
    ["factory/work-items", "is slow", 0], ["factory/work-items", "failed", 0], ["factory/work-items", "failed", 1],
    ["factory/work-items", "is not read", 0], ["factory/work-items", "is partly read", 0], ["factory/work-items", "is partly read", 1],
  ])("says that issues are missing while %s %s beside %i items, and recovers", async (path, state, known) => {
    vi.useFakeTimers();
    let release = () => {};
    const slow = new Promise<void>((resolve) => { release = resolve; });
    let recovered = false;
    await filtered((read) => read !== path || recovered ? null : state === "failed"
      ? jsonResponse({ detail: "No answer" }, 503) : state.endsWith("read")
      ? jsonResponse(incomplete(state === "is not read" ? undefined : [issue()].slice(0, known)))
      : slow.then(() => jsonResponse(path === "factory/campaigns" ? live : withIssue)), first.items.slice(0, known));
    expect(screen.queryAllByRole("table")).toHaveLength(known);
    const items = known ? "1 item" : "0 items";
    expect(screen.getByText(new RegExp(`^${items}, all time${state === "is partly read" && known ? " · 1 not started" : ""} · not-started issues may be missing`))).toBeInTheDocument();
    expect(screen.queryByText(/No work matches/)).not.toBeInTheDocument();
    expect(screen.queryAllByRole("alert")).toHaveLength(state === "failed" ? 1 : 0);
    recovered = true;
    release();
    if (state !== "is slow") await act(() => vi.advanceTimersByTimeAsync(60_000)); // the next read
    await settle();
    expect(screen.getByText(new RegExp(`^${items}, all time · 1 not started`))).toBeInTheDocument();
  });

  it.each([["", 0], ["&provider=codex", 1]])("says it in the view of the campaign too, not with a harness (%s)", async (harness, empty) => {
    await filtered(() => jsonResponse(incomplete()), [], `&campaign_id=51${harness}`);
    expect(screen.getByText(`0 items in milestone:v4.7${empty ? "" : " · not-started issues may be missing"}`)).toBeInTheDocument();
    expect(screen.queryAllByText(/No work matches/)).toHaveLength(empty);
  });

  it.each([
    ["no campaign is live", { campaigns: [], has_more: false }],
    ["its campaign has no such issue", { ...work.empty.response, campaign: { id: 51, selector: "milestone:v4.7", in_scope: 1, done: 1, not_started: [] } }],
  ])("calls the filtered list empty when %s", async (_case, body) => {
    await filtered((path) => (path === "factory/campaigns") === ("campaigns" in body) ? jsonResponse(body) : null);
    expect(screen.getByText(/^0 items, all time$/)).toBeInTheDocument();
    expect(screen.getByText(/No work matches/)).toBeInTheDocument();
  });

  it("shows today's page when the controller sends no dependencies", async () => {
    await open([{ ...item(), waiting: { actor: "leader", reason_code: "x", summary: "Approve the plan." } }], [issue()]);
    expect(document.querySelector("[data-dependency-reason]")).toBeNull();
    expect(state()).toHaveTextContent("Waiting for Leader: Approve the plan.");
    expect(issues()).toHaveTextContent("Ready for intake");
  });
});
