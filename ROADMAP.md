# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.7 (released 2026-12-31)

Talk to your Supervisor from anywhere.

- **Everyone signs in.** A one-time link on the factory's own computer signs you in as the first admin, so a first start needs no GitHub set-up. Other people, other computers and the Android app use GitHub sign-in. Agent teams and Agent Mail need Linux or WSL ([limits](docs/guide/installation.md)).
- **Chat with your Supervisor in Slack.** Text, images, PDF and text files both ways. Only the owner's messages count. For reserved actions, your Supervisor asks you to type "yes". Steps that only the Director may do still need the Director.
- **Your Supervisor on your phone.** Watch it, type into it, start, stop and restart it from the Android app.
- **The factory respects dependencies.** An issue that GitHub marks as "blocked by" another one waits until that work is delivered. A chain view shows what waits for what.
- **Supervisors that do not stop to ask.** A limited mode without prompts is the default for Claude Code and Codex.

## Next: 4.8, a factory that warns you in time

The work is in the [v4.8 milestone](https://github.com/albiexai/synth-city/milestone/15).

- **Host monitoring.** The factory watches the disk, memory and clock of its computer, warns you before they stop the work, and holds new work when it must.
- **Notifications on your phone** when the factory needs you.
- **Buttons in Slack** to confirm a request, instead of a typed "yes".
- **Several factories on one project,** without taking each other's work.
- **Messages between the maintainer of a factory and its Supervisors.**
- **A limit on review rounds.** When an item is sent back too often, it stops and a person decides how it goes on.

## Then: 4.9, voice and WhatsApp

- **Voice notes** to your Supervisor, and calls with it.
- **Chat in WhatsApp,** experimental and optional.

## Later: 5.0, an installable shared factory

- **Team kits:** layered harness configuration per installation, team, role or slot, provisioned into the agents' harnesses (#979).
- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Installation with Docker,** to be explored: the whole factory in one container (#3683).
- **A team's own GitHub identity** (#1964).
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.
- **Push instead of poll** for clients (#1903), and heavy work off the request path (#1652), so a shared factory stays responsive with many clients.

## Backlog

Valuable but unscheduled: full team launch support for preview harnesses (such as Antigravity CLI and real-provider oh-my-pi), additional harnesses, read-only Codex session history, acting on a bottleneck from the retrospective, splitting a large issue in one action (#1287), a stronger builder after repeated failed reviews (#1288), and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
