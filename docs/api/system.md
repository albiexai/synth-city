# System, Health & Harness Scope API

Liveness probes, operational self-diagnostics, system header status, and multi-user harness scope discovery.

## Health Endpoints

### Root Liveness and Health

```http
GET /health
```

Everyone can read it, without signing in. It is outside `/api/v1`. Deploy tooling and local scripts check `"status": "running"`.

```json
{
  "status": "running"
}
```

- It says nothing else. Name, version, read admission and health reasons are in `GET /api/v1/health`, which requires a signed-in user. Signed-in clients read the controller version from `controller_version` in [`GET /api/v1/auth/me`](#signed-in-identity).
- When running an isolated test instance (`TEST_INSTANCE=true`), the response also includes `test_instance: {"root": "...", "token": "..."}`.

### API v1 Health

```http
GET /api/v1/health
```

Requires a signed-in user. Always returns `status: "ok"` alongside the operational health summary. The `version` value below is illustrative; the response shows the configured `app_version` setting.

```json
{
  "status": "ok",
  "health": "ok",
  "reasons": [],
  "open_findings": 0,
  "name": "Albiex Synth City",
  "version": "4.7.0",
  "read_admission": {
    "max_concurrent": 3,
    "requests_per_second": 4.0,
    "burst": 24,
    "retry_after_seconds": 1,
    "overloaded": false
  }
}
```

When operational findings are open, cannot be read (`findings_unreadable`), or GitHub polling quota is degraded, `health` becomes `"degraded"`, `reasons` lists the sorted reason codes, and `github_rate_limit` is included when rate-limit telemetry is present. File-backed installation checks can add `installation_check_failed` and `installation_checks_unknown` (see [Installation health](/guide/installation-health)). `database_writes_blocked` means that no write has worked for 60 seconds (see [Troubleshooting](/guide/troubleshooting)).

`read_admission` reports current heavy-read admission limits (`overloaded` becomes `true` when `team_summary_overload` is open, scaling `requests_per_second` and `burst` by `FACTORY_READ_OVERLOAD_FACTOR`).

### Signed-in identity

```http
GET /api/v1/auth/me
```

Returns the signed-in caller and this factory. It refuses an anonymous caller with `401 signin_required`. The response is sent with `Cache-Control: no-store`.

```json
{
  "user_id": 7,
  "github_login": "example-member",
  "display_name": "Example Member",
  "role": "member",
  "credential": "session",
  "directed_preset_ids": [3],
  "github_avatar_url": "https://avatars.githubusercontent.com/u/7",
  "instance_id": "1f0c6a52-6d0e-4f7a-9a53-2b8c1e4d5f60",
  "factory_name": null,
  "controller_version": "4.7.0",
  "supervisor_control": false,
  "sign_in_method": "github"
}
```

- `role` is `admin` and `directed_preset_ids` is `"all"` when the caller uses the emergency key (`credential: "emergency_key"`).
- `instance_id` is this factory's stable ID, also shown by the public `GET /api/v1/auth/status`. `factory_name` is the configured `SYNTH_CITY_INSTANCE_NAME`, or `null`.
- `controller_version` is the configured `app_version` setting as-is, which matches the repository `VERSION` file. There is no separate development value. Clients compare it with their own version; the public `/health` leaves it out.
- `supervisor_control` is `true` only for a phone session whose owner allowed control of their own Supervisor at sign-in.
- `sign_in_method` is `github` or `local`. The emergency key has no such field.

### Operations Findings

```http
GET /api/v1/health/findings?limit=50
```

Read-only detail behind the health reason codes for any signed-in user. `limit` accepts `1` to `200` (default `50`). Open findings appear first (newest first), followed by the most recently resolved findings. Findings contain identifiers and counts only — never prompts, tokens, or raw error text.

Returns:

```json
{
  "health": "ok",
  "reasons": [],
  "open_findings": 0,
  "github_rate_limit": null,
  "findings": []
}
```

Built-in detector `kind` values:
- `verifying_after_merge` — work item still `verifying` 15+ minutes after GitHub reported its PR merged
- `item_skipped` — verification skipped the same work item for 5 consecutive polls
- `admission_missing` — labeled ready issue had no work item for 3 consecutive polls
- `poll_rolled_back` — repository poll rolled back
- `dispatch_round_overdue` — no poll of a repository has ended for three poll intervals
- `team_summary_overload` — 10+ timeouts or busy refusals on `/agent-teams` summary reads within 5 minutes
- `campaign_finish_poll_failed` — campaign finish background poll failed

### Memory Diagnostics Log

```http
GET /api/v1/health/memory-diagnostics
X-Synth-City-Operator-Token: <operator_token>
```

Diagnostic stream for a signed-in admin or the emergency key, returning newline-delimited JSON (`Content-Type: application/x-ndjson`, `Cache-Control: no-store`) of recorded process memory diagnostic samples when `MEMORY_DIAGNOSTICS_ENABLED=true`. Without a credential it returns `401 signin_required`. A request that sends a key gets `401 operator_token_invalid` if it is wrong, or `503 operator_token_unconfigured` if `OPERATOR_TOKEN` is unset.

## System Status

### Get System Status

```http
GET /api/v1/status
```

Read endpoint used by the UI header indicators. It requires a signed-in user. Returns `SystemStatusResponse`:

- `claude_code_version`: detected Claude Code CLI version (cached in-process for 5 minutes), or `null`
- `active_sessions`: integer counter (currently returns `0`; use [Agent Bridge](/api/agent-bridge) for live session counts)
- `providers`: map of all eight registered provider IDs (`claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli`, `antigravity-cli`, and `omp-cli` for isolated loopback-stub trials only) to their annotated status objects
- `instance`: runtime instance identity (`id`, `name`, `name_configured`, `hostname`, `short_hostname`, `accent`, `started_at`)
- `environment`: annotated runtime environment details and CLI warnings

## Harness Scope

### List Harness Scope Users

```http
GET /api/v1/harness-scope
```

Admin read endpoint returning the OS users whose global `~/.claude` directory can be viewed on Harness pages, plus which user is the default:

```json
{
  "users": [
    {
      "name": "agent",
      "is_controller": false,
      "is_default": true,
      "claude_dir": "/home/agent/.claude",
      "exists": true,
      "readable": true,
      "writable": false
    },
    {
      "name": "controller",
      "is_controller": true,
      "is_default": false,
      "claude_dir": "/home/controller/.claude",
      "exists": true,
      "readable": true,
      "writable": true
    }
  ],
  "default_user": "agent"
}
```

- Returns `503` if `HARNESS_AGENT_USER` is configured in `backend/.env` to a user account that cannot be resolved on the host.

### `X-Harness-Scope-User` Header Contract

Routers mounted with `SCOPED` (`sessions`, `context`, `plans`) or `SCOPED_ROUTE_GUARD` (`config`, `mcp`, `commands`, `plugins`, `hooks`, `permissions`, `agents`, `output-styles`, `usage`, `memory`) — plus `GET /api/v1/providers` and `GET /api/v1/providers/{provider_id}/status` — run `apply_harness_scope`:

- **Default:** Uses `HARNESS_AGENT_USER` when configured, otherwise the controller OS user.
- **Override:** Send `X-Harness-Scope-User: <username>` matching one of the users returned by `GET /api/v1/harness-scope`.
- **Errors:** Unknown user names return `400`; an unresolvable configured agent user returns `503`; a non-controller home directory that the controller process cannot read or write returns `403` naming the inaccessible path instead of `500`.
- **Unscoped routers:** `projects`, `backup`, `statusline`, `codex-config`, and other `providers/*` routes always operate in the controller user's home directory.

## Legacy CLI Router Note

The legacy `POST /api/v1/cli/execute` endpoint was removed; the internal `cli` router currently registers no HTTP endpoints.
