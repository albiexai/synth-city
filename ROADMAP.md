# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.4.2 (released 2026-12-03)

A richer campaign retrospective (tabs, a CI section with test-suite growth, review rounds and their causes), a summary-first Overview, lower server load from many clients, and a backend test suite cut by a third. The Go TUI client and its read-only Supervisor screen are on `master`.

## Next: 4.4.3, cleanup

A short release that finishes what the earlier campaigns left open, so 4.5 can stay focused on sharing a factory.

- **An easier retrospective to read:** the Details tab splits into Quality and Lessons, agents' replies render as Markdown and appear once (#1992), and the CI section reads end sizes too (#1952).
- **Less supervision needed:** auto-merge no longer stalls on a pending optional check (#1955), and the remaining amendment, handoff and lease dead ends are closed.
- **Work view fixes:** deferred, split and waiting items are shown like other categories, and filters survive navigation.
- **Operations:** idle memory growth is fixed (#1576), the release script pins the version test and syncs the changelog (#1957), and mobile-only or TUI-only pull requests skip the product suites.
- **A stable test baseline:** the backend suite stays at about 7,500 cases, down from about 11,200 before 4.4.2. The remaining cut to 5,600 was dropped (#1577).

## Then: 4.5, a shared factory's foundation

Today a factory serves one person: one shared key, no users. 4.5 starts making it a factory that a small group of developers can share, each running their own agent teams.

- **Users and roles.** Admins and members; each team gets a set of Directors. Existing factories keep working: the current key becomes the first admin, a Director of every existing team.
- **Sign in with GitHub,** in the browser and in the TUI (device flow). The admin decides who may sign in, and once sign-in is on, reading the factory requires it. One emergency admin key remains for when GitHub is unavailable.
- **Team Directors in the UI and TUI:** see every team, act on yours, and add another Director when you are away.
- **Installation health** (#978): one place that says whether a factory is set up correctly.
- **Merging accepted work after its budget is spent** (#1956), through a route that checks the evidence.
- **A new harness: oh-my-pi (`omp`)** (#2021, #2022, #2023). Team members can run on omp, a fork of Pi, with exact session resume, Agent Mail, and a guarantee that an unattended member never stops on a question nobody answers.

## After that: 4.6, teams of humans

- **A team's own GitHub identity (optional),** through its own GitHub App installation, so its pull requests come from that identity.
- **Supervisors as delegates of their user:** a Supervisor can act only on teams its human runs. A **factory Supervisor** handles factory matters and covers teams without a Supervisor of their own, so team Supervisors are truly optional and escalations always reach someone.
- **Team kits:** layered harness configuration per team, role or slot.
- **Managed Supervisors from the TUI:** launch, watch and reconnect to your own Supervisor running on the factory host.
- **Push instead of poll** for clients (#1903), and heavy work off the request path.

## Later: 5.0, an installable shared factory

- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.

## Backlog

Valuable but unscheduled: more harnesses (OpenCode v2-only, Antigravity), read-only Codex session history, acting on a bottleneck from the retrospective, and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
