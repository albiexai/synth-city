# Agents API

Manage Claude Code custom agents and skills.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** Agent reads/writes and skill reads follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set). CLI-backed global skill installs (`POST /api/v1/agents/skills/registry/install` with `global_install: true`) run as the controller user in the controller's home directory.

## Agent Endpoints

### List Agents

```http
GET /api/v1/agents?project_path={path}
```

### Get Agent

```http
GET /api/v1/agents/{scope}/{name}?project_path={path}
```

### Create Agent

```http
POST /api/v1/agents?project_path={path}
```

```json
{
  "name": "reviewer",
  "scope": "user",
  "description": "Code review specialist",
  "tools": ["Read", "Grep", "Glob"],
  "disallowed_tools": ["Write", "Bash"],
  "model": "sonnet",
  "permission_mode": "default",
  "skills": ["code-review"],
  "memory": "user",
  "prompt": "You are a code review specialist..."
}
```

Valid `memory` scopes: `none`, `local`, `project`, `user`.

### Update Agent

```http
PUT /api/v1/agents/{scope}/{name}?project_path={path}
```

### Delete Agent

```http
DELETE /api/v1/agents/{scope}/{name}?project_path={path}
```

## Skill Endpoints

### List Skills

```http
GET /api/v1/agents/skills?project_path={path}
```

### Get Skill

```http
GET /api/v1/agents/skills/{location}/{name}?project_path={path}&include_deps={bool}
```

### Check Dependencies

```http
GET /api/v1/agents/skills/{location}/{name}/dependencies?project_path={path}
```

### Install Dependencies

```http
POST /api/v1/agents/skills/{location}/{name}/install?project_path={path}
```

### List Skill Files

```http
GET /api/v1/agents/skills/{location}/{name}/files?project_path={path}
```

### Search Registry

```http
GET /api/v1/agents/skills/registry?query={q}&limit={n}&project_path={path}&force_refresh={bool}
```

### Install from Registry

```http
POST /api/v1/agents/skills/registry/install?project_path={path}
```

```json
{
  "source": "https://skills.sh/owner/skill",
  "skill_names": ["skill-name"],
  "global_install": true
}
```
