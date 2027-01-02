# Installation

Albiex Synth City must run in the same environment where your agent CLIs and credentials are installed. Docker is not supported because containers cannot see host-installed CLIs, host tmux sessions, native agent credentials, or your real repository environment.

Synth City includes the Overview, Work, Repositories and Harnesses pages (added in 3.0.0). Older packaged releases can show the earlier configuration home page. The installation prerequisites still apply.

## Native Installation

### Prerequisites

- **Python 3.11+**
- **Node.js 22.12+**
  - Running the frontend tests needs a newer Node.js than the installer checks for: 22.22.2 or later in the 22 line, 24.15 or later in the 24 line, or 26 and later (jsdom 31). Node.js 23 and 25 are not supported for the tests.
- **`tmux`** — required for Teams and Live sessions (Agent Bridge)
- **`git`** — required for cloning repositories and dispatch workspaces
- **`gh` (GitHub CLI)** — required for autonomous GitHub workflows and supervisor scripts (run `gh auth login` as the agent user when using ambient pushes; see [Which GitHub account the factory uses](/guide/configure-the-factory#which-github-account-the-factory-uses))
- At least one supported local agent CLI installed on the same host:
  - Claude Code
  - Codex CLI
  - GitHub Copilot CLI
  - OpenCode CLI 2 or later
  - Pi
  - Muse Code
  - Antigravity CLI *(Live sessions and read-only observation only; team launch stays blocked; see [Harnesses](/features/harnesses#antigravity-cli))*
  - oh-my-pi (`omp`) *(isolated loopback-stub trials only; see [oh-my-pi isolated test setup](#oh-my-pi-isolated-test-setup))*

Synth City requires OpenCode 2 or later. It reads the version from `opencode --version` (for example `opencode v2.0.29` or `2.0.29`). With OpenCode 1, or a version it cannot read, the OpenCode harness shows a blocked configuration with the reason "OpenCode 2 or later is required", and OpenCode team members cannot launch.

Pi has additional requirements:

- Pi 0.87.1
- Node.js 22.19.0 or later
- The dependencies of the repository-local Agent Mail extension in `integrations/pi-agent-mail`, prepared before you launch Pi from Synth City

Agent Mail has no Pi install action. The **Pi** page under **Harnesses** checks whether the extension is ready.

Pi supports OpenRouter (default model `moonshotai/kimi-k3`), plain launches and exact project-local resume. No global Pi configuration is installed, and Synth City does not sandbox Pi tools. Read [Pi rollout and team migration](https://github.com/albiexai/synth-city/blob/master/docs/deploy/pi-provider-rollout.md) before deploying Pi or replacing existing team sessions.

### oh-my-pi isolated test setup

oh-my-pi uses CLI 19.4.4 and Bun 1.4.5 on Linux. Prepare the shared Agent Mail extension dependencies with `npm ci` in `integrations/pi-agent-mail`. The backend Python environment must have the repository's MCP dependencies.

Use the [isolated runtime kit](isolated-runtime-kit.md#oh-my-pi) to launch the loopback stub and start oh-my-pi through a Synth City team slot. The controller supplies a private config, home and session directory. The trusted Agent Mail extension loads automatically. Real-provider launches remain blocked pending the lifetime OAuth-only credential boundary and the Director's subscription-terms decision. See the [oh-my-pi design](https://github.com/albiexai/synth-city/blob/cdc9be969cb349bf0cc0150fe0a0db8618185583/docs/superpowers/specs/2026-12-05-omp-harness-design.md).

### Supported platforms

**Which Linux:** we test on Ubuntu. Other Linux distributions with systemd should work, but we do not test them.

**Use Linux or WSL.** Synth City reads Linux's `/proc` to prove which `tmux` pane, and so which agent, sent a request.

| Platform | What works |
|---|---|
| Linux and WSL | Everything |
| Native Windows | Nothing: the controller does not start. Use WSL |
| Native macOS | The configuration pages and the link sign-in may work, but nobody has tried them. Teams and Agent Mail do not work. With the Bash that macOS ships, `./scripts/dev.sh` stops the servers at once, so start them by hand. [#2616](https://github.com/albiexai/synth-city/issues/2616) tracks native macOS |

### Steps

1. Clone the repository:

```bash
git clone https://github.com/albiexai/synth-city.git
cd synth-city
```

2. Run the install script:

```bash
./scripts/install.sh
```

This script:

- Creates a Python virtual environment in `backend/venv/`
- Installs Python dependencies from `backend/requirements.txt`
- Installs Node.js dependencies in `frontend/`
- Installs documentation dependencies in `docs/`
- Creates required directories

3. Start Synth City:

```bash
./scripts/dev.sh
```

Synth City starts the backend at `http://localhost:8000` and the frontend dev server at `http://localhost:5173`. Every person signs in. When the web app is ready, `dev.sh` prints a one-time link in the terminal. Open it on the same computer: see [From the factory's own computer](/guide/users-and-team-directors#from-the-factory-s-own-computer).

4. Verify the installation:

```bash
# In a second terminal, while ./scripts/dev.sh is running:
curl -fsS http://localhost:8000/health
```

The answer is `{"status":"running"}`. It needs no sign-in. The findings in `/api/v1/health` need a signed-in user or the emergency key.

Optional: verify a full production build of the frontend and documentation site:

```bash
./scripts/build.sh
```

To run the full installation check suite (layout, permissions, services, secrets, repositories, harnesses, teams, and multi-user settings), run `bash scripts/synth-city doctor` or open **Installation** in the web UI. See [Installation health](/guide/installation-health).

## Upgrade and Rollback

Synth City runs from a clone of the repository. An upgrade changes the source. It keeps your database, your operator and GitHub settings in `backend/.env`, and your agent configuration files.

### Upgrading within v4.x

An upgrade from v4.6 to v4.7 needs preparation: first read [Upgrading to v4.7](/guide/upgrades-and-backups#upgrading-to-v4-7). For v4.x-to-v4.y upgrades, safe SQLite WAL backups (`backend/synth_city.db`), and rollback procedures, follow [Upgrades and factory backups](/guide/upgrades-and-backups).

### Upgrading from v3.1 to v4.0.0

Version 4.0.0 is the rename release, and its upgrade renames data and settings as well as the product. Follow [Moving to Albiex Synth City v4.0.0](/guide/migration-v4) for that upgrade, including its complete backup and restore contract. Do not use the historical procedure below for a v4 upgrade: its filenames predate the rename.

### Historical procedure (v3.0.0 and earlier)

The steps below are the upgrade and rollback procedure as written for v3.0.0 and earlier versions, kept for those versions. They use the database filename from before the rename, `backend/claude_registry.db`. Do not pair them with a v4 checkout.

#### Upgrade (historical)

1. Stop the application.
2. Copy the database while it is stopped. The database uses SQLite WAL mode, so committed data can be in the `-wal` file. Use the SQLite backup command and keep the copy outside the repository:

```bash
sqlite3 backend/claude_registry.db ".backup '$HOME/claude_registry.db.before-3.0.0'"
```

Without `sqlite3`, copy `claude_registry.db`, `claude_registry.db-wal` and `claude_registry.db-shm` together. If `DATABASE_URL` in `backend/.env` sets another database path, back up that database.

3. Copy `backend/.env` if you have one. Also create a Backup in the Backup page if you plan to edit agent configuration.
4. Update the source and install the dependencies:

```bash
git fetch --tags
git checkout v3.0.0
./scripts/install.sh
```

5. Start the application with `./scripts/dev.sh`.

Do not delete the database. At startup, the application adds the listed missing columns and indexes in place and records one-time data migrations. The first start after an upgrade also installs one audit coverage marker. See [Factory audit and metrics](/guide/factory-audit-and-metrics).

#### Rollback (historical)

The startup steps do not support downgrade. To roll back, restore the copy you made before the upgrade:

1. Stop the application.
2. Check out the earlier version. For example, `git checkout v2.0.1`, then run `./scripts/install.sh`.
3. Remove `backend/claude_registry.db-wal` and `backend/claude_registry.db-shm`. A stale file from 3.0.0 can damage the restored database. Then replace `backend/claude_registry.db` with your copy, for example `~/claude_registry.db.before-3.0.0`.
4. Keep `backend/.env` unchanged. Start the application.

Records written after the upgrade are not in the copy. They are lost when you restore it. Rollback does not change your agent configuration files. Use the Backup page to restore those files.

## Configuration

The dashboard and native pages start with the code defaults in `backend/app/config.py`. Settings can also come from environment variables or `backend/.env` (restrict permissions with `chmod 600 backend/.env` once you add secrets). Factory polling needs the host setting `github_token`; see [Configure the factory](/guide/configure-the-factory). Sign-in on the factory's own computer needs no setting. GitHub sign-in needs [three settings](/guide/users-and-team-directors#upgrading-or-turning-on-sign-in). The emergency key (`operator_token`, which some pages call the **Director key**) is optional. The SQLite database is created automatically on first run at `backend/synth_city.db`. To see which values the running controller loaded and which `backend/.env` edits need a restart, open **Settings in force** on the **Installation** page ([Installation health](/guide/installation-health#settings-in-force-tab)).

`SETUP_CHECKOUT_ROOT` sets the folder for new Quick start checkouts. It defaults to `~/synth-city-repositories`. The folder must be in the factory account’s home.

For deployment hardening and authentication rules, see [Security model](/guide/security). If installation, startup, or runtime checks fail, see [Troubleshooting](/guide/troubleshooting).

## Remote Use

For remote access, install and run Synth City natively on the remote host where the agents, credentials, repositories, and tmux sessions exist. Then connect from your browser, `synth`, or the Android app over HTTPS on your private network, and sign in with GitHub. See [Run a factory on a server and reach it over your private network](/guide/remote-access) for the end-to-end setup.

The header shows the backend host's short name by default. Set `SYNTH_CITY_INSTANCE_NAME` when starting a shared or remote factory so visitors can identify the instance.

## Separate controller and agent users

If the controller and the agents run as different operating-system users, the operator must set up one `sudoers` rule for the cross-user terminal attach: turn `use_pty` off for the agent `tmux` command only. Synth City does not change `sudoers`. See [What you must set up: a command-scoped `!use_pty`](/features/agent-bridge#what-you-must-set-up-a-command-scoped-use-pty) and, for the rest of this layout, [Deployment with separate controller and agent users](/features/agent-teams#deployment-with-separate-controller-and-agent-users).

### Keep managed Supervisors running across controller restarts

For a dedicated factory, run the managed Supervisor tmux server as its own systemd service. This keeps its panes in a separate service cgroup when systemd stops the controller. The ordinary agent tmux server remains separate. A quick start installation needs no Supervisor service.

#### Quick start {#supervisor-tmux-quick-start}

With the first Supervisor, Synth City starts a tmux server for Supervisors only. It uses the `tmux` of your system, and you set nothing up. The server has its own socket, `~/.albiex-synth-city/tmux-<key>/supervisor.sock`, in a folder that only your user can open. The key is different for each installation. The server does not read your `tmux.conf`. Supervisors get your environment, but not the settings of the controller, such as `GITHUB_TOKEN`: sign in to GitHub with `gh auth login`, so that a Supervisor can use `gh`.

A restart of `./scripts/dev.sh` leaves a running Supervisor alone, and the controller finds it again. A restart of the computer ends it. If you run the controller as a systemd service, systemd can stop the Supervisors with it. Moving the installation folder changes the key: stop your Supervisor first.

#### Dedicated factory

The reference dedicated factory ships `scripts/product-factory/albiex-synth-city-product-supervisor-tmux.service` alongside its agent service. For another dedicated installation, adapt the unit to the existing agent tmux service's account, group, working directory and paths. Keep the former Supervisor server's non-secret locale and local Mail environment defaults and a restrictive file-creation mask; the reference unit uses `UMask=0027`. Use the exact Supervisor socket selected by the installation's wrapper, normally `tmux-supervisor.sock` alongside the ordinary `tmux.sock`. Run tmux in the foreground with `-D` so the server stays up even when it has no sessions. Enable the service independently of the controller. Set `Before=` to the actual controller unit name, and use `Wants=` and `After=` for the separate server in the controller unit when installing it. A controller restart must not propagate a stop to the Supervisor service through `PartOf=` or another stop dependency. Keep the existing command-scoped sudo rule and socket directory permissions.

For an existing dedicated upgrade, plan a quiet maintenance point. Stop any managed Supervisors through the normal Supervisor page and allow the previous lazily started server to exit before starting the independent unit. If the socket still has a server, resolve its ownership during the maintenance window before proceeding. Prepare the new unit in an administrator-controlled directory using the reviewed release template and the installation's existing names and paths. For example, with a reviewed `synth-city-supervisor-tmux.service` in that directory, the administrator can install, enable, start and check it in one command:

```bash
sudo sh -c 'install -o root -g root -m 0644 synth-city-supervisor-tmux.service /etc/systemd/system/synth-city-supervisor-tmux.service && systemctl daemon-reload && systemctl enable --now synth-city-supervisor-tmux.service && systemctl is-active --quiet synth-city-supervisor-tmux.service'
```

Use the actual unit name throughout the command for your installation. The `is-active` result is an immediate status observation. Check that the independent service stays active after startup, then sign in and check **Installation → Checks**. `permissions.tmux_socket_reachable` must report that both servers are reachable. A missing dedicated Supervisor server fails this check, and unreadable evidence remains unknown. Reachability alone cannot establish that the server is owned by its independent service. If the service is absent or fails, a later launch can still start a server under the controller; repair the service before relying on restart survival.

On an isolated dedicated review installation, launch a test Supervisor and identify its running session. At a controlled maintenance point, restart only the controller. Confirm that the independent service stays active, the same Supervisor session and pane remain running, and the Supervisor page reconnects to that session after the controller returns. Run this trial after deploying the unit and before relying on it in production.

### Git in a managed Supervisor's folder

A Supervisor that the factory starts works in its own folder: `supervisors/<number>`, beside the primary checkout. The controller's user owns that folder, and the Supervisor runs as the agents' user. Git refuses such a folder with `detected dubious ownership` until the agents' user trusts it.

With the `agent-config` helper turned on (`TEAM_WORKSPACE_TRUST_HELPER_ENABLED=true`), each start of a Supervisor adds this one folder to the `safe.directory` list of the agents' user. The helper files must be from the same release as the controller. At each upgrade, install `scripts/product-factory/agent-config`, `backend/app/services/team_workspace_trust.py` and `backend/app/services/agent_config_settings.py` again into the `libexec` folder of the installation, before you start a Supervisor.

Without the helper, or with one from before v4.7, the Supervisor starts, but git refuses its folder. **Installation → Checks** then shows `git.safe_directory` as failed, with the command to run. A helper that is turned on but cannot run still stops the launch.

### Which user the Harnesses pages show as "global"

A Harnesses page for Claude Code shows two scopes: the global scope (the `~/.claude` folder of one user) and, when you choose one, a project. On a one-user install the global scope is the controller's own home, and nothing needs setting.

If the controller and the agents run as different users, the controller's `~/.claude` is not the one that the agents load. Set `harness_agent_user` (environment variable `HARNESS_AGENT_USER`, or `backend/.env`) to the agent user's name. The pages then show that user's skills, agents, commands, hooks, MCP servers, memory and settings under Global, and the page names the folder it read. A **Global scope of** control lets a Director switch to the controller's own user. No other user can be chosen, and a name that does not exist on the host is an error, not a fall-back to the controller's home.

The controller needs read access to that user's `~/.claude`, and write access for changes. When it cannot write there, the page says so and a change is refused with a message that names the folder. Synth City does not change any file permission. Backups and the controller's own data stay in the controller's home.

## What Gets Read

For **Claude Code**, Synth City reads these configuration files:

| File/Directory | Scope | Description |
|----------------|-------|-------------|
| `~/.claude.json` | User | OAuth, caches, MCP servers |
| `~/.claude/settings.json` | User | User settings, permissions |
| `~/.claude/settings.local.json` | User | Local overrides |
| `~/.claude/commands/` | User | User slash commands |
| `~/.claude/agents/` | User | User agents |
| `~/.claude/skills/` | User | User skills |
| `~/.claude/projects/` | User | Session transcripts & usage |
| `.claude/settings.json` | Project | Project settings |
| `.claude/commands/` | Project | Project commands |
| `.mcp.json` | Project | Project MCP servers |
| `CLAUDE.md` | Project | Project instructions |

For **Codex CLI**, Synth City reads safe configuration and diagnostic metadata under `CODEX_HOME` (default `~/.codex`), including `config.toml`, profile files, and CLI-reported MCP/plugin inventories; see [Multi-Provider and Codex CLI](/guide/multi-provider-codex-v2). For the other registered harnesses (`copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli`, `antigravity-cli`, and isolated-trial `omp-cli`), see [Harnesses](/features/harnesses) for the exact files touched by Agent Mail setup and session observation.
