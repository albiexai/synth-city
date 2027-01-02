> **Albiex Synth City** — formerly Claude Deck. This repository moved here from `adrirubio/claude-deck`; old links redirect. Upgrading from v3.1? Read the [migration guide](docs/guide/migration-v4.md) first.

# Albiex Synth City

[![Release](https://img.shields.io/github/v/release/albiexai/synth-city)](https://github.com/albiexai/synth-city/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](#license)
[![Docs](https://img.shields.io/badge/docs-albiex.org-green)](https://albiex.org/docs)

**Run teams of AI coding agents on your GitHub backlog, and stay in charge.**

Synth City is a self-hosted software factory for coding agents. You label GitHub
issues, and your teams of agents plan, build and review them in your own
repositories, on your own machine. Run several teams side by side, each on its
own repositories or issue labels, and mix agents freely: Claude Code, Codex CLI,
OpenCode, GitHub Copilot CLI, Pi and Muse Code. In every team a Leader agent
approves each plan, builders work in separate workspaces, and a reviewer agent
checks every pull request. Nothing merges until the reviewer has accepted that
exact commit and CI is green. You watch the whole factory in one web UI and
step in when you want to.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/overview.png">
  <source media="(prefers-color-scheme: light)" srcset="screenshots/overview-light.png">
  <img alt="Albiex Synth City Overview with example data: factory running across two repositories, one item needing Director review (#142), and Release crew at 4 of 10 done" src="screenshots/overview.png">
</picture>

## What you get

- **A backlog that works itself.** Label an issue and it is planned, built, reviewed and merged, or stopped with a clear reason.
- **Review built in.** Automatic merge needs the reviewer's acceptance of the exact head, green required checks and no hold label.
- **Limits you can see.** An effort limit per item, a daily merge cap, hold labels, and stop messages that agents must read before they can edit.
- **Recovery, not restarts.** Standard actions for stuck items and stale sessions, and an audit trail of who did what.
- **Agents that talk.** Agent Mail gives every agent an inbox for handoffs, questions and reviews.
- **Your agent setups in one place.** Edit Claude Code and Codex settings, MCP servers, hooks, permissions, skills and more.

## Who it's for

Developers and small teams who already use coding-agent CLIs and want them to work through a backlog with review and limits, not as unattended scripts. Run it on the machine where your agents, credentials and repositories live, on Linux or WSL.

## Your machine, your keys

- Runs locally. No Synth City account, no cloud service, no telemetry.
- Agents use your own CLI logins and model credentials. GitHub uses your token or GitHub App.
- Synth City edits your real agent configuration files when you change them. Use the built-in Backup & Restore before big Claude Code changes (Codex supports redacted API-only exports without automatic restore; see [Backup & Restore](docs/features/backup.md)).
- Every person signs in. On the factory's own computer you need no GitHub account for this. For other computers, turn on GitHub sign-in or use an SSH tunnel, on a private network and not on the open internet.

## How a factory works

You are the **Director**: you own the backlog and make the decisions that matter. Each **team** has one **Leader**, who approves plans and coordinates, plus the number of **builders** and **reviewers** you choose. An optional **Supervisor** agent can act for you within the limits you set. Rule-based work (dispatch, workspace leases, Mail delivery, merge gates) is done by Synth City itself, not by an agent. GitHub holds the issues, pull requests and record.

![Roles: the Director at the top; an optional supervisor and refinement helper; the Leader; implementers and verifiers; Synth City and GitHub as non-agent systems](docs/public/images/operating-model/hierarchy.svg)

Read more in the [Factory operating model](docs/guide/operating-model.md), [Autonomous GitHub dispatch](docs/autonomy.md) and the [Supervised factory playbook](docs/guide/supervised-factory-playbook.md).

## Quick start

**Prerequisites:** Python 3.11+, Node.js 22.12+, `tmux`, `git`, `gh`, and at least one supported agent CLI on the same host.

Running the frontend tests needs a newer Node.js than the installer checks for: 22.22.2 or later in the 22 line, 24.15 or later in the 24 line, or 26 and later (jsdom 31). Node.js 23 and 25 are not supported for the tests.

```bash
git clone https://github.com/albiexai/synth-city.git
cd synth-city
./scripts/install.sh
./scripts/dev.sh
```

When the web app is ready, `dev.sh` prints a one-time sign-in link in the terminal. Open it on the same computer. You can then look around and manage your agent settings. No GitHub account, key or token is needed for this.

### Run a team on your issues

A team needs one more setting on the server: **`GITHUB_TOKEN`** lets the factory read issues and merge pull requests. From the repository folder:

```bash
(umask 077; touch backend/.env)
chmod 600 backend/.env
```

Then open `backend/.env` in an editor and add `GITHUB_TOKEN=<a token with access to your repository>`. A private repository needs a [classic token](docs/guide/configure-the-factory.md#which-token).

Restart with `./scripts/dev.sh restart`.

#### Set up a repository from the factory terminal

In Quick start mode, sign in to GitHub with `gh auth login` as the factory account. Sign in to your chosen harness. Set up its Agent Mail connection if the setup check asks for it.

Run the following command from the Synth City checkout, as the user that runs the controller. Replace `OWNER/NAME` with your repository.

```bash
bash scripts/synth-city setup --repo OWNER/NAME --harness codex-cli
```

Use `claude-code` to choose Claude Code. Use `--builders N` for one to four builders (default two). Use `--path DIR` for an existing primary checkout in the factory account's home. Use `--team NAME` for a team name. The command can ask for the repository and harness. The default checkout is in the factory's setup repository folder.

1. Read the checks and the complete plan. Type `yes` to confirm that plan. Correct any blocked or unknown check before approval.
2. When setup completes, review the separate member launch plan. Type `yes` to start the agents if you want to proceed.
3. Open **Supervisor** in the web app. Review **Teams → Autonomy**, including the merge policy and limits. Team autonomy and the repository scope both start off.
4. Enable automatic work when ready. Label an issue as ready, then follow it on **Overview** and **Work**.

Use `--dry-run` to see the plan without starting setup or agents. The command makes a one-time local sign-in code, also in a dry run. Making it cancels an older unused local sign-in code. The command ends its own session on exit.

Quick start trusts every process of the factory account. The confirmation protects against mistakes by the user. It cannot protect against another process of that account. If setup is interrupted, review its state and confirm a new preview. If member launch has an unclear result, check **Teams** before another launch.

To add another repository, ask your managed Supervisor for a setup proposal. Sign in as an admin owner and review it on the **Supervisor** page. Chat answers never approve setup. See the [Supervisor guide](docs/guide/supervisor-guide.md#propose-a-setup-for-another-repository).

#### Set up in the web app

Use the manual flow in Dedicated mode, or when you prefer to set up the repository through the web app.

1. **Harnesses**: check that your agent CLIs are found and configured.
2. **Repositories → Add a repository**: connect a GitHub repository and its labels, and name the team that works on it. It starts switched off.
3. **Teams**: check the Leader, builders and reviewer, and launch the team.
4. Set the merge policy and limits, then turn on automatic work for the repository and the team.
5. Label an issue as ready, and follow it on **Overview** and **Work**.

[Configure the factory](docs/guide/configure-the-factory.md) explains every setting, in the order to set it.

See the [Quick start guide](docs/guide/quick-start.md) and [Installation](docs/guide/installation.md) for details, production builds and upgrades.

> [!NOTE]
> Run Synth City natively, on the host where your agents run. Docker is not supported: a container cannot see host CLIs, tmux sessions or credentials. Synth City needs Linux or WSL: on native Windows the controller does not start, and native macOS is not tried ([details](docs/guide/installation.md#supported-platforms)).

## Features

**The factory**

- **Overview and Work**: every team's work items in one place, with owners, waiting reasons, PRs and the next step.
- **Repositories**: watched repositories, labels, intake, polling and the merge policy.
- **Teams**: rosters, launch plans, the Leader, autonomy and recovery.
- **Agent Mail**: inboxes, handoffs and context requests between agents, with an inspectable team mailbox.
- **Live sessions**: watch and type into up to four agent terminals at once.
- **Insights (Retrospectives & Audit)**: campaign retrospectives with item time, bottlenecks, CI, friction, pace summaries, lessons, and an audit ledger of factory actions and outcomes.

**Agent configuration**

Harness pages for each supported agent; the Claude Code and Codex settings editors; MCP servers (with the [MCP Registry](https://registry.modelcontextprotocol.io)); slash commands; plugins; hooks; permissions; agents; skills (with [skills.sh](https://skills.sh)); memory; output styles; the status line; session transcripts; usage and cost tracking; plan history; projects; and Backup & Restore.

**Harnesses:** Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode 2, Pi and Muse Code. Antigravity CLI is in preview (Live sessions and read-only observation only; team launch stays blocked), and `oh-my-pi` (`omp`) is registered for isolated loopback-stub trials only (real-provider launches remain blocked). Support varies by harness; see [Harnesses](docs/features/harnesses.md).

**Clients:** [`clients/synth`](clients/synth/README.md) is a Go terminal UI and CLI: it signs in with GitHub, or with a one-time code on the factory's own computer, remembers several factories, shows workboards with panes for a work item's details, issue, pull request diff and agent output, and lets you watch and type into your own Supervisor. [`clients/mobile`](clients/mobile/README.md) is an Android app for read-only factory observation: it signs in to factories with GitHub and adds one by scanning a QR code. Each release attaches the terminal client binaries and a signed APK. See [Clients](docs/features/clients.md).

## What's new

Version 4.6.0 gives each Director a [managed Supervisor](docs/guide/glossary.md) of their own: a session in the factory that its owner watches and types into from the web app or the terminal client, acting only on the teams its owner directs. The terminal client and the Android app now sign in and work on a factory that several people share, and Work explains what each waiting item needs. See the [changelog](CHANGELOG.md).

## Roadmap

Next is reaching your Supervisor from your phone and from a messaging app, and then an installer for a shared factory (5.0). See the [roadmap](ROADMAP.md).

## Screenshots

**Work**: every item across your teams, with its state, owner and pull request.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/work.png">
  <source media="(prefers-color-scheme: light)" srcset="screenshots/work-light.png">
  <img alt="Albiex Synth City Work view with example data for example/sample-app: active items for Release crew with states, owners, and pull requests" src="screenshots/work.png">
</picture>

## Tech stack

FastAPI and SQLite (async SQLAlchemy) on Python 3.11+; React 19, TypeScript 6, Vite 8, shadcn/ui and Tailwind CSS 4 in the browser.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, style and pull request guidelines. API documentation is at http://localhost:8000/docs while the dev server runs. Issues and feature requests are welcome.

## Built by

[Adrian](https://github.com/adrirubio) (13) and [Juan](https://github.com/juanrubio) during the 2025 Christmas break as a learning project — to explore open source, Claude Code, and full-stack development together.

## Acknowledgments

The session transcript viewer was inspired by and includes code adapted from [claude-code-transcripts](https://github.com/simonw/claude-code-transcripts) by [Simon Willison](https://simonwillison.net/).

The usage tracking feature ports algorithms from [ccusage](https://github.com/ryoppippi/ccusage) by [ryoppippi](https://github.com/ryoppippi), including session block identification, tiered pricing, and burn rate projections.

## License

MIT License

The `clients/whatsapp` folder is a separate program under the GNU General Public License 3.0; see [its licence](clients/whatsapp/LICENSE). The rest of this repository is under the MIT License.
