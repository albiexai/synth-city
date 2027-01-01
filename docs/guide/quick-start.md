# Quick Start

New to Synth City? Read [Start here: how Synth City works](/guide/how-it-works) first, then complete [Installation](/guide/installation) (clone the repository and run `./scripts/install.sh`) before starting the servers below.

Start Albiex Synth City, inspect existing work, or launch a manual session before deciding whether to connect a repository.

## Start the Dev Servers

```bash
./scripts/dev.sh
```

This starts:
- **Backend** at `http://localhost:8000` (API docs at `http://localhost:8000/docs`)
- **Frontend** at `http://localhost:5173`

Open `http://localhost:5173` in your browser.

Every person signs in. The script prints a one-time sign-in link when the web app is ready, in a terminal. If it prints none, it says why. See [From the factory's own computer](/guide/users-and-team-directors#from-the-factory-s-own-computer).

Reading and changing agent settings needs an admin. Any signed-in user can create a team and becomes its first Director: see [Who can do what](/guide/users-and-team-directors#who-can-do-what). To connect a repository, first set a GitHub token in `backend/.env` and restart: see [Server settings](/guide/configure-the-factory#server-settings).

To stop or restart the dev servers for this checkout:

```bash
./scripts/dev.sh stop
./scripts/dev.sh restart
```

## Observe existing work

Overview is the home page for tracking counts and automation observations across this backend. Use team, repository scope and harness filters on factory pages; native harness/project preferences do not filter work. Open [Work](/features/work) for an owner, waiting reason or PR. Open [Repositories](/features/repositories) to distinguish configured enablement from effective intake. An empty workload does not require enabling autonomy, and a read failure is not an empty factory.

## Launch manually or inspect configuration

Use Live sessions for standalone work or [Teams](/features/agent-teams) for a current launch plan. Reuse only sessions belonging to intended slots. Unbound adoption is an explicit operator review; opening a Work launch link starts nothing.

Use [Harnesses](/features/harnesses) for guarded native pages. Local projects scope supported native settings independently of factory filters. Other harnesses' integration capabilities do not create native editors.

## Connect a backlog with the current flow

### Set up from the factory terminal

In Quick start mode, run this command as the user that runs the controller. Start the controller first.

```bash
bash scripts/synth-city setup --repo OWNER/NAME --harness codex-cli
```

The command asks for a repository and harness if you do not give them. Use `--builders N` to select one to four builders (default two). Use `--path DIR` for an existing primary checkout in the factory account's home. Use `--team NAME` to select the team name. The default name is the repository name. The default checkout is in the factory's setup repository folder.

The command checks the factory and shows the full plan. Read the checks and the plan. Type `yes` to approve that exact plan. If a check is blocked or unknown, follow its instructions and run a new preview.

Use `--dry-run` to see the plan without starting setup or agents. The command makes a one-time local sign-in code, also in a dry run. Making this code cancels an older unused local sign-in code. The command ends its own session on exit.

Quick start trusts every process of the factory account. The confirmation protects against mistakes by the user. It cannot protect against another process of that account.

When setup finishes, the command shows the agent launch plan. Type `yes` again to start those agents. Setup leaves team autonomy and the repository scope off. Open **Supervisor** in the factory web app. Review the settings on **Teams → Autonomy** before you enable automatic work and the repository scope.

If setup is interrupted, review its state and confirm a new preview. If a launch result is unclear, check **Teams** before another launch. In Dedicated mode, use **Add a repository** in the web app.

### Set up in the web app

Before connecting a repository:

1. Set `GITHUB_TOKEN` in `backend/.env` (`chmod 600 backend/.env`), then restart the backend. See [Configure the factory](/guide/configure-the-factory#server-settings). For a private repository, read [Private repositories](/guide/configure-the-factory#private-repositories) first: a fine-grained token cannot be its `GITHUB_TOKEN`.
2. Clone your target repository under `$HOME` and run `gh auth login` as the agent user (ambient mode; see [Which GitHub account the factory uses](/guide/configure-the-factory#which-github-account-the-factory-uses)).
3. Connect Agent Mail for each harness you plan to launch under **Harnesses → `<harness>` → Set up** (Pi and oh-my-pi have no **Set up** button: Synth City adds Agent Mail at launch, and their harness page checks readiness).

Open **Repositories** and select **Add a repository** for [guided configuration](/features/repositories#guided-configuration). It checks access and labels without changes, then saves an inactive team or uses an existing team, with a disabled scope. Launch and activation are separate, reviewed steps. You can also start guided setup for a specific team using **Add a repository** on **Teams > Autonomy**. [Configure the factory](/guide/configure-the-factory) lists every setting, in the order to set it.

The Leader is the team's explicit `leader_slot_id`. Guided setup names it for a new team; for an existing team, use **Set Leader** from the slot menu on the **Members** tab while automation is off. Slot order and Role text do not select it. Configure GitHub polling access on the host and dispatch/design/area labels on GitHub, as described in [Autonomous GitHub dispatch](/autonomy). Choose merge policy and finite budgets; review the enable confirmation only when ready.

The [emergency key](/guide/users-and-team-directors#the-emergency-operator-key) (`operator_token` in `backend/.env`, which some pages call the **Director key**) is optional. Your sign-in and the key are separate from GitHub polling access and authenticated agent sessions. Sign-in uses no cookie. A team pause or a repository scope pause controls intake; inspect existing attempts separately rather than assuming processes stopped.

## Identify the Backend Instance

The header shows the backend host's short name by default. Set `SYNTH_CITY_INSTANCE_NAME` on a shared or remote factory so each browser window clearly identifies the backend it controls.

```bash
SYNTH_CITY_INSTANCE_NAME="Studio Mac" \
SYNTH_CITY_INSTANCE_ACCENT="blue" \
SYNTH_CITY_INSTANCE_ID="studio-mac" \
./scripts/dev.sh --host 0.0.0.0
```

Use a trusted network or tunnel when binding to all interfaces. Protected roster, autonomy and recovery controls require their documented credentials; safe reads remain observational. Local trust is not remote multi-user isolation. A Vite dev UI on another origin needs that exact origin in the JSON `CORS_ORIGINS` setting; Synth City’s production UI is same-origin.

The instance name appears in the header, Agent Bridge terminal panes, and kill-session confirmations. A configured name also appears in the browser tab title. Supported accents are `blue`, `green`, `purple`, `orange`, `red`, `pink`, `cyan`, and `slate`.

## Key pages

| Page | Purpose |
| --- | --- |
| [Overview](/features/dashboard) | Tracking counts and automation observations |
| [Work](/features/work) | Mixed-team details and current remedies |
| [Repositories](/features/repositories) | Repository scopes, intake, polling and overlaps |
| [Harnesses](/features/harnesses) | Guarded native settings and manual entry points |
| [Teams](/features/agent-teams) | Rosters, launch plans and current repository/autonomy configuration |
| [Live sessions](/features/agent-bridge) | Standalone sessions and explicit terminal interaction |
| [Agent Mail](/features/agent-mail) | Coordination and read-only work context |
| [Insights](/guide/factory-audit-and-metrics) | Campaign retrospectives, delivery metrics and audit log |

## Production Build

To build for production:

```bash
./scripts/build.sh
```

This compiles the app frontend into `frontend/dist/` and the documentation site into `docs/.vitepress/dist/`. The backend serves the built app frontend automatically.

To preview the documentation site while editing:

```bash
./scripts/docs-dev.sh
```

Open `http://localhost:5174/docs/`.

## Next Steps

- [Features](/features/dashboard) — detailed guides for each feature
- [Architecture](/guide/architecture) — how the app is structured
- [API Reference](/api/) — REST API documentation
