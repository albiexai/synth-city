import { MemoryRouter } from "react-router-dom";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { CampaignFlow } from "../src/features/factory/components/campaign/CampaignFlow";
import { CampaignTiles } from "../src/features/factory/components/campaign/CampaignTiles";
import type { CampaignSnapshot } from "../src/types/factory";
import page from "./fixtures/campaign/v44-campaign-page.json";
import growth from "./fixtures/campaign/suite-growth.json";

afterEach(cleanup);

// #1924 (#1580 part 4b-ii): the headline CI tile and the daily trend. Every figure comes from the snapshot's suite growth.
// Unknown is never zero. A snapshot without suite growth shows neither.
const withGrowth = (suite_growth?: unknown) => ({
  ...page.snapshot, ci: { ...page.snapshot.ci, ...(suite_growth === undefined ? {} : { suite_growth }) },
}) as unknown as CampaignSnapshot;

// Fixtures built from the backend's own output: Synth City (one unit, counted from source), a C/C++ project (test reports), and variants.
const synth = growth.synth_city;
const cpp = growth.cpp.repositories[0];
const twoUnits = { ...synth, repositories: [...synth.repositories, cpp],
  size: [growth.cpp.size[0], synth.size[1]], daily: growth.two_units_daily, expected_repositories: 2, repositories_with_counts: 2 };
// A repository whose suite list is empty for a reason other than "nothing configured": its suites are unknown, not absent.
const lost = (reason: string) => ({ ...cpp, repository: "acme/lost", suites: [], size: [], pulls: [], daily: [], unknown_reasons: [reason] });
const unreadable = (reason: string) => ({ ...synth, repositories: [lost(reason)], size: [], daily: synth.daily.map((day) => ({ ...day, size: [],
  slowest_required_suite: null, known_required_suites: 0, expected_required_suites: 0 })) });
const beside = (reason: string) => ({ ...synth, repositories: [...synth.repositories, lost(reason)], expected_repositories: 2, repositories_with_counts: 1 });
// A suite whose start came from check output and that has no end: the backend leaves it out of the change.
const extra = { name: "extra", workflow: "CI", job: "extra", required: false, start: { value: 100, unit: "test_definitions", source: "check_output", sha: "x" },
  end: null, change: null, change_percent: null, first_two_days: undefined, last_two_days: undefined };
const excluded = { ...synth, repositories: [{ ...synth.repositories[0], suites: [...synth.repositories[0].suites, extra] }] };
// 27 Nov counted from check output in the repository's own daily record, though the campaign endpoints are counted from source.
const checked = { ...synth, repositories: [{ ...synth.repositories[0], daily: synth.repositories[0].daily.map((day, index) => index !== 1 ? day
  : { ...day, suite_counts: Object.fromEntries(Object.entries(day.suite_counts).map(([name, count]) => [name, { ...count, source: "check_output" }])) }) }] };
const noRecords = { ...synth, repositories: synth.repositories.map((row) => ({ ...row, daily: [] })) };

describe("the headline CI tile", () => {
  it.each([
    ["Synth City", synth, ["+1,662 (+28.9%)", "test definitions", "counted from source", "backend (pytest)", "9.2 → 12.6 min", "timed for 1 of 2 required suites",
      "median CI time of job runs, first two days → last two days"], []],
    ["a C/C++ project with no required suite", growth.cpp, ["+340 (+18.9%)", "test cases", "from test reports", "no required suite"], []],
    ["two units in two repositories", twoUnits, ["+340 (+18.9%) test cases", "from test reports", "+1,662 (+28.9%) test definitions", "counted from source"], []],
    ["two repositories, one measured", growth.mixed, ["+1,662 (+28.9%)", "1 of 2 repositories measured"], []],
    ["a repository with no end count", growth.partial, ["Unknown"], [/[+−]\d/]],
    ["a repository whose evidence is unavailable", unreadable("repository_suite_evidence_unavailable"), ["Unknown", "1 repository could not be read"], ["no required suite"]],
    ["a repository whose configuration is unreadable", unreadable("suite_configuration_unreadable"), ["Unknown", "1 repository could not be read"], ["no required suite"]],
    ["a repository past the campaign observation limit", unreadable("campaign_observation_limit"), ["Unknown", "1 repository could not be read"], ["no required suite"]],
    ["an unreadable repository beside a measured one", beside("campaign_observation_limit"), ["backend (pytest) 9.2 → 12.6 min (slowest observed)", "1 repository could not be read"], ["no required suite"]],
    ["a suite that the change leaves out", excluded, ["+1,662 (+28.9%) test definitions", "counted from source"], ["from check output"]],
    ["an older snapshot without suite growth", undefined, [], []],
  ])("shows the tests change and the slowest required suite with the sources of the figures, and Unknown when it is not recorded; an older snapshot shows no tile: %s", (_name, body, parts, absent) => {
    render(<MemoryRouter><CampaignTiles snapshot={withGrowth(body)} /></MemoryRouter>);
    const headline = within(screen.getByRole("group", { name: "Headline" }));
    if (body === undefined) {
      expect(screen.queryByRole("group", { name: /^Tests:/ })).not.toBeInTheDocument();
      for (const label of [/^Merged against scope:/, /^Item time, dispatch to merge:/, /^Cost so far/, /^Hand merges:/, /^Waits on a decision:/]) {
        expect(headline.getByRole("group", { name: label })).not.toHaveClass("xl:row-span-2");
      }
      expect(screen.getByRole("group", { name: "Headline" })).toHaveClass("xl:grid-cols-5");
      return;
    }
    const tile = screen.getByRole("group", { name: /^Tests:/ });
    for (const part of parts) expect(tile).toHaveTextContent(part);
    for (const part of absent) expect(tile).not.toHaveTextContent(part);
    expect(tile).toHaveClass("xl:col-span-2");
    expect(screen.getByRole("group", { name: /^Merged against scope:/ })).toHaveClass("xl:row-span-2");
  });
});

describe("the CI trend note on a short campaign", () => {
  const tests = (started_at: string, as_of: string) => {
    render(<MemoryRouter><CampaignTiles snapshot={{ ...withGrowth(synth), started_at, as_of } as CampaignSnapshot} /></MemoryRouter>);
    return screen.getByRole("group", { name: /^Tests:/ });
  };

  it.each([
    ["one day", "2026-11-27T08:00:00", "2026-11-28T08:00:00", true],
    ["exactly two days", "2026-11-27T08:00:00", "2026-11-29T08:00:00", true],
    ["two days and one second", "2026-11-27T08:00:00", "2026-11-29T08:00:01", false],
  ])("for a campaign of %s, says the first and last two days are the same period, or keeps the trend note", (_name, started, asOf, same) => {
    const tile = tests(started, asOf);
    if (same) {
      expect(tile).toHaveTextContent("The campaign ran two days or less, so the first and last two days are the same period.");
      expect(tile).not.toHaveTextContent("median CI time of job runs, first two days → last two days");
    } else {
      expect(tile).toHaveTextContent("median CI time of job runs, first two days → last two days");
      expect(tile).not.toHaveTextContent("same period");
    }
  });
});

// #2113, from the v4.4.4 retrospective: only one of five suites has both a start and an end count in each unit.
const partialSize = [
  { unit: "test_cases", start: 1425, end: 1391, change: -34, change_percent: -34 / 14.25, known_suites: 1, expected_suites: 5 },
  { unit: "test_definitions", start: 261, end: 261, change: 0, change_percent: 0, known_suites: 1, expected_suites: 5 },
];
const partialGrowth = { ...synth, size: partialSize, repositories: [{ ...synth.repositories[0], size: partialSize }] };

describe("a tests change that only some suites measured (#2113)", () => {
  it("names the suites the change covers and how many are unknown, never as the whole campaign's change", () => {
    render(<MemoryRouter><CampaignTiles snapshot={withGrowth(partialGrowth)} /></MemoryRouter>);
    const tile = screen.getByRole("group", { name: /^Tests:/ });
    for (const part of ["−34 (−2.4%) test cases in 1 of 5 suites", "0 (0.0%) test definitions in 1 of 5 suites"]) expect(tile).toHaveTextContent(part);
    expect(within(tile).getAllByText("partial: change unknown for 4 of 5 suites")).toHaveLength(2);
    expect(tile).toHaveAccessibleName(/−34 \(−2\.4%\) test cases in 1 of 5 suites, [^;]+, partial: change unknown for 4 of 5 suites; 0 \(0\.0%\) test definitions in 1 of 5 suites, counted from source, partial: change unknown for 4 of 5 suites/);
    expect(tile).not.toHaveTextContent(/test cases ·/);
  });
});

describe("the daily trend in Flow", () => {
  const unavailable = { coverage: "unavailable" };
  it.each([
    ["Synth City", synth, undefined, 5, ["26 Nov", "5,760 test definitions (3 of 3 suites) · counted from source", "backend (pytest) 9.2 min", "1 of 2 required suites measured",
      "median of the suite job's runs that day"], []],
    ["two units in two repositories", twoUnits, undefined, 5, ["1,800 test cases (1 of 4 suites) · counted from source", "5,760 test definitions (3 of 4 suites) · counted from source"], []],
    ["merge coverage unavailable", synth, unavailable, 5, ["5,760 test definitions", "backend (pytest) 9.2 min"], []],
    ["counts of one date from check output", checked, undefined, 5, ["6,092 test definitions (3 of 3 suites) · from check output", "5,760 test definitions (3 of 3 suites) · counted from source"], []],
    ["no repository record of the counts", noRecords, undefined, 5, ["5,760 test definitions (3 of 3 suites) · source not recorded"], ["counted from source"]],
    ["an unreadable repository beside a measured one", beside("repository_suite_evidence_unavailable"), undefined, 5,
      ["backend (pytest) 9.2 min (n = 4) (slowest observed)", "1 repository could not be read", "2 of 2 required suites measured"], ["no required suite"]],
    ["only an unreadable repository", unreadable("suite_configuration_unreadable"), undefined, 5, ["Unknown", "1 repository could not be read"], ["no required suite"]],
    ["a campaign with no daily series", { ...synth, daily: [] }, undefined, 0, [], []],
  ])("lists every unit with its source and the slowest required suite by day inside closed details, even without merge counts, and nothing without a series: %s", (_name, body, flowOver, rows, parts, absent) => {
    const base = withGrowth(body);
    const snapshot = flowOver ? { ...base, flow: { ...base.flow, ...flowOver } } as CampaignSnapshot : base;
    render(<MemoryRouter><CampaignFlow snapshot={snapshot} /></MemoryRouter>);
    const summary = screen.queryByText("Test suite size and CI time by day");
    if (rows === 0) { expect(summary).not.toBeInTheDocument(); return; }
    expect(summary!.closest("details")).not.toHaveAttribute("open");
    // With the merge chart drawn the trend is announced by the enclosing details (closed, so Analysis stays as long as before).
    if (!flowOver) expect(screen.getByText(/merge counts, test suites$/)).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Test suite size and CI time by day" });
    expect(within(table).getAllByRole("row")).toHaveLength(rows + 1);
    const text = table.parentElement!.parentElement!;
    for (const part of parts) expect(text).toHaveTextContent(part);
    for (const part of absent) expect(text).not.toHaveTextContent(part);
  });
});
