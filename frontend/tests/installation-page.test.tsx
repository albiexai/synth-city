import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearOperatorToken, getOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { PermissionsProvider } from "../src/features/auth/usePermissions";
import { resetAuthState, useSessionGate } from "../src/features/auth/useSession";
import { clearUserSession, setUserSession } from "../src/lib/authHeaders";
import { resetFactoryReads } from "../src/features/factory/reads";
import { InstallationPage } from "../src/features/installation/InstallationPage";
import type { CheckResult, InstallationChecks, InstallationSettings } from "../src/features/installation/types";
import { fixtureFetch, jsonResponse, renderRoute, settle } from "./helpers/factory";
import { asAdmin, signedOut } from "./helpers/authStatus";

// #2229 (IH-4b-4): who is looking. The page reads mode and role; whyNot says why a fix cannot run.
const auth = vi.hoisted(() => ({
  mode: "session" as "emergency_key" | "session" | "signed_out",
  role: null as "admin" | "member" | null,
  blocked: null as string | null,
  session: false,
  known: true,
  credential: null as string | null,
  statusFailed: false,
  identityReadFinished: false,
  real: false, // true: the real permissions provider and auth state (V2 review of #2295), with the fetch answering auth/*
}));
vi.mock("@/features/auth/useSession", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/auth/useSession")>();
  return {
    ...actual,
    useAuthState: () => {
      const real = actual.useAuthState();
      return auth.real ? real : {
        status: null, me: null, session: auth.session, key: false, credential: auth.credential, known: auth.known,
        statusFailed: auth.statusFailed, identityReadFinished: auth.identityReadFinished,
      };
    },
  };
});
vi.mock("@/features/auth/usePermissions", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/auth/usePermissions")>();
  return {
    ...actual,
    usePermissions: () => {
      const real = actual.usePermissions();
      return auth.real ? real : {
        mode: auth.mode, role: auth.role, canAct: () => auth.blocked === null, whyNot: () => auth.blocked, refresh: async () => undefined,
      };
    },
  };
});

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
    { name: "operator_token", env_name: "OPERATOR_TOKEN", env_line: "OPERATOR_TOKEN=", secret: true, value: null, is_set: true, source: "dotenv", restart_needed: true, pending_value: null, pending_change: true },
    { name: "github_token", env_name: "GITHUB_TOKEN", env_line: "GITHUB_TOKEN=", secret: true, value: null, is_set: false, source: "default", restart_needed: false, pending_value: null, pending_change: false },
    { name: "port", env_name: "PORT", env_line: "PORT=8000", secret: false, value: "8000", source: "dotenv", is_set: true, restart_needed: true, pending_value: "9001", pending_change: false },
    { name: "host", env_name: "HOST", env_line: "HOST=127.0.0.1", secret: false, value: "127.0.0.1", source: "default", is_set: true, restart_needed: false, pending_value: null, pending_change: false },
  ],
};

type Read = {
  checks?: InstallationChecks; settings?: InstallationSettings; status?: number; readStatus?: number;
  previewStatus?: number; runStatus?: number; needKey?: { detail: string; status: number };
  auth?: Record<string, Response | (() => Response)>;
  phone?: unknown; phoneStatus?: number; // #2129: the Connect a phone read
};
const DESCRIPTION = "Refresh the installation checks and update their cached results.";
function open(read: Read, path = "/installation") {
  const clipboard = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: clipboard } });
  const fetched = fixtureFetch((route, _query, options) => {
    if (auth.real && route.startsWith("auth/")) {
      const answer = read.auth?.[route];
      return typeof answer === "function" ? answer() : answer ?? jsonResponse({ detail: "not_found" }, 404);
    }
    // #2285: with a Director key configured, every read is refused until the request carries the right key.
    if (read.needKey && new Headers(options?.headers).get("X-Synth-City-Operator-Token") !== "good-key") {
      return jsonResponse({ detail: read.needKey.detail }, read.needKey.status);
    }
    if (read.status) return jsonResponse({ detail: "operator_token_required" }, read.status);
    if (route === "installation/checks/refresh") return jsonResponse({ results: [] });
    if (route.startsWith("installation/fixes/")) {
      if (options?.method === "POST") {
        return read.runStatus ? jsonResponse({ detail: "installation_checks_unknown" }, read.runStatus) : jsonResponse({ result: {} });
      }
      return read.previewStatus
        ? jsonResponse({ detail: { code: "admin_required" } }, read.previewStatus)
        : jsonResponse({ action_id: decodeURIComponent(route.slice("installation/fixes/".length)), description: DESCRIPTION, scope_id: null });
    }
    // A later read that fails or is refused, after earlier reads succeeded.
    if (read.readStatus) return jsonResponse({ detail: read.readStatus === 401 ? "operator_token_required" : "installation_checks_unknown" }, read.readStatus);
    if (route === "installation/checks") return jsonResponse(read.checks ?? checks());
    if (route === "installation/settings") return jsonResponse(read.settings ?? SETTINGS);
    if (route === "installation/connect-phone") return jsonResponse(read.phone ?? { available: false }, read.phoneStatus ?? 200);
    return jsonResponse({}, options ? 404 : 404);
  });
  function Gate() { useSessionGate(); return null; }
  renderRoute(auth.real ? <><Gate /><PermissionsProvider><InstallationPage /></PermissionsProvider></> : <InstallationPage />, path, "/installation");
  return { ...fetched, clipboard };
}

beforeEach(() => {
  resetFactoryReads();
  asAdmin(); // only an admin views the page and runs its fixes
  Object.assign(auth, { mode: "session", role: "admin", blocked: null, session: true, known: true, credential: "session:test-session", statusFailed: false, identityReadFinished: false, real: false });
});
afterEach(() => { vi.useRealTimers(); cleanup(); resetFactoryReads(); clearOperatorToken(); clearUserSession(); resetAuthState(); vi.unstubAllGlobals(); });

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
    // An info fix shows text and no button. A one-click action fix shows its text and a preview button (#2229).
    const services = screen.getByRole("region", { name: "Services" });
    expect(within(services).getByText("Create a fresh backup from the operator interface.")).toBeInTheDocument();
    expect(within(services).queryByRole("button")).not.toBeInTheDocument();
    const teams = screen.getByRole("region", { name: "Teams" });
    expect(within(teams).getByText("Re-register the member")).toBeInTheDocument();
    expect(within(teams).getByRole("button", { name: "Preview fix" })).toBeInTheDocument();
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
    signedOut(); // the key is the subject: no session is held
    setOperatorToken("fixture-key");
    Object.assign(auth, { mode: "emergency_key", role: null, session: false, credential: null });
    const { fetch } = open({ status: 401 });
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter the Director key to continue.");
    const headers = fetch.mock.calls[0][1]?.headers as Record<string, string>;
    expect(headers["X-Synth-City-Operator-Token"]).toBe("fixture-key");
  });
});

describe("Settings in force", () => { // invariant
  const fakeSecret = "synthetic-copy-test-secret";
  const malformedSecret = {
    ...SETTINGS.rows[0], value: fakeSecret, pending_value: fakeSecret, env_line: `OPERATOR_TOKEN=${fakeSecret}`,
  };

  it("copies current and quoted assignments, and omits the secret even on a malformed row", async () => {
    const quoted = 'RenamedHost="Local # development"';
    const { clipboard } = open({ settings: { ...SETTINGS, rows: [
      malformedSecret,
      SETTINGS.rows[2],
      { ...SETTINGS.rows[3], env_name: "RenamedHost", value: "Local # development", env_line: quoted },
    ] } }, "/installation?tab=settings");
    const table = await screen.findByRole("table", { name: "Settings in force" });
    expect(within(table).getAllByRole("button", { name: /^Copy \.env line/ })).toHaveLength(3);
    fireEvent.click(within(table).getByRole("button", { name: "Copy .env line for PORT" }));
    fireEvent.click(within(table).getByRole("button", { name: "Copy .env line for RenamedHost" }));
    fireEvent.click(within(table).getByRole("button", { name: "Copy .env line for OPERATOR_TOKEN (secret value omitted)" }));
    await waitFor(() => expect(clipboard.mock.calls).toEqual([["PORT=8000"], [quoted], ["OPERATOR_TOKEN="]]));
    expect(table).not.toHaveTextContent(fakeSecret);
  });

  it.each(["missing", "rejected"])("offers a selected redacted line when clipboard access is %s", async (failure) => {
    const { clipboard } = open({ settings: { ...SETTINGS, rows: [malformedSecret] } }, "/installation?tab=settings");
    if (failure === "missing") {
      Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    } else {
      clipboard.mockRejectedValueOnce(new Error("denied"));
    }
    fireEvent.click(await screen.findByRole("button", { name: "Copy .env line for OPERATOR_TOKEN (secret value omitted)" }));
    const fallback = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "OPERATOR_TOKEN .env line" });
    expect(fallback).toHaveValue("OPERATOR_TOKEN=");
    // The page focuses the field in an effect. The field can be in the document before that effect runs.
    await waitFor(() => expect(fallback).toHaveFocus());
    expect(fallback.selectionStart).toBe(0);
    expect(fallback.selectionEnd).toBe("OPERATOR_TOKEN=".length);
    expect(fallback).toHaveAttribute("readonly");
  });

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

  it("says what forces a value", async () => {
    open({ settings: { ...SETTINGS, rows: [
      { ...SETTINGS.rows[1], name: "mail_capability_tokens_required", is_set: true, forced_by: "required sign-in" },
    ] } }, "/installation?tab=settings");
    expect(await screen.findByText("Forced to true by required sign-in")).toBeInTheDocument();
  });

  it("says that a retired setting is no longer used, and offers no line to copy", async () => {
    open({ settings: { ...SETTINGS, rows: [
      { ...SETTINGS.rows[1], name: "signin_required", env_name: "SIGNIN_REQUIRED", is_set: true, no_longer_used: true },
      { ...SETTINGS.rows[1], name: "github_token", env_name: "GITHUB_TOKEN" },
    ] } }, "/installation?tab=settings");
    const row = (await screen.findByText("signin_required")).closest("[role=row]") as HTMLElement;
    expect(within(row).getByText("No longer used. You can remove it.")).toBeInTheDocument();
    expect(within(row).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /Copy \.env line/ })).toHaveLength(1);
  });

  // #2129: the server decides who may see the code and when. The page shows what it is given, and nothing else.
  describe("Connect a phone", () => {
    const PAYLOAD = "synth-city://factory?url=https%3A%2F%2Ffactory.invalid&id=7d444840-9dc0-4f2e-8d6a-1b3f5c9e0a11&v=1";
    const SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2 2" class="segno"><path stroke="#000" d="M0 .5h1"/></svg>';
    const phone = { available: true, payload: PAYLOAD, svg: SVG };
    const asAdminSession = () => Object.assign(auth, { mode: "session", role: "admin", session: true });

    it("shows the code as an image and copies the same text", async () => {
      asAdminSession();
      const { clipboard } = open({ phone }, "/installation?tab=settings");
      const card = await screen.findByRole("region", { name: "Connect a phone" });
      expect(within(card).getByRole("img")).toHaveAttribute("src", `data:image/svg+xml;utf8,${encodeURIComponent(SVG)}`);
      expect(within(card).getByLabelText("Connection text")).toHaveValue(PAYLOAD);
      fireEvent.click(within(card).getByRole("button", { name: "Copy text" }));
      await waitFor(() => expect(clipboard).toHaveBeenCalledWith(PAYLOAD));
      expect(card.querySelector('svg[class="segno"], path[stroke="#000"]')).toBeNull(); // the server markup is never put in the page
    });

    it.each([
      ["says it is not available", { phone: { available: false } }],
      ["is refused", { phone: { detail: "admin_required" }, phoneStatus: 403 }],
      ["fails", { phone: { detail: "failed" }, phoneStatus: 500 }],
    ] as [string, Read][])("shows nothing when the read %s", async (_name, read) => {
      asAdminSession();
      open(read, "/installation?tab=settings");
      await screen.findByText("operator_token");
      await settle();
      expect(screen.queryByRole("region", { name: "Connect a phone" })).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Connection text")).not.toBeInTheDocument();
    });

    // A read that the browser cannot make with the right credential is refused (401), and the e2e guard fails on it.
    // So only an admin session asks.
    it.each([
      ["the Director key is the credential", { mode: "emergency_key", role: "admin", session: false }],
      ["nobody is signed in", { mode: "signed_out", role: null, session: false }],
      ["the role is not known yet", { mode: "session", role: null, session: true }],
    ] as [string, Partial<typeof auth>][])("makes no request and shows nothing when %s", async (_name, who) => {
      Object.assign(auth, who);
      const { requests } = open({ phone }, "/installation?tab=settings");
      await screen.findByText("operator_token");
      await settle();
      expect(requests.some((request) => request.path === "installation/connect-phone")).toBe(false);
      expect(screen.queryByRole("region", { name: "Connect a phone" })).not.toBeInTheDocument();
    });

    it("stays off the Checks tab", async () => {
      asAdminSession();
      const { requests } = open({ phone });
      await screen.findByRole("heading", { name: "Installation" });
      await settle();
      expect(screen.queryByRole("region", { name: "Connect a phone" })).not.toBeInTheDocument();
      expect(requests.some((request) => request.path === "installation/connect-phone")).toBe(false);
    });

    it("is reached from the Checks tab by a click on Settings in force", async () => {
      asAdminSession();
      open({ phone });
      await screen.findByRole("heading", { name: "Installation" });
      fireEvent.click(screen.getByRole("tab", { name: "Settings in force" }));
      expect(await screen.findByRole("region", { name: "Connect a phone" })).toBeInTheDocument();
    });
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

const ACTION = result({ id: "teams.members_registered", area: "teams", state: "warn", summary: "A member is not registered",
  fix: { kind: "action", text: "Run the checks again", action_id: "refresh_checks" } });
const teamsRegion = () => screen.getByRole("region", { name: "Teams" });
const previewButton = () => within(teamsRegion()).getByRole("button", { name: "Preview fix" });

describe("one-click fixes (#2229)", () => { // invariant
  it("previews then runs the fix with the typed confirmation, and reads the checks again", async () => {
    const { requests, fetch } = open({ checks: checks({ results: [ACTION] }) });
    await screen.findByRole("region", { name: "Teams" });
    expect(screen.queryByRole("note", { name: "Fixes need a key" })).not.toBeInTheDocument();
    fireEvent.click(previewButton());
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(DESCRIPTION)).toBeInTheDocument();
    const preview = requests.find(request => request.path === "installation/fixes/refresh_checks" && request.method === "GET");
    expect(preview?.query.get("preview")).toBe("1");
    const reads = requests.filter(request => request.path === "installation/checks").length;
    fireEvent.click(within(dialog).getByRole("button", { name: "Run fix" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const post = fetch.mock.calls.find(([url, options]) => String(url).includes("installation/fixes/refresh_checks") && options?.method === "POST");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ confirm: "FIX" });
    await waitFor(() => expect(requests.filter(request => request.path === "installation/checks").length).toBeGreaterThan(reads));
  });

  it("a signed-in admin needs no key: no notice even when the key is not configured, and the fix runs", async () => {
    Object.assign(auth, { mode: "session", role: "admin" });
    const { fetch } = open({ checks: checks({ results: [ACTION], operator_key_configured: false }) });
    await screen.findByRole("region", { name: "Teams" });
    expect(screen.queryByRole("note", { name: "Fixes need a key" })).not.toBeInTheDocument();
    expect(previewButton()).toBeEnabled();
    fireEvent.click(previewButton());
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText(DESCRIPTION);
    fireEvent.click(within(dialog).getByRole("button", { name: "Run fix" }));
    await waitFor(() => expect(fetch.mock.calls.some(([url, options]) => String(url).includes("installation/fixes/") && options?.method === "POST")).toBe(true));
  });

  it("encodes the action id in the preview path", async () => {
    const scoped = result({ ...ACTION, fix: { kind: "action", text: "Re-evaluate readiness", action_id: "rerun_activation_readiness:7" } });
    const { fetch } = open({ checks: checks({ results: [scoped] }) });
    await screen.findByRole("region", { name: "Teams" });
    fireEvent.click(previewButton());
    await screen.findByRole("dialog");
    await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).includes("installation/fixes/rerun_activation_readiness%3A7?preview=1"))).toBe(true));
  });

  it("a refused preview shows why and never runs the fix", async () => {
    const { fetch } = open({ checks: checks({ results: [ACTION] }), previewStatus: 403 });
    await screen.findByRole("region", { name: "Teams" });
    fireEvent.click(previewButton());
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Run fix" })).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Run fix" }));
    await settle();
    expect(fetch.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
  });

  it("a failed run keeps the dialog open with the error", async () => {
    open({ checks: checks({ results: [ACTION] }), runStatus: 503 });
    await screen.findByRole("region", { name: "Teams" });
    fireEvent.click(previewButton());
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText(DESCRIPTION);
    fireEvent.click(within(dialog).getByRole("button", { name: "Run fix" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("a viewer who may not act sees the reason on a disabled button", async () => {
    Object.assign(auth, { blocked: "Only an admin can do this." });
    open({ checks: checks({ results: [ACTION] }) });
    await screen.findByRole("region", { name: "Teams" });
    expect(previewButton()).toBeDisabled();
    expect(within(teamsRegion()).getByText("Only an admin can do this.")).toBeInTheDocument();
  });
});

describe("the Installation page with sign-in on (H8)", () => { // invariant
  it("a signed-in member sees one line and the page reads nothing", async () => {
    Object.assign(auth, { mode: "session", role: "member" });
    const { requests } = open({});
    expect(await screen.findByRole("status")).toHaveTextContent("Only admins can view the installation.");
    await settle();
    expect(requests.some(request => request.path.startsWith("installation/"))).toBe(false);
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  });

  it("with a stored session, reads nothing until who is signed in is known", async () => {
    Object.assign(auth, { role: null, known: false });
    const { requests } = open({});
    expect(await screen.findByText("Loading the installation checks…")).toBeInTheDocument();
    await settle();
    expect(requests.some(request => request.path.startsWith("installation/"))).toBe(false);
  });

  it.each([["session", "admin"], ["session", null]] as const)(
    "%s with role %s sees the page", async (mode, role) => {
      Object.assign(auth, { mode, role });
      open({});
      expect(await screen.findByRole("region", { name: "Secrets" })).toBeInTheDocument();
      expect(screen.queryByText("Only admins can view the installation.")).not.toBeInTheDocument();
    });
});

// #2285: with sign-in off and a key configured, a tab with no key must be able to enter one. A refresh round of the
// auth state must not blank the page or close an open fix.
describe("the Director key prompt and the auth refresh (#2285)", () => {
  it.each([
    ["operator_token_required", 401, null, true],
    ["operator_token_invalid", 401, "stale-key", true],
    ["user_session_invalid", 401, null, false],
    ["admin_required", 403, null, false],
  ] as const)("a read refused with %s (%s) %s offers the key prompt: %s", async (detail, status, stored, offers) => {
    if (offers) { // the key is the subject: no session is held
      signedOut();
      Object.assign(auth, { mode: stored ? "emergency_key" : "signed_out", role: null, session: false, credential: null });
    }
    if (stored) setOperatorToken(stored);
    const { fetch } = open({ needKey: { detail, status } });
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    const enter = screen.queryByRole("button", { name: "Enter the Director key" });
    if (!offers) { expect(enter).not.toBeInTheDocument(); return; }
    fireEvent.click(enter!);
    const dialog = await screen.findByRole("dialog", { name: "Director key" });
    if (stored) {
      expect(getOperatorToken()).toBeNull();
      expect(within(dialog).getByRole("alert")).toHaveTextContent("rejected");
    }
    fireEvent.change(within(dialog).getByLabelText(/^Director key/), { target: { value: "good-key" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));
    expect(await screen.findByRole("region", { name: "Secrets" })).toBeInTheDocument();
    const reads = fetch.mock.calls.filter(([url]) => String(url).endsWith("installation/checks"));
    expect(new Headers(reads.at(-1)?.[1]?.headers).get("X-Synth-City-Operator-Token")).toBe("good-key");
  });

  it.each([
    ["the same credential", "A", true],
    ["another credential", "B", false],
  ] as const)("a round with the identity unread keeps the page and the open fix for %s: %s", async (_name, next, keeps) => {
    Object.assign(auth, { mode: "session", role: "admin", session: true, known: true, credential: "A" });
    open({ checks: checks({ results: [ACTION] }) });
    await screen.findByRole("region", { name: "Teams" });
    fireEvent.click(previewButton());
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    Object.assign(auth, { known: false, credential: next });
    // The open fix dialog is modal, so the page behind it is hidden from the role queries.
    fireEvent.click(screen.getAllByRole("button", { name: "Check now", hidden: true })[0]);
    if (keeps) {
      await settle();
      expect(screen.getByRole("region", { name: "Teams", hidden: true })).toBeInTheDocument();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    } else {
      expect(await screen.findByText("Loading the installation checks…")).toBeInTheDocument();
    }
  });

  // V2 review of #2295: the page reads nothing for a stored session until the identity is read. When that read, or the
  // status read, ends in an error, the page reads and lets the server answer. The real provider and gate run here.
  it.each([
    ["the identity answers admin (control)", { "auth/status": () => jsonResponse({ signin_enabled: true, device_flow_enabled: false }), "auth/me": () => jsonResponse({ user_id: 1, github_login: "a", display_name: "A", role: "admin", credential: "session", directed_preset_ids: "all" }) }],
    ["the identity read fails", { "auth/status": () => jsonResponse({ signin_enabled: true, device_flow_enabled: false }), "auth/me": () => jsonResponse({ detail: "boom" }, 500) }],
    ["the status read fails", { "auth/status": () => jsonResponse({ detail: "boom" }, 500) }],
  ])("with a stored session, the page reads the checks when %s", async (_name, answers) => {
    auth.real = true;
    setUserSession("sess-1");
    resetAuthState();
    const { requests } = open({ auth: answers });
    expect(await screen.findByRole("region", { name: "Secrets" })).toBeInTheDocument();
    expect(requests.some(request => request.path === "installation/checks")).toBe(true);
  });
});
