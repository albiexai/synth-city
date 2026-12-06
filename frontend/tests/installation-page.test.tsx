import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { resetFactoryReads } from "../src/features/factory/reads";
import { InstallationPage } from "../src/features/installation/InstallationPage";
import type { CheckResult, InstallationChecks, InstallationSettings } from "../src/features/installation/types";
import { fixtureFetch, jsonResponse, renderRoute, settle } from "./helpers/factory";

// IH-4a: the Installation page shows the stored checks by area and the settings in force. Secrets show
// as set or not set only. Unknown is never shown as passing.
const NOW = new Date().toISOString();
const result = (over: Partial<CheckResult>): CheckResult => ({
  id: "layout.mode", subject: null, area: "layout", severity: "required", state: "pass", summary: "Layout mode is set",
  evidence: {}, fix: null, checked_at: NOW, ...over,
});
const checks = (over: Partial<InstallationChecks> = {}): InstallationChecks => ({
  mode: "dedicated", layout: { source: "file", path: "/etc/synth-city/layout.toml", errors: [] }, cache_state: "fresh",
  checked_at: NOW, interval_seconds: 600, counts: { required_failing: 1, unknown: 1, warn: 0, pass: 2 }, results: [
    result({ id: "secrets.env_credentials", area: "secrets", state: "fail", summary: "A credential is in a tmux environment", subject: "tmux:synth-team-9",
      fix: { kind: "command", text: "agent-tmux set-environment -u -t synth-team-9\nOPERATOR_TOKEN", action_id: null } }),
    result({ id: "github.agent_token_rights", area: "github", state: "unknown", summary: "Agent token rights could not be read" }),
    result({ id: "services.backup_age", area: "services", state: "warn", severity: "recommended", summary: "Backup is old",
      fix: { kind: "info", text: "Create a fresh backup from the operator interface.", action_id: null } }),
    result({ id: "teams.members_registered", area: "teams", state: "warn", summary: "A member is not registered",
      fix: { kind: "action", text: "Re-register the member", action_id: "reregister_member:4" } }),
    result({ id: "layout.mode", area: "layout" }),
    result({ id: "layout.users", area: "layout" }),
    result({ id: "permissions.ptrace", area: "permissions" }),
  ], ...over,
});
const SETTINGS: InstallationSettings = {
  dotenv: "ok", invalid_fields: [], restart_needed: 2, rows: [
    { name: "operator_token", secret: true, value: null, is_set: true, source: "dotenv", restart_needed: true, pending_value: null, pending_change: true },
    { name: "github_token", secret: true, value: null, is_set: false, source: "default", restart_needed: false, pending_value: null, pending_change: false },
    { name: "port", secret: false, value: "8000", source: "dotenv", is_set: true, restart_needed: true, pending_value: "9001", pending_change: false },
    { name: "host", secret: false, value: "127.0.0.1", source: "default", is_set: true, restart_needed: false, pending_value: null, pending_change: false },
  ],
};

type Read = { checks?: InstallationChecks; settings?: InstallationSettings; status?: number; readStatus?: number };
function open(read: Read, path = "/installation") {
  const clipboard = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: clipboard } });
  const fetched = fixtureFetch((route, _query, options) => {
    if (read.status) return jsonResponse({ detail: "operator_token_required" }, read.status);
    if (route === "installation/checks/refresh") return jsonResponse({ results: [] });
    // A later read that fails or is refused, after earlier reads succeeded.
    if (read.readStatus) return jsonResponse({ detail: read.readStatus === 401 ? "operator_token_required" : "installation_checks_unknown" }, read.readStatus);
    if (route === "installation/checks") return jsonResponse(read.checks ?? checks());
    if (route === "installation/settings") return jsonResponse(read.settings ?? SETTINGS);
    return jsonResponse({}, options ? 404 : 404);
  });
  renderRoute(<InstallationPage />, path, "/installation");
  return { ...fetched, clipboard };
}

beforeEach(() => resetFactoryReads());
afterEach(() => { vi.useRealTimers(); cleanup(); resetFactoryReads(); clearOperatorToken(); vi.unstubAllGlobals(); });

describe("the Installation checks", () => { // invariant
  it("groups the checks by area with their subjects, counts and a fix for each kind", async () => {
    const { clipboard } = open({});
    await screen.findByRole("heading", { name: "Installation" });
    await settle();
    const secrets = screen.getByRole("region", { name: "Secrets" });
    expect(within(secrets).getByText("Fail · required")).toBeInTheDocument();
    expect(within(secrets).getByText(/secrets\.env_credentials · tmux:synth-team-9/)).toBeInTheDocument();
    // A command fix shows its exact text, multi-line, with a copy button.
    expect(within(secrets).getByText(/agent-tmux set-environment/).textContent).toBe("agent-tmux set-environment -u -t synth-team-9\nOPERATOR_TOKEN");
    fireEvent.click(within(secrets).getByRole("button", { name: "Copy fix command" }));
    await waitFor(() => expect(clipboard).toHaveBeenCalledWith("agent-tmux set-environment -u -t synth-team-9\nOPERATOR_TOKEN"));
    // An info fix and a one-click action fix show text and no button.
    const services = screen.getByRole("region", { name: "Services" });
    expect(within(services).getByText("Create a fresh backup from the operator interface.")).toBeInTheDocument();
    expect(within(services).queryByRole("button")).not.toBeInTheDocument();
    const teams = screen.getByRole("region", { name: "Teams" });
    expect(within(teams).getByText("Re-register the member")).toBeInTheDocument();
    expect(within(teams).queryByRole("button")).not.toBeInTheDocument();
    // Unknown is not passing, and can be checked again.
    const github = screen.getByRole("region", { name: "Repositories and GitHub" });
    expect(within(github).getByText("Unknown")).toBeInTheDocument();
    expect(within(github).getByRole("button", { name: "Check again" })).toBeInTheDocument();
    // Areas that all pass stay folded until asked for.
    expect(screen.queryByRole("region", { name: "Layout" })).not.toBeInTheDocument();
    expect(screen.getByText(/2 more areas pass: Layout, Permissions/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(screen.getByRole("region", { name: "Layout" })).toBeInTheDocument();
  });

  it.each([
    ["warming_up", {}, /Checking the installation…/],
    ["stale", { checked_at: new Date(Date.now() - 24 * 60_000).toISOString() }, /Results are 24 minutes old/],
    ["never_stored", {}, /have not run since the controller started\.\s*\/health reports installation_checks_unknown/],
    ["never_stored", { layout: { source: "derived" as const, path: null, errors: [] } }, /have not run since the controller started\./],
  ])("shows the %s state", async (cache_state, over, text) => {
    open({ checks: checks({ cache_state: cache_state as InstallationChecks["cache_state"], ...over }) });
    expect((await screen.findAllByRole("status"))[0]).toHaveTextContent(text);
    // /health ignores a derived layout, so the page does not claim it reports.
    if ("layout" in over) expect(screen.queryByText(/reports installation_checks_unknown/)).not.toBeInTheDocument();
  });

  it("names a derived layout and the fields of a layout file with errors", async () => {
    open({ checks: checks({
      layout: { source: "file", path: "/etc/synth-city/layout.toml", errors: ["agent_user: required field missing", "state_dir: not a directory (value hidden)"] },
      results: [result({ id: "layout.users", state: "unknown", evidence: { layout: "agent_user: required field missing" } }), result({ id: "layout.mode" })],
    }) });
    const banner = await screen.findByText(/has 2 errors/);
    expect(banner.closest("[role=status]")).toHaveTextContent("1 check is unknown because of this. The other 1 ran.");
    expect(screen.getByText("agent_user: required field missing", { selector: "li" })).toBeInTheDocument();
  });

  it("runs the checks now and reads the results again; a refused run is shown", async () => {
    const { requests } = open({});
    await settle();
    fireEvent.click((await screen.findAllByRole("button", { name: "Check now" }))[0]);
    await waitFor(() => expect(requests.some(request => request.path === "installation/checks/refresh" && request.method === "POST")).toBe(true));
    expect(requests.filter(request => request.path === "installation/checks").length).toBeGreaterThan(1);
  });

  it("sends the Director key on the read and shows a refusal as a message", async () => {
    setOperatorToken("fixture-key");
    const { fetch } = open({ status: 401 });
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter the Director key to continue.");
    const headers = fetch.mock.calls[0][1]?.headers as Record<string, string>;
    expect(headers["X-Synth-City-Operator-Token"]).toBe("fixture-key");
  });
});

describe("Settings in force", () => { // invariant
  it("shows secrets as set or not set only, notes a restart, and filters by name", async () => {
    open({}, "/installation?tab=settings");
    await screen.findByText("operator_token");
    const secret = screen.getByText("operator_token").closest("[role=row]") as HTMLElement;
    expect(within(secret).getByText("Set")).toBeInTheDocument();
    expect(within(secret).getByText("Restart needed: backend/.env changed (value not shown)")).toBeInTheDocument();
    expect(within(screen.getByText("github_token").closest("[role=row]") as HTMLElement).getByText("Not set")).toBeInTheDocument();
    expect(screen.getByText("Restart needed: backend/.env now says 9001")).toBeInTheDocument();
    expect(screen.getByText("2 changes need a restart")).toBeInTheDocument();
    expect(screen.getByText("Showing 4 of 4 settings. Secrets are never displayed, only whether they are set.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Filter"), { target: { value: "POR" } });
    expect(screen.getByText("port")).toBeInTheDocument();
    expect(screen.queryByText("host")).not.toBeInTheDocument();
    expect(screen.getByText(/Showing 1 of 4 settings/)).toBeInTheDocument();
  });

  it("opens from the tab and keeps Checks as the default", async () => {
    open({});
    await screen.findByRole("heading", { name: "Installation" });
    expect(screen.getByRole("tab", { name: "Checks" })).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByRole("tab", { name: "Settings in force" }));
    expect(await screen.findByText("operator_token")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Settings in force" })).toHaveAttribute("aria-selected", "true");
  });
});

describe("data the page cannot verify", () => { // invariant
  const passTile = () => screen.getByText("Passing").nextElementSibling;

  it("never shows a result as passing after a failed reread or when it is older than two intervals", async () => {
    const read: Read = { checks: checks({ counts: { required_failing: 0, unknown: 0, warn: 0, pass: 2 }, results: [result({}), result({ id: "layout.users" })] }) };
    open(read);
    await screen.findByText("Passing");
    expect(passTile()).toHaveTextContent("2");
    // The reread fails: the failure is shown and no result counts as passing.
    read.readStatus = 503;
    fireEvent.click(screen.getAllByRole("button", { name: "Check now" })[0]);
    expect(await screen.findByRole("alert")).toHaveTextContent("none of them counts as passing");
    expect(passTile()).toHaveTextContent("0");
    expect(screen.queryByText("Pass")).not.toBeInTheDocument();
    expect(screen.getAllByText("Unknown").length).toBeGreaterThan(0);
  });

  it("treats a result older than two intervals as unknown even when the server called it fresh", async () => {
    const old = new Date(Date.now() - 25 * 60_000).toISOString(); // the interval is 600 s: the limit is 20 minutes
    open({ checks: checks({ checked_at: old, counts: { required_failing: 0, unknown: 0, warn: 0, pass: 1 }, results: [result({ checked_at: old })] }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("older than two check intervals");
    expect(passTile()).toHaveTextContent("0");
    expect(screen.queryByText("Pass")).not.toBeInTheDocument();
  });

  it("removes the checks after a refused reread", async () => {
    const read: Read = {};
    open(read);
    await screen.findByRole("region", { name: "Secrets" });
    expect(screen.getByText(/layout file \/etc\/synth-city\/layout\.toml/)).toBeInTheDocument();
    read.readStatus = 401;
    fireEvent.click(screen.getAllByRole("button", { name: "Check now" })[0]);
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter the Director key to continue.");
    expect(screen.queryByRole("region", { name: "Secrets" })).not.toBeInTheDocument();
    // #2135: the header line (mode and layout file) goes with the checks, not only the check list.
    expect(screen.queryByText(/layout file \/etc\/synth-city\/layout\.toml/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Dedicated mode/)).not.toBeInTheDocument();
  });

  it("removes the settings after a refused reread", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "setInterval"] });
    const read: Read = {};
    open(read, "/installation?tab=settings");
    await settle();
    expect(screen.getByText("operator_token")).toBeInTheDocument();
    read.readStatus = 401;
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(screen.getByRole("alert")).toHaveTextContent("Enter the Director key to continue.");
    expect(screen.queryByText("operator_token")).not.toBeInTheDocument();
  });
});

describe("Settings in force when .env is not usable", () => { // invariant
  it.each([
    ["unreadable", [], /could not be read, so the source of each value and the changes waiting for a restart are not shown/],
    ["invalid", ["installation_check_interval_seconds"], /would refuse: installation_check_interval_seconds\..*A restart would fail/],
  ] as const)("says so when the file is %s", async (dotenv, invalid_fields, text) => {
    open({ settings: { ...SETTINGS, dotenv, invalid_fields: [...invalid_fields], restart_needed: 0 } }, "/installation?tab=settings");
    expect(await screen.findByRole("status")).toHaveTextContent(text);
  });

  it("lets long refused field names wrap (#2135)", async () => {
    const names = ["github_continuation_proposal_expiry_seconds", "port"];
    open({ settings: { ...SETTINGS, dotenv: "invalid", invalid_fields: names, restart_needed: 0 } }, "/installation?tab=settings");
    const status = await screen.findByRole("status");
    expect(within(status).getByText(names.join(", "))).toHaveClass("break-all");
  });
});

describe("Check now on a phone", () => {
  it("has a second Check now button below the first two counts, and either button runs the checks", async () => {
    const { requests } = open({});
    await screen.findByText("Passing");
    // Both buttons are in the DOM here, because jsdom has no CSS. The browser shows one of them (the e2e spec checks it).
    const buttons = screen.getAllByRole("button", { name: "Check now" });
    expect(buttons).toHaveLength(2);
    const grid = screen.getByText("Required failing").closest("div")!.parentElement!;
    expect([...grid.children].map(child => child.textContent?.replace(/\d+$/, ""))).toEqual(["Required failing", "Unknown", "Check now", "Warnings", "Passing"]);
    fireEvent.click(buttons[1]);
    await waitFor(() => expect(requests.some(request => request.path === "installation/checks/refresh" && request.method === "POST")).toBe(true));
  });

  it.each([
    ["the first read is still running", () => new Promise<Response>(() => {})],
    ["the first read failed", () => Promise.resolve(jsonResponse({ detail: "installation_checks_unknown" }, 503))],
    ["the first read was refused", () => Promise.resolve(jsonResponse({ detail: "operator_token_required" }, 401))],
  ])("keeps the header Check now visible on a phone when %s", async (_state, answer) => {
    fixtureFetch(route => (route === "installation/checks" ? answer() as unknown as Response : jsonResponse({})));
    renderRoute(<InstallationPage />, "/installation", "/installation");
    await settle();
    // With no counts on the page there is no second button, so this one is the only action. It is not hidden under md.
    const [only, ...others] = screen.getAllByRole("button", { name: "Check now" });
    expect(others).toHaveLength(0);
    expect(only.className).not.toMatch(/max-md:hidden/);
  });

  it("hides the header Check now on a phone only while the counts show their own", async () => {
    open({});
    await screen.findByText("Passing");
    const [header, grid] = screen.getAllByRole("button", { name: "Check now" });
    expect(header.className).toMatch(/max-md:hidden/);
    expect(grid.className).toMatch(/md:hidden/);
    expect(grid.className).not.toMatch(/max-md:hidden/);
  });
});
