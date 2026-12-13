# Roadmap

Where Albiex Synth City is heading, release by release. Plans change as we learn, and each release's milestone on GitHub is the source of truth for its exact contents. What has shipped is in the [changelog](CHANGELOG.md).

## Now: 4.4.4 (released 2026-12-05)

A short release that ran while 4.5 was planned. Campaign retrospectives get correct CI, review and deferral numbers and a more readable pace summary, and the team summary names its campaign. Accepted work can be merged after its budget runs out, through a route that checks the evidence. oh-my-pi (`omp`) arrives as a harness for isolated trials, with exact session resume, Agent Mail and unattended-question safety; using it with a real provider waits for a credential boundary and a separate decision. An opt-in diagnostic measures the controller's memory growth (#1576). The Android preview gains a member's read-only terminal, clearer navigation and a rebuilt Overview.

## Next: 4.5, a shared factory's foundation (in progress)

Today a factory serves one person: one shared key, no users. 4.5 starts making it a factory that a small group of developers can share, each running their own agent teams.

- **Users and roles.** Admins and members; each team gets a set of Directors. Existing factories keep working: the current key becomes the first admin, a Director of every existing team.
- **Sign in with GitHub,** in the browser and in the TUI (device flow). The admin decides who may sign in, and once sign-in is on, reading the factory requires it. One emergency admin key remains for when GitHub is unavailable.
- **Team Directors in the UI and TUI:** see every team, act on yours, and add another Director when you are away.
- **Installation health** (#978): one place that says whether a factory is set up correctly.

## After that: 4.6, teams of humans

- **A team's own GitHub identity (optional),** through its own GitHub App installation, so its pull requests come from that identity.
- **Supervisors as delegates of their user:** a Supervisor can act only on teams its human runs. A **factory Supervisor** handles factory matters and covers teams without a Supervisor of their own, so team Supervisors are truly optional and escalations always reach someone. External actors are tied to teams, with routes beyond Mail and refusal of writes from an invalid or stale Mail session (#1292).
- **Team kits:** layered harness configuration per team, role or slot.
- **Managed Supervisors from the TUI:** launch, watch and reconnect to your own Supervisor running on the factory host.
- **Push instead of poll** for clients (#1903), and heavy work off the request path.

## Later: 5.0, an installable shared factory

- **A dedicated installer** that sets up the accounts, services, sign-in and first admin of a shared factory.
- **Migration** from a Quick start install to a dedicated one, keeping users, teams and history.

## Backlog

Valuable but unscheduled: full team launch support for preview harnesses (such as Antigravity CLI and real-provider oh-my-pi), additional harnesses, read-only Codex session history, acting on a bottleneck from the retrospective, and smaller settings and UI improvements. See the Backlog milestone.

## How this roadmap is made

The Director sets each release's scope. Each release's issues live in its GitHub milestone, and design decisions are recorded under [`docs/superpowers/specs/`](docs/superpowers/specs/). This file is updated when a release ships or its plan changes.
