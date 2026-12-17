# Backup API

Create, restore, and manage Claude Code configuration backups and redacted Codex CLI exports.

::: warning Does not back up factory state
This API archives Claude Code configuration files (and redacted Codex exports) on the controller user's home directory only. It does **not** back up `backend/synth_city.db` or `backend/.env`.
:::

## Authentication and Scope

- **Router guard (`ROUTE_GUARD`):** All write methods (`POST`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Registered projects (`registered_project`):** `GET /api/v1/backup/{backup_id}/plan` and `POST /api/v1/backup/{backup_id}/restore` validate `project_path` against projects registered in Synth City (`403 project_not_registered` otherwise).
- **Controller home only:** Backups read from and restore to the controller user's home directory (`~/.albiex-synth-city/backups/` and `~/.claude/`); this router does not use `X-Harness-Scope-User`.

## Endpoints

### List Backups

```http
GET /api/v1/backup/list
```

### Create Backup

```http
POST /api/v1/backup/create
```

```json
{
  "name": "pre-migration",
  "scope": "full",
  "description": "Backup before major config change",
  "project_path": "/path/to/project"
}
```

Valid `scope` values: `user`, `project`, `full`, or `codex`. `project_path` is required for `project` and `full`. Use `"scope": "codex"` for a redacted, export-only Codex archive.

### Get Backup

```http
GET /api/v1/backup/{backup_id}
```

### Get Contents

```http
GET /api/v1/backup/{backup_id}/contents
```

Returns list of files in the backup archive.

### Get Manifest

```http
GET /api/v1/backup/{backup_id}/manifest
```

Returns full metadata including dependencies and component lists.

### Get Restore Plan

```http
GET /api/v1/backup/{backup_id}/plan?project_path={path}
```

Analyzes what will be restored and identifies missing dependencies. `project_path`, if provided, must be a registered project (`403 project_not_registered` otherwise).

### Validate Backup

```http
POST /api/v1/backup/{backup_id}/validate
```

### Download

```http
GET /api/v1/backup/{backup_id}/download
```

Returns the ZIP archive file (`application/zip`).

### Restore

```http
POST /api/v1/backup/{backup_id}/restore?project_path={path}
```

Claude Code backups are restored only to allowlisted Claude configuration paths inside the target directory (`.claude.json`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, and files inside `.claude/`). `project_path`, if provided, must be a registered project (`403 project_not_registered` otherwise). Codex backups refuse automatic restore and return an explicit failure because the archive excludes auth, history, cache, SQLite state, raw prompt text, and raw cache payloads.

When this installation has no matching record of creating the archive, restoring configuration that contains hook or MCP commands requires confirmation before any files are written. The response has `success: false` and `confirmation_required` containing the commands to review and a `token`. After the operator confirms, repeat the same request with that value in `confirmation_token`. Changes to the archive, target, or selection require a fresh review. Dry runs leave files untouched and require no confirmation.

When a selected plugin manifest references hook or MCP configuration, include its referenced JSON files in the restore selection. The service refuses the restore if a referenced source in an unverified archive cannot be reviewed.
The same review applies when a plugin manifest already installed in the destination references a JSON file in the restore selection.

### Install Dependencies

```http
POST /api/v1/backup/{backup_id}/install-dependencies
```

```json
{
  "install_npm": true,
  "install_pip": true,
  "install_plugins": true,
  "skill_names": null,
  "plugin_names": null
}
```

`install_npm`, `install_pip`, and `install_plugins` each default to `true`. Pass optional `skill_names` or `plugin_names` lists to restrict installation to specific skills or plugins.

Restore files from unverified archives with `install_dependencies: false` and call this endpoint separately. If confirmation is required, the response has `success: false` and `confirmation_required` listing each selected skill and package manager or plugin. After the operator confirms, send the same installation request with `confirmation_token` from that response. Each confirmation applies only to its own restore or install operation.

The install endpoint also requires confirmation when the selected skill folder's regular files differ from those in the verified archive. The service rechecks the reviewed file inventory before launching each selected package manager.
If npm finishes and updates its lockfile or dependency directory, pip can proceed with the reviewed index requirements from a private directory. Changes to other inputs or requirements that need local files require another review.

### Delete

```http
DELETE /api/v1/backup/{backup_id}
```
