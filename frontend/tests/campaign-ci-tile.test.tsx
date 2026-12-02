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

describe("the headline CI tile", () => {
  it.each([
    ["Synth City", growth.synth_city, ["+1,662 (+28.9%)", "test definitions", "backend (pytest)", "9.2 → 12.6 min"]],
    ["a C/C++ project with no required suite", growth.cpp, ["+340 (+18.9%)", "test cases", "no required suite"]],
    ["two repositories, one measured", growth.mixed, ["+1,662 (+28.9%)", "1 of 2 repositories measured"]],
    ["a repository with no end count", growth.partial, ["Unknown"]],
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
    expect(tile).toHaveTextContent("from the campaign's suite measurements");
    expect(tile).toHaveClass("xl:col-span-2");
    expect(screen.getByRole("group", { name: /^Merged against scope:/ })).toHaveClass("xl:row-span-2");
    if (name.startsWith("a repository")) expect(tile).not.toHaveTextContent(/[+−]\d/);
  });
});

describe("the daily trend in Flow", () => {
  it.each([
    ["Synth City", growth.synth_city, 5, ["26 Nov", "5,760 test definitions", "backend (pytest) 9.2 min", "1 of 2 required suites measured"]],
    ["a repository with no daily series", { ...growth.synth_city, daily: [] }, 0, []],
  ])("lists suite size and the slowest required suite by day inside closed details, and nothing without a series: %s", (_name, body, rows, parts) => {
    const snapshot = withGrowth(body);
    render(<MemoryRouter><CampaignFlow snapshot={snapshot} /></MemoryRouter>);
    const summary = screen.queryByText("Test suite size and CI time by day");
    if (rows === 0) { expect(summary).not.toBeInTheDocument(); return; }
    expect(summary!.closest("details")).not.toHaveAttribute("open");
    const table = screen.getByRole("table", { name: "Test suite size and CI time by day" });
    expect(within(table).getAllByRole("row")).toHaveLength(rows + 1);
    for (const part of parts) expect(table).toHaveTextContent(part);
  });
});
