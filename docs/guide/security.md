# Security Model

This page describes how Albiex Synth City **v4.7** enforces access control, isolates agent processes, and guards local files and terminals.

**Every person signs in.** There is one access mode. See [Signing in and access](#signing-in-and-access).

## Read this first

- **Whoever controls the controller's operating-system account can become the first admin.** That account can run `synth-city sign-in`. The audit trail cannot tell which person it was.
- **On a one-user installation, an agent can do the same.** The agents and the controller run as one operating-system user.
- **A remote address must go through a proxy that forwards the original address.** Without it, a visitor through the proxy can look local. See [Local requests](#local-requests).
- **A remembered session is full access on that computer.** A person who uses that browser acts with your account until the session ends.

## Deployment boundary

Synth City runs natively on the host where your repositories, agent CLIs, credentials, and `tmux` sessions live. Your actual isolation boundary depends on whether you run one OS user or two:

- **Single-user install (laptop or workstation):** The backend controller and every agent pane run under the same OS UID. Any process running as that user can read `backend/.env`, the database and host credentials. In this layout, sign-in stops other people who reach the web address. It does **not** defend against a hostile process that shares the UID.
- **Two-user install (controller user + separate agent user):** Running the backend as a dedicated controller user and agent sessions as a separate unprivileged agent user enforces an OS permission boundary around `backend/.env` (`chmod 600`), the SQLite database, and controller state, while using kernel `/proc` pane binding and narrow `sudoers` rules for cross-user `tmux` attach and optional workspace trust setup.

Sign-in does not change this boundary. A process that can read `backend/.env` can read every secret stored there, such as the emergency key and the GitHub OAuth client secret.

## Signing in and access

| Way to sign in | What it needs | Who can use it |
|---|---|---|
| **One-time link or code** | A command on the factory's computer, as the user that runs the controller. A [local request](#local-requests) | The first admin |
| **GitHub** | `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` and an `https` address in `SYNTH_CITY_PUBLIC_URL` | Accounts that an admin added on **Users** |
| **Emergency key** | `OPERATOR_TOKEN`, which is optional. Some pages call it the **Director key** | Whoever holds the key |

- **Admitted accounts only.** A person signs in with GitHub in the browser, or with the device flow when `GITHUB_DEVICE_FLOW_ENABLED=true` and the client supports it. Other accounts are refused with `not_admitted`.
- **Roles.** Each user is an **admin** or a **member**. An admin manages factory settings and users and has interactive terminal authority. A member can view factory work and create a team.
- **Team Directors.** A Director is a user assigned to one team. Team actions, such as editing, launching or pausing a team, require a Director of that team. Admin status alone does not make a user a Director of a team. The last-admin and last-Director guards keep someone in charge.
- **User sessions.** A signed-in request sends the session in `X-Synth-City-User-Session`, without a cookie. The browser keeps the session in the tab's `sessionStorage`. Such a session expires after 12 hours idle (`USER_SESSION_IDLE_MINUTES`, minimum 15) and 7 days after sign-in (`USER_SESSION_MAX_HOURS`). A device session is capped at 24 hours.
- **Remembered sessions.** With **Keep me signed in on this computer**, all tabs of the browser share the session from `localStorage`. It lasts 30 days after a link sign-in and 7 days after a GitHub sign-in. It has no idle limit, unless you set `USER_SESSION_IDLE_MINUTES`. `USER_SESSION_MAX_HOURS` can shorten it.
- **Signing out.** **Sign out** revokes the session on the server. **Sign out everywhere** ends every session and browser Mail credential of your account.
- **Reads require sign-in.** Every read under `/api/v1` requires a signed-in user, an eligible agent, or the emergency key, unless the [authority inventory](/api/v4.5-authority) marks the route **Public**. Anonymous reads are refused with `401 signin_required`. Harness settings, file-content, and installation reads require an admin. The application probe `GET /health` stays public for liveness and returns only `{"status": "running"}`. Findings are in the signed-in `GET /api/v1/health`.
- **Emergency key.** The key acts as the first admin, with Director authority on every team, and every action taken with it is audited as emergency-key use. Use it when you cannot sign in another way. A successful GitHub sign-in clears the key from the tab.
- **Terminal tickets.** A signed-in member can preview, or request a read-only ticket for, a discovered session bound to a current slot of a team they direct. Other requests are refused with `403 admin_required`. An interactive ticket requires an admin. The check repeats when the terminal attaches.
- **Agent Mail and external actors** keep their own credentials (`X-Synth-City-Session-Token` and bearer tokens). An agent and a bound Supervisor see only their own teams.

### Local requests

Link sign-in is offered only to a local request. A session that came from a link also works only in a local request (`401 local_session_requires_local_request`).

A request is local when all of these are true:

- it comes from a loopback address;
- its `Host` header, and any `Origin` or `Referer` header, name `localhost` or a loopback address;
- it has no proxy header, and the browser does not mark it as cross-site.

An SSH tunnel to the factory counts as local. A proxy on the factory's computer must send `X-Forwarded-For` and keep the public `Host` header. A proxy that changes the `Host` header to `localhost` and sends no forwarding header lets a remote visitor look local.

## Authentication regimes

Synth City enforces seven endpoint-specific authentication regimes server-side (implemented in `backend/app/api/v1/deps.py`, `route_authority.py`, `agent_mail.py`, and `agent_bridge/router.py`). Action-eligibility hints in read responses never grant authority on their own.

| Regime | What is accepted | Refusals |
|---|---|---|
| **1. Observational reads** | A signed-in user, an eligible agent, or the emergency key. Routes marked **Public** are open | `401 signin_required` |
| **2. Strict operator (`require_operator`)** | The emergency key. A signed-in admin session for reads | `503 operator_token_unconfigured` when no key is set. `401 operator_token_required` or `operator_token_invalid` for a missing or wrong key |
| **3. Admin and Director actions** | Admin actions: a signed-in admin or the emergency key. Team actions: a Director of the target team or the emergency key. Some actions also need a `"confirm"` string | `403 admin_required` or `not_team_director`; `400 director_confirmation_required`. A current Mail session is refused with `403 director_action_not_via_mail` and audited with `via=mail_tool` |
| **4. Harness settings** | Reads and writes: an admin or the emergency key | A write that carries a current Mail session is refused with `403 director_action_not_via_mail` |
| **5. File-content reads and `registered_project`** | An admin or the emergency key, plus the path allowlist and `registered_project` | As regime 2 |
| **6. Agent Mail sessions** | `X-Synth-City-Session-Token`, minted on registration. Every Mail write needs a valid token. An agent reads its own threads; a person reads all Mail | `401 session_token_invalid`, `session_token_closed` or `session_token_stale` |
| **7. External actors and bridge tokens** | `Authorization: Bearer <token>` (external actors); `Sec-WebSocket-Protocol: deck-terminal.{token}` or `X-Synth-City-Terminal-Token` (Agent Bridge) | External routes require a valid bearer token. A terminal token follows the user's role and Director assignments |

Only an agent that belongs to a team can register for Agent Mail. The registration names its team, and the controller checks the agent's `tmux` pane (`409 bind_unverifiable` or `bind_pending`).

Key details of these guards:

- **Constant-time token comparison:** `require_operator` checks for an unconfigured `OPERATOR_TOKEN` first (`503`), then missing header (`401`), then compares UTF-8 bytes with `hmac.compare_digest`.
- **Ambiguous wake credentials:** `POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check` accepts the named member's own Mail session or the emergency operator key. It rejects requests that supply both `X-Synth-City-Operator-Token` and `X-Synth-City-Session-Token` with `400 wake_principal_ambiguous`.
- **Browser key storage:** The browser keeps the emergency key only in `window.sessionStorage` of the current tab. Closing the tab clears it.

See [API Overview — Authentication and Headers](/api/#authentication-and-headers) for the header contract and the [API authority inventory](/api/v4.5-authority) for the authority of each route. For refusal codes, see the [v4.5 refusal reference](/reference/v4.5-refusals).

## Kernel-backed Agent Mail pane binding (Linux)

When an agent registers through `POST /api/v1/agent-mail/agent/register`, Synth City does not trust a self-reported PID or pane ID. Inside the live request handler, `backend/app/utils/peer_process.py`:

1. Looks up the caller's loopback TCP socket inode in `/proc/net/tcp` (IPv4) or `/proc/net/tcp6` (IPv6) while the socket is in `ESTABLISHED` state.
2. Finds the process owning that socket via `/proc/<pid>/fd`, walks up to **32** parent processes via `/proc/<pid>/stat`, and matches the enclosing `tmux` pane.
3. Records the pane PID and kernel process start time on the `MailAgentSession`, returning a per-session capability token stored only as a hash (`capability_token_hash`).

On subsequent requests carrying `X-Synth-City-Session-Token` :

- Closed sessions return `401 session_token_closed`.
- Offline mailboxes or slot-bound sessions whose bound pane PID/start-time is no longer alive return `401 session_token_stale`.
- Slot-restricted routes refuse unbound sessions with `403 session_not_slot_bound`.

A person's write must not carry a Mail token. There are two different refusals.

- **Unusable token.** With an unknown, closed or stale token, the answer is `401 session_token_invalid`, `session_token_closed` or `session_token_stale`. The server checks the person's credential first, and a bad credential keeps its own refusal. This applies to each such write, Settings writes included. Nothing is written except one rejected audit event with the reason.
- **Current session.** With the token of a current Agent Mail session, the answer is `403 director_action_not_via_mail`, with one rejected audit event that has `via = mail_tool`.

Reads are not affected.

**Non-Linux caveat:** macOS does not expose Linux `/proc/net/tcp` or `/proc/<pid>/stat`. There an agent cannot register, so Agent Mail and Teams do not work. On native Windows the controller does not start. See [Supported platforms](./installation.md#supported-platforms).

## Managed Supervisors and phone sessions

- **Supervisor ownership.** A Supervisor actor can belong to a user. An owned actor acts only on the teams it is bound to and its owner directs, and it loses its binding when its owner loses the Director role. An admin's [default Supervisor](/guide/glossary) covers the unbound teams that the admin directs.
- **Pane identity.** A managed Supervisor runs in the dedicated Supervisor tmux server, separate from the ordinary agent panes; in a Dedicated installation it runs under the agent account. On a quick start installation that server has a socket in a private folder of the user, and its panes do not get the controller's settings. Every program of the same user can still reach it. It is identified per request by its recorded pane, so it has no separate Supervisor credential. Its Mail, writes, attachments and paste stay within its owner's teams, and each action also needs that action's own authorization.
- **The Supervisor terminal.** `GET /api/v1/supervisor-sessions/{session_id}/terminal-ticket` issues a short-lived ticket for `WS /api/v1/supervisor-sessions/{session_id}/terminal`. The owner and the audited emergency key may type, one writer at a time, and each change of writer is audited. Admins and the Directors of every team the Supervisor serves may watch. An admin may also stop any Supervisor, but not from a phone session; the emergency key may stop it too, and each stop is audited. When the authority behind a connection ends, the connection closes.
- **Fenced legacy paths.** The Agent Bridge routes below refuse a managed Supervisor's pane, also for the emergency key, with `403 supervisor_pane_fenced` or WebSocket close 4403.
- **Phone sessions.** A mobile session is read-only by default: GET, HEAD and `POST /api/v1/auth/sign-out`, a legacy terminal ticket only with `purpose=readonly`, and a Supervisor terminal ticket only with `purpose=watch`. If the user agrees to it at sign-in, the session may also start a Supervisor, and stop, restart and type to the user's own Supervisor. Such a request must carry the phone session as its only credential. A phone that signed in without this stays read-only until the user signs in again. These limits never grant access by themselves: each read and each terminal still needs the user's normal authorization for that resource. A mobile session lasts `MOBILE_SESSION_MAX_HOURS` (default 30 days) with a `MOBILE_SESSION_IDLE_MINUTES` idle limit (default seven days). Signing out or removing the user revokes it.

## Chat with a Supervisor

A linked chat is an authority of its own: a chat message has no user session. See [Chat with your Supervisor](/features/supervisor-chat).

- **Linking.** The signed-in web app shows a code that works once, for 10 minutes, with a limited number of attempts. Senders who are not linked get no reply.
- **Each delivery checks the link again:** it is not removed, its user still exists and owns the Supervisor, the Supervisor still serves a team that the user directs, and the terminal is the recorded one.
- **A link does not expire.** Signing out everywhere does not remove it. The owner or an admin removes it on the Supervisor page, and removing the user removes it too.
- **A typed yes is a rule, not a barrier.** The factory refuses its own Director-only actions, but it cannot stop a Supervisor from using GitHub directly, and anyone with the owner's unlocked phone can send a yes.
- **Chat text is untrusted input.** It gives the Supervisor no authority that it does not already have.
- **Slack tokens** stay in `backend/.env` (mode `600`). The factory takes an exported token out of its settings and turns Slack off.
- **Message text** is kept for 30 days and is never written to logs, the audit trail or Mail. It also exists in [places that this limit does not reach](/features/supervisor-chat#who-can-read-a-conversation).

## Live terminals and attachments (Agent Bridge)

- **Single-use 30-second tokens:** `GET /api/v1/agent-bridge/token?target=...&purpose=...` issues a 30-second, single-use grant bound to one `(target, purpose)` pair (`readonly`, `interactive`, or `attachment`) with `Cache-Control: no-store`.
  - Issuing an `interactive` token requires admin authority: a signed-in admin or the emergency key.
  - A `readonly` token follows the terminal ticket rule above (an admin, the emergency key, or a member who directs the pane's team). An `attachment` token needs an admin, the emergency key or an eligible agent.
- **WebSocket handshake:** `WS /api/v1/agent-bridge/sessions/{target}/terminal?mode=readonly|interactive` requires the token in `Sec-WebSocket-Protocol: deck-terminal.{token}` (never in query parameters). If an `Origin` header is present, its host must match the request `Host` header or loopback (`localhost`, `127.0.0.1`, `[::1]`), otherwise the socket closes with code `4403`. Invalid, expired, or mismatched-purpose tokens close with `4401`.
- **Attachments:** Upload, list, and delete routes require `X-Synth-City-Terminal-Token` (single-use `attachment` grant) plus the same-origin check when `Origin` is present. `POST .../attachments/{attachment_id}/paste` additionally requires admin authority or a current MCP Mail session; an MCP session may only paste into its own verified live pane (`403 attachment_target_not_owned`).
- **Session spawn & kill:** `DELETE /api/v1/agent-bridge/sessions/{target}` always requires admin authority. `POST /api/v1/agent-bridge/sessions` names no team, so its human path requires admin authority. An authenticated MCP agent session may also use it, but may only start a `plain` session of its own provider in its own repository with no launch overrides (`403 operator_spawn_override_required` otherwise).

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

1. **Protect `backend/.env`:** Run `chmod 600 backend/.env`. If you set an emergency key (`OPERATOR_TOKEN`), create a 32-byte secret (`openssl rand -hex 32`).
2. **Keep loopback binding behind a trusted proxy or tunnel:** Bind `uvicorn` to `127.0.0.1` unless you explicitly expose it over a trusted private network. Set `CORS_ORIGINS` only to origins that legitimately host the UI (note that `CORSMiddleware` in `backend/app/main.py` hardcodes `allow_credentials=False`). A proxy must forward the original address: see [Local requests](#local-requests). For an end-to-end private-network HTTPS and sign-in walkthrough, see [Run a factory on a server and reach it over your private network](/guide/remote-access).
3. **Separate controller and agent OS users:** Run the backend as a dedicated controller user and agents as a dedicated unprivileged agent user. Set `HARNESS_AGENT_USER=<agent-user>` in `backend/.env` so Harnesses pages default to the agent user's `~/.claude` while keeping backups and Synth City state in the controller's home.
4. **Scope `sudoers` tightly:**
   - For cross-user live terminals, add only the command-scoped `Defaults!<tmux> !use_pty` rule (see [Terminals when agents run as another user](/features/agent-bridge#terminals-when-agents-run-as-another-user)).
   - If you enable `TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`, install `/etc/albiex-synth-city/agent-config.json` as `root:root` mode `0644` (or `root:<shared-group>` mode `0640` readable by both the controller and agent users) with non-group/world-writable parent directories (see [Environment Variables — Workspace trust helper policy](/reference/environment-variables#workspace-trust-helper-policy-etc-albiex-synth-city-agent-config-json)).
5. **Never set `TEST_INSTANCE=true`** outside isolated E2E test runs.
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
