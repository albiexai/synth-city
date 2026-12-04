# Multi-user factory: users, team Directors, per-team GitHub identity, and Supervisors as delegates

**Status:** design approved in conversation on 2026-12-04. To be planned and built in five steps (below).

## Intent

Synth City today serves one human. A small group of developers should be able to **share one factory** instead of each running their own. Each developer provisions one or more agent teams for the feature they are assigned. Each team works on its own feature or integration branch in shared repositories, and the branches merge to `master` later, the same way human teams work. The new TUI client is a primary way in for these users, so it must be designed around this model and not around today's single shared key.

## Current state (verified in the v4.4.2 code)

- **One human identity.** "The Director" is whoever holds `OPERATOR_TOKEN` (`settings.operator_token`). Most Director actions go through `require_director_action()` (`api/v1/deps.py`), which requires that token and refuses requests that arrive through an agent's Mail session (`director_action_not_via_mail`). Some go through plain `require_operator`, which does **not** refuse a Mail session (for example deleting a scope, and every route in `factory_maintenance.py`). Other guards exist too: `require_operator_for_writes`, `require_operator_for_file_access`, `require_mail_director` and `require_mail_session_or_operator`; the first three are open when no operator key is set, while `require_operator` answers 503. There is no user table. Teams carry a client-supplied `created_by` ("deck-ui", "mcp", "agent-mail", "agent-bridge"), which says nothing about a person, and the audit log's actor (`derive_actor`, `factory_audit_service.py`) knows "operator" but no user.
- **Supervisors are external actors** (`mail_external_actors`: name and token hash). The Director creates them. A team binds at most one through `agent_team_presets.supervisor_actor_id` and `supervisor_binding_version`. One actor can serve several teams, so the binding is many-to-one. Actors belong to no person.
- **A Supervisor is optional, but the factory assumes one.** A team with no Supervisor still dispatches, verifies and merges. But escalation notices (for example "auto-merge didn't fire" and operations findings) are only created when a Supervisor is bound, so for an unbound team they go nowhere. The campaign finish asks the Supervisor for its view, and team charters tell agents to escalate to the Supervisor.
- **GitHub identity is factory-wide.** Each repository scope has `github_auth_mode` (`token` or `app`) and an optional `github_app_installation_id`. But the controller uses one `settings.github_token` for the whole host, the GitHub App is one per factory, and agents push and open PRs with the agent account's own `gh` login.
- **Branches per scope already exist.** A scope has its own base branch (`base_ref`; work items record it as `dispatch_base_ref`). v4.4.2 ran entirely on `release/v4.4.2`. "Team A on `feature/1`, team B on `feature/2`, same repository" already fits dispatch.
- **The TUI** (#1919, #1954) authenticates with `SYNTH_CITY_OPERATOR_TOKEN`. The managed Supervisor runner (#1943, PR 2 in #1958) reserves runs per external actor.
- **Reads are partly open.** About 115 of roughly 160 read routes answer without a credential. The rest are operator-only (for example the Supervisor binding and the factory audit events), and `factory_read_visibility` (`deps.py`) already tiers some shared reads as operator, Mail member or public.
- **Terminals and the bridge.** `GET /agent-bridge/token` and `/cc-bridge/token` issue read-only and attachment terminal tokens without a credential; the WebSockets accept only that token. An interactive token needs only `require_operator` and is not tied to a team. The cc-bridge can spawn and kill shells.
- **Supervisor Mail is factory-wide.** An external actor can list members and send messages, broadcasts, handoffs and context requests to any team. Only check-in, inbox, replies and difficulty check the team binding.

## Goals

1. Several humans use one factory, each identified, with roles.
2. Each team has an owner and optional maintainers, who are **that team's Directors**. Only they, or an admin, act on the team. Every signed-in user can see every team.
3. Each team has exactly one GitHub identity.
4. Every Supervisor is the **delegate of a user** and can act only where that user can.
5. A **factory Supervisor** always exists for unattended work, so team Supervisors can be truly optional.
6. Sign-in works the same in the web UI and the TUI, and across several factories, without a separate key per factory.
7. A single-user factory behaves exactly as today after every step.

## Non-goals

- **Isolation between teams or users within one factory.** Users and teams in one factory trust each other like colleagues on one machine. Anyone needing stronger isolation runs a separate factory. The shared agent account stays.
- **Assigning or restricting model subscriptions per user.** Deferred. The subscription pool and harness logins stay an admin resource, shared by all users.
- **More than one GitHub identity inside one team.**
- **Hosted multi-tenant SaaS.**

## Anti-goals (a failure even if it works)

- Any Supervisor or other agent gaining a power its human does not have, or performing a Director action through Mail.
- A user acting on a team where they are not a Director, other than an admin in a recorded emergency.
- Escalations that reach no one.
- A sleeping laptop, meaning an overdue Supervisor, stopping the whole factory.
- An upgrade that changes behaviour for an existing single-user factory.

## The model

### Users and roles
- **Sign-in with GitHub** is the primary way in: the OAuth web flow in the browser, and the **device flow** in the TUI. The callback is a browser redirect, so a factory on a private network works with outbound access to GitHub only. Each factory registers its own OAuth app (or uses a GitHub App's user sign-in), once, as an admin task.
- **Admission:** a GitHub login can sign in only if the admin has added it, or its GitHub organisation, to the factory's allowlist. Unknown users get nothing.
- **Roles:** each user is an **admin** or a **member**. There may be several admins.
- **Reading requires sign-in.** Once sign-in is configured, every read (teams, work, campaigns, Supervisor status, retrospectives) needs a signed-in user or the emergency key. Nobody who merely reaches the factory's address can see its teams, issues or Supervisor notes. The liveness check stays open and exposes nothing beyond liveness (see decision 6).
- **Emergency key:** `OPERATOR_TOKEN` remains as an admin key that works without GitHub. It is used to set up the first admin, and when GitHub or sign-in is unavailable. Its use is audited as "emergency key".
- **Sessions.** The browser holds its session in a secure, HttpOnly, SameSite cookie, because the terminal WebSocket cannot send a header, and every cookie-authenticated write also carries an anti-CSRF token. The TUI and the mobile app send a session token in a header. Removing a user or revoking their access ends their sessions and disables their Supervisors at once. The factory never lets its last admin be removed or demoted.

### Teams and Directors
- Each team has one **owner** (the user who provisioned it) and zero or more **maintainers**.
- **The owner and maintainers are that team's Directors.** Maintainers can do everything the owner can, except transfer ownership or delete the team.
- **Teams made by duplication or by an agent** (`duplicate`, `from-agent-mail`, `from-agent-bridge`) are owned by the user on whose behalf the request was made: the signed-in user, or the user whose Supervisor or session made it.
- The owner adds and removes maintainers. **The admin** can add a maintainer to any team or transfer its ownership, for example when an owner is away. Every role change is audited.
- All signed-in users can see all teams. Only a team's Directors act on it.
- **Admins acting on a team they do not direct** must give a reason. The action, the reason and the admin are recorded on the team and in the audit log. This is what "a recorded emergency" means everywhere in this document.

### Who holds today's Director actions
| Today | New holder |
|---|---|
| Factory settings, upgrades, the factory-wide dispatch pause, external actors and credentials, deleting teams, the subscription pool and harness logins, the sign-in allowlist and roles | **Admin** |
| A team's dispatch pause and autonomy, scope settings, binding its Supervisor, campaign start, finish, asks and lessons, recompute, approvals and dispositions | **That team's Directors**, and an admin in a recorded emergency |
| Typing into, pasting into or killing an agent's terminal pane | **A Director of that pane's team** (admin for panes that belong to no team) |
| Spawning or killing a cc-bridge shell | **Admin** |
| Issuing a read-only or attachment terminal token, pane preview | Any signed-in user (the read rule) |

The rule that a Director action never arrives through an agent's Mail session stays, and now applies to **every** user-authority route: the single "who is acting" resolver refuses a Mail session as a source of user authority, so routes guarded by plain `require_operator` today gain the refusal too.

### GitHub identity per team
- A team chooses one GitHub identity when it is provisioned (a bot account for the team, or a GitHub App installation, **never a person's own login or sign-in token**). The controller uses it for that team's GitHub calls, and that team's agents use it for `git` and `gh`.
- The existing per-scope `github_auth_mode` and `github_app_installation_id` are the starting point. The credential is held by the factory and provisioned to the team's agent sessions, never shown in the UI or in Mail.
- **Accepted risk.** Every team's agents run as the one shared agent account, so a team's credential files are readable by other teams' agents. Under the trust model (Non-goals) this is accepted, and it is the reason the identity must be a bot or an App installation rather than a person. Prefer short-lived installation tokens issued per lease (the existing `POST /git-credential` path) over long-lived tokens where the auth mode allows it.

### Supervisors
- **Team Supervisors are delegates of a user.** A Supervisor belongs to one user, and it can act only on teams where that user is a Director, and only through the allowlisted actions of the scoped Supervisor grant (#1953, re-based on users). Losing a Director role on a team removes that team from the user's Supervisors at once. A Supervisor may serve several teams of its user. Team Supervisors are **optional**.
- **Supervisor Mail is limited to the user's teams.** In step 5, an external actor's Mail writes (messages, broadcasts, handoffs, context requests) are refused for teams where its user is not a Director, except for the factory Supervisor on teams it covers. Reading its own threads is unchanged.
- **The factory Supervisor is the admin's delegate.** It runs factory matters: checkpoints and upgrades, the factory-wide pause, load and quota, incidents and cleanup. **It acts on a team only if that team has no Supervisor bound.** On a team with its own Supervisor, it observes and raises issues with that Supervisor and the team's Directors.
- **Handover:** for a team whose Supervisor is overdue, the admin or one of the team's Directors can hand the team to the factory Supervisor in one recorded action, and hand it back later. The factory Supervisor never takes over by itself. This avoids two Supervisors acting on one team.
- **The factory Supervisor is required for unattended work.** Once the factory has a second user, no team can enable autonomy unless a factory Supervisor is bound. A single-user factory is not held to this (goal 7). Without one, the factory still runs for hands-on use. If its check-ins become overdue, running teams continue, admins get an overdue finding, and no new team can enable autonomy until it is back.
- **Upgrade:** if exactly one external actor is bound as a Supervisor across the factory's teams, step 5's migration makes it the factory Supervisor; with several, the admin chooses; with none, nothing changes until a second user is added. The factory Supervisor has its own factory-level check-in, separate from team check-ins, so "factory Supervisor overdue" can be detected.
- **Escalation routing:** a team's own Supervisor if it has one, otherwise the factory Supervisor. Nothing goes nowhere.
- **Single user:** that person is the admin and the only Director, and their Supervisor is the factory Supervisor. That is today's setup.
- **Before step 5:** from step 2 until step 5, only the admin's Supervisor writes. It keeps using the admin authority it has today, audited as the admin's Supervisor rather than as "emergency key". Other users' Supervisors may observe and use Mail, but make no Director writes until step 5 gives them a scoped grant.

### TUI and web
- Both sign in with GitHub (the TUI uses the device flow) and send a per-user session, not the shared token. The TUI's Supervisor screen (#1954) and the launcher plan (#1943) take their authority from the signed-in user's roles: watch any team, but launch, type into or stop only a Supervisor that is the user's own delegate, on teams where the user is a Director.

## Approaches considered

1. **Users first, then layer by layer (chosen).** Five steps, each shippable on its own. A single-user factory is unchanged after each one. Step 1 unblocks the rest.
2. **One big multi-user release.** Coherent, but months with nothing usable until the end, and one large migration. Rejected.
3. **Sign-in at an authenticating proxy in front of the factory** (identity in a header). Quick for the browser, but the TUI's device flow and per-user audit fit poorly, and it ties the factory to how it is deployed. Rejected.

## Steps

1. **Users and roles.** Users, admin and member roles, team owner and maintainers. On upgrade, the operator token maps to the first admin user, who owns every existing team. Every `require_director_action()` check becomes "is a Director of this team, or an admin" (factory-wide actions: admin). The audit log records the user. The single-user behaviour is unchanged.
2. **GitHub sign-in:** the OAuth web flow, the TUI device flow, the admin allowlist, sessions. Reads require sign-in once it is configured. Browser cookie sessions with CSRF protection; header tokens for the TUI and mobile. Until step 5, only the admin's Supervisor writes. The operator token is demoted to the emergency key.
3. **Team ownership in the UI and TUI:** showing owners and maintainers, adding and removing maintainers, admin handover and transfer, all audited.
4. **One GitHub identity per team,** for the controller's calls and the agents' `git` and `gh`, building on the scope's auth mode. A bot account or App installation, never a person's own login.
5. **Supervisors as user delegates and the required factory Supervisor:** #1953 rewritten around users, the factory Supervisor fallback and handover, the autonomy requirement and escalation routing, one "effective Supervisor" resolver, a factory-level check-in, Supervisor Mail limited to the user's teams, and promotion of the existing single Supervisor on upgrade.

## Effect on work in flight

- **#1958 (managed runner, PR 2 of #1943):** finish the required fix D1 (the root worker must not open the controller's SQLite database). The runner reserves per external actor today, and in step 5 that actor becomes a user's Supervisor.
- **PR 3 of #1943 (the launcher) is on hold until steps 1 and 5.** Launching means "a user starts their own delegate", which needs users and delegation.
- **#1953 (scoped Supervisor grant)** becomes step 5. Its allowlist and refusals stay, and its subject changes from "the Supervisor" to "a user's Supervisor, limited to that user's teams".

## Decisions made while writing this (author's calls, from the model above)

These answer the reviewer's questions. Each follows from the approved model; flag any you disagree with.

1. **Step 1 is not dead code.** Step 1 adds a single "who is acting" resolver. In step 1 it knows one source, the operator token, which resolves to the first admin user. Every check is rewritten in step 1 to ask the resolver for the user and then check roles. Step 2 only adds more sources (sign-in sessions, the device flow). So step 1 changes enforcement, and a single-user factory behaves the same because its one user is the admin and the owner of everything.
2. **Actions on a team's work items belong to that team's Directors.** The roughly 20 work-item recovery routes guarded by `require_operator` today (cancelling a stranded approval, releasing a recovery checkpoint, cancelling or acknowledging a scope revision, and the rest) become "a Director of the item's team, or an admin". Factory-level reads and settings stay admin. The builder produces the full route-by-route table as the first task of step 1.
3. **The emergency key is an admin, everywhere an admin is allowed.** That includes team-Director routes, because an admin may act on any team in a recorded emergency. Every use of the emergency key is audited as "emergency key", and a team action taken with it is also recorded on the team. Clients that use the token today keep working.
4. **The factory Supervisor is a separate, factory-level binding.** Store it as its own setting, not by writing its actor into teams. `supervisor_actor_id IS NULL` keeps meaning "this team has no Supervisor of its own", and the factory Supervisor covers those teams by rule, without a migration rewriting them. A handover is a separate, recorded marker on the team ("handed to the factory Supervisor" with who and when), so handing back restores the team's own Supervisor exactly. Every place that reads `preset.supervisor_actor_id` directly today (dispatch, wake follow-ups, provider-refusal notices, the watcher, Leader recovery, Mail; about seven call sites) goes through one **effective Supervisor** resolver: the team's own Supervisor unless handed over, else the factory Supervisor. A handover or hand-back bumps `supervisor_binding_version`, so stale bindings are refused.
5. **A team's GitHub credential is never an environment variable.** No `export`, and no tmux global or per-session environment, because tmux exposes those (`show-environment`) to any pane on the server. Provision it as a per-team `gh` configuration directory and git credential helper, readable only by the agent account, that the team's sessions point at. The shared agent account is trusted (see Non-goals), so per-team files are enough. This keeps secrets out of tmux.
6. **Reads require sign-in, but only once sign-in is configured.** (Director decision, 2026-12-04: "require sign-in for reads".) Today most read routes (about 115 of 160) answer without a credential, and some are already operator-only. A shared factory must not show its teams, issues and Supervisor notes to anyone who can reach it. To keep goal 7, the rule switches on with sign-in: a factory with no OAuth app configured keeps today's open reads, and a factory with sign-in configured refuses anonymous reads (401) on every route except the liveness check. Agents keep reading through their own credentials (Mail sessions, the Supervisor's actor credential), and the emergency key reads everything. Clients, including the TUI and the mobile prototype (#1967), send their credential on reads as well as on actions. The step 1 route table classifies every read as any signed-in user, a team's Directors, or admin; a signed-in member sees every team's work and Supervisor status, while factory audit events, external-actor details and settings stay admin. The liveness check answers only up or down; operations findings move behind sign-in. The agent Mail shim gets terminal tokens with its own session credential. An organisation allowlist needs the organisation-read OAuth scope.
7. **Review decisions (Director, 2026-12-04, after an independent review of this design).** (a) The factory Supervisor requirement applies only once a second user exists, and the single bound Supervisor is promoted on upgrade. (b) Only the admin's Supervisor writes between steps 2 and 5. (c) A team's GitHub identity is a bot or App installation, never a person's login; shared-account exposure is an accepted risk. (d) Supervisor Mail writes are limited to the user's teams in step 5. (e) Browser sessions are cookies with CSRF protection; the TUI and mobile use header tokens.
8. **No operator key configured.** The resolver then has no emergency source. Before sign-in is configured, such a factory keeps today's behaviour, including the guards that are open without a key. Configuring sign-in requires an admin, so a factory with sign-in and no key simply has no emergency key; the guards that are open without a key close once sign-in is configured, and settings writes (which run commands as the controller) become admin-only.

## Left to the builder

The schema for users, sessions and team roles; resolving each route's target (work item, scope, campaign, finding, workspace, slot, tmux pane) to its team; session lifetime and storage; how the TUI stores its session; the exact mapping of every existing Director route to "team Director" or "admin"; how a team's GitHub credential is stored and provisioned; migration details beyond "the token becomes the first admin and owns everything"; the UI for the allowlist and roles.
