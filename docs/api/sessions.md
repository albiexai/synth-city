# Sessions API

Query Claude Code session transcripts and dashboard statistics.

## Authentication and Scope

- **Router guard (`SCOPED`):** Read-only. With sign-in off, no operator token is required. With sign-in on, reads need a signed-in admin or the emergency key.
- **Harness scope (`X-Harness-Scope-User`):** Reads follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### List Projects

```http
GET /api/v1/sessions/projects
```

Returns all projects with session counts.

### List Sessions

```http
GET /api/v1/sessions?project_folder={folder}&limit={n}&sort_by={date|size}&sort_order={asc|desc}
```

`limit`: 1–100 (default 50). `sort_by`: `date` (default) or `size`. `sort_order`: `desc` (default) or `asc`.

**Response:**

```json
{
  "sessions": [
    {
      "id": "abc123",
      "project_folder": "my-project",
      "project_name": "My Project",
      "summary": "Implemented feature X",
      "modified_at": "2026-03-03T10:00:00Z",
      "size_bytes": 45678,
      "total_messages": 24,
      "total_tool_calls": 12
    }
  ],
  "total": 150
}
```

### Get Dashboard Stats

```http
GET /api/v1/sessions/dashboard/stats
```

Returns aggregate session statistics: `total_sessions`, `sessions_today`, `sessions_this_week`, `most_active_project`, and `total_messages`.

### Get Session Detail

```http
GET /api/v1/sessions/{project_folder}/{session_id}?page={n}
```

Returns full session with paginated conversations (5 prompts per page).
