# Troubleshooting

This guide maps concrete error codes and symptoms in Albiex Synth City to their verified causes and fixes.

::: tip Start with installation health
Run `bash scripts/synth-city doctor` in the Synth City checkout, or open the **Installation** page in the web UI. Both use the same installation checks and show the fix for a check when it has one. The doctor runs without starting the controller. See [Installation health](/guide/installation-health).
:::

If the checks pass, use `GET /api/v1/health/findings`, `GET /api/v1/agent-mail/install/status`, and the runbooks below. `health/findings` needs a signed-in user or the emergency key. `install/status` needs an admin or the emergency key.

## Installation and startup

### `Node.js ... is too old. Please install Node.js 22.12+` (or frontend test failures)

- **Cause:** `./scripts/install.sh` requires Node.js **22.12+** for Vite 8 and Vitest 5. Running the frontend unit test suite (`jsdom` 31) additionally requires Node.js **22.22.2+**, **24.15+**, or **26+** (Node.js 23 and 25 are not supported for tests).
- **Fix:** Upgrade Node.js to a supported LTS release (for example 22.22.2+ or 24.15+) and re-run `./scripts/install.sh`.

### `./scripts/dev.sh` fails with missing venv or port already in use

- **Symptoms:**
  - `Error: Backend virtual environment not found. Run ./scripts/install.sh first.`
  - `Error: Backend port 8000 is already in use by another process` (or frontend port `5173`)
- **Fix:**
  1. Run `./scripts/install.sh` once after cloning or updating dependencies.
  2. Stop stale dev servers from this checkout with `./scripts/dev.sh stop`, or stop the unrelated process holding port `8000` / `5173`.

### Settings in `.env` are silently ignored

- **Cause:** `./scripts/dev.sh` changes directory into `backend/` before starting `uvicorn`, so `backend/app/config.py` reads `backend/.env`. A `.env` file in the repository root is ignored.
- **Fix:** Move your settings into `backend/.env`, restrict permissions with `chmod 600 backend/.env`, and restart the backend. Also verify that you used `OPERATOR_TOKEN` (not `SYNTH_CITY_OPERATOR_TOKEN`, which is only read by the Go TUI client).

### Startup warning mentions `CLAUDE_DECK_*` environment variables

- **Cause:** Legacy `CLAUDE_DECK_*` variables are ignored in v4.x (never translated). The backend logs their names once at startup without printing values.
- **Fix:** Rename every `CLAUDE_DECK_*` variable in your shell profile, service unit, or scripts to `SYNTH_CITY_*` (see [Environment variables](/reference/environment-variables#runtime-mcp-shim-and-client-variables-synth-city) and [Moving to v4.0.0](/guide/migration-v4)).

## Authentication and access errors

### `503 operator_token_unconfigured`

- **Cause:** A request sent the emergency key, or needed it, but `OPERATOR_TOKEN` is empty in `backend/.env`. The key is optional: a signed-in user with the right role does the same actions without it.
- **Fix:** Sign in, and remove the key header from the request. To have an emergency key, generate a secret, store it in `backend/.env`, lock permissions, and restart:

  ```bash
  umask 077
  printf '\nOPERATOR_TOKEN=%s\n' "$(openssl rand -hex 32)" >> backend/.env
  chmod 600 backend/.env
  ```

### `401 signin_required`, `operator_token_required` or `operator_token_invalid`

- **Cause:** `signin_required`: the request has no credential. `operator_token_required` or `operator_token_invalid`: the request omitted `X-Synth-City-Operator-Token`, or sent a value that does not match `OPERATOR_TOKEN` in `backend/.env`.
- **Fix:**
  - In the UI, sign in. To use the emergency key, choose **Use the emergency key** on the sign-in page. To enter it again, choose **Forget key** first. The browser stores the key in `sessionStorage` per tab, so a new tab needs it again.
  - In API scripts, send a signed-in session or `-H "X-Synth-City-Operator-Token: $OPERATOR_TOKEN"`.

### `403 director_action_not_via_mail` or `400 director_confirmation_required`

- **`director_action_not_via_mail`:** An admin or Director endpoint was called with a current `X-Synth-City-Session-Token` header. Call it from the UI, or call the API with a signed-in session or the emergency key and without an Agent Mail session header.
- **`director_confirmation_required`:** The endpoint requires a typed confirmation string. Read the expected `"confirm"` value from the error payload and include `"confirm": "<exact-string>"` in the JSON request body.

### `403 path_not_allowed` or `403 project_not_registered`

- **`path_not_allowed`:** `GET /api/v1/config/raw`, `/api/v1/memory/file`, or `/api/v1/memory/imports` rejected the requested path because its resolved real path is outside `~/.claude` and registered project folders, or matches a credential filename/directory (`.env*`, `*.pem`, `*.key`, `.credentials.json`, `.ssh/`, etc.). Codex raw routes return `400` for disallowed paths.
- **`project_not_registered`:** Project-scoped Memory, Commands, or Backup routes require the project folder to be registered in Synth City first. Register it under **Harnesses → Folders** (or `POST /api/v1/projects`). Team slot working directories do not automatically register projects.

### `400 wake_principal_ambiguous`

- **Cause:** Both `X-Synth-City-Operator-Token` and `X-Synth-City-Session-Token` were sent to `POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check`.
- **Fix:** Send only one credential header: the named member's own Mail session or the emergency operator key.

### Sign-in refusals (`signin_required`, `not_admitted`, `admin_required`, `not_team_director`)

Synth City refuses a request that has no valid session, comes from an account that is not admitted, or lacks the role or Director assignment the action needs. Read the code in the response, then follow [Refusals and what to do](/guide/users-and-team-directors#refusals-and-what-to-do). The [v4.5 refusal reference](/reference/v4.5-refusals) lists the HTTP status, cause, and next step for each code. The [API authority inventory](/api/v4.5-authority) lists the authority each route requires.

## Two-user installs, harness scope, and live terminals

### `403 The controller cannot read/write ... It belongs to <user>` (or `503` on harness scope)

- **Cause:** On a two-user install with `HARNESS_AGENT_USER` set, either the configured user does not exist on the host (`503`), an unknown `X-Harness-Scope-User` value was sent (`400`), or the controller user lacks OS read/write permissions on the agent user's `~/.claude` directory (`403`).
- **Fix:** Verify `HARNESS_AGENT_USER` matches an existing OS user (`id <user>`), check directory permissions on that user's `~/.claude`, or use the **Global scope of** selector in the UI to switch to the controller user when inspecting controller files. Synth City never modifies file permissions automatically.

### Cross-user Live session attach fails or hangs

- **Cause:** When the controller and agents run as different OS users, `sudo` allocates a PTY by default (`use_pty`), which breaks the Agent Bridge terminal relay's `tmux` attach.
- **Fix:** Configure the command-scoped `Defaults!<tmux> !use_pty` rule in `sudoers` as documented in [Terminals when agents run as another user](/features/agent-bridge#what-you-must-set-up-a-command-scoped-use-pty).

### Terminal WebSocket closes with `4403` or `4401`

- **`4403 Invalid origin`:** The browser's `Origin` host did not match the backend's `Host` header or loopback (`localhost`, `127.0.0.1`, `[::1]`). Ensure your reverse proxy preserves the `Host` header.
- **`4401 Invalid or expired token`:** Bridge tokens from `GET /api/v1/agent-bridge/token` are **single-use** and expire after **30 seconds**, and must match both `target` and `mode` (`readonly` vs `interactive`) in `Sec-WebSocket-Protocol: deck-terminal.{token}`. Request a fresh token before reconnecting.

### `agent_config_refused` or `agent_config_busy` on team or Supervisor launch

- **`agent_config_refused`:** When `TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`, Synth City failed to prepare workspace trust for `codex-cli` or `claude-code`. Check that `/etc/albiex-synth-city/agent-config.json` is root-owned, not group/world-writable, symlink-free, and valid JSON, and that the controller user's `NOPASSWD` sudoers entry matches `agent_config_helper_path`.
- **`agent_config_busy`:** During `claude-code` workspace-trust preparation, a `claude` process is still running under the agent user (or `/proc` cannot be inspected to verify Claude Code is idle). Wait for active Claude Code sessions under the agent user to exit (or check `/proc` readability) and launch again to retry.
- **Supervisor launch with Claude Code:** the Supervisor page says "Claude Code agents are running on this factory. Stop them, or launch the Supervisor with Codex." The launch prepares workspace trust for the Supervisor's checkout in the same way, so it is refused with `agent_config_busy` while any Claude Code team member runs under the agent user. The reverse also applies: a running Claude Code Supervisor makes the next team launch with a Claude Code member fail with `agent_config_busy`. Stop the Claude Code agents, or launch the Supervisor with Codex. The busy check does not apply to Codex. The API answers `409` with `detail` `supervisor_launch_failed` and `failure_code` `supervisor_trust_busy`, and the controller log has a `Supervisor launch failed` warning with `step=trust` and `code=agent_config_busy`.

## Harnesses and Agent Mail

### Stale `deck_*` Mail tools or incomplete provider upgrade

- **Symptom:** Agents report missing `deck_*` tools, or `GET /api/v1/agent-mail/install/status` shows `incomplete` or `needs_attention`.
- **Cause:** v4.0.0 renamed all Agent Mail tools to `synth_city_*` under the `albiex-synth-city-mail` MCP server with no aliases, or an automatic provider upgrade could not verify a hand-edited config.
- **Fix:**
  1. Inspect `GET /api/v1/agent-mail/install/status` (with an admin session or the emergency key) and `~/.albiex-synth-city/provider-upgrade-status.json`.
  2. Resolve the state reported for the provider:
     - **`incomplete`:** Fix the transient condition named in `stage` (such as a missing provider CLI or unwritable config directory) and **restart Synth City** so startup `upgrade_providers()` retries and verifies the upgrade (the UI hides **Set up** and the install API refuses changes while an upgrade is blocked).
     - **`needs_attention`:** Inspect `~/.albiex-synth-city/provider-upgrade-status.json` and the provider's config file to resolve the unrecognized or conflicting entry manually, then restart Synth City.
     - **No blocked provider upgrade (missing or partial install):** Open **Harnesses → `<harness>` → Set up** in the UI and re-run Mail setup for that provider.
  3. Update any custom charters, skills, or scripts referencing `deck_*` tools or `X-Deck-*` headers, then relaunch affected agent sessions.

### `401 session_token_invalid`, `session_token_closed` or `session_token_stale` on an admin or Director action

- **Cause:** The request also carried an `X-Synth-City-Session-Token` that is unknown, closed or stale. A person's write with such a token is refused, even when the key or the user session is valid.
- **Fix:** Send the request without that header. Agents reconnect Mail to get a current token.

### `401 session_token_stale`, or an agent cannot register

- **Cause:** The agent's `tmux` pane exited or restarted after registration, the agent was not launched from a team (`409 bind_unverifiable` or `bind_pending`), or Synth City is running on macOS, where Linux `/proc/net/tcp` and `/proc/<pid>/stat` do not exist.
- **Fix:**
  - On Linux or WSL, launch the agent again from its team.
  - On macOS, agents cannot register, so Agent Mail and Teams do not work. See [Supported platforms](/guide/installation#supported-platforms).

### `opencode_version_unsupported` (`OpenCode 2 or later is required`)

- **Cause:** Synth City requires OpenCode CLI **2.x+** and verifies the exact `opencode` binary on the backend's `PATH` (`opencode --version`) plus the executable identity of the running pane process. OpenCode 1.x, unreadable version output, or a wrapper executing a different binary fails closed.
- **Fix:** Install OpenCode 2 or later so `which opencode` in the backend environment resolves to it, confirm `opencode --version` prints a `2.x` version, and launch OpenCode panes using that same binary.

### Pi extension not ready, or `oh-my-pi` real-provider launch blocked

- **Pi (`pi-cli`):** Run `npm ci` inside `integrations/pi-agent-mail`, confirm Node.js `22.19.0+` and Pi `0.87.1`, and re-check **Harnesses → Pi**.
- **oh-my-pi (`omp-cli`):** Real-provider launches are intentionally blocked. `oh-my-pi` is restricted to isolated loopback-stub test trials (`kitstub/stub`) via the [Isolated Runtime Kit](/guide/isolated-runtime-kit#oh-my-pi).

### A chat message gets no answer {#chat-no-answer}

Read the notice that you got: [Message states](/features/supervisor-chat#message-states) says what to do for each one. With no notice, check the **Channels** card on **Installation → Checks**, then look at the Supervisor's terminal.

### `The old Supervisor may still run` (`supervisor_end_unproven`) {#stale-supervisor-process}

- **Cause:** A Supervisor shows as failed or lost while its old process still runs. The factory refuses a restart or a new launch until it can verify that the process ended. The web page has no control that stops that process.
- **Fix (factory admin, on the factory's computer):**
  1. As the account that runs the Supervisor tmux server, list its panes. The socket is the one that your tmux wrapper selects, normally `tmux-supervisor.sock` beside the agents' `tmux.sock` (see [Installation](/guide/installation#keep-managed-supervisors-running-across-controller-restarts)). On a quick start installation it is `~/.albiex-synth-city/tmux-<key>/supervisor.sock`.

     ```bash
     tmux -S <supervisor socket> list-panes -a -F '#{session_name} #{pane_pid}'
     ```

  2. Find the session of that Supervisor. Its name is `synth-supervisor-<actor id>-<session id>`. To check it, open it read-only: `tmux -S <supervisor socket> attach -r -t '=<name>'`. If you are not sure, stop nothing.
  3. End that one session: `tmux -S <supervisor socket> kill-session -t '=<name>'`. Never end the tmux server, and never stop processes by their name.
  4. Check that the process is gone with `ps -p <pane pid>`. If it still runs, stop that process ID only.
  5. Launch or restart the Supervisor again. If the factory still refuses, check that `permissions.tmux_socket_reachable` passes on **Installation → Checks**.

### A Supervisor is refused because of tmux {#supervisor-tmux}

- **`supervisor_tmux_wrapper_missing`:** The `tmux` on the controller's `PATH` does not know the Supervisor server. A Dedicated installation never uses another server: put its tmux wrapper first on the controller's `PATH`. Synth City also refuses when it cannot read `layout.toml`; `bash scripts/synth-city doctor` then names the problem.
- **`supervisor_tmux_unavailable`:** tmux did not answer in time, or not clearly. Launch again. If it stays on a quick start installation, check that `tmux` is installed and that `~/.albiex-synth-city/tmux-<key>` is a real folder of your user with mode `0700`. A very long home path also stops it: the path of the socket can have 107 bytes.

## Autonomous dispatch, workspaces, and rate limits

### `github_rate_limited` in `/api/v1/health` or work-item notes

- **Cause:** GitHub API requests hit the primary or secondary rate limit.
- **Fix:** Check `GET /api/v1/health` (signed in, or with the emergency key) for `github_rate_limit.remaining` and `github_rate_limit.retry_at`. Polling resumes automatically after `retry_at`. If rate limiting recurs, increase `GITHUB_DISPATCH_INTERVAL_SECONDS` (default `60`) or switch from a shared PAT to a dedicated GitHub App (`GITHUB_APP_ID` + `GITHUB_APP_PRIVATE_KEY_PATH`).

### Dispatch halted with `hold`, `recovery_only`, or `hold_unavailable`

- **Cause:**
  - `hold`: a path configured in `GITHUB_COORDINATION_HOLD_PATHS` currently exists on disk (even a dangling symlink counts as a hold marker).
  - `recovery_only`: `GITHUB_RECOVERY_ONLY_ATTEMPT` is set to a valid recovery target in `backend/.env`, restricting dispatch to that single preserved recovery attempt.
  - `hold_unavailable`: `GITHUB_COORDINATION_HOLD_PATHS` contains a relative or unreadable path, or `GITHUB_RECOVERY_ONLY_ATTEMPT` is malformed.
- **Fix:** Remove the external hold marker file when safe, fix any relative or unreadable entries in `GITHUB_COORDINATION_HOLD_PATHS`, and clear or correct `GITHUB_RECOVERY_ONLY_ATTEMPT` once recovery finishes.

### Dispatch will not launch new work because of low memory

- **Cause:** Host available memory is below the memory limit: **Free memory critical (MiB)** on **Host limits**, else `GITHUB_MIN_AVAILABLE_MEMORY_MB` (default `3000` MiB).
- **Fix:** Free host memory (stop idle panes or services), or change the limit for your host size. An admin can also [start new work anyway](/guide/host-monitoring#start-new-work-anyway).

A disk can also hold new work. See [Host monitoring](/guide/host-monitoring#levels-and-limits).

### A dispatch workspace stays leased (`stuck workspace`)

- **Cause:** A work item ended abnormally or a pane exited while holding a dispatch workspace lease (the automatic stale-lease backstop `GITHUB_STALE_LEASE_BACKSTOP_SECONDS` defaults to 6 hours).
- **Fix:**
  - Inspect the workspace under **Repositories → `<scope>`** (an admin or the emergency key reads the full workspace status, an active Director of the scope's team reads a limited view without workspace paths, and release requires a Director of the scope's team, or the emergency key).
  - Operator release: `POST /api/v1/agent-teams/github-scopes/{scope_id}/workspaces/{workspace_id}/force-release` (send `{"force": true, "expected_leased_at": "...", "reason": "..."}` using `expected_leased_at` from the workspace record, with a Team Director's session or `X-Synth-City-Operator-Token`).
  - Leader recovery release: `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace` (from the current Leader's session).

## Operations findings, SQLite locks, and load shedding

### `/api/v1/health` reports `health: "degraded"`

Query `GET /api/v1/health/findings` to see open findings first, followed by recently resolved ones. `/api/v1/health` and `/api/v1/health/findings` need a signed-in user (`X-Synth-City-User-Session`) or the emergency key (`X-Synth-City-Operator-Token`). The public `GET /health` returns only `{"status": "running"}` for liveness.

| Reason code | Trigger | What to check |
|---|---|---|
| `verifying_after_merge` | A work item is still `verifying` 15+ minutes after GitHub reports its PR merged | Check dispatch scheduler logs, GitHub token access, and the work item's PR state in **Work** |
| `item_skipped` | Verification skipped the same work item on 5 consecutive polls | Inspect the work item detail and backend logs for transient check or workspace errors |
| `admission_missing` | A labeled ready issue had no work item for 3 consecutive polls | Check repository scope labels, issue admission filters, and `GET /api/v1/factory/repositories/{scope_id}` |
| `poll_rolled_back` | A repository poll raised an exception and rolled back its uncommitted writes | Check backend logs for the repo name and failing stage; resolves automatically on the next clean poll |
| `dispatch_round_overdue` | No poll of a repository has ended for three poll intervals | Usually nothing: a poll that hangs is stopped after 30 minutes (or 15 intervals), and the backend log then names its stage. A long poll, for example with many workspaces to prepare, can open it too. If it stays open longer, restart the backend and report the stage |
| `team_summary_overload` | 10+ timeouts or busy refusals on `/agent-teams` summary reads within 5 minutes | Reduce polling concurrency or inspect DB lock contention; activates `FACTORY_READ_OVERLOAD_FACTOR` until a 10-minute clean recovery window elapses |
| `campaign_finish_poll_failed` | The background campaign-finish poller failed a tick | Check backend logs; clears on the next clean tick |
| `github_rate_limited` | GitHub API quota temporarily exhausted | Check `github_rate_limit.retry_at` on `/api/v1/health` |
| `findings_unreadable` | Operations findings table could not be queried (schema damage or DB lock) | Check `backend/synth_city.db` integrity and SQLite lock status immediately |
| `database_writes_blocked` | No write to the SQLite database has worked for 60 seconds | Usually nothing: the controller tries to free its own lock, once every 10 seconds. It closes forgotten connections and its own write transactions that are older than 60 seconds, and the work in them fails. If the reason stays, another program holds the lock, or the database cannot be opened or only be read. The backend log has the SQLite name of the error after `database_writes_blocked`. A full disk does not show here: see the disk levels of the host |

### `503 {"detail": "database_busy"}` with `Retry-After: 1`

- **Cause:** A SQLite write lock outlasted the 15-second `busy_timeout` (`backend/app/main.py` converts SQLite busy/locked `OperationalError` into a retryable `503`).
- **Fix:**
  1. Retry after the `Retry-After` delay.
  2. Check whether an external `sqlite3` CLI session, backup copy, or second Synth City process is holding a lock against `backend/synth_city.db`.
  3. Confirm only one backend instance is running against that database file.

### `429 read_budget_exceeded` or `429 read_pool_busy`

- **Cause:** A client exceeded the process-local admission budget or concurrency limit on shared Factory read projections (tightened by `FACTORY_READ_OVERLOAD_FACTOR` whenever `team_summary_overload` is open).
- **Fix:** Respect the `Retry-After` header, send `If-None-Match` with the previous response's `ETag` (`304 Not Modified`), check `read_admission` on `GET /api/v1/health`, and tune `FACTORY_READ_*` in `backend/.env` only if legitimate traffic requires higher concurrency.

### Diagnosing controller memory growth

1. Enable opt-in memory sampling in `backend/.env`:

   ```ini
   MEMORY_DIAGNOSTICS_ENABLED=true
   MEMORY_DIAGNOSTICS_INTERVAL_SECONDS=300
   ```

2. Restart the backend. Samples are appended as NDJSON to `~/.albiex-synth-city/memory-diagnostics.jsonl` (capped at 1 MiB per file with one rotated backup `memory-diagnostics.jsonl.1`, up to 2 MiB total; recording RSS, cgroup current/peak memory, and the top 20 `tracemalloc` allocation diffs).
3. Fetch the log with a signed-in admin session or the emergency key:

   ```bash
   curl -fsS -H "X-Synth-City-Operator-Token: $OPERATOR_TOKEN" \
     http://127.0.0.1:8000/api/v1/health/memory-diagnostics
   ```

4. Disable `MEMORY_DIAGNOSTICS_ENABLED` once diagnosis is complete to avoid `tracemalloc` overhead.

## See also

- [Installation](/guide/installation)
- [Installation health](/guide/installation-health)
- [Users and team Directors](/guide/users-and-team-directors)
- [Environment variables and configuration](/reference/environment-variables)
- [Security model](/guide/security)
- [Upgrades and factory backups](/guide/upgrades-and-backups)
- [System, Health & Harness Scope API](/api/system)
