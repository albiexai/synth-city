import { cleanup, fireEvent, screen, within } from "@testing-library/react";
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
  await visibility("visible");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const serve = () =>
  fixtureFetch((path) =>
    path === "factory/repositories" ? jsonResponse(repositories.normal.response) : jsonResponse(work.first_page.response),
  );
const lastQuery = (requests: { path: string; query: URLSearchParams }[]) =>
  requests.filter((r) => r.path === "factory/work-items").at(-1)!.query;

describe("one Filter button with chips (#1798)", () => {
  it("keeps the selects behind one Filter button that opens and closes them", async () => {
    serve();
    renderRoute(<WorkPage />, "/work");
    await settle();
    const button = screen.getByRole("button", { name: "Filter" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Team")).not.toBeInTheDocument();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    for (const name of ["Team", "Repository", "Assigned harness", "Owner"]) {
      expect(screen.getByLabelText(name)).toBeInTheDocument();
    }
    fireEvent.click(button);
    expect(screen.queryByLabelText("Team")).not.toBeInTheDocument();
  });

  it("shows one removable chip per active filter, and a remove button drops only its own filter", async () => {
    const { requests } = serve();
    renderRoute(<WorkPage />, "/work?team_id=2&scope_id=2&provider=codex-cli");
    await settle();
    const chips = within(screen.getByRole("group", { name: "Active filters" }));
    expect(chips.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      "Remove filter Team: Fixture team 2",
      "Remove filter Repository: fixture/shared · Fixture team 2",
      "Remove filter Harness: Codex CLI",
    ]);
    fireEvent.click(chips.getByRole("button", { name: "Remove filter Repository: fixture/shared · Fixture team 2" }));
    await settle();
    const query = lastQuery(requests);
    expect([query.get("team_id"), query.get("scope_id"), query.get("provider")]).toEqual(["2", null, "codex-cli"]);
    expect(within(screen.getByRole("group", { name: "Active filters" })).getAllByRole("button")).toHaveLength(2);
  });

  it("draws a numbered chip with a remove button for a valid value that is not in the first page of names", async () => {
    const { requests } = fixtureFetch((path) =>
      path === "factory/repositories"
        ? jsonResponse({ ...repositories.normal.response, has_more: true })
        : jsonResponse(work.first_page.response),
    );
    renderRoute(<WorkPage />, "/work?scope_id=99&provider=codex-cli");
    await settle();
    const chips = within(screen.getByRole("group", { name: "Active filters" }));
    expect(chips.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      "Remove filter Repository: scope 99",
      "Remove filter Harness: Codex CLI",
    ]);
    expect(lastQuery(requests).get("scope_id")).toBe("99");
    fireEvent.click(chips.getByRole("button", { name: "Remove filter Repository: scope 99" }));
    await settle();
    expect(lastQuery(requests).get("scope_id")).toBeNull();
  });

  it("draws no chip for a link value that names nothing, and keeps one Reset link and the notice", async () => {
    const { requests } = serve();
    renderRoute(<WorkPage />, "/work?team_id=999");
    await settle();
    expect(screen.queryByRole("group", { name: "Active filters" })).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("was not found");
    expect(screen.getAllByRole("link", { name: "Reset filters" })).toHaveLength(1);
    expect(lastQuery(requests).get("team_id")).toBeNull();
  });
});
