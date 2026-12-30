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

**Images and files of the chat need no backup.** They are in `~/.albiex-synth-city/chat-images-<key>`, or with a dedicated installation in `.chat-images-<key>` in the shared work root. In the first case, an archive of `~/.albiex-synth-city/` holds a copy, which you do not need. After a restore without the folder, messages with images or files that still waited fail with a notice.

The `<key>` comes from the place of the database. After you move the database, its new place gets a new folder, and images that still waited fail with their notice. The old folder stays. You can delete it by hand when no database is at the old place. For SQLite, this command prints the key for the path of a database file. Use the full path without symbolic links:

```bash
printf %s /full/path/to/synth_city.db | sha256sum | cut -c1-16
```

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

## Upgrading to v4.7

v4.7 changes what a factory needs. Read this section before you upgrade.

### What changes

- **Teams and Agent Mail need Linux or WSL.**

  | Platform | What works |
  |---|---|
  | Linux and WSL | Everything |
  | Native Windows | Nothing: the controller does not start. Use WSL |
  | Native macOS | The configuration pages and the link sign-in may work, but nobody has tried them. Teams and Agent Mail do not work. With the Bash that macOS ships, `./scripts/dev.sh` stops the servers at once, so start them by hand. [#2616](https://github.com/albiexai/synth-city/issues/2616) tracks native macOS |

- **Agent Mail is for team agents only.** An agent registers only from a pane that its team launched, so launch each agent from its team. Outside tools keep their own tokens.
- **Every person signs in.** On the factory's computer, the first admin signs in with a [link](/guide/users-and-team-directors#from-the-factory-s-own-computer). The link works only on that computer or through an SSH tunnel. For any address other than `localhost`, turn on GitHub sign-in or use a tunnel.
- **Upgrade `synth` with the factory.**
- **With separate users, install the helper files again.** A Supervisor needs the `agent-config` files of v4.7 to use git in its own folder. See [Git in a managed Supervisor's folder](/guide/installation#git-in-a-managed-supervisor-s-folder).
- **Chat with a Supervisor is new, and optional.** To use it, see [Connect Slack](/guide/connect-slack). A Slack app from a trial without the file permissions must be [installed again](/guide/connect-slack#if-your-app-has-no-file-permissions). Without the permission `reactions:write`, chat works but shows no [eyes on delivered messages](/guide/connect-slack#if-your-app-cannot-show-the-eyes). A Supervisor from before the upgrade has no chat until you start it fresh once, also one from a trial of v4.7; the Supervisor page and the chat say so. A conversation that you open again inside the harness may not know the chat rules.

The emergency key (`OPERATOR_TOKEN`) is now optional. The setting `SIGNIN_REQUIRED` does nothing: a line that sets it can stay.

### The upgrade procedure

Finish the work before you upgrade. A factory that already has all five v4.6 sign-in settings keeps its agents and its work. For it, do steps 4 to 6, without the new launch of the agents. The five settings are `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `OPERATOR_TOKEN`, `SYNTH_CITY_PUBLIC_URL` and `MAIL_CAPABILITY_TOKENS_REQUIRED=true`.

1. Stop giving out work. Put the ready label on no more issues. Remove it from issues that have not started.
2. Let the work items in flight finish, or end each one with its normal action. Stopping an agent does not finish its item.
3. When none is left, switch autonomy off and disable the repositories. Stop the agents and the Supervisors.
4. Stop the controller. [Back up](#taking-a-safe-sqlite-backup) the factory.
5. Get v4.7, but do not start it:

   ```bash
   git fetch --tags
   git checkout v4.7.0
   ./scripts/install.sh
   ./scripts/build.sh   # only if you serve the built frontend
   ```

   Then run both checks on the stopped database:

   ```bash
   bash scripts/synth-city upgrade-check
   bash scripts/synth-city dependencies before-upgrade
   ```

   - Go on only when `upgrade-check` exits with code 0. Code 1 means that something is in the way, and the check names it. Code 2 means that it could not tell.
   - `dependencies before-upgrade` lists what v4.7 will hold. See [Check before upgrading](/guide/dependencies#check-before-upgrading).
   - If you cannot go on, check out your old version again, install it, start it, and end what the check names.

6. Start v4.7 and sign in. Launch each agent again, and check that it has Mail and its team slot. Start each Supervisor fresh. Only then enable the repositories and autonomy, and put the labels back.

**Restart** keeps the recorded permission mode. A Supervisor from v4.6 without a recorded mode uses **Ask in the terminal**. After a fresh start, you can [chat](/features/supervisor-chat) in this mode. You may need to approve each reply in the terminal. If you want replies without these prompts, review the [permission limits](/guide/supervisor-guide#permission-limits). If your factory offers **Work without asking** and you want those permissions, stop the Supervisor, select **Launch with other settings** and choose that mode.

An upgrade in the same folder needs no new installation of the harness hooks. After a move to another folder, install them again.

#### When `upgrade-check` cannot find the database

The check exits with code 2 when it cannot tell which file the factory uses. This happens when `DATABASE_URL` has options, starts with `~`, or points at an old file name. Then name the actual database file:

```bash
bash scripts/synth-city upgrade-check --database PATH
```

It also exits with code 2 when the database has unfinished writes. Start and stop v4.6 once, and check again.

## Upgrading between v4.x releases

For an upgrade from v4.6 to v4.7, do not start with these steps: follow [Upgrading to v4.7](#upgrading-to-v4-7).

1. **Let active work settle and stop Synth City.**
   Wait for running teams to reach a safe stopping point (or pause/stop them), then stop the server completely (`./scripts/dev.sh stop`, or stop your service unit).
   Do **not** run `git checkout` or `./scripts/install.sh` while `./scripts/dev.sh` is running — `uvicorn --reload` can reload new backend code mid-update against half-installed dependencies.

2. **Back up the database, `backend/.env`, and `~/.albiex-synth-city/`.**
   Run the backup commands in [Taking a safe SQLite backup](#taking-a-safe-sqlite-backup) while the server is stopped. Optionally create a harness backup in **Harnesses → Backup & Restore** if you also plan to modify Claude Code files.

3. **Update the repository and reinstall dependencies.**

   ```bash
   git fetch --tags
   git checkout v4.7.0
   ./scripts/install.sh
   ```

   If you run from `master` instead of a release tag, use `git pull --ff-only` followed by `./scripts/install.sh`.

4. **Rebuild static assets (production / built frontend installs only).**

   ```bash
   ./scripts/build.sh
   ```

5. **Start Synth City and verify health.**
   Start `./scripts/dev.sh` (or your service unit), then check the public health probe:

   ```bash
   curl -fsS http://127.0.0.1:8000/health
   ```

   Confirm `"status": "running"`. `/api/v1/health` needs a credential, so `curl` without one is refused. Sign in and open **Installation** to see the findings. See [Installation health](/guide/installation-health).

### Upgrading to v4.6

The v4.6 upgrade keeps sign-in in the state you had. With sign-in off, the factory keeps working as in v4.5. Read the Compatibility section of the [v4.6.0 changelog](/changelog) before you upgrade.

- **Supervisor owners.** On first start, an existing Supervisor actor gets an owner only when that is unambiguous: the only active user, or the same single Director on every team it is bound to. Other external actors stay unowned and keep their v4.5 Agent Mail. An admin can assign an eligible owner in the admin view of the Supervisor page.
- **Dedicated installations.** Managed Supervisors and the group-access restore of a Dedicated workspace reset need this release's `agent-tmux` and `agent-config` helpers. Install them from `scripts/product-factory/` together with the controller, the same way you installed them first, then run **Installation health** to confirm the agent terminal check passes.
- **Terminal and Android clients.** Update the terminal client together with the controller: the v4.5.0 client cannot read work items in the new `deferred` category. The Android app needs this release and sign-in on (see [Users and team Directors](/guide/users-and-team-directors)).

### Upgrading to v4.5

The v4.5 upgrade keeps GitHub sign-in off until an admin configures it, so the factory keeps working as before with the existing operator key. One exception: actions that go through the route-authority check (Admin, Team Director and User actions, and Settings authority writes when a key is configured) refuse a request that carries a current Agent Mail session with `403 director_action_not_via_mail`, even with a valid operator key. Routes that keep a direct operator-key check, such as `GET /api/v1/health/memory-diagnostics`, are not affected. Routes whose authority admits an eligible Mail session keep that path, for example a current MCP session pasting into its own live pane. The Agent Mail MCP server never sends the operator key, so agents that use it are not affected. On first start, the upgrade creates the bootstrap admin and makes it a Director of the existing teams.

### What happens automatically on startup

Do **not** delete `backend/synth_city.db` during an upgrade. During FastAPI startup (`backend/app/main.py`):

- `init_db()` applies additive schema changes (new tables, columns, indexes, and one-time data migrations) in place. It also makes sure the bootstrap admin exists.
- `upgrade_providers()` checks and resumes any pending durable Agent Mail MCP provider upgrades (recording status in `~/.albiex-synth-city/provider-upgrade-status.json`).
- Expired Agent Bridge attachments beyond `BRIDGE_ATTACHMENT_RETENTION_DAYS` are pruned.
- Orphaned terminal PTY relay processes from a prior run are cleaned up (unless `TEST_INSTANCE=true`).

## Rolling back a v4.x upgrade

Startup schema migrations are forward-only; Synth City does not downgrade a migrated database in place. To roll back to an earlier v4.x version, restore the backup taken before the upgrade:

::: warning From v4.7 to v4.6.1
Use [Going back from v4.7 to v4.6.1](#going-back-from-v4-7-to-v4-6-1), which keeps your data. v4.6.1 ignores "blocked by" links and starts every ready issue. If you restore a backup instead, it brings back its own pause setting: if dispatch was not paused when you took it, v4.6.1 starts work at once.

With a restored backup too, first close every way in from outside. Without all five sign-in settings, v4.6.1 runs without sign-in, for example when the emergency key was removed under v4.7. Open the network again only after the check in step 8 of that section.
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
5. **Start Synth City** and re-check `/health`.

Any work items, Agent Mail messages, or audit records written after the backup timestamp are lost when rolling back. Harness configuration files (such as `~/.claude/`) are not reverted by restoring `synth_city.db`; restore those separately from **Harnesses → Backup & Restore** if needed.

### Going back from v4.7 to v4.6.1

::: danger Close the network first
v4.6 needs five settings for sign-in. Without all five it runs without sign-in, and everyone who reaches it can read everything. So close every way in from outside before you start it, and open it again only after the check.
:::

This way keeps your database: v4.6.1 starts on the same file that v4.7 used. The [v4.7 upgrade trial](https://github.com/albiexai/synth-city/blob/master/docs/superpowers/specs/2026-12-v47-upgrade-trial.md) tried it, without the chat step (step 4).

1. Finish the work, as in steps 1 to 3 of [the upgrade procedure](#the-upgrade-procedure).
2. Follow [Check before going back](/guide/dependencies#check-before-going-back) for the items that v4.7 holds. Right before you stop the controller, run the check again, and go on only at exit code 0.
3. Check on the **Supervisor** page that every Supervisor is stopped. If you run a chat connector, stop it. Then end the access of the first admin:

   ```bash
   bash scripts/synth-city sign-in --end-all
   ```

   This does not end the sessions of other people. Then stop v4.7.
4. Close chat. Do this even if you never used it. With v4.7 still installed and the controller stopped, run this as the user of the controller:

   ```bash
   cd backend && ./venv/bin/python -m app.services.conversation.close_for_downgrade
   ```

   Go on only when it says `FINISHED`. It ends the chat links, codes, waiting messages and open requests, moves the Supervisors' conversation folders out of the way of v4.6, and deletes the chat's images and files of this database.

   - `REFUSED` means that nothing was changed. Solve what the message says, and run the command again. If a Supervisor still runs, start v4.7, stop it in the app, and stop the controller first.
   - `NOT FINISHED` lists what is left to do. Keep the controller stopped, do it, and run the command again. With separate system users it can print `sudo` commands for an administrator, or ask for access to a closed project folder.
5. Close every way in from outside: the proxy, the tunnel service, and any `--host` option. v4.6 must listen on loopback only.
6. Put back the `.env` that v4.6 used. v4.6 stops on a setting that it does not know, so remove every name that v4.7 added, such as `SIGNIN_REQUIRED`, `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN` and `SUPERVISOR_PERMISSION_MODES`. Give `MAIL_CAPABILITY_TOKENS_REQUIRED` a value that v4.6 can read.
7. Install v4.6.1 and start it on the same database. Do not restore the backup.

   ```bash
   git checkout v4.6.1
   ./scripts/install.sh
   ./scripts/build.sh   # only if you serve the built frontend
   ```

8. Open the network again only if all of these are true:
   - All five settings are present: `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `OPERATOR_TOKEN`, `SYNTH_CITY_PUBLIC_URL` and `MAIL_CAPABILITY_TOKENS_REQUIRED=true`.
   - `/api/v1/auth/status` says `"signin_enabled": true`.
   - A read without a credential answers `401`.

   Otherwise v4.6 has sign-in off. Keep it on loopback only.

**When you upgrade to v4.7 again,** link your chats anew and start each Supervisor fresh. The folders that step 4 moved are in `.claude/supervisor-projects-4.7`, in the home of the user that the Supervisors ran as. You do not need them. To move one back, as that user: `mv -n -- ~/.claude/supervisor-projects-4.7/<folder> ~/.claude/projects/`.

## See also

- [Installation](/guide/installation)
- [Moving to Albiex Synth City v4.0.0](/guide/migration-v4)
- [Environment variables and configuration](/reference/environment-variables)
- [Backup & Restore (Claude Code configuration)](/features/backup)
- [Troubleshooting](/guide/troubleshooting)
