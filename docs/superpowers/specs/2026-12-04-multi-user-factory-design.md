# Multi-user factory: users, team Directors, sign-in, and Supervisors as delegates

**Status:** design approved in conversation on 2026-12-04, revised the same day after a correctness review and a simplification review (decision 7). To be planned and built in five steps (below).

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
2. Each team has a set of **Directors**. Only they, or an admin, act on the team. Every signed-in user can see every team.
3. Each team has exactly one GitHub identity: the factory's, unless the team replaces it with its own GitHub App installation.
4. Every Supervisor is the **delegate of a user** and can act only where that user can.
5. A **factory Supervisor** covers teams that have no Supervisor of their own, so team Supervisors can be truly optional.
6. Sign-in works the same in the web UI, the TUI and the mobile app, and across several factories, without a separate key per factory.
7. A single-user factory behaves exactly as today after every step.

## Non-goals

- **Isolation between teams or users within one factory.** Users and teams in one factory trust each other like colleagues on one machine. Anyone needing stronger isolation runs a separate factory. The shared agent account stays.
- **Assigning or restricting model subscriptions per user.** Deferred. The subscription pool and harness logins stay an admin resource, shared by all users.
- **More than one GitHub identity inside one team.**
- **Organisation-based admission.** The allowlist names GitHub logins. Admitting a whole GitHub organisation is in the Backlog.
- **Hosted multi-tenant SaaS.**

## Anti-goals (a failure even if it works)

- Any Supervisor or other agent gaining a power its human does not have, or performing a Director action through Mail.
- A user acting on a team where they are not a Director. (An admin who needs to act on a team first adds themselves as a Director, which is recorded.)
- Escalations that reach no one.
- A sleeping laptop, meaning an overdue Supervisor, stopping the whole factory.
- An upgrade that changes behaviour for an existing single-user factory.

## The model

### Users and roles
- **Sign-in with GitHub** is the primary way in: the OAuth web flow in the browser, and the **device flow** in the TUI and the mobile app. The callback is a browser redirect, so a factory on a private network works with outbound access to GitHub only. Each factory registers its own OAuth app (or uses a GitHub App's user sign-in), once, as an admin task.
- **Admission:** a GitHub login can sign in only if an admin has added it to the factory's allowlist. Unknown users get nothing.
- **Roles:** each user is an **admin** or a **member**. There may be several admins. The factory never lets its last admin be removed or demoted.
- **Emergency key:** `OPERATOR_TOKEN` remains as an admin key that works without GitHub. It is used to set up the first admin, and when GitHub or sign-in is unavailable. Its use is audited as "emergency key". **Sign-in can only be configured on a factory that has an operator key**, so there is always an emergency key once sign-in is on.
- **Sessions.** Every client (browser, TUI, mobile) sends a session token in a header. The browser keeps it in sessionStorage, as it keeps the operator key today. Terminal WebSockets keep using today's short-lived, single-use terminal ticket, which is issued over an ordinary authenticated request; no cookie, so no CSRF protection is needed. Accepted risk: script injected into the web UI could read the session token, exactly as it can read the operator key today. Removing a user ends their sessions and disables their Supervisors at once.
- **Reading requires sign-in, once sign-in is configured.** One check covers every read: any signed-in user (or the emergency key) may read; reads that are operator-only today become admin-only. Nobody who merely reaches the factory's address can see its teams, issues or Supervisor notes. The liveness check stays open and answers only up or down (decision 6).

### Teams and Directors
- Each team has a set of one or more **Directors**. The user who creates a team becomes its first Director, and the team shows who created it.
- Any Director of a team can add or remove its Directors. The last Director cannot be removed. Every change is audited.
- **An admin can add themselves (or anyone) as a Director of any team**, for example when its Directors are away. That recorded role change is the emergency record; there is no separate "emergency" mode.
- Teams made by duplication or by an agent (`duplicate`, `from-agent-mail`, `from-agent-bridge`) get as first Director the user on whose behalf the request was made: the signed-in user, or the user whose Supervisor or session made it.
- Deleting a team is an admin action.

### Who holds today's Director actions
| Today | New holder |
|---|---|
| Factory settings, upgrades, the factory-wide dispatch pause, external actors and credentials, deleting teams, the subscription pool and harness logins, the sign-in allowlist and roles, the factory Supervisor binding | **Admin** |
| A team's dispatch pause and autonomy, scope settings, binding its Supervisor, campaign start, finish, asks and lessons, recompute, approvals and dispositions, work-item recovery | **That team's Directors** |
| Typing into, pasting into or killing an agent's terminal pane | **A Director of that pane's team** (admin for panes that belong to no team) |
| Spawning or killing a cc-bridge shell | **Admin** |
| Issuing a read-only or attachment terminal ticket, pane preview | Any signed-in user (the read rule) |

The emergency key is an admin. An admin acts on a team's routes only by being one of its Directors; the emergency key is the exception, because it must work when sign-in does not.

The rule that a Director action never arrives through an agent's Mail session stays, and now applies to **every** user-authority route: the single "who is acting" resolver refuses a Mail session as a source of user authority, so routes guarded by plain `require_operator` today gain the refusal too.

### GitHub identity per team
- By default a team uses the factory's GitHub identity, as today.
- A team's Directors can replace it with **the team's own GitHub App installation**. The controller then uses that installation for the team's GitHub calls, and the team's agents get short-lived installation tokens per lease through the existing `POST /git-credential` path. No long-lived per-team token, and never a person's own login or sign-in token.
- The existing per-scope `github_auth_mode` and `github_app_installation_id` are the starting point.
- **Accepted risk.** All teams' agents run as one shared agent account, so a team's credential is reachable by other teams' agents for the token's short life. This is accepted under the trust model.
- **To check before step 4:** that agents' `gh` can work from installation tokens without an environment variable (decision 5).

### Supervisors
- **Team Supervisors are delegates of a user.** A Supervisor belongs to one user, and it can act only on teams where that user is a Director, and only through the allowlisted actions of the scoped Supervisor grant (#1953, re-based on users). Losing a Director role on a team removes that team from the user's Supervisors at once. A Supervisor may serve several teams of its user. Team Supervisors are **optional**.
- **Supervisor Mail is limited to the user's teams.** In step 5, one check on the Mail send path refuses an external actor's messages, broadcasts, handoffs and context requests to teams where its user is not a Director (the factory Supervisor may write to the teams it covers). Reading its own threads is unchanged.
- **The factory Supervisor is the admin's delegate,** bound once at factory level by an admin. It runs factory matters: checkpoints and upgrades, the factory-wide pause, load and quota, incidents and cleanup. **It acts on a team only if that team has no Supervisor bound.** On a team with its own Supervisor, it observes and raises issues with that Supervisor and the team's Directors.
- **Handover is a rebind.** For a team whose Supervisor is overdue, a Director unbinds it (or binds the factory Supervisor's actor directly) with the existing bind route, which bumps `supervisor_binding_version` and is audited; handing back is binding the team's Supervisor again. The factory Supervisor never takes over by itself.
- **Escalations always reach someone:** the team's own Supervisor, else the factory Supervisor, else an operations finding for admins and the team's Directors.
- **No hard requirement.** Enabling autonomy on a team with no Supervisor of its own while no factory Supervisor is bound shows a warning, not a refusal. An overdue Supervisor stops nothing.
- **Single user:** that person is the admin and the only Director, and their Supervisor is bound to their teams as today. Nothing changes until they choose to bind a factory Supervisor.
- **Before step 5:** members' Supervisors hold only their Mail credential, and Mail sessions are refused Director actions, so only the admin's Supervisor (which uses the operator key, as today) writes. No extra mechanism; its writes are audited as "emergency key" until step 5.

### TUI, web and mobile
- All sign in with GitHub (the TUI and mobile use the device flow) and send a per-user session, not the shared token. The TUI's Supervisor screen (#1954) and the launcher plan (#1943) take their authority from the signed-in user's roles: watch any team, but launch, type into or stop only a Supervisor that is the user's own delegate, on teams where the user is a Director.

## Approaches considered

1. **Users first, then layer by layer (chosen).** Five steps, each shippable on its own. A single-user factory is unchanged after each one. Step 1 unblocks the rest.
2. **One big multi-user release.** Coherent, but months with nothing usable until the end, and one large migration. Rejected.
3. **Sign-in at an authenticating proxy in front of the factory** (identity in a header). Quick for the browser, but the TUI's device flow and per-user audit fit poorly, and it ties the factory to how it is deployed. Rejected.

## Steps

1. **Users, roles and team Directors (backend).** Users, admin and member roles, each team's set of Directors, and the API to manage them (add and remove Directors, last-Director and last-admin guards). One "who is acting" resolver; every guard asks it. On upgrade, the operator key maps to the first admin user, who becomes a Director of every existing team. The audit log records the user. The single-user behaviour is unchanged.
2. **GitHub sign-in:** the OAuth web flow, the device flow, the login allowlist, header-token sessions, terminal tickets issued to signed-in users. Reads require sign-in once it is configured. Sign-in needs an operator key. The operator key becomes the emergency key.
3. **Teams and Directors in the UI and TUI:** showing a team's Directors and creator, adding and removing Directors, admins adding themselves, enabling actions by role. Client work only, on step 1's API.
4. **A team's own GitHub App installation (optional),** for the controller's calls and the agents' `git` and `gh`, through per-lease installation tokens.
5. **Supervisors as user delegates and the factory Supervisor:** #1953 rewritten around users, the factory-level binding, escalation fallback, Supervisor Mail limited to the user's teams.

## Effect on work in flight

- **#1958 (managed runner, PR 2 of #1943):** merged. The runner reserves per external actor today, and in step 5 that actor becomes a user's Supervisor.
- **PR 3 of #1943 (the launcher) is on hold until steps 1 and 5.** Launching means "a user starts their own delegate", which needs users and delegation.
- **#1953 (scoped Supervisor grant)** becomes step 5. Its allowlist and refusals stay, and its subject changes from "the Supervisor" to "a user's Supervisor, limited to that user's teams".

## Decisions

1. **Step 1 is not dead code.** Step 1 adds a single "who is acting" resolver. In step 1 it knows one source, the operator key, which resolves to the first admin user. Every check is rewritten in step 1 to ask the resolver for the user and then check roles. Step 2 only adds a source (sign-in sessions). So step 1 changes enforcement, and a single-user factory behaves the same because its one user is the admin and a Director of everything.
2. **Actions on a team's work items belong to that team's Directors.** The roughly 20 work-item recovery routes guarded by `require_operator` today become "a Director of the item's team". Factory-level settings stay admin. Step 1 starts with a table of every **write** route (team Directors or admin) and how each route's target (work item, scope, campaign, finding, workspace, slot, tmux pane) resolves to a team. Reads need no table (decision 6).
3. **The emergency key is an admin, and counts as a Director of every team.** It must work when sign-in does not, and clients that use the key today keep working. Every use is audited as "emergency key".
4. **The factory Supervisor is a separate, factory-level binding.** Store it as its own setting, not by writing its actor into teams. `supervisor_actor_id IS NULL` keeps meaning "this team has no Supervisor of its own". Only the places that send a notice to a team's Supervisor (provider-refusal notices, wake follow-ups, operations health, dispatch, the watcher) use one small helper, "the team's Supervisor, else the factory Supervisor, else a finding". Authority is one rule: a Supervisor acts on a team bound to it, or on an unbound team if it is the factory Supervisor. Handover is the existing rebind, so no marker, no extra resolver and no separate check-in.
5. **A team's GitHub credential is never an environment variable.** No `export`, and no tmux global or per-session environment, because tmux exposes those (`show-environment`) to any pane on the server. Agents get it through a git credential helper and `gh` configuration that fetch a per-lease installation token.
6. **Reads require sign-in, but only once sign-in is configured.** (Director decision, 2026-12-04.) A factory with no sign-in configured keeps today's reads, open and operator-only alike (goal 7). With sign-in configured, one global dependency refuses an anonymous read (401) everywhere except the liveness check; any signed-in user reads; reads that are operator-only today become admin-only. `factory_read_visibility` gains a "user" branch. A test enumerates the registered read routes so a new route cannot slip through open. Agents keep reading through their own credentials (Mail sessions, the Supervisor's actor credential), and the agent Mail shim gets terminal tickets with its own session credential. The liveness check answers only up or down; operations findings move behind sign-in.
7. **Review decisions (Director, 2026-12-04).** After a correctness review and a simplification review: one set of Directors per team (no owner/maintainer split); admins act on a team by adding themselves as a Director (no per-action reason); header-token sessions everywhere, no cookie or CSRF; logins only, no organisation allowlist; sign-in requires an operator key; no interim "admin's Supervisor only" rule beyond what already holds; the factory Supervisor is a fallback recipient and rebind target, with no hard autonomy requirement, handover marker, effective-Supervisor resolver or factory check-in; a team's own identity is an optional GitHub App installation, never a person's login; Supervisor Mail is limited to the user's teams.

## Left to the builder

The schema for users, sessions and Directors; session lifetime and storage; how the TUI and mobile store their session; the write-route table and target-to-team resolution (decision 2); revoking a removed user's sessions and Supervisors; migration details beyond "the key becomes the first admin and a Director of every team"; the UI for the allowlist and roles.
