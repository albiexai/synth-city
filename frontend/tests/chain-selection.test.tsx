import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChainGraph } from "../src/features/factory/components/chain/ChainGraph";
import type { CampaignChainResponse, ChainStation } from "../src/types/factory";

const url = (number: number) => `https://github.com/example/shop/issues/${number}`;
const station = (issue_number: number, column: number, changes: Partial<ChainStation> = {}): ChainStation => ({
  issue_number, title: `Issue title ${issue_number}`, url: url(issue_number), column, lane: "area:api", row: 0,
  state: "blocked", states: ["blocked"], owner: null, outside: [], ...changes,
});
// 101 → 102 → 103 and 101 → 104. Outside blockers hold 101 (visible) and 103 (hidden).
const data: CampaignChainResponse = {
  repositories: [{ scope_id: 3, repository: "example/shop" }], scope_id: 3, note: null,
  observed_at: "2026-12-24T10:00:00Z", lanes: ["area:api"],
  stations: [
    station(101, 0, { state: "delivered", states: ["delivered"], delivery_note: "closed_without_delivery",
      outside: ["outside-1"] }),
    station(102, 1, { state: "needs_attention", states: ["under_way", "needs_attention"], owner: "B2",
      pull: { number: 131, url: "https://github.com/example/shop/pull/131", state: "open" } }),
    station(103, 2, { outside: ["outside-2"] }),
    station(104, 1, { row: 1 }),
  ],
  links: [{ from: 101, to: 102, longest: true }, { from: 102, to: 103, longest: true }, { from: 101, to: 104, longest: false }],
  outside: [
    { id: "outside-1", hidden: false, repository: "example/pay", issue_number: 88, title: "Tokenise cards",
      url: "https://github.com/example/pay/issues/88", reason: "blocked", holds: [101] },
    { id: "outside-2", hidden: true, reason: "blocked", holds: [103] },
  ],
  longest: { issue_numbers: [102, 103], length: 2, incomplete: false }, problems: [], unplaced: [],
};

afterEach(cleanup);

const button = (number: number) => screen.getByRole("button", { name: new RegExp(`^#${number}`) });
const dimmed = () => [...document.querySelectorAll(".chain-dim")].map((each) => each.getAttribute("data-item") ?? each.getAttribute("data-link"));
const details = () => screen.queryByRole("complementary", { name: "Selected issue" });

describe("selecting a station of the chain graph", () => { // invariant
  it("marks everything before and after it, says so, and clears on a second selection", () => {
    render(<ChainGraph data={data} />);
    expect(dimmed()).toEqual([]);

    fireEvent.click(button(102));
    expect(button(102)).toHaveAttribute("aria-pressed", "true");
    expect(button(101)).toHaveAttribute("aria-pressed", "false");
    // 104 is beside the path, and the hidden blocker holds 103, which comes after.
    expect(dimmed()).toEqual(["101-104", "outside-2-103", "104", "outside-2"]);
    expect([...document.querySelectorAll(".chain-sel")].map((line) => line.getAttribute("data-link")))
      .toEqual(["101-102", "102-103", "outside-1-101"]);
    expect(screen.getByRole("status")).toHaveTextContent("#102 selected. Marked: 2 before it, 1 after it.");

    fireEvent.click(button(102));
    expect(dimmed()).toEqual([]);
    expect(details()).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Selection cleared.");
  });

  it("gives every state, the delivery note, what it waits for and holds, and links no hidden blocker", () => {
    render(<ChainGraph data={data} />);
    const rows = () => [...details()!.querySelectorAll("dl > div")].map((row) => row.textContent);
    const links = () => within(details()!).getAllByRole("link").map((link) => link.getAttribute("href"));

    fireEvent.click(button(101));
    expect(rows()).toEqual(
      ["StatesDelivered", "Delivery noteClosed without a delivery", "Waits forexample/pay#88", "Holds#102, #104", "OwnerNone yet"]);
    expect(links()).toEqual(["https://github.com/example/pay/issues/88", url(102), url(104), url(101)]);

    fireEvent.click(button(103));
    expect(rows()).toEqual(
      ["StatesBlocked", "Waits for#102, an issue that you cannot see", "HoldsNothing", "OwnerNone yet"]);
    expect(links()).toEqual([url(102), url(103)]);
  });

  it.each(["open", "merged", null] as const)("shows a pull request row only with a pull request (%s)", (state) => {
    const pull = state ? { ...data.stations[1].pull!, state } : undefined;
    render(<ChainGraph data={{ ...data, stations: [data.stations[0], { ...data.stations[1], pull }] }} />);
    fireEvent.click(button(102));
    expect(details()).toHaveTextContent("StatesNeeds attentionUnder way");
    if (!state) return expect(details()).not.toHaveTextContent("Pull request");
    expect(within(details()!).getByRole("link", { name: `#131 · ${state === "open" ? "Open" : "Merged"}` }))
      .toHaveAttribute("href", pull!.url);
  });

  it("has one Tab stop, at the first unfinished issue; arrows move, Enter selects and Escape clears", async () => {
    const user = userEvent.setup();
    render(<><button type="button">before</button><ChainGraph data={data} /></>);
    screen.getByRole("button", { name: "Hide delivered" }).focus();
    await user.tab();
    expect(button(102)).toHaveFocus(); // 101 is delivered
    await user.tab();
    expect(document.activeElement).toBe(document.body); // no second stop in the graph

    button(102).focus();
    const visited = [];
    for (const key of ["ArrowDown", "ArrowUp", "ArrowRight", "ArrowLeft", "ArrowLeft", "ArrowLeft"]) {
      await user.keyboard(`{${key}}`);
      visited.push(document.activeElement!.getAttribute("data-item"));
    }
    expect(visited).toEqual(["104", "102", "103", "102", "101", "outside-1"]);

    await user.keyboard("{ArrowRight}{Enter}");
    expect(button(101)).toHaveAttribute("aria-pressed", "true");
    within(details()!).getByRole("link", { name: "#102" }).focus();
    const focused = vi.spyOn(HTMLElement.prototype, "focus");
    await user.keyboard("{Escape}");
    expect(details()).not.toBeInTheDocument();
    expect(button(101)).toHaveFocus();
    expect(focused.mock.calls.at(-1)).toEqual([{ preventScroll: true }]); // the graph does not move
    focused.mockRestore();

    // An arrow does not also scroll the box; Alt with an arrow stays the browser's "back".
    expect(fireEvent.keyDown(button(101), { key: "ArrowLeft" })).toBe(false);
    expect(fireEvent.keyDown(button(101), { key: "ArrowLeft", altKey: true })).toBe(true);
  });

  it("does not move the graph on a selection, and keeps the selection over a refresh", () => {
    const view = render(<ChainGraph data={data} />);
    const box = screen.getByRole("group", { name: "Chain graph" });
    const moved = vi.fn();
    Element.prototype.scrollIntoView = moved;
    box.scrollLeft = 17;
    fireEvent.click(button(103));
    fireEvent.keyDown(document.body, { key: "Escape" });
    fireEvent.click(button(103));
    expect([box.scrollLeft, moved.mock.calls.length]).toEqual([17, 0]);
    expect(screen.getByRole("group", { name: "Chain graph" })).toBe(box);

    view.rerender(<ChainGraph data={{ ...data, stations: [...data.stations] }} />);
    expect(button(103)).toHaveAttribute("aria-pressed", "true");
    // The issue left the campaign: nothing is selected, and nothing stays dimmed.
    view.rerender(<ChainGraph data={{ ...data, stations: data.stations.slice(0, 2), links: data.links.slice(0, 1), outside: [data.outside[0]] }} />);
    expect(details()).not.toBeInTheDocument();
    expect(dimmed()).toEqual([]);
    expect(screen.getByRole("status")).toHaveTextContent("Selection cleared.");
    // It comes back without the choice.
    view.rerender(<ChainGraph data={data} />);
    expect(button(103)).toHaveAttribute("aria-pressed", "false");
    expect(details()).not.toBeInTheDocument();
  });

  it("clears the selection on a fold, and then counts and marks only what shows", () => {
    const view = render(<ChainGraph data={data} />);
    fireEvent.click(button(102));
    fireEvent.click(screen.getByRole("button", { name: "Hide delivered" }));
    expect(details()).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Selection cleared.");

    fireEvent.click(button(103));
    expect(screen.getByRole("status")).toHaveTextContent("#103 selected. Marked: 2 before it, 0 after it.");
    // A refresh can deliver the selected issue. Its details leave with it.
    view.rerender(<ChainGraph data={{ ...data, stations: data.stations.map((each) =>
      each.issue_number === 103 ? { ...each, state: "delivered", states: ["delivered"] } : each) }} />);
    expect(details()).not.toBeInTheDocument();
    // The response still has it, so the choice stays: it shows again when the issue is open again.
    view.rerender(<ChainGraph data={data} />);
    expect(button(103)).toHaveAttribute("aria-pressed", "true");
  });
});
