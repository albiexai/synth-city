# Config API

Manage Claude Code configuration across all scopes. Codex CLI uses a separate TOML-backed config API because its file format and safety rules differ from Claude Code JSON settings.

## Authentication and Scope

With sign-in off, the Director key (`X-Synth-City-Operator-Token`) satisfies Admin, Team Director and Settings authority, and reads need no credential unless this page says otherwise. With sign-in on, see the [v4.5 API authority inventory](/api/v4.5-authority).

- **Claude Code (`/api/v1/config/*`, `SCOPED_ROUTE_GUARD`):** Write methods (`PUT`, `POST`) need Settings authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env` (with sign-in on, a signed-in admin or the emergency key). With sign-in on, reads need an admin; reads follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).
- **Raw file reads (`require_operator_for_file_access`):** `GET /api/v1/config/raw`, `GET /api/v1/codex-config/file`, and `GET /api/v1/codex-config/raw` need Admin authority: `X-Synth-City-Operator-Token` on **GET** whenever `OPERATOR_TOKEN` is configured (with sign-in on, a signed-in admin or the emergency key), and enforce strict path allowlists (`403 path_not_allowed` on Claude raw reads; `400` on disallowed Codex paths).
- **Codex CLI (`/api/v1/codex-config*`, `ROUTE_GUARD`):** Write methods (`PATCH`, `PUT`) need Settings authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured (with sign-in on, a signed-in admin or the emergency key); operates on the controller user's `$CODEX_HOME` only (does not use `X-Harness-Scope-User`).

## Endpoints

### List Config Files

```http
GET /api/v1/config/files?project_path={path}
```

Returns all configuration file paths with their existence status.

### Get Merged Config

```http
GET /api/v1/config?project_path={path}
```

Returns the merged configuration from all scopes (with sensitive values masked).

**Response:**

```json
{
  "settings": { ... },
  "mcp_servers": { ... },
  "hooks": { ... },
  "permissions": { ... },
  "commands": [ ... ],
  "agents": [ ... ]
}
```

### Get Raw File Content

```http
GET /api/v1/config/raw?path={file_path}
```

Returns the raw content of an allowlisted configuration file (user files under `~/.claude/` or `~/.claude.json`, or files inside registered project directories). Requires Admin authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured, or a signed-in admin with sign-in on; disallowed paths return `403 path_not_allowed`.

### Get Settings by Scope

```http
GET /api/v1/config/settings/{scope}?project_path={path}
```

`scope`: `user`, `user_local`, `project`, `local`, or `managed` (`project_path` is required for `project` and `local`).

### Get Resolved Config

```http
GET /api/v1/config/resolved?project_path={path}
```

Returns resolved settings with the effective value and source scope for each key, merged in highest-to-lowest priority order (**Managed → Local → Project → User**).

### Get All Scopes

```http
GET /api/v1/config/scopes?project_path={path}
```

Returns settings from all scopes (`managed`, `user`, `project`, `local`) without merging.

### Update Settings

```http
PUT /api/v1/config/settings
```

**Request Body:**

```json
{
  "scope": "user",
  "settings": { "model": "sonnet" },
  "project_path": "/path/to/project"
}
```

### Validate Settings

```http
POST /api/v1/config/validate-settings
```

Validates permission patterns without saving.

**Request Body:**

```json
{
  "settings": { "permissions": { "allow": ["Bash(npm run *)"] } }
}
```

## Codex Config Endpoints

### Get Codex Config Summary

```http
GET /api/v1/codex-config
```

Returns safe Codex config metadata, summary values, `profile_resolution` (default/active profile and profile-file diagnostics), and parse errors. The full parsed TOML config is not returned automatically.

### List Codex Config Files

```http
GET /api/v1/codex-config/files
```

Returns `$CODEX_HOME/config.toml`, profile config files, and rules files. Auth, history, cache, and log files are not exposed as raw config files.

### Get Raw Codex File

```http
GET /api/v1/codex-config/file?path={file_path}
GET /api/v1/codex-config/raw?path={file_path}
```

Returns raw content only for safe allowlisted files under `$CODEX_HOME` (`/codex-config/raw` aliases `/codex-config/file`). Both require Admin authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured, or a signed-in admin with sign-in on.

### Update Codex Settings

```http
PATCH /api/v1/codex-config
PUT /api/v1/codex-config
```

Both routes accept `CodexConfigUpdateRequest` and update allowlisted Codex settings and feature overrides using a TOML writer that preserves formatting where possible. A backup is created before writing and the file is parsed before save.

**Request Body:**

```json
{
  "settings": {
    "model": "gpt-5.4",
    "model_reasoning_effort": "high",
    "sandbox_mode": "workspace-write",
    "approval_policy": "on-request"
  },
  "features": {
    "multi_agent": true
  }
}
```

Supported scalar `settings` keys include:

- `model`
- `model_reasoning_effort`
- `profile`
- `sandbox_mode`
- `approval_policy`
- `search`
- `strict_config`
- `no_alt_screen`

Entries in `features` are written under `[features]`. Boolean values add or update overrides; `null` removes an explicit override so Codex falls back to its default.
