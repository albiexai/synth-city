import { contrastFailures, useTheme, type Theme } from "../support/contrast";
import { expect, test } from "../support/guard";

const checkout = "/synthetic/readiness-checkout";
const observedAt = "2026-12-10T18:02:00Z";
const team = {
  id: 12, name: "Fixture team", autonomy_enabled: true, leader_slot_id: 101, updated_at: observedAt,
  slots: [{ id: 101, display_name: "Fixture leader", enabled: true, provider: "codex-cli", role: "Leader", repo_path: checkout }],
};
const scope = {
  id: 55, preset_id: team.id, repo_owner: "fixture", repo_name: "readiness", repo_path: checkout,
  dispatch_label: "albiex-synth-city-ready", design_label: "albiex-synth-city-design", base_ref: "origin/HEAD",
  github_auth_mode: "ambient", github_auth_configured: true, github_poll_token_configured: true,
  merge_policy: "human", enabled: false,
};
const warning = {
  code: "services.backup_age", state: "warn", summary: "Backup is overdue", checked_at: observedAt,
  acknowledged: false, acknowledged_by: null, acknowledged_at: null, reason: null,
};
const cases: { width: number; theme: Theme; directsTeam: boolean }[] = [
  { width: 1440, theme: "light", directsTeam: true },
  { width: 1440, theme: "dark", directsTeam: true },
  { width: 390, theme: "light", directsTeam: true },
  { width: 390, theme: "dark", directsTeam: true },
  { width: 390, theme: "dark", directsTeam: false },
];

for (const { width, theme, directsTeam } of cases) {
  test(`@active scoped readiness at ${width} px in ${theme} for ${directsTeam ? "a team Director" : "another admin"}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await useTheme(page, theme);
    await page.addInitScript(() => sessionStorage.setItem("synthCityUserSession", "synthetic-h5-admin-session"));
    const mutations: string[] = [];
    page.on("request", (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith("/api/v1/agent-teams/") && ["POST", "PUT", "PATCH", "DELETE"].includes(request.method())) {
        mutations.push(pathname);
      }
    });
    await page.route("**/api/v1/auth/status", (route) => route.fulfill({ json: { signin_enabled: true, device_flow_enabled: false } }));
    await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: {
      user_id: 25, github_login: "fixture-admin", display_name: "Fixture Admin", role: "admin",
      is_bootstrap: false, credential: "session", directed_preset_ids: directsTeam ? [team.id] : [],
    } }));
    await page.route("**/api/v1/agent-teams/presets", (route) => route.fulfill({ json: { presets: [team] } }));
    await page.route("**/api/v1/agent-teams/presets/12/github-scopes", (route) => route.fulfill({ json: { scopes: [scope] } }));
    await page.route("**/api/v1/agent-teams/presets/12/supervisor", (route) => {
      const request = route.request();
      expect(request.method()).toBe("GET");
      const headers = request.headers();
      expect(headers["x-synth-city-user-session"]).toBe("synthetic-h5-admin-session");
      expect(headers["x-synth-city-operator-token"]).toBeUndefined();
      return route.fulfill({ json: {
        status: "healthy",
        actor_id: 42,
        address: { actor_id: 42, address: "external_actor:42", display_name: "Fixture Supervisor" },
        checked_at: observedAt,
        next_check_at: "2026-12-10T18:32:00Z",
        grace_seconds: 1800,
        note: null,
        attention: null,
      } });
    });
    await page.route("**/api/v1/agent-teams/configuration-observation", (route) => route.fulfill({ json: {
      observed_at: observedAt, complete: true, presets: [team], scopes: [scope],
    } }));
    await page.route("**/api/v1/factory/setup-preflight", (route) => route.fulfill({ json: {
      status: "ready", observed_at: observedAt, checks: {},
    } }));
    await page.route("**/api/v1/agent-teams/github-scopes/55/activation-readiness", (route) => route.fulfill({ json: {
      status: "ready", observed_at: observedAt, blockers: [], cache_state: "fresh",
      would_block: [
        { code: "github.ci_on_base", state: "fail", summary: "CI misses the base branch", checked_at: observedAt },
        { code: "scope.ready_label", state: "unknown", summary: "Ready label is unknown", checked_at: null },
      ],
      warnings: [warning],
    } }));
    const writes: unknown[] = [];
    await page.route("**/api/v1/agent-teams/github-scopes/55/readiness-warnings/services.backup_age/acknowledge", (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().headers()["x-synth-city-user-session"]).toBe("synthetic-h5-admin-session");
      expect(route.request().headers()["x-synth-city-operator-token"]).toBeUndefined();
      writes.push(route.request().postDataJSON());
      return route.fulfill({ json: {
        code: warning.code, acknowledged: true, acknowledged_by: "Fixture Admin",
        acknowledged_at: observedAt, reason: "<b>Backup retried successfully</b>",
      } });
    });

    await page.goto("/repositories/new?team_id=12");
    await page.getByText("Enter the details by hand", { exact: true }).click();
    await page.getByLabel("Repository owner").fill(scope.repo_owner);
    await page.getByLabel("Repository name").fill(scope.repo_name);
    await page.getByLabel("Primary checkout path").fill(checkout);
    await page.getByRole("button", { name: "Check access and labels" }).click();
    await expect(page.getByText(/Current result: ready/)).toBeVisible();
    await page.getByRole("button", { name: "Continue to configuration" }).click();
    await expect(page.getByLabel("Team setup")).toHaveValue("existing");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(page.getByText("Fixture Supervisor (external_actor:42)", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Skip optional steps" }).click();
    if (directsTeam) {
      await page.getByLabel(/Save configuration only/).check();
      await page.getByRole("button", { name: "Save configuration" }).click();
    } else {
      await page.getByRole("button", { name: "Open saved configuration" }).click();
    }
    await page.getByRole("button", { name: "Review current activation and overlap" }).click();

    const advisory = page.getByRole("region", { name: "Installation checks that would block" });
    await expect(advisory.getByText("CI misses the base branch")).toBeVisible();
    await expect(advisory.getByRole("link", { name: "Open fix on Installation" })).toHaveAttribute("href", "/installation");
    // #2249: on a phone the details take the whole row and the link sits below them; with room the link stays beside them.
    const row = advisory.getByRole("listitem").first();
    const rowBox = (await row.boundingBox())!;
    const detailsBox = (await row.locator("xpath=./div").boundingBox())!;
    const linkBox = (await advisory.getByRole("link", { name: "Open fix on Installation" }).boundingBox())!;
    if (width <= 400) {
      expect(linkBox.y).toBeGreaterThanOrEqual(detailsBox.y + detailsBox.height - 1);
      expect(detailsBox.width).toBeGreaterThanOrEqual(rowBox.width * 0.9);
      const summaryLines = await advisory.getByText("CI misses the base branch").evaluate((element) =>
        Math.round(element.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight)));
      expect(summaryLines).toBeLessThanOrEqual(3);
    } else {
      expect(linkBox.y).toBeLessThan(detailsBox.y + detailsBox.height);
      expect(linkBox.x).toBeGreaterThan(detailsBox.x + detailsBox.width - 1);
    }
    await expect(page.getByRole("region", { name: "Unknown checks" }).getByText("Ready label is unknown")).toBeVisible();
    const enableScope = page.getByRole("button", { name: "Enable this scope" });
    const warnings = page.getByRole("region", { name: "Warnings" });
    const acknowledge = warnings.getByRole("button", { name: "Acknowledge Backup is overdue" });
    if (directsTeam) {
      await expect(enableScope).toBeEnabled();
      await acknowledge.click();
      const form = warnings.getByRole("form", { name: "Acknowledge Backup is overdue" });
      await expect(form.getByRole("button", { name: "Acknowledge", exact: true })).toBeDisabled();
      await form.getByRole("textbox").fill("  Backup retried successfully  ");
      await form.getByRole("button", { name: "Acknowledge", exact: true }).click();
      await expect(warnings.getByText("<b>Backup retried successfully</b>")).toBeVisible();
      await expect(warnings.getByText(/Acknowledged by Fixture Admin/)).toBeVisible();
      expect(writes).toEqual([{ reason: "Backup retried successfully" }]);
    } else {
      await expect(enableScope).toHaveAttribute("aria-disabled", "true");
      await expect(enableScope).toHaveAccessibleDescription("You are not a Director of this team.");
      await enableScope.press("Enter");
      await enableScope.dispatchEvent("click");
      await expect(acknowledge).toBeDisabled();
      await expect(warnings.getByText("Only a Director of this team can acknowledge warnings.")).toHaveCount(1);
      expect(writes).toEqual([]);
      expect(mutations).toEqual([]);
    }

    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    expect(await contrastFailures(advisory)).toEqual([]);
    expect(await contrastFailures(warnings)).toEqual([]);
  });
}
