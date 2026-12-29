# Environment Variables and Configuration

Albiex Synth City loads backend settings from process environment variables and `backend/.env` through `backend/app/config.py`, and reads additional `SYNTH_CITY_*` runtime variables in the backend, MCP shim, hooks, and clients.

::: warning Put backend settings in `backend/.env`, not the repository root
`./scripts/dev.sh` runs `cd backend` before starting `uvicorn`, so `backend/app/config.py` reads `backend/.env`. A `.env` file in the repository root is silently ignored by the backend. Once you add secrets such as `OPERATOR_TOKEN` or `GITHUB_TOKEN`, restrict permissions with `chmod 600 backend/.env`.
:::

## How backend settings are loaded

- **Precedence:** Process environment variables override values in `backend/.env`, which override defaults in `backend/app/config.py`.
- **Case sensitivity:** Variable names in `backend/app/config.py` are case-insensitive (`case_sensitive=False`). Uppercase names are shown below by convention.
- **List values:** `list[str]` fields (such as `CORS_ORIGINS` and `GITHUB_COORDINATION_HOLD_PATHS`) use JSON array syntax in `.env` or environment variables, for example `CORS_ORIGINS=["http://localhost:5173","http://127.0.0.1:5173"]`.
- **Server vs client operator token:** The backend reads `OPERATOR_TOKEN` from `backend/.env`. `SYNTH_CITY_OPERATOR_TOKEN` is a **client-side** variable read by the Go TUI (`clients/synth`) and is not read by `backend/app/config.py`.

## Backend settings (`backend/app/config.py`)

All 68 `Settings` fields in v4.6 are grouped below.

### Application, API, and CORS

| Variable | Type | Default | Notes |
|---|---|---|---|
| `APP_NAME` | `str` | `"Albiex Synth City"` | FastAPI title, and the `name` field on `/api/v1/health` and the fallback `/` |
| `APP_VERSION` | `str` | `"4.6.0"` | FastAPI version, and the `version` field on `/api/v1/health` |
| `DEBUG` | `bool` | `false` | Enables SQLAlchemy SQL statement logging (`echo=DEBUG`); bound parameter values stay redacted (`hide_parameters=True`) |
| `API_V1_PREFIX` | `str` | `"/api/v1"` | URL prefix for all v1 API routes |
| `CORS_ORIGINS` | `list[str]` | `["http://localhost:5173", "http://127.0.0.1:5173"]` | Allowed CORS origins; also used for `ui` vs `api` audit attribution when checking the browser `Origin` header |
| `CORS_CREDENTIALS` | `bool` | `true` | Defined in `Settings`, but `backend/app/main.py` currently passes `allow_credentials=False` to `CORSMiddleware` |
| `CORS_METHODS` | `list[str]` | `["*"]` | Allowed HTTP methods on `CORSMiddleware` |
| `CORS_HEADERS` | `list[str]` | `["*"]` | Allowed HTTP headers on `CORSMiddleware` |

### Server, database, and memory diagnostics

| Variable | Type | Default | Bounds / Notes |
|---|---|---|---|
| `HOST` | `str` | `"127.0.0.1"` | Defined in `Settings`, not passed to `uvicorn` automatically; control bind address via `uvicorn --host` or `./scripts/dev.sh --host <host>` |
| `PORT` | `int` | `8000` | Used by Agent Mail setup to build the default loopback URL (`http://127.0.0.1:{PORT}`); control the listening port via `uvicorn --port` |
| `DATABASE_URL` | `str` | `"sqlite+aiosqlite:///./synth_city.db"` | Relative to `backend/`; hidden from `repr`. SQLite connections configure `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, and `busy_timeout=15000` ms |
| `MEMORY_DIAGNOSTICS_ENABLED` | `bool` | `false` | Opt-in `tracemalloc` + RSS/cgroup sampler writing NDJSON to `~/.albiex-synth-city/memory-diagnostics.jsonl` (capped at 1 MiB per file with one rotated backup `memory-diagnostics.jsonl.1`, up to 2 MiB total; top 20 allocation sites) |
| `MEMORY_DIAGNOSTICS_INTERVAL_SECONDS` | `int` | `600` | `>= 1`; sampling interval when `MEMORY_DIAGNOSTICS_ENABLED=true` |

### Installation health

See [Installation health](/guide/installation-health) for the layout file and the checks.

| Variable | Type | Default | Bounds / Notes |
|---|---|---|---|
| `INSTALLATION_LAYOUT_PATH` | `str \| null` | `null` | Path to the installation layout file (`~` is expanded). Unset: Synth City looks for `/etc/synth-city/layout.toml`, then `~/.config/albiex-synth-city/layout.toml`, then derives a Quick start layout |
| `INSTALLATION_CHECK_INTERVAL_SECONDS` | `int` | `600` | `>= 1`; interval between background installation check runs. Results count as fresh for two intervals |

### Shared Factory read admission

These four process-local controls govern the shared cached Factory read projections (`GET /api/v1/factory/overview`, `/work-items`, `/work-items/{item_id}`, `/campaigns`, `/campaigns/{campaign_id}/health`, and `GET /api/v1/agent-teams/presets/{preset_id}/human-actions` when `include_templates=false`). Clients exceeding the token bucket or concurrency limit receive HTTP `429` (`read_budget_exceeded` or `read_pool_busy`) with a `Retry-After` header. Current effective limits are reported under `read_admission` on `GET /health` with sign-in off, and on the authenticated `GET /api/v1/health` with sign-in on.

| Variable | Type | Default | Bounds / Notes |
|---|---|---|---|
| `FACTORY_READ_CONCURRENCY` | `int` | `3` | `1..32`; maximum concurrent cache-miss projection loads |
| `FACTORY_READ_REQUESTS_PER_SECOND` | `float` | `4.0` | `0.1..100`; per-client token refill rate |
| `FACTORY_READ_BURST` | `int` | `24` | `1..1000`; per-client token bucket burst size |
| `FACTORY_READ_OVERLOAD_FACTOR` | `float` | `0.5` | `0.1 <= x < 1`; multiplier applied to refill rate and burst while an open `team_summary_overload` operations finding exists |

### Multi-user harness scope and workspace trust

| Variable | Type | Default | Notes |
|---|---|---|---|
| `HARNESS_AGENT_USER` | `str \| null` | `null` | OS username whose `~/.claude` the Harnesses pages show as Global by default on two-user installs; unset uses the controller's own user |
| `TEAM_WORKSPACE_TRUST_HELPER_ENABLED` | `bool` | `false` | Enables the restricted `sudo` workspace-trust helper for `codex-cli` and `claude-code` team launches, using settings from `/etc/albiex-synth-city/agent-config.json` |

### Agent Bridge image attachments

| Variable | Type | Default | Notes |
|---|---|---|---|
| `BRIDGE_ATTACHMENT_DIR` | `str` | `"~/.albiex-synth-city/bridge-attachments"` | Controller storage directory for uploaded terminal image attachments |
| `BRIDGE_ATTACHMENT_AGENT_ROOT` | `str \| null` | `null` | Optional path prefix mapping controller storage paths to the path visible inside the agent session (for cross-user or remapped mounts) |
| `BRIDGE_ATTACHMENT_MAX_BYTES` | `int` | `10485760` | Maximum size in bytes (10 MiB) of an uploaded terminal image, and of each [image or file in the chat](/features/supervisor-chat#images-and-files) in both directions |
| `BRIDGE_ATTACHMENT_RETENTION_DAYS` | `int` | `7` | Retention window before expired attachments are pruned on startup and cleanup |
| `BRIDGE_ATTACHMENT_MAX_PER_SESSION_PER_DAY` | `int` | `100` | Daily attachment upload cap per live session target |

### Authentication and Agent Mail identity

| Variable | Type | Default | Notes |
|---|---|---|---|
| `OPERATOR_TOKEN` | `str` | `""` | The emergency key, sent in `X-Synth-City-Operator-Token`; hidden from `repr`. Optional: people sign in, and agents use their Mail token. It acts as the bootstrap admin, but it cannot own a Supervisor. Without it, a request that sends a key gets `503 operator_token_unconfigured` |
| `MAIL_CAPABILITY_TOKENS_REQUIRED` | any | none | No longer used: an agent always needs its Agent Mail token (`X-Synth-City-Session-Token`). Any value is accepted and ignored, and the backend logs a warning at startup. Remove the line |

### GitHub sign-in and user sessions

Everyone must sign in. This does not depend on the GitHub settings below, on `OPERATOR_TOKEN` or on a retired setting. `synth-city sign-in` signs in the first admin [from the factory's own computer](/guide/users-and-team-directors#from-the-factory-s-own-computer). See [Users and team Directors](/guide/users-and-team-directors).

GitHub sign-in is available when the client ID and the client secret are not blank and `SYNTH_CITY_PUBLIC_URL` is a plain HTTPS address, with no user name, query or fragment.

| Variable | Type | Default | Bounds / Notes |
|---|---|---|---|
| `SIGNIN_REQUIRED` | any | none | No longer used: sign-in is always required. Any value is accepted and ignored, and the backend logs a warning at startup. Remove the line |
| `GITHUB_OAUTH_CLIENT_ID` | `str` | `""` | Client ID of the GitHub OAuth App used for browser and device sign-in |
| `GITHUB_OAUTH_CLIENT_SECRET` | `str` | `""` | Client secret of the GitHub OAuth App, used for the browser code exchange; hidden from `repr` |
| `GITHUB_OAUTH_BASE_URL` | `str` | `"https://github.com"` | Base URL for the GitHub authorize, token and device-code endpoints |
| `GITHUB_API_BASE_URL` | `str` | `"https://api.github.com"` | Hidden from `repr`. Used only when `TEST_INSTANCE=true`, to read the signed-in user's profile from a test server. Otherwise ignored, and the backend logs a warning at startup if it is changed |
| `GITHUB_DEVICE_FLOW_ENABLED` | `bool` | `false` | Enables device-code sign-in for clients. Has no effect while GitHub sign-in is not available |
| `SYNTH_CITY_PUBLIC_URL` | `str` | `""` | Public base URL of the factory; the OAuth callback is `<SYNTH_CITY_PUBLIC_URL>/auth/callback` |
| `USER_SESSION_IDLE_MINUTES` | `int` | `720` | `>= 15`; a user session expires after this much inactivity. Activity is recorded at most once every five minutes, so expiry can occur up to five minutes early. A remembered session has no idle limit unless you set this |
| `USER_SESSION_MAX_HOURS` | `int` | `168` | `>= 1`; absolute session lifetime from sign-in. Device sessions are capped at 24 hours; mobile sessions use `MOBILE_SESSION_MAX_HOURS`. A remembered session lasts 7 days (GitHub) or 30 days (local), and a value you set here can only shorten it, `168` included |
| `MOBILE_SESSION_MAX_HOURS` | `int` | `720` | `>= 1`; absolute lifetime of a mobile session (30 days). A mobile session reads. It can also control its owner's own Supervisor if the owner allowed that at sign-in |
| `MOBILE_SESSION_IDLE_MINUTES` | `int` | `10080` | `>= 15`; a mobile session expires after this much inactivity (seven days) |
| `SLACK_APP_TOKEN` | `str` | `""` | App-level token of the Slack app (`xapp-…`); hidden from `repr`. With both Slack tokens set, the controller connects to Slack when it starts; see [Connect Slack](/guide/connect-slack). Read from `backend/.env` only: when this variable or `SLACK_BOT_TOKEN` is exported, the backend removes it from its environment at the start and keeps Slack off. Remove the exported variable and restart the backend. Until then, the operating system still shows it for the backend process |
| `SLACK_BOT_TOKEN` | `str` | `""` | Bot token of the Slack app (`xoxb-…`); hidden from `repr`. The same rules as for `SLACK_APP_TOKEN`. Slack is off unless both are set |
| `SUPERVISOR_PERMISSION_MODES` | `str` | `"unattended,ask"` | Comma-separated list of the permission modes a Supervisor launch may use: `unattended`, `ask`, `full_access`. The first entry is the default. The backend does not start with any other entry. The mode is recorded with the session. `unattended` refuses what is not allowed, without a question; `ask` stops at each prompt; `full_access` refuses nothing. See [Permission limits](/guide/supervisor-guide#permission-limits) |

### GitHub integration and autonomous dispatch

Nine of these timing/publication fields can be overridden per team preset (seven via `TeamWorkSettings`, plus `leader_ack_timeout_seconds` and `leader_ack_max_wait_seconds` on team presets).

#### GitHub credentials and App authentication

| Variable | Type | Default | Notes |
|---|---|---|---|
| `GITHUB_TOKEN` | `str` | `""` | Personal access token used for GitHub API polling and writes when GitHub App auth is not configured; hidden from `repr` |
| `GITHUB_APP_ID` | `str` | `""` | GitHub App ID for installation-token authentication |
| `GITHUB_APP_PRIVATE_KEY_PATH` | `str` | `""` | Path to the GitHub App PEM private key file; hidden from `repr` |
| `GITHUB_APP_BOT_LOGIN` | `str` | `""` | Bot login used to attribute published GitHub summary comments when using GitHub App auth |
| `GITHUB_APP_TOKEN_REFRESH_MARGIN_SECONDS` | `int` | `300` | Seconds before installation-token expiry to refresh the token |

#### Polling, timeouts, wakes, and team defaults

| Variable | Type | Default | Bounds / Notes |
|---|---|---|---|
| `GITHUB_DISPATCH_INTERVAL_SECONDS` | `int` | `60` | Interval between autonomous GitHub dispatch polling cycles |
| `GITHUB_CHECK_SIGNAL_GRACE_SECONDS` | `int` | `120` | Grace period while waiting for initial GitHub check signals after a push or PR update |
| `GITHUB_OWNER_REGISTRATION_GRACE_SECONDS` | `int` | `120` | Grace window for a newly launched owner pane to register in Agent Mail before dispatch treats it as missing |
| `GITHUB_LEADER_ACK_TIMEOUT_SECONDS` | `int` | `300` | Initial timeout waiting for Leader acknowledgment of a dispatched brief (overridable per team via `leader_ack_timeout_seconds`, `30..86400`) |
| `GITHUB_LEADER_ACK_MAX_WAIT_SECONDS` | `int` | `1800` | `30..86400`; maximum total wait for Leader acknowledgment (overridable per team via `leader_ack_max_wait_seconds`, must be `>=` initial timeout) |
| `GITHUB_DESIGN_ACK_MULTIPLIER` | `int` | `3` | Multiplier applied to Leader acknowledgment waits on design-review items |
| `GITHUB_OWNER_IDLE_TIMEOUT_SECONDS` | `int` | `900` | Default idle threshold before nudging an active work-item owner (overridable per team via `TeamWorkSettings`, `60..86400`) |
| `GITHUB_TEAM_IDLE_TIMEOUT_SECONDS` | `int` | `1800` | `30..86400`; default idle threshold for team-level idle detection (overridable per team via `TeamWorkSettings`) |
| `MAIL_REQUEST_UNANSWERED_SECONDS` | `int` | `1200` | `60..86400`; age after which a pending context request or handoff to an idle member is flagged as unanswered (overridable per team via `TeamWorkSettings`) |
| `WAKE_FOLLOWUP_ENABLED` | `bool` | `true` | Repeats a delivered wake once when no activity follows within `WAKE_FOLLOWUP_DELAY_SECONDS`, and sends a wake that the 30-second cooldown held back (overridable per team via `TeamWorkSettings`). With `false`, a held-back wake is recorded but not sent later |
| `WAKE_FOLLOWUP_DELAY_SECONDS` | `int` | `120` | `30..3600`; delay before sending a single follow-up wake (overridable per team via `TeamWorkSettings`) |
| `GITHUB_NUDGE_GRACE_SECONDS` | `int` | `180` | Minimum grace period between dispatch nudges (overridable per team via `TeamWorkSettings`, `30..3600`) |
| `GITHUB_MIN_AVAILABLE_MEMORY_MB` | `int` | `3000` | Minimum host available memory (MiB) required before dispatch launches new agent work |
| `GITHUB_STALE_LEASE_BACKSTOP_SECONDS` | `int` | `21600` | 6-hour backstop before a stale dispatch workspace lease becomes eligible for reclaim |
| `GITHUB_BRIEF_DELIVERY_MAX_NUDGES` | `int` | `2` | Maximum nudges sent to an owner for brief delivery |
| `GITHUB_CONTINUATION_PROPOSAL_EXPIRY_SECONDS` | `int` | `3600` | Expiration window for pending continuation proposals |
| `GITHUB_PUBLISH_SUMMARIES_ENABLED` | `bool` | `false` | Off by default; enables publishing generated pull-request summary comments on ready/merge events (overridable per team via `TeamWorkSettings`) |

#### Recovery, cooldowns, and external hold markers

| Variable | Type | Default | Notes |
|---|---|---|---|
| `GITHUB_CONTINUATION_LEADER_NUDGE_COOLDOWN_SECONDS` | `int` | `180` | Cooldown between continuation nudges to the Leader |
| `GITHUB_CONTINUATION_OWNER_ACK_NUDGE_COOLDOWN_SECONDS` | `int` | `180` | Cooldown between continuation owner-acknowledgment nudges |
| `GITHUB_RECOVERY_NUDGE_COOLDOWN_SECONDS` | `int` | `180` | Cooldown between recovery nudges |
| `GITHUB_RECOVERY_ONLY_ATTEMPT` | `str` | `""` | Restricts dispatch to one preserved recovery attempt in the exact format `<scope_id>:<work_item_id>:<pr_number>:<16-hex-nonce>:<head_ref>`; hidden from `repr` |
| `GITHUB_COORDINATION_HOLD_PATHS` | `list[str]` | `[]` | JSON list of absolute filesystem paths checked as external HOLD markers; hidden from `repr` and never exposed in API responses. An existing file or symlink halts work with `hold`; a relative or unreadable path halts work with `hold_unavailable` |

### Isolated test instance

::: danger Never set `TEST_INSTANCE=true` on a real installation
`TEST_INSTANCE=true` is reserved for the automated E2E harness (`scripts/e2e-instance.sh`). It disables the autonomous GitHub dispatch scheduler, skips startup relay cleanup and provider upgrades, blocks GitHub network access, and exposes `TEST_INSTANCE_ROOT` and `TEST_INSTANCE_TOKEN` on `GET /health`.
:::

| Variable | Type | Default | Notes |
|---|---|---|---|
| `TEST_INSTANCE` | `bool` | `false` | Enables isolated E2E test-instance mode |
| `TEST_INSTANCE_ROOT` | `str` | `""` | Reported on `GET /health` only when `TEST_INSTANCE=true`; hidden from `repr` |
| `TEST_INSTANCE_TOKEN` | `str` | `""` | Reported on `GET /health` only when `TEST_INSTANCE=true`; hidden from `repr` |

## Runtime, MCP shim, and client variables (`SYNTH_CITY_*`)

These variables are read directly from the process environment (not via `backend/app/config.py`).

### Instance identity

Set these in the backend process environment to distinguish multiple or remote Synth City instances in the UI header (`GET /api/v1/status`).

| Variable | Default | Notes |
|---|---|---|
| `SYNTH_CITY_INSTANCE_NAME` | Short hostname | Display label in the header; max 64 printable characters |
| `SYNTH_CITY_INSTANCE_ID` | 12-char SHA-256 of `claude-deck:<hostname>` | Stable instance identifier; max 64 characters matching `[A-Za-z0-9_-]` |
| `SYNTH_CITY_INSTANCE_ACCENT` | Deterministic hash choice | Allowed values: `blue`, `green`, `purple`, `orange`, `red`, `pink`, `cyan`, `slate`. Automatic selection picks only from `blue`, `purple`, `pink`, `cyan`, and `slate` so semantic status colors are not assigned automatically |

### MCP shim, hooks, providers, and clients

| Variable | Read by | Purpose |
|---|---|---|
| `SYNTH_CITY_URL` | MCP shim, hooks, OpenCode plugin, Pi/`oh-my-pi` launchers, Supervisor report runner (not enabled) | Base URL of the Synth City backend (defaults to `http://127.0.0.1:8000` or `http://127.0.0.1:{PORT}` during Mail setup; the Go TUI uses `--server URL` instead) |
| `SYNTH_CITY_PROVIDER` | MCP shim, hooks, Mail setup | Identifies the calling agent provider (for example `claude-code`, `codex-cli`, `pi-cli`) |
| `SYNTH_CITY_OPERATOR_TOKEN` | Go TUI (`clients/synth`) | Client-side Director key sent as `X-Synth-City-Operator-Token` by the Go TUI. Not read by the backend (the backend reads `OPERATOR_TOKEN`) |
| `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` | MCP shim | External local actor bearer token for `/api/v1/external/agent-mail/*` |
| `SYNTH_CITY_SUPERVISOR_RUN_ID` | MCP shim, Supervisor report runner (not enabled) | When set on an MCP shim process, refuses all `tools/call` invocations except `synth_city_supervisor_checkin` (`supervisor_reporting_only`), disables the Mail heartbeat thread, attaches `run_id`, and reads the bearer credential from `$CREDENTIALS_DIRECTORY/report` instead of `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` |
| `SYNTH_CITY_MAIL_OPT_IN` | Pi and `oh-my-pi` launchers (`"1"`) | Opts a launched Pi / `oh-my-pi` session into the repository-local Agent Mail extension |
| `SYNTH_CITY_MAIL_PYTHON` | Pi and `oh-my-pi` launchers | Absolute path to the backend Python interpreter used by the Pi Agent Mail extension |
| `SYNTH_CITY_MAIL_SHIM` | Pi and `oh-my-pi` launchers | Absolute path to `backend/mcp_shim/agent_mail_server.py` |
| `SYNTH_CITY_OMP_TMUX_SOCKET` | `oh-my-pi` launcher | Private tmux socket path for isolated `oh-my-pi` loopback-stub test trials only (see [Isolated Runtime Kit](/guide/isolated-runtime-kit#oh-my-pi)) |

### Team-slot launch environment variables

Synth City sets these six variables automatically inside tmux panes launched from a team preset so Agent Bridge discovery and Agent Mail registration know which preset and slot a pane belongs to. Do not set them manually outside testing.

- `SYNTH_CITY_TEAM_PRESET_ID`
- `SYNTH_CITY_TEAM_PRESET_NAME`
- `SYNTH_CITY_TEAM_SLOT_ID`
- `SYNTH_CITY_TEAM_SLOT_NAME`
- `SYNTH_CITY_TEAM_SLOT_ROLE`
- `SYNTH_CITY_TEAM_SLOT_COLOR`

### Legacy `CLAUDE_DECK_*` variables

Any environment variable prefixed with `CLAUDE_DECK_` is **ignored** in v4.x and never translated to `SYNTH_CITY_*`. On startup, the backend logs a single warning naming any `CLAUDE_DECK_*` variable names still present (never their values) so you can rename them. See [Moving to Albiex Synth City v4.0.0](/guide/migration-v4).

## Workspace trust helper policy (`/etc/albiex-synth-city/agent-config.json`)

When `TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`, Synth City reads `/etc/albiex-synth-city/agent-config.json` (implemented in `backend/app/services/agent_config_settings.py`) to locate the restricted `sudo` helper that prepares folder trust for `codex-cli` and `claude-code` workspaces on two-user installs. If the file does not exist, built-in defaults from `agent_config_settings.py` are used.

### Allowed keys

| Key | Type | Built-in default | Description |
|---|---|---|---|
| `agent_config_helper_path` | `str` | `"/opt/albiex-synth-city-product/libexec/agent-config"` | Absolute path to the installed trust helper binary |
| `agent_config_agent_user` | `str` | `"deckproduct"` | Non-root OS user that runs agent sessions |
| `agent_config_controller_user` | `str` | `"deckproductctl"` | Non-root OS user that runs the Synth City controller |
| `agent_config_work_root` | `str` | `"/home/deckproductctl/work"` | Root directory containing authorized dispatch workspaces |

### Validation rules

Synth City refuses to load `/etc/albiex-synth-city/agent-config.json` unless every check below passes:

- Every parent directory and the file itself are opened with `O_NOFOLLOW` (no symlinks anywhere along the path), owned by `root` (`uid == 0`), and not group- or world-writable (`mode & 0o022 == 0`).
- The policy file is a regular file of at most **8,192 bytes**, containing a JSON object whose keys are a subset of the four keys above with string values only.
- Both user names match `[a-zA-Z_][a-zA-Z0-9_-]*`, cannot be `root` or `ALL`, and `agent_config_agent_user` cannot resolve to `uid == 0`.
- Both paths are normalized absolute paths with at least one path component below `/`, containing no `..`, `*`, NUL (`\0`), `\r`, or `\n` characters, and `agent_config_helper_path` matches `/[a-zA-Z0-9_./-]+`.

## See also

- [Configure the factory](/guide/configure-the-factory)
- [Security model](/guide/security)
- [Upgrades and factory backups](/guide/upgrades-and-backups)
- [Troubleshooting](/guide/troubleshooting)
