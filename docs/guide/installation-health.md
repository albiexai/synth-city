# Installation health

Albiex Synth City inspects its own installation on the host where it runs. The same check engine and check catalogue back three places:

- the `synth-city doctor` command (runs checks directly, without starting the controller);
- the **Installation** page in the web UI (including **Settings in force**);
- `/health`, `/api/v1/health`, `/api/v1/health/findings`, and activation readiness advisories.

Every check follows two core rules:

1. **Unknown is never pass.** An unreadable file, missing command, timeout (30 seconds per check), unhandled exception, stale cache, or missing database never reports `pass`. When a check cannot run because a layout field it depends on has an error, it reports `unknown` with summary `Layout information is unavailable`. When a check times out or raises an exception, it reports `unknown` with summary `Check could not complete` and only the exception class name (`error: <ExceptionClassName>`), never the exception message.
2. **No secret value appears in output.** Evidence, layout errors, settings reports, logs, and fixes report variable names, presence, owner, and file mode only.

For an installation or readiness API refusal, see the [v4.5 refusal reference](/reference/v4.5-refusals#installation-and-readiness).

## Installation layout and modes

Checks run against an `InstallationLayout` in one of two modes: `quick_start` (single OS user) or `dedicated` (separate controller and agent OS users sharing a group). Checks scoped to the other mode are skipped.

Synth City locates the layout file in this order:

1. The path set in `INSTALLATION_LAYOUT_PATH` (`installation_layout_path` in `backend/.env` or the process environment).
2. `/etc/synth-city/layout.toml` (the Dedicated mode default).
3. `~/.config/albiex-synth-city/layout.toml` (the Quick start default).
4. If none of those paths exists, a **derived** Quick start layout using the current OS user for both `controller_user` and `agent_user`, no shared group, the repository root as `install_root`, `<install_root>/backend` as `state_dir`, `~/work` as `work_root`, no systemd units, `tmux_command = ["tmux"]`, `backup_max_age_hours = 24`, and `disk_warn_gb = 20`.

If a higher-priority default path exists on disk but cannot be inspected (`stat` returns an OS error other than not found), Synth City stops there and reports `layout: unreadable` rather than falling back silently to a lower-priority file.

### Layout file fields

`layout.toml` is a regular TOML file (no FIFOs or directories; unknown fields are rejected):

| Field | Required in file | Default / notes |
| --- | --- | --- |
| `mode` | Yes | `"quick_start"` or `"dedicated"`. |
| `controller_user` | Yes | OS account running the Synth City controller. |
| `agent_user` | Yes | OS account running the coding-agent harnesses. |
| `install_root` | Yes | Installation root path. |
| `state_dir` | Yes | Directory checked for free disk space (`resources.disk`). In Quick start mode it also holds the Supervisor stream folder. |
| `work_root` | Yes | Root workspace directory checked by `layout.work_root`. |
| `shared_group` | Optional (omit to leave unset) | Required by `layout.users` and `layout.work_root` in `dedicated` mode. |
| `controller_unit` | Optional (omit to leave unset) | Controller systemd unit name (used in `dedicated` mode). |
| `tmux_unit` | Optional (omit to leave unset) | Agent tmux systemd unit name (used in `dedicated` mode). |
| `tmux_command` | Optional | Non-empty string list, default `["tmux"]` (supports optional `-S <socket-path>` or `-L <socket-name>`). |
| `backup_max_age_hours` | Optional | Positive integer, default `24`. |
| `disk_warn_gb` | Optional | Non-negative integer, default `20`. |

`wsl` is **detected only** (from `/proc/sys/kernel/osrelease` containing `microsoft`, case-insensitive). Setting `wsl` in `layout.toml` records the error `wsl: detected_only` and keeps the detected value.

Invalid or unreadable files never echo invalid values. Reported layout errors use one of these forms:

- `layout: unreadable` — file missing (when explicitly configured), not a regular file, or unreadable.
- `layout: invalid_toml` — TOML syntax or UTF-8 decode error.
- `<field>: missing` — a required non-nullable field is absent.
- `wsl: detected_only` — `wsl` was set in the file.
- `<field>: <validation_error_type>` — invalid type or constraint on a known field.
- `extra_field: extra_forbidden` — an unrecognized key was present.

Field-specific layout errors mark checks declaring those fields in `depends_on_fields` as `unknown` (`Layout information is unavailable`, evidence `layout`). A file-level `layout:` error (`layout: unreadable` or `layout: invalid_toml`) marks **all** checks with a non-empty `depends_on_fields` as `unknown` (and `secrets.env_credentials` and enabled `permissions.agent_config_helper` inspect `layout:` errors internally). Checks that do not depend on the broken fields still run.

## `synth-city doctor`

Run the installation checks from the command line without starting the controller:

```bash
bash scripts/synth-city doctor
bash scripts/synth-city doctor --json
bash scripts/synth-city doctor --scope N
```

### What it runs

- `scripts/synth-city doctor` switches into `<install_root>/backend` and runs `backend/venv/bin/python -m app.cli.doctor`, so `backend/.env` is loaded even when you invoke the script from another working directory.
- It opens its own **read-only** database connection from `database_url` (SQLite URI `mode=ro` plus `PRAGMA query_only = ON`, or `SET TRANSACTION READ ONLY` on non-SQLite databases). It never creates or modifies the database file.
- It checks that every expected check ID in `EXPECTED_CHECK_IDS` (46 checks) is registered, runs all checks applicable to the active layout mode concurrently, and prints every result.
- `--scope N` (integer `>= 1`) keeps all shared/unscoped checks and filters scope-bound checks (`subject` starting with `scope:`) to `scope:N`. It also appends an `Activation readiness (display only)` section listing `Would block` and `Warnings`, and loads that scope's saved warning acknowledgements from the same read-only connection (if they cannot be read, warnings show as not acknowledged), so `readiness.warnings[]` agrees with `activation-readiness`.

### Output format

Text output starts with the layout summary line (`<mode> layout: <source>` and optional `(<path>)`), followed by any `UNKNOWN` lines for layout errors or missing expected check IDs (`<check_id>: expected check is unavailable`), then each check result:

```text
<STATE>  <id> [<subject>]: <summary>
         <evidence_key>: <evidence_value>
<fix text, if present>
```

If an unhandled error prevents running the checks, text output prints `UNKNOWN  Installation checks unavailable (<ExceptionClassName>)`.

With `--json`, output is a single JSON object containing:

- `mode` (`"quick_start"` or `"dedicated"`);
- `layout` (`source`, `path`, `errors`);
- `results` (array of `{id, subject, area, severity, state, summary, evidence, fix, checked_at}`);
- `missing_check_ids` (sorted list of any unregistered expected check IDs);
- `readiness` (included only with `--scope N`: `{would_block, warnings, cache_state}`; each `warnings[]` entry has `code`, `state`, `summary`, `checked_at`, `acknowledged`, `acknowledged_by`, `acknowledged_at`, and `reason`, as in `activation-readiness`).

On an unhandled top-level error, `--json` prints `{"error": "<ExceptionClassName>", "results": []}`.

### Exit codes

| Exit code | Meaning |
| --- | --- |
| `0` | No required check failed and no required observation failed. The layout is usable and all expected check IDs are present. Recommended findings and results marked `not_measurable` still allow exit `0`. |
| `1` | At least one `required` check has state `fail` (and no condition for exit `2` applies). |
| `2` | A required observation failed, a `layout:` or `mode:` layout error occurred, an expected check ID is missing from the registry, or an unhandled error occurred. Exit `2` takes precedence over `1`. |
| `3` | Invalid CLI arguments (for example `--scope 0`, a non-integer `--scope`, or an unknown `scripts/synth-city` subcommand). Invalid argument values are never echoed (`argparse` errors print `synth-city doctor: invalid arguments`; `--scope < 1` and unknown wrapper subcommands print usage only). |

### Repairing Agent Mail as the agent user (`synth-city agent-mail apply`)

In Dedicated mode, the controller does not write into the agent user's home directory. When `harness.agent_mail` fails (or needs repair for a harness whose readiness cannot run as the controller), the printed fix uses the companion subcommand:

```bash
sudo -u <agent-user> -H <install-root>/scripts/synth-city agent-mail apply <harness> --url <controller-url>
```

Supported `<harness>` values: `antigravity-cli`, `claude-code`, `codex-cli`, `copilot-cli`, `muse-cli`, `opencode-cli`. The command runs from `/`, never reads `backend/.env` or touches the database, writes only to the calling user's home directory (taking a local zip backup first), prints the modified paths, and exits `0` on success, `1` on failure, or `3` on invalid arguments.

## The Installation page and Settings in force

Open **Installation** (`/installation`) in the web UI to view cached check results and the controller's live settings.

### Access and credentials

- `GET /api/v1/installation/checks` and `GET /api/v1/installation/settings`:
  - when `operator_token` is unset, both routes are open;
  - when sign-in is off and `operator_token` is configured, both require `X-Synth-City-Operator-Token` (`401 operator_token_required` if missing/empty, `401 operator_token_invalid` if wrong);
  - when human sign-in is on, both enforce `admin` read authority, accepting either a signed-in `admin` session (no operator key header needed) or the emergency operator key (`401 signin_required` if unauthenticated, `403 admin_required` for non-admins).
- `POST /api/v1/installation/checks/refresh` uses the `settings` write authority: open when `operator_token` is unset, and admin-only (signed-in `admin` or the operator key; `403 admin_required` for non-admins) when `operator_token` is configured. If the refresh cannot complete, it returns `503 installation_checks_unknown`.
- `GET /api/v1/installation/checks` adds the boolean `operator_key_configured` (never the key itself) only on an authenticated `admin` session or a read with a valid operator key. Anonymous reads omit it.
- With sign-in on, the sidebar and Quick Switcher hide **Installation** from signed-in `member` users. With sign-in off, or while the role is unknown, it appears like other pages. A signed-in `member` who opens `/installation` directly sees `Only admins can view the installation.`, no tabs, and the page makes no `/installation/*` requests. While a stored session's identity is still loading, the page waits before it reads anything.
- Guarded fixes use two more routes (see [Guarded one-click fixes](#guarded-one-click-fixes)):
  - `GET /api/v1/installation/fixes/{action_id}?preview=1` requires the operator key with sign-in off (`503 operator_token_unconfigured` if none is configured, `401 operator_token_required` if the key is missing or empty, `401 operator_token_invalid` if it is wrong). With sign-in on it accepts a signed-in `admin` session or a valid emergency operator key (`401 signin_required` if unauthenticated, `403 admin_required` for a signed-in non-admin).
  - `POST /api/v1/installation/fixes/{action_id}` requires `admin` (or the operator key) and the body `{"confirm": "FIX"}` (`400 director_confirmation_required` if missing, `403 admin_required` for non-admins, `503 operator_token_unconfigured` with sign-in off and no key).
- If a background reread is refused (`401` or `403`), the page immediately clears the previously shown checks, layout header, and settings instead of leaving guarded data on screen.

### Checks tab

The **Checks** tab (default) shows:

- **Header line:** mode (`Quick start mode` or `Dedicated mode`), layout source (`layout file <path>` or `derived layout`), and age since the latest `checked_at`.
- **Actions:** **Copy doctor command** (copies `bash scripts/synth-city doctor`) and **Check now** (triggers `POST /api/v1/installation/checks/refresh`, then rereads checks). On narrow screens, **Check now** moves beneath the first two count tiles while counts are shown.
- **Four count tiles:**
  - **Required failing** — `state == "fail"` and `severity == "required"`.
  - **Unknown** — `state == "unknown"`.
  - **Warnings** — `state == "warn"`, plus any `state == "fail"` whose severity is `recommended`.
  - **Passing** — `state == "pass"`.
- **Area cards:** checks are grouped into cards (**Repositories and GitHub**, **Harnesses**, **Layout**, **Permissions**, **Services**, **Secrets**, **Resources**, **Network**, **Platform**, **Teams**, **Users and sign-in**, **Channels**), sorted worst-state first (`fail`, `unknown`, `warn`, `pass`). Areas where every check passes stay folded at the bottom (`<N> more area(s) pass: ...`) until you click **Show all**.
- **Row details:** state badge (`Fail · required`, `Fail · recommended`, `Warn`, `Unknown`, `Pass`), summary, check ID and subject (`<id> · <subject>`), evidence key/value pairs, and any fix (`command` fixes render in a monospace block with a **Copy** button; `info` fixes render as text; `action` fixes with an `action_id` render their text plus a **Preview fix** button, and render as plain text without one). Every `Unknown` row also includes a **Check again** button.

#### Cache, freshness, and layout banners

The controller's background runner refreshes checks every `installation_check_interval_seconds` (default `600` seconds / 10 minutes; not started when `test_instance` is `true`). Results remain `fresh` for `2 × installation_check_interval_seconds` (default 20 minutes).

| State | Banner shown on the Installation page |
| --- | --- |
| `warming_up` (within `2 × interval` of startup, nothing stored yet) | `Checking the installation… First results in about a minute. Nothing is shown as passing until then.` |
| `stale` (older than `2 × interval`, or layout changed before a failed refresh) | `Results are <N> minutes old, so every check counts as unknown. The last run failed to finish.` (with **Check now**) |
| `never_stored` (past `2 × interval` since startup with no completed run) | `The checks have not run since the controller started.` (adds `/health reports installation_checks_unknown.` when `layout.source == "file"`) (with **Check now**) |
| Derived layout (`layout.source == "derived"`) | `Using a derived layout. Checks run and show here, but they do not affect /health. Add a layout file to make them count.` |
| Layout file has errors | `<path> has <N> error(s)` listing each error and `<M> check(s) is/are unknown because of this. The other <K> ran.` |

When the backend cache expires past `2 × interval_seconds`, `CheckCache` rewrites every stored result to `state: "unknown"`, `summary: "stale"`, and `fix: null` (retaining `evidence` and `checked_at`). When the layout changes on disk, while a refresh is in flight or after a refresh fails, the backend marks cached results `stale` with `state: "unknown"`, `summary: "Layout changed since checks completed"`, empty `evidence`, and `fix: null` (retaining `checked_at`).

If a reread fails in the browser, or the browser clock observes `checked_at` older than `2 × interval_seconds`, the page displays an alert (`Results shown may be out of date, so none of them counts as passing.` or `These results are older than two check intervals, so none of them counts as passing.`), rewrites every displayed `pass` check to `unknown` with `(last result out of date)` appended to its summary, and sets **Passing** to `0`.

#### Guarded one-click fixes

With sign-in off and no operator key stored in the browser (after a successful checks read), the **Checks** tab shows the note `Keyless Quick start: fixes need a key` with `Set an operator key in backend/.env to enable one-click fixes. Printed commands still work.` and disables **Preview fix** with that same message. A signed-in `admin` needs no operator key.

1. Click **Preview fix**. The **Preview fix** dialog calls `GET /api/v1/installation/fixes/{action_id}?preview=1` and shows the description under **What will happen**.
2. **Run fix** is enabled only once the preview succeeds. It sends `POST /api/v1/installation/fixes/{action_id}` with `{"confirm": "FIX"}`, shows `The fix ran.`, closes the dialog, and rereads the checks.
3. A refused preview or a failed run shows an alert in the dialog, which stays open.

The controller owns two actions:

| `action_id` | Description shown in the preview | What it does |
| --- | --- | --- |
| `refresh_checks` | `Refresh the installation checks and update their cached results.` | Refreshes the checks (`503 installation_checks_unknown` if the refresh cannot complete). |
| `rerun_activation_readiness:<scope_id>` | `Re-evaluate activation readiness for the selected repository scope.` | Re-evaluates activation readiness for an existing GitHub scope (`<scope_id>` is a positive integer). |

An unknown or malformed `action_id` returns `404 installation_fix_not_found`; a missing scope returns `404 GitHub scope not found`. Before it runs an action, the controller records an `installation_fix` audit event (`source` `installation.<action_name>`, `action_outcome` `accepted`), so the attribution exists even if the action then returns `503`. Anything that writes into the agent user's files or changes the host security boundary stays a printed command.

### Settings in force tab

Open **Settings in force** (`/installation?tab=settings`) to inspect what the running controller loaded and what would change on restart. It is strictly read-only: edit `backend/.env` and restart the controller to apply changes.

- **Fail-closed secret classification:** every field on `Settings` must be listed in either `SECRET_SETTINGS` or `DISPLAYABLE_SETTINGS` (`classify()` fails closed if any field is missing or in both). Secrets are listed first and show only **Set** or **Not set** with note `Secret: only whether it is set`. Secret values never leave the backend.
- **Columns:** **Setting**, **Value**, **Source** (`default`, `backend/.env`, `environment`, or `unknown`), and **Note**, with a case-insensitive **Filter** input by setting name.
- **Restart detection:** the backend reads `backend/.env` once and evaluates the next-start settings using the same environment-over-`.env` precedence as startup. Settings controlled by a process environment variable are never flagged as needing a restart from `.env` edits (the environment wins). Otherwise, a pending change shows `<N> change(s) need a restart` and a row badge:
  - Non-secret: `Restart needed: backend/.env now says <pending_value>` (or `(none)` if cleared).
  - Secret: `Restart needed: backend/.env changed (value not shown)`.
- **Unusable `backend/.env` states:**
  - `unreadable` — shows `backend/.env could not be read, so the source of each value and the changes waiting for a restart are not shown.`; non-environment rows report source `unknown` and no restart changes are claimed.
  - `invalid` — shows `backend/.env has values the controller would refuse: <field names>. A restart would fail until they are fixed, so no restart changes are shown. The values are not shown here.` Invalid values are never displayed.

## `/health`, findings, and activation readiness

### When installation checks affect `/health`

Installation checks contribute to health **only when both conditions hold**:

1. The layout comes from a **layout file** (`layout.source == "file"`, or a layout file was declared before the first refresh completed).
2. `test_instance` is `false`.

Installations using a **derived layout** (such as local development or Quick start without a `layout.toml`) and test instances never degrade `/health` or open installation findings.

When file-backed installation checks are active:

- Any `required` check with state `fail` adds reason `installation_check_failed` and opens an unscoped `#941` `OperationsFinding` (`kind = "installation_check_failed"`, `subject = "<id>"` or `"<id>@<subject>"`, `scope_id = None`, detail `Required installation check <id> failed.`). Installation findings send **no Agent Mail notice**.
- A finding resolves when the observed subject is no longer a required failure, or when the subject disappears from a complete observation. A failed observation of a required subject keeps its last confirmed finding open.
- A failed required observation or a `stale` or `never_stored` cache adds `installation_checks_unknown` without opening a finding. When the controller cannot meaningfully measure a harness check, the result stays `unknown` and carries `evidence.observation: not_measurable`. That fresh result alone leaves health and the doctor exit code clear.
- Any reason sets `health: "degraded"` while keeping `status` unchanged (`"running"` on `/health`, `"ok"` on `/api/v1/health`).

### Sign-in off vs. sign-in on

| Endpoint | Sign-in off | Sign-in on |
| --- | --- | --- |
| `GET /health` | Public. Returns `name`, `version`, `status: "running"`, `read_admission`, and (when degraded) `health`, `reasons`, `open_findings`. | Public. Returns `{"status": "running"}` only (reasons and findings are stripped). |
| `GET /api/v1/health` | Accessible without sign-in. Returns `status: "ok"`, `health`, `reasons`, `open_findings`. | Requires a signed-in user (`user` read authority). Also includes `name`, `version`, `read_admission`. |
| `GET /api/v1/health/findings` | Accessible without sign-in. Lists open findings first, then recently resolved. | Requires a signed-in user (`user` read authority). |

### Activation readiness: `would_block` and `warnings`

`GET /api/v1/agent-teams/github-scopes/{scope_id}/activation-readiness` (guarded by the operator key — `503 operator_token_unconfigured` if unset, `401` if missing or invalid — or by a signed-in `admin` session or emergency operator key when sign-in is on) and `synth-city doctor --scope N` share the same readiness classifier (`backend/app/services/installation/readiness.py`). Both read from the check results (the API route reads the cache only, never running probes inline) and return:

- `would_block` — entries from the 7 mapped checks below whose state is `fail` or `unknown`;
- `warnings` — entries from the 6 mapped checks below whose state is `warn`, `fail`, or `unknown` (each with `code`, `state`, `summary`, `checked_at`, `acknowledged`, `acknowledged_by`, `acknowledged_at`, and `reason`);
- `cache_state` — `"fresh"`, `"stale"`, `"warming_up"`, or `"never_stored"`.

Missing vs. stale results behave differently:

- If a mapped check has no stored result for `scope:N` (for example during `warming_up`, `never_stored`, or when a check has not run for that scope), readiness includes an `unknown` entry with summary `No check result is available` and `checked_at: null`. Scoped checks never borrow another scope's result (only an unscoped `unknown` fallback for that check applies).
- If the cache is `stale` with previously stored rows, those rows are returned as `state: "unknown"` with summary `stale` (or `Layout changed since checks completed`) and their prior ISO `checked_at`.

**What "would block" means in v4.5:** `would_block` is **display-only** in v4.5. It is returned alongside `status` and `blockers` on every return path of `activation-readiness` (including early returns), and it does **not** change `status` or prevent turning autonomy on. Existing controller blockers remain the only enforced activation gates.

#### Mapped `would_block` checks (7)

| Check ID | Scope | Included states |
| --- | --- | --- |
| `github.ci_on_base` | `scope:N` | `fail`, `unknown` |
| `scope.ready_label` | `scope:N` | `fail`, `unknown` |
| `scope.lane_labels` | `scope:N` | `fail`, `unknown` |
| `scope.usable_workspace` | `scope:N` | `fail`, `unknown` |
| `github.repo_fetchable` | `scope:N` | `fail`, `unknown` |
| `users.operator_key_present` | Global | `fail`, `unknown` |
| `scope.auto_merge_requirements` | `scope:N` | `fail`, `unknown` |

#### Mapped `warnings` checks (6)

| Check ID | Scope | Included states |
| --- | --- | --- |
| `scope.supervisor_bound` | `scope:N` | `warn`, `fail`, `unknown` |
| `services.backup_age` | Global | `warn`, `fail`, `unknown` |
| `scope.first_campaign_caution` | `scope:N` | `warn`, `fail`, `unknown` |
| `github.agent_token_rights` | `scope:N` | `warn`, `fail`, `unknown` |
| `resources.memory` | Global | `warn`, `fail`, `unknown` |
| `resources.disk` | Global | `warn`, `fail`, `unknown` |

### Readiness panel and acknowledging a warning

**Separate activation** on the repository setup page (`/repositories/new`) shows the installation readiness panel after **Review current activation and overlap**. It appears after a successful authenticated read of activation readiness: with sign-in off that read needs the operator key, and with sign-in on it needs a signed-in `admin` session or the emergency operator key (see the endpoint rules above). It is advisory only.

When `cache_state` is not `fresh`, a status line appears: `Installation check results are stale.`, `Installation checks are warming up.`, or `Installation checks have no saved results yet.` The panel then shows up to three sections, in this order, and omits empty ones:

1. **Installation checks that would block** (`Shown only. These checks are advisory in 4.5.`): `would_block` entries with state `fail`, badge `Would block`, and an **Open fix on Installation** link (`/installation`).
2. **Unknown checks**: `unknown` entries from `would_block` and `warnings`, badge `Unknown`. They cannot be acknowledged.
3. **Warnings**: entries with a state other than `unknown`, badge `Warning`, each with an **Acknowledge…** button.

**Who can acknowledge.** `POST /api/v1/agent-teams/github-scopes/{scope_id}/readiness-warnings/{code}/acknowledge` with `{"reason": "..."}` requires a Director of that scope's team, or the emergency operator key. Any other user, including an admin who is not a Director of that team, gets `403 not_team_director`. With sign-in off and no operator key, it returns `503 operator_token_unconfigured`. When the viewer cannot acknowledge, the panel shows `Only a Director of this team can acknowledge warnings.` and disables **Acknowledge…**.

**Reason.** The form asks `Why is this acceptable? The reason is kept in the audit log.` with the hint `Enter 1 to 500 characters.` and the buttons **Cancel** and **Acknowledge**.
- The trimmed reason must be 1 to 500 characters, otherwise `422 acknowledgement_reason_invalid` (`Give a reason of 1 to 500 characters.`).
- `code` must be one of `scope.supervisor_bound`, `services.backup_age`, `scope.first_campaign_caution`, `github.agent_token_rights`, `resources.memory`, `resources.disk`, otherwise `422 readiness_warning_unknown` (`This is not a readiness warning that can be acknowledged.`). A missing scope returns `404 GitHub scope not found`.
- Credential-shaped text in the reason is replaced with `[redacted]` before it is stored, returned, or audited. The panel shows the reason as plain text.

**What is recorded.** The controller stores a row in `installation_acknowledgements` for the scope: `code`, `fingerprint`, `reason`, `evidence`, who acknowledged, and `acknowledged_at`. Acknowledgements are per scope, even for global checks, and the latest one wins. Deleting the scope deletes its acknowledgements. It also writes an `installation.warning_acknowledged` audit event with the reason. The response is `{code, acknowledged: true, acknowledged_by, acknowledged_at, reason}`.

`acknowledged_by` is `the emergency key` when the operator key was used, otherwise the user's GitHub login or display name, falling back to the stored label if the user was later deleted (`a user who has since left` if no user row existed when it was written). The panel shows `Acknowledged by <acknowledged_by> · <HH:MM> UTC` and the reason.

**Lapsing.** Acknowledging never changes a warning's `state` or `summary`. Each acknowledgement is tied to a fingerprint, and once the fingerprint differs, `warnings[]` reports `acknowledged: false` with `null` for `acknowledged_by`, `acknowledged_at`, and `reason`.
- Default: the state plus a hash of the evidence.
- `services.backup_age` (any state except `unknown`): the latest backup ID, so it lapses when a new backup is taken. The panel notes `Lapses when a new backup is taken.` Other warnings note `Lapses when the check changes.`
- For `resources.memory` and `resources.disk`, the fingerprint uses the state and the configured threshold. It holds as the available amount changes within the same state and threshold. Existing resource acknowledgements follow the same rule when the saved evidence contains the threshold.
- No stored result: `absent`, which lapses when any result arrives.
- `unknown` always uses the default fingerprint, so an acknowledged `unknown` warning lapses once a known state arrives.

## Check catalogue

All 46 checks registered in `EXPECTED_CHECK_IDS` are listed below with their exact IDs, modes, severities, subjects, emitted messages, evidence keys, and fixes.

### Machine checks

#### Layout (card: **Layout**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `layout.mode` | Both · `required` | Confirms the installation mode (`quick_start` or `dedicated`) from the layout. Depends on `mode`. | `pass`: `Installation mode is known` (`mode`) | Fix `mode` in `layout.toml` if `unknown` (`Layout information is unavailable`). |
| `layout.users` | Both · `required` | Checks that `controller_user` and the effective agent user (`harness_agent_user` or `layout.agent_user`) exist in the OS user database. In Dedicated mode, also requires distinct non-root UIDs and an existing `shared_group`. Depends on `mode`, `agent_user`, `controller_user`, `shared_group`. | `pass`: `Installation accounts exist`<br>`fail`: `Dedicated mode needs distinct non-root controller and agent accounts`<br>`fail`: `The Dedicated layout needs a shared group`<br>`fail`: `An installation account or shared group does not exist`<br>`unknown`: `Installation accounts could not be read` | Create the missing OS user/group or correct `controller_user`, `agent_user`, and `shared_group` in `layout.toml`. |
| `layout.work_root` | Both · `required` | Verifies `work_root` exists, is a directory owned by `controller_user`, and is readable, writable, and searchable (`R/W/X`). In Dedicated mode, also requires group ownership matching `shared_group` and the `setgid` bit, and checks the Supervisor stream folder `work_root/.supervisor-streams`, which carries the live output of the Supervisor terminal. The folder must be owned by `controller_user` and `shared_group` with mode `2750`, and `agent_user` must be able to traverse every folder on its path through its owner, group or other permission. The controller creates the folder at startup. Depends on `mode`, `controller_user`, `agent_user`, `shared_group`, `work_root`, `state_dir`. | `pass`: `Workspace root is usable` (`owner_uid`, `group_gid`, `mode`)<br>`fail`: `The workspace root does not exist`<br>`fail`: `Workspace root permissions do not match the layout` (`owner_uid`, `group_gid`, `mode`)<br>`fail`: `The Supervisor stream directory does not exist`<br>`fail`: `Supervisor stream directory permissions do not match the layout`<br>`fail`: `The agent user cannot reach the Supervisor stream directory` (`blocked_folder`, `owner_uid`, `group_gid`, `mode`)<br>`unknown`: `Workspace ownership could not be read`<br>`unknown`: `Supervisor stream directory permissions could not be read`<br>`unknown`: `Agent access to the Supervisor stream directory could not be read` | Create `work_root` and set its owner, group, mode, and (in Dedicated mode) `setgid` bit (`chmod g+s`) to match the layout. In Dedicated mode, restart the controller to create a missing stream folder, and give `shared_group` traverse permission (`chmod g+x`) on the folder that `blocked_folder` names. |
| `layout.tool_versions` | Both · `required` | Checks runtime tool versions: Python `>= 3.11`, Node.js `>= 22.12`, `git --version`, and `tmux -V` (via the configured tmux command). Depends on `mode`, `install_root`. | `pass`: `Tool versions meet the documented requirements` (`Python`, `Node.js`, `Git`, `tmux`)<br>`fail`: `A tool is below the supported version` (tool versions read)<br>`unknown`: `A tool version could not be read` (tool versions read) | Upgrade Python (`>= 3.11`) or Node.js (`>= 22.12`), or make `node`, `git`, and the configured `tmux` binary available on `PATH`. |
| `layout.agent_user_consistent` | Both · `recommended` | Compares `harness_agent_user` (if set) against `layout.agent_user` so harness reads and layout checks agree on the same agent user. Depends on `agent_user`. | `pass`: `The harness user matches the layout`<br>`warn`: `Configured harness user differs from the layout` (`effective_agent_user`) | `info`: `Reconcile the harness agent user setting with the installation layout.` |

#### Permissions (card: **Permissions**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `permissions.agent_tmux_sudoers` | `dedicated` · `required` | Runs `sudo -n -l` as the controller and verifies the controller has only the command-scoped `NOPASSWD` grant as the non-root effective agent user for `<install_root>/libexec/agent-tmux` (plus the `agent-config` helper rule if enabled) and no unexpected sudo grants. Classic sudo must list `Defaults!<wrapper> !use_pty`. sudo-rs accepts the rule but omits it from the listing, so a read-only probe checks whether the wrapper receives the controller's terminal through the grant. Depends on `agent_user`, `install_root`. | `pass`: `The command-scoped sudo grant is present`<br>`pass`: `sudo-rs does not insert a terminal`<br>`fail`: `The agent account must not be root`<br>`fail`: `The controller has an unexpected sudo grant`<br>`fail`: `The installation's command-scoped sudo grant is missing`<br>`unknown`: `Sudo permissions could not be listed`<br>`unknown`: `No command grants could be read from the sudo listing`<br>`unknown`: `The command-scoped sudo terminal setting could not be verified`<br>`unknown`: `The sudo-rs terminal behavior could not be verified` | Configure a command-scoped `sudoers` rule for `<install_root>/libexec/agent-tmux` with `NOPASSWD:` as the non-root agent user and `Defaults!<wrapper> !use_pty`, and remove unrelated sudo grants from the controller user. If the sudo-rs probe is inconclusive, follow the attach-and-resize steps in [Checking a setup](../features/agent-bridge.md#checking-a-setup). |
| `permissions.agent_config_helper` | `dedicated` · `required` | When `team_workspace_trust_helper_enabled` is `false`, passes with an informational note without running `sudo`. When `true`, verifies via `sudo -n -l` that the controller holds the scoped `NOPASSWD` grant for `<agent_config_helper_path> ""` as the non-root agent user with no unexpected grants. | `pass`: `The agent-config helper is disabled`<br>`pass`: `The command-scoped sudo grant is present`<br>`fail`: `The agent account must not be root`<br>`fail`: `The controller has an unexpected sudo grant`<br>`fail`: `The installation's command-scoped sudo grant is missing`<br>`unknown`: `The agent account could not be determined`<br>`unknown`: `Sudo permissions could not be listed`<br>`unknown`: `No command grants could be read from the sudo listing` | When disabled, `info`: `agent-config helper not enabled; extending it arrives with 5.0`. When enabled and failing, add the scoped `NOPASSWD` sudoers rule for the configured helper path or disable `team_workspace_trust_helper_enabled`. |
| `permissions.tmux_socket_reachable` | Both · `required` | Runs `list-sessions -F #{session_id}` against the configured tmux server. With sign-in configured, or with `SIGNIN_REQUIRED` on, it also verifies the wrapper can select the Supervisor socket. In Dedicated mode, a conclusively absent Supervisor server fails the check; unreadable evidence remains unknown. Quick start retains the existing first-launch behavior. The plain `tmux` program cannot select the Supervisor socket. With `SIGNIN_REQUIRED` on, a Quick start with a reachable plain `tmux` server passes, and the summary says that it cannot run managed Supervisors. The check recognizes plain `tmux` only by the usage text that it prints for the Supervisor option; any other failure remains unknown. With `SIGNIN_REQUIRED` off and GitHub sign-in configured, such a Quick start still reports unknown. In Dedicated mode, requires `tmux` on `PATH` to resolve to `<install_root>/bin/tmux`. Depends on `mode`, `install_root`. | `pass`: `The existing tmux server is reachable`<br>`pass`: `The ordinary and Supervisor tmux servers are reachable`<br>`pass` (Quick start): `The Supervisor tmux server is configured to start on launch`<br>`pass` (Quick start): `The tmux server is reachable. Plain tmux cannot run managed Supervisors`<br>`fail` (Dedicated): `The dedicated Supervisor tmux server is not running`<br>`unknown`: `The tmux server could not be reached`<br>`unknown`: `The Supervisor tmux server could not be verified` | Start the ordinary tmux server (in Dedicated mode, start `tmux_unit` and ensure `<install_root>/bin/tmux` is first on `PATH`) and verify `tmux_command` in `layout.toml`. For a missing dedicated Supervisor server, [install and start its independent service](installation.md#keep-managed-supervisors-running-across-controller-restarts). A reachable socket does not prove service ownership. |
| `permissions.ptrace` | `dedicated` · `required` | Queries `systemctl show --property=MainPID -- <controller_unit>`, reads `CapEff` from `/proc/<pid>/status` and `/proc/sys/kernel/yama/ptrace_scope`, and verifies `ptrace_scope` is not `3` and the controller holds both `CAP_SYS_PTRACE` and `CAP_DAC_READ_SEARCH` (needed for cross-user pane binding). Depends on `controller_unit`. | `pass`: `Cross-user process tracing is available` (`ptrace_scope`)<br>`fail`: `The controller lacks cross-user process tracing permissions` (`ptrace_scope`)<br>`unknown`: `The controller service name is unavailable`<br>`unknown`: `The controller service process could not be identified`<br>`unknown`: `Process tracing permissions could not be read`<br>`unknown`: `Process tracing permissions could not be determined` | `info`: `Review the controller service capabilities and kernel ptrace policy.` |

#### Services (card: **Services**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `services.units_active` | `dedicated` · `required` | Runs `systemctl show --property=LoadState,ActiveState` for both `controller_unit` and `tmux_unit` and requires both to be `loaded` and `active`. Depends on `controller_unit`, `tmux_unit`. | `pass`: `The configured services are active` (`controller`, `tmux`)<br>`fail`: `A configured service is inactive or unavailable` (`controller`, `tmux`)<br>`unknown`: `A Dedicated service name is unavailable`<br>`unknown`: `A configured service state could not be confirmed` (`controller`, `tmux`) | Start or repair the inactive/unavailable systemd unit, or correct `controller_unit` / `tmux_unit` in `layout.toml`. |
| `services.database_writable` | Both · `required` | Opens the configured SQLite database file directly with `mode=rw` (refusing to create a missing file) and runs `BEGIN IMMEDIATE` followed by `ROLLBACK` within a 1-second timeout. Rejects `mode=ro` or `immutable` connections; reports `unknown` for non-SQLite, `:memory:`, `nolock`, custom `vfs`, or lock contention. | `pass`: `A write transaction began and rolled back on the configured database`<br>`fail`: `The configured SQLite database is read-only`<br>`fail`: `The configured database refused a write transaction`<br>`unknown`: `SQLite connection restrictions prevent a safe write-lock probe`<br>`unknown`: `The write-lock probe needs a configured SQLite file`<br>`unknown`: `The configured SQLite database is not a regular file`<br>`unknown`: `The configured database write lock could not be confirmed`<br>`unknown`: `The configured SQLite database could not be accessed` | Ensure the SQLite database file and its parent directory are writable by the controller user and remove read-only/immutable URI options from `DATABASE_URL`. |
| `services.backup_age` | Both · `recommended` | Queries the latest row in the `backups` table and checks that its `created_at` timestamp is not in the future and is within `layout.backup_max_age_hours` (default 24 hours). Mapped to readiness `warnings`; its acknowledgement lapses when a new backup is taken. Depends on `backup_max_age_hours`. | `pass`: `The latest backup is within the configured threshold` (`backup_id`, `created_at`)<br>`warn`: `No backup is recorded`<br>`warn`: `The latest backup is older than the configured threshold` (`backup_id`, `created_at`)<br>`unknown`: `Backup history could not be read`<br>`unknown`: `The latest backup timestamp is in the future` | `info` (none): `Create a backup from the operator interface.`<br>`info` (old): `Create a fresh backup from the operator interface.` |

#### Secrets (card: **Secrets**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `secrets.operator_key_file` | Both · `required` in `dedicated`, `recommended` in `quick_start` | Opens `backend/.env` without following symlinks (`O_NOFOLLOW`), verifies it is a regular parseable file containing a non-empty `OPERATOR_TOKEN`, owned by `controller_user`, with file mode `0600`. With `SIGNIN_REQUIRED` on, a missing file or key passes; a key in any `OPERATOR_TOKEN` line of a file with a wrong owner or mode still fails. Depends on `mode`, `controller_user`. | `pass`: `The operator key is stored in a controller-owned settings file` (`owner_uid`, `mode`, `key_present`)<br>`fail` (dedicated) / `warn` (quick start): `The backend settings file has no operator key` (`owner_uid`, `mode`, `key_present`)<br>`pass` (`SIGNIN_REQUIRED` on): `The backend settings file has no emergency key` (`owner_uid`, `mode`, `key_present`)<br>`pass` (`SIGNIN_REQUIRED` on): `There is no backend settings file, and so no emergency key in it`<br>`fail`: `Backend settings file ownership or mode is unsafe` (`owner_uid`, `mode`, `key_present`)<br>`unknown`: `The backend settings file could not be read`<br>`unknown`: `The backend settings file is not a regular file`<br>`unknown`: `The backend settings file could not be parsed`<br>`unknown`: `The backend settings file ownership or contents could not be read` | `info` (unsafe ownership/mode): `Set the backend settings file owner to the controller account and its mode to 0600.` When missing, set `OPERATOR_TOKEN` in `backend/.env`. |
| `secrets.env_credentials` | Both · `required` (skipped when `test_instance` is `true`) | Inspects the controller process environment, the tmux global environment (`show-environment -gs` and `-ghs`), and every tmux session's environment (`-s` and `-hs`, 20-second timeout). Flags any non-empty variable named `OPERATOR_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_OAUTH_CLIENT_SECRET`, `SLACK_APP_TOKEN`, or `SLACK_BOT_TOKEN`, **or** any variable under any name whose value equals a configured `operator_token`, `github_token`, `github_oauth_client_secret`, `slack_app_token`, or `slack_bot_token` of at least 16 characters (requires readable `.env`). A Slack token that was exported at the start is reported for the controller although the backend removed it from its environment. Emits one `fail` per exposed environment (`subject`: `controller`, `tmux:global`, or `tmux:<session>`). Secret values are never printed; unsafe names are reported as `withheld`. | `pass`: `No configured credentials were found in the controller or tmux environments`<br>`fail` (`subject: controller`): `Credential detected in the controller environment` (`variables`, optional `additional_variables`, `slack` = `off` for a Slack token)<br>`warn` (`subject: slack`): `Slack is off: only one of its two tokens is set` (`missing`)<br>`fail` (`subject: tmux:global` or `tmux:<session>`): `Credential detected in a tmux environment` (`variables`, optional `additional_variables`)<br>`unknown`: `Credential matching needs valid layout information`<br>`unknown`: `Credential matching did not cover every required source` | Controller (`info`): `Remove the listed variables from the controller environment, then rotate the affected credentials.` For a Slack token also: `Slack is off while one of its tokens is exported. Keep both tokens only in backend/.env, and restart the controller.`<br>One Slack token (`info`): set the missing one in `backend/.env`, or remove the other, then restart the controller.<br>tmux (`command`): printed `<tmux-command> -S <socket> set-environment -u (-g \| -t <session-id>) <VAR>` lines, an optional `Remove the additional variable names withheld from this report.` line when any variable name was withheld, and `Then rotate the affected credentials.` (falls back to `info`: `Unset the exposed tmux variables, then rotate the affected credentials.` if a command cannot be rendered safely). |

#### Resources (card: **Resources**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `resources.memory` | Both · `recommended` | Reads `MemAvailable` from `/proc/meminfo` (in MiB) and compares it to `github_min_available_memory_mb` (default `3000`). A shortfall is always `warn` (never `fail`), and is mapped to readiness `warnings`. | `pass`: `Available memory meets the dispatch threshold` (`available_MiB`, `threshold_MiB`)<br>`warn`: `Available memory is below the dispatch threshold` (`available_MiB`, `threshold_MiB`)<br>`unknown`: `Available memory could not be read` | Free memory on the host or size the machine for the team roster before enabling autonomy. |
| `resources.disk` | Both · `recommended` | Checks free disk space on `layout.state_dir` against `layout.disk_warn_gb` (default `20` GiB). A shortfall is always `warn` (never `fail`), and is mapped to readiness `warnings`. Depends on `state_dir`, `disk_warn_gb`. | `pass`: `Free disk space meets the configured threshold` (`available_GiB`, `threshold_GiB`)<br>`warn`: `Free disk space is below the configured threshold` (`available_GiB`, `threshold_GiB`)<br>`unknown`: `Free disk space could not be read` | Free disk space on the filesystem holding `state_dir` or adjust `disk_warn_gb` in `layout.toml`. |

#### Network and platform (cards: **Network**, **Platform**)

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `network.loopback_only` | Both · `recommended` | Checks whether `settings.host` is a loopback literal IP address or `localhost`, so the controller is not exposed directly on a network interface. | `pass`: `The configured listen address is loopback`<br>`warn`: `The configured listen address is not loopback`<br>`unknown`: `The configured host is not a loopback name or literal address` | `info`: `Bind the controller to a loopback address and use an SSH tunnel for remote access.` |
| `platform.wsl_systemd` | Both · `recommended` (omitted when `layout.wsl` is `false`) | On WSL distributions only, reads `[boot] systemd` from `/etc/wsl.conf`. Even when systemd is enabled, emits a reminder warning that shutting down WSL stops the factory. Depends on `wsl`. | `warn`: `Systemd is disabled in this WSL distribution`<br>`warn`: `Systemd is enabled, and a WSL shutdown stops the factory`<br>`unknown`: `WSL systemd configuration could not be read` | `info` (disabled): `Set systemd=true under [boot] in /etc/wsl.conf, then restart WSL.` |

---

### Repository, harness, and team checks

All database-backed checks in this section (`git.safe_directory`, `github.*`, `harness.*`, `scope.*`, and `teams.*`, as well as `signin.allowlist` below) emit a single `unknown` result with summary `The Synth City database is not available to this check` when no database session is available.

#### Git and GitHub (card: **Repositories and GitHub**)

Unless noted, per-scope checks run once per enabled `TeamGithubScope` (`subject`: `scope:<id>`). An isolated exception on one scope yields `unknown` (`This scope could not be checked`, `error: <ExceptionClassName>`) without hiding sibling scopes.

Checks in the same run share each scope's credential lookup, repository result, and paginated label result. Each new run reads them afresh.

Common GitHub read outcomes shared by `github.repo_fetchable`, `github.base_branch`, `github.ci_on_base` (when `base_ref` is `origin/HEAD`), `github.agent_token_rights`, `scope.ready_label`, and `scope.lane_labels`:

- Missing/unusable scope credential → `unknown`: `The scope's GitHub credential is not available` (`error`).
- HTTP `403` or `404` (not rate-limited) → `fail`: `GitHub refused the read for this repository` (`repository`, `status`), `info` fix: `Give the configured GitHub credential read access to <owner/repo>.`
- Any shared GitHub rate limit (primary limit, `429`, an active cooldown, or a secondary limit, including a `403` secondary-limit response without `Retry-After`) → `unknown`: `GitHub could not be read` (`reason: rate_limited`).
- Other HTTP error, or network/timeout error (10-second bound) → `unknown`: `GitHub could not be read` (`reason: http_<status>` or `error: <ExceptionClassName>`).

| Check ID | Modes / Severity / Subject | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `git.safe_directory` | Both · `required` · `<workspace-path>` | Inspects system, XDG, and `~/.gitconfig` `safe.directory` entries (following static `[include]` and respecting empty-value resets) for every enabled scope `repo_path` and enabled workspace path, for the controller user and (in Dedicated mode) the effective agent user. Conditional `includeIf` entries make a user's git config `unknown`. Depends on `agent_user`. | `pass`: `Git trusts this workspace for every user`<br>`fail`: `Git will refuse this workspace as dubious ownership`<br>`unknown`: `The agent user does not exist` (`agent_user`)<br>`unknown`: `The workspace could not be read`<br>`unknown`: `A user's git configuration could not be read` | `command`: exact `git config --global --add safe.directory <path>` command(s), prefixed with `sudo -u <agent-user> -H ` for the agent user in Dedicated mode. |
| `github.auth` | Both · `required` · unscoped | Verifies that every enabled scope has its required GitHub credentials configured (`GITHUB_TOKEN` for `ambient` mode; full GitHub App settings plus `github_app_installation_id` for `app` mode; or either complete configuration without partial App settings). | `pass`: `GitHub credentials are configured for every enabled scope` (`scopes`)<br>`fail`: `GitHub credentials are missing for a scope` (`scopes`) | `info`: `Set GITHUB_TOKEN, or complete the GitHub App settings, in backend/.env.` |
| `github.repo_fetchable` | Both · `required` · `scope:<id>` | Fetches repository metadata from GitHub for each enabled scope. Mapped to readiness `would_block`. | `pass`: `GitHub can read the repository` (`repository`)<br>Plus the shared GitHub read `fail`/`unknown` outcomes above. | Grant read access to the repository for the scope's GitHub token or GitHub App installation. |
| `github.base_branch` | Both · `required` · `scope:<id>` | Resolves the scope's `base_ref` (either `origin/<branch>` or `origin/HEAD` via GitHub's `default_branch`) and confirms the branch ref exists on GitHub. | `pass`: `The base branch exists` (`branch`)<br>`fail`: `The base branch is not an origin branch` (`base_ref`)<br>`fail`: `The base branch does not exist on GitHub` (`branch`)<br>`unknown`: `GitHub did not report a default branch`<br>Plus shared GitHub read outcomes. | `info` (missing on GitHub): `Create <branch> on GitHub, or change the scope's base branch.` |
| `github.ci_on_base` | Both · `recommended` · `scope:<id>` | Reads `.github/workflows/*.yml` and `*.yaml` at `refs/remotes/origin/<branch>` in the local checkout and checks whether at least one workflow triggers on `pull_request` or `pull_request_target` (default update activity types `opened`, `synchronize`, `reopened`) for that base branch. Workflows with `paths`/`paths-ignore`, malformed YAML, or undecidable filters are treated as undecided (never falsely passing). Mapped to readiness `would_block`. | `pass`: `A CI workflow runs on pull requests into the base branch` (`branch`, `workflows`)<br>`fail`: `No CI workflow runs on pull requests into the base branch` (`branch`, `workflows`)<br>`fail`: `The base branch is not an origin branch` (`base_ref`)<br>`unknown`: `GitHub did not report a default branch` (when `base_ref` is `origin/HEAD`)<br>`unknown`: `The base branch's workflows could not be read from the checkout` (`branch`)<br>`unknown`: `A workflow's pull request filter could not be evaluated` (`branch`, `workflows`)<br>Plus shared GitHub read outcomes when `base_ref` is `origin/HEAD`. | `command`: a copyable snippet `on:` / `  pull_request:` / `    branches:` / `      - "<branch>"` (special characters in the branch name are escaped and the value is JSON-quoted). If workflows could not be read, fetch the remote base branch in the checkout. |
| `github.agent_token_rights` | Both · `recommended` · `scope:<id>` | In Quick start with token auth, checks whether GitHub reports `permissions.admin: true` on the repository so agents are not given unnecessary admin rights. In Dedicated mode or `app` auth mode, the controller does not hold the agents' credential and reports `unknown`. Mapped to readiness `warnings`. | `pass`: `The agents' GitHub credential has no admin rights`<br>`warn`: `The agents' GitHub credential has admin rights on the repository` (`repository`)<br>`unknown`: `The agents' GitHub credential cannot be measured from the controller` (`mode`, `auth`)<br>`unknown`: `GitHub did not report the credential's admin right` | `info`: `Use a credential limited to write access for the agents.`<br>`action` (`refresh_checks`) when GitHub could not be read for a transient reason (rate limit, HTTP `408`, `429`, `5xx`, timeout, or transport error): `Resolve the GitHub read problem, then refresh the installation checks.` Other read failures have no fix, and a `403` or `404` shows the shared `info` fix. |

#### Harnesses (card: **Harnesses**)

Harness checks run once per distinct provider used by enabled slots on teams with `autonomy_enabled = true` (`subject`: `provider:<id>`).

In Dedicated mode, checks never read the controller's own home directory: they switch the scope-home context to the effective agent user's home directory (`pwd.getpwnam(agent_user).pw_dir`). Shared Dedicated/file-read `unknown` outcomes across harness checks:

- Agent user missing, or a home that the controller cannot traverse → `unknown`: `The agent user's home could not be read` (`reason: agent user not found` or `agent home not readable`). The controller needs traverse (`x`) permission on the home and the folders of each evidence file, and read access to each evidence file that a check reads (not the Claude Code and Codex login files in `harness.login`, see below). It does not need to list the home, so mode `0710` with the controller in the home's group is supported.
- Provider outside the scope-home set (`claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `muse-cli`, `antigravity-cli`) in Dedicated mode → `unknown`: `This harness cannot be read in the agent user's home yet` (`reason: agent home not readable through the scope context`), `info` fix: `Reading this harness in the agent user's home is tracked in https://github.com/albiexai/synth-city/issues/2101`.
- In `harness.login` and `harness.agent_mail`, an existing evidence file or its parent directory returning permission denied → `unknown`: `The harness's evidence in this home cannot be read` (`file`, `reason: permission denied`), `info` fix: `Check this harness as the user who owns the file.` (`harness.codex_login_expiry` instead reports `The Codex login could not be read` on read errors.) One exception: for `claude-code` and `codex-cli`, `harness.login` needs only that the login file exists, so a file that the controller cannot read (these harnesses keep it at mode `0600` for the agent user) is `pass`: `A harness login is present`. The check does not open the file. A folder that cannot be searched is still permission denied.
- Malformed or unexpected exception on one provider → `unknown`: `This harness's evidence could not be read` (`reason: <ExceptionClassName>`) without affecting sibling providers.

| Check ID | Modes / Severity / Subject | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `harness.binary` | Both · `required` · `provider:<id>` | In Quick start, checks whether each in-use harness binary is installed and reads its version. In Dedicated mode, running the binary as the controller would not reflect the agent user, so it reports `unknown`. Depends on `mode`, `agent_user`. | `pass`: `The harness is installed` (`version`)<br>`fail`: `The harness is not installed` (`binary`)<br>`unknown`: `The harness version cannot be read from the controller` (`reason: requires running as the agent user`) | `info`: `Install <display_name or provider>.` |
| `harness.login` | Both · `required` · `provider:<id>` | Checks login/onboarding files in the relevant home: whether `.claude/.credentials.json` (`claude-code`) or `auth.json` (`codex-cli`) exists, without opening it, and the content of the Antigravity onboarding signal (`antigravity-cli`). Other harnesses report `unknown`. Depends on `mode`, `agent_user`. | `pass`: `A harness login is present` (`file`)<br>`pass`: `Antigravity onboarding is complete`<br>`fail`: `Antigravity onboarding is not complete`<br>`unknown`: `The Antigravity onboarding signal could not be read` (`reason: onboarding signal could not be read`)<br>`unknown`: `Login detection is not available for this harness`<br>`unknown`: `No harness login file was found; the login may use another method` (`file`) | `info` (login missing): `Log in to the harness as the agent user.`<br>`info` (Antigravity): `Run agy once as the agent user and finish onboarding.` |
| `harness.agent_mail` | Both · `required` · `provider:<id>` | Verifies Agent Mail MCP/extension and hooks are installed and current for each in-use harness. In Dedicated mode, file-only readers cover `claude-code`, `muse-cli`, and `antigravity-cli`; other harnesses report `unknown` with the printed repair command. Depends on `mode`, `agent_user`, `install_root`. | `pass`: `Agent Mail is installed and its hooks are current`<br>`fail`: `Agent Mail is not ready for this harness` (`reason`)<br>`unknown`: `Agent Mail readiness for this harness runs it as the controller` (`reason: requires running as the agent user`)<br>`unknown`: `The harness's Agent Mail MCP entry is malformed` (`reason: MCP entry is malformed`)<br>`unknown`: `The harness's Agent Mail settings could not be read` (`reason: settings could not be read`) | Quick start (`info`): `Agent Mail → Set up <provider>`.<br>Dedicated (`command`): `sudo -u <agent-user> -H <install-root>/scripts/synth-city agent-mail apply <provider> --url <controller-url>`. |
| `harness.codex_login_expiry` | Both · `recommended` · `provider:codex-cli` | Runs when `codex-cli` is in use. Decodes the `exp` claim of `tokens.id_token` in Codex `auth.json` in memory (never logging token values), or accepts an API key entry as non-expiring. Warns within 7 days of expiry and fails once expired. Depends on `mode`, `agent_user`. | `pass`: `Codex uses an API key login, which does not expire`<br>`pass`: `The Codex login is valid` (`expires_at`)<br>`warn`: `The Codex login expires within 7 days` (`expires_at`)<br>`fail`: `The Codex login has expired` (`expires_at`)<br>`unknown`: `No Codex login was found`<br>`unknown`: `The Codex login could not be read` | `info`: `Log in to Codex again as the agent user: codex login` |

#### Scopes (card: **Repositories and GitHub**)

Runs once per enabled `TeamGithubScope` (`subject`: `scope:<id>`), except `scope.workspace_group_write`, which runs once per dispatch-pool worktree of an enabled scope (`kind` `worktree`, enabled and dispatchable; `subject`: `workspace:<id>`; `doctor --scope` does not filter it).

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `scope.ready_label` | Both · `required` | Lists repository labels on GitHub and verifies the scope's `dispatch_label` exists. Mapped to readiness `would_block`. | `pass`: `The ready label exists` (`label`)<br>`fail`: `The ready label does not exist on GitHub` (`label`)<br>Plus shared GitHub read outcomes. | `command`: `gh label create <label> -R <owner/repo>` |
| `scope.lane_labels` | Both · `required` | For each eligible builder slot with configured `area_labels`, verifies at least one of its lane labels exists on GitHub. Mapped to readiness `would_block`. | `pass`: `No builder has lane labels`<br>`pass`: `Every member's lane labels exist`<br>`fail`: `A member's lane labels match no label in the repository` (`unmatched`)<br>Plus shared GitHub read outcomes. | `info`: `Create the lane labels on GitHub, or change the members' lanes.` |
| `scope.auto_merge_requirements` | Both · `required` | When `merge_policy == "auto"`, verifies the team has at least one enabled verifier slot (not the Leader, matching configured `verifier_roles` or default verifier roles) and at least one required check in the delivery policy. Mapped to readiness `would_block`. | `pass`: `Auto merge is off`<br>`pass`: `Auto merge has a verifier and required checks`<br>`fail`: `Auto merge is on without an enabled verifier` / `Auto merge is on without required checks` / `Auto merge is on without an enabled verifier and required checks` (`missing`) | `info`: `Enable a verifier and set the required checks, or turn auto merge off.` |
| `scope.supervisor_bound` | Both · `recommended` | Warns if the scope's team has `autonomy_enabled = true` with no Supervisor bound (`supervisor_actor_id` is `null`). Mapped to readiness `warnings`. | `pass`: `A Supervisor is bound, or autonomy is off`<br>`warn`: `No Supervisor is bound to a team with autonomy on` | `info`: `Bind a Supervisor to the team on the Teams page.` |
| `scope.first_campaign_caution` | Both · `recommended` | Warns if the scope has no previously merged work item yet and either `merge_policy == "auto"` or `max_auto_merges_per_day > 10`. Mapped to readiness `warnings`. | `pass`: `No first-campaign merge risk`<br>`warn`: `Auto merge or a high daily cap on the team's first campaign` (`merge_policy`, `max_auto_merges_per_day`) | `info`: `Start with human merges and a daily cap of 10 or less.` |
| `scope.usable_workspace` | Both · `required` | Reads workspace readiness for the scope and requires at least one workspace in state `free` or `leased`. Mapped to readiness `would_block`. | `pass`: `The scope has a usable dispatch workspace` (`usable`)<br>`fail`: `The scope has no usable dispatch workspace` (`reasons`, defaulting to `no_workspace`) | `action` (`refresh_checks`): `Add or repair a dispatch workspace for the scope, then refresh installation checks.` |
| `scope.workspace_group_write` | `dedicated` · `recommended` | Read-only. Walks each dispatch-pool worktree (`kind` `worktree`, enabled and dispatchable; primary checkouts and manual workspaces are not checked) without following symbolic links: each folder is listed through a descriptor bound to the entry that was checked, skipping every entry named `.git` (folder or worktree file) at any depth, and counts entries the shared group cannot write: an entry not in `shared_group`, without group write, or a folder without group search. Workspace resets run as the controller and need that access. At most 100,000 entries are checked per workspace; a folder that cannot be opened or listed, or that changed after its check, is not read. Neither a reached limit nor an unread folder gives `pass`. Not mapped to readiness. | `pass`: `The shared group can write every workspace entry`<br>`warn`: `A dispatch workspace has entries the shared group cannot write` (`entries`), or with `; counting stopped at the entry limit` appended when the limit is reached (`entries` is then a lower bound)<br>`unknown`: `Counting stopped at the entry limit before the whole workspace was checked`<br>`unknown`: `Part of the dispatch workspace could not be read` (`unread`)<br>`unknown`: `The dispatch workspace could not be read` (missing or not a folder)<br>`unknown`: `The shared group could not be read` (one result, no subject)<br>Evidence on workspace results: `path`, `scope_id`, `checked`, and when applicable `unread`, `limit_reached`, `limit`. | `info`: `A workspace reset restores group access to files the agent user owns; other entries need an administrator.` |

#### Teams (card: **Teams**)

Runs once per `AgentTeamPreset` with `autonomy_enabled = true` (`subject`: `preset:<id>`).

| Check ID | Modes / Severity | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `teams.workspaces` | Both · `required` | Verifies every enabled slot's `repo_path` exists as a directory and does not have `workspace_trust_status == "failed"`. | `pass`: `Every enabled member has a workspace` (`members`)<br>`fail`: `A member workspace is missing or untrusted` (`missing`, `trust_failed`) | `info`: `Recreate or re-trust the listed member workspaces on the Teams page.` |
| `teams.members_registered` | Both · `required` | Verifies every enabled slot has a `MailTeamMember` registration in Agent Mail. | `pass`: `Every enabled member is registered in Agent Mail`<br>`fail`: `An enabled member is not registered in Agent Mail` (`missing`) | `info`: `Teams → the team → re-register the listed members.` |
| `teams.supervisor_checkin` | Both · `recommended` | Evaluates `supervisor_observation` for the team (`healthy`, `none`, `late`, or `absent`) against its promised next check-in and grace period. | `pass`: `The Supervisor checked in on time`<br>`warn`: `No Supervisor is bound to this team` (`status: none`)<br>`warn`: `The Supervisor has not checked in within its grace period` (`status: late` or `absent`) | `info` (`none`): `Bind a Supervisor to the team on the Teams page.`<br>`info` (`late`/`absent`): `Check that the Supervisor is running and checking in.` |

---

### Multi-user checks (card: **Users and sign-in**)

| Check ID | Modes / Severity / Subject | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `users.operator_key_present` | Both · `required` in `dedicated` **or** whenever any OAuth setting is present (`github_oauth_client_id`, `github_oauth_client_secret`, `github_device_flow_enabled`, or non-default `github_oauth_base_url`); otherwise `recommended` · unscoped | Checks that `operator_token` is configured and non-empty. With `SIGNIN_REQUIRED` on, the key is optional. Mapped to readiness `would_block`. Depends on `mode`. | `pass`: `An operator key is configured`<br>`pass` (`SIGNIN_REQUIRED` on): `No emergency key. Local sign-in is the way back in.`<br>`fail` (when required) / `warn` (when recommended): `No operator key is configured` | Set `OPERATOR_TOKEN` in `backend/.env` and restart the controller. |
| `users.first_admin` | Both · `recommended` · unscoped | Counts active (`removed_at IS NULL`) bootstrap admins (`is_bootstrap = true`, `role = "admin"`) in `factory_users` and requires the count to be `1`. Never includes user display names. | `pass`: `One active bootstrap admin exists`<br>`fail`: `Expected one active bootstrap admin` (`count`)<br>`unknown`: `available after multi-user step 1/2` (no database session) or `Check could not complete` (missing table) | Ensure the factory database migration has run and one active bootstrap admin exists. |
| `users.every_team_has_director` | Both · `recommended` · `preset:<id>` | Checks every `AgentTeamPreset` (regardless of autonomy state) for at least one `team_directors` assignment. Uses `preset:<id>` subjects and never includes people's names. | `pass`: `The team has a Director`<br>`fail`: `The team has no Director`<br>`unknown`: `available after multi-user step 1/2` (no database session) or `Check could not complete` (missing table) | Assign at least one Director to the team (an admin can add a Director on the team's Directors settings). |
| `signin.configured` | Both · `recommended` · unscoped | If no OAuth setting is present, reports sign-in off (`pass`). If any OAuth setting is present, verifies all five sign-in settings are set (`OAuth client ID`, `OAuth secret`, `operator key`, `public URL`, `Mail capability tokens`). When sign-in is on and `github_device_flow_enabled` is `true`, also probes `POST /login/device/code` (10-second timeout) to confirm device flow is enabled on the GitHub OAuth App. With `SIGNIN_REQUIRED` on, it reports whether GitHub sign-in is available instead: that needs the OAuth client ID, the OAuth secret and a public URL that is a plain HTTPS address. | `pass`: `Sign-in is off` (`state: off`)<br>`pass`: `Sign-in is on` (`state: on`)<br>`pass`: `Sign-in is on and GitHub device flow is enabled` (`state: on`)<br>`fail`: `Sign-in is off. Missing: <labels>` (`state: off`)<br>`fail`: `GitHub device flow is disabled for this OAuth App` (`state: on`)<br>`unknown`: `GitHub device flow could not be verified` (`state: on`)<br>With `SIGNIN_REQUIRED` on:<br>`pass`: `GitHub sign-in is not set up. Local sign-in works on this computer.` (`state: off`)<br>`pass`: `GitHub sign-in is available` (`state: on`)<br>`warn`: `GitHub sign-in is not available. Missing or not usable: <labels>` (`state: off`) | Fill in the missing sign-in settings listed in the message and restart. If device flow is disabled (`info`): `In the GitHub OAuth App settings, select Enable Device Flow.` |
| `signin.allowlist` | Both · `recommended` · unscoped | When sign-in is off, passes immediately. With `SIGNIN_REQUIRED` on, there is no row while GitHub sign-in is not available. When sign-in is on, verifies at least one active (`removed_at IS NULL`) user in `factory_users` has a pinned `github_user_id` or non-empty `github_login`. Never exposes usernames or display names. | `pass`: `Sign-in is off`<br>`pass`: `At least one GitHub account is allowed to sign in`<br>`fail`: `Sign-in is on but no GitHub account can sign in`<br>`unknown`: `The Synth City database is not available to this check` (no database session) or `Check could not complete` (missing table) | `info`: `Use the operator key to claim the bootstrap account or add a GitHub user.`<br>`info` (`SIGNIN_REQUIRED` on): `Use local sign-in on this computer and add a GitHub user.` |
| `signin.local_not_public` | Both · `recommended` · unscoped | Only with `SIGNIN_REQUIRED` on and a public URL that is a plain HTTPS address; otherwise there is no row. Sends one `GET <public URL>/api/v1/auth/status` without a credential, a redirect or a proxy from the environment (5 seconds, 64 KiB), and checks whether the factory takes that request for a local one. A proxy on the factory's own computer that hides the original address causes that. This ordinary request can show such a proxy, but it cannot show that a proxy forwards the original address. So this check never reports `pass`: `unknown` is also the normal result for a correct proxy. [Remote access](/guide/remote-access) says how to check the proxy by hand. | `warn`: `The public address accepts local sign-in. Make the proxy forward the original address.`<br>`unknown`: `This check cannot see whether the proxy forwards the original address` (`observation: not_measurable`)<br>`unknown`: `The public address gave no usable answer`<br>`unknown`: `The public address belongs to another factory`<br>`unknown`: `The public address does not say whether it accepts local sign-in`<br>`unknown`: `The Synth City database is not available to this check` (no database session) or `Check could not complete` (missing table) | `info`: `Make the proxy send X-Forwarded-For and keep the public Host header.` |

### Chat channel checks (card: **Channels**)

The Slack check sends nothing to Slack. It reads the state that the connection last reported inside the controller. `synth-city doctor` runs in its own process, so with Slack set up it always shows `unknown` here. The checks run every 10 minutes by default, so a warning can come up to 10 minutes after the 5 minutes below. `GET /api/v1/conversation/channels` gives any user the state at that moment: `channel`, `set_up` and `connected`.

| Check ID | Modes / Severity / Subject | What it checks & why it matters | Exact messages (`state`: message) & evidence | Fix |
| --- | --- | --- | --- | --- |
| `channels.slack` | Both · `recommended` · unscoped | Whether Slack is connected, when `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN` are both set. Never includes a token. | `pass`: `Slack is not used`<br>`pass`: `Slack is connected` (`code`, only if there is one)<br>`pass`: `Slack is not connected yet. After 5 minutes this is a warning.` (`code`, `not_connected_since`)<br>`warn`: `Slack is not connected` (`code`, `not_connected_since`)<br>`fail`: `Slack is off: one of its tokens is exported` (`variables`)<br>`fail`: `Slack is off: Slack refused a token` (`code`)<br>`fail`: `Slack is off: its two tokens belong to different apps` (`code`)<br>`unknown`: `No status of the Slack connection yet. Only the running controller has one.` | `info`: the setting to correct in `backend/.env`, or what to check when there is no connection. |
| `channels.harness` | Both · `recommended` · `supervisor:<id>` for a warning, otherwise unscoped | Whether each running Supervisor with a linked chat uses a harness that can receive chat (`claude-code` or `codex-cli`). | `pass`: `No running Supervisor with a linked chat uses a harness without chat`<br>`warn`: `The harness of this Supervisor cannot receive chat messages` (`harness`)<br>`unknown`: `The Synth City database is not available to this check` | `info`: `Start this Supervisor in a harness that can receive chat (claude-code, codex-cli), or remove its linked chats.` |

## Related guides

- [Installation](/guide/installation) — prerequisites, native setup, and separate controller/agent user configuration.
- [Users and team Directors](/guide/users-and-team-directors) — roles, GitHub sign-in, and emergency operator key rules.
- [Autonomous GitHub dispatch](/autonomy) — repository scopes, delivery policy, and activation gates.
