# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.6 (4.6.1 released 2026-12-22)

Each Director gets a Supervisor of their own, and the clients work on a factory that several people share.

- **Supervisors owned by their Directors.** With sign-in on, a Director launches a managed Supervisor from the Supervisor page or the terminal client, then watches it, types into it, stops and restarts it. It acts only on the teams it is bound to and that its owner directs. A **factory Supervisor** covers teams with no Supervisor of their own.
- **The terminal client signs in** with GitHub, remembers several factories, and adds Teams, Campaigns, Overview and Supervisor screens and panes that follow the selected item: details, the GitHub issue, the pull request diff and the agent's output.
- **The Android app signs in,** adds a factory by scanning a QR code, and ships as a signed APK with each release.
- **Clearer waits:** Work says who an item waits for, why, and which recovery it allows.

## Next: 4.7, talk to your Supervisor from anywhere

Two agent teams started building it on 2026-12-23. The work is in the [v4.7 milestone](https://github.com/albiexai/synth-city/milestone/13). See the [campaign plan](docs/superpowers/plans/2026-12-23-v47-campaign.md).

- **Everyone signs in.** A one-time link on the factory's own computer signs you in as the first admin, so a first start needs no GitHub set-up. Other people, other computers and the Android app use GitHub sign-in. Existing factories keep their users, teams and history. Agent teams and Agent Mail then need Linux or WSL ([limits](docs/guide/installation.md)).
- **Chat with your Supervisor in Slack or WhatsApp.** Your messages reach your Supervisor's session and its replies come back as text. Only the owner's messages count, and an action reserved for the Director needs a typed "yes". WhatsApp is experimental and optional: its connector is a separate program under GPL-3.0, and it may follow after 4.7.
- **Your Supervisor on your phone.** Watch it, type into it, start, stop and restart it from the Android app.
- **The factory respects dependencies.** An issue that GitHub marks as "blocked by" another one waits until that work is delivered. A chain view shows what waits for what, and which chain of work is the longest (#2142).
- **An exact campaign count** on every page, with its time when GitHub cannot be read (#2621).
- **Supervisors that do not stop to ask.** A limited mode without prompts becomes the default, with its limits documented for Claude Code and Codex (#2570).

## Then: 4.8 and 4.9, voice

This order is reviewed again after 4.7.

- **4.8:** voice notes to your Supervisor, and confirmation cards instead of the typed "yes". Also splitting a large issue in one action (#1287), a stronger builder after repeated failed reviews (#1288), a team's own GitHub identity (#1964), and the other issues of the [v4.8 milestone](https://github.com/albiexai/synth-city/milestone/15).
- **4.9:** calls with your Supervisor.

## Later: 5.0, an installable shared factory

- **Team kits:** layered harness configuration per installation, team, role or slot, provisioned into the agents' harnesses (#979).
- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.
- **Push instead of poll** for clients (#1903), and heavy work off the request path (#1652), so a shared factory stays responsive with many clients.

## Backlog

Valuable but unscheduled: full team launch support for preview harnesses (such as Antigravity CLI and real-provider oh-my-pi), additional harnesses, read-only Codex session history, acting on a bottleneck from the retrospective, and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
