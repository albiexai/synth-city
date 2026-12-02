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

// Two repositories that count in different units, and a campaign whose repository could not be read.
const synth = growth.synth_city;
const twoUnits = { ...synth, repositories: [...synth.repositories, ...growth.cpp.repositories],
  size: [growth.cpp.size[0], synth.size[1]], daily: growth.two_units_daily, expected_repositories: 2, repositories_with_counts: 2 };
const unreadable = { ...synth, repositories: [{ ...synth.repositories[0], suites: [], unknown_reasons: ["repository_suite_evidence_unavailable"] }] };

describe("the headline CI tile", () => {
  it.each([
    ["Synth City", synth, ["+1,662 (+28.9%)", "test definitions", "counted from source", "backend (pytest)", "9.2 → 12.6 min", "timed for 1 of 2 required suites",
      "median CI time of job runs, first two days → last two days"]],
    ["a C/C++ project with no required suite", growth.cpp, ["+340 (+18.9%)", "test cases", "from test reports", "no required suite"]],
    ["two units in two repositories", twoUnits, ["+340 (+18.9%) test cases", "from test reports", "+1,662 (+28.9%) test definitions", "counted from source"]],
    ["two repositories, one measured", growth.mixed, ["+1,662 (+28.9%)", "1 of 2 repositories measured"]],
    ["a repository with no end count", growth.partial, ["Unknown"]],
    ["a repository that could not be read", unreadable, ["Unknown (a repository's suites could not be read)"]],
    ["an older snapshot without suite growth", undefined, []],
  ])("shows the tests change and the slowest required suite with its source, and Unknown when it is not recorded; an older snapshot shows no tile: %s", (name, body, parts) => {
    render(<MemoryRouter><CampaignTiles snapshot={withGrowth(body)} /></MemoryRouter>);
    const headline = within(screen.getByRole("group", { name: "Headline" }));
    if (body === undefined) {
      expect(screen.queryByRole("group", { name: /^Tests:/ })).not.toBeInTheDocument();
      for (const label of [/^Merged against scope:/, /^Item time, dispatch to merge:/, /^Cost so far/, /^Hand merges:/, /^Waits on a decision:/]) {
        const tile = headline.getByRole("group", { name: label });
        expect(tile).not.toHaveClass("xl:row-span-2");
      }
      expect(screen.getByRole("group", { name: "Headline" })).toHaveClass("xl:grid-cols-5");
      return;
    }
    const tile = screen.getByRole("group", { name: /^Tests:/ });
    for (const part of parts) expect(tile).toHaveTextContent(part);
    expect(tile).toHaveClass("xl:col-span-2");
    expect(screen.getByRole("group", { name: /^Merged against scope:/ })).toHaveClass("xl:row-span-2");
    if (name === "a repository with no end count") expect(tile).not.toHaveTextContent(/[+−]\d/);
    if (name === "a repository that could not be read") expect(tile).not.toHaveTextContent("no required suite");
  });
});

describe("the daily trend in Flow", () => {
  const unavailable = { coverage: "unavailable" };
  it.each([
    ["Synth City", synth, undefined, 5, ["26 Nov", "5,760 test definitions (3 of 3 suites)", "backend (pytest) 9.2 min", "1 of 2 required suites measured",
      "Counts: test definitions counted from source", "median of that day's runs"]],
    ["two units in two repositories", twoUnits, undefined, 5, ["1,800 test cases (1 of 4 suites)", "5,760 test definitions (3 of 4 suites)"]],
    ["merge coverage unavailable", synth, unavailable, 5, ["5,760 test definitions", "backend (pytest) 9.2 min"]],
    ["a repository that could not be read", unreadable, undefined, 5, ["Unknown"]],
    ["a campaign with no daily series", { ...synth, daily: [] }, undefined, 0, []],
  ])("lists every unit and the slowest required suite by day inside closed details, even without merge counts, and nothing without a series: %s", (name, body, flowOver, rows, parts) => {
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
    for (const part of parts) expect(table.parentElement!.parentElement).toHaveTextContent(part);
    if (name === "a repository that could not be read") expect(table).not.toHaveTextContent("no required suite");
  });
});
