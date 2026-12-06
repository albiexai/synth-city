# Security Model

This page describes how Albiex Synth City **v4.4.4** enforces access control, isolates agent processes, and guards local files and terminals.

## Deployment boundary in v4.4.4

Synth City runs natively on the host where your repositories, agent CLIs, credentials, and `tmux` sessions live. Your actual isolation boundary depends on whether you run one OS user or two:

- **Single-user install (laptop or workstation):** The backend controller and every agent pane run under the same OS UID. Any process running as that user can read `backend/.env` and host credentials. In this layout, `OPERATOR_TOKEN` (**Director key** in the UI) raises the bar from knowing a local URL to deliberately reading a `0600` file, and prevents accidental writes from unauthenticated browser tabs or scripts — it does **not** defend against a hostile process sharing the same UID.
- **Two-user install (controller user + separate agent user):** Running the backend as a dedicated controller user and agent sessions as a separate unprivileged agent user enforces an OS permission boundary around `backend/.env` (`chmod 600`), the SQLite database, and controller state, while using kernel `/proc` pane binding and narrow `sudoers` rules for cross-user `tmux` attach and optional workspace trust setup.

::: warning `OPERATOR_TOKEN` is a shared host key, not user authentication
In v4.4.4, `OPERATOR_TOKEN` (shown as **Director key** in the UI) is a single shared secret configured in `backend/.env` and held per browser tab in `sessionStorage`. It does not identify individual humans or roles. Multi-user accounts, GitHub sign-in, and per-team Directors are planned for v4.5 — see [Coming in v4.5](#coming-in-v4-5).
:::

## Authentication regimes

Synth City enforces seven endpoint-specific authentication regimes server-side (implemented in `backend/app/api/v1/deps.py`, `router.py`, `agent_mail.py`, and `agent_bridge/router.py`). Action-eligibility hints in read responses never grant authority on their own.

| Regime | Credential / Header | When `OPERATOR_TOKEN` is unset | When `OPERATOR_TOKEN` is set |
|---|---|---|---|
| **1. Public observational reads** | None (optional token partitions shared-read cache visibility into `operator`, `member`, or `public`) | Open | Open |
| **2. Strict operator (`require_operator`)** | `X-Synth-City-Operator-Token` | Refused (`503 operator_token_unconfigured`) | Required (`401 operator_token_required` / `operator_token_invalid`) |
| **3. Director action (`require_director_action`)** | `X-Synth-City-Operator-Token` + direct UI/API path (no current Mail session) + optional `"confirm"` string | Refused (`503` after Mail-path check) | Required; any current Mail session is refused with `403 director_action_not_via_mail` and audited with `via=mail_tool`; missing confirmation returns `400 director_confirmation_required` |
| **4. Harness settings writes (`SETTINGS_WRITES` / `SCOPED_SETTINGS`)** | `X-Synth-City-Operator-Token` on `POST`/`PUT`/`PATCH`/`DELETE` (`GET`/`HEAD`/`OPTIONS` stay open) | Writes open locally | Writes require Director key; reads stay open |
| **5. File-content reads (`require_operator_for_file_access`) & `registered_project`** | `X-Synth-City-Operator-Token` on reads and writes + path allowlist | Open locally (path allowlist and `registered_project` still enforced) | Required on reads and writes (plus path allowlist and `registered_project`) |
| **6. Agent Mail sessions** | `X-Synth-City-Session-Token` (minted on registration) | Mail writes (`require_mail_session`) always require a valid session token (`MAIL_CAPABILITY_TOKENS_REQUIRED=true` additionally enforces offline-mailbox and Linux `/proc` pane-liveness checks, while dispatch-status and continuation-claim routes refuse with `409 tokens_not_enforced` when false); `mail_read_session` permits unauthenticated reads when `OPERATOR_TOKEN` is unset or `MAIL_CAPABILITY_TOKENS_REQUIRED=false` | Same Mail-write rules; `require_mail_session_or_operator` checks a non-empty session token first, then operator token; `mail_read_session` validates operator token first when supplied and requires credentials when `MAIL_CAPABILITY_TOKENS_REQUIRED=true` |
| **7. External actors & bridge tokens** | `Authorization: Bearer <token>` (external actors); `Sec-WebSocket-Protocol: deck-terminal.{token}` or `X-Synth-City-Terminal-Token` (Agent Bridge) | External operational routes require valid bearer token; `interactive` terminal tokens fail closed (`503`) | Same, with `interactive` terminal tokens and external actor lifecycle governed by operator/Director checks |

Key details of these guards:

- **Constant-time token comparison:** `require_operator` checks for an unconfigured `OPERATOR_TOKEN` first (`503`), then missing header (`401`), then compares UTF-8 bytes with `hmac.compare_digest`.
- **Ambiguous wake credentials:** `POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check` rejects requests that supply both `X-Synth-City-Operator-Token` and `X-Synth-City-Session-Token` with `400 wake_principal_ambiguous`.
- **Browser token storage:** The frontend stores the Director key only in `window.sessionStorage` for the current browser tab. Closing the tab clears it; clearing it in the UI broadcasts a window event to hide Director-only controls.

See [API Overview — Authentication and Headers](/api/#authentication-and-headers) for the exact route-by-route header contract.

## Kernel-backed Agent Mail pane binding (Linux)

When an agent registers through `POST /api/v1/agent-mail/agent/register`, Synth City does not trust a self-reported PID or pane ID. Inside the live request handler, `backend/app/utils/peer_process.py`:

1. Looks up the caller's loopback TCP socket inode in `/proc/net/tcp` (IPv4) or `/proc/net/tcp6` (IPv6) while the socket is in `ESTABLISHED` state.
2. Finds the process owning that socket via `/proc/<pid>/fd`, walks up to **32** parent processes via `/proc/<pid>/stat`, and matches the enclosing `tmux` pane.
3. Records the pane PID and kernel process start time on the `MailAgentSession`, returning a per-session capability token stored only as a hash (`capability_token_hash`).

On subsequent requests carrying `X-Synth-City-Session-Token` (when `MAIL_CAPABILITY_TOKENS_REQUIRED=true`, the default):

- Closed sessions return `401 session_token_closed`.
- Offline mailboxes or slot-bound sessions whose bound pane PID/start-time is no longer alive return `401 session_token_stale`.
- Slot-restricted routes refuse unbound sessions with `403 session_not_slot_bound`.

**Non-Linux caveat:** macOS and Windows do not expose Linux `/proc/net/tcp` or `/proc/<pid>/stat`. On those platforms, agents register unbound and `MAIL_CAPABILITY_TOKENS_REQUIRED=true` cannot authenticate slot-bound sessions.

## Live terminals and attachments (Agent Bridge)

- **Single-use 30-second tokens:** `GET /api/v1/agent-bridge/token?target=...&purpose=...` issues a 30-second, single-use grant bound to one `(target, purpose)` pair (`readonly`, `interactive`, or `attachment`) with `Cache-Control: no-store`.
  - Issuing an `interactive` token requires `require_operator` (`X-Synth-City-Operator-Token`).
  - Issuing a `readonly` or `attachment` token does not require `OPERATOR_TOKEN`.
- **WebSocket handshake:** `WS /api/v1/agent-bridge/sessions/{target}/terminal?mode=readonly|interactive` requires the token in `Sec-WebSocket-Protocol: deck-terminal.{token}` (never in query parameters). If an `Origin` header is present, its host must match the request `Host` header or loopback (`localhost`, `127.0.0.1`, `[::1]`), otherwise the socket closes with code `4403`. Invalid, expired, or mismatched-purpose tokens close with `4401`.
- **Attachments:** Upload, list, and delete routes require `X-Synth-City-Terminal-Token` (single-use `attachment` grant) plus the same-origin check when `Origin` is present. `POST .../attachments/{attachment_id}/paste` additionally requires `require_mail_session_or_operator`; an MCP session may only paste into its own verified live pane (`403 attachment_target_not_owned`).
- **Session spawn & kill:** `DELETE /api/v1/agent-bridge/sessions/{target}` always requires `require_operator`. `POST /api/v1/agent-bridge/sessions` accepts `require_mail_session_or_operator`, but an authenticated MCP agent session may only start a `plain` session of its own provider in its own repository with no launch overrides (`403 operator_spawn_override_required` otherwise).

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
2. **Keep loopback binding behind a trusted proxy or tunnel:** Bind `uvicorn` to `127.0.0.1` unless you explicitly expose it over a trusted private network. Set `CORS_ORIGINS` only to origins that legitimately host the UI (note that `CORSMiddleware` in `backend/app/main.py` hardcodes `allow_credentials=False`).
3. **Separate controller and agent OS users:** Run the backend as a dedicated controller user and agents as a dedicated unprivileged agent user. Set `HARNESS_AGENT_USER=<agent-user>` in `backend/.env` so Harnesses pages default to the agent user's `~/.claude` while keeping backups and Synth City state in the controller's home.
4. **Scope `sudoers` tightly:**
   - For cross-user live terminals, add only the command-scoped `Defaults!<tmux> !use_pty` rule (see [Terminals when agents run as another user](/features/agent-bridge#terminals-when-agents-run-as-another-user)).
   - If you enable `TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`, install `/etc/albiex-synth-city/agent-config.json` as `root:root` mode `0644` (or `root:<shared-group>` mode `0640` readable by both the controller and agent users) with non-group/world-writable parent directories (see [Environment Variables — Workspace trust helper policy](/reference/environment-variables#workspace-trust-helper-policy-etc-albiex-synth-city-agent-config-json)).
5. **Keep `MAIL_CAPABILITY_TOKENS_REQUIRED=true` on Linux** and never set `TEST_INSTANCE=true` outside isolated E2E test runs.
6. **Protect GitHub credentials:** Prefer least-privilege repository tokens or a dedicated GitHub App (`GITHUB_APP_ID` + `GITHUB_APP_PRIVATE_KEY_PATH`), and never expose `backend/.env` or `GITHUB_COORDINATION_HOLD_PATHS` to agent accounts.

## Coming in v4.5

Multi-user authentication and governance are **not** shipped in v4.4.4. The following capabilities are planned for **v4.5** — see the [Roadmap](https://github.com/albiexai/synth-city/blob/master/ROADMAP.md):

- Named users, roles, and GitHub sign-in replacing the single shared Director key
- Per-team Directors in the UI
- Built-in installation health checks (`synth-city doctor`)

## See also

- [API Overview — Authentication and Headers](/api/#authentication-and-headers)
- [Environment variables and configuration](/reference/environment-variables)
- [Deployment with separate controller and agent users](/features/agent-teams#deployment-with-separate-controller-and-agent-users)
- [Troubleshooting](/guide/troubleshooting)
