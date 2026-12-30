import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkPage } from "../src/features/factory/pages/WorkPage";
import { resetFactoryReads } from "../src/features/factory/reads";
import { clearOperatorToken } from "../src/features/agent-teams/operatorAuth";
import work from "./fixtures/factory/v1-p04/work-items.json";
import repositories from "./fixtures/factory/v1-p04/repositories.json";
import { fixtureFetch, jsonResponse, renderRoute, settle, visibility } from "./helpers/factory";

beforeEach(async () => {
  resetFactoryReads();
  clearOperatorToken();
  localStorage.clear();
  sessionStorage.clear();
  await visibility("visible");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const issueUrl = (number: number) => `https://github.com/example/shop/issues/${number}`;
const station = (issue_number: number, state = "blocked") => ({
  issue_number, title: `Issue title ${issue_number}`, url: issueUrl(issue_number), column: 0, lane: "", row: 0,
  state, states: [state], owner: null, work_item_id: null, waits_for: [], outside: [],
});
const chain = (changes: Record<string, unknown> = {}) => ({
  schema_version: 1,
  generated_at: "2026-12-24T10:00:30Z",
  campaign: { id: 7, selector: "milestone:v9", status: "active" },
  repositories: [{ scope_id: 3, repository: "example/shop" }],
  scope_id: 3,
  note: null,
  observed_at: "2026-12-24T10:00:00Z",
  links_read_at: "2026-12-24T10:00:00Z",
  lanes: [""],
  stations: [station(101, "delivered"), station(102, "ready"), station(103)],
  links: [],
  outside: [],
  longest: { issue_numbers: [101, 102, 103], length: 2, incomplete: false },
  problems: [],
  unplaced: [],
  ...changes,
});

function serve(response: unknown = chain(), live: unknown[] = [{ id: 7, selector: "milestone:v9", team: { id: 1 } }]) {
  return fixtureFetch((path) => {
    if (path === "factory/repositories") return jsonResponse(repositories.normal.response);
    if (path === "factory/campaigns") return jsonResponse({ campaigns: live });
    if (path === "factory/campaigns/7/chain") return jsonResponse(response);
    return jsonResponse(work.first_page.response);
  });
}

function Address() {
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="address">{useLocation().search}</output>
      <button type="button" onClick={() => navigate(-1)}>Browser back</button>
    </>
  );
}

async function open(path: string) {
  renderRoute(<><WorkPage /><Address /></>, path);
  await settle();
  await settle();
}

const address = () => new URLSearchParams(screen.getByTestId("address").textContent!);
const chainReads = (requests: { path: string; query: URLSearchParams }[]) =>
  requests.filter((request) => request.path === "factory/campaigns/7/chain");

describe("the chain view of the Work page", () => { // invariant
  it("switches by the address, keeps the table filters, and the back button returns to the table", async () => {
    const { requests } = serve();
    await open("/work?team_id=1&category=finished&provider=codex-cli");
    expect(chainReads(requests)).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Chain" }));
    await settle();
    await settle();
    expect(Object.fromEntries(address())).toEqual(
      { team_id: "1", category: "finished", provider: "codex-cli", view: "chain" });
    expect(screen.getByRole("button", { name: "Chain" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(chainReads(requests)).toHaveLength(1);
    expect(requests.filter((request) => request.path === "factory/work-items" && request.query.has("view"))).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "Browser back" }));
    await settle();
    expect(address().has("view")).toBe(false);
    expect(screen.getByRole("table")).toBeInTheDocument();
  });

  it("says that a team without a campaign has none", async () => {
    const { requests } = serve(chain(), []);
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText("This team has no campaign.")).toBeInTheDocument();
    expect(chainReads(requests)).toHaveLength(0);
  });

  it("asks which repository to show and keeps the choice as scope_id", async () => {
    const two = [{ scope_id: 3, repository: "example/shop" }, { scope_id: 1, repository: "example/api" }];
    const { requests } = serve(chain({
      repositories: two, scope_id: null, observed_at: null, stations: [],
      longest: { issue_numbers: [], length: 0, incomplete: false },
    }));
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText("This team works in 2 repositories.")).toBeInTheDocument();
    expect(screen.queryByText(/Longest remaining chain/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "example/api" }));
    await settle();
    await settle();
    expect(address().get("scope_id")).toBe("1");
    expect(chainReads(requests).at(-1)!.query.get("scope_id")).toBe("1");
  });

  it("drops the repository and the campaign of the earlier team when the team changes", async () => {
    serve();
    await open("/work?team_id=1&scope_id=3&campaign_id=7&view=chain");
    fireEvent.change(screen.getByRole("combobox", { name: "Team" }), { target: { value: "2" } });
    await settle();
    expect(Object.fromEntries(address())).toEqual({ team_id: "2", view: "chain" });
  });

  it("opens the graph anew for another repository, also one that it read before", async () => {
    const two = [{ scope_id: 3, repository: "example/shop" }, { scope_id: 1, repository: "example/api" }];
    fixtureFetch((path, query) => {
      if (path === "factory/repositories") return jsonResponse(repositories.normal.response);
      if (path === "factory/campaigns") return jsonResponse({ campaigns: [{ id: 7, selector: "milestone:v9", team: { id: 1 } }] });
      return jsonResponse(chain({ repositories: two, scope_id: Number(query.get("scope_id")) }));
    });
    await open("/work?team_id=1&scope_id=3&view=chain");
    const show = async (scope: string) => {
      fireEvent.change(screen.getByRole("combobox", { name: "Repository" }), { target: { value: scope } });
      await settle();
      await settle();
      return screen.getByRole("group", { name: "Chain graph" });
    };
    const other = await show("1");
    expect(await show("3")).not.toBe(other);
  });

  it("names the longest remaining chain, what it does not count, and that it can be longer", async () => {
    // #103 is a delivered blocker that was reopened: delivered, and shown as needing attention.
    const reopened = { ...station(103, "needs_attention"), states: ["delivered", "needs_attention"] };
    serve(chain({
      stations: [station(101, "delivered"), station(102, "ready"), reopened, station(104)],
      links: [{ from: 102, to: 104, longest: true }],
      longest: { issue_numbers: [101, 102, 103, 104], length: 2, incomplete: true },
      unplaced: [{ issue_number: 201, title: "In a circle", url: issueUrl(201), state: "blocked", states: ["blocked"], problem: 0 }],
      problems: [{ reason: "cycle", text: "#201 waits for itself", issue_numbers: [201] }],
    }));
    await open("/work?team_id=1&view=chain");
    const strip = screen.getByRole("region", { name: "Longest remaining chain" });
    expect(within(strip).getByText("Longest remaining chain: 2 issues")).toBeInTheDocument();
    expect(within(strip).getAllByRole("link").map((link) => [link.textContent, link.getAttribute("href")]))
      .toEqual([101, 102, 103, 104].map((number) => [`#${number}`, issueUrl(number)]));
    expect(strip).toHaveTextContent("This counts issues, not time.");
    expect(strip).toHaveTextContent("#101 is delivered and is not counted. #103 is delivered and is not counted.");
    expect(strip).toHaveTextContent("1 issue is not placed, so the chain can be longer.");
    expect(strip).toHaveTextContent("The thick line in the graph is this chain.");

    // One issue has no line, so the words do not point at one.
    cleanup();
    resetFactoryReads();
    serve(chain({ stations: [station(104)], longest: { issue_numbers: [104], length: 1, incomplete: false } }));
    await open("/work?team_id=1&view=chain");
    const alone = screen.getByRole("region", { name: "Longest remaining chain" });
    expect(within(alone).getByText("Longest remaining chain: 1 issue")).toBeInTheDocument();
    expect(alone).not.toHaveTextContent("thick line");
  });

  it("lists problems and unplaced issues with links, and never links a hidden blocker", async () => {
    const hidden = { reason: "blocker_cancelled", text: "Blocked by an outside issue", hidden: true };
    serve(chain({
      stations: [station(103), station(104)],
      problems: [
        { reason: "cycle", text: "#201 and #202 wait for each other", issue_numbers: [201, 202] },
        { reason: "blocker_cancelled", text: hidden.text, issue_numbers: [103], blocker: hidden },
        { reason: "links_unread", text: "Links not read", issue_numbers: [104] },
      ],
      unplaced: [201, 202].map((number) => ({
        issue_number: number, title: number === 201 ? "<img src=x onerror=alert(1)>" : "Second", url: issueUrl(number),
        state: "blocked", states: ["blocked"], problem: 0,
      })),
    }));
    await open("/work?team_id=1&view=chain");

    // The issues with a place are in the graph; the others are in the list below.
    expect(within(screen.getByRole("group", { name: "Chain graph" })).getAllByRole("button")).toHaveLength(2);

    const [cycle, cancelled, unread] = within(screen.getByRole("list", { name: "Problems" })).getAllByRole("listitem");
    expect(cycle).toHaveTextContent("#201 and #202 wait for each other");
    expect(within(cycle).getByRole("link", { name: "#202" })).toHaveAttribute("href", issueUrl(202));
    expect(cancelled).toHaveTextContent("Blocked by an outside issue. It holds #103.");
    expect(within(cancelled).getAllByRole("link").map((link) => link.textContent)).toEqual(["#103"]);
    expect(unread).toHaveTextContent("Links not read: #104");

    const [first] = within(screen.getByRole("list", { name: "Not placed" })).getAllByRole("listitem");
    expect(first).toHaveTextContent("<img src=x onerror=alert(1)>");
    expect(first).toHaveTextContent("Blocked");
    expect(document.querySelector("img")).toBeNull();
  });

  it("shows no chain length before there is a reading, and never calls a partial reading finished", async () => {
    serve(chain({
      note: "reading", observed_at: null, stations: [], longest: { issue_numbers: [], length: 0, incomplete: false },
    }));
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText("Reading the backlog")).toBeInTheDocument();
    expect(screen.queryByText(/Longest remaining chain|No issue remains/)).not.toBeInTheDocument();

    // No time and no note: the empty lists still say nothing about the repository.
    cleanup();
    resetFactoryReads();
    serve(chain({ observed_at: null, stations: [], longest: { issue_numbers: [], length: 0, incomplete: false } }));
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText("No reading of this repository is available.")).toBeInTheDocument();
    expect(screen.queryByText(/has no issues|Longest remaining chain|No issue remains/)).not.toBeInTheDocument();

    for (const [note, text] of [["not_found", "The longest remaining chain is not known."], [null, "No issue remains."]]) {
      cleanup();
      resetFactoryReads();
      serve(chain({ note, stations: [station(101, "delivered")], longest: { issue_numbers: [], length: 0, incomplete: false } }));
      await open("/work?team_id=1&view=chain");
      expect(screen.getByText(text!)).toBeInTheDocument();
    }
  });

  it("gives the time of the reading, and no time without a reading", async () => {
    serve(); // a reading of 30 seconds ago
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText(/^Backlog as of .*\d/)).toBeInTheDocument();
    cleanup();
    resetFactoryReads();
    serve(chain({
      note: "reading", observed_at: null, stations: [], longest: { issue_numbers: [], length: 0, incomplete: false },
    }));
    await open("/work?team_id=1&view=chain");
    expect(screen.getByText("Reading the backlog")).toBeInTheDocument();
    expect(screen.queryByText(/Backlog as of/)).not.toBeInTheDocument();
  });
});
