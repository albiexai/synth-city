# Backup & Restore

Create and manage Claude Code configuration backups with selective restore at **Harnesses → Claude Code → Backup & restore** (`/harnesses/claude-code/backup`).

::: danger Does NOT back up Albiex Synth City's database or factory state
Backup & Restore archives **Claude Code configuration files only** (plus redacted Codex exports via the API). It does **not** back up Albiex Synth City's SQLite database (`backend/synth_city.db`), factory state (teams, campaigns, work items, Agent Mail messages, retrospectives), or `backend/.env`.

To back up factory state safely while Synth City is running, use SQLite's online `.backup` command and copy `backend/.env` separately (preserving restricted file permissions):

```bash
sqlite3 backend/synth_city.db ".backup /path/to/synth_city-$(date +%Y%m%d).db"
```
:::

## Overview

The **Backup & Restore** UI page is available for **Claude Code only** (`/harnesses/claude-code/backup`). It creates ZIP archives of Claude Code user and/or project configuration, inspects restore plans and external dependencies, and restores allowlisted Claude configuration files.

These archives are not backups of the Synth City database. A [backup of the database](/guide/upgrades-and-backups) holds Supervisor chat messages of up to 30 days until you delete it.

**Codex CLI** does not have a Backup UI page; redacted Codex exports are **API-only** (`POST /api/v1/backup/create` with `"scope": "codex"`), and automatic restore into `$CODEX_HOME` is always refused.

## How to Use (Claude Code)

### Creating a Backup

Click **Create Backup** to open the 4-step wizard:

1. **Name** — enter a backup name (the placeholder suggests `backup-user-YYYYMMDD`) and an optional description
2. **Scope** — choose what to archive:
   - **User** — user settings, installed skills with dependencies, plugins configuration, custom commands and agents, and user MCP server configurations
   - **Project** — the active registered project's `.claude/` directory, `.mcp.json`, and `CLAUDE.md`
   - **Complete** (API scope `full`) — both User and Project scopes combined *(**Project** and **Complete** require an active registered project)*
3. **Confirm** — review backup name, scope, description, and project path, then create the ZIP archive
4. **Complete** — view archive size, summary, and detected external dependencies

### Restoring from Backup

Click **Restore** on a Claude Code backup to open the 6-step restore wizard:

1. **Select** — review the backup's details and recorded scope
2. **Contents** — inspect the files and manifest inside the ZIP archive
3. **Components** — choose which components to restore
4. **Dependencies** — review missing plugins, skills, or MCP server dependencies and optional dependency installation
5. **Confirm** — review warnings and confirm the restore
6. **Complete** — view restored, skipped, and failed items

::: warning
Restoring overwrites existing configuration files for the selected components. Create a backup of your current configuration first if needed. For safety, restore validates archive containment and only writes allowlisted Claude configuration paths (`.claude.json`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, and files inside `.claude/`).
:::

### Managing Backups

- **Download** — save the ZIP archive to your local machine
- **Delete** — remove a backup archive from the system

Stat cards at the top show **Total Backups**, combined size, and backups with external dependencies.

## Configuration and Access

Backups are stored in the controller user's `~/.albiex-synth-city/backups/` directory as ZIP archives containing a JSON manifest with metadata, component list, and dependency information.

- **Director key:** Creating backups, restoring, validating, installing dependencies, and deleting backups require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Registered projects only:** Project-scoped restore plans (`GET /api/v1/backup/{backup_id}/plan`) and restores (`POST /api/v1/backup/{backup_id}/restore`) only accept project folders registered in Synth City; unregistered paths return `403 project_not_registered`.
- **Controller home only:** Backups always read from and restore to the **controller user's** home directory (`~/.claude/` and `~/.albiex-synth-city/backups/`); the Backup router does not use `X-Harness-Scope-User`.

## Codex Export Scope (API-Only)

Redacted Codex exports (`POST /api/v1/backup/create` with `"scope": "codex"`) include redacted `config.toml`, redacted `*.config.toml` profile files, redacted `rules/*.rules` files, and redacted provider inventory metadata.

Codex exports exclude `auth.json`, `history.jsonl`, `models_cache.json`, SQLite state, SQLite sidecar files, raw prompt text, and raw cache payloads. The restore plan endpoint (`GET /api/v1/backup/{backup_id}/plan`) can inspect a Codex archive and explain why restore is blocked, but Albiex Synth City always refuses automatic Codex restore because exports intentionally omit provider state and Codex has no provider-owned restore contract.

## Tips

- **Back up both configuration and `backend/synth_city.db`** before major upgrades or config changes.
- The dependency checker warns about plugins or skills whose external packages need to be installed before or after restoring.
- Backups record platform metadata — restore warnings may appear when moving archives between operating systems.
