# Introduction

New to Synth City? Read [Start here: how Synth City works](/guide/how-it-works) first.

A self-hosted workspace to observe and intervene in bounded coding-agent attempts on GitHub issues, with mixed harnesses, visible policies and recovery controls.

## Find work needing attention

Use [Overview](/features/dashboard) for complete filtered counts and automation observations. Open [Work](/features/work) for owners, waiting reasons and PR context; inspect [Repositories](/features/repositories) for intake, polling and overlaps. Factory views include mixed harnesses by default and have their own URL filters.

Finished tracking is not a measured delivery outcome. Escalation or an operator stop does not prove process termination. Unknown observations remain unknown.

## Keep the actors separate

Agents propose plans for designated Leader decisions. Operators configure policies and perform protected interventions. Human PR review and merge follow repository policy. An eligible action is an observation, not authorization; the server checks the current principal and state again.

## Manual work and native configuration

[Harnesses](/features/harnesses) lists implemented native pages and manual entry points. [Teams](/features/agent-teams), [Live sessions](/features/agent-bridge) and [Agent Mail](/features/agent-mail) can be used without watching a repository or enabling autonomy. Native/project preferences do not select factory work. Coverage differs; see [Multi-Provider and Codex CLI](/guide/multi-provider-codex-v2).

## What this release covers

- [Harnesses](/features/harnesses) provides the versioned operations and readiness catalog for all registered harnesses (Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI 2+, Pi, Muse Code, Antigravity CLI — not yet launchable in a team — and oh-my-pi for isolated loopback-stub trials only), along with bounded local configuration observations and guarded native pages. See the [Providers API](/api/providers) for the catalog contract. Native editors remain provider-specific (Claude Code and Codex CLI), and configuration checks do not verify model access or credentials. Catalog support does not grant authority or bind a team-slot session; conditional support still requires current identity, workspace and approval authority.
- [Guided configuration](/features/repositories#guided-configuration) checks repository access and labels without changing anything, then keeps saving configuration, reviewing a team launch, and enabling autonomy as separate steps.
- Leader authority uses the team's explicit `leader_slot_id`; slot order and descriptive Role text do not select it.

## Tech Stack

| Layer | Technology |
|-------|------------|
| Backend | Python 3.11+ with FastAPI |
| Frontend | React 19 + TypeScript 6 + Vite 8 |
| UI | shadcn/ui + Tailwind CSS |
| Charts | Recharts |
| Database | SQLite (async via SQLAlchemy + aiosqlite) |

## Next steps

- [Start here: how Synth City works](/guide/how-it-works) — the concepts, roles and issue lifecycle.
- [Installation](/guide/installation) — prerequisites and native setup on your host.
- [Run a factory on a server and reach it over your private network](/guide/remote-access) — put HTTPS and GitHub sign-in in front of a loopback factory for the browser, `synth` and Android clients.
- [Quick Start](/guide/quick-start) — start the servers, explore the UI and connect your first repository.
- [Configure the factory](/guide/configure-the-factory) — every setting in day-one order.
- [Supervised factory playbook](./supervised-factory-playbook.md) — delegate a backlog, provision a team, supervise delivery, review fixes and maintain the factory.
- [Supervisor guide](./supervisor-guide.md) — run a check-in and a merge audit, split an issue, upgrade the factory and recover an item, with the supported scripts.
- [Installation health](/guide/installation-health) — run `synth-city doctor`, inspect the Installation page and Settings in force, and resolve check findings.
- [Users and team Directors](/guide/users-and-team-directors) — sign in, check who can act, and resolve refusals.
- [Factory API](/api/factory)
- [Architecture](/guide/architecture)
