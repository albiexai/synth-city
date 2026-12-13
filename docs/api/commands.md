# Commands API

Manage Claude Code slash commands across user, project, and plugin scopes.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Registered projects (`registered_project`):** All five routes validate `project_path` (when provided) against projects registered in Synth City (`403 project_not_registered` otherwise).
- **Harness scope (`X-Harness-Scope-User`):** User-scope commands follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### List Commands

```http
GET /api/v1/commands?project_path={path}
```

**Response:**

```json
{
  "commands": [
    {
      "name": "review",
      "path": "review.md",
      "scope": "user",
      "description": "Code review",
      "allowed_tools": ["Read", "Grep"],
      "content": "Review the current changes..."
    }
  ]
}
```

### Get Command

```http
GET /api/v1/commands/{scope}/{path}?project_path={path}
```

### Create Command

```http
POST /api/v1/commands?project_path={path}
```

**Request Body:**

```json
{
  "name": "review",
  "scope": "user",
  "description": "Code review",
  "allowed_tools": ["Read", "Grep", "Glob"],
  "content": "Review the current changes for bugs and issues."
}
```

### Update Command

```http
PUT /api/v1/commands/{scope}/{path}?project_path={path}
```

**Request Body:**

```json
{
  "description": "Updated description",
  "allowed_tools": ["Read"],
  "content": "Updated content"
}
```

### Delete Command

```http
DELETE /api/v1/commands/{scope}/{path}?project_path={path}
```
