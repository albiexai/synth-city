# Memory API

Manage Claude Code memory hierarchy (`CLAUDE.md` files), rules, auto-memory, and `@path` imports.

## Authentication and Scope

With sign-in off, the Director key (`X-Synth-City-Operator-Token`) satisfies Admin, Team Director and Settings authority, and reads need no credential unless this page says otherwise. With sign-in on, see the [v4.5 API authority inventory](/api/v4.5-authority).

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`PUT`, `POST`, `DELETE`) need Settings authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env` (with sign-in on, a signed-in admin or the emergency key). With sign-in on, reads need an admin; `X-Harness-Scope-User` applies to user-scope files and auto-memory (defaulting to `HARNESS_AGENT_USER` when set).
- **File-content reads (`require_operator_for_file_access`):** `GET /api/v1/memory/file` and `GET /api/v1/memory/imports` need Admin authority: `X-Synth-City-Operator-Token` on **GET** whenever `OPERATOR_TOKEN` is configured (with sign-in on, a signed-in admin or the emergency key), and enforce the memory path allowlist (`.md` files under `~/.claude/`, registered project roots, or `/etc/claude-code/CLAUDE.md`; disallowed paths return `403 path_not_allowed`).
- **Registered projects (`registered_project`):** `GET /api/v1/memory/hierarchy`, `GET /api/v1/memory/rules`, `POST /api/v1/memory/rules`, and `GET /api/v1/memory/auto-memory` require any supplied `project_path` to match a project registered in Synth City (`403 project_not_registered` otherwise).

## Memory Files

### Get Hierarchy

```http
GET /api/v1/memory/hierarchy?project_path={path}
```

Returns all memory files organized by scope (`managed`, `user`, `project`, `local`, plus rule files).

### Get File

```http
GET /api/v1/memory/file?file_path={path}&include_imports={bool}
```

Requires Admin authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured, or a signed-in admin with sign-in on.

**Response:**

```json
{
  "path": "/home/user/.claude/CLAUDE.md",
  "exists": true,
  "content": "# My Instructions\n...",
  "imports": ["./coding-standards.md"],
  "frontmatter": {}
}
```

`frontmatter` is always a JSON object (`{}` when the file has no YAML frontmatter).

### Save File

```http
PUT /api/v1/memory/file?file_path={path}
```

```json
{ "content": "# Updated instructions\n..." }
```

### Delete File

```http
DELETE /api/v1/memory/file?file_path={path}
```

## Rules

### List Rules

```http
GET /api/v1/memory/rules?project_path={path}
```

### Create Rule

```http
POST /api/v1/memory/rules?project_path={path}
```

```json
{
  "name": "typescript-rules",
  "content": "Use strict TypeScript.",
  "paths": ["src/**/*.ts"],
  "description": "TypeScript formatting rules"
}
```

## Auto-Memory

### List Auto-Memory Files

```http
GET /api/v1/memory/auto-memory?project_path={path}
```

`project_path` is **required** (omitting it returns `422`) and must name a registered project (`403 project_not_registered` otherwise).

## Imports

### Resolve Import Tree

```http
GET /api/v1/memory/imports?file_path={path}
```

Requires Admin authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured, or a signed-in admin with sign-in on. Returns the full import dependency tree with cycle detection.
