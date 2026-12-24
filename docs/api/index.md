# API Overview

Albiex Synth City exposes a RESTful API under `/api/v1/`. The frontend communicates with the backend entirely through this API.

## Base URL

```text
http://localhost:8000/api/v1
```

In development, the Vite dev server proxies `/api` requests from port 5173 to the backend at port 8000.

## Authentication and Headers

Authentication is endpoint-specific. When GitHub sign-in is configured, versioned Factory observations require user read authority. Protected actions use the relevant user, Agent Mail, external actor, or ticket authority and enforce their own state and subject checks. See the [v4.5 API authority inventory](/api/v4.5-authority) for the required authority by method and path.

| Header | Purpose |
|--------|---------|
| `X-Synth-City-User-Session` | Signed-in factory user session (sign-in on). See [Users and team Directors](/guide/users-and-team-directors) |
| `X-Synth-City-Operator-Token` | Director key matching `OPERATOR_TOKEN` in `backend/.env`. With sign-in on it is the emergency key and acts as the bootstrap admin |
| `X-Synth-City-Session-Token` | Per-session Agent Mail capability token minted on `POST /api/v1/agent-mail/agent/register` |
| `Authorization: Bearer <token>` | External local actor bearer token for `/api/v1/external/agent-mail/*` |
| `X-Synth-City-Terminal-Token` | Single-use 30-second attachment token from `GET /api/v1/agent-bridge/token?target=...&purpose=attachment` |
| `X-Harness-Scope-User` | Optional OS user name (`controller` user or configured `HARNESS_AGENT_USER`) on harness-scoped routers (`SCOPED` / `SCOPED_ROUTE_GUARD`); defaults to `HARNESS_AGENT_USER` when set, otherwise the controller user |

### Authentication regimes with sign-in off

With sign-in off (the default), the server enforces the seven regimes below, unchanged from v4.4.4 except for two cases. An unusable Mail token refuses a person's write, as described below. Also, actions that go through the route-authority check (Admin, Team Director and User actions, and Settings authority writes when a key is configured) refuse a request that carries a current Agent Mail session with `403 director_action_not_via_mail`, even with a valid operator key. Routes that keep a direct operator-key check, such as `GET /api/v1/health/memory-diagnostics`, are not affected. Routes whose authority admits an eligible Mail session keep that path, for example a current MCP session pasting into its own live pane. With sign-in on, reads require a signed-in user, the Director key acts as the bootstrap admin, and each route's authority is listed in the [v4.5 API authority inventory](/api/v4.5-authority). An action eligibility observation in a read response never authenticates its viewer.

In both modes, a person's write that also carries an unknown, closed or stale Mail token is refused with `401 session_token_invalid`, `session_token_closed` or `session_token_stale`, even with a valid key or session. This applies to the routes with the route-authority check, including Settings writes on a factory without a key. The credential of the person is checked first and keeps its own refusal. Reads are not affected.

1. **Public observational reads:** Safe Factory GET routes (`/api/v1/factory/overview`, `/work-items`, `/work-items/{item_id}`, `/repositories`, `/repositories/{scope_id}`, `/campaigns`, `/campaigns/{id}/health`, `/campaigns/{id}/snapshot`, `/campaigns/{id}/bottlenecks`, `/milestone-states`, `/metrics`), read-only team/preset views, and read-only harness/session/usage/plan/context views require no credential. Shared Factory read projections partition their short process-local cache by verified caller visibility (`operator`, `member`, or `public`) and support `ETag` / `If-None-Match` (`304 Not Modified`).
2. **Strict Operator token (`require_operator`):** Always requires `X-Synth-City-Operator-Token`. Returns `503 operator_token_unconfigured` if `OPERATOR_TOKEN` is unset in `backend/.env`, and `401 operator_token_required` / `operator_token_invalid` if missing or wrong. In v4.5 this check takes two forms with the same key responses. A **direct operator check** stays on a route's own dependency, mostly key-protected reads such as `GET /api/v1/health/memory-diagnostics`; a current Mail session does not change its answer. **Resolver-backed Admin actions** go through the route-authority check, for example `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/finalize-merged`; they also refuse a request that carries a current Mail session with `403 director_action_not_via_mail`, even with a valid key. The v4.5 inventory lists both as **Admin**: with sign-in on, a signed-in admin or the emergency key satisfies them.
3. **Director action (`require_director_action`):** Requires `require_operator` **and** a direct access path (UI or operator API). Any request carrying a current Mail session is refused with `403 director_action_not_via_mail` (even without an operator token) and audited with `via = mail_tool`. Routes with typed confirmation also require the exact confirmation string in `"confirm"` (returning `400 director_confirmation_required` if missing or wrong). The v4.5 inventory lists these routes as **Team Director** or **Admin**: with sign-in on, a Director assigned to the target team (or an admin, for Admin routes) or the emergency key satisfies them, and the Mail refusal and typed confirmation still apply.
4. **Harness settings writes (`ROUTE_GUARD` / `SCOPED_ROUTE_GUARD`):** When `OPERATOR_TOKEN` is configured in `backend/.env`, every non-read method (`POST`, `PUT`, `PATCH`, `DELETE`) requires `X-Synth-City-Operator-Token`; reads stay open. On a single-user install without `OPERATOR_TOKEN`, writes continue to work locally. `SCOPED_ROUTE_GUARD` routers also apply `X-Harness-Scope-User`. The v4.5 inventory calls this **Settings authority**: with sign-in on and a configured key, a signed-in admin or the emergency key satisfies it. When a key is configured, a write that carries a current Agent Mail session is refused with `403 director_action_not_via_mail`, even with a valid key. The same refusal applies to the resolver-backed Admin actions in regime 2.
5. **File-content reads (`require_operator_for_file_access`) & `registered_project`:** Routes returning arbitrary allowlisted file contents (`GET /api/v1/config/raw`, `GET /api/v1/codex-config/file`, `GET /api/v1/codex-config/raw`, `GET /api/v1/memory/file`, `GET /api/v1/memory/imports`) require `X-Synth-City-Operator-Token` on **reads as well as writes** whenever `OPERATOR_TOKEN` is configured, and enforce path allowlists (`403 path_not_allowed` on Claude/Memory raw reads; `400` on disallowed Codex raw paths). The v4.5 inventory lists these reads as **Admin**: with sign-in on, a signed-in admin can read them without the key. Project-scoped routes in Memory, Commands, and Backup plan/restore also enforce `registered_project` (`403 project_not_registered` for unregistered folders).
6. **Agent Mail sessions (`require_mail_session`, `mail_read_session`, `require_mail_session_or_operator`):** Agent Mail writes and `/agent-teams/github-work-items/*` workflow/recovery routes authenticate via `X-Synth-City-Session-Token`. Routes using `require_mail_session_or_operator` check a non-empty session token first (even if both headers are sent), then fall back to `require_operator`. By contrast, `mail_read_session` validates `X-Synth-City-Operator-Token` first when supplied (and permits unauthenticated reads when `OPERATOR_TOKEN` is unset or `mail_capability_tokens_required=false`), while `POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check` refuses requests sending both headers with `400 wake_principal_ambiguous`. The v4.5 inventory calls these holders **Mail agent**, **Mail agent or Team Director** and **User or eligible agent**.
7. **External actors & terminal/attachment tokens:** `/api/v1/external/agent-mail/*` operational routes require `Authorization: Bearer <token>` (actor creation is **Settings authority** from a loopback client, or a signed-in user provisioning their own browser tab with sign-in on; listing, revoke, rotate and restore are **Admin**). Live terminal WebSockets require a single-use 30-second token sent via `Sec-WebSocket-Protocol: deck-terminal.{token}` (with same-origin checks when `Origin` is present).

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
