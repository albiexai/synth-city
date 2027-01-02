# Architecture

Albiex Synth City is a self-hosted software factory built around a Python backend, a React web UI, a Go terminal client and a read-only Android app. Every client talks only to `/api/v1` (including its WebSocket endpoints) on the controller.

## Overview

[![Albiex Synth City system overview: web UI, synth TUI and read-only Android app connecting over /api/v1 HTTP and WebSocket with no Albiex cloud relay to the Synth City controller, git workspaces, agent tmux server and separate Supervisor tmux server inside infrastructure you control, with GitHub API and provider CLI logins outside](/images/architecture/system-overview.svg)](/images/architecture/system-overview.svg)

All three clients (web UI, `synth` TUI and read-only Android app) talk directly to `/api/v1` (HTTP and WebSocket) on the controller with no Albiex cloud relay. Inside infrastructure you control, the FastAPI controller stores state in SQLite (`backend/synth_city.db`) and backups in `~/.albiex-synth-city/backups/`, manages leased git workspaces, and connects to the agent `tmux` server and a separate, fenced Supervisor `tmux` server; only GitHub API/git traffic and direct provider CLI logins cross outside that boundary.

## Clients

All three clients use the same `/api/v1` API with no separate backend service or cloud relay:

- **Web UI (`frontend/`):** React 19, Vite 8, TypeScript 6, Tailwind CSS 4, shadcn/ui (Radix UI), React Router 7, Recharts and xterm.js 6. In development, Vite proxies `/api` to `http://localhost:8000`; in production, FastAPI serves `frontend/dist` directly from the backend port.
- **Terminal client (`clients/synth/`):** Standalone Go 1.26+ binary (Bubble Tea v2, Lip Gloss v2, Glamour v2) providing a live workboard with item panes (Details, GitHub issue, PR diff and read-only Agent output), Teams, Campaigns, Overview and Supervisor screens, scriptable JSON subcommands, and live terminal attachment. Signs in with the GitHub device flow, or with a one-time code on the factory's computer, and remembers multiple factories.
- **Android app (`clients/mobile/`):** Flutter 3.38.5+ / Dart 3.10+ read-only app for Overview, Work, Teams, Campaigns and read-only live terminals. Connects over HTTPS to factories with GitHub sign-in, adds factories by QR code or address, and keeps one Keystore-encrypted read-only session per factory on unlocked Android 9+ devices.

## Sign-in and authority

[![Sign-in and authority in Albiex Synth City: every person signs in, with GitHub as an admin or member user, or with a one-time link or code on the factory's computer. Team Directors are assigned per team. The optional emergency key is audited. Browser tab, synth device (24 h cap) and read-only Android mobile sessions and the emergency key all pass through centralized route authority and read authority before reaching /api/v1](/images/architecture/authority.svg)](/images/architecture/authority.svg)

Every person signs in (see [Security model](/guide/security) and [Users and team Directors](/guide/users-and-team-directors)):

- **Ways to sign in:** a one-time link or code on the factory's computer, GitHub sign-in, or the emergency key. See [Signing in and access](/guide/security#signing-in-and-access).
- **Users and roles:** Admitted GitHub accounts are either **admin** (factory settings, users, interactive terminals) or **member** (factory reads, creating teams). A **team Director** is assigned per team and can operate that team. The bootstrap admin, last-admin and last-Director guards prevent lock-out.
- **Emergency key:** `OPERATOR_TOKEN` is optional. It is an audited key that acts as the bootstrap admin with Director authority on every team, for claiming or undoing the bootstrap admin and for GitHub outages.
- **Browser and device flows:** GitHub sign-in in the browser uses OAuth with PKCE and stores opaque sessions (`X-Synth-City-User-Session`) per tab in `sessionStorage` (default 12 hours idle, 7 days max). With **Keep me signed in on this computer**, all tabs share one [remembered session](/guide/security#signing-in-and-access). When `GITHUB_DEVICE_FLOW_ENABLED=true`, `synth` uses device sessions (capped at 24 hours) and the Android app requests read-only `mobile` sessions (GET, HEAD, sign-out and read-only/watch terminal tickets only; default 30 days max, 7 days idle).
- **Centralized guards:** `backend/app/api/v1/route_authority.py`, `read_authority.py` and `deps.py` enforce read and write authority once at router mount in `router.py`, separately from harness scope (`apply_harness_scope`).

## The factory loop

[![The Albiex Synth City factory loop: pending GitHub issue in scope dispatched to a builder for plan and build, verified with CI checks and exact-head review, gated by delivery policy, holds and daily merge budget into merged or completed states, with side exits for attention (escalated, failed), dispositions (waiting, split) and deferred (cancelled), and campaign snapshots and retrospectives reading from finished items](/images/architecture/factory-loop.svg)](/images/architecture/factory-loop.svg)

### Scopes, work items, dispatch and verification

A `TeamGithubScope` binds a team to a repository, label/branch rules and dispatch workspaces (`dispatch_workspace_provisioning.py`, `github_workspace_service.py`). The dispatch scheduler (`github_dispatch_scheduler.py`, `github_dispatch_service.py`) picks up ready issues and tracks each work item through its lifecycle (`work_item_states.py`): pending, active, review/verification, finished (`merged`, `completed`, `cancelled`), attention (`escalated`, `failed`), plus dispositions (`split`, `waiting`) and `deferred`.

The verification loop (`github_verification_service.py`, `github_ci_watch_service.py`, `github_check_observation.py`) observes open PR heads, required CI checks, general and security reviews, and waiting reasons.

### Auto-merge gates

Delivery policy (`factory_delivery_policy.py`) is stored per scope and snapshotted onto each attempt. Before merging, backend rules enforce exact-head review sign-off (`github_head_acceptance_service.py`), required CI checks, revision and effort caps, daily merge budgets, and review or first-plan path holds.

Every automatic merge records a `GithubMergeAttempt` row before calling GitHub (`github_merge_attempt_service.py`) so merged PRs classify cleanly as `automatic`, `outside` or `unknown`.

### Campaigns, snapshots and retrospectives

Campaign services (`backend/app/services/campaign_*` and `retro_*`) track milestone or label-scoped campaigns and produce deterministic snapshots (`campaign_snapshot_service.py`). A snapshot computes live and frozen counts, size-band lead times, stage breakdowns (`retro_stage_engine.py`), CI share (`retro_ci_status.py`), bottleneck diagnosis (`retro_bottleneck_service.py`, `retro_diagnosis_service.py`), and API-equivalent cost across readable Claude Code and Codex CLI rollout files (`campaign_cost_service.py`, `claude_cost_reader.py`, `codex_cost_reader.py`). Missing or unreadable history stays `unknown` with a reason, never zero.

## Agent Mail, Supervisors, Agent Bridge and two-user deployment

- **Agent Mail and external actors (`agent_mail_service.py`, `external_agent_mail_service.py`):** SQLite-backed team messaging for plans, clarifications, handovers and check-ins. Slot-bound agents authenticate with per-session capability tokens (`X-Synth-City-Session-Token`) verified against Linux `/proc` pane liveness. External actors authenticate with bearer tokens scoped to their bound teams.
- **Managed Supervisors (`supervisor_sessions/`, `supervisor_runner/`, `supervisor_ownership.py`, `factory_supervisor.py`):** A Director can launch an owned managed Supervisor in a dedicated Supervisor `tmux` server separate from ordinary agent panes. The controller identifies it per request by its recorded pane and fences that pane off from legacy bridge routes (`403 supervisor_pane_fenced` / WebSocket close `4403`). The owner and audited emergency key may type (one writer at a time); admins and Directors of every team it serves may watch. An admin's [default Supervisor](/guide/glossary) covers the unbound teams that the admin directs.
- **Agent Bridge (`agent_bridge/`, `cc_bridge/`, `bridge_terminal_tokens.py`):** Streams live `tmux` panes over WebSockets using single-use 30-second tokens bound to `(target, purpose)` (`readonly`, `interactive`, `attachment`) and same-origin host checks.
- **Two-user deployment:** On Linux, the controller and agent sessions can run under separate OS accounts (`HARNESS_AGENT_USER`), isolating `backend/.env` (`chmod 600`) and SQLite state from agent panes. Cross-user terminal attach uses a narrow command-scoped `sudoers` rule (`!use_pty`), and agent-side config updates go through the allowlisted `agent-config` helper (`agent_config_client.py`).

## Installation health and `doctor`

`backend/app/services/installation/` implements the installation layout loader (`layout.py`), concurrent check runner and cache (`engine.py`, `runner.py`), 46 checks across machine, repository, harness, team, multi-user and chat channel areas (`checks/`), the fail-closed **Settings in force** view (`settings_view.py`), activation readiness classification (`readiness.py`), scoped Director warning acknowledgements (`acknowledgements.py`), and guarded preview-and-confirm controller fixes (`fixes.py`).

The companion CLI (`backend/app/cli/`) provides `synth-city doctor` (which runs the check suite against a read-only database connection without starting the controller), `synth-city sign-in` (which makes a one-time sign-in code for the first admin, or ends all of that person's access) and `synth-city agent-mail apply` (which repairs Agent Mail configuration inside the calling agent user's home directory). See [Installation health](/guide/installation-health).

## Backend layout

**Stack:** Python 3.11+, FastAPI, async SQLAlchemy, aiosqlite, SQLite, Pydantic v2, APScheduler, MCP SDK.

```text
backend/app/
├── main.py          # FastAPI app, CORS, lifespan, static serving of frontend/dist
├── config.py        # pydantic-settings defaults (environment and backend/.env)
├── database.py      # Async SQLAlchemy engine, sessions, SQLite compatibility steps
├── cli/             # synth-city doctor, sign-in and agent-mail apply entry points
├── api/v1/          # Route modules, router.py mount table, route/read authority
├── models/          # database.py (SQLAlchemy ORM), schemas.py (Pydantic models)
├── services/        # Business logic grouped by domain (see below)
└── utils/           # Safe paths, file, repo and process helpers
```

### API route groups (`backend/app/api/v1/router.py`)

All API routes live under `/api/v1/` (plus the public liveness probe `GET /health` on the root app):

- **Authentication and users:** `auth_github`, `auth_github_device`, `auth_sessions`, `users`
- **Health and installation:** `/health`, `operations` (`/health/findings`, `/health/memory-diagnostics`), `installation` (`/installation/*`)
- **Factory, teams and campaigns:** `factory`, `factory_supervisor`, `agent_teams`, `campaigns`, `campaign_asks`, `github_coordination`, `github_work_progress`, `factory_maintenance`
- **Coordination and terminals:** `agent_mail`, `external_agent_mail`, `supervisor_sessions`, `agent_bridge`, `cc_bridge`
- **Harnesses and native configuration:** `providers`, `harness_scope`, `config`, `codex_config`, `projects`, `cli`, `mcp`, `commands`, `plugins`, `hooks`, `permissions`, `agents`, `backup`, `output_styles`, `statusline`, `sessions`, `usage`, `memory`, `context`, `plans`, `status`

### Service groups (`backend/app/services/`)

- **Auth and access:** GitHub browser/device sign-in, opaque sessions, principals, bootstrap admin, team Directors, revocation, and Connect-a-phone QR payloads (`github_signin`, `github_device_signin`, `user_sessions`, `principal`, `user_bootstrap`, `team_directors_service`, `access_revocation`, `connect_phone`).
- **Factory loop and GitHub delivery:** dispatch scheduler and workspace provisioning, work-item projections and states, delivery policy, verification, CI watch, head acceptance, merge attempts, recovery gates and audit events (`github_*`, `factory_*`, `work_item_states`, `dispatch_workspace_provisioning`).
- **Campaigns and retrospectives:** campaign progress, snapshots, pace, suite metrics, cost readers and retrospective diagnosis (`campaign_*`, `retro_*`, `cost_reader_core`, `claude_cost_reader`, `codex_cost_reader`).
- **Coordination and terminals:** Agent Mail and external Mail redaction/policy, Agent Bridge and CC Bridge terminal tokens, and managed Supervisor ownership, sessions and runner (`agent_mail_*`, `external_agent_mail_*`, `agent_bridge/`, `cc_bridge/`, `bridge_terminal_tokens`, `supervisor_sessions/`, `supervisor_runner/`, `supervisor_ownership`, `factory_supervisor`).
- **Installation and operations:** installation checks, readiness, acknowledgements, fixes, operations health findings, heavy-read admission, maintenance operations and memory diagnostics (`installation/`, `operations_health_service`, `heavy_read_admission`, `maintenance_operations`, `memory_diagnostics`).
- **Harnesses and native configuration:** provider registry and capabilities, per-harness activity and readiness probes, and native editors/backups (`providers/`, `provider_*`, `*_activity_service`, `config_service`, `codex_config_service`, `mcp_*`, `plugin_*`, `hook_service`, `backup_service`).

### Provider boundaries

Synth City keeps shared terminal viewing in Agent Bridge and isolates harness-specific behaviour inside `backend/app/services/providers/`, config services, diagnostics and backup policy. The UI reads provider capabilities before showing controls so users do not land on unsupported mutation pages.

Codex diagnostics stay privacy-conservative: history, model cache and SQLite files are not product data sources; diagnostics may report shape and parse state but must not expose prompt text or raw cache payloads.

## Data and backups

### Database

SQLite defaults to `backend/synth_city.db` (override with `DATABASE_URL`) and is created on first run via `create_all()`. There is no general migration framework. At startup, `backend/app/database.py` runs SQLite compatibility steps that add missing columns and indexes in place and record named one-time data migrations in `deck_compat_migrations`.

Do not delete the database to upgrade; existing data stays in place. Back up the database before an upgrade. Compatibility steps do not support downgrade or rollback, and a repair step stops when it finds duplicate constrained rows.

### Backups

Configuration backups are stored in `~/.albiex-synth-city/backups/` (`backend/app/services/backup_service.py`). Restore treats backup archives as untrusted input: it walks target paths with `O_NOFOLLOW`, restricts restored files to allowed harness paths, and requires explicit confirmation tokens before running hook/MCP commands or separate dependency installation.

## Frontend layout

**Stack:** React 19, Vite 8, TypeScript 6, Tailwind CSS 4, shadcn/ui, React Router 7, Recharts, xterm.js 6 (Node.js 22.12+).

```text
frontend/src/
├── App.tsx              # Routes
├── features/            # Self-contained feature modules (page, components, api, types)
├── components/
│   ├── layout/          # Grouped sidebar, header, quick switcher
│   ├── shared/          # Reusable components (MarkdownRenderer, dialogs, …)
│   └── ui/              # shadcn/ui primitives
├── hooks/               # Custom React hooks
├── contexts/            # DashboardContext, ProjectContext, ProviderContext, SidebarContext, ThemeContext
├── types/               # Shared TypeScript types
└── lib/                 # API client, constants, utilities
```

### Feature module groups (`frontend/src/features/`)

- **Factory and delivery:** `factory` (Overview, Work, Repositories, Insights/Retrospectives, Audit), `agent-teams`, `supervisor`, `agent-mail`, `cc-bridge`.
- **Auth, users and installation:** `auth`, `users`, `installation`.
- **Harnesses and native settings:** `harnesses`, `providers`, `native-settings`, `projects`, `config`, `mcp`, `commands`, `plugins`, `hooks`, `permissions`, `agents`, `skills`, `memory`, `output-styles`, `statusline`, `sessions`, `plans`, `context`, `usage`, `backup`.

## Key decisions

| Decision | Rationale |
|---|---|
| Single `/api/v1` API for all clients | Web UI, `synth` TUI and Android app share one auth and authority model with no extra backend service |
| SQLite over an external database | Simple self-hosted deployment with zero external database to operate |
| Code defaults for settings | The dashboard starts without a `.env` file; factory polling, operator actions and sign-in use host settings |
| Centralized route and read authority | Authority rules live in one audited table instead of ad-hoc checks per handler |
| Separate Supervisor tmux server | Keeps managed Supervisor panes isolated from ordinary agent panes and legacy bridge routes |
| Feature modules on the frontend | Keeps each area's pages, components, API client and types self-contained |
| Async SQLAlchemy + FastAPI | Non-blocking I/O across concurrent GitHub polling, WebSockets and client reads |
