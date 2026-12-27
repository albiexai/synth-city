import { MemoryRouter, Routes, Route, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AgentTeamsPage } from "../src/features/agent-teams/AgentTeamsPage";
import { runTeamActionWithCredential } from "../src/features/agent-teams/teamActionPermissions";
import * as permissionsModule from "../src/features/auth/usePermissions";
import { refreshCredentials } from "../src/features/auth/useSession";
import type { DirectorCredential } from "../src/lib/authHeaders";
import {
  fetchAgentTeamPresets,
  fetchTeamGithubScopes,
  fetchTeamSupervisor,
  fetchGithubWorkItems,
  launchAgentTeam,
  planAgentTeamLaunch,
  updateAgentTeamPreset,
} from "../src/features/agent-teams/api";
import {
  clearOperatorToken,
  getOperatorToken,
  setOperatorToken,
} from "../src/features/agent-teams/operatorAuth";
import { ApiHttpError } from "../src/lib/api";
import { clearUserSession, setUserSession } from "../src/lib/authHeaders";
import type {
  AgentTeamLaunchPlan,
  AgentTeamLaunchResult,
  AgentTeamPreset,
  GithubWorkItem,
  TeamGithubScope,
} from "../src/types/agentTeams";

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

vi.mock("../src/features/agent-teams/api", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../src/features/agent-teams/api")>();
  return {
    ...actual,
    fetchAgentTeamPresets: vi.fn(),
    fetchTeamGithubScopes: vi.fn().mockResolvedValue({ scopes: [] }),
    fetchTeamSupervisor: vi.fn(),
    fetchGithubWorkItems: vi.fn().mockResolvedValue({ items: [] }),
    fetchGithubRecoveryGateActive: vi.fn().mockResolvedValue({ active: false }),
    fetchAgentTeamActivity: vi.fn().mockImplementation(async (presetId: number) => ({ preset_id: presetId, slots: [], valid_until: new Date(Date.now() + 15000).toISOString() })),
    planAgentTeamLaunch: vi.fn(),
    launchAgentTeam: vi.fn(),
    updateAgentTeamPreset: vi.fn(),
  };
});

vi.mock("../src/features/agent-teams/BacklogCoordination", () => ({ BacklogCoordination: () => null }));
// The summary card has its own tests. Its network read would change the timing of these route tests.
vi.mock("../src/features/agent-teams/TeamSummaryCard", () => ({ TeamSummaryCard: () => null, TeamSummaries: () => null }));
// The milestone list has its own tests (#1337). Its read would add a second alert to the refresh test.

vi.mock("../src/hooks/useProviders", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../src/hooks/useProviders")>();
  return {
    ...actual,
    fetchProviderLaunchOptions: vi.fn(async (provider: string) => ({
      provider,
      supported_launch_modes: ["plain"],
    })),
  };
});

const timestamp = "2026-10-01T12:00:00Z";

const preset: AgentTeamPreset = {
  id: 1,
  name: "Test team",
  created_at: timestamp,
  updated_at: timestamp,
  autonomy_enabled: false,
  slots: [
    {
      id: 2,
      preset_id: 1,
      position: 1,
      display_name: "Leader",
      provider: "codex-cli",
      repo_id: "repo",
      repo_path: "/tmp/repo",
      repo_name: "repo",
      launch_mode: "plain",
      launch_options: {},
      enabled: true,
      created_at: timestamp,
      updated_at: timestamp,
    },
  ],
};

const plan: AgentTeamLaunchPlan = {
  preset_id: 1,
  preset_name: "Test team",
  plan_hash: "plan-hash",
  generated_at: timestamp,
  can_launch: true,
  items: [
    {
      slot_id: 2,
      slot_name: "Leader",
      provider: "codex-cli",
      repo_id: "repo",
      repo_path: "/tmp/repo",
      repo_name: "repo",
      action: "spawn",
      status: "ready",
      reasons: [],
    },
  ],
  reuse_count: 0,
  adopt_count: 0,
  spawn_count: 1,
  skipped_count: 0,
  blocked_count: 0,
};

const result: AgentTeamLaunchResult = {
  launch_id: 3,
  preset_id: 1,
  preset_name: "Test team",
  plan_hash: "plan-hash",
  status: "completed",
  launched_at: timestamp,
  completed_at: timestamp,
  items: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  clearOperatorToken();
  vi.mocked(fetchAgentTeamPresets)
    .mockReset()
    .mockResolvedValue({ presets: [preset] });
  vi.mocked(fetchTeamGithubScopes)
    .mockReset()
    .mockResolvedValue({ scopes: [] });
  vi.mocked(fetchGithubWorkItems).mockReset().mockResolvedValue({ items: [] });
  vi.mocked(planAgentTeamLaunch).mockResolvedValue(plan);
  vi.mocked(launchAgentTeam).mockResolvedValue(result);
});

describe("Team member charter templates", () => {
  afterEach(() => {
    clearUserSession();
    clearOperatorToken();
  });

  it("waits for credentials, uses the current scope and Supervisor, and preserves existing text", async () => {
    const scope = (id: number, repo: string, label: string) => ({
      id, preset_id: preset.id, repo_owner: "example", repo_name: repo, base_ref: "origin/release/v4.6",
      dispatch_label: "ready-for-work", review_hold_label: label,
    }) as TeamGithubScope;
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue({
      presets: [{ ...preset, slots: [{ ...preset.slots[0], role: "Verifier", charter: "Existing charter." }] }],
    });
    vi.mocked(fetchTeamGithubScopes).mockResolvedValue({
      scopes: [scope(21, "first", "first-hold"), scope(22, "second", "second-hold")],
    });
    type Observation = Awaited<ReturnType<typeof fetchTeamSupervisor>>;
    const currentSupervisor: Observation = {
      actor_id: 7, address: { actor_id: 7, display_name: "Bound Supervisor", address: "external_actor:7" },
      status: "healthy", checked_at: null, next_check_at: null, grace_seconds: 1800, note: null, attention: null,
    };
    let returnKeyResponse: (value: Observation) => void = () => {};
    vi.mocked(fetchTeamSupervisor)
      .mockImplementationOnce(() => new Promise((resolve) => { returnKeyResponse = resolve; }))
      .mockResolvedValue(currentSupervisor);

    render(
      <MemoryRouter initialEntries={["/teams/1?tab=roster"]}>
        <Routes><Route path="/teams/:teamId" element={<AgentTeamsPage />} /></Routes>
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Actions for Leader" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
    const dialog = within(screen.getByRole("dialog", { name: "Edit Slot" }));
    const selector = await dialog.findByLabelText("Repository scope for template");
    expect(selector).toHaveValue("");
    expect(dialog.queryByText("first-hold")).not.toBeInTheDocument();
    fireEvent.change(selector, { target: { value: "21" } });
    expect(dialog.getByText("first-hold")).toBeInTheDocument();
    fireEvent.change(selector, { target: { value: "22" } });
    expect(dialog.queryByText("first-hold")).not.toBeInTheDocument();
    expect(dialog.getByText("second-hold")).toBeInTheDocument();

    expect(fetchTeamSupervisor).not.toHaveBeenCalled();
    act(() => setOperatorToken("synthetic-charter-key"));
    await waitFor(() => expect(fetchTeamSupervisor).toHaveBeenCalledWith(
      1, { kind: "key", token: "synthetic-charter-key" }, expect.any(AbortSignal),
    ));
    const keyRequest = vi.mocked(fetchTeamSupervisor).mock.calls[0];
    act(() => {
      setUserSession("synthetic-charter-session");
      refreshCredentials();
    });
    expect(await dialog.findByText("Bound Supervisor (external_actor:7)")).toBeInTheDocument();
    expect(fetchTeamSupervisor).toHaveBeenLastCalledWith(
      1, { kind: "session", token: "synthetic-charter-session" }, expect.any(AbortSignal),
    );
    expect(keyRequest[2].aborted).toBe(true);
    await act(async () => returnKeyResponse({
      ...currentSupervisor,
      actor_id: 4, address: { actor_id: 4, display_name: "Outdated Supervisor", address: "external_actor:4" },
    }));
    expect(dialog.queryByText("Outdated Supervisor (external_actor:4)")).not.toBeInTheDocument();
    const charter = dialog.getByLabelText("Charter") as HTMLTextAreaElement;
    expect(charter.value).toBe("Existing charter.");
    fireEvent.click(dialog.getByRole("button", { name: "Start from a template" }));
    expect(charter.value).toBe("Existing charter.");
    fireEvent.click(dialog.getByRole("button", { name: "Append" }));
    expect(charter.value.startsWith("Existing charter.\n\n")).toBe(true);
    expect(charter.value).toContain("second-hold");
    expect(charter.value).toContain("Bound Supervisor (external_actor:7)");
    expect(charter.value).not.toContain("first-hold");
  });
});

describe("Autonomy refresh and recurring polling", () => { // invariant
  const retained: GithubWorkItem = {
    id: 91, scope_id: 2, repo_owner: "synthetic", repo_name: "retained",
    issue_number: 91, issue_title: "Retained synthetic issue", issue_url: "https://example.test/issues/91",
    issue_type: "code", dispatch_status: "merged", approval_round_count: 1, retry_count: 0,
    active_scope_revision: 0, attempt_phase: "implementation", diagnostic_retry_count: 0,
    retry_allowed: false, created_at: timestamp, updated_at: timestamp, github_updated_at: timestamp,
  };
  const visible = Object.getOwnPropertyDescriptor(document, "visibilityState");
  const flush = async () => { await act(async () => { await Promise.resolve(); }); };
  const advance = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
  const renderAutonomy = () => render(<MemoryRouter initialEntries={["/teams/1?tab=autonomy"]}><Routes><Route path="/teams/:teamId" element={<AgentTeamsPage />} /></Routes></MemoryRouter>);
  const panel = () => within(screen.getByRole("tabpanel"));
  const refresh = () => panel().getByRole("button", { name: "Refresh", exact: true });
  const freshness = () => panel().getByText(/Summary (updated|not refreshed yet)/).textContent;
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-10-04T12:00:00Z"));
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  });
  afterEach(() => {
    vi.useRealTimers();
    if (visible) Object.defineProperty(document, "visibilityState", visible);
    else delete (document as unknown as { visibilityState?: string }).visibilityState;
  });

  it("shows unknown freshness until successful load, leaves background refresh quiet, and retains prior data/time on failure", async () => {
    let initial!: (value: { items: GithubWorkItem[] }) => void;
    vi.mocked(fetchGithubWorkItems).mockImplementationOnce(() => new Promise(resolve => { initial = resolve; }));
    renderAutonomy(); await flush();
    expect(freshness()).toContain("Summary not refreshed yet");
    await act(async () => initial({ items: [retained] }));
    const loaded = freshness();
    expect(loaded).toContain("Summary updated");
    let background!: (value: { items: GithubWorkItem[] }) => void;
    vi.mocked(fetchGithubWorkItems).mockImplementationOnce(() => new Promise(resolve => { background = resolve; }));
    await advance(5000);
    expect(refresh()).toBeEnabled();
    expect(refresh().querySelector("svg")).not.toHaveClass("animate-spin");
    expect(freshness()).toBe(loaded);
    await act(async () => background({ items: [retained] }));
    const updated = freshness();
    expect(updated).not.toBe(loaded);
    vi.mocked(fetchGithubWorkItems).mockRejectedValueOnce(new Error("Synthetic failed refresh"));
    await advance(5000);
    expect(freshness()).toBe(updated);
    expect(panel().getByRole("alert")).toHaveTextContent("Synthetic failed refresh");
    expect(panel().getByText(/^1 item ·/)).toBeInTheDocument();
  });

  it("spins only an explicit manual Refresh while its request is pending", async () => {
    renderAutonomy(); await flush();
    let manual!: (value: { items: [] }) => void;
    vi.mocked(fetchGithubWorkItems).mockImplementationOnce(() => new Promise(resolve => { manual = resolve; }));
    fireEvent.click(refresh()); await flush();
    expect(refresh()).toBeDisabled();
    expect(refresh().querySelector("svg")).toHaveClass("animate-spin");
    await act(async () => manual({ items: [] }));
    expect(refresh()).toBeEnabled();
    expect(refresh().querySelector("svg")).not.toHaveClass("animate-spin");
  });

  it("keeps a pending manual spinner when a newer background poll finishes first", async () => {
    renderAutonomy(); await flush();
    let manual!: (value: { items: [] }) => void;
    vi.mocked(fetchGithubWorkItems).mockImplementationOnce(() => new Promise(resolve => { manual = resolve; }));
    fireEvent.click(refresh()); await flush();
    await advance(5000);
    expect(refresh()).toBeDisabled();
    expect(refresh().querySelector("svg")).toHaveClass("animate-spin");
    await act(async () => manual({ items: [] }));
    expect(refresh()).toBeEnabled();
    expect(refresh().querySelector("svg")).not.toHaveClass("animate-spin");
  });

  it("stops recurring scope/work-item polls on hidden document, Members, and unmount", async () => {
    const view = renderAutonomy(); await flush();
    const counts = () => [vi.mocked(fetchTeamGithubScopes).mock.calls.length, vi.mocked(fetchGithubWorkItems).mock.calls.length];
    const initial = counts();
    await advance(5000); expect(counts()).toEqual(initial.map(n => n + 1));
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    const hidden = counts(); await advance(10000); expect(counts()).toEqual(hidden);
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    await advance(5000); expect(counts()).toEqual(hidden.map(n => n + 1));
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Members" }), { button: 0, ctrlKey: false }); await flush();
    expect(screen.getByRole("tab", { name: "Members" })).toHaveAttribute("data-state", "active");
    const roster = counts(); await advance(15000); expect(counts()).toEqual(roster);
    view.unmount(); await advance(15000); expect(counts()).toEqual(roster);
  });

  it("ignores the old team's delayed autonomy response after the current team is loaded", async () => {
    const team2 = { ...preset, id: 2, name: "Second autonomy team", slots: preset.slots.map(slot => ({ ...slot, preset_id: 2 })) };
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [preset, team2] });
    let oldTeam!: (value: { items: GithubWorkItem[] }) => void;
    vi.mocked(fetchGithubWorkItems).mockImplementation(id => id === 1
      ? new Promise(resolve => { oldTeam = resolve; })
      : Promise.resolve({ items: [{ ...retained, id: 92, issue_number: 92, issue_title: "Current Team2 synthetic issue" }] }));
    function Navigation() {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/teams/2?tab=autonomy")}>Open second autonomy team</button>;
    }
    render(<MemoryRouter initialEntries={["/teams/1?tab=autonomy"]}><Navigation /><Routes><Route path="/teams/:teamId" element={<AgentTeamsPage />} /></Routes></MemoryRouter>);
    await flush();
    fireEvent.click(screen.getByRole("button", { name: "Open second autonomy team" })); await flush();
    expect(panel().getByText(/^1 item ·/)).toBeInTheDocument();
    const currentFreshness = freshness();
    await act(async () => oldTeam({ items: [retained, { ...retained, id: 93, issue_number: 93 }] }));
    expect(panel().queryByText(/^2 items ·/)).not.toBeInTheDocument();
    expect(panel().getByText(/^1 item ·/)).toBeInTheDocument();
    expect(freshness()).toBe(currentFreshness);
  });
});

describe("AgentTeamsPage credential permission checks", () => {
  const credential = { kind: "key", token: "fixture-director-key" } as const;

  it("denies permission before opening the credential prompt", async () => {
    const request = vi.fn(async () => credential);
    const assertCurrentTeam = vi.fn();
    const refused = new Error("You are not a Director of this team.");
    const permission = { assertAllowed: () => { throw refused; } };

    const write = vi.fn();
    await expect(runTeamActionWithCredential(request, write, assertCurrentTeam, permission)).rejects.toBe(refused);
    expect(assertCurrentTeam).toHaveBeenCalledOnce();
    expect(request).not.toHaveBeenCalled();
    expect(write).not.toHaveBeenCalled();
  });

  it("denies a write when directorship changes during the credential prompt", async () => {
    let finishPrompt!: (value: DirectorCredential) => void;
    const prompt = new Promise<DirectorCredential>((resolve) => { finishPrompt = resolve; });
    const request = vi.fn(() => prompt);
    const assertCurrentTeam = vi.fn();
    const write = vi.fn();
    const refused = new Error("You are not a Director of this team.");
    let directs = true;
    const permission = { assertAllowed: () => { if (!directs) throw refused; } };

    const pending = runTeamActionWithCredential(request, write, assertCurrentTeam, permission);
    expect(request).toHaveBeenCalledOnce();
    directs = false;
    finishPrompt(credential);
    await expect(pending).rejects.toBe(refused);
    expect(assertCurrentTeam).toHaveBeenCalledTimes(2);
    expect(write).not.toHaveBeenCalled();
  });

  it("blocks saving a team when the page loses directorship while the key prompt is open", async () => {
    let directs = true;
    const refusal = "You are not a Director of this team.";
    const usePermissions = permissionsModule.usePermissions;
    const readPermissions = vi.spyOn(permissionsModule, "usePermissions").mockImplementation(() => {
      const current = usePermissions();
      const whyNot: typeof current.whyNot = (holder) => {
        if (holder === "team_director") return directs ? null : refusal;
        if (holder === "admin" || holder === "settings") return "Only an admin can do this.";
        return null;
      };
      return { ...current, mode: "session", role: "member", whyNot, canAct: (holder, teamId) => whyNot(holder, teamId) === null };
    });
    vi.mocked(updateAgentTeamPreset).mockResolvedValue({ ...preset, name: "Renamed team" });
    const page = () => <MemoryRouter><AgentTeamsPage /></MemoryRouter>;
    const user = userEvent.setup();
    const view = render(page());

    try {
      await user.click(await screen.findByRole("button", { name: "Edit team" }));
      const name = screen.getByRole("textbox", { name: "Name", exact: true });
      await user.clear(name);
      await user.type(name, "Renamed team");
      await user.click(screen.getByRole("button", { name: "Save", exact: true }));
      const prompt = await screen.findByRole("dialog", { name: "Director key" });
      expect(updateAgentTeamPreset).not.toHaveBeenCalled();

      directs = false;
      view.rerender(page());
      await user.type(within(prompt).getByLabelText(/Director key/), "fixture-late-key");
      await act(async () => { await user.click(within(prompt).getByRole("button", { name: "Use key" })); });

      expect(getOperatorToken()).toBe("fixture-late-key");
      expect(updateAgentTeamPreset).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: "Director key" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Edit team" })).toHaveAccessibleDescription(refusal);
    } finally {
      readPermissions.mockRestore();
      clearOperatorToken();
    }
  });

});

describe("AgentTeamsPage launch authorization", () => { // invariant
  // #2089 (V2 review 274): the page's own key flow takes the session first, and a refused session is not a refused
  // key: the stored key stays and no key prompt opens.
  it("a refused session keeps the stored key and opens no key prompt", async () => {
    const user = userEvent.setup();
    setOperatorToken("stored-key");
    setUserSession("sess-1");
    try {
      vi.mocked(planAgentTeamLaunch).mockRejectedValueOnce(new ApiHttpError("The session was refused.", 401));
      render(
        <MemoryRouter>
          <AgentTeamsPage />
        </MemoryRouter>,
      );
      await user.click(await screen.findByRole("button", { name: "Plan launch" }));
      await waitFor(() => expect(planAgentTeamLaunch).toHaveBeenCalledTimes(1));
      expect(vi.mocked(planAgentTeamLaunch).mock.calls[0][2]).toEqual({ kind: "session", token: "sess-1" });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
      expect(screen.queryByRole("dialog", { name: "Director key" })).not.toBeInTheDocument();
      expect(planAgentTeamLaunch).toHaveBeenCalledTimes(1);
      expect(getOperatorToken()).toBe("stored-key");
    } finally {
      clearUserSession();
    }
  });

  it("shows only the token dialog before the first plan request", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentTeamsPage />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: "Plan launch" }),
    );
    const tokenDialog = await screen.findByRole("dialog", {
      name: "Director key",
    });
    expect(
      screen.queryByRole("dialog", { name: "Launch Plan" }),
    ).not.toBeInTheDocument();
    expect(planAgentTeamLaunch).not.toHaveBeenCalled();

    const input = within(tokenDialog).getByLabelText(/Director key/);
    await user.click(input);
    expect(input).toHaveFocus();
    await user.type(input, "test-token{Enter}");

    await waitFor(() =>
      expect(planAgentTeamLaunch).toHaveBeenCalledWith(
        1,
        { slot_ids: null, adopt_unbound_sessions: false, reuse_existing: true },
        { kind: "key", token: "test-token" },
      ),
    );
    expect(
      await screen.findByRole("dialog", { name: "Launch Plan" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "Director key" }),
    ).not.toBeInTheDocument();
  });

  it("hides the plan while re-prompting after a rejected launch token", async () => {
    setOperatorToken("old-token");
    vi.mocked(launchAgentTeam)
      .mockRejectedValueOnce(
        new ApiHttpError("The operator token was rejected.", 401),
      )
      .mockResolvedValueOnce(result);
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentTeamsPage />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: "Plan launch" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Launch Plan" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Launch" }));

    const tokenDialog = await screen.findByRole("dialog", {
      name: "Director key",
    });
    expect(
      screen.queryByRole("dialog", { name: "Launch Plan" }),
    ).not.toBeInTheDocument();
    const input = within(tokenDialog).getByLabelText(/Director key/);
    await user.click(input);
    await user.type(input, "new-token{Enter}");

    await waitFor(() =>
      expect(launchAgentTeam).toHaveBeenLastCalledWith(
        1,
        expect.objectContaining({ confirm_plan_hash: "plan-hash" }),
        { kind: "key", token: "new-token" },
      ),
    );
    expect(
      await screen.findByRole("dialog", { name: "Launch Plan" }),
    ).toBeInTheDocument();
  });

  it("shows the launch result message and the workspace trust change", async () => {
    setOperatorToken("test-token");
    vi.mocked(launchAgentTeam).mockResolvedValueOnce({
      ...result,
      items: [
        {
          slot_id: 2,
          slot_name: "Codex slot",
          action: "spawn",
          status: "spawned",
          provider: "codex-cli",
          repo_path: "/tmp/repo",
          session_name: "codex-slot",
          message:
            "Workspace trust prepared. Session spawned; waiting for Agent Mail registration. Codex: restart needed for observation.",
          workspace_trust_changed: true,
        },
      ],
    });
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentTeamsPage />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: "Plan launch" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Launch Plan" });
    await user.click(within(dialog).getByRole("button", { name: "Launch" }));

    expect(
      await within(dialog).findByText(/Codex: restart needed for observation/),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("Workspace trust changed"),
    ).toBeInTheDocument();
  });
});

describe("Teams current route and stale reads", () => { // invariant
  function Navigation() {
    const navigate = useNavigate();
    return (
      <button onClick={() => navigate("/teams/2?slot_id=2&review_launch=1")}>
        Open Team2 context
      </button>
    );
  }
  const team2 = {
    ...preset,
    id: 2,
    name: "Team2",
    slots: preset.slots.map((slot) => ({ ...slot, preset_id: 2 })),
  };
  const teams = { presets: [{ ...preset, name: "Team1" }, team2] };
  function renderTeams(path = "/teams/1?slot_id=2&review_launch=1") {
    return render(
      <MemoryRouter initialEntries={[path]}>
        <Navigation />
        <Routes>
          <Route path="/teams/:teamId" element={<AgentTeamsPage />} />
        </Routes>
      </MemoryRouter>,
    );
  }
  it("ignores an older preset response and binds the current URL controls to Team2", async () => {
    let release!: (value: { presets: AgentTeamPreset[] }) => void;
    vi.mocked(fetchAgentTeamPresets)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            release = resolve;
          }),
      )
      .mockResolvedValue(teams);
    renderTeams();
    await waitFor(() => expect(fetchAgentTeamPresets).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "Open Team2 context" }));
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument(),
    );
    await act(async () => release({ presets: [{ ...preset, name: "Team1" }] }));
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument();
    setOperatorToken("synthetic-route-operator");
    fireEvent.click(
      screen.getByRole("button", {
        name: "Review current authenticated launch plan",
      }),
    );
    await waitFor(() =>
      expect(planAgentTeamLaunch).toHaveBeenCalledWith(
        2,
        { slot_ids: [2], adopt_unbound_sessions: false, reuse_existing: true },
        { kind: "key", token: "synthetic-route-operator" },
      ),
    );
    expect(launchAgentTeam).not.toHaveBeenCalled();
  });
  it("keeps current URL controls bound to Team2 while its refresh is still pending", async () => {
    let release!: (value: { presets: AgentTeamPreset[] }) => void;
    vi.mocked(fetchAgentTeamPresets)
      .mockResolvedValueOnce(teams)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            release = resolve;
          }),
      );
    renderTeams();
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team1" })).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Open Team2 context" }));
    await waitFor(() => expect(fetchAgentTeamPresets).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument();
    await act(async () => release(teams));
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument();
  });
  it("does not expose an old pending launch plan after navigating to another team", async () => {
    let release!: (value: AgentTeamLaunchPlan) => void;
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue(teams);
    vi.mocked(planAgentTeamLaunch).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    setOperatorToken("synthetic-route-operator");
    renderTeams();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Review current authenticated launch plan",
      }),
    );
    await waitFor(() => expect(planAgentTeamLaunch).toHaveBeenCalledTimes(1));
    fireEvent.click(
      screen.getByRole("button", { name: "Open Team2 context", hidden: true }),
    );
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument(),
    );
    await act(async () => release(plan));
    expect(
      screen.queryByRole("dialog", { name: "Launch Plan" }),
    ).not.toBeInTheDocument();
    expect(launchAgentTeam).not.toHaveBeenCalled();
  });
  it("cancels a rejected launch token re-prompt on navigation and never retries the prior team", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue(teams);
    vi.mocked(planAgentTeamLaunch).mockImplementation(async (id) => ({
      ...plan,
      preset_id: id,
      preset_name: id === 1 ? "Team1" : "Team2",
    }));
    vi.mocked(launchAgentTeam).mockRejectedValueOnce(
      new ApiHttpError("Rejected operator token", 401),
    );
    setOperatorToken("synthetic-rejected-token");
    renderTeams();
    await user.click(
      await screen.findByRole("button", {
        name: "Review current authenticated launch plan",
      }),
    );
    const launch = await screen.findByRole("dialog", { name: "Launch Plan" });
    await user.click(within(launch).getByRole("button", { name: "Launch" }));
    await screen.findByRole("dialog", { name: "Director key" });
    expect(launchAgentTeam).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole("button", { name: "Open Team2 context", hidden: true }),
    );
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("dialog", { name: "Director key" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "Launch Plan" }),
    ).not.toBeInTheDocument();
    // A replacement credential belongs to a NEW explicit Team2 plan request.
    await user.click(
      screen.getByRole("button", {
        name: "Review current authenticated launch plan",
      }),
    );
    const current = await screen.findByRole("dialog", {
      name: "Director key",
    });
    await user.type(
      within(current).getByLabelText(/Director key/),
      "synthetic-current-token{Enter}",
    );
    await waitFor(() =>
      expect(
        vi.mocked(planAgentTeamLaunch).mock.calls.map((call) => call[0]),
      ).toEqual([1, 2]),
    );
    expect(
      await screen.findByRole("dialog", { name: "Launch Plan" }),
    ).toBeInTheDocument();
    expect(
      vi.mocked(launchAgentTeam).mock.calls.map((call) => call[0]),
    ).toEqual([1]);
    expect(vi.mocked(launchAgentTeam).mock.calls[0][2]).toEqual(
      { kind: "key", token: "synthetic-rejected-token" },
    );
  });
  it("ignores an old launch result without refreshing presets after navigation", async () => {
    let release!: (value: AgentTeamLaunchResult) => void;
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue(teams);
    vi.mocked(launchAgentTeam).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    setOperatorToken("synthetic-current-token");
    renderTeams();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Review current authenticated launch plan",
      }),
    );
    const launch = await screen.findByRole("dialog", { name: "Launch Plan" });
    fireEvent.click(within(launch).getByRole("button", { name: "Launch" }));
    await waitFor(() => expect(launchAgentTeam).toHaveBeenCalledTimes(1));
    fireEvent.click(
      screen.getByRole("button", { name: "Open Team2 context", hidden: true }),
    );
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument(),
    );
    const reads = vi.mocked(fetchAgentTeamPresets).mock.calls.length;
    await act(async () => release(result));
    expect(fetchAgentTeamPresets).toHaveBeenCalledTimes(reads);
    expect(
      screen.queryByRole("dialog", { name: "Launch Plan" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument();
  });
  it("retires an old initial scope response before it can switch the current roster tab", async () => {
    let release!: (
      value: Awaited<ReturnType<typeof fetchTeamGithubScopes>>,
    ) => void;
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue(teams);
    vi.mocked(fetchTeamGithubScopes)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            release = resolve;
          }),
      )
      .mockResolvedValue({ scopes: [] });
    renderTeams("/teams/1");
    await waitFor(() => expect(fetchTeamGithubScopes).toHaveBeenCalledWith(1));
    fireEvent.click(screen.getByRole("button", { name: "Open Team2 context" }));
    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument(),
    );
    await act(async () =>
      release({
        scopes: [{}] as Awaited<
          ReturnType<typeof fetchTeamGithubScopes>
        >["scopes"],
      }),
    );
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Team2" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Plan launch" })).toBeVisible();
    expect(fetchTeamGithubScopes).toHaveBeenCalledTimes(1);
  });
});
