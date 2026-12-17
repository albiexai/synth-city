# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.6 (released 2026-12-17)

Each Director gets a Supervisor of their own, and the clients work on a factory that several people share.

- **Supervisors owned by their Directors.** With sign-in on, a Director launches a managed Supervisor from the Supervisor page or the terminal client, then watches it, types into it, stops and restarts it. It acts only on the teams it is bound to and that its owner directs. A **factory Supervisor** covers teams with no Supervisor of their own.
- **The terminal client signs in** with GitHub, remembers several factories, and adds Teams, Campaigns, Overview and Supervisor screens and panes that follow the selected item: details, the GitHub issue, the pull request diff and the agent's output.
- **The Android app signs in,** adds a factory by scanning a QR code, and ships as a signed APK with each release.
- **Clearer waits:** Work says who an item waits for, why, and which recovery it allows.

## Next: 4.7, your Supervisor wherever you are

The design is still in progress, so details may change.

- **Sign-in for every factory.** Factories without sign-in are upgraded in place, keeping their users, teams and history, and the operator key becomes the emergency key.
- **Your Supervisor from your phone:** watch and type into your own Supervisor from the Android app.
- **Talk to your Supervisor from Slack and WhatsApp,** through one conversation route: your messages reach your Supervisor's session, and its replies come back to you as plain text. Only the owner's messages reach a Supervisor.
- **Smaller items:** external actors with routes beyond Mail (#1292), escalation to a stronger tier after repeated failed reviews (#1288), and a structured "needs split" escalation (#1287). Optional: a dependency chain view of a campaign (#2142) and a team's own GitHub identity (#1964).

## Later: 5.0, an installable shared factory

- **Team kits:** layered harness configuration per installation, team, role or slot, provisioned into the agents' harnesses (#979).
- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.
- **Push instead of poll** for clients (#1903), and heavy work off the request path (#1652), so a shared factory stays responsive with many clients.

## Backlog

Valuable but unscheduled: full team launch support for preview harnesses (such as Antigravity CLI and real-provider oh-my-pi), additional harnesses, read-only Codex session history, acting on a bottleneck from the retrospective, and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
