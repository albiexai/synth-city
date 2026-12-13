# Plans API

Browse and search implementation plans for Claude Code and Codex CLI.

## Authentication and Scope

- **Router guard (`SCOPED`):** Read-only. With sign-in off, no operator token is required. With sign-in on, reads need a signed-in admin or the emergency key.
- **Harness scope (`X-Harness-Scope-User`):** Reads follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

All four routes accept an optional `provider` query parameter (`claude-code` or `codex-cli`, default `claude-code`) and an optional `project_path` query parameter.

### List Plans

```http
GET /api/v1/plans?project_path={path}&provider={claude-code|codex-cli}
```

**Response:**

```json
{
  "plans": [
    {
      "filename": "2026-03-03-feature-plan.md",
      "slug": "2026-03-03-feature-plan",
      "title": "Feature Plan",
      "excerpt": "Summary of the plan...",
      "modified_at": "2026-03-03T10:00:00Z",
      "size_bytes": 12345,
      "source": "claude-code",
      "source_label": "Claude Code plan file"
    }
  ],
  "total": 10
}
```

### Get Plan Stats

```http
GET /api/v1/plans/stats?project_path={path}&provider={claude-code|codex-cli}
```

Returns aggregate plan counts and total size.

### Search Plans

```http
GET /api/v1/plans/search?q={query}&project_path={path}&provider={claude-code|codex-cli}
```

Search plans by title or content (`q` must be at least 1 character).

### Get Plan Detail

```http
GET /api/v1/plans/{filename}?project_path={path}&provider={claude-code|codex-cli}
```

Returns full plan content with linked sessions.
