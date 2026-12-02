import { MemoryRouter } from "react-router-dom";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { CampaignCIDetail } from "../src/features/factory/components/campaign/CampaignCI";
import { resetFactoryReads } from "../src/features/factory/reads";
import type { SnapshotCI } from "../src/types/factory";
import page from "./fixtures/campaign/v44-campaign-page.json";
import growth from "./fixtures/campaign/suite-growth.json";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

// #1860 (#1580 part 4a): the CI page shows how much each repository's test suites grew, with the source of each figure.
// Unknown is never zero. The fixtures: Synth City (backend 4,360 -> 5,677 definitions) and a C/C++ project that has no
// Synth City-specific setting.
const row = (scope_id: number, team: number) => ({ scope_id, github: { owner: "acme", name: "docs-site" }, team: { id: team, name: `team ${team}` } });
const other = { scope_id: 5, github: { owner: "acme", name: "other" }, team: { id: 1, name: "team 1" } };
type Scope = ReturnType<typeof row>;
const render4a = (suite_growth: unknown, pages: Record<string, { repositories: Scope[]; next_cursor: string | null }> = { "": { repositories: [row(21, 2)], next_cursor: null } }, team: number | null = 2) => {
  fixtureFetch((path, query) => {
    if (path !== "factory/repositories") return jsonResponse({});
    const page = pages[query.get("cursor") ?? ""];
    // Like the server: only the rows of the requested team.
    const rows = page.repositories.filter((scope) => String(scope.team.id) === query.get("team_id"));
    return jsonResponse({ repositories: rows, next_cursor: page.next_cursor, has_more: page.next_cursor !== null });
  });
  const ci = { ...page.snapshot.ci, suite_growth } as unknown as SnapshotCI;
  render(<MemoryRouter><CampaignCIDetail ci={ci} team={team} /></MemoryRouter>);
  return screen.getByRole("region", { name: "Test growth" });
};

beforeEach(() => resetFactoryReads());
afterEach(() => { cleanup(); resetFactoryReads(); });

describe("the test growth of the CI page", () => {
  it.each([
    ["Synth City", growth.synth_city, "albiexai/synth-city", "4,360 → 5,677 test definitions", "counted from source", "4,570 → 5,945",
      [["1301", "1302", "1303"], ["1560", "1432", "1511", "1390", "1477"]]],
    ["a C/C++ project", growth.cpp, "acme/robot-native", "1,800 → 2,140 test cases", "from test reports", "1,800 → 2,140", [["88", "71"], ["95"]]],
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

  it("shows the known end of a suite whose other end is unknown, with its source", () => {
    const repository = within(render4a(growth.partial)).getByRole("group", { name: "albiexai/partial" });
    expect(repository).toHaveTextContent("Start 4,360 test definitions");
    expect(repository).toHaveTextContent("counted from source");
    expect(repository).toHaveTextContent("End Unknown");
    expect(repository).not.toHaveTextContent("→");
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
});
