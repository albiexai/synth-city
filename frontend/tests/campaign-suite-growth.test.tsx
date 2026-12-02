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
const REPOSITORIES = [{ scope_id: 21, github: { owner: "acme", name: "docs-site" }, team: { id: 2, name: "docs" } }];
const render4a = (suite_growth: unknown) => {
  fixtureFetch((path) => (path === "factory/repositories" ? jsonResponse({ repositories: REPOSITORIES, has_more: false }) : jsonResponse({})));
  const ci = { ...page.snapshot.ci, suite_growth } as unknown as SnapshotCI;
  render(<MemoryRouter><CampaignCIDetail ci={ci} /></MemoryRouter>);
  return screen.getByRole("region", { name: "Test growth" });
};

beforeEach(() => resetFactoryReads());
afterEach(() => { cleanup(); resetFactoryReads(); });

describe("the test growth of the CI page", () => {
  it.each([
    ["Synth City", growth.synth_city, "albiexai/synth-city", "4,360 → 5,677 test definitions", "counted from source", "4,570 → 5,945", "pull/1560"],
    ["a C/C++ project", growth.cpp, "acme/robot-native", "1,800 → 2,140 test cases", "from test reports", "1,800 → 2,140", "pull/88"],
  ])("shows each suite's size from start to end with its source, the campaign total, the bands and the five largest PRs: %s", (_name, body, repo, size, source, total, top) => {
    const section = render4a(body);
    const repository = within(section).getByRole("group", { name: repo });
    expect(repository).toHaveTextContent(size);
    expect(repository).toHaveTextContent(source);
    expect(within(section).getByRole("group", { name: /Campaign total/ })).toHaveTextContent(total);
    expect(within(repository).getAllByRole("list", { name: /Largest pull requests/ }).some((list) => list.querySelector(`a[href$="${top}"]`))).toBe(true);
    expect(repository).toHaveTextContent(/6–20/);
    expect(section).not.toHaveTextContent("Suites not configured");
  });

  it("says an unconfigured repository has no suites, links to its settings and shows no figures for it", async () => {
    const section = render4a(growth.mixed);
    const repository = within(section).getByRole("group", { name: "acme/docs-site" });
    expect(repository).toHaveTextContent("Suites not configured");
    expect(await within(repository).findByRole("link", { name: /scope settings/ })).toHaveAttribute("href", "/repositories/21");
    expect(repository).not.toHaveTextContent(/\d/);
  });
});
