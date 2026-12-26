# Upgrades and Factory Backups

This guide covers backing up a **v4.x** Albiex Synth City installation, upgrading between v4.x releases, and rolling back safely if needed.

::: info Upgrading from Claude Deck v3.1 to v4.0.0+?
Version 4.0.0 renamed the database (`claude_registry.db` → `synth_city.db`), data directory (`~/.claude-registry` → `~/.albiex-synth-city`), environment variables (`CLAUDE_DECK_*` → `SYNTH_CITY_*`), and Agent Mail tools (`deck_*` → `synth_city_*`). Follow [Moving to Albiex Synth City v4.0.0](/guide/migration-v4) for that one-time migration and its full backup/restore contract.
:::

## Factory backups vs harness configuration backups

Synth City has two distinct kinds of backup:

| Backup type | What it covers | How to take it |
|---|---|---|
| **Factory backup (this guide)** | SQLite database (`backend/synth_city.db`), host config (`backend/.env`, optional `/etc/albiex-synth-city/agent-config.json`), and controller data (`~/.albiex-synth-city/`) | `sqlite3 ".backup ..."` + file backup on the host |
| **Harness config backup ([Backup & Restore](/features/backup))** | Claude Code user/project files (`~/.claude/`, `~/.claude.json`, `.claude/`, `.mcp.json`, `CLAUDE.md`) stored as ZIP archives under `~/.albiex-synth-city/backups/` | **Harnesses → Backup & Restore** in the UI or `/api/v1/backup` |

**Backup & Restore in the UI does not back up `backend/synth_city.db` or `backend/.env`.** Always back up the factory database and host settings on disk before upgrading.

## What to back up

A complete v4.x factory backup consists of:

1. **SQLite database:** `backend/synth_city.db` (or the path set in `DATABASE_URL` in `backend/.env`). Synth City configures SQLite in WAL mode (`journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=15000` ms), so committed transactions can live in `synth_city.db-wal`.
2. **Host configuration and secrets:** `backend/.env` (preserve `0600` permissions on your backup copy) and `/etc/albiex-synth-city/agent-config.json` if you use the two-user workspace trust helper.
3. **Controller data directory:** `~/.albiex-synth-city/`, which contains:
   - `backups/` — ZIP archives created by Backup & Restore and provider-upgrade safety captures
   - `bridge-attachments/` — uploaded Agent Bridge terminal image attachments (or your custom `BRIDGE_ATTACHMENT_DIR`)
   - `provider-upgrades/` and `provider-upgrade-status.json` — durable provider MCP upgrade records
   - `memory-diagnostics.jsonl` (and rotated `memory-diagnostics.jsonl.1`) — opt-in controller memory diagnostic samples (if enabled)

### Taking a safe SQLite backup

The recommended way to back up `backend/synth_city.db` is SQLite's built-in `.backup` command, which produces a single self-consistent snapshot even in WAL mode. Store backups **outside** the repository checkout:

```bash
mkdir -p "$HOME/synth-city-backups"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

# Safe WAL-consistent SQLite snapshot
sqlite3 backend/synth_city.db ".backup '$HOME/synth-city-backups/synth_city.db.$STAMP'"

# Back up host settings (preserve restricted permissions)
if [ -f backend/.env ]; then
  install -m 600 backend/.env "$HOME/synth-city-backups/backend.env.$STAMP"
fi

# Back up controller data directory
if [ -d "$HOME/.albiex-synth-city" ]; then
  tar -czf "$HOME/synth-city-backups/albiex-synth-city.$STAMP.tar.gz" -C "$HOME" .albiex-synth-city
fi
```

If `sqlite3` is not installed, **stop Synth City first** and copy `backend/synth_city.db`, `backend/synth_city.db-wal`, and `backend/synth_city.db-shm` together as one set. Never copy only `synth_city.db` while a `-wal` file exists.

## Upgrading between v4.x releases

1. **Let active work settle and stop Synth City.**
   Wait for running teams to reach a safe stopping point (or pause/stop them), then stop the server completely (`./scripts/dev.sh stop`, or stop your service unit).
   Do **not** run `git checkout` or `./scripts/install.sh` while `./scripts/dev.sh` is running — `uvicorn --reload` can reload new backend code mid-update against half-installed dependencies.

2. **Back up the database, `backend/.env`, and `~/.albiex-synth-city/`.**
   Run the backup commands in [Taking a safe SQLite backup](#taking-a-safe-sqlite-backup) while the server is stopped. Optionally create a harness backup in **Harnesses → Backup & Restore** if you also plan to modify Claude Code files.

3. **Update the repository and reinstall dependencies.**

   ```bash
   git fetch --tags
   git checkout v4.6.0
   ./scripts/install.sh
   ```

   If you run from `master` instead of a release tag, use `git pull --ff-only` followed by `./scripts/install.sh`.

4. **Rebuild static assets (production / built frontend installs only).**

   ```bash
   ./scripts/build.sh
   ```

5. **Start Synth City and verify health.**
   Start `./scripts/dev.sh` (or your service unit), then check both health endpoints:

   ```bash
   curl -fsS http://127.0.0.1:8000/health
   curl -fsS http://127.0.0.1:8000/api/v1/health
   ```

   Confirm `"status": "running"` on `/health`, `"status": "ok"` and `"health": "ok"` on `/api/v1/health`, and check `GET /api/v1/health/findings` if `"health"` is `"degraded"`.

   With sign-in on, `/health` returns only `{"status": "running"}`, and `/api/v1/health` and `/api/v1/health/findings` require a signed-in user. See [Installation health](/guide/installation-health#sign-in-off-vs-sign-in-on).

### Upgrading to v4.6

The v4.6 upgrade keeps sign-in in the state you had. With sign-in off, the factory keeps working as in v4.5. Read the Compatibility section of the [v4.6.0 changelog](/changelog) before you upgrade.

- **Supervisor owners.** On first start, an existing Supervisor actor gets an owner only when that is unambiguous: the only active user, or the same single Director on every team it is bound to. Other external actors stay unowned and keep their v4.5 Agent Mail. An admin can assign an eligible owner in the admin view of the Supervisor page.
- **Dedicated installations.** Managed Supervisors and the group-access restore of a Dedicated workspace reset need this release's `agent-tmux` and `agent-config` helpers. Install them from `scripts/product-factory/` together with the controller, the same way you installed them first, then run **Installation health** to confirm the agent terminal check passes.
- **Terminal and Android clients.** Update the terminal client together with the controller: the v4.5.0 client cannot read work items in the new `deferred` category. The Android app needs this release and sign-in on (see [Users and team Directors](/guide/users-and-team-directors)).

### Upgrading to v4.5

The v4.5 upgrade keeps GitHub sign-in off until an admin configures it, so the factory keeps working as before with the existing operator key. One exception: actions that go through the route-authority check (Admin, Team Director and User actions, and Settings authority writes when a key is configured) refuse a request that carries a current Agent Mail session with `403 director_action_not_via_mail`, even with a valid operator key. Routes that keep a direct operator-key check, such as `GET /api/v1/health/memory-diagnostics`, are not affected. Routes whose authority admits an eligible Mail session keep that path, for example a current MCP session pasting into its own live pane. The Agent Mail MCP server never sends the operator key, so agents that use it are not affected. On first start, the upgrade creates the bootstrap admin and makes it a Director of the existing teams. See [Upgrading or turning on sign-in](/guide/users-and-team-directors#upgrading-or-turning-on-sign-in).

### What happens automatically on startup

Do **not** delete `backend/synth_city.db` during an upgrade. During FastAPI startup (`backend/app/main.py`):

- `init_db()` applies additive schema changes (new tables, columns, indexes, and one-time data migrations) in place. It also makes sure the bootstrap admin exists.
- `upgrade_providers()` checks and resumes any pending durable Agent Mail MCP provider upgrades (recording status in `~/.albiex-synth-city/provider-upgrade-status.json`).
- Expired Agent Bridge attachments beyond `BRIDGE_ATTACHMENT_RETENTION_DAYS` are pruned.
- Orphaned terminal PTY relay processes from a prior run are cleaned up (unless `TEST_INSTANCE=true`).

## Rolling back a v4.x upgrade

Startup schema migrations are forward-only; Synth City does not downgrade a migrated database in place. To roll back to an earlier v4.x version, restore the backup taken before the upgrade:

::: warning From v4.7 to v4.6.1
v4.6.1 ignores "blocked by" links and starts every ready issue. First follow [Check before going back](/guide/dependencies#check-before-going-back). A restored backup brings back its own pause setting: if dispatch was not paused when you took it, v4.6.1 starts work at once.
:::

1. **Stop Synth City completely** (`./scripts/dev.sh stop` or your service unit).
2. **Check out the previous release and reinstall dependencies:**

   ```bash
   git checkout <previous-tag>
   ./scripts/install.sh
   ```

   Run `./scripts/build.sh` as well if you serve the built frontend.

3. **Remove stale SQLite WAL sidecar files before restoring the database:**

   ```bash
   rm -f backend/synth_city.db-wal backend/synth_city.db-shm
   cp "$HOME/synth-city-backups/synth_city.db.<stamp>" backend/synth_city.db
   ```

   ::: danger Always delete `-wal` and `-shm` before replacing `synth_city.db`
   Leaving `-wal` or `-shm` files from the newer release alongside a restored `synth_city.db` can corrupt the database when SQLite next opens it.
   :::

4. **Restore `backend/.env` or `~/.albiex-synth-city/`** only if you changed them after taking the backup (keep `chmod 600 backend/.env`).
5. **Start Synth City** and re-check `/health` and `/api/v1/health`.

Any work items, Agent Mail messages, or audit records written after the backup timestamp are lost when rolling back. Harness configuration files (such as `~/.claude/`) are not reverted by restoring `synth_city.db`; restore those separately from **Harnesses → Backup & Restore** if needed.

## See also

- [Installation](/guide/installation)
- [Moving to Albiex Synth City v4.0.0](/guide/migration-v4)
- [Environment variables and configuration](/reference/environment-variables)
- [Backup & Restore (Claude Code configuration)](/features/backup)
- [Troubleshooting](/guide/troubleshooting)
