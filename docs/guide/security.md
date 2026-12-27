# Security Model

This page describes how Albiex Synth City **v4.6** enforces access control, isolates agent processes, and guards local files and terminals.

Synth City has two access modes:

- **Sign-in off (the default).** The key-only model: one shared operator key protects actions. With sign-in off, v4.5 behaves like v4.4.4, with one exception: actions that go through the route-authority check (Admin, Team Director and User actions, and Settings authority writes when a key is configured) refuse a request that carries a current Agent Mail session with `403 director_action_not_via_mail`, even with a valid operator key. Routes that keep a direct operator-key check, such as `GET /api/v1/health/memory-diagnostics`, are not affected. Routes whose authority admits an eligible Mail session keep that path, for example a current MCP session pasting into its own live pane. See regimes 2 and 4 below.
- **Sign-in on.** People sign in with GitHub and act as named users with roles. The operator key becomes the emergency key. See [With sign-in on](#with-sign-in-on).

## Deployment boundary

Synth City runs natively on the host where your repositories, agent CLIs, credentials, and `tmux` sessions live. Your actual isolation boundary depends on whether you run one OS user or two:

- **Single-user install (laptop or workstation):** The backend controller and every agent pane run under the same OS UID. Any process running as that user can read `backend/.env` and host credentials. In this layout, `OPERATOR_TOKEN` (**Director key** in the UI) raises the bar from knowing a local URL to deliberately reading a `0600` file, and prevents accidental writes from unauthenticated browser tabs or scripts — it does **not** defend against a hostile process sharing the same UID.
- **Two-user install (controller user + separate agent user):** Running the backend as a dedicated controller user and agent sessions as a separate unprivileged agent user enforces an OS permission boundary around `backend/.env` (`chmod 600`), the SQLite database, and controller state, while using kernel `/proc` pane binding and narrow `sudoers` rules for cross-user `tmux` attach and optional workspace trust setup.

Sign-in does not change this boundary. A process that can read `backend/.env` can read the operator key and any other secret stored there, such as the GitHub OAuth client secret.

::: warning With sign-in off, `OPERATOR_TOKEN` is a shared host key, not user authentication
With sign-in off, `OPERATOR_TOKEN` (shown as **Director key** in the UI) is a single shared secret configured in `backend/.env` and held per browser tab in `sessionStorage`. It does not identify individual humans or roles. To identify people, turn on sign-in: see [Users and team Directors](/guide/users-and-team-directors).
:::

## Authentication regimes

With sign-in off, Synth City enforces seven endpoint-specific authentication regimes server-side (implemented in `backend/app/api/v1/deps.py`, `route_authority.py`, `agent_mail.py`, and `agent_bridge/router.py`). Action-eligibility hints in read responses never grant authority on their own. [With sign-in on](#with-sign-in-on) describes how sign-in changes these regimes.

| Regime (sign-in off) | Credential / Header | When `OPERATOR_TOKEN` is unset | When `OPERATOR_TOKEN` is set |
|---|---|---|---|
| **1. Public observational reads** | None (optional token partitions shared-read cache visibility into `operator`, `member`, or `public`) | Open | Open |
| **2. Strict operator (`require_operator`)** | `X-Synth-City-Operator-Token` | Refused (`503 operator_token_unconfigured`) | Required (`401 operator_token_required` / `operator_token_invalid`). Admin actions that go through the route-authority check also refuse a request that carries a current Agent Mail session with `403 director_action_not_via_mail`, even with a valid key. A direct operator check, such as memory diagnostics, does not |
| **3. Admin and Director actions (`require_admin`, `require_team_director`)** | `X-Synth-City-Operator-Token` + direct UI/API path (no current Mail session) + optional `"confirm"` string | Refused (`503` after Mail-path check) | Required; any current Mail session is refused with `403 director_action_not_via_mail` and audited with `via=mail_tool`; missing confirmation returns `400 director_confirmation_required` |
| **4. Harness settings writes (settings authority)** | `X-Synth-City-Operator-Token` on `POST`/`PUT`/`PATCH`/`DELETE` (`GET`/`HEAD`/`OPTIONS` stay open) | Writes open locally | Writes require Director key; reads stay open. A write that carries a current Agent Mail session is refused with `403 director_action_not_via_mail`, even with a valid key |
| **5. File-content reads (`require_operator_for_file_access`) & `registered_project`** | `X-Synth-City-Operator-Token` on reads and writes + path allowlist | Open locally (path allowlist and `registered_project` still enforced) | Required on reads and writes (plus path allowlist and `registered_project`) |
| **6. Agent Mail sessions** | `X-Synth-City-Session-Token` (minted on registration) | Mail writes (`require_mail_session`) always require a valid session token (`MAIL_CAPABILITY_TOKENS_REQUIRED=true` additionally enforces offline-mailbox and Linux `/proc` pane-liveness checks, while dispatch-status and continuation-claim routes refuse with `409 tokens_not_enforced` when false); `mail_read_session` permits unauthenticated reads when `OPERATOR_TOKEN` is unset or `MAIL_CAPABILITY_TOKENS_REQUIRED=false` | Same Mail-write rules; `require_mail_session_or_operator` checks a non-empty session token first, then operator token; `mail_read_session` validates operator token first when supplied and requires credentials when `MAIL_CAPABILITY_TOKENS_REQUIRED=true` |
| **7. External actors & bridge tokens** | `Authorization: Bearer <token>` (external actors); `Sec-WebSocket-Protocol: deck-terminal.{token}` or `X-Synth-City-Terminal-Token` (Agent Bridge) | External operational routes require valid bearer token; `interactive` terminal tokens fail closed (`503`) | Same, with `interactive` terminal tokens and external actor lifecycle governed by operator/Director checks |

Key details of these guards:

- **Constant-time token comparison:** `require_operator` checks for an unconfigured `OPERATOR_TOKEN` first (`503`), then missing header (`401`), then compares UTF-8 bytes with `hmac.compare_digest`.
- **Ambiguous wake credentials:** `POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check` accepts the named member's own Mail session or the emergency operator key. It rejects requests that supply both `X-Synth-City-Operator-Token` and `X-Synth-City-Session-Token` with `400 wake_principal_ambiguous`.
- **Browser token storage:** The frontend stores the Director key only in `window.sessionStorage` for the current browser tab. Closing the tab clears it; clearing it in the UI broadcasts a window event to hide Director-only controls.

See [API Overview — Authentication and Headers](/api/#authentication-and-headers) for the header contract and the [API authority inventory](/api/v4.5-authority) for the authority of each route.

## With sign-in on

An admin turns on sign-in by configuring a GitHub OAuth App. Sign-in is on only when all five settings are set: `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `OPERATOR_TOKEN`, `SYNTH_CITY_PUBLIC_URL`, and `MAIL_CAPABILITY_TOKENS_REQUIRED=true`. The **Users and sign-in** card on the [Installation](/guide/installation-health) page reports whether sign-in is on.

- **Admitted accounts only.** A person signs in with GitHub in the browser, or with the device flow when `GITHUB_DEVICE_FLOW_ENABLED=true` and the client supports it. Only accounts an admin added on **Users** can sign in. Other accounts are refused with `not_admitted`.
- **Roles.** Each user is an **admin** or a **member**. An admin manages factory settings and users and has interactive terminal authority. A member can view factory work and create a team.
- **Team Directors.** A Director is a user assigned to one team. Team actions, such as editing, launching or pausing a team, require a Director of that team. Admin status alone does not make a user a Director of a team. The last-admin and last-Director guards keep someone in charge.
- **User sessions.** A signed-in request sends the session in `X-Synth-City-User-Session`. The browser keeps it in the tab's `sessionStorage`, without a cookie, so each tab signs in separately. A session expires after 12 hours idle (`USER_SESSION_IDLE_MINUTES`, minimum 15) and 7 days after sign-in (`USER_SESSION_MAX_HOURS`). A device session is capped at 24 hours. **Sign out** revokes the session on the server.
- **Reads require sign-in.** Every read under `/api/v1` requires a signed-in user, an eligible agent, or the emergency key, unless the [authority inventory](/api/v4.5-authority) marks the route **Public**. Anonymous reads are refused with `401 signin_required`. Harness settings, file-content, and installation reads require an admin. The application probe `GET /health` stays public for liveness and returns only `{"status": "running"}`. Findings move to the signed-in `GET /api/v1/health`.
- **Emergency key.** The operator key becomes the emergency key. It acts as the bootstrap admin, with Director authority on every team, and every action taken with it is audited as emergency-key use. Use it for initial setup, the bootstrap claim, or when GitHub is unavailable. A successful GitHub sign-in clears the key from the tab.
- **Terminal tickets.** A signed-in member can preview, or request a read-only ticket for, a discovered session bound to a current slot of a team they direct. Other requests are refused with `403 admin_required`. An interactive ticket requires an admin. The check repeats when the terminal attaches.
- **Agent Mail and external actors** keep their own credentials (`X-Synth-City-Session-Token` and bearer tokens). With sign-in on, an agent and a bound Supervisor see only their own teams.

How sign-in on changes the regimes above:

| Regime | With sign-in on |
|---|---|
| **1. Observational reads** | Require a signed-in user, an eligible agent, or the emergency key, except routes marked **Public**. |
| **2. Strict operator** | Accept a signed-in admin session for reads, or the emergency key. |
| **3. Admin and Director actions** | Admin actions accept a signed-in admin or the emergency key. Team actions accept a Director of the target team or the emergency key. A current Mail session is still refused with `403 director_action_not_via_mail`. |
| **4. Harness settings** | Writes and reads require an admin or the emergency key. |
| **5. File-content reads** | Require an admin or the emergency key. The path allowlist and `registered_project` still apply. |
| **6. Agent Mail sessions** | Unchanged. Agent reads are scoped to the agent's current team. |
| **7. External actors and bridge tokens** | Unchanged credentials. Terminal tickets follow the user's role and Director assignments, as above. |

The [API authority inventory](/api/v4.5-authority) lists the required authority for every route. For refusal codes, see the [v4.5 refusal reference](/reference/v4.5-refusals).

## Kernel-backed Agent Mail pane binding (Linux)

When an agent registers through `POST /api/v1/agent-mail/agent/register`, Synth City does not trust a self-reported PID or pane ID. Inside the live request handler, `backend/app/utils/peer_process.py`:

1. Looks up the caller's loopback TCP socket inode in `/proc/net/tcp` (IPv4) or `/proc/net/tcp6` (IPv6) while the socket is in `ESTABLISHED` state.
2. Finds the process owning that socket via `/proc/<pid>/fd`, walks up to **32** parent processes via `/proc/<pid>/stat`, and matches the enclosing `tmux` pane.
3. Records the pane PID and kernel process start time on the `MailAgentSession`, returning a per-session capability token stored only as a hash (`capability_token_hash`).

On subsequent requests carrying `X-Synth-City-Session-Token` (when `MAIL_CAPABILITY_TOKENS_REQUIRED=true`, the default):

- Closed sessions return `401 session_token_closed`.
- Offline mailboxes or slot-bound sessions whose bound pane PID/start-time is no longer alive return `401 session_token_stale`.
- Slot-restricted routes refuse unbound sessions with `403 session_not_slot_bound`.

A person's write must not carry a Mail token. There are two different refusals.

- **Unusable token.** With an unknown, closed or stale token, the answer is `401 session_token_invalid`, `session_token_closed` or `session_token_stale`. The server checks the person's credential first, and a bad credential keeps its own refusal. This applies with sign-in on and off, whatever `MAIL_CAPABILITY_TOKENS_REQUIRED` says, and also to Settings writes on a factory without a key. Nothing is written except one rejected audit event with the reason.
- **Current session.** With the token of a current Agent Mail session, the answer is `403 director_action_not_via_mail`, with one rejected audit event that has `via = mail_tool`. For Settings writes, this applies when a key is configured. With sign-in off and no key, a Settings write takes the ordinary path: the access check does not refuse the session and records no rejection.

Reads are not affected.

**Non-Linux caveat:** macOS and Windows do not expose Linux `/proc/net/tcp` or `/proc/<pid>/stat`. On those platforms, agents register unbound and `MAIL_CAPABILITY_TOKENS_REQUIRED=true` cannot authenticate slot-bound sessions. See [Supported platforms](./installation.md#supported-platforms).

## Managed Supervisors and phone sessions

- **Supervisor ownership.** A Supervisor actor can belong to a user. An owned actor acts only on the teams it is bound to and its owner directs, and it loses its binding when its owner loses the Director role. An admin's [default Supervisor](/guide/glossary) covers the unbound teams that the admin directs.
- **Pane identity.** A managed Supervisor runs in the dedicated Supervisor tmux server, separate from the ordinary agent panes; in a Dedicated installation it runs under the agent account. It is identified per request by its recorded pane, so it has no separate Supervisor credential. Its Mail, writes, attachments and paste stay within its owner's teams, and each action also needs that action's own authorization.
- **The Supervisor terminal.** `GET /api/v1/supervisor-sessions/{session_id}/terminal-ticket` issues a short-lived ticket for `WS /api/v1/supervisor-sessions/{session_id}/terminal`. The owner and the audited emergency key may type, one writer at a time, and each change of writer is audited. Admins and the Directors of every team the Supervisor serves may watch. When the authority behind a connection ends, the connection closes.
- **Fenced legacy paths.** With sign-in on, the Agent Bridge routes below refuse a managed Supervisor's pane, also for the emergency key, with `403 supervisor_pane_fenced` or WebSocket close 4403.
- **Phone sessions.** A mobile session is read-only by default: GET, HEAD and `POST /api/v1/auth/sign-out`, a legacy terminal ticket only with `purpose=readonly`, and a Supervisor terminal ticket only with `purpose=watch`. If the user agrees to it at sign-in, the session may also start a Supervisor, and stop, restart and type to the user's own Supervisor. Such a request must carry the phone session as its only credential. A phone that signed in without this stays read-only until the user signs in again. These limits never grant access by themselves: each read and each terminal still needs the user's normal authorization for that resource. A mobile session lasts `MOBILE_SESSION_MAX_HOURS` (default 30 days) with a `MOBILE_SESSION_IDLE_MINUTES` idle limit (default seven days). Signing out or removing the user revokes it.

## Live terminals and attachments (Agent Bridge)

- **Single-use 30-second tokens:** `GET /api/v1/agent-bridge/token?target=...&purpose=...` issues a 30-second, single-use grant bound to one `(target, purpose)` pair (`readonly`, `interactive`, or `attachment`) with `Cache-Control: no-store`.
  - Issuing an `interactive` token requires admin authority: the operator key with sign-in off, or a signed-in admin or the emergency key with sign-in on.
  - With sign-in off, issuing a `readonly` or `attachment` token does not require `OPERATOR_TOKEN`. With sign-in on, a `readonly` token follows the terminal ticket rule above (an admin, the emergency key, or a member who directs the pane's team). An `attachment` token needs a signed-in user or an eligible agent, with no Director check.
- **WebSocket handshake:** `WS /api/v1/agent-bridge/sessions/{target}/terminal?mode=readonly|interactive` requires the token in `Sec-WebSocket-Protocol: deck-terminal.{token}` (never in query parameters). If an `Origin` header is present, its host must match the request `Host` header or loopback (`localhost`, `127.0.0.1`, `[::1]`), otherwise the socket closes with code `4403`. Invalid, expired, or mismatched-purpose tokens close with `4401`.
- **Attachments:** Upload, list, and delete routes require `X-Synth-City-Terminal-Token` (single-use `attachment` grant) plus the same-origin check when `Origin` is present. `POST .../attachments/{attachment_id}/paste` additionally requires admin authority or a current MCP Mail session; an MCP session may only paste into its own verified live pane (`403 attachment_target_not_owned`).
- **Session spawn & kill:** `DELETE /api/v1/agent-bridge/sessions/{target}` always requires admin authority (the operator key with sign-in off). `POST /api/v1/agent-bridge/sessions` names no team, so its human path requires admin authority (the operator key with sign-in off; a signed-in admin or the emergency key with sign-in on). An authenticated MCP agent session may also use it, but may only start a `plain` session of its own provider in its own repository with no launch overrides (`403 operator_spawn_override_required` otherwise).

## File access containment and backup safety

### Path allowlists and secret filtering

Routes that read caller-specified files resolve symlinks and restrict reads to explicit allowlists:

- **Claude & Memory raw routes (`GET /api/v1/config/raw`, `/api/v1/memory/file`, `/api/v1/memory/imports`):** Enforced by `backend/app/utils/safe_paths.py`, which resolves symlinks via `os.path.realpath`, restricts reads to allowlisted roots (`~/.claude` and registered project folders), rejects credential files, and returns `403 path_not_allowed` for disallowed paths or secret files.
- **Codex raw routes (`GET /api/v1/codex-config/file`, `/api/v1/codex-config/raw`):** Enforced by `CodexConfigService.get_file_content`, which resolves symlinks via `Path.resolve()`, allows only `config.toml`, `*.config.toml`, and `rules/*.rules` under `CODEX_HOME`, and returns `400` for disallowed paths.
- **Blocked credential names & directories in `safe_paths.py`** (refused even inside an allowlisted folder): `.env`, `.env.*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `.credentials.json`, `credentials.json`, `auth.json`, `.netrc`, `.git-credentials`, `.pgpass`, SSH private keys (`id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`), and anything under `.ssh`, `.gnupg`, `.aws`, `.kube`, or `.docker`.
- **Registered project gate (`registered_project`):** Project-scoped Memory, Commands, and Backup plan/restore endpoints require `project_path` to match a project registered in Synth City (`POST /api/v1/projects` or **Harnesses → Folders**), returning `403 project_not_registered` otherwise. `Config /raw` and `Memory /file` / `/imports` also restrict project reads to registered project roots.

### Harness configuration backups

Backup archives are treated as untrusted input during restore (`backend/app/services/backup_service.py`):

- Restore opens target directories by walking from `/` with `O_NOFOLLOW` so symlinks cannot redirect writes outside the target.
- Only Claude Code configuration files (`.claude.json`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, and files inside `.claude/`) are restored; other archive entries are rejected.
- Optional plugin install commands from a backup manifest never run through a shell — only plain `[claude] plugin install <name>` with a validated plugin name is permitted.

## Hardening checklist for shared or two-user hosts

1. **Generate and protect `OPERATOR_TOKEN`:** Create a 32-byte secret (`openssl rand -hex 32`), put it in `backend/.env`, and run `chmod 600 backend/.env`.
2. **Keep loopback binding behind a trusted proxy or tunnel:** Bind `uvicorn` to `127.0.0.1` unless you explicitly expose it over a trusted private network. Set `CORS_ORIGINS` only to origins that legitimately host the UI (note that `CORSMiddleware` in `backend/app/main.py` hardcodes `allow_credentials=False`). For an end-to-end private-network HTTPS and sign-in walkthrough, see [Run a factory on a server and reach it over your private network](/guide/remote-access).
3. **Separate controller and agent OS users:** Run the backend as a dedicated controller user and agents as a dedicated unprivileged agent user. Set `HARNESS_AGENT_USER=<agent-user>` in `backend/.env` so Harnesses pages default to the agent user's `~/.claude` while keeping backups and Synth City state in the controller's home.
4. **Scope `sudoers` tightly:**
   - For cross-user live terminals, add only the command-scoped `Defaults!<tmux> !use_pty` rule (see [Terminals when agents run as another user](/features/agent-bridge#terminals-when-agents-run-as-another-user)).
   - If you enable `TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`, install `/etc/albiex-synth-city/agent-config.json` as `root:root` mode `0644` (or `root:<shared-group>` mode `0640` readable by both the controller and agent users) with non-group/world-writable parent directories (see [Environment Variables — Workspace trust helper policy](/reference/environment-variables#workspace-trust-helper-policy-etc-albiex-synth-city-agent-config-json)).
5. **Keep `MAIL_CAPABILITY_TOKENS_REQUIRED=true` on Linux** and never set `TEST_INSTANCE=true` outside isolated E2E test runs.
6. **Protect GitHub credentials:** Prefer least-privilege repository tokens or a dedicated GitHub App (`GITHUB_APP_ID` + `GITHUB_APP_PRIVATE_KEY_PATH`), and never expose `backend/.env` or `GITHUB_COORDINATION_HOLD_PATHS` to agent accounts.

## See also

- [API Overview — Authentication and Headers](/api/#authentication-and-headers)
- [v4.5 API authority](/api/v4.5-authority)
- [Users and team Directors](/guide/users-and-team-directors)
- [Installation health](/guide/installation-health)
- [Run a factory on a server and reach it over your private network](/guide/remote-access)
- [Environment variables and configuration](/reference/environment-variables)
- [Deployment with separate controller and agent users](/features/agent-teams#deployment-with-separate-controller-and-agent-users)
- [Troubleshooting](/guide/troubleshooting)
