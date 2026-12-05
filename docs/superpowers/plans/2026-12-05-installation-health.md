# Installation health (v4.5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In Synth City each task is **one v4.5 campaign work item and one PR under 1,500 changed lines**, reviewed by a verifier.

**Goal:** One place, a command and a page, that says whether a Synth City installation is correct, which requirement is wrong, and exactly how to fix it, without changing how a single-user factory behaves.

**Architecture:**
- An **async check engine** (`backend/app/services/installation/`) runs registered checks against an **installation layout** (a new `InstallationLayout`, from a TOML file or derived defaults).
- Results carry an optional **subject**, such as a scope, team or provider, so per-scope results are possible. They are cached with a freshness limit, and "never checked" counts as unknown.
- Three readers share the cache:
  - `synth-city doctor`;
  - `/health` and #941 findings, but **only for installations that declare a layout file**;
  - the **Installation** page with **Settings in force**.
- `activation-readiness` gains additive `would_block` and `warnings` from the cache and never changes what it refuses.

**Tech Stack:** Python 3.11+ (`tomllib` from the standard library, **no new dependency**), FastAPI, async SQLAlchemy, pytest; React 19 + TypeScript + Vitest; lucide icons.

**Spec:** `docs/superpowers/specs/2026-11-24-installation-v45-design.md` **§0 and §0.1** (these win). Campaign: `docs/superpowers/specs/2026-12-05-v45-campaign-design.md`. Revised after a builder check and an independent (Fable) review, 2026-12-05.

## Global Constraints

- **Unknown is never pass.**
  - An unreadable source, a missing command, a stale result, or a check that **never ran** is `unknown`.
  - A doctor run where an expected check id is missing exits `2`.
- **No secret value anywhere:** evidence, logs, API, CLI and tests show names, presence, owner and mode only. Tests assert the absence of values in output and in `caplog`.
- **No route to root, and no privileged execution.**
  - The only `sudo` invocation allowed is `sudo -n -l`, run as the controller, which only **lists** its own rights.
  - In Dedicated mode, tmux reads go through the existing agent-tmux wrapper the backend already uses.
  - Everything else that changes the boundary is a **printed command**.
- **The single-user factory is unchanged:**
  - `activation-readiness` keeps `status` and `blockers` exactly, including its early-return path;
  - `/health` keeps `status`;
  - existing install routes and their guards are untouched.
  - Installation reasons reach `/health` **only** when the layout comes from a file (`source == "file"`) and `settings.test_instance` is off. Dev, CI and e2e installs are unaffected.
- **Checks never block the event loop.** Subprocess, filesystem and network work runs in `asyncio.to_thread`, or as async I/O with timeouts of at most 10 s each. `activation-readiness` reads the **cache only**.
- **Guards:**
  - installation reads: `require_operator_for_file_access`;
  - refreshing checks: `require_operator_for_writes`, open without a key, like the settings family;
  - one-click fixes and acknowledgements: `require_director_action()`. Without a key they answer 503, and the page shows "set an operator key to enable fixes".
  - Step 1 maps these to `admin` / `settings` / `team_director` in its route-authority table; whichever merges second adds the entries.
  - Each guard gets a removal probe.
- **Installation findings send no Mail** (agent access is out of 4.5). They are opened without a scope.
- **Settings in force fail closed:** two **literal** frozensets, and any setting not listed is an error.
- **The agent user** is `settings.harness_agent_user` if set, otherwise `layout.agent_user`. A mismatch is a `warn`.
- **Not in 4.5:** `SYNTH_CITY_SETTINGS_FILE`, the user-service check, the `teams_agent_user` map, release folders, extending the `agent-config` helper, agent (Mail) access to health. A memory or disk shortfall is only ever `warn`.
- Generic for any installation and repository.

## Revision 2026-12-05b (mockup review, Director-approved). This section wins over the task text below.

**H1. IH-4 is split into two items:**
- **IH-4a:** the Installation page (Checks and Settings in force), the `GET /installation/checks` response shape (H2) and the navigation rules (H8).
- **IH-4b:** fix previews and actions, acknowledgements (H3), and the readiness panel's frontend (H5).

IH-4a comes after IH-3; IH-4b after IH-4a.

**H2. `GET /installation/checks`** returns:
`{mode, layout: {source, path, errors}, cache_state: "fresh"|"stale"|"warming_up"|"never_stored", checked_at, interval_seconds, counts: {required_failing, unknown, warn, pass}, results: [CheckResult]}`.

The page shows a banner for each layout and cache state: `installation-states.html`.

**H3. Acknowledgements need a reason and lapse.**
- `installation_acknowledgements` gains:
  - `actor_user_id` (nullable, FK `factory_users.id`, set from step 1's `current_principal` when present);
  - `reason` (1–500 characters, stored and shown as plain text);
  - `fingerprint`.
- Each check may define `ack_fingerprint(result) -> str`. The default is the state plus a hash of the evidence; `services.backup_age` uses the latest backup's id.
- An acknowledgement **lapses** when the current fingerprint differs.
- Each `warnings[]` entry carries `{code, acknowledged, acknowledged_by, acknowledged_at, reason}`.
- The audit event records the reason.
- Tests:
  - `test_ack_requires_reason` (422);
  - `test_ack_by_non_director_403`;
  - `test_ack_lapses_when_fingerprint_changes`;
  - `test_ack_reason_rendered_as_text`.

**H4. Unknown reaches readiness.** `would_block` and `warnings` also return entries in an `unknown` state when a mapped check is unknown, stale or never stored, and the response includes `cache_state`. Test `test_readiness_shows_unknown_when_cache_stale`.

**H5. The readiness panel's frontend is in IH-4b.**
- The Autonomy readiness view shows, in this order:
  - the blockers, unchanged;
  - "Installation checks that would block", **not enforced in 4.5**;
  - unknown entries;
  - warnings, with the acknowledge form (a reason is required).
- A non-Director sees the warnings with the form disabled and a single notice.
- Vitest covers each section and the non-Director view.

**H6. Settings in force** gains:
- `pending_value` for non-secrets whose `backend/.env` value differs from the value in force;
- `pending_change: bool` for secrets, never a value.

**H7. Printed fixes:**
- **Credential in a tmux environment:** two steps. First unset it with the layout's new `tmux_command: list[str]` field (default `["tmux"]`; in Dedicated mode, the agent-tmux wrapper). Then rotate the key.
- **YAML fixes** are multi-line blocks.
- **"Re-register member"** is a printed navigation path unless a controller route already exists.
- Fixes never contain a value.

**H8. Navigation.**
- With sign-in **off**, the Installation entry shows for everyone, like other pages.
- With sign-in **on**, it shows to admins only. A non-admin opening the URL sees "Only admins can view the installation". Readiness hides "Open fix on Installation" from non-admins.

**H9. Not in 4.5:** a health badge in the header.

**H10. Mockups:**
- The files are in `docs/superpowers/mockups/v4.5/`, with PNGs in `png/` (light and dark).
- They are binding for layout and copy. Where a mockup and this plan disagree, the plan wins and the builder notes it in the PR.

| Item | Mockups |
|---|---|
| IH-4a | `installation-checks.html`, `install-settings.html`, `install-states.html`, `install-phone.html` |
| IH-4b | `readiness.html`, plus the readiness and keyless parts of `install-states.html` |

## Review Focus

1. **A layout file that is absent, unreadable or partly invalid.** Checks depending on bad fields are `unknown` with the parse error (values redacted); the rest run. (IH-1 `test_partial_layout_marks_dependent_checks_unknown`.)
2. **tmux not running, or `tmux` missing.** The environment checks are `unknown`. (IH-2a `test_env_check_unknown_without_tmux`.)
3. **A secret's value under an unrelated variable name, in one tmux session only.** A fail naming `tmux:<session>` and the variable, with nothing in the logs. (IH-2a `test_env_check_matches_secret_value_in_one_session`.)
4. **A new `Settings` field added later.** The classification test fails until the field is listed. (IH-4 `test_every_setting_is_classified`.)
5. **The runner never storing results** (it crashed on its first pass). After the start-up grace, `/health` reports `installation_checks_unknown`. (IH-3 `test_never_populated_cache_is_unknown`.)

---

### Task 1 (IH-1): Layout, async check engine, cache and `synth-city doctor`

**Files:**
- Create:
  - `backend/app/services/installation/{__init__,layout,engine}.py`
  - `backend/app/services/installation/checks/__init__.py` (the registry, plus `EXPECTED_CHECK_IDS: frozenset[str]`, which grows in each later task)
  - `backend/app/cli/__init__.py`, `backend/app/cli/doctor.py`
  - `scripts/synth-city`: bash; `cd "$ROOT/backend"`, then `exec "$ROOT/backend/venv/bin/python" -m app.cli.<sub> "$@"`
- Modify: `backend/app/config.py`. Add `installation_layout_path: str | None = None` and `installation_check_interval_seconds: int = 600`.
- Test: `backend/tests/installation/test_layout.py`, `test_engine.py`, `test_doctor_cli.py`

**Interfaces (produced, frozen for later tasks):**
```python
# layout.py
Mode = Literal["quick_start", "dedicated"]
class InstallationLayout(BaseModel):          # extra="forbid"
    mode: Mode
    controller_user: str; agent_user: str; shared_group: str | None
    install_root: Path; state_dir: Path; work_root: Path
    controller_unit: str | None; tmux_unit: str | None
    backup_max_age_hours: int = 24; disk_warn_gb: int = 20
    wsl: bool                                  # detected, never read from the file
class LayoutResult(NamedTuple):
    layout: InstallationLayout; source: Literal["file", "derived"]
    path: Path | None; errors: list[str]       # field names with error kinds; values redacted
def load_layout(path: Path | None = None) -> LayoutResult
# The order: the explicit path, then settings.installation_layout_path,
# then /etc/synth-city/layout.toml (Dedicated), then ~/.config/albiex-synth-city/layout.toml, then derived.

# engine.py
State = Literal["pass", "warn", "fail", "unknown"]
Severity = Literal["required", "recommended"]
class Fix(BaseModel):
    kind: Literal["command", "action", "info"]; text: str; action_id: str | None = None
class CheckResult(BaseModel):
    id: str; subject: str | None              # e.g. "scope:11", "preset:9", "provider:codex-cli", "tmux:global"
    area: str; severity: Severity; state: State
    summary: str; evidence: dict[str, str]; fix: Fix | None; checked_at: datetime
@dataclass
class CheckContext:
    layout: LayoutResult; settings: Settings; now: datetime
    session_factory: Callable[[], AsyncContextManager[AsyncSession]] | None   # read-only use
    dotenv_readable: bool
class Check(Protocol):
    id: str; area: str; modes: frozenset[Mode]; depends_on_fields: frozenset[str]
    def severity(self, ctx: CheckContext) -> Severity: ...
    async def run(self, ctx: CheckContext) -> list[CheckResult]     # one result per subject
def register(check: Check) -> Check                                  # ids unique
async def run_checks(ctx: CheckContext, *, ids: set[str] | None = None) -> list[CheckResult]
class CheckCache:
    def __init__(self, interval_seconds: int, started_at: datetime): ...
    def store(self, results: list[CheckResult], now: datetime) -> None
    def results(self, now: datetime) -> list[CheckResult]   # older than 2 × interval → "unknown", summary "stale"
    def state(self, now: datetime) -> Literal["fresh", "stale", "warming_up", "never_stored"]
    # "warming_up" until started_at + 2 × interval with nothing stored; "never_stored" afterwards
check_cache: CheckCache                                      # process singleton
```
- `run_checks` runs checks concurrently, each with a 30 s overall timeout. An exception or timeout gives one `unknown` result whose evidence is `{"error": <exception class name>}`; the message is never included. Checks whose `depends_on_fields` intersect the layout errors are `unknown`. Checks for the other mode are omitted.
- `app/cli/doctor.py`:
  - `def main(argv: list[str] | None = None, *, registry: Sequence[Check] | None = None) -> int`. Tests call it **in-process** with a test registry; there is no injection through environment variables.
  - Flags: `--json` and `--scope N`. The readiness output is added in IH-3.
  - Exit codes:
    - `0` — no required check failed or unknown;
    - `1` — a required check failed;
    - `2` — a required check unknown, or an expected id missing (a registry import error counts as all missing);
    - `3` — usage error.
  - The doctor opens its own read-only database session from `settings.database_url`.

- [ ] **Step 1: Write the failing tests.**
  - `test_layout.py`:
    - `test_derived_quick_start_defaults_use_current_user`;
    - `test_dedicated_file_parsed`;
    - `test_partial_layout_marks_dependent_checks_unknown`;
    - `test_unreadable_layout_file_falls_back_with_error`;
    - `test_layout_errors_never_contain_values` (an invalid value `"s3cr3t-like"` does not appear in `errors`).
  - `test_engine.py`:
    - `test_check_exception_is_unknown_without_message`;
    - `test_check_timeout_is_unknown`;
    - `test_mode_filter_skips_other_mode_checks`;
    - `test_stale_cache_results_are_unknown`;
    - `test_never_populated_cache_state` (`warming_up` before the grace, `never_stored` after);
    - `test_duplicate_check_id_rejected`;
    - `test_multiple_subjects_per_check`.
  - `test_doctor_cli.py`:
    - `test_exit_1_on_required_fail`, `test_exit_0_on_recommended_warn_only`, `test_exit_2_on_required_unknown`;
    - `test_exit_2_when_expected_id_missing` (`EXPECTED_CHECK_IDS` is patched to include an id absent from the registry);
    - `test_usage_error_exit_3`;
    - `test_json_output_shape`;
    - one subprocess smoke test, `bash scripts/synth-city doctor --json` run from `/tmp`, which loads `backend/.env` (proved by a fixture setting visible in the output's layout source).
- [ ] **Step 2: Run** `cd backend && pytest tests/installation -v` → FAIL.
- [ ] **Step 3: Implement.** `wsl` is detected from `/proc/sys/kernel/osrelease` containing `microsoft`. `dotenv_readable` is `os.access(".env", os.R_OK)` from the backend working directory.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(installation): layout, async check engine, cache and synth-city doctor (#978)`.

### Task 2 (IH-2a): Machine checks: layout, permissions, services, secrets, resources, platform

**Files:**
- Create in `backend/app/services/installation/checks/`: `layout_checks.py`, `permissions.py`, `services.py`, `secrets_env.py`, `resources.py`, `platform_checks.py`.
- Test: `backend/tests/installation/test_checks_machine.py`, `test_checks_secrets_env.py`

**Interfaces:**
- Check ids (added to `EXPECTED_CHECK_IDS`):
  - `layout.mode`, `layout.users`, `layout.work_root`, `layout.tool_versions`, `layout.agent_user_consistent`
  - `permissions.agent_tmux_sudoers` and `permissions.agent_config_helper`, both via `sudo -n -l`. If the listing is unavailable the result is `unknown`. When the helper is disabled, `permissions.agent_config_helper` is `pass` with a `Fix(kind="info", text="agent-config helper not enabled; extending it arrives with 5.0")`.
  - `permissions.tmux_socket_reachable`, `permissions.ptrace`
  - `services.units_active`, `services.database_writable` (a write-ahead probe on the configured database only), `services.backup_age`
  - `secrets.operator_key_file`, `secrets.env_credentials`
  - `resources.memory` (below `settings.github_min_available_memory_mb` → `warn`), `resources.disk` (below `disk_warn_gb` → `warn`)
  - `network.loopback_only`, `platform.wsl_systemd`
- `secrets_env.py`:
  - `SECRET_VALUE_SETTINGS = ("operator_token", "github_token")` (step 2 adds the OAuth secret's name) and `KNOWN_SECRET_NAMES = ("OPERATOR_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")`.
  - `def env_credential_hits(environments: Mapping[str, Mapping[str, str]], secret_values: Sequence[str]) -> list[tuple[str, str]]` returns `(environment label, variable name)` pairs. A hit is a known name set to any non-empty value, **or** any variable whose value **equals** a configured secret of at least 16 characters.
  - Environments: `controller` (`os.environ`), `tmux:global`, and `tmux:<session>` for each session, read through the existing tmux access (the agent-tmux wrapper in Dedicated mode).
  - A hit is `fail` and `required`. tmux not reachable is `unknown`. `dotenv_readable` false is `unknown` for the value matching. The check is **skipped** (omitted) when `settings.test_instance` is on.
- `users.operator_key_present`: severity `recommended` in Quick start, `required` in Dedicated.

- [ ] **Step 1: Write the failing tests** (fakes for subprocess, `pwd`, `/proc` and environments; no real tmux or sudo):
  - `test_env_check_unknown_without_tmux`;
  - `test_env_check_matches_secret_value_in_one_session`: `{"tmux:s2": {"FOO": key}}` gives the hit `("tmux:s2","FOO")`; neither the rendered result nor `caplog.text` contains `key`;
  - `test_known_name_with_other_value_is_hit`;
  - `test_short_secret_not_value_matched` (15 characters);
  - `test_env_check_skipped_on_test_instance`;
  - `test_unreadable_dotenv_makes_value_matching_unknown`;
  - `test_controller_hit_is_required_fail`;
  - `test_sudo_listing_unavailable_is_unknown`;
  - `test_helper_disabled_is_info_not_fail`;
  - `test_resources_low_is_warn_not_fail`;
  - `test_operator_key_severity_by_mode`;
  - `test_agent_user_mismatch_warns`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `pytest tests/installation -v` → PASS.
- [ ] **Step 5: Commit** `feat(installation): machine checks (#978)`.

### Task 3 (IH-2b): Repository, harness and team checks, and `synth-city agent-mail apply`

**Files:**
- Create in `checks/`: `git_github.py`, `harnesses.py`, `scopes.py`, `teams.py`, `multi_user.py` (placeholders).
- Create: `backend/app/cli/agent_mail.py`.
- Modify:
  - `backend/app/services/agent_mail_install_service.py`:
    - the per-harness `apply_*` functions accept `db: AsyncSession | None`. With `None`, no `Backup` row is written, only the file backup in the caller's home.
    - the hook and MCP builders take an explicit `base_url: str | None`; the default is `synth_city_base_url()`, unchanged.
  - `scripts/synth-city`: add the `agent-mail` sub-command.
- Test: `backend/tests/installation/test_checks_repo_harness_team.py`, `test_agent_mail_cli.py`

**Interfaces:**
- Check ids, one result per subject:
  - `git.safe_directory` (subject: workspace)
  - `github.auth`
  - `github.repo_fetchable`, `github.base_branch`, `github.ci_on_base` (subject: `scope:N`)
  - `github.agent_token_rights`
  - `harness.binary`, `harness.login`, `harness.agent_mail` (subject: `provider:<id>`), `harness.codex_login_expiry`
  - `scope.ready_label`, `scope.lane_labels`, `scope.auto_merge_requirements`, `scope.supervisor_bound`, `scope.first_campaign_caution`, `scope.usable_workspace` (subject: `scope:N`)
  - `teams.workspaces`, `teams.members_registered`, `teams.supervisor_checkin` (subject: `preset:N`)
  - `users.first_admin`, `users.every_team_has_director`, `signin.configured`, `signin.allowlist`: placeholders, `unknown`, "available after multi-user step 1/2"
- **Agent homes in Dedicated mode:**
  - Reads use the existing contextvar mechanism (`utils/path_utils.set_scope_home`) set to the agent user's home (`pwd.getpwnam(agent_user).pw_dir`). There is no new `home` argument.
  - Sub-results that would run a harness binary as the controller (for example `codex mcp list`) are `unknown`, with the evidence "requires running as the agent user".
- **The printed fix for Agent Mail:**
  - `sudo -u {agent_user} -H {install_root}/scripts/synth-city agent-mail apply {provider} --url {base_url}`, where `base_url` is the controller's `synth_city_base_url()`.
  - `app/cli/agent_mail.py apply <harness> --url URL` calls `apply_<harness>(db=None, base_url=URL)` for the calling user only, prints the changed paths, and exits `0` on success or `1` on failure.

- [ ] **Step 1: Write the failing tests:**
  - `test_ci_on_base_per_scope` (fixture workflows; one scope passes, one fails, each with its subject);
  - `test_dedicated_harness_uses_agent_home_contextvar` (asserts the contextvar is set to the fake `pw_dir` during the read and restored afterwards);
  - `test_dedicated_harness_binary_subresult_unknown`;
  - `test_dedicated_unreadable_agent_home_unknown`;
  - `test_scope_lane_labels_unmatched_fails`;
  - `test_auto_merge_requirements` (auto merge with no enabled verifier → fail);
  - `test_agent_mail_cli_writes_only_callers_home_and_no_db` (subprocess with `HOME=tmp_path`; the database file is unchanged; the hook file contains the `--url` value);
  - `test_multi_user_placeholders_unknown`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `pytest tests/installation tests/agent_mail -k "install or installation" -v` → PASS. Then run `bash scripts/synth-city doctor` on the isolated instance; it lists every area.
- [ ] **Step 5: Commit** `feat(installation): repository, harness and team checks; agent-mail apply command (#978)`.

### Task 4 (IH-3): Runner, `/health`, findings and readiness "would block"

**Depends on IH-2a and IH-2b.**

**Files:**
- Create:
  - `backend/app/services/installation/runner.py`
  - `backend/app/services/installation/readiness.py`
  - `backend/app/api/v1/installation.py`: `GET /installation/checks` and `POST /installation/checks/refresh`
- Modify:
  - `backend/app/main.py`: lifespan; the runner starts **only when not `test_instance`**;
  - `backend/app/services/operations_health_service.py`:
    - the finding kind `installation_check_failed` (subject = `check id[@subject]`), opened **without scope** and **without the operator notice or Mail**;
    - the reason `installation_checks_unknown`;
    - both apply only when the layout source is `"file"`;
  - `backend/app/api/v1/agent_teams.py` `read_activation_readiness`: append `would_block` and `warnings` from the **cache** (results with subject `scope:{id}`) at every return, including the early return;
  - `backend/app/cli/doctor.py`: a readiness section and `--scope N`;
  - `backend/app/api/v1/router.py`: include the router.
- Test: `backend/tests/installation/test_health_integration.py`, `test_readiness.py`, `test_installation_routes.py`

**Interfaces:**
- Produces:
  - `def would_block(scope_id: int, results: list[CheckResult]) -> list[dict]`, mapping `github.ci_on_base`, `scope.ready_label`, `scope.lane_labels`, `scope.usable_workspace`, `github.repo_fetchable`, `users.operator_key_present` and `scope.auto_merge_requirements` failures to codes;
  - `def readiness_warnings(scope_id: int, results: list[CheckResult], acknowledged: set[str]) -> list[dict]`, codes from `scope.supervisor_bound`, `services.backup_age`, `scope.first_campaign_caution`, `github.agent_token_rights`, `resources.memory`, `resources.disk`, each with `acknowledged: bool`.
  - The doctor and the route call the same functions.
- `acknowledged` is empty until IH-4 adds acknowledgements.

- [ ] **Step 1: Write the failing tests:**
  - `test_failed_required_check_degrades_health_and_opens_unscoped_finding`, asserting no `MailMessage` is created;
  - `test_passing_again_resolves_finding`;
  - `test_stale_cache_degrades_health_as_unknown`;
  - `test_never_populated_cache_is_unknown`;
  - `test_derived_layout_never_affects_health`;
  - `test_runner_not_started_on_test_instance`;
  - the existing `test_test_instance.py` `/health` key pins pass **unchanged**;
  - `test_activation_readiness_unchanged_when_would_block_fails`: `status == "ready"`, `blockers == []`, a non-empty `would_block`;
  - `test_activation_readiness_early_return_has_additive_keys`;
  - `test_doctor_and_readiness_agree` (the same results give the same codes per scope);
  - `test_installation_checks_read_needs_key_when_configured`;
  - `test_refresh_open_without_key`;
  - a removal probe for each new guard.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** The runner loop never raises: an exception leaves the cache to go stale. **Step 4: Run** `pytest tests/installation tests/test_operations_health.py tests/test_test_instance.py tests/agent_teams -k "readiness or health or installation" -v` → PASS.
- [ ] **Step 5: Commit** `feat(installation): runner, health findings and readiness would-block (#978)`.

### Task 5 (IH-4): Installation page, Settings in force, fixes and acknowledgements

**Depends on IH-3** (it extends `installation.py`).

**Files:**
- Create:
  - `backend/app/services/installation/settings_view.py`;
  - an `installation_acknowledgements` table in `backend/app/models/database.py` (`scope_id`, `code`, `acknowledged_at`, `actor_kind`, `evidence` JSON), created through the compat migration path in `backend/app/database.py`;
  - `frontend/src/features/installation/{InstallationPage.tsx, components/ChecksByArea.tsx, components/SettingsInForce.tsx, components/FixPreviewDialog.tsx, api.ts, types.ts}`.
- Modify:
  - `backend/app/api/v1/installation.py`, adding:
    - `GET /installation/settings` (`require_operator_for_file_access`);
    - `POST /installation/fixes/{action_id}` (`require_director_action("FIX")`). Actions: `refresh_checks` and `rerun_activation_readiness:{scope_id}`; `reregister_member:{slot_id}` **only if** an existing route already performs it, otherwise it is a printed command. `GET` with `?preview=1` returns what will happen. Each action writes an audit event.
    - `POST /agent-teams/github-scopes/{scope_id}/readiness-warnings/{code}/acknowledge` (`require_director_action()`), stored with the evidence and audited;
  - `readiness.py`: read the acknowledgements;
  - `frontend/src/App.tsx` (`/installation`);
  - `frontend/src/components/layout/Sidebar.tsx` (entry "Installation", lucide `ShieldCheck`).
- Test: `backend/tests/installation/test_settings_view.py`, `test_fixes_and_acks.py`; `frontend/tests/installation-page.test.tsx`; `frontend/e2e/lane-f/installation-page.spec.ts`

**Interfaces:**
- `DISPLAYABLE_SETTINGS: frozenset[str]` and `SECRET_SETTINGS: frozenset[str]` are **written out literally**.
- `def settings_in_force(settings: Settings, env: Mapping[str, str], dotenv_path: Path) -> list[SettingRow]` returns `SettingRow{name, value: str | None, is_set, source: "default"|"dotenv"|"environment", restart_needed}`. Secrets are compared only in memory, for presence.

- [ ] **Step 1: Write the failing tests:**
  - `test_every_setting_is_classified`: `set(Settings.model_fields) == DISPLAYABLE | SECRET`, and the two are disjoint;
  - `test_no_secret_like_setting_is_displayable`: every `repr=False` field, and every name containing `token`, `secret`, `key` or `password`, is in `SECRET`;
  - `test_new_field_must_be_classified`: a `Settings` subclass with an extra field makes the classifier raise;
  - `test_secret_shown_as_set_only` (the response and `caplog` contain no key value);
  - `test_source_and_restart_needed`;
  - `test_fix_preview_then_confirm_writes_audit`;
  - `test_fix_unknown_action_404`;
  - `test_fixes_503_without_key` (and the page message);
  - `test_ack_marks_acknowledged_with_evidence_and_audit`;
  - a removal probe for each guard.
  - Vitest: checks grouped by area with subjects; a `command` fix shows a copy button with the exact text; an `action` fix shows the preview dialog before confirming; an `info` fix shows no button; secrets show "set" or "not set".
  - e2e: the page at 390 px with no horizontal overflow.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement,** following CLAUDE.md UI conventions (`MODAL_SIZES`, cards) and using `useObservation`.
- [ ] **Step 4: Run** the backend tests, the Vitest file and the e2e spec → PASS. Check in a browser at desktop and 390 px, light and dark.
- [ ] **Step 5: Commit** `feat(installation): installation page, settings in force, fixes and acknowledgements (#978)`.

### Task 6 (IH-5a): Multi-user checks for users and Directors

**Depends on step 1 S1-d.**

**Files:** `checks/multi_user.py`; `backend/tests/installation/test_checks_multi_user.py`.

**Interfaces:**
- `users.first_admin` passes when exactly one non-removed `is_bootstrap` admin exists in `factory_users`.
- `users.every_team_has_director` fails with the subjects `preset:N` for presets with no `team_directors` rows, never people's names.
- Both use `ctx.session_factory`. A missing table means `unknown`.

- [ ] **Step 1:** `test_first_admin_present_passes`, `test_team_without_director_fails_with_preset_subjects`, `test_pre_step1_database_is_unknown`. **Step 2:** FAIL. **Step 3:** implement. **Step 4:** PASS.
- [ ] **Step 5: Commit** `feat(installation): multi-user checks for users and Directors (#978, #1961)`.

### Task 7 (IH-5b): Multi-user checks for sign-in

**Depends on step 2's flows-and-allowlist item** (the names of the OAuth settings and the allowlist source).

**Files:** `checks/multi_user.py`; `secrets_env.py` (add the OAuth secret to `SECRET_VALUE_SETTINGS` and its name to `KNOWN_SECRET_NAMES`); `settings_view.py` (classify the OAuth fields as secret); tests.

**Interfaces:**
- `signin.configured`: `pass` with the state "off" or "on". A partial configuration is a `fail` naming the missing part: "OAuth client ID", "OAuth secret" or "operator key".
- `signin.allowlist`: `fail` when sign-in is on and no login is allowed.
- `users.operator_key_present` becomes `required` when any OAuth setting is present.

- [ ] **Step 1:** `test_signin_off_by_default_passes`, `test_partial_oauth_config_fails_naming_missing_part`, `test_signin_on_empty_allowlist_fails`, `test_oauth_secret_in_tmux_session_fails`, and `test_every_setting_is_classified` still passing. **Step 2:** FAIL. **Step 3:** implement. **Step 4:** PASS.
- [ ] **Step 5: Commit** `feat(installation): sign-in checks (#978, #1962)`.

## Release steps owned by the Supervisor

- Write `/etc/synth-city/layout.toml` for the live factory with its current names. Until it exists, `/health` ignores installation results.
- Run `synth-city doctor` before and after the upgrade.

## Acceptance (campaign release)

1. After the release upgrade, with the live layout file in place, `scripts/synth-city doctor` exits `0`, or every non-pass result has a fix and a known finding.
2. On the isolated instance, a **throwaway** operator key exported into one tmux session makes `secrets.env_credentials` fail, naming that session and the variable only; removing it passes after a refresh.
3. For every scope, the doctor's readiness section equals `would_block` and `warnings` from `activation-readiness`.
