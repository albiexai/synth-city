import { MemoryRouter } from "react-router-dom";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { CampaignCIDetail } from "../src/features/factory/components/campaign/CampaignCI";
import { resetFactoryReads } from "../src/features/factory/reads";
import type { SnapshotCI, SnapshotReviews } from "../src/types/factory";
import page from "./fixtures/campaign/v44-campaign-page.json";
import growth from "./fixtures/campaign/suite-growth.json";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

// #1860 (#1580 part 4a): the CI page shows how much each repository's test suites grew, with the source of each figure.
// Unknown is never zero. The fixtures: Synth City (backend 4,360 -> 5,677 definitions) and a C/C++ project that has no
// Synth City-specific setting.
const row = (scope_id: number, team: number) => ({ scope_id, github: { owner: "acme", name: "docs-site" }, team: { id: team, name: `team ${team}` } });
const other = { scope_id: 5, github: { owner: "acme", name: "other" }, team: { id: 1, name: "team 1" } };
type Scope = ReturnType<typeof row>;
const render4a = (suite_growth: unknown, pages: Record<string, { repositories: Scope[]; next_cursor: string | null }> = { "": { repositories: [row(21, 2)], next_cursor: null } }, team: number | null = 2,
  extra: { version?: number | null; reviews?: SnapshotReviews | null } = {}) => {
  fixtureFetch((path, query) => {
    if (path !== "factory/repositories") return jsonResponse({});
    const page = pages[query.get("cursor") ?? ""];
    // Like the server: only the rows of the requested team.
    const rows = page.repositories.filter((scope) => String(scope.team.id) === query.get("team_id"));
    return jsonResponse({ repositories: rows, next_cursor: page.next_cursor, has_more: page.next_cursor !== null });
  });
  const ci = { ...page.snapshot.ci, suite_growth } as unknown as SnapshotCI;
  render(<MemoryRouter><CampaignCIDetail ci={ci} team={team} version={extra.version} reviews={extra.reviews} /></MemoryRouter>);
  return screen.getByRole("region", { name: "Test growth" });
};

beforeEach(() => resetFactoryReads());
afterEach(() => { cleanup(); resetFactoryReads(); });

describe("the test growth of the CI page", () => {
  it.each([
    ["Synth City", growth.synth_city, "albiexai/synth-city", "4,360 → 5,677 test definitions", "counted from source", "5,760 → 7,422",
      [["1423", "1422", "1421", "1420", "1419"]]],
    ["a C/C++ project", growth.cpp, "acme/robot-native", "1,800 → 2,140 test cases", "from test reports", "1,800 → 2,140", [["65", "64", "63", "62"]]],
  ])("shows each suite's size from start to end with its source, the repository and campaign totals, the bands and the largest PRs: %s", (_name, body, repo, size, source, total, tops) => {
    const section = render4a(body);
    const repository = within(section).getByRole("group", { name: repo });
    expect(repository).toHaveTextContent(size);
    expect(repository).toHaveTextContent(source);
    expect(within(section).getByRole("group", { name: "Campaign total" })).toHaveTextContent(total);
    expect(within(repository).getByRole("group", { name: "Repository total" })).toHaveTextContent(total);
    const lists = within(repository).getAllByRole("list", { name: /Largest pull requests/ });
    expect(lists.map((list) => [...list.querySelectorAll("a")].map((link) => link.getAttribute("href")!.split("/").pop()))).toEqual(tops);
    expect(repository).toHaveTextContent(/6–20/);
    expect(section).not.toHaveTextContent("Suites not configured");
  });

  it("marks a total that only some suites measured as partial and says how many are unknown (#2113)", () => {
    const size = [
      { unit: "test_cases", start: 1425, end: 1391, change: -34, change_percent: -34 / 14.25, known_suites: 1, expected_suites: 5 },
      { unit: "test_definitions", start: 261, end: 261, change: 0, change_percent: 0, known_suites: 1, expected_suites: 5 },
    ];
    const section = render4a({ ...growth.synth_city, size, repositories: [{ ...growth.synth_city.repositories[0], size }] });
    const repository = within(section).getByRole("group", { name: "albiexai/synth-city" });
    for (const total of [within(section).getByRole("group", { name: "Campaign total" }), within(repository).getByRole("group", { name: "Repository total" })]) {
      expect(total).toHaveTextContent("1,425 → 1,391 test cases (−34, −2.4%)");
      expect(within(total).getAllByText("partial: 1 of 5 suites known, change unknown for 4")).toHaveLength(2);
      expect(total).not.toHaveTextContent(/\d suites known(?!, change unknown)/);
    }
  });

  it("shows the known end of a suite whose other end is unknown, with its source", () => {
    const repository = within(render4a(growth.partial)).getByRole("group", { name: "albiexai/partial" });
    expect(repository).toHaveTextContent("Start 4,360 test definitions");
    expect(repository).toHaveTextContent("counted from source");
    expect(repository).toHaveTextContent("End Unknown");
    expect(repository).not.toHaveTextContent("4,360 →");
  });

  it.each([
    ["the campaign's team has it among other teams' scopes", { "": { repositories: [row(99, 3), other, row(21, 2)], next_cursor: null } }, 2, "/repositories/21"],
    ["a later page has it", { "": { repositories: [other], next_cursor: "c2" }, c2: { repositories: [row(22, 2)], next_cursor: null } }, 2, "/repositories/22"],
    ["only another team has it", { "": { repositories: [row(99, 3)], next_cursor: null } }, 2, null],
    ["the campaign has no team", { "": { repositories: [row(21, 2)], next_cursor: null } }, null, null],
  ])("links an unconfigured repository to the scope settings of the campaign's team only: %s", async (_name, pages, team, href) => {
    const repository = within(render4a(growth.mixed, pages, team)).getByRole("group", { name: "acme/docs-site" });
    expect(repository).toHaveTextContent("Suites not configured");
    if (href) expect(await within(repository).findByRole("link", { name: /scope settings/ })).toHaveAttribute("href", href);
    else {
      expect(await within(repository).findByText(/no scope for this repository|team is not known here/i)).toBeInTheDocument();
      expect(within(repository).queryByRole("link")).toBeNull();
    }
    expect(repository).not.toHaveTextContent(/\d/);
  });

  // #1889 (#1580 part 4b-i): the CI time of each suite, the value line and the recompute marker.
  const rounds = (median: number | null, unknown = 0) => ({ overall: { items: 40, unknown_items: unknown, rounds: { "0": 20, "1": 12, "2": 6, "3+": 2 }, median_rounds: median, first_pass_accepted: 20,
    first_pass_rate: 0.5, causes: [] }, by_size: [], coverage: "full", unknown_reasons: [] }) as SnapshotReviews;

  it("shows each suite's CI time in the first and the last two days with the number of runs, and Unknown when no run had tests", () => {
    const repository = within(render4a(growth.synth_city)).getByRole("group", { name: "albiexai/synth-city" });
    const [backend, , e2e] = within(repository).getAllByRole("listitem").filter((item) => item.querySelector("h5"));
    expect(backend).toHaveTextContent("CI time in minutes, first two days → last two days, from the suite job's runs: median 9.2 → 12.6 · p85 10.0 → 14.0 · measured runs 20 → 18");
    expect(e2e).toHaveTextContent("CI time in minutes, first two days → last two days, from the suite job's runs: median 7.0 → Unknown · p85 8.0 → Unknown · measured runs 12 → 0 (3 unknown)");
    expect(repository).toHaveTextContent("Only runs with at least one test count");
  });

  it.each([
    ["with review rounds", rounds(1), "median 1 review round per item \\(40 items measured\\)"],
    ["with review rounds and 5 unknown items", rounds(1, 5), "median 1 review round per item \\(40 items measured, 5 unknown\\)"],
    ["without review rounds", null, "review rounds per item: Unknown"],
  ])("shows net tests per 100 changed lines beside the review rounds, %s", (_name, reviews, text) => {
    const section = render4a(growth.synth_city, undefined, 2, { reviews });
    const value = within(section).getByRole("group", { name: "Growth against value" });
    expect(value).toHaveTextContent("11.8 net test definitions per 100 changed lines (from 124 of 124 merged pull requests)");
    expect(value).toHaveTextContent(new RegExp(text, "i"));
  });

  it.each([
    [1, "Measured when the snapshot was frozen (version 1)."],
    [3, "From the Director's recomputation (version 3)."],
    [undefined, null],
  ])("says whether the figures come from a freeze or a recomputation: version %s", (version, text) => {
    const section = render4a(growth.synth_city, undefined, 2, { version });
    const marker = within(section).queryByTestId("suite-growth-source");
    if (text) expect(marker).toHaveTextContent(text);
    else expect(marker).toBeNull();
  });

  it("renders a snapshot from before the runtime fields as before: sizes, no CI time line", () => {
    const old = structuredClone(growth.synth_city);
    for (const suite of old.repositories[0].suites as Record<string, unknown>[]) { delete suite.first_two_days; delete suite.last_two_days; }
    for (const summary of [...old.pulls, ...old.repositories[0].pulls] as Record<string, unknown>[]) { delete summary.net_tests_per_100_lines; delete summary.pulls_with_changed_lines; }
    const repository = within(render4a(old)).getByRole("group", { name: "albiexai/synth-city" });
    expect(repository).toHaveTextContent("4,360 → 5,677 test definitions");
    expect(repository).not.toHaveTextContent("CI time");
    expect(screen.queryByRole("group", { name: "Growth against value" })).toBeNull();
  });
});
