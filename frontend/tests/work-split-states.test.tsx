import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OverviewPage } from "../src/features/factory/pages/OverviewPage";
import { WorkDetailPage } from "../src/features/factory/pages/WorkDetailPage";
import { WorkPage } from "../src/features/factory/pages/WorkPage";
import { resetFactoryReads } from "../src/features/factory/reads";
import overview from "./fixtures/factory/v1-p04/overview.json";
import repositories from "./fixtures/factory/v1-p04/repositories.json";
import detail from "./fixtures/factory/v1-p04/work-item.json";
import list from "./fixtures/factory/v1-p04/work-items.json";
import { fixtureFetch, jsonResponse, renderRoute, settle } from "./helpers/factory";

// #1905 (part 2 of the Director decision): a split parent reads "Split into n parts" and a held item "Waiting for #N".
// Neither is attention. The API keeps them apart (category, display_state, counts.split and counts.waiting).
vi.mock("../src/features/agent-teams/WorkPublicationPanel", () => ({ WorkPublicationPanel: () => null }));

beforeEach(() => resetFactoryReads());
afterEach(() => { cleanup(); resetFactoryReads(); vi.unstubAllGlobals(); });

type Row = typeof detail.dispatched.response.work_item;
const base = detail.dispatched.response.work_item;
const row = (id: number, over: Record<string, unknown> = {}): Row => ({
  ...structuredClone(base), ...over,
  item: { ...base.item, id, issue_number: 100 + id, issue_title: `Item ${id}` },
}) as Row;
const split = (id: number, merged: number, total = 3) => row(id, {
  category: "split", waiting: null,
  display_state: { kind: "split", part_issue_numbers: Array.from({ length: total }, (_, n) => 200 + id * 10 + n), merged_count: merged, total_count: total, ready_to_end: merged === total },
});
const held = row(9, { category: "waiting", waiting: null, display_state: { kind: "waiting", dependency_issue_number: 77 } });
const escalated = row(10, { category: "attention" });

describe("split parents and holds", () => {
  it("labels 8 split parents and 1 held item, and keeps the 1 escalated item as the only attention", async () => {
    const items = [...Array.from({ length: 8 }, (_, n) => split(n + 1, n % 3)), held, escalated];
    fixtureFetch((path) => (path === "factory/repositories" ? jsonResponse(repositories.normal.response) : jsonResponse({ ...list.first_page.response, items })));
    renderRoute(<WorkPage />, "/work");
    await settle();
    const rows = within(document.querySelector("[data-work-table]") as HTMLElement).getAllByRole("row").slice(1);
    expect(rows.filter((r) => /Needs attention/.test(r.textContent ?? ""))).toHaveLength(1);
    expect(rows.filter((r) => /Split into 3 parts · \d merged/.test(r.textContent ?? ""))).toHaveLength(8);
    expect(within(rows[0]).getByRole("link", { name: "#210" })).toHaveAttribute("href", "https://github.com/fixture/shared/issues/210");
    expect(within(rows[8]).getByRole("link", { name: "#77" })).toHaveAttribute("href", "https://github.com/fixture/shared/issues/77");
    expect(rows[8]).toHaveTextContent("Waiting for #77");
    expect(rows[8]).not.toHaveTextContent(/Needs attention|Waiting for the/);
  });

  it("shows the parts and Ready to end on the item page, and the dependency of a held item", async () => {
    const ready = split(1, 3);
    fixtureFetch(() => jsonResponse({ ...detail.dispatched.response, work_item: ready }));
    renderRoute(<WorkDetailPage />, "/work/1", "/work/:workItemId");
    await settle();
    expect(screen.getByText(/Split into 3 parts · 3 merged/)).toBeInTheDocument();
    expect(screen.getByText("Ready to end")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "#210" })).toHaveAttribute("href", "https://github.com/fixture/shared/issues/210");
    expect(screen.queryByText("Needs attention")).toBeNull();
    cleanup();
    fixtureFetch(() => jsonResponse({ ...detail.dispatched.response, work_item: held }));
    renderRoute(<WorkDetailPage />, "/work/9", "/work/:workItemId");
    await settle();
    expect(screen.getByRole("link", { name: "#77" }).closest("strong")).toHaveTextContent("Waiting for #77");
  });

  it("counts attention apart from the split, waiting and deferred items, each as a tile that shows above zero", async () => {
    const base = { active: 0, attention: 1, finished: 0, queued: 0, review: 0, total: 10, unknown: 0 };
    let counts: Record<string, number> = { ...base, split: 8, waiting: 1, deferred: 14 };
    fixtureFetch((path) => {
      if (path === "factory/overview") return jsonResponse({ ...overview.normal.response, counts });
      if (path === "agent-teams/presets") return jsonResponse({ presets: [] });
      return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: "2026-12-02T08:00:00Z" });
    });
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    await settle();
    expect(within(screen.getByRole("link", { name: /^Needs attention/ })).getByText("1")).toBeInTheDocument();
    expect(screen.queryByText(/Split or waiting/)).toBeNull();
    for (const [name, category, count] of [["Split", "split", "8"], ["Waiting", "waiting", "1"], ["Deferred", "deferred", "14"]]) {
      const tile = screen.getByRole("link", { name: new RegExp(`^${name}`) });
      expect(tile).toHaveAttribute("href", `/work?category=${category}`);
      expect(within(tile).getByText(count)).toBeInTheDocument();
    }
    // At zero the counts are absent from the response, and no tile shows.
    cleanup();
    counts = base;
    renderRoute(<OverviewPage />, "/", "/");
    await settle();
    await settle();
    for (const name of ["Split", "Waiting", "Deferred"]) expect(screen.queryByRole("link", { name: new RegExp(`^${name}`) })).toBeNull();
  });
});
