# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.5 (released 2026-12-13)

The first step towards a factory that a small group of developers can share. Sign-in is off by default, and existing factories can keep using the operator key with sign-in off.

- **Users and roles.** Admins admit GitHub accounts as admins or members, and each team gets its own Directors. Team actions need a Director of that team.
- **Sign in with GitHub** in the browser. Once sign-in is on, protected factory reads need a signed-in user or the emergency key. The operator key becomes an audited emergency key for setup and for when GitHub is unavailable.
- **Installation health** (#978): the Installation page and `synth-city doctor` say whether a factory is set up correctly and how to fix what is not.
- **A grouped sidebar** with recent pages and a page switcher.

## Next: 4.6, teams of humans

- **A team's own GitHub identity (optional),** through its own GitHub App installation, so its pull requests come from that identity.
- **Supervisors as delegates of their user:** a Supervisor can act only on teams its human runs. A **factory Supervisor** handles factory matters and covers teams without a Supervisor of their own, so team Supervisors are truly optional and escalations always reach someone. External actors are tied to teams, with routes beyond Mail and refusal of writes from an invalid or stale Mail session (#1292).
- **Managed Supervisors from the TUI:** launch, watch and reconnect to your own Supervisor running on the factory host.

## Later: 5.0, an installable shared factory

- **Team kits:** layered harness configuration per installation, team, role or slot, provisioned into the agents' harnesses (#979).
- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.
- **Push instead of poll** for clients (#1903), and heavy work off the request path (#1652), so a shared factory stays responsive with many clients.

## Backlog

Valuable but unscheduled: full team launch support for preview harnesses (such as Antigravity CLI and real-provider oh-my-pi), additional harnesses, read-only Codex session history, acting on a bottleneck from the retrospective, and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
