# API Overview

Albiex Synth City exposes a RESTful API under `/api/v1/`. The frontend communicates with the backend entirely through this API.

## Base URL

```text
http://localhost:8000/api/v1
```

In development, the Vite dev server proxies `/api` requests from port 5173 to the backend at port 8000.

## Authentication and Headers

Authentication is endpoint-specific. Every API route needs a credential, except the public ones below. Protected actions use the relevant user, Agent Mail, external actor, or ticket authority and enforce their own state and subject checks. See the [v4.5 API authority inventory](/api/v4.5-authority) for the required authority by method and path.

| Header | Purpose |
|--------|---------|
| `X-Synth-City-User-Session` | Signed-in factory user session, from GitHub or from the factory's own computer. See [Users and team Directors](/guide/users-and-team-directors) |
| `X-Synth-City-Operator-Token` | Emergency key: the optional `OPERATOR_TOKEN` in `backend/.env`. It acts as the bootstrap admin |
| `X-Synth-City-Session-Token` | Per-session Agent Mail capability token minted on `POST /api/v1/agent-mail/agent/register` |
| `Authorization: Bearer <token>` | External local actor bearer token for `/api/v1/external/agent-mail/*` |
| `X-Synth-City-Terminal-Token` | Single-use 30-second attachment token from `GET /api/v1/agent-bridge/token?target=...&purpose=attachment` |
| `X-Harness-Scope-User` | Optional OS user name (`controller` user or configured `HARNESS_AGENT_USER`) on harness-scoped routers (`SCOPED` / `SCOPED_ROUTE_GUARD`); defaults to `HARNESS_AGENT_USER` when set, otherwise the controller user |

### Authentication rules

A request without a credential gets `401 signin_required`. The [API authority inventory](/api/v4.5-authority) lists the rule for each route. An action eligibility observation in a read response never authenticates its viewer.

1. **Public:** `GET /health`, `GET /api/v1/auth/status`, the entry points of sign-in and the MCP OAuth callback need no credential. Native hooks and Agent Mail registration have no user credential either; they check the agent's pane.
2. **User:** any signed-in user. Most reads are here. Shared Factory reads keep a short cache for each kind of caller and support `ETag` / `If-None-Match` (`304 Not Modified`).
3. **Admin:** a signed-in admin or the emergency key.
4. **Team Director:** a Director assigned to the target team, or the emergency key. Some routes need the exact confirmation text in `"confirm"` and otherwise return `400 director_confirmation_required`.
5. **Settings authority:** a signed-in admin or the emergency key, for writes to harness settings. Many of these routes also apply `X-Harness-Scope-User`.
6. **File contents:** `GET /api/v1/config/raw`, `/codex-config/file`, `/codex-config/raw`, `/memory/file` and `/memory/imports` are Admin reads with a path allowlist (`403 path_not_allowed` for Claude and Memory files, `400` for Codex files). Project routes in Memory, Commands and Backup plan/restore accept only registered folders (`403 project_not_registered`).
7. **Mail agent:** a current Agent Mail session in `X-Synth-City-Session-Token`, for Mail writes and the workflow routes of work items. An agent always needs its token.
8. **External actors and terminals:** operational `/api/v1/external/agent-mail/*` routes need `Authorization: Bearer <token>`. A live terminal needs a single-use 30-second token in `Sec-WebSocket-Protocol: deck-terminal.{token}`, with a same-origin check when `Origin` is present.

Two rules apply across these groups:

- A person's action that also carries a current Agent Mail session is refused with `403 director_action_not_via_mail`, even with a valid key. Routes that admit an eligible Mail session keep that path, for example a current MCP session that pastes into its own live pane.
- A person's write that carries an unknown, closed or stale Mail token is refused with `401 session_token_invalid`, `session_token_closed` or `session_token_stale`, even with a valid key or session. The credential of the person is checked first and keeps its own refusal. Reads are not affected.

The emergency key is optional. A request that sends a key gets `503 operator_token_unconfigured` when the factory has none, and `401 operator_token_invalid` when the key is wrong.

## Request/Response Format

Most request and response bodies use JSON (`Content-Type: application/json`). Exceptions include:

- **Multipart form uploads:** `POST /api/v1/agent-bridge/sessions/{target}/attachments` (`multipart/form-data`)
- **Binary ZIP downloads:** `GET /api/v1/backup/{backup_id}/download` (`application/zip`)
- **CSV exports:** `GET /api/v1/usage/export?format=csv` (`text/csv`)
- **HTML OAuth callback:** `GET /api/v1/mcp/auth/callback` (`text/html`)
- **NDJSON diagnostics:** `GET /api/v1/health/memory-diagnostics` (`application/x-ndjson`)
- **Query-parameter text upload:** `POST /api/v1/statusline/script?script_content=...`

## UTC timestamps

UTC means Coordinated Universal Time. Response datetimes identify UTC with `Z` or `+00:00`.
A naive datetime has no timezone. JSON serialization treats a naive server datetime as UTC.
Serialization converts an aware datetime to the same instant in UTC. Stored values and Python model values stay unchanged.

Declared legacy timestamp strings also identify UTC in JSON. User text and other strings stay unchanged.
Backup archive manifests keep their storage serializer. The API formats a copy of a manifest.
Stored progress snapshots also keep their serializer. The progress API formats a copied observation.

Use the response timestamp unchanged for confirmation.
`AgentTeamLeaderUpdateRequest.expected_updated_at` and `GithubWorkspaceForceReleaseRequest.expected_leased_at` decode aware input into the existing naive UTC form.
Naive input stays unchanged. Database predicates, lease token checks, and authority rules stay unchanged.

## Common Query Parameters

| Parameter | Type | Description |
|-----------|------|-------------|
| `project_path` | string | Optional (required on some endpoints such as `/api/v1/memory/auto-memory`). Project directory path for project-scoped resources. Must be a registered project where `registered_project` is enforced. |
| `scope` | string | `user`, `project`, `local`, `user_local`, `plugin`, or `managed` — depends on the endpoint. |

## Error Handling

| Status | Meaning |
|--------|---------|
| `200` | Success |
| `201` | Resource created |
| `204` | Deleted (no content) |
| `304` | Not modified (unchanged `ETag` on `If-None-Match`) |
| `400` | Bad request, invalid scope/user, missing confirmation (`director_confirmation_required`), or business validation error |
| `401` | Missing or invalid credential (`operator_token_required`, `operator_token_invalid`, `session_token_required`, `session_token_invalid`, `session_token_closed`, `session_token_stale`, invalid bearer/terminal token) |
| `403` | Forbidden (`director_action_not_via_mail`, `path_not_allowed`, `project_not_registered`, `current_leader_required`, `operator_spawn_override_required`, or unreadable harness scope home) |
| `404` | Resource not found |
| `409` | State, revision, lease, replay, or plan conflict |
| `422` | Request schema, query filter, or cursor validation error |
| `429` | Rate limit or admission limit exceeded on shared read projections |
| `500` | Server or projection error |
| `502` | Upstream notice or gateway failure (for example, `recovery_notice_failed`) |
| `503` | Service or prerequisite unavailable (for example, `operator_token_unconfigured` or missing scope user) |

Error responses return JSON with a `detail` field (either a string/error code or a structured object such as `{"code": "...", "message": "..."}`):

```json
{
  "detail": "Resource not found"
}
```

Provider-aware endpoints may also map failures into normalized states such as unsupported capability, missing binary, unavailable CLI command, CLI failure, parse failure, or validation failure. Sensitive CLI stdout/stderr and raw provider payloads are redacted or omitted before they are returned.

See the [v4.5 refusal reference](/reference/v4.5-refusals) for the status, trigger, and next step for a refusal.

### Factory read errors

Factory reads return `detail: {code, message}` for invalid filters/cursors (422), absent selected resources (404) and projection failures (500). Preserve both fields. Existing protected routes retain their string or structured detail codes and 401/403/409 results; their endpoint-specific contracts still apply. See [Factory API](/api/factory) for codes and examples.

## API Documentation

FastAPI generates interactive API docs at:

- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`

## Route Modules

| Module | Prefix | Description |
|--------|--------|-------------|
| [System & Health](/api/system) | `/health`, `/api/v1/health`, `/status`, `/harness-scope` | Liveness, operational findings, memory diagnostics, header status, and multi-user harness scope discovery |
| [Factory](/api/factory) | `/factory` | Observational work counts/details, milestone states, repository scope intake, campaign views, delivery metrics, protected audit events/context keys, protected review declarations, and protected setup preflight |
| [Campaigns](/api/campaigns) | `/agent-teams` | Campaign start/finish lifecycle, freeze and snapshot recompute, pace summaries, Director asks and lessons, and campaign design review verdicts |
| [Projects](/api/projects) | `/projects` | Tracked project registration, home-directory discovery/browsing, active project switching, and merged project config |
| [Config](/api/config) | `/config` and `/codex-config` | Configuration management |
| [Providers](/api/providers) | `/providers` | Provider metadata, status, diagnostics, and inventory |
| [MCP Servers](/api/mcp) | `/mcp` | MCP server management |
| [Commands](/api/commands) | `/commands` | Slash commands |
| [Plugins](/api/plugins) | `/plugins` | Plugin management |
| [Hooks](/api/hooks) | `/hooks` | Event hooks |
| [Permissions](/api/permissions) | `/permissions` | Access control rules |
| [Agents](/api/agents) | `/agents` | Agents and skills |
| [Sessions](/api/sessions) | `/sessions` | Session transcripts |
| [Context](/api/context) | `/context` | Context window analysis |
| [Plans](/api/plans) | `/plans` | Implementation plans |
| [Output Styles](/api/output-styles) | `/output-styles` | Response formatting |
| [Status Line](/api/statusline) | `/statusline` | Terminal status bar |
| [Agent Bridge](/api/agent-bridge) | `/agent-bridge` | Provider-aware live terminal monitoring and image attachments |
| [Agent Mail](/api/agent-mail) | `/agent-mail` and `/external/agent-mail` | Local agent mailbox coordination and external same-machine orchestration |
| [Agent Teams](/api/agent-teams) | `/agent-teams` | Saved agent rosters, launch planning, work-item revisions/reviews/recovery, delivery policy, and maintenance |
| [CC Bridge](/api/cc-bridge) | `/cc-bridge` | Legacy Claude Code terminal monitoring route |
| [Usage](/api/usage) | `/usage` | Token usage tracking |
| [Memory](/api/memory) | `/memory` | Memory hierarchy |
| [Backup](/api/backup) | `/backup` | Configuration backups |
