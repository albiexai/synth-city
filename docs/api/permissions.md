# Permissions API

Manage Claude Code allow/ask/deny permission rules and permission settings.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** User-scope rules and settings follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### List Rules

```http
GET /api/v1/permissions?project_path={path}
```

**Response:**

```json
{
  "rules": [
    { "id": "abc123", "type": "allow", "pattern": "Bash(npm run *)", "scope": "user" }
  ],
  "settings": {
    "defaultMode": "default",
    "additionalDirectories": [],
    "disableBypassPermissionsMode": false
  }
}
```

### Get Rules by Scope

```http
GET /api/v1/permissions/scope/{scope}?project_path={path}
```

`scope`: `user` or `project`.

### Add Rule

```http
POST /api/v1/permissions?project_path={path}
```

```json
{ "type": "allow", "pattern": "Bash(npm run *)", "scope": "user" }
```

### Update Rule

```http
PUT /api/v1/permissions/{rule_id}?scope={scope}&project_path={path}
```

```json
{ "type": "deny", "pattern": "Write(*.env)" }
```

### Delete Rule

```http
DELETE /api/v1/permissions/{rule_id}?scope={scope}&project_path={path}
```

### Update Settings

```http
PUT /api/v1/permissions/settings?scope={scope}&project_path={path}
```

```json
{
  "defaultMode": "plan",
  "additionalDirectories": ["/tmp/workspace"],
  "disableBypassPermissionsMode": true
}
```

Valid `defaultMode` values for this route are `default`, `acceptEdits`, `dontAsk`, and `plan` (other values return `400`). To set `auto`, `bypassPermissions`, or `delegate`, update `permissions.defaultMode` via `PUT /api/v1/config/settings`.
