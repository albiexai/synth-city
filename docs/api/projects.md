# Projects API

Register, discover, browse, and select local project directories tracked by Albiex Synth City's Harnesses pages.

## Authentication and Path Containment

- **Router guard (`ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **No harness user scoping:** Unlike `SCOPED_ROUTE_GUARD` routers, `/api/v1/projects*` always resolves paths against the controller user's home directory (`~`).
- **Home-directory containment:** `POST /api/v1/projects`, `POST /api/v1/projects/discover`, and `GET /api/v1/projects/browse` resolve symlinks first (`os.path.realpath`) and reject any path outside the controller user's home directory with `403 Path must be within your home directory` (or `400 Invalid path`).
- **Registered-project enforcement:** Registering a folder here satisfies the `registered_project` dependency enforced by project-scoped routes in [Memory](/api/memory), [Commands](/api/commands), and [Backup](/api/backup) plan/restore (unregistered paths return `403 project_not_registered`).

## Endpoints

### List Projects

```http
GET /api/v1/projects
```

Returns all tracked projects ordered by `last_accessed` descending:

```json
{
  "projects": [
    {
      "id": 1,
      "name": "my-app",
      "path": "/home/user/repos/my-app",
      "source": null,
      "is_active": true,
      "last_accessed": "2026-10-01T12:00:00",
      "created_at": "2026-09-20T09:30:00"
    }
  ]
}
```

### Add Project

```http
POST /api/v1/projects
```

Registers a project folder (or updates `name` and `last_accessed` if `path` is already tracked). `path` must resolve inside the controller user's home directory (`403` otherwise).

```json
{
  "name": "my-app",
  "path": "/home/user/repos/my-app"
}
```

Returns the created or updated `ProjectResponse` object (`200 OK`).

### Discover Projects

```http
POST /api/v1/projects/discover
```

Scans `base_path` and its immediate non-hidden subdirectories for project candidates without writing them to the database. `base_path` must resolve inside the controller user's home directory (`403` otherwise).

```json
{
  "base_path": "~/repos"
}
```

Returns `{"discovered": [{"name", "path", "source"}, ...]}` where `source` is:
- `configured` — contains a `.claude/` directory or `.mcp.json` file;
- `session_history` — has a matching folder under `~/.claude/projects/`;
- `directory` — regular subdirectory without Claude metadata.

### Browse Directory

```http
GET /api/v1/projects/browse?path=~
```

Lists non-hidden immediate subdirectories of `path` (default `~`) for the UI directory picker.

- Returns `{"path": "...", "parent": "..." | null, "directories": [...]}`. `parent` is `null` when `path` is the home directory itself.
- Returns `403` if `path` resolves outside the home directory or lacks read permission; `404` if `path` is not a directory.

### Get Active Project

```http
GET /api/v1/projects/active
```

Returns the currently active `ProjectResponse`, or `404 No active project set` when working in global scope.

### Set Active Project

```http
PUT /api/v1/projects/active
```

Sets the active project context by tracked project ID:

```json
{
  "project_id": 1
}
```

Returns the activated `ProjectResponse`, or `404 Project not found`.

### Clear Active Project

```http
DELETE /api/v1/projects/active
```

Deactivates all projects (switches back to global scope) and returns `{"message": "Active project cleared"}`.

### Remove Project

```http
DELETE /api/v1/projects/{project_id}
```

Removes a project from tracking (does not delete files on disk). Returns `{"message": "Project removed successfully"}` or `404 Project not found`.

### Get Project Config

```http
GET /api/v1/projects/{project_id}/config
```

Returns the tracked project record alongside its merged Claude Code configuration (`{"project": ProjectResponse, "config": MergedConfig}`), or `404 Project not found`.
