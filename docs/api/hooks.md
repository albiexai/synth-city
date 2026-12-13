# Hooks API

Manage Claude Code event-triggered hooks.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** User-scope hooks follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### List Hooks

```http
GET /api/v1/hooks?project_path={path}
```

Returns all hooks present in user and (if `project_path` is provided) project `settings.json`.

**Response:**

```json
{
  "hooks": [
    {
      "id": "abc123",
      "event": "PreToolUse",
      "matcher": "Bash",
      "type": "command",
      "command": "npm run lint",
      "scope": "user"
    }
  ]
}
```

### Get Hooks by Event

```http
GET /api/v1/hooks/{event}?project_path={path}
```

`VALID_HOOK_EVENTS` accepted by `POST` and `PUT` on this router: `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `Stop`, `SessionStart`, `SessionEnd`, `UserPromptSubmit`, `PermissionRequest`, `Notification`, `SubagentStart`, `SubagentStop`, `PreCompact`. *(To write hooks for the remaining 14 Claude Code lifecycle events, use `PUT /api/v1/config/settings`.)*

### Create Hook

```http
POST /api/v1/hooks?project_path={path}
```

**Request Body (`command` example):**

```json
{
  "event": "PreToolUse",
  "matcher": "Bash",
  "type": "command",
  "command": "npm run lint",
  "scope": "user"
}
```

**Request Body (`http` example):**

```json
{
  "event": "Notification",
  "type": "http",
  "url": "https://example.invalid/hooks/notify",
  "headers": { "X-Custom": "value" },
  "allowedEnvVars": ["MY_WEBHOOK_TOKEN"],
  "scope": "user"
}
```

Supported `type` values: `command` (requires `command`), `prompt` (requires `prompt`), `agent` (optional `prompt` and `model`), and `http` (requires `url`, forbids `command`/`prompt`, optional `headers` and `allowedEnvVars`). Optional fields across types include `matcher`, `async_` (written out as `"async"` in `settings.json`; sending `"async"` in the request JSON is ignored), `statusMessage`, `once`, and `timeout`.

### Update Hook

```http
PUT /api/v1/hooks/{hook_id}?scope={scope}&project_path={path}
```

Accepts partial updates for `event`, `matcher`, `type`, `command`, `prompt`, `model`, `async_` (persisted as `"async"` in `settings.json`), `statusMessage`, `once`, `timeout`, `url`, `headers`, and `allowedEnvVars`.

### Delete Hook

```http
DELETE /api/v1/hooks/{hook_id}?scope={scope}&project_path={path}
```
