import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ChainGraph } from "../src/features/factory/components/chain/ChainGraph";
import { layoutChain } from "../src/features/factory/components/chain/chainLayout";
import type { CampaignChainResponse, ChainStation } from "../src/types/factory";

const url = (number: number) => `https://github.com/example/shop/issues/${number}`;
const station = (issue_number: number, column: number, changes: Partial<ChainStation> = {}): ChainStation => ({
  issue_number, title: `Issue title ${issue_number}`, url: url(issue_number), column, lane: "area:api", row: 0,
  state: "blocked", states: ["blocked"], owner: null, outside: [], ...changes,
});
const done = { state: "delivered", states: ["delivered"] } as const;
const chain = (stations: ChainStation[], changes: Partial<CampaignChainResponse> = {}): CampaignChainResponse => ({
  repositories: [{ scope_id: 3, repository: "example/shop" }], scope_id: 3, note: null,
  observed_at: "2026-12-24T10:00:00Z", lanes: ["area:api", "area:web"], stations, links: [], outside: [],
  longest: { issue_numbers: [], length: 0, incomplete: false }, problems: [], unplaced: [], ...changes,
});
// #101 and #102 share a cell. #103 is in the other lane and is held from outside. #104 is two columns on.
const small = chain([
  station(101, 0, { ...done, states: ["delivered"] }),
  station(102, 0, { ...done, states: ["delivered"], row: 1 }),
  station(103, 1, { lane: "area:web", state: "under_way", states: ["under_way"], owner: "B2", outside: ["outside-1"] }),
  station(104, 2),
], {
  links: [{ from: 101, to: 103, longest: true }, { from: 103, to: 104, longest: true }, { from: 102, to: 104, longest: false }],
  outside: [{ id: "outside-1", hidden: false, repository: "example/pay", issue_number: 88, title: "Tokenise cards",
    url: "https://github.com/example/pay/issues/88", reason: "blocked", holds: [103] }],
});

/** jsdom has no layout: give the scroll box a width and remember where it was scrolled to. */
function viewport(width: number) {
  const left = new WeakMap<Element, number>();
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => width });
  Object.defineProperty(HTMLElement.prototype, "scrollLeft", {
    configurable: true,
    get(this: Element) { return left.get(this) ?? 0; },
    set(this: Element, value: number) { left.set(this, value); },
  });
}

afterEach(() => {
  cleanup();
  delete (HTMLElement.prototype as { clientWidth?: number }).clientWidth;
  delete (HTMLElement.prototype as { scrollLeft?: number }).scrollLeft;
});

const scrollBox = () => screen.getByRole("group", { name: "Chain graph" });

describe("the chain graph", () => { // invariant
  it("places columns, lanes and rows, and the outside blockers left of the first column", () => {
    const layout = layoutChain(small);
    expect(layout.stations.map(({ station, x, y }) => [station.issue_number, x, y])).toEqual(
      [[101, 190, 26], [102, 190, 130], [103, 418, 260], [104, 646, 26]]);
    expect(layout.outside.map(({ x, y }) => [x, y])).toEqual([[8, 260]]);
    expect(layout.lanes).toEqual([{ name: "area:api", top: 0, height: 234 }, { name: "area:web", top: 234, height: 130 }]);
    expect([layout.width, layout.height, layout.start]).toEqual([874, 364, 418]);
    expect(layoutChain(chain([station(101, 0)])).stations[0].x).toBe(8);
  });

  it("names every station with its number, title, state and owner, in reading order, with titles as text", () => {
    render(<ChainGraph data={chain([
      station(102, 1, { title: "<img src=x onerror=alert(1)>" }),
      station(101, 0, { state: "under_way", states: ["under_way"], owner: "B2" }),
    ])} />);
    expect(within(scrollBox()).getAllByRole("button").map((button) => button.textContent)).toEqual(
      ["#101Issue title 101Under way · B2", "#102<img src=x onerror=alert(1)>Blocked"]);
    expect(document.querySelector("img")).toBeNull();
  });

  it("makes only the lines of the longest chain thick", () => {
    render(<ChainGraph data={small} />);
    const lines = [...document.querySelectorAll("path[data-link]")];
    expect(lines.map((line) => [line.getAttribute("data-link"), line.classList.contains("chain-longest")])).toEqual(
      [["101-103", true], ["103-104", true], ["102-104", false], ["outside-1-103", false]]);
  });

  it("links a visible outside blocker, and never a hidden one, which shows the controller's text", () => {
    render(<ChainGraph data={chain([station(103, 0, {
      outside: ["outside-1", "outside-2"],
      dependencies: { blockers: [{ hidden: true, reason: "blocked", text: "Waiting for an issue in another repository" }] },
    })], {
      outside: [small.outside[0], { id: "outside-2", hidden: true, reason: "blocked", holds: [103] }],
    })} />);
    const [visible, hidden] = screen.getAllByRole("group", { name: /Outside blocker/ });
    expect(within(visible).getByRole("link", { name: "example/pay#88" })).toHaveAttribute("href", small.outside[0].url);
    expect(within(hidden).queryByRole("link")).not.toBeInTheDocument();
    expect(hidden.textContent).toBe("Outside issueWaiting for an issue in another repositoryOutside");
    expect(hidden).toHaveAttribute("tabindex"); // the arrow keys reach it
    // A plain wait shows the title; each other reason shows the controller's sentence.
    expect(visible).toHaveTextContent("Tokenise cardsOutside");
    cleanup();
    render(<ChainGraph data={chain([station(103, 0, {
      outside: ["outside-1"],
      dependencies: { blockers: [{ hidden: false, reason: "blocker_cancelled", url: small.outside[0].url,
        text: "example/pay#88 was cancelled. Remove or replace the link" }] },
    })], { outside: [{ ...small.outside[0], reason: "blocker_cancelled" }] })} />);
    expect(screen.getByRole("group", { name: /Outside blocker/ })).toHaveTextContent(
      "example/pay#88 was cancelled. Remove or replace the linkCancelled");
  });

  it.each([["phone", 320], ["desktop", 1100]])(
    "opens at the first unfinished column on a %s, and a refresh keeps the reader's place", (_, width) => {
      viewport(width);
      // Five delivered columns, then three that are not: the sixth starts far to the right.
      const large = chain(Array.from({ length: 8 }, (_, column) =>
        station(101 + column, column, column < 5 ? { state: "delivered", states: ["delivered"] } : {})));
      const view = render(<ChainGraph data={large} />);
      expect(scrollBox().scrollLeft).toBe(8 + 5 * 228 - 40 - 36);

      scrollBox().scrollLeft = 17;
      view.rerender(<ChainGraph data={{ ...large, stations: [...large.stations] }} />);
      expect(scrollBox().scrollLeft).toBe(17);
    });

  it("opens at the left when all is delivered or the first unfinished column is in view", () => {
    viewport(1100);
    render(<ChainGraph data={chain([station(101, 0, { state: "delivered", states: ["delivered"] }), station(102, 1)])} />);
    expect(scrollBox().scrollLeft).toBe(0);
    cleanup();
    viewport(320);
    render(<ChainGraph data={chain(Array.from({ length: 8 }, (_, column) =>
      station(101 + column, column, column < 5 ? { state: "delivered", states: ["delivered"] }
        // Reopened after its delivery: it still counts as delivered.
        : { state: "needs_attention", states: ["delivered", "needs_attention"] })))} />);
    expect(scrollBox().scrollLeft).toBe(0);
  });

  const hide = () => fireEvent.click(screen.getByRole("button", { name: "Hide delivered" }));
  const shown = () => [...document.querySelectorAll("button[data-item]")].map((each) => each.getAttribute("data-item"));
  const lines = () => [...document.querySelectorAll("path[data-link]")].map((line) => [line.getAttribute("data-link"),
    line.classList.contains("chain-longest"), document.querySelector(`[data-passed="${line.getAttribute("data-link")}"]`)?.textContent]);

  it("folds delivered issues, draws their links through with their number, and keeps the thick chain", () => {
    render(<ChainGraph data={chain([
      station(201, 0), station(202, 1, done),
      // Reopened after its delivery: it is folded too.
      station(203, 2, { state: "needs_attention", states: ["delivered", "needs_attention"] }),
      station(204, 3), station(205, 1, { row: 1 }), station(207, 0, { row: 1 }),
      station(209, 3, { row: 1 }),
    ], { links: [{ from: 201, to: 202, longest: true }, { from: 202, to: 203, longest: true },
      { from: 203, to: 204, longest: true }, { from: 201, to: 205, longest: false },
      { from: 207, to: 202, longest: false }, { from: 202, to: 209, longest: false }] })} />);
    hide();
    expect(shown()).toEqual(["201", "207", "205", "204", "209"]);
    // A line is thick only when each step that it passes is thick: #207 joins by a thin step, #209 leaves by one.
    expect(lines()).toEqual([["201-204", true, "2"], ["207-204", false, "2"], ["201-205", false, undefined],
      ["201-209", false, "1"], ["207-209", false, "1"]]);
    // The empty columns close up, and so does the row that a folded issue left.
    expect([...document.querySelectorAll<HTMLElement>("button[data-item]")].map((each) => [each.style.left, each.style.top]))
      .toEqual([["8px", "26px"], ["8px", "130px"], ["236px", "26px"], ["464px", "26px"], ["464px", "130px"]]);
    hide();
    expect(shown()).toHaveLength(7);
    expect(lines().map((line) => line[2])).toEqual(Array(6).fill(undefined));
  });

  it("opens again at the opening position when delivered issues are folded and shown", () => {
    viewport(320);
    render(<ChainGraph data={chain(Array.from({ length: 8 }, (_, column) =>
      station(101 + column, column, column < 5 ? done : {})))} />);
    scrollBox().scrollLeft = 17;
    hide();
    expect(scrollBox().scrollLeft).toBe(0);
    scrollBox().scrollLeft = 17;
    hide();
    expect(scrollBox().scrollLeft).toBe(8 + 5 * 228 - 40 - 36);
  });
});
