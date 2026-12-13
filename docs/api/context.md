# Context API

Monitor Claude Code context window usage across active sessions.

## Authentication and Scope

- **Router guard (`SCOPED`):** Read-only. With sign-in off, no operator token is required. With sign-in on, reads need a signed-in admin or the emergency key.
- **Harness scope (`X-Harness-Scope-User`):** Reads follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### Get Active Sessions

```http
GET /api/v1/context/active
```

Returns recently active sessions with context window usage percentages.

**Response:**

```json
{
  "sessions": [
    {
      "session_id": "abc123",
      "project_name": "my-project",
      "context_percentage": 72.5,
      "is_active": true
    }
  ]
}
```

### Analyze Session Context

```http
GET /api/v1/context/{project_folder}/{session_id}
```

Returns detailed context analysis for a specific session.
