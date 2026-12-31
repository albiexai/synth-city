import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Link, MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Permissions } from "@/features/auth/usePermissions";

const mocks = vi.hoisted(() => ({
  apiClient: vi.fn(),
  fetchAgentTeamPresets: vi.fn(),
  fetchTeamGithubScopes: vi.fn(),
  fetchTeamSupervisor: vi.fn(),
  fetchConfigurationObservation: vi.fn(),
  createAgentTeamPreset: vi.fn(),
  createTeamGithubScope: vi.fn(),
  launchAgentTeam: vi.fn(),
  planAgentTeamLaunch: vi.fn(),
  updateAgentTeamLeader: vi.fn(),
  updateAgentTeamPreset: vi.fn(),
  updateTeamGithubScope: vi.fn(),
  projects: [] as Array<{ name: string; path: string }>,
  getOperatorToken: vi.fn<() => string | null>(() => "synthetic-operator"),
  setOperatorToken: vi.fn(),
  clearOperatorToken: vi.fn(),
  permissions: {
    mode: "session", role: "admin", canAct: vi.fn(() => true), whyNot: () => null, refresh: async () => {},
  } as Permissions,
  ApiHttpError: class ApiHttpError extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.status = status;
    }
  },
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  apiClient: mocks.apiClient,
  ApiHttpError: mocks.ApiHttpError,
}));
vi.mock("@/contexts/ProjectContext", () => ({ useOptionalProjectContext: () => ({ projects: mocks.projects }) }));
vi.mock("@/features/auth/usePermissions", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/auth/usePermissions")>(),
  usePermissions: () => mocks.permissions,
}));
vi.mock("@/features/agent-teams/operatorAuth", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/agent-teams/operatorAuth")>(),
  getOperatorToken: mocks.getOperatorToken,
  setOperatorToken: mocks.setOperatorToken,
  clearOperatorToken: mocks.clearOperatorToken,
}));
vi.mock("@/features/agent-teams/api", () => ({
  createAgentTeamPreset: mocks.createAgentTeamPreset,
  createTeamGithubScope: mocks.createTeamGithubScope,
  fetchAgentTeamPresets: mocks.fetchAgentTeamPresets,
  fetchTeamGithubScopes: mocks.fetchTeamGithubScopes,
  fetchTeamSupervisor: mocks.fetchTeamSupervisor,
  fetchConfigurationObservation: mocks.fetchConfigurationObservation,
  launchAgentTeam: mocks.launchAgentTeam,
  planAgentTeamLaunch: mocks.planAgentTeamLaunch,
  updateAgentTeamLeader: mocks.updateAgentTeamLeader,
  updateAgentTeamPreset: mocks.updateAgentTeamPreset,
  updateTeamGithubScope: mocks.updateTeamGithubScope,
}));

import { RepositorySetupPage } from "../src/features/factory/RepositorySetupPage";
import { clearUserSession, setUserSession } from "../src/lib/authHeaders";
import { refreshCredentials } from "../src/features/auth/useSession";

describe("guided repository setup", () => {
  function resetSetupScenario() {
    cleanup();
    sessionStorage.clear();
    vi.clearAllMocks();
    // A signed-in admin: the page creates teams, which only an admin may do.
    setUserSession("fixture-session");
    mocks.projects = [];
    mocks.permissions.mode = "session";
    mocks.permissions.role = "admin";
    vi.mocked(mocks.permissions.canAct).mockReturnValue(true);
    mocks.getOperatorToken.mockReturnValue("synthetic-operator");
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.fetchTeamSupervisor.mockReset().mockResolvedValue({ actor_id: null });
    // Compatibility shim: the page reads one bounded observation. Tests keep
    // configuring the underlying preset and scope data sources.
    mocks.fetchConfigurationObservation.mockImplementation(async () => {
      const { presets } = await mocks.fetchAgentTeamPresets();
      const scopeLists = await Promise.all(
        presets.map((preset: { id: number }) => mocks.fetchTeamGithubScopes(preset.id)),
      );
      return {
        observed_at: "2026-10-05T00:00:00Z",
        complete: true,
        presets,
        scopes: scopeLists.flatMap((list: { scopes: never[] }) => list.scopes),
      };
    });
  }
  beforeEach(resetSetupScenario);
  // For the cases about the Director key: no session is held, so the key is what the page sends.
  function keyIsTheSubject() {
    clearUserSession();
    mocks.permissions.mode = "emergency_key";
  }

  // invariant
  it("opens with no dialog and no protected read, and asks for the Director key at Check access", async () => {
    keyIsTheSubject();
    let stored: string | null = null;
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mocks.apiClient.mockResolvedValue({
      status: "ready", observed_at: "2026-10-05T00:00:00Z", checks: {},
    });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    // The mount load uses the public reads of the Teams page. No key is asked.
    await waitFor(() => expect(mocks.fetchAgentTeamPresets).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mocks.fetchConfigurationObservation).not.toHaveBeenCalled();
    expect(mocks.apiClient).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Synth City needs the key to check access to this repository.")).toBeInTheDocument();
    expect(mocks.apiClient).not.toHaveBeenCalled();
    fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "fixture-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Use key" }));

    await waitFor(() => expect(mocks.apiClient).toHaveBeenCalledTimes(1));
    expect(mocks.setOperatorToken).toHaveBeenCalledWith("fixture-token");
  });

  // invariant
  it("selects the team named in the address, so Add a repository from a team starts there", async () => {
    mocks.apiClient.mockResolvedValue({ status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z", checks: {} });
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [
      { id: 6, name: "Other crew", autonomy_enabled: false, slots: [] },
      { id: 7, name: "Release crew", autonomy_enabled: true, slots: [] },
    ] });
    render(<MemoryRouter initialEntries={["/repositories/new?team_id=7"]}><RepositorySetupPage /></MemoryRouter>);
    await waitFor(() => expect(mocks.fetchAgentTeamPresets).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    expect(screen.getByLabelText("Team setup")).toHaveValue("existing");
    expect(screen.getByLabelText("Team")).toHaveValue("7");
  });

  // invariant
  it("ignores a team in the address that does not exist", async () => {
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [{ id: 6, name: "Other crew", autonomy_enabled: false, slots: [] }] });
    render(<MemoryRouter initialEntries={["/repositories/new?team_id=99"]}><RepositorySetupPage /></MemoryRouter>);
    await waitFor(() => expect(mocks.fetchAgentTeamPresets).toHaveBeenCalledTimes(1));
    expect(screen.queryByLabelText("Team")).not.toBeInTheDocument();
  });

  // invariant
  it("keeps the form when the key prompt is cancelled and offers Enter key", async () => {
    keyIsTheSubject();
    let stored: string | null = null;
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mocks.apiClient.mockResolvedValue({ status: "ready", observed_at: "2026-10-05T00:00:00Z", checks: {} });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));

    const notice = await screen.findByRole("status");
    expect(notice).toHaveTextContent("The Director key is needed to check access");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Repository owner")).toHaveValue("example");
    expect(screen.getByRole("button", { name: "Check access and labels" })).toBeEnabled();
    expect(mocks.apiClient).not.toHaveBeenCalled();

    fireEvent.click(within(notice).getByRole("button", { name: "Enter key" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "later-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Use key" }));
    await waitFor(() => expect(screen.queryByText(/The Director key is needed/)).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    await waitFor(() => expect(mocks.apiClient).toHaveBeenCalledTimes(1));
  });

  // invariant
  it("discards a preflight response when the checked draft changes", async () => {
    let resolveCheck: ((value: unknown) => void) | undefined;
    mocks.apiClient.mockImplementation(() => new Promise((resolve) => { resolveCheck = resolve; }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "dispatch-ready" } });
    fireEvent.change(screen.getByLabelText("Design label"), { target: { value: "design" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/changed-checkout" } });

    await waitFor(() => expect(mocks.apiClient).toHaveBeenCalledTimes(1));
    resolveCheck?.({
      status: "ready", checked_at: "2026-10-05T00:00:00Z",
      checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches" } },
    });

    // A configuration-only save stays available while checks have gaps.
    await waitFor(() => expect(screen.getByRole("button", { name: "Continue to configuration" })).toBeEnabled());
    // The response for the changed draft is discarded: no result panel appears.
    expect(screen.queryByText(/Current result:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Stale result/)).not.toBeInTheDocument();
  });

  // invariant
  it("keeps Save blocked after an uncertain create until fresh records can be selected", async () => {
    mocks.apiClient.mockResolvedValue({
      status: "ready", checked_at: "2026-10-05T00:00:00Z",
      checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches" } },
    });
    mocks.createAgentTeamPreset.mockRejectedValue(new Error("create response lost"));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/Fresh reads found 0 matching record/);
    expect(screen.getByText(/Keep this setup blocked/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save configuration" })).toBeDisabled();
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("saves separate worker routes and leaves the Leader without worker labels", async () => {
    mocks.apiClient.mockResolvedValue({
      status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
      checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
    });
    const team = {
      id: 12, name: "Synthetic team", autonomy_enabled: false, leader_slot_id: 101, updated_at: "2026-10-05T00:00:00Z",
      slots: [
        { id: 101, display_name: "Leader", enabled: true, provider: "codex-cli" },
        { id: 102, display_name: "Worker A", enabled: true, provider: "codex-cli" },
        { id: 103, display_name: "Worker B", enabled: true, provider: "codex-cli" },
      ],
    };
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.createTeamGithubScope.mockResolvedValue({
      id: 55, preset_id: 12, repo_owner: "example", repo_name: "synthetic-product", repo_path: "/synthetic/checkout",
      dispatch_label: "albiex-synth-city-ready", design_label: "albiex-synth-city-design", base_ref: "origin/HEAD",
      github_auth_mode: "ambient", enabled: false,
    });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A\nWorker B" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const workerA = screen.getByRole("group", { name: "Worker A" });
    const workerB = screen.getByRole("group", { name: "Worker B" });
    fireEvent.change(within(workerA).getByLabelText("Area labels, comma separated"), { target: { value: "backend" } });
    fireEvent.change(within(workerA).getByLabelText("Expertise"), { target: { value: "API" } });
    fireEvent.change(within(workerB).getByLabelText("Area labels, comma separated"), { target: { value: "frontend" } });
    fireEvent.change(within(workerB).getByLabelText("Expertise"), { target: { value: "UI" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/Team Synthetic team/);
    const slots = mocks.createAgentTeamPreset.mock.calls[0][0].slots;
    expect(slots[0]).toMatchObject({ role: "Leader", area_labels: [], expertise: null });
    expect(slots[1]).toMatchObject({ role: "Worker", area_labels: ["backend"], expertise: "API" });
    expect(slots[2]).toMatchObject({ role: "Worker", area_labels: ["frontend"], expertise: "UI" });
    expect(slots).toHaveLength(3);
    expect(mocks.createTeamGithubScope).toHaveBeenCalledWith(12, expect.objectContaining({
      merge_policy: "human", max_auto_merges_per_day: 0,
    }), expect.objectContaining({ kind: "session" }));
  });

  // invariant
  it("allows safe correction after a definite rejected create without latching", async () => {
    mocks.apiClient.mockResolvedValue({
      status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
      checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
    });
    mocks.createAgentTeamPreset.mockRejectedValue(new mocks.ApiHttpError("invalid team request", 422));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/invalid team request/);
    // A definite non-write needs no latch and allows safe correction or retry.
    expect(screen.queryByText(/Fresh reads found/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save configuration" })).toBeEnabled();
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
  });

  // invariant
  it.each([
    ["operator_token_not_required", true],
    ["operator_token_configured", false],
  ])("names the gaps and their remedies at Review, before saving, when the check says %s (#3195)", async (code, named) => {
    mocks.apiClient.mockImplementation((endpoint: string) => Promise.resolve(endpoint.startsWith("factory/setup-preflight") ? {
      status: "blocked", observed_at: "2026-10-05T00:00:00Z",
      checks: {
        operator_credential: { status: "ready", code, remedy: "No action is required for this check." },
        labels: { status: "blocked", code: "selected_labels_missing", remedy: "Create the labels." },
      },
    } : { members: [] }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));

    expect(screen.queryAllByText(/labels: blocked \(selected_labels_missing\)\. Remedy: Create the labels\./))
      .toHaveLength(named ? 1 : 0);
    expect(screen.queryByText(/operator_credential: ready/)).not.toBeInTheDocument();
  });

  it("keeps activation blocked while shared readiness has gaps", async () => {
    const preflight = {
      status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
      checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
    };
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve(preflight);
      if (endpoint.includes("activation-readiness")) {
        return Promise.resolve({
          status: "blocked", observed_at: "2026-10-05T00:00:00Z",
          blockers: [
            { code: "leader_binding_unauthenticated", message: "The current authenticated Leader binding is not confirmed." },
            { code: "owner_binding_missing", message: "A distinct eligible owner binding is required." },
          ],
        });
      }
      return Promise.resolve({ members: [] });
    });
    const team = {
      id: 12, name: "Synthetic team", autonomy_enabled: false, leader_slot_id: 101, updated_at: "2026-10-05T00:00:00Z",
      slots: [
        { id: 101, display_name: "Leader", enabled: true, provider: "codex-cli", role: "Leader", repo_path: "/synthetic/checkout", area_labels: [], expertise: null },
        { id: 102, display_name: "Worker A", enabled: true, provider: "codex-cli", role: "Worker", repo_path: "/synthetic/checkout", area_labels: [], expertise: null },
      ],
    };
    const scope = {
      id: 55, preset_id: 12, repo_owner: "example", repo_name: "synthetic-product", repo_path: "/synthetic/checkout",
      dispatch_label: "albiex-synth-city-ready", design_label: "albiex-synth-city-design", base_ref: "origin/HEAD",
      github_auth_mode: "ambient", github_auth_configured: true, github_poll_token_configured: true, enabled: false,
    };
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [scope] });
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue({
      can_launch: false, spawn_count: 0, reuse_count: 0, blocked_count: 1, plan_hash: "synthetic-plan",
      items: [{ slot_id: 102, slot_name: "Worker A", action: "blocked", block_code: "provider_unavailable", reasons: [], matching_session: null }],
    });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/Saved configuration/);
    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));

    await screen.findByText(/The current authenticated Leader binding is not confirmed/);
    expect(screen.getByText(/A distinct eligible owner binding is required/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/Enable team automation/));
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeDisabled();
  });

  const connectedRoster = {
    members: [
      { id: 1, status: "connected", team_preset_id: 12, team_slot_id: 101, sessions: [{ team_preset_id: 12, team_slot_id: 101, mailbox_status: "connected" }] },
      { id: 2, status: "connected", team_preset_id: 12, team_slot_id: 102, sessions: [{ team_preset_id: 12, team_slot_id: 102, mailbox_status: "connected" }] },
    ],
  };
  const readyPlan = {
    host_warning: "The host is low on memory. New work waits.",
    can_launch: true, spawn_count: 0, reuse_count: 2, blocked_count: 0, plan_hash: "synthetic-plan",
    items: [
      { slot_id: 101, slot_name: "Leader", action: "reuse", block_code: null, reasons: [], matching_session: { id: 1 } },
      { slot_id: 102, slot_name: "Worker A", action: "reuse", block_code: null, reasons: [], matching_session: { id: 2 } },
    ],
  };

  function teamFixture(autonomy: boolean) {
    return {
      id: 12, name: "Synthetic team", autonomy_enabled: autonomy, leader_slot_id: 101, updated_at: "2026-10-05T00:00:00Z",
      slots: [
        { id: 101, display_name: "Leader", enabled: true, provider: "codex-cli", role: "Leader", repo_path: "/synthetic/checkout", area_labels: [], expertise: null },
        { id: 102, display_name: "Worker A", enabled: true, provider: "codex-cli", role: "Worker", repo_path: "/synthetic/checkout", area_labels: [], expertise: null },
      ],
    };
  }

  function scopeFixture(id: number, presetId: number, enabled: boolean, repo: string, label: string) {
    return {
      id, preset_id: presetId, repo_owner: "example", repo_name: repo, repo_path: "/synthetic/checkout",
      dispatch_label: label, design_label: "albiex-synth-city-design", base_ref: "origin/HEAD",
      github_auth_mode: "ambient", github_auth_configured: true, github_poll_token_configured: true, enabled,
    };
  }

  async function reviewAutomaticSetup(teamId?: number, workerNames = "Worker A") {
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    if (teamId) {
      fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
      fireEvent.change(screen.getByLabelText("Team"), { target: { value: String(teamId) } });
    } else {
      fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
      fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: workerNames } });
    }
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(screen.getByText(/automatic merge requires an enabled verifier/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Merge policy"), { target: { value: "auto" } });
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    expect(screen.getByText(/automatic merge.*5 per day/i)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
  }

  // invariant
  it("saves a separate verifier and a positive cap for a new automatic scope", async () => {
    mockReadyPreflightAndRoster();
    const team = teamFixture(false);
    const createTeam = (input: { slots: typeof team.slots }) => ({
      ...team, leader_slot_id: null,
      slots: input.slots.map((slot, index) => ({ ...slot, id: 101 + index })),
    });
    mocks.createAgentTeamPreset.mockImplementation(async (input) => createTeam(input));
    mocks.updateAgentTeamLeader.mockImplementation(async () => ({
      ...createTeam(mocks.createAgentTeamPreset.mock.calls[0][0]), leader_slot_id: 101,
    }));
    mocks.createTeamGithubScope.mockImplementation(async (presetId, input) => ({ ...input, id: 55, preset_id: presetId }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await reviewAutomaticSetup();

    await screen.findByRole("heading", { name: "Saved configuration" });
    const [input] = mocks.createAgentTeamPreset.mock.calls[0];
    expect(input.autonomy_enabled).toBe(false);
    expect(input.slots).toHaveLength(3);
    expect(input.slots[2]).toMatchObject({ display_name: "Verifier", role: "verifier", enabled: true, area_labels: [], expertise: null });
    expect(mocks.updateAgentTeamLeader).toHaveBeenCalledWith(12, expect.objectContaining({
      leader_slot_id: 101, expected_leader_slot_id: null,
    }), expect.objectContaining({ kind: "session" }));
    expect(mocks.createTeamGithubScope).toHaveBeenCalledWith(12, expect.objectContaining({
      merge_policy: "auto", max_auto_merges_per_day: 5, enabled: false,
    }), expect.objectContaining({ kind: "session" }));
    expect(mocks.launchAgentTeam).not.toHaveBeenCalled();
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
  });

  // invariant
  it("rechecks the existing team's verifier before saving an automatic scope", async () => {
    mockReadyPreflightAndRoster();
    const team = teamFixture(true);
    const verifier = { ...team.slots[1], id: 103, role: "verifier", display_name: "Verifier" };
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [{ ...team, slots: [...team.slots, verifier] }] });
    mocks.fetchConfigurationObservation.mockResolvedValue({
      complete: true, presets: [{ ...team, slots: [...team.slots, { ...verifier, enabled: false }] }], scopes: [],
    });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await reviewAutomaticSetup(12);

    expect(await screen.findByRole("alert")).toHaveTextContent(/automatic merge requires an enabled verifier/i);
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
    expect(mocks.createAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
  });

  // invariant
  it("requires a separate PR owner for automatic setup with a new or existing team", async () => {
    for (const teamId of [undefined, 12]) {
      resetSetupScenario();
      try {
        mockReadyPreflightAndRoster();
        const team = teamFixture(false);
        const twoSlots = { ...team, slots: [team.slots[0], { ...team.slots[1], role: "verifier", display_name: "Verifier" }] };
        mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: teamId ? [twoSlots] : [] });
        mocks.createAgentTeamPreset.mockResolvedValue(twoSlots);
        mocks.createTeamGithubScope.mockResolvedValue({ ...scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready"), merge_policy: "auto", max_auto_merges_per_day: 5 });
        render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
        await reviewAutomaticSetup(teamId, "");

        expect(await screen.findByRole("alert")).toHaveTextContent(/automatic merge needs.*PR owner/i);
        expect(mocks.createAgentTeamPreset).not.toHaveBeenCalled();
        expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
      } catch (error) {
        throw new Error(`Scenario ${JSON.stringify(teamId)}`, { cause: error });
      }
    }
  });

  // invariant
  it("rechecks the verifier before retrying an automatic scope save with a new key", async () => {
    keyIsTheSubject();
    mockReadyPreflightAndRoster();
    let storedKey: string | null = "synthetic-operator";
    mocks.getOperatorToken.mockImplementation(() => storedKey);
    mocks.clearOperatorToken.mockImplementation(() => { storedKey = null; });
    mocks.setOperatorToken.mockImplementation((key: string) => { storedKey = key; });
    const team = teamFixture(true);
    const verifier = { ...team.slots[1], id: 103, role: "verifier", display_name: "Verifier" };
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [{ ...team, slots: [...team.slots, verifier] }] });
    mocks.createTeamGithubScope.mockRejectedValueOnce(new mocks.ApiHttpError("The Director key was rejected.", 401));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await reviewAutomaticSetup(12);

    const dialog = await screen.findByRole("dialog");
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "replacement-token" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/automatic merge requires an enabled verifier/i);
    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Reconcile uncertain create/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save configuration" })).toBeEnabled();
  });

  it("adds a suggested suite only through explicit selection and saves its edits", async () => {
    const team = teamFixture(false);
    const suite = { name: "Unit tests", workflow: "CI", job: "Unit tests", detector: "pytest", source_globs: ["**/test_*.py"] };
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.apiClient.mockResolvedValue({
      status: "ready", observed_at: "2026-10-05T00:00:00Z", checks: {},
      test_suite_suggestions: [suite],
    });
    mocks.createTeamGithubScope.mockImplementation(async (presetId, input) => ({ ...input, id: 55, preset_id: presetId }));
    render(<MemoryRouter initialEntries={["/repositories/new?team_id=12"]}><RepositorySetupPage /></MemoryRouter>);

    await waitFor(() => expect(mocks.fetchAgentTeamPresets).toHaveBeenCalled());
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    await screen.findByText(/Current result/);
    expect(JSON.parse(mocks.apiClient.mock.calls[0][1].body).include_suite_suggestions).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Continue to configuration" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Skip optional steps" }));

    expect(screen.queryByLabelText("Suite name")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add suggested Unit tests" }));
    expect(screen.getByLabelText("Suite name")).toHaveValue("Unit tests");
    fireEvent.change(screen.getByLabelText("Suite name"), { target: { value: "Python unit" } });
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByRole("heading", { name: "Saved configuration" });
    expect(mocks.createTeamGithubScope).toHaveBeenCalledWith(12, expect.objectContaining({
      test_suites: [{ ...suite, name: "Python unit", report_glob: null, artifact_glob: null, source_regex: null }],
    }), expect.objectContaining({ kind: "session" }));
  });

  async function runDraftToSavedSetup() {
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);
  }

  it.each(["Director", "new observation", "changed credential", "admin without directorship", "member Director"] as const)(
    "binds installation warning acknowledgement to the authorized current review (%s)", async (variant) => {
      const observedAt = "2026-12-10T18:02:00Z";
      const warningCode = "services.backup_age";
      const savedScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
      const acknowledgement = {
        code: warningCode, acknowledged: true, acknowledged_by: "Fixture Director",
        acknowledged_at: observedAt, reason: "<b>Server-returned reason</b>",
      };
      let finish!: (value: typeof acknowledgement) => void;
      const pending = new Promise<typeof acknowledgement>((resolve) => { finish = resolve; });
      let reads = 0;
      setUserSession("synthetic-readiness-admin");
      mocks.permissions.mode = "session";
      mocks.permissions.role = variant === "member Director" ? "member" : "admin";
      vi.mocked(mocks.permissions.canAct).mockImplementation((holder, presetId) =>
        holder === "team_director" && presetId === 12 && variant !== "admin without directorship");
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [teamFixture(true)] });
      mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [savedScope] });
      mocks.apiClient.mockImplementation((endpoint: string) => {
        if (endpoint === "factory/setup-preflight") return Promise.resolve({ status: "ready", observed_at: observedAt, checks: {} });
        if (endpoint === "agent-teams/github-scopes/55/activation-readiness") return Promise.resolve({
          status: "ready", observed_at: observedAt, blockers: [], cache_state: "fresh",
          would_block: [{ code: "github.ci_on_base", state: "fail", summary: "CI should run on the base", checked_at: null }],
          warnings: [{
            ...acknowledgement, state: "warn", checked_at: null, acknowledged: false, reason: null,
            summary: reads++ === 0 ? "Backup is overdue" : "Backup needs another check",
          }],
        });
        if (endpoint === `agent-teams/github-scopes/55/readiness-warnings/${warningCode}/acknowledge`) return pending;
        throw new Error(`Unexpected fixture endpoint: ${endpoint}`);
      });
      const app = <MemoryRouter><RepositorySetupPage /></MemoryRouter>;
      const view = render(app);
      await runDraftToSavedSetupWithExistingTeam(12);
      fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
      await waitFor(() => expect(mocks.apiClient).toHaveBeenCalledWith(
        "agent-teams/github-scopes/55/activation-readiness",
        expect.objectContaining({ headers: { "X-Synth-City-User-Session": "synthetic-readiness-admin" } }),
      ));
      await waitFor(() => expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeEnabled());
      if (variant === "member Director") {
        expect(screen.queryByText("Backup is overdue")).not.toBeInTheDocument();
        return;
      }

      expect(await screen.findByText("CI should run on the base")).toBeVisible();
      const open = screen.getByRole("button", { name: "Acknowledge Backup is overdue" });
      if (variant === "admin without directorship") {
        expect(open).toBeDisabled();
        expect(screen.getAllByText(/Only a Director of this team/)).toHaveLength(1);
        fireEvent.click(open);
        expect(screen.queryByRole("textbox", { name: /Why is this acceptable/ })).not.toBeInTheDocument();
        return;
      }

      fireEvent.click(open);
      const form = screen.getByRole("form", { name: "Acknowledge Backup is overdue" });
      fireEvent.change(within(form).getByRole("textbox"), { target: { value: "  An operator reason  " } });
      fireEvent.click(within(form).getByRole("button", { name: "Acknowledge" }));
      expect(mocks.apiClient).toHaveBeenCalledWith(
        `agent-teams/github-scopes/55/readiness-warnings/${warningCode}/acknowledge`,
        { method: "POST", headers: { "X-Synth-City-User-Session": "synthetic-readiness-admin" }, body: JSON.stringify({ reason: "An operator reason" }) },
      );
      if (variant === "new observation") {
        fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
        expect(await screen.findByText("Backup needs another check")).toBeVisible();
      } else if (variant === "changed credential") {
        setUserSession("another-synthetic-readiness-admin");
        view.rerender(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
        expect(screen.queryByText("Backup is overdue")).not.toBeInTheDocument();
      }
      await act(async () => { finish(acknowledgement); await pending; });
      if (variant === "Director") {
        expect(await screen.findByText(acknowledgement.reason)).toBeVisible();
        expect(screen.getByText(/Acknowledged by Fixture Director/)).toBeVisible();
      } else {
        expect(screen.queryByText(acknowledgement.reason)).not.toBeInTheDocument();
      }
      expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
      expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
    },
  );

  it.each(["changed saved scope", "configuration read refused"] as const)(
    "clears stale installation advisories when renewed activation review fails (%s)", async (failure) => {
      const observedAt = "2026-12-10T18:02:00Z";
      const originalScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
      let savedScope = originalScope;
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [teamFixture(true)] });
      mocks.fetchTeamGithubScopes.mockImplementation(async () => ({ scopes: [savedScope] }));
      mocks.apiClient.mockImplementation((endpoint: string) => {
        if (endpoint === "factory/setup-preflight") return Promise.resolve({ status: "ready", observed_at: observedAt, checks: {} });
        if (endpoint === "agent-teams/github-scopes/55/activation-readiness") return Promise.resolve({
          status: "ready", observed_at: observedAt, blockers: [], cache_state: "fresh", would_block: [],
          warnings: [{
            code: "services.backup_age", summary: "Backup is overdue", state: "warn", checked_at: null,
            acknowledged: false, acknowledged_by: null, acknowledged_at: null, reason: null,
          }],
        });
        throw new Error(`Unexpected fixture endpoint: ${endpoint}`);
      });
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      await runDraftToSavedSetupWithExistingTeam(12);

      const review = screen.getByRole("button", { name: "Review before switching on" });
      fireEvent.click(review);
      fireEvent.click(await screen.findByRole("button", { name: "Acknowledge Backup is overdue" }));
      expect(screen.getByRole("form", { name: "Acknowledge Backup is overdue" })).toBeVisible();
      if (failure === "changed saved scope") {
        savedScope = { ...originalScope, repo_name: "a-different-repository" };
      } else {
        mocks.fetchConfigurationObservation.mockRejectedValueOnce(new Error("Configuration could not be refreshed."));
      }

      fireEvent.click(review);
      expect(await screen.findByRole("alert")).toHaveTextContent(failure === "changed saved scope"
        ? "The selected scope changed or no longer matches this draft."
        : "Configuration could not be refreshed.");
      expect(screen.queryByRole("region", { name: "Warnings" })).not.toBeInTheDocument();
      expect(screen.queryByText("Backup is overdue")).not.toBeInTheDocument();
      expect(screen.queryByRole("form", { name: "Acknowledge Backup is overdue" })).not.toBeInTheDocument();
      expect(mocks.apiClient.mock.calls.filter(([endpoint]) => endpoint.endsWith("/activation-readiness"))).toHaveLength(1);
      expect(mocks.apiClient.mock.calls.some(([endpoint]) => endpoint.includes("/readiness-warnings/"))).toBe(false);
    },
  );

  // invariant
  // The controller compares ready labels with casefold(): GitHub has one label for both spellings (#3731).
  it.each([
    ["shared-label", "shared-label"], ["shared-label", "Shared-Label"], ["straße", "STRASSE"],
  ])("shows an external collision for a scope resumed by team activation and requires acknowledgement (%s, %s)", async (ours, theirs) => {
    const team = teamFixture(false);
    const externalTeam = { id: 20, name: "External team", autonomy_enabled: true, leader_slot_id: 201, updated_at: "2026-10-05T00:00:00Z", slots: [] };
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    const sibling = scopeFixture(56, 12, true, "other-repo", ours);
    const external = scopeFixture(77, 20, true, "other-repo", theirs);
    const allScopes = [ownScope, sibling, external];
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
        status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
        checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
      });
      if (endpoint.includes("activation-readiness")) {
        return Promise.resolve({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });
      }
      return Promise.resolve(connectedRoster);
    });
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team, externalTeam] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) => Promise.resolve({ scopes: allScopes.filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByText(/Team activation overlaps/);
    expect(screen.getByText(/Prospective overlap/)).toBeInTheDocument();
    expect(screen.getByText(/This can dispatch the same issue more than once/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/Enable team automation/));
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /Prospective overlap/ }));
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeEnabled();
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
  });

  it.each([
    ["Albiex-Synth-City-Ready", "team 20/scope 77"],
    ["albıex-synth-city-ready", "none found in loaded data"], // casefold() keeps the dotless i apart from i
  ])("names a potential overlap for the ready label %s as the controller does", async (label, expected) => {
    mockReadyPreflightAndRoster();
    const externalTeam = { id: 20, name: "External team", autonomy_enabled: true, leader_slot_id: 201, updated_at: "2026-10-05T00:00:00Z", slots: [] };
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [externalTeam] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [scopeFixture(77, 20, true, "synthetic-product", label)] });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    const next = screen.getByRole("button", { name: "Continue to configuration" });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(screen.getByText(/Potential enabled overlaps/)).toHaveTextContent(expected);
  });

  // invariant
  it("invalidates acknowledgements when a collision appears after the activation review", async () => {
    const team = teamFixture(true);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    const externalTeam = { id: 20, name: "External team", autonomy_enabled: true, leader_slot_id: 201, updated_at: "2026-10-05T00:00:00Z", slots: [] };
    let scopes = [ownScope];
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
        status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
        checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
      });
      if (endpoint.includes("activation-readiness")) {
        return Promise.resolve({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });
      }
      return Promise.resolve(connectedRoster);
    });
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team, externalTeam] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) => Promise.resolve({ scopes: scopes.filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByRole("button", { name: "Switch on this repository" });
    expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeEnabled();

    // A conflicting external scope appears between review and activation.
    scopes = [ownScope, scopeFixture(77, 20, true, "synthetic-product", "albiex-synth-city-ready")];
    fireEvent.click(screen.getByRole("button", { name: "Switch on this repository" }));

    await screen.findByText(/changed after the checks/);
    expect(screen.getByText(/Prospective overlap/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeDisabled();
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
  });

  async function runDraftToSavedSetupWithExistingTeam(teamId: number) {
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    const continueButton = screen.getByRole("button", { name: "Continue to configuration" });
    await waitFor(() => expect(continueButton).toBeEnabled());
    fireEvent.click(continueButton);
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: String(teamId) } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);
  }

  function mockReadyPreflightAndRoster() {
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
        status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
        checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
      });
      if (endpoint.includes("activation-readiness")) {
        return Promise.resolve({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });
      }
      return Promise.resolve(connectedRoster);
    });
  }

  // invariant
  it("keeps the active team unchanged and saves the new scope disabled (V28)", async () => {
    const team = teamFixture(true);
    const siblingA = scopeFixture(56, 12, true, "other-repo-a", "label-a");
    const siblingB = scopeFixture(57, 12, true, "other-repo-b", "label-b");
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [siblingA, siblingB].filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockResolvedValue(newScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);

    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
    expect(mocks.createTeamGithubScope.mock.calls[0][1]).toMatchObject({
      enabled: false, merge_policy: "human", max_concurrent_dispatched: 1,
      dispatch_label: "albiex-synth-city-ready", design_label: "albiex-synth-city-design",
      max_verification_retries: 1, max_auto_merges_per_day: 0,
    });
    // V28: policies, autonomy, Leader and existing scopes stay untouched.
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamLeader).not.toHaveBeenCalled();
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
    expect(screen.getByText(/Repository record #55 is disabled/)).toBeInTheDocument();
  });

  // invariant
  it("recovers an interrupted save without duplicating the disabled scope (V28)", async () => {
    const team = teamFixture(true);
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    let saved = false;
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: (saved ? [newScope] : []).filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockImplementation(() => {
      saved = true;
      return Promise.reject(new mocks.ApiHttpError("transport reset", 0));
    });
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/Reconcile uncertain create/);
    expect((await screen.findAllByText(/Do not repeat the create request/)).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: /Use Repository record #55/ }));
    await screen.findByText(/Saved configuration/);
    // V28: no duplicate create, and the recovered scope stays disabled.
    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/Repository record #55 is disabled/)).toBeInTheDocument();
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
  });

  // invariant
  it("recovers a rejected third-scope save on an active team with two scopes (V28)", async () => {
    const team = teamFixture(true);
    const siblingA = scopeFixture(56, 12, true, "other-repo-a", "label-a");
    const siblingB = scopeFixture(57, 12, true, "other-repo-b", "label-b");
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    let persisted = false;
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) => Promise.resolve({
      scopes: (persisted ? [siblingA, siblingB, newScope] : [siblingA, siblingB])
        .filter((item) => item.preset_id === teamId),
    }));
    mocks.createTeamGithubScope.mockImplementation(() => {
      // The save persists server-side, then its response is rejected.
      persisted = true;
      return Promise.reject(new mocks.ApiHttpError("transport reset", 0));
    });
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    // Actual recovery controls with fresh reads select the created scope.
    await screen.findByText(/Reconcile uncertain create/);
    fireEvent.click(screen.getByRole("button", { name: /Use Repository record #55/ }));
    await screen.findByText(/Saved configuration/);
    // No second creation and no unrelated writes.
    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamLeader).not.toHaveBeenCalled();
    expect(screen.getByText(/Repository record #55 is disabled/)).toBeInTheDocument();

    // Unrelated state is unchanged: no write touched the siblings and the
    // recovery used fresh reads that still observe both existing scopes.
    const scopeReads = mocks.fetchTeamGithubScopes.mock.calls.length;
    expect(scopeReads).toBeGreaterThanOrEqual(3);
    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByText(/Scopes affected or overlapping:/);
    // The affected list is scope-only: the new scope, with no resumed siblings
    // on the already-active team.
    expect(screen.getByText(/team 12\/scope 55/)).toBeInTheDocument();
    expect(screen.queryByText(/team 12\/scope 56/)).not.toBeInTheDocument();
    expect(screen.queryByText(/team 12\/scope 57/)).not.toBeInTheDocument();
  });

  // invariant
  it("refuses an existing team without explicit Leader and never pauses it (V28)", async () => {
    const team = { ...teamFixture(true), leader_slot_id: null };
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/has no explicit Leader assignment/);
    // V28: a blocked role edit never pauses the team or writes configuration.
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamLeader).not.toHaveBeenCalled();
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
  });


  async function runToUncertainLaunchSetupWithPlanConflict() {
    const team = teamFixture(false);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [ownScope].filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    const conflict = new mocks.ApiHttpError("Launch plan changed; review the latest plan before launching", 409);
    (conflict as { code?: string; provenNonWrite?: boolean }).code = "plan_conflict";
    (conflict as { code?: string; provenNonWrite?: boolean }).provenNonWrite = true;
    mocks.launchAgentTeam.mockRejectedValue(conflict);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review current launch plan" }));
    await screen.findByText(/Plan ready/);
    expect(screen.getByText(readyPlan.host_warning)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Launch reviewed slots" }));
  }


  async function runToUncertainLaunchSetupWithUnmarkedConflict() {
    const team = teamFixture(false);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [ownScope].filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    const conflict = new mocks.ApiHttpError("The selected pane changed; review a new launch plan", 409);
    (conflict as { code?: string }).code = "plan_conflict";
    mocks.launchAgentTeam.mockRejectedValue(conflict);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review current launch plan" }));
    await screen.findByText(/Plan ready/);
    fireEvent.click(screen.getByRole("button", { name: "Launch reviewed slots" }));
  }

  async function runToUncertainLaunch() {
    const team = teamFixture(false);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [ownScope].filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    mocks.launchAgentTeam.mockRejectedValue(new Error("transport reset"));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review current launch plan" }));
    await screen.findByText(/Plan ready/);
    fireEvent.click(screen.getByRole("button", { name: "Launch reviewed slots" }));
    await screen.findByText(/Launch outcome needs operator reconciliation/);
  }

  // #2089 (V2 review 274): the page holds the stored key, but while a session is stored it plans and launches with the
  // session, and a refused session is not a refused key.
  it("plans, launches and reconciles with a session alone", async () => {
    mocks.getOperatorToken.mockReturnValue(null);
    setUserSession("sess-1");
    try {
      await runToUncertainLaunch();
      await waitFor(() => expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1));
      const session = { kind: "session", token: "sess-1" };
      expect(mocks.planAgentTeamLaunch.mock.calls[0][2]).toEqual(session);
      expect(mocks.launchAgentTeam.mock.calls[0][2]).toEqual(session);
      expect(screen.queryByRole("button", { name: "Enter key" })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Reconcile current sessions" }));
      await waitFor(() => expect(mocks.planAgentTeamLaunch).toHaveBeenCalledTimes(2));
      expect(mocks.planAgentTeamLaunch.mock.calls[1][2]).toEqual(session);
    } finally {
      clearUserSession();
    }
  });

  /** The activation scenario with a session stored: every protected call the page makes goes with the session. */
  async function runActivationWithSession(teamAutomation: boolean) {
    const team = teamFixture(teamAutomation);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [ownScope].filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.updateAgentTeamPreset.mockResolvedValue({ ...team, autonomy_enabled: true });
    mocks.updateTeamGithubScope.mockResolvedValue({ ...ownScope, enabled: true });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();
    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByRole("button", { name: "Switch on this repository" });
  }
  const sessionHeaders = { "X-Synth-City-User-Session": "sess-1" };
  /** The page's own protected POSTs (the preflight checks) carried the session alone. */
  const preflightPosts = () => mocks.apiClient.mock.calls.filter(([endpoint, options]) =>
    String(endpoint).startsWith("factory/setup-preflight") && (options as RequestInit | undefined)?.method === "POST");

  it("enables team automation with a session alone", async () => {
    mocks.getOperatorToken.mockReturnValue(null);
    setUserSession("sess-1");
    try {
      await runActivationWithSession(false);
      mocks.apiClient.mockClear();
      fireEvent.click(screen.getByLabelText(/Enable team automation\. This also/));
      fireEvent.click(screen.getByRole("button", { name: "Switch on the team" }));
      await waitFor(() => expect(mocks.updateAgentTeamPreset).toHaveBeenCalled());
      expect(mocks.updateAgentTeamPreset.mock.calls.at(-1)![2]).toEqual({ kind: "session", token: "sess-1" });
      expect(preflightPosts().length).toBeGreaterThan(0);
      for (const [, options] of preflightPosts()) expect((options as RequestInit).headers).toEqual(sessionHeaders);
    } finally {
      clearUserSession();
    }
  });

  it("enables the scope with a session alone", async () => {
    mocks.getOperatorToken.mockReturnValue(null);
    setUserSession("sess-1");
    try {
      await runActivationWithSession(true);
      mocks.apiClient.mockClear();
      fireEvent.click(screen.getByRole("button", { name: "Switch on this repository" }));
      await waitFor(() => expect(mocks.updateTeamGithubScope).toHaveBeenCalled());
      expect(mocks.updateTeamGithubScope.mock.calls.at(-1)![2]).toEqual({ kind: "session", token: "sess-1" });
      expect(preflightPosts().length).toBeGreaterThan(0);
      for (const [, options] of preflightPosts()) expect((options as RequestInit).headers).toEqual(sessionHeaders);
    } finally {
      clearUserSession();
    }
  });

  it("a refused session keeps the stored key and opens no key prompt", async () => {
    setUserSession("sess-1");
    try {
      mockReadyPreflightAndRoster();
      mocks.fetchConfigurationObservation.mockRejectedValue(new mocks.ApiHttpError("The session was refused.", 401));
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
      fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await waitFor(() => expect(mocks.fetchConfigurationObservation).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(mocks.fetchConfigurationObservation).toHaveBeenCalledTimes(1);
      expect(mocks.fetchConfigurationObservation.mock.calls[0][0]).toEqual({ kind: "session", token: "sess-1" });
      expect(mocks.clearOperatorToken).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: /Director key/ })).not.toBeInTheDocument();
    } finally {
      clearUserSession();
    }
  });

  // invariant
  it("freezes the original launch request after an uncertain outcome (V21)", async () => {
    await runToUncertainLaunch();
    expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1);

    // The slot selection is frozen while the outcome is uncertain.
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    mocks.planAgentTeamLaunch.mockClear();
    mocks.planAgentTeamLaunch.mockResolvedValue({
      can_launch: false, spawn_count: 0, reuse_count: 0, blocked_count: 1, plan_hash: "synthetic-plan",
      items: [{ slot_id: 102, slot_name: "Worker A", action: "blocked", block_code: "provider_unavailable", reasons: [], matching_session: null }],
    });
    fireEvent.click(screen.getByRole("button", { name: "Reconcile current sessions" }));

    await screen.findByText(/Keep launch blocked/);
    const reconcileArgs = mocks.planAgentTeamLaunch.mock.calls.at(-1)?.[1] as { slot_ids: number[] };
    expect(reconcileArgs.slot_ids).toEqual([102]);
    expect(screen.getByText(/synthetic-plan/)).toBeInTheDocument();
    expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("confirms reconciliation only when every frozen slot has a session (V21)", async () => {
    await runToUncertainLaunch();
    mocks.planAgentTeamLaunch.mockResolvedValue({
      can_launch: true, spawn_count: 0, reuse_count: 1, blocked_count: 0, plan_hash: "synthetic-plan",
      items: [{ slot_id: 102, slot_name: "Worker A", action: "reuse", block_code: null, reasons: [], matching_session: { id: 2 } }],
    });
    fireEvent.click(screen.getByRole("button", { name: "Reconcile current sessions" }));
    await screen.findByRole("button", { name: "Confirm reconciled sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Confirm reconciled sessions" }));

    await screen.findByText(/Current sessions were reconciled/);
    expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1);
    // Confirmation clears the frozen request and requires a fresh launch plan.
    expect(screen.queryByRole("button", { name: "Launch reviewed slots" })).not.toBeInTheDocument();
  });

  // invariant
  it("requires a fresh reviewed plan after a proven plan conflict (P04)", async () => {
    await runToUncertainLaunchSetupWithPlanConflict();
    await screen.findByText(/Review a new launch plan before launching/);
    // Proven pre-write conflict: no uncertain latch and no reconciliation path.
    expect(screen.queryByText(/Launch outcome needs operator reconciliation/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reconcile current sessions" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review current launch plan" })).toBeEnabled();
    expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("discards a late launch-plan response after the selection changes (P04)", async () => {
    const team = teamFixture(false);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [ownScope].filter((item) => item.preset_id === teamId) }));
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    let resolvePlan: ((value: unknown) => void) | undefined;
    mocks.planAgentTeamLaunch.mockImplementation(() => new Promise((resolve) => { resolvePlan = resolve; }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetup();
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review current launch plan" }));
    await waitFor(() => expect(mocks.planAgentTeamLaunch).toHaveBeenCalledTimes(1));

    // The slot selection changes while the plan response is still in flight.
    fireEvent.click(screen.getByRole("checkbox", { name: /Worker A/ }));
    resolvePlan?.(readyPlan);

    await screen.findByText(/Inputs changed while the launch plan was built/);
    expect(screen.queryByText(/Plan ready/)).not.toBeInTheDocument();
  });

  // invariant
  it("blocks readiness on an incomplete observation without omitting collisions (P04)", async () => {
    const team = teamFixture(true);
    const externalTeam = { id: 20, name: "External team", autonomy_enabled: true, leader_slot_id: 201, updated_at: "2026-10-05T00:00:00Z", slots: [] };
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    const external = scopeFixture(77, 20, true, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team, externalTeam] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [ownScope, external] });
    mocks.fetchConfigurationObservation.mockResolvedValue({
      observed_at: "2026-10-05T00:00:00Z", complete: false, presets: [team, externalTeam], scopes: [ownScope, external],
    });
    mocks.createTeamGithubScope.mockResolvedValue(ownScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByText(/The configuration check is incomplete/);
    // Observed collisions are still shown while readiness is blocked.
    expect(screen.getByText(/Prospective overlap/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeDisabled();
  });

  // invariant
  it("blocks the write when the final observation turns incomplete (P04)", async () => {
    const team = teamFixture(true);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [ownScope] });
    let incomplete = false;
    mocks.fetchConfigurationObservation.mockImplementation(async () => {
      const { presets } = await mocks.fetchAgentTeamPresets();
      const scopes = (await mocks.fetchTeamGithubScopes(12)).scopes;
      return { observed_at: "2026-10-05T00:00:00Z", complete: !incomplete, presets, scopes };
    });
    mocks.createTeamGithubScope.mockResolvedValue(ownScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    mocks.updateTeamGithubScope.mockResolvedValue({ ...ownScope, enabled: true });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);
    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByRole("button", { name: "Switch on this repository" });

    // A complete-to-incomplete final read must block the write even when the
    // truncated snapshot matches the reviewed set.
    incomplete = true;
    fireEvent.click(screen.getByRole("button", { name: "Switch on this repository" }));
    await screen.findByText(/The final configuration check is incomplete/);
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
  });

  // invariant
  it("shows saved-stage preflight details with gaps and remedies (P04)", async () => {
    mockReadyPreflightAndRoster();
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
        status: "blocked", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
        checks: {
          checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "No action is required for this check." },
          labels: { status: "blocked", code: "selected_labels_missing", remedy: "Create the selected label on the repository, then run this check again." },
        },
      });
      if (endpoint.includes("activation-readiness")) {
        return Promise.resolve({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });
      }
      return Promise.resolve(connectedRoster);
    });
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(teamFixture(false));
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);

    // Saved-stage preflight details remain visible with timestamps, gaps, remedies.
    expect(screen.getByText(/Saved-stage preflight/)).toBeInTheDocument();
    expect(screen.getByText(/checkout_identity: ready \(checkout_identity_matches\)/)).toBeInTheDocument();
    expect(screen.getByText(/labels: blocked \(selected_labels_missing\)/)).toBeInTheDocument();
    expect(screen.getByText(/Gaps remain in the checks above/)).toBeInTheDocument();
  });

  // invariant
  it("keeps the uncertain latch for a plan conflict without proven non-write (P04)", async () => {
    await runToUncertainLaunchSetupWithUnmarkedConflict();
    await screen.findByText(/Launch outcome needs operator reconciliation/);
    expect(screen.getByRole("button", { name: "Reconcile current sessions" })).toBeEnabled();
    expect(screen.queryByText(/Review a new launch plan before launching/)).not.toBeInTheDocument();
  });

  // invariant
  it("blocks new launch actions while reconciliation is pending (V21)", async () => {
    await runToUncertainLaunch();
    expect(screen.getByRole("button", { name: "Review current launch plan" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Launch reviewed slots" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reconcile current sessions" })).toBeEnabled();
    expect(mocks.launchAgentTeam).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("treats the proven 400 validation refusal as a definite non-write (P04)", async () => {
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockRejectedValue(new mocks.ApiHttpError("team name rejected", 400));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    await screen.findByText(/team name rejected/);
    // The proven validation non-write offers safe correction without a latch.
    expect(screen.queryByText(/Reconcile uncertain create/)).not.toBeInTheDocument();
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Save configuration" })).toBeEnabled();
  });

  // invariant
  it("blocks the write when saved inputs change during the readiness wait (V21)", async () => {
    const team = teamFixture(true);
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [ownScope] });
    const readinessResolvers: Array<(value: unknown) => void> = [];
    mocks.apiClient.mockImplementation((endpoint: string) => {
      if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
        status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
        checks: { checkout_identity: { status: "ready", code: "checkout_identity_matches", remedy: "ready" } },
      });
      if (endpoint.includes("activation-readiness")) {
        return new Promise((resolve) => { readinessResolvers.push(resolve); });
      }
      return Promise.resolve(connectedRoster);
    });
    mocks.createTeamGithubScope.mockResolvedValue(ownScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);
    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await waitFor(() => expect(readinessResolvers).toHaveLength(1));
    readinessResolvers[0]({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });
    const enableScope = await screen.findByRole("button", { name: "Switch on this repository" });
    await waitFor(() => expect(enableScope).toBeEnabled());

    fireEvent.click(enableScope);
    await waitFor(() => expect(readinessResolvers).toHaveLength(2));
    // Saved inputs change while the activation readiness response is in flight.
    const changed = { ...ownScope, base_ref: "origin/changed" };
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [changed] });
    readinessResolvers[1]({ status: "ready", observed_at: "2026-10-05T00:00:00Z", blockers: [] });

    await screen.findByText(/changed after the readiness wait|changed after the checks/);
    expect(mocks.updateTeamGithubScope).not.toHaveBeenCalled();
  });

  // invariant
  it("stops a stale save after labels, team/provider or routing inputs change (V21)", async () => {
    for (const change of ["labels", "team/provider", "routing"] as const) {
      resetSetupScenario();
      try {
        mockReadyPreflightAndRoster();
        const team = teamFixture(false);
        mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
        mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
        let resolveCreate: ((value: unknown) => void) | undefined;
        mocks.createAgentTeamPreset.mockImplementation(() => new Promise((resolve) => { resolveCreate = resolve; }));
        render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
        fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
        fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
        fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
        fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
        fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
        fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
        fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
        fireEvent.click(screen.getByRole("button", { name: "Continue" }));
        if (change === "routing") fireEvent.change(within(screen.getByRole("group", { name: "Worker A" })).getByLabelText("Area labels, comma separated"), { target: { value: "backend" } });
        fireEvent.click(screen.getByRole("button", { name: "Continue" }));
        fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
        fireEvent.click(screen.getByLabelText(/Save configuration only/));
        fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
        await waitFor(() => expect(resolveCreate).toBeDefined());

        if (change === "labels") {
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-during-save" } });
        } else if (change === "team/provider") {
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Changed team" } });
          fireEvent.change(screen.getByLabelText("Worker and Leader provider"), { target: { value: "pi-cli" } });
        } else {
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.click(screen.getByRole("button", { name: "Back" }));
          fireEvent.change(within(screen.getByRole("group", { name: "Worker A" })).getByLabelText("Area labels, comma separated"), { target: { value: "frontend" } });
        }
        resolveCreate?.(team);

        await screen.findByText(/Inputs changed during the save/);
        if (change !== "routing") expect(mocks.updateAgentTeamLeader).not.toHaveBeenCalled();
        expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
      } catch (error) {
        throw new Error(`Stale save scenario ${change}`, { cause: error });
      }
    }
  });

  // invariant
  it("stops stale save for changed existing-team selection during the initial observation (V21)", async () => {
    mockReadyPreflightAndRoster();
    const firstTeam = teamFixture(true);
    const secondTeam = { ...teamFixture(true), id: 13, name: "Second existing team" };
    let reads = 0;
    let saveReadEntered = false;
    let signalSaveRead: (() => void) | undefined;
    const saveReadEnteredSignal = new Promise<void>((resolve) => { signalSaveRead = resolve; });
    let releaseSaveRead: (() => void) | undefined;
    const saveReadGate = new Promise<void>((resolve) => { releaseSaveRead = resolve; });
    mocks.fetchAgentTeamPresets.mockImplementation(async () => {
      reads += 1;
      if (reads >= 2) {
        saveReadEntered = true;
        signalSaveRead?.();
        await saveReadGate;
      }
      return { presets: [firstTeam, secondTeam] };
    });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(firstTeam);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    // The save's initial observation has actually entered before any change.
    await saveReadEnteredSignal;
    expect(saveReadEntered).toBe(true);

    // The selected existing team changes while the initial observation waits.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "13" } });
    releaseSaveRead?.();

    await screen.findByText(/Inputs changed during the save/);
    expect(mocks.createAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
    expect(screen.queryByText(/Saved configuration/)).not.toBeInTheDocument();
  });

  // invariant
  it("stops stale save during the final observation wait (V21)", async () => {
    mockReadyPreflightAndRoster();
    const team = teamFixture(false);
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.createTeamGithubScope.mockResolvedValue(scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready"));
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    let finalReadEntered = false;
    let signalFinalRead: (() => void) | undefined;
    const finalReadEnteredSignal = new Promise<void>((resolve) => { signalFinalRead = resolve; });
    let releaseFinalRead: (() => void) | undefined;
    const finalReadGate = new Promise<void>((resolve) => { releaseFinalRead = resolve; });
    let reads = 0;
    const originalObservation = mocks.fetchConfigurationObservation.getMockImplementation()!;
    mocks.fetchConfigurationObservation.mockImplementation(async () => {
      reads += 1;
      // The mount load is public now, so the protected reads start at the save.
      if (reads >= 2) {
        finalReadEntered = true;
        signalFinalRead?.();
        await finalReadGate;
      }
      return originalObservation();
    });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    // The team and scope writes completed and the final read actually entered.
    await waitFor(() => expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1));
    await finalReadEnteredSignal;
    expect(finalReadEntered).toBe(true);

    // Keyed inputs change while the final observation is in flight.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-during-final-read" } });
    releaseFinalRead?.();

    await screen.findByText(/Inputs changed during the save/);
    expect(screen.queryByText(/Saved configuration/)).not.toBeInTheDocument();
  });

  // invariant
  it("blocks page input while the operator-token prompt is open (V21 unreachability)", async () => {
    keyIsTheSubject();
    let stored: string | null = null;
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.clearOperatorToken.mockImplementation(() => { stored = null; });
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(teamFixture(false));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    // The credential prompt is modal: page inputs are inaccessible while it is
    // open, so changed inputs during any credential wait are unreachable. The
    // live-intent checks remain as defense in depth.
    const dialog = await screen.findByRole("dialog");
    expect(screen.queryByRole("button", { name: "Check access and labels" })).not.toBeInTheDocument();
    fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "mount-token" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));

    // With unchanged inputs the flow continues normally.
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("preserves the Leader record and stops stale writes after the Leader wait (V21)", async () => {
    mockReadyPreflightAndRoster();
    const createdTeam = { ...teamFixture(false), leader_slot_id: null };
    const fixedTeam = teamFixture(false);
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [createdTeam] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(createdTeam);
    let resolveLeader: ((value: unknown) => void) | undefined;
    mocks.updateAgentTeamLeader.mockImplementation(() => new Promise((resolve) => { resolveLeader = resolve; }));
    mocks.createTeamGithubScope.mockResolvedValue(scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready"));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await waitFor(() => expect(resolveLeader).toBeDefined());

    // Keyed inputs change while the Leader update is in flight.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-during-leader-wait" } });
    resolveLeader?.(fixedTeam);

    await screen.findByText(/The Leader record is saved/);
    expect(mocks.updateAgentTeamLeader).toHaveBeenCalledTimes(1);
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
    expect(screen.queryByText(/Saved configuration/)).not.toBeInTheDocument();
  });

  // invariant
  it("cancels a stale team or scope retry before sending after a delayed 401 (V21)", async () => {
    for (const target of ["team", "scope"] as const) {
      resetSetupScenario();
      keyIsTheSubject();
      try {
        let stored: string | null = "synthetic-operator";
        mocks.getOperatorToken.mockImplementation(() => stored);
        mocks.clearOperatorToken.mockImplementation(() => { stored = null; });
        mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
        mockReadyPreflightAndRoster();
        mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
        mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
        if (target === "scope") mocks.createAgentTeamPreset.mockResolvedValue(teamFixture(false));
        const create = target === "team" ? mocks.createAgentTeamPreset : mocks.createTeamGithubScope;
        let rejectWrite: ((cause: unknown) => void) | undefined;
        create.mockImplementation(() => new Promise((_resolve, reject) => { rejectWrite = reject; }));
        render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
        fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
        fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
        fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
        fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
        fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
        fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
        fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
        fireEvent.click(screen.getByRole("button", { name: "Continue" }));
        fireEvent.click(screen.getByRole("button", { name: "Continue" }));
        fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
        fireEvent.click(screen.getByLabelText(/Save configuration only/));
        fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
        await waitFor(() => expect(rejectWrite).toBeDefined());

        // The draft changes while the create is in flight; the delayed 401 then
        // triggers the replacement credential.
        fireEvent.click(screen.getByRole("button", { name: "Back" }));
        fireEvent.click(screen.getByRole("button", { name: "Back" }));
        fireEvent.click(screen.getByRole("button", { name: "Back" }));
        fireEvent.click(screen.getByRole("button", { name: "Back" }));
        fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-before-401" } });
        rejectWrite?.(new mocks.ApiHttpError("The operator token was rejected.", 401));

        const dialog = await screen.findByRole("dialog");
        fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "replacement-token" } });
        fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));

        // The retry is a pre-send cancellation: nothing was sent and no uncertain
        // latch is raised.
        await screen.findByText(/Inputs changed during the save/);
        expect(create).toHaveBeenCalledTimes(1);
        expect(screen.queryByText(/Reconcile uncertain create/)).not.toBeInTheDocument();
        if (target === "team") expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
      } catch (error) {
        throw new Error(`Delayed 401 on ${target} create`, { cause: error });
      }
    }
  });

  // invariant
  it("re-prompts through the shared credential helper after a 401 create (V20)", async () => {
    keyIsTheSubject();
    let stored: string | null = "synthetic-operator";
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.clearOperatorToken.mockImplementation(() => { stored = null; });
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mockReadyPreflightAndRoster();
    const team = teamFixture(false);
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset
      .mockRejectedValueOnce(new mocks.ApiHttpError("The operator token was rejected.", 401))
      .mockResolvedValue(team);
    mocks.createTeamGithubScope.mockResolvedValue(
      scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready"));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    // The shared protected helper clears the rejected credential, re-prompts,
    // and retries the create with the new token.
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByPlaceholderText("Enter secret value"), { target: { value: "fresh-token" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));
    await screen.findByText(/Saved configuration/);
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(2);
    expect(mocks.setOperatorToken).toHaveBeenCalledWith("fresh-token");
  });

  // invariant
  it("keeps the create latch when reconciliation fails (V20/V21)", async () => {
    mockReadyPreflightAndRoster();
    let reads = 0;
    mocks.fetchAgentTeamPresets.mockImplementation(() => {
      reads += 1;
      return reads <= 2 ? Promise.resolve({ presets: [] }) : Promise.reject(new Error("read failed"));
    });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockRejectedValue(new mocks.ApiHttpError("transport reset", 0));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));

    // Failed reconciliation keeps the no-duplicate-create latch and offers no
    // selection. The shown error is the safe underlying read failure.
    await screen.findByText(/No unique record is ready for selection/);
    expect(screen.getByText(/read failed/)).toBeInTheDocument();
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /Use / })).not.toBeInTheDocument();
  });

  // invariant
  it("resumes an interrupted Leader assignment without a duplicate team (V21)", async () => {
    mockReadyPreflightAndRoster();
    const createdTeam = { ...teamFixture(false), leader_slot_id: null };
    const fixedTeam = teamFixture(false);
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [createdTeam] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(createdTeam);
    mocks.updateAgentTeamLeader
      .mockRejectedValueOnce(new mocks.ApiHttpError("stale expected state", 409))
      .mockResolvedValue(fixedTeam);
    mocks.createTeamGithubScope.mockResolvedValue(newScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/stale expected state/);

    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);
    // V21: the interrupted role step resumes on the created team without a
    // duplicate create, and completes the explicit Leader assignment.
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
    expect(mocks.updateAgentTeamLeader).toHaveBeenCalledTimes(2);
    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("refuses a recovered team after the draft changes (V21)", async () => {
    mockReadyPreflightAndRoster();
    const createdTeam = teamFixture(false);
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [createdTeam] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockRejectedValue(new mocks.ApiHttpError("transport reset", 0));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Reconcile uncertain create/);

    // The draft changes before the operator selects the recovered record.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Changed team name" } });
    fireEvent.click(screen.getByRole("button", { name: /Use Synthetic team/ }));
    await screen.findByText(/no longer matches this draft/);
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("captures implemented-flow configuration and compares it with saved payloads (V32)", async () => {
    mockReadyPreflightAndRoster();
    const team = teamFixture(false);
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    mocks.createAgentTeamPreset.mockResolvedValue(team);
    mocks.createTeamGithubScope.mockResolvedValue(newScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);

    // Requested configuration from the implemented flow.
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.change(within(screen.getByRole("group", { name: "Worker A" })).getByLabelText("Area labels, comma separated"), { target: { value: "backend" } });
    fireEvent.change(within(screen.getByRole("group", { name: "Worker A" })).getByLabelText("Expertise"), { target: { value: "API" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Saved configuration/);

    // The captured team payload equals the requested roster and routing.
    const teamPayload = mocks.createAgentTeamPreset.mock.calls[0][0];
    expect(teamPayload).toMatchObject({ name: "Synthetic team", autonomy_enabled: false });
    expect(teamPayload.slots).toMatchObject([
      { display_name: "Leader", role: "Leader", provider: "codex-cli", repo_path: "/synthetic/checkout", area_labels: [], expertise: null },
      { display_name: "Worker A", role: "Worker", provider: "codex-cli", repo_path: "/synthetic/checkout", area_labels: ["backend"], expertise: "API" },
    ]);
    // The captured scope payload equals the requested repository configuration.
    // The draft selects the GitHub token dispatch mode; the documented mapping
    // saves it as the ambient auth mode. github_app maps to app.
    const scopePayload = mocks.createTeamGithubScope.mock.calls[0][1];
    expect(scopePayload).toMatchObject({
      repo_owner: "example", repo_name: "synthetic-product", repo_path: "/synthetic/checkout",
      dispatch_label: "albiex-synth-city-ready", design_label: "albiex-synth-city-design", base_ref: "origin/HEAD",
      github_auth_mode: "ambient", merge_policy: "human", enabled: false,
      max_concurrent_dispatched: 1, max_verification_retries: 1, max_auto_merges_per_day: 0,
    });
    expect(scopePayload.github_auth_mode).toBe("ambient");
    // The saved configuration shown to the operator equals the created records.
    expect(screen.getByText(/Team Synthetic team \(#12\)/)).toBeInTheDocument();
    expect(screen.getByText(/Repository record #55 is disabled/)).toBeInTheDocument();
    expect(screen.getByText(/A cached fallback is not current evidence/)).toBeInTheDocument();
  });

  // invariant
  it("activates only the new scope on an active team (V28)", async () => {
    const team = teamFixture(true);
    const siblingA = scopeFixture(56, 12, true, "other-repo-a", "label-a");
    const siblingB = scopeFixture(57, 12, true, "other-repo-b", "label-b");
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [siblingA, siblingB, newScope].filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockResolvedValue(newScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    mocks.updateTeamGithubScope.mockResolvedValue({ ...newScope, enabled: true });
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByRole("button", { name: "Switch on this repository" });
    fireEvent.click(screen.getByRole("button", { name: "Switch on this repository" }));

    await waitFor(() => expect(mocks.updateTeamGithubScope).toHaveBeenCalledTimes(1));
    expect(mocks.updateTeamGithubScope.mock.calls[0][0]).toBe(55);
    expect(mocks.updateTeamGithubScope.mock.calls[0][1]).toMatchObject({ enabled: true });
    // V28: scope-only activation never touches the team or the sibling scopes.
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
    expect(mocks.updateAgentTeamLeader).not.toHaveBeenCalled();
  });

  // invariant
  it("previews every resumed sibling for a paused team and gates team activation (V28)", async () => {
    const team = teamFixture(false);
    const siblingA = scopeFixture(56, 12, true, "other-repo-a", "label-a");
    const siblingB = scopeFixture(57, 12, true, "other-repo-b", "label-b");
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: [siblingA, siblingB, newScope].filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockResolvedValue(newScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    await screen.findByText(/Scopes affected or overlapping:/);
    // V28: every already-enabled sibling that team activation resumes is listed.
    expect(screen.getByText(/team 12\/scope 56/)).toBeInTheDocument();
    expect(screen.getByText(/team 12\/scope 57/)).toBeInTheDocument();
    // The team-wide effect needs its own acknowledgement before activation.
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/Enable team automation/));
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeEnabled();
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
  });

  // invariant
  it("requires one acknowledgement per simultaneous overlap (V36)", async () => {
    const team = teamFixture(false);
    const externalTeam = { id: 20, name: "External team", autonomy_enabled: true, leader_slot_id: 201, updated_at: "2026-10-05T00:00:00Z", slots: [] };
    const ownScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    const siblingOne = scopeFixture(56, 12, true, "other-repo-a", "shared-a");
    const siblingTwo = scopeFixture(57, 12, true, "other-repo-b", "shared-b");
    const externalOne = scopeFixture(77, 20, true, "other-repo-a", "shared-a");
    const externalTwo = scopeFixture(78, 20, true, "other-repo-b", "shared-b");
    const allScopes = [ownScope, siblingOne, siblingTwo, externalOne, externalTwo];
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team, externalTeam] });
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: allScopes.filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockResolvedValue(ownScope);
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    await runDraftToSavedSetupWithExistingTeam(12);

    fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
    const boxes = await screen.findAllByRole("checkbox", { name: /Prospective overlap/ });
    expect(boxes).toHaveLength(2);
    fireEvent.click(screen.getByLabelText(/Enable team automation/));
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeDisabled();
    // V36: every overlap.key needs its own acknowledgement.
    fireEvent.click(boxes[0]);
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeDisabled();
    fireEvent.click(boxes[1]);
    expect(screen.getByRole("button", { name: "Switch on the team" })).toBeEnabled();
    expect(mocks.updateAgentTeamPreset).not.toHaveBeenCalled();
  });

  // invariant
  it("B4 cancel credential retry after known401 remains a non-write", async () => {
    keyIsTheSubject();
    let stored: string | null = "synthetic-operator";
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.clearOperatorToken.mockImplementation(() => { stored = null; });
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [] });
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    let rejectCreate: ((cause: unknown) => void) | undefined;
    mocks.createAgentTeamPreset.mockImplementation(() => new Promise((_resolve, reject) => { rejectCreate = reject; }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await waitFor(() => expect(rejectCreate).toBeDefined());

    // The draft changes while the create is in flight; the delayed 401 then
    // triggers the replacement credential.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-before-401" } });
    rejectCreate?.(new mocks.ApiHttpError("The operator token was rejected.", 401));

    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    // The retry is a pre-send cancellation: nothing was sent and no uncertain
    // latch is raised.
    await waitFor(() => expect(screen.queryByText(/Reconcile uncertain create/)).not.toBeInTheDocument());
    expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Reconcile uncertain create/)).not.toBeInTheDocument();
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
  });


  // invariant
  it("refuses a recovered scope selection at resolveCandidate after a changed draft (C4/A1)", async () => {
    const team = teamFixture(true);
    const newScope = scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    mockReadyPreflightAndRoster();
    mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
    let saved = false;
    mocks.fetchTeamGithubScopes.mockImplementation((teamId: number) =>
      Promise.resolve({ scopes: (saved ? [newScope] : []).filter((item) => item.preset_id === teamId) }));
    mocks.createTeamGithubScope.mockImplementation(() => {
      saved = true;
      return Promise.reject(new mocks.ApiHttpError("transport reset", 0));
    });
    mocks.planAgentTeamLaunch.mockResolvedValue(readyPlan);
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
    fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await screen.findByText(/Reconcile uncertain create/);

    // The draft changes before the recovery selection at resolveCandidate.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.change(screen.getByLabelText("Dispatch label"), { target: { value: "changed-before-selection" } });
    fireEvent.click(screen.getByRole("button", { name: /Use Repository record #55/ }));

    await screen.findByText(/The selected record is preserved/);
    expect(mocks.createTeamGithubScope).toHaveBeenCalledTimes(1);
  });

  // invariant
  it("recovers at resolveCandidate with unchanged intent after a credential retry (C4/A1)", async () => {
    keyIsTheSubject();
    let stored: string | null = "synthetic-operator";
    mocks.getOperatorToken.mockImplementation(() => stored);
    mocks.clearOperatorToken.mockImplementation(() => { stored = null; });
    mocks.setOperatorToken.mockImplementation((value: string) => { stored = value; });
    mockReadyPreflightAndRoster();
    const team = teamFixture(false);
    let retried = false;
    mocks.fetchAgentTeamPresets.mockImplementation(() =>
      Promise.resolve({ presets: (retried ? [team] : []) }));
    mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
    let rejectCreate: ((cause: unknown) => void) | undefined;
    mocks.createAgentTeamPreset.mockImplementation(() => new Promise((_resolve, reject) => { rejectCreate = reject; }));
    render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
    fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
    fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
    fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
    fireEvent.click(screen.getByLabelText(/Save configuration only/));
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    await waitFor(() => expect(rejectCreate).toBeDefined());

    // A definite 401 opens the credential prompt; a valid token retries the
    // same create once through the shared helper. The retry outcome is
    // unknown.
    rejectCreate?.(new mocks.ApiHttpError("The operator token was rejected.", 401));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/Director key/i), { target: { value: "replacement-token" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Use key" }));
    await waitFor(() => expect(mocks.createAgentTeamPreset).toHaveBeenCalledTimes(2));
    retried = true;
    rejectCreate?.(new mocks.ApiHttpError("transport reset", 0));

    // Unchanged intent: the recovery selection succeeds at resolveCandidate.
    await screen.findByText(/Reconcile uncertain create/);
    fireEvent.click(screen.getByRole("button", { name: /Use Synthetic team/ }));
    await screen.findByText(/Team recovered and bound to its confirmed ID/);
    expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
  });

  describe("step 1 inputs, steps and the Director key prompt (#537)", () => {
    // invariant
    it("fills owner and name from a GitHub URL, an SSH URL or owner/name, and clears them for other text", () => {
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      const field = screen.getByLabelText("GitHub repository");
      for (const [text, owner, repo] of [
        ["https://github.com/adrirubio/claude-deck-docs", "adrirubio", "claude-deck-docs"],
        ["https://github.com/adrirubio/claude-deck.git", "adrirubio", "claude-deck"],
        ["git@github.com:example/synthetic-product.git", "example", "synthetic-product"],
        ["example/other", "example", "other"],
      ]) {
        fireEvent.change(field, { target: { value: text } });
        expect(screen.getByLabelText("Repository owner")).toHaveValue(owner);
        expect(screen.getByLabelText("Repository name")).toHaveValue(repo);
      }
      fireEvent.change(field, { target: { value: "not a repository" } });
      expect(screen.getByLabelText("Repository owner")).toHaveValue("");
      expect(screen.getByLabelText("Repository name")).toHaveValue("");
    });

    // invariant
    it("offers repositories that are already watched, with no extra request", async () => {
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [{ id: 12, name: "T", slots: [], autonomy_enabled: false }] });
      mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [scopeFixture(55, 12, true, "synthetic-product", "albiex-synth-city-ready")] });
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      const group = await screen.findByRole("group", { name: "Repositories Synth City already watches" });
      fireEvent.click(within(group).getByRole("button", { name: "example/synthetic-product" }));
      expect(screen.getByLabelText("GitHub repository")).toHaveValue("example/synthetic-product");
      expect(screen.getByLabelText("Repository owner")).toHaveValue("example");
      expect(screen.getByLabelText("Repository name")).toHaveValue("synthetic-product");
      expect(mocks.fetchAgentTeamPresets).toHaveBeenCalledTimes(1);
      expect(mocks.fetchTeamGithubScopes).toHaveBeenCalledTimes(1);
    });

    // invariant
    it("completes step 1 with no path or branch typed: a URL, a local project and the default branch", () => {
      mocks.projects = [{ name: "docs-source", path: "/home/me/docs-source" }];
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      expect(screen.getByRole("button", { name: "Continue to configuration" })).toBeDisabled();
      fireEvent.change(screen.getByLabelText("GitHub repository"), { target: { value: "https://github.com/adrirubio/claude-deck-docs" } });
      fireEvent.change(screen.getByLabelText("Local checkout"), { target: { value: "/home/me/docs-source" } });
      expect(screen.getByLabelText("Primary checkout path")).toHaveValue("/home/me/docs-source");
      expect(screen.getByLabelText("Branch")).toHaveValue("origin/HEAD");
      expect(screen.getByLabelText(/^Base branch/)).toHaveValue("origin/HEAD");
      expect(screen.getByRole("button", { name: "Continue to configuration" })).toBeEnabled();
    });

    // invariant
    it("offers the checkouts that loaded teams already use, once, after the local projects", async () => {
      mocks.projects = [{ name: "docs-source", path: "/home/me/docs-source" }];
      const slot = (id: number, path: string) => ({ id, display_name: `Slot ${id}`, enabled: true, provider: "codex-cli", role: "Worker", repo_path: path, area_labels: [], expertise: null });
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [
        { id: 1, name: "A", autonomy_enabled: false, slots: [slot(1, "/work/sample-app"), slot(2, "/home/me/docs-source")] },
        { id: 2, name: "B", autonomy_enabled: false, slots: [slot(3, "/work/sample-app")] },
      ] });
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      await waitFor(() => expect(within(screen.getByLabelText("Local checkout")).getAllByRole("option")).toHaveLength(4));
      const options = within(screen.getByLabelText("Local checkout")).getAllByRole("option").map((o) => o.textContent);
      expect(options).toEqual(["Choose a local project…", "docs-source (/home/me/docs-source)", "sample-app (/work/sample-app)", "Other path…"]);
      fireEvent.change(screen.getByLabelText("Local checkout"), { target: { value: "/work/sample-app" } });
      expect(screen.getByLabelText("Primary checkout path")).toHaveValue("/work/sample-app");
    });

    // invariant
    it("lets the person pick another path or branch, and returns to the default branch", () => {
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "__other" } });
      expect(screen.getByLabelText(/^Base branch/)).toHaveValue("origin/");
      expect(document.querySelector("details")).toHaveAttribute("open");
      fireEvent.change(screen.getByLabelText(/^Base branch/), { target: { value: "origin/release" } });
      expect(screen.getByLabelText("Branch")).toHaveValue("__other");
      fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "origin/HEAD" } });
      expect(screen.getByLabelText(/^Base branch/)).toHaveValue("origin/HEAD");
      fireEvent.change(screen.getByLabelText("Local checkout"), { target: { value: "__other" } });
      expect(screen.getByLabelText("Primary checkout path")).toHaveValue("");
    });

    it.each(["session", "key"])("uses plain access hints for a %s and marks the setup steps", (mode) => {
      mocks.getOperatorToken.mockReturnValue(null);
      if (mode === "session") setUserSession("session-fixture");
      else keyIsTheSubject();
      try {
        render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
        const paragraph = screen.getByText(/Synth City reads the checkout and checks that it can see the repository and its labels\. Nothing changes\./);
        expect(paragraph).toBeInTheDocument();
        const keyAdvice = "The Director key is asked for only when you check access or save.";
        const keyButton = screen.queryByRole("button", { name: "Enter key" });
        if (mode === "session") {
          expect(paragraph).not.toHaveTextContent(keyAdvice);
          expect(keyButton).not.toBeInTheDocument();
        } else {
          expect(paragraph).toHaveTextContent(keyAdvice);
          expect(keyButton).toBeInTheDocument();
        }
        expect(screen.queryByText(/checkout identity, repository access/)).not.toBeInTheDocument();
        expect(screen.queryByText(/separate steps/)).not.toBeInTheDocument();
        const steps = within(screen.getByRole("list", { name: "Setup steps" })).getAllByRole("listitem").map((item) => item.textContent);
        expect(steps).toEqual(["1. Repositoryrequired", "2. Team and rolesrequired", "3. Routingoptional", "4. Policyoptional", "5. Reviewrequired", "6. Saved setup"]);
        expect(screen.getByRole("progressbar", { name: "Setup progress" })).toHaveAttribute("aria-valuenow", "1");
      } finally {
        clearUserSession();
      }
    });

    // invariant
    it("skips the optional steps from Routing to Review", async () => {
      mockReadyPreflightAndRoster();
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
      fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.click(screen.getByRole("button", { name: "Skip optional steps" }));
      expect(screen.getByRole("heading", { name: "Review" })).toBeInTheDocument();
      expect(screen.getByRole("progressbar", { name: "Setup progress" })).toHaveAttribute("aria-valuenow", "5");
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(screen.getByRole("heading", { name: "Policy" })).toBeInTheDocument();
    });

    // invariant
    it("asks for the Director key at Save with its reason, and a cancel keeps the draft", async () => {
      keyIsTheSubject();
      let stored: string | null = "synthetic-operator";
      mocks.getOperatorToken.mockImplementation(() => stored);
      mockReadyPreflightAndRoster();
      mocks.createAgentTeamPreset.mockResolvedValue(teamFixture(false));
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
      fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
      fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "Synthetic team" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.click(screen.getByRole("button", { name: "Skip optional steps" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
      stored = null;
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText("Synth City needs the key to save this setup.")).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(await screen.findByRole("status")).toHaveTextContent("The Director key is needed to save");
      expect(mocks.createAgentTeamPreset).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Save configuration" })).toBeEnabled();
      expect(screen.getByText(/Repository: example\/synthetic-product/)).toBeInTheDocument();
    });
  });

  describe("charter templates in guided setup (#1309)", () => {
    const READY = { status: "ready", code: "ok", remedy: "ready" };
    const HOLD = "{{hold_label}}";
    const SUPERVISOR = "{{supervisor_address}}";

    function mockChecks(extra: Record<string, unknown> = {}) {
      mocks.apiClient.mockImplementation((endpoint: string) => {
        if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({
          status: "ready", observed_at: "2026-10-05T00:00:00Z", checked_at: "2026-10-05T00:00:00Z",
          checks: { checkout_identity: READY, ...extra },
        });
        return Promise.resolve(connectedRoster);
      });
    }
    function mockCreate() {
      const created = (input: { slots: Array<Record<string, unknown>> }) => ({
        ...teamFixture(false), leader_slot_id: null, slots: input.slots.map((slot, index) => ({ ...slot, id: 101 + index })),
      });
      mocks.createAgentTeamPreset.mockImplementation(async (input) => created(input));
      mocks.updateAgentTeamLeader.mockImplementation(async () => ({ ...created(mocks.createAgentTeamPreset.mock.calls[0][0]), leader_slot_id: 101 }));
      mocks.createTeamGithubScope.mockImplementation(async (presetId, input) => ({ ...input, id: 55, preset_id: presetId }));
    }
    async function toRouting(options: { baseRef?: string; workers?: string } = {}) {
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      if (options.baseRef) fireEvent.change(screen.getByLabelText(/^Base branch/), { target: { value: options.baseRef } });
      fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
      // #2536: the button exists while the access check runs, but it stays disabled until the check settles. A click
      // on the disabled button is dropped, so wait for it to be enabled, then for the configuration form to render.
      const toConfiguration = await screen.findByRole("button", { name: "Continue to configuration" });
      await waitFor(() => expect(toConfiguration).toBeEnabled());
      fireEvent.click(toConfiguration);
      fireEvent.change(await screen.findByLabelText("Team name"), { target: { value: "Synthetic team" } });
      fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: options.workers ?? "Worker A" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    }
    const group = (name: string) => screen.getByRole("group", { name });
    const charterBox = (name: string) => within(group(name)).getByLabelText("Charter") as HTMLTextAreaElement;
    const template = (name: string) => fireEvent.click(within(group(name)).getByRole("button", { name: "Start from a template" }));
    const edit = (name: string, text: string) => fireEvent.change(charterBox(name), { target: { value: text } });
    function resolveHoldAndSupervisor(name: string) {
      edit(name, charterBox(name).value.replaceAll(HOLD, "hold-x").replaceAll(SUPERVISOR, "Supervisor (sup-key)"));
    }
    function reviewAndSave() {
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
    }

    // invariant
    it("fills a worker charter with verified values and its lane, and leaves the hold label and supervisor unresolved", async () => {
      mockChecks({ base_branch: READY, dispatch_label: READY });
      await toRouting({ baseRef: "origin/release/v4.4" });
      fireEvent.change(within(group("Worker A")).getByLabelText("Area labels, comma separated"), { target: { value: "backend, api" } });
      template("Worker A");
      const text = charterBox("Worker A").value;
      expect(text).toContain("release/v4.4");
      expect(text).toContain("albiex-synth-city-ready");
      expect(text).toContain("backend, api");
      expect(text).toContain("at most 60 active minutes");
      for (const left of ["release_branch", "ready_label", "lane_label", "plan_size_limit"]) expect(text).not.toContain(`{{${left}}}`);
      expect(text).toContain(HOLD);
      expect(within(group("Worker A")).getByRole("status")).toHaveTextContent(HOLD);
    });

    // invariant
    it("leaves the release branch and ready label unresolved without ready checks", async () => {
      mockChecks();
      await toRouting({ baseRef: "origin/release/v4.4" });
      template("Worker A");
      expect(charterBox("Worker A").value).toContain("{{release_branch}}");
      expect(charterBox("Worker A").value).toContain("{{ready_label}}");
    });

    // invariant
    it("never takes the symbolic origin/HEAD as the release branch", async () => {
      mockChecks({ base_branch: READY, dispatch_label: READY });
      await toRouting();
      template("Worker A");
      expect(charterBox("Worker A").value).toContain("{{release_branch}}");
      expect(charterBox("Worker A").value).toContain("albiex-synth-city-ready");
    });

    // invariant
    it("blocks Save while a charter has an unresolved placeholder, and allows it once they are replaced or cleared", async () => {
      mockChecks({ base_branch: READY, dispatch_label: READY });
      mockCreate();
      await toRouting({ baseRef: "origin/release/v4.4" });
      template("Leader");
      template("Worker A");
      expect(charterBox("Leader").value).toContain(SUPERVISOR);
      expect(within(group("Leader")).getByRole("status")).toHaveTextContent(HOLD);
      expect(within(group("Leader")).getByRole("status")).toHaveTextContent(SUPERVISOR);
      reviewAndSave();
      expect(screen.getByRole("button", { name: "Save configuration" })).toBeDisabled();
      const blocked = screen.getByText(/Save is blocked/);
      expect(blocked).toHaveTextContent("Leader");
      expect(blocked).toHaveTextContent("Worker A");
      expect(blocked).toHaveTextContent(HOLD);
      expect(mocks.createAgentTeamPreset).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      resolveHoldAndSupervisor("Leader");
      edit("Worker A", "");
      reviewAndSave();
      expect(screen.queryByText(/Save is blocked/)).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Save configuration" })).toBeEnabled();
    });

    // invariant
    it("creates the team with the edited charters, no placeholder left, and no cap sent for the new scope", async () => {
      mockChecks({ base_branch: READY, dispatch_label: READY });
      mockCreate();
      await toRouting({ baseRef: "origin/release/v4.4" });
      fireEvent.change(within(group("Worker A")).getByLabelText("Area labels, comma separated"), { target: { value: "backend" } });
      template("Leader");
      template("Worker A");
      resolveHoldAndSupervisor("Leader");
      resolveHoldAndSupervisor("Worker A");
      edit("Worker A", `${charterBox("Worker A").value}\nDirector note.`);
      reviewAndSave();
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByRole("heading", { name: "Saved configuration" });

      const [leader, worker] = mocks.createAgentTeamPreset.mock.calls[0][0].slots;
      expect(leader.charter).toMatch(/^# Leader charter/);
      expect(worker.charter).toMatch(/^# Builder charter/);
      expect(worker.charter).toContain("Director note.");
      expect(worker.charter).toContain("backend");
      expect(leader.charter + worker.charter).not.toContain("{{");
      expect(mocks.createTeamGithubScope.mock.calls[0][1]).not.toHaveProperty("max_item_effort_minutes");
    });

    // invariant
    it("keeps the charter text when the operator leaves the step and comes back", async () => {
      mockChecks();
      await toRouting();
      edit("Worker A", "Plain charter.");
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(charterBox("Worker A").value).toBe("Plain charter.");
    });

    // invariant
    it("sends no charter key when no charter was written", async () => {
      mockChecks();
      mockCreate();
      await toRouting({ workers: "Worker A\nWorker B" });
      reviewAndSave();
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByRole("heading", { name: "Saved configuration" });
      for (const slot of mocks.createAgentTeamPreset.mock.calls[0][0].slots) expect(slot).not.toHaveProperty("charter");
    });

    // invariant
    it("offers a verifier charter in the Policy step for automatic merge, and blocks Save until it is resolved", async () => {
      mockChecks({ base_branch: READY, dispatch_label: READY });
      mockCreate();
      await toRouting({ baseRef: "origin/release/v4.4" });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(screen.queryByRole("group", { name: "Verifier" })).not.toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("Merge policy"), { target: { value: "auto" } });
      template("Verifier");
      expect(charterBox("Verifier").value).toMatch(/^# Reviewer charter/);
      fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
      expect(screen.getByRole("button", { name: "Save configuration" })).toBeDisabled();
      expect(screen.getByText(/Save is blocked/)).toHaveTextContent("Verifier");
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      resolveHoldAndSupervisor("Verifier");
      fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByRole("heading", { name: "Saved configuration" });
      const slots = mocks.createAgentTeamPreset.mock.calls[0][0].slots;
      expect(slots[slots.length - 1]).toMatchObject({ role: "verifier" });
      expect(slots[slots.length - 1].charter).toMatch(/^# Reviewer charter/);
    });

    // invariant
    it("keeps the verifier charter on the verifier when a worker is later named Verifier", async () => {
      mockChecks();
      mockCreate();
      await toRouting();
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      fireEvent.change(screen.getByLabelText("Merge policy"), { target: { value: "auto" } });
      edit("Verifier", "Reviewer text.");
      for (let i = 0; i < 2; i += 1) fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Worker A\nVerifier" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(charterBox("Verifier").value).toBe("");
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(charterBox("Verifier 2").value).toBe("Reviewer text.");
      fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
      fireEvent.click(screen.getByLabelText(/Save configuration only/));
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByRole("heading", { name: "Saved configuration" });
      const pairs = mocks.createAgentTeamPreset.mock.calls[0][0].slots
        .map((slot: { display_name: string; role: string; charter?: string }) => [slot.display_name, slot.role, slot.charter ?? null]);
      expect(pairs).toEqual([
        ["Leader", "Leader", null], ["Worker A", "Worker", null], ["Verifier", "Worker", null], ["Verifier 2", "verifier", "Reviewer text."],
      ]);
    });

    // invariant
    it("keeps the Leader charter when the Leader slot is renamed, and never gives it to a worker of the same name", async () => {
      mockChecks();
      mockCreate();
      await toRouting({ workers: "Worker A" });
      edit("Leader", "Leader text.");
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.change(screen.getByLabelText("Explicit Leader slot"), { target: { value: "Worker A" } });
      fireEvent.change(screen.getByLabelText("Worker slots, one name per line"), { target: { value: "Chief" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(charterBox("Worker A").value).toBe("Leader text.");
      expect(charterBox("Chief").value).toBe("");
      reviewAndSave();
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByRole("heading", { name: "Saved configuration" });
      const pairs = mocks.createAgentTeamPreset.mock.calls[0][0].slots
        .map((slot: { display_name: string; charter?: string }) => [slot.display_name, slot.charter ?? null]);
      expect(pairs).toEqual([["Worker A", "Leader text."], ["Chief", null]]);
    });

    // invariant
    it("gives worker names that differ only by a space or a hyphen separate Charter fields", async () => {
      mockChecks();
      await toRouting({ workers: "Data Team\nData-Team" });
      const first = charterBox("Data Team");
      const second = charterBox("Data-Team");
      expect(first.id).not.toBe(second.id);
      edit("Data-Team", "Second only.");
      expect(first.value).toBe("");
      expect(second.value).toBe("Second only.");
    });

    // invariant
    it("shows no charter field for an existing team and sends none", async () => {
      mockChecks();
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [teamFixture(false)] });
      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
      fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
      fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(screen.getByText("Existing team routing stays unchanged.")).toBeInTheDocument();
      expect(screen.queryByLabelText("Charter")).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Start from a template" })).not.toBeInTheDocument();
    });

    it("waits for a credential and reads charter inputs only from the selected team and scope", async () => {
      keyIsTheSubject();
      mockChecks();
      mocks.getOperatorToken.mockReturnValue(null);
      const firstTeam = teamFixture(false);
      const secondTeam = { ...firstTeam, id: 13, name: "Other team" };
      const ready = "albiex-synth-city-ready";
      const firstScope = { ...scopeFixture(61, 12, false, "synthetic-product", ready), review_hold_label: "first-hold" };
      const otherScope = { ...scopeFixture(62, 13, false, "other-repo", ready), review_hold_label: "unrelated-hold" };
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [firstTeam, secondTeam] });
      mocks.fetchTeamGithubScopes.mockImplementation(async (id: number) => ({ scopes: id === 12 ? [firstScope] : [otherScope] }));
      let returnFirstBinding: (value: unknown) => void = () => {};
      mocks.fetchTeamSupervisor.mockImplementation((id: number) => id === 12
        ? new Promise((resolve) => { returnFirstBinding = resolve; })
        : Promise.resolve({ actor_id: 3, address: { actor_id: 3, display_name: "Other Supervisor", address: "external_actor:3" } }));

      render(<MemoryRouter><RepositorySetupPage /></MemoryRouter>);
      fireEvent.change(screen.getByLabelText("Repository owner"), { target: { value: "example" } });
      fireEvent.change(screen.getByLabelText("Repository name"), { target: { value: "synthetic-product" } });
      fireEvent.change(screen.getByLabelText("Primary checkout path"), { target: { value: "/synthetic/checkout" } });
      fireEvent.click(await screen.findByRole("button", { name: "Continue to configuration" }));
      fireEvent.change(screen.getByLabelText("Team setup"), { target: { value: "existing" } });
      fireEvent.change(screen.getByLabelText("Team"), { target: { value: "12" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(await screen.findByText("first-hold")).toBeInTheDocument();
      expect(mocks.fetchTeamSupervisor).not.toHaveBeenCalled();
      mocks.getOperatorToken.mockReturnValue("synthetic-late-operator");
      act(() => refreshCredentials());
      const key = { kind: "key", token: "synthetic-late-operator" };
      await waitFor(() => expect(mocks.fetchTeamSupervisor).toHaveBeenCalledWith(12, key, expect.any(AbortSignal)));

      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.change(screen.getByLabelText("Team"), { target: { value: "13" } });
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(await screen.findByText("Other Supervisor (external_actor:3)")).toBeInTheDocument();
      expect(mocks.fetchTeamSupervisor).toHaveBeenLastCalledWith(13, key, expect.any(AbortSignal));
      await act(async () => returnFirstBinding({
        actor_id: 2, address: { actor_id: 2, display_name: "First Supervisor", address: "external_actor:2" },
      }));
      expect(screen.queryByText("First Supervisor (external_actor:2)")).not.toBeInTheDocument();
      expect(screen.queryByText("first-hold")).not.toBeInTheDocument();
      expect(screen.queryByText("unrelated-hold")).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Charter")).not.toBeInTheDocument();
    });

    // invariant
    it("stops a stale save when a charter changes while the team is being created", async () => {
      mockChecks();
      let resolveCreate: ((value: unknown) => void) | undefined;
      mocks.createAgentTeamPreset.mockImplementation(() => new Promise((resolve) => { resolveCreate = resolve; }));
      await toRouting();
      edit("Worker A", "Plain charter.");
      reviewAndSave();
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await waitFor(() => expect(resolveCreate).toBeDefined());
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      edit("Worker A", "A different charter.");
      resolveCreate?.(teamFixture(false));
      await screen.findByText(/Inputs changed during the save/);
      expect(mocks.createTeamGithubScope).not.toHaveBeenCalled();
    });

    // invariant
    it("refuses a recovered team whose charter differs from the draft", async () => {
      mockChecks();
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [teamFixture(false)] });
      mocks.createAgentTeamPreset.mockRejectedValue(new mocks.ApiHttpError("transport reset", 0));
      await toRouting();
      edit("Worker A", "Plain charter.");
      reviewAndSave();
      fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
      await screen.findByText(/Reconcile uncertain create/);
      fireEvent.click(screen.getByRole("button", { name: /Use Synthetic team/ }));
      await screen.findByText(/no longer matches this draft/);
    });
  });

  describe("the saved step has an address (#3504)", () => {
    const address = "/repositories/new?scope_id=55";
    const savedScope = (extra: Record<string, unknown> = {}) =>
      ({ ...scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready"), ...extra });
    function serveSaved(scope = savedScope()) {
      mockReadyPreflightAndRoster();
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [teamFixture(true)] });
      mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [scope] });
    }
    function Address() {
      const location = useLocation();
      return <><output data-testid="address">{location.pathname + location.search}</output><Link to="/repositories/new">Plain wizard</Link></>;
    }
    const open = (entry: string) =>
      render(<MemoryRouter initialEntries={[entry]}><RepositorySetupPage /><Address /></MemoryRouter>);
    function expectNoWrite() {
      for (const write of [mocks.createAgentTeamPreset, mocks.createTeamGithubScope, mocks.updateAgentTeamPreset,
        mocks.updateAgentTeamLeader, mocks.updateTeamGithubScope, mocks.launchAgentTeam]) expect(write).not.toHaveBeenCalled();
    }
    async function reviewCurrentActivation() {
      await screen.findByRole("heading", { name: "Saved configuration" });
      fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
      await screen.findByText(/Current result/);
      fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
      return screen.findByRole("button", { name: "Switch on this repository" });
    }

    it.each([
      ["a person merges", {}],
      ["another daily cap and an old access record", { merge_policy: "auto", max_auto_merges_per_day: 2, github_auth_mode: "unknown" }],
    ] as const)("opens from the address, writes nothing, and can finish the setup (%s)", async (_case, extra) => {
      serveSaved(savedScope(extra));
      mocks.updateTeamGithubScope.mockResolvedValue(savedScope({ ...extra, enabled: true }));
      open(address);

      await screen.findByRole("heading", { name: "Saved configuration" });
      expect(screen.getByText(/Repository record #55 is disabled/)).toBeInTheDocument();
      expect(screen.queryByLabelText("Repository owner")).not.toBeInTheDocument();
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(mocks.apiClient).not.toHaveBeenCalled();
      expectNoWrite();

      fireEvent.click(await reviewCurrentActivation());
      await waitFor(() => expect(mocks.updateTeamGithubScope).toHaveBeenCalledWith(55, { enabled: true }, expect.anything()));
    });

    it("puts the address on the page after a save, and a reload shows the same step", async () => {
      serveSaved();
      mocks.createAgentTeamPreset.mockResolvedValue(teamFixture(true));
      open("/repositories/new");
      await runDraftToSavedSetup();
      await waitFor(() => expect(screen.getByTestId("address")).toHaveTextContent(address));
      // The page that saved stays as it is: its current check is not thrown away.
      expect(screen.getByText(/Current result/)).toBeInTheDocument();

      cleanup();
      open(address);
      await screen.findByRole("heading", { name: "Saved configuration" });

      fireEvent.click(screen.getByRole("link", { name: "Plain wizard" }));
      expect(await screen.findByLabelText("Repository owner")).toHaveValue("");
    });

    it.each([
      ["gone", "This saved repository does not exist."],
      ["unreadable", "The saved repository could not be read."],
    ])("says so for a repository that is %s, with no empty form", async (variant, message) => {
      serveSaved();
      if (variant === "gone") mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [] });
      else mocks.fetchAgentTeamPresets.mockRejectedValue(new mocks.ApiHttpError("Server said no", 500));
      open(address);

      expect(await screen.findByText(message, { exact: false })).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Repositories" })).toHaveAttribute("href", "/repositories");
      expect(screen.queryByLabelText("Repository owner")).not.toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: "Saved configuration" })).not.toBeInTheDocument();
    });

    it("shows a person without the permission the step and what is missing", async () => {
      const allowed = mocks.permissions.whyNot;
      mocks.permissions.whyNot = () => "Only an admin or a team director can do this.";
      mocks.permissions.role = "member";
      try {
        serveSaved();
        open(address);
        await screen.findByRole("heading", { name: "Saved configuration" });
        expect(screen.getAllByText("Only an admin or a team director can do this.").length).toBeGreaterThan(0);
        fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
        expect(mocks.fetchConfigurationObservation).not.toHaveBeenCalled();
        expectNoWrite();
      } finally {
        mocks.permissions.whyNot = allowed;
      }
    });

    it("refuses to enable a repository that changed after the page was opened", async () => {
      serveSaved();
      open(address);
      const enable = await reviewCurrentActivation();
      mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [savedScope({ base_ref: "origin/another" })] });
      fireEvent.click(enable);

      expect(await screen.findByRole("alert")).toHaveTextContent(/saved scope changed/i);
      expectNoWrite();
    });
  });

  describe("the saved step says what to do (#3506)", () => {
    const address = "/repositories/new?scope_id=55";
    const savedScope = () => scopeFixture(55, 12, false, "synthetic-product", "albiex-synth-city-ready");
    async function openSaved(team: ReturnType<typeof teamFixture>, readiness: Record<string, unknown> = { status: "ready", blockers: [] }) {
      mockReadyPreflightAndRoster();
      mocks.apiClient.mockImplementation((endpoint: string) => {
        if (endpoint.startsWith("factory/setup-preflight")) return Promise.resolve({ status: "ready", observed_at: "2026-10-05T00:00:00Z", checks: {} });
        return Promise.resolve({ observed_at: "2026-10-05T00:00:00Z", ...readiness });
      });
      mocks.fetchAgentTeamPresets.mockResolvedValue({ presets: [team] });
      mocks.fetchTeamGithubScopes.mockResolvedValue({ scopes: [savedScope()] });
      render(<MemoryRouter initialEntries={[address]}><RepositorySetupPage /></MemoryRouter>);
      await screen.findByRole("heading", { name: "Saved configuration" });
    }
    async function review() {
      fireEvent.click(screen.getByRole("button", { name: "Check access and labels" }));
      await screen.findByText(/Current result/);
      fireEvent.click(screen.getByRole("button", { name: "Review before switching on" }));
      await screen.findByRole("button", { name: "Switch on this repository" });
    }
    const blocker = (code: string, message: string, extra: Record<string, unknown> = {}) => ({ code, message, ...extra });
    const unbound = (...names: string[]) => blocker("provider_mail_not_ready", "Sessions are required.", { slot_names: names });
    const listed = () => within(screen.getByRole("status", { name: "Shared readiness blockers" })).getAllByRole("listitem")
      .map((item) => item.textContent);

    it.each([
      ["no agent was started", [
        blocker("leader_binding_missing", "Leader is not confirmed."),
        blocker("owner_binding_missing", "An owner is required."),
        unbound("Leader", "Worker A"),
      ], ["Start the agents first (step 1): Leader, Worker A. leader_binding_missing, owner_binding_missing, provider_mail_not_ready"]],
      ["the Leader has another problem and a worker was not started", [
        blocker("leader_binding_stale", "Leader is not confirmed."),
        blocker("owner_binding_missing", "An owner is required."),
        unbound("Leader", "Worker A"),
      ], [
        "Start the agents first (step 1): Worker A. owner_binding_missing, provider_mail_not_ready",
        "Leader is not confirmed. leader_binding_stale",
      ]],
      ["the Leader is missing, changed during the check, and a worker was not started", [
        blocker("leader_binding_missing", "Leader is not confirmed."),
        blocker("owner_binding_missing", "An owner is required."),
        unbound("Leader", "Worker A"),
        blocker("binding_changed_during_observation", "The binding changed.", { slot_ids: [101] }),
      ], [
        "Start the agents first (step 1): Worker A. owner_binding_missing, provider_mail_not_ready",
        "Leader is not confirmed. leader_binding_missing",
        "The binding changed. binding_changed_during_observation",
      ]],
      ["every unconnected agent has another problem", [
        blocker("owner_binding_stale", "An owner session is not current.", { slot_ids: [102] }),
        blocker("owner_binding_missing", "An owner is required."),
        unbound("Worker A"),
      ], [
        "An owner session is not current. owner_binding_stale",
        "An owner is required. owner_binding_missing",
        "Sessions are required. provider_mail_not_ready",
      ]],
    ])("says what solves the blockers when %s", async (_case, blockers, expected) => {
      await openSaved(teamFixture(true), { status: "blocked", blockers });
      await review();
      expect(listed()).toEqual(expected);
      expect(screen.getByRole("button", { name: "Switch on this repository" })).toBeDisabled();
    });

    it("sends an installation check without a result to Check now", async () => {
      const entry = (code: string, summary: string, checked_at: string | null) => ({ code, state: "unknown", summary, checked_at });
      await openSaved(teamFixture(true), {
        status: "ready", blockers: [], cache_state: "fresh", warnings: [],
        would_block: [entry("github.ci_on_base", "No check result is available", null),
          entry("scope.ready_label", "Ready label is unknown", "2026-10-05T00:00:00Z")],
      });
      await review();
      const region = screen.getByRole("region", { name: "Unknown checks" });
      const [without, checked] = within(region).getAllByRole("listitem");
      expect(within(without).getByRole("link", { name: "Open Installation and select Check now" })).toHaveAttribute("href", "/installation");
      expect(within(checked).queryByRole("link")).not.toBeInTheDocument();
    });

    it("warns about the Codex hook question only while a Codex agent is selected", async () => {
      const team = teamFixture(true);
      team.slots[0].provider = "claude-code";
      await openSaved(team);
      const note = () => screen.queryByText(/Hooks need review/);
      expect(note()).not.toBeInTheDocument();
      fireEvent.click(screen.getByLabelText(/Include the Leader/));
      expect(note()).not.toBeInTheDocument();
      fireEvent.click(screen.getByLabelText("Worker A (codex-cli)"));
      expect(note()).toHaveTextContent(/"Trust all and continue" trusts every new or changed hook/);
      fireEvent.click(screen.getByLabelText("Worker A (codex-cli)"));
      expect(note()).not.toBeInTheDocument();
    });

    it.each([
      ["Leader", "Include the Leader in this reviewed launch plan"],
      ["Ada", "Include Leader Ada in this reviewed launch plan"],
    ])("names the Leader %s without repeating the word", async (name, label) => {
      const team = teamFixture(true);
      team.slots[0].display_name = name;
      await openSaved(team);
      expect(screen.getByLabelText(label)).toBeInTheDocument();
      expect(screen.queryByText(/Leader Leader/)).not.toBeInTheDocument();
    });
  });
});
