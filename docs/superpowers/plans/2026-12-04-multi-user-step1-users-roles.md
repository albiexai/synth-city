# Multi-user step 1: users, roles and team Directors — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In Synth City this plan is delivered as v4.5 campaign work items, one per task, under verifier review (see "Delivery").

**Goal:** Give the factory users (admin, member), a set of Directors per team, and one "who is acting" resolver that every user-authority guard asks — with the operator key as its only source in this step, so a single-user factory behaves as today (one intended exception, below).

**Architecture:** A declarative route-authority table (`app/api/v1/route_authority.py`) names, for every write route, the two terminal-ticket routes and the terminal WebSockets, who may call it and how its target resolves to a team. A test keeps the table and the registered routes in lockstep and checks each route's actual guard matches its entry. A resolver (`app/services/principal.py`) turns request credentials into a `Principal` (today: the operator key → the bootstrap admin). Guards built on it replace `require_operator` / `require_director_action` / the settings guards on the routes the table assigns. Users and Directors live in two new tables, created by the existing SQLite compat migration path.

**Tech Stack:** FastAPI (locked at 0.162.2 in `backend/uv.lock`), async SQLAlchemy, SQLite (compat migrations in `backend/app/database.py`), pytest + httpx ASGI client.

**Spec:** `docs/superpowers/specs/2026-12-04-multi-user-factory-design.md` (on `master` since `b25b457b`). Issue: #1961. Revised after an independent review (see the PR).

## Global Constraints

- A single-user factory behaves as today after this step (goal 7): every existing route answers the operator key with the same status codes, `detail` codes and audit rows (`operator_token_unconfigured` 503, `operator_token_required` 401, `operator_token_invalid` 401, `director_action_not_via_mail` 403, `director_confirmation_required` 400).
- **The one intended behaviour change:** routes on plain `require_operator` and the settings guards today accept the operator key together with a current Mail session (`via = mail_tool`); after Task 5 they refuse it with 403 `director_action_not_via_mail`, like `require_director_action` routes already do (design: the Mail refusal "now applies to every user-authority route"). Real agents are unaffected (the Mail shim never sends the operator key). Tests that pin the old answer are updated in Task 5 and listed in its PR, starting with `backend/tests/test_audit_via.py:208-217` (force-release via Mail session → now 403).
- **Refusal order** on every resolver-backed guard, matching `require_director_action` today (`app/api/v1/deps.py:279-306`): (1) Mail session → 403 `director_action_not_via_mail`, audited with a `member` actor when the key is missing or wrong and an `operator` actor when it is valid (`enforce_director_access_path`, pinned by `tests/test_audit_via.py:321-341`); (2) key → 503 / 401; (3) role or team → 403 `admin_required` / `not_team_director`; (4) typed confirmation → 400 `director_confirmation_required`.
- Installs with **no** operator key keep today's behaviour: the settings family (`require_operator_for_writes`, `require_operator_for_file_access`, `require_mail_director`) stays open; `require_operator` routes stay 503.
- The operator key is an admin and counts as a Director of every team (design decision 3). The bootstrap user it resolves to can never be demoted or removed.
- Audit: `actor_kind` stays `"operator"` for the operator key. It is an authorization input today (`campaign_finish_service.py:37`, `campaign_design_review_service.py:570,602`, `campaign_snapshot_service.py:3069`) and the UI labels it "Director" (`frontend/src/features/factory/auditFeed.ts`). The acting user is recorded additively in a new column. `actor_kind = "user"` is reserved for step 2 sessions.
- Do not key anything on `agent_team_presets.created_by`: it is client-supplied (`deck-ui`, `mcp`, `agent-mail`, `agent-bridge`).
- Existing `factory_audit_events` rows are never rewritten.
- No sign-in, sessions, read restrictions or Supervisor changes in this step (steps 2 and 5). Reads stay as they are, including the new `GET .../directors`.
- Never put credentials in environment variables, logs or test output.

## Revision 2026-12-05 (after a builder check and an independent Fable review). This section wins over the task text below.

**R1. The live probe (Task 1 Step 4b) is restricted.**
- **Preflight:** the probe first calls `GET /api/v1/factory/audit-events` with no credential. It continues **only** on 401 `operator_token_required`, and aborts on 503, 200 or anything else. With no key configured, the settings writes are open and would run.
- It probes write routes **only** for the holders `admin`, `team_director`, `any_user` and `agent_or_team_director`, plus `settings` after the preflight.
- It **never** probes `open`, `agent` or `inline` entries.
- It sends **no request body**, and discards response bodies; it keeps only status and `detail` code.
- **Excluded by name, with reasons in the script:**
  - `POST /agent-mail/members/{member_id}/queue-inbox-check` (a refusal writes a `mail_wake_attempts` row);
  - the reads `/health` and `/api/v1/health` (they sweep findings);
  - `/mcp/registry/*` and `/agents/skills/registry` (outbound calls);
  - `/statusline/check-nodejs` (spawns a process);
  - `/usage/*` (a heavy scan).
- Each request has a 10 s timeout. Pane targets use `__probe_no_such_pane__`, never `0`.
- Its tests pin a configured key. They add `test_probe_aborts_without_configured_key` (a no-key app means abort with no write calls) and assert that **no** `subprocess` or `httpx` call is made.
- **Order at release:**
  1. a clean post-upgrade run on the **isolated instance**;
  2. then the live factory.
- The **allowed diff** is only the new routes added by step 1, which go from 404 to 401. The probe cannot observe the intended change (it needs a valid key plus a Mail session); `test_single_user_unchanged.py` covers that. This corrects campaign design §10, which listed a Mail-session refusal.

**R2. The database-copy baseline moves into S1-a (Task 1),** as campaign design §10 says.
- `test_on_database_copy` runs in a **subprocess** with `DATABASE_URL` set before import, because the engine is built at import.
- The copy is made with the SQLite backup API (`sqlite3.connect(src).backup(dst)`), never `cp`, into `tmp_path`, and deleted after the run.
- Valid-key calls are limited to routes with no tmux, git or GitHub effect (a fixed list in the test). `subprocess` and `httpx` are patched to fail the test.
- The Supervisor runs it on the isolated instance only.

**R3. The guard mechanism (Task 5):**
- **One** request-time dependency, `require_route_authority`, looks up `ROUTE_AUTHORITY[(method, route.path_format)]` and applies the holder, targets and confirmation.
- It is attached **once per router** in `app/api/v1/router.py` (`include_router(..., dependencies=[Depends(require_route_authority)])`), and the old per-route guards are removed. The targets are not repeated in every route.
- `inline=True` entries (the ticket routes, both WebSockets and `queue-inbox-check`) keep their inline checks and are exempt from `test_route_guard_matches_table`.
- **S1-c is split up front:**
  - **S1-c1:** Task 4 (targets, without the pane resolver), the guard functions and their unit tests. Nothing is switched.
  - **S1-c2:** switch the routers to `require_route_authority`, update the pinned tests, and add the Mail refusal everywhere.
- Until S1-c2 merges, `test_route_guard_matches_table` runs against an explicit, shrinking `PENDING_SWITCH` set of modules, empty after S1-c2.

**R4. The bootstrap user in test databases:** `bootstrap_user_id(db)` creates the bootstrap admin **lazily** when an operator key is configured and no bootstrap row exists, idempotently under the partial unique index. Fixtures built with `create_all` keep working. Test: `test_bootstrap_created_lazily_once`.

**R5. Audit (Task 7):** the guard sets a `current_principal` contextvar for the request. `factory_audit_service.derive_actor(actor_kind="operator", ...)` reads it to set `actor_user_id`, so the 23 service call sites need no new parameter. `actor_kind`, `actor_reference` and `via` are unchanged.

**R6. The pane resolver** (`team_for("pane", …)`) moves from Task 4 to Task 8 (S1-e), its only user.

## Review Focus

1. **Two path ids naming different teams** (scope + workspace, scope + work item, campaign + scope, preset + item). A member who directs the team of one id but not the other must be refused. Every team-bearing parameter is resolved; disagreement resolves to `None`. Tests in Tasks 4 and 5.
2. **A target id that does not exist or is not an integer.** A member must get 403 `not_team_director`, an admin must reach the handler's own 404, and neither may get a 500. Tests in Task 4 (`None`) and Task 5 (refusal and 404).
3. **A reused id.** Preset ids can be reused after deletion (no `sqlite_autoincrement`), campaigns survive team deletion (`campaigns.preset_id` has no foreign key), and pane bindings outlive their panes. A Director of the new team must not gain the old team's campaign, and a stale pane binding must not authorize anyone. Tests in Task 4.
4. **Operator key plus Mail session on a former plain-`require_operator` route.** Now 403 `director_action_not_via_mail`, with the audit actor rules above. Test in Task 5.
5. **Removing the last Director or demoting the last admin concurrently.** Two concurrent removals of the last two Directors leave one. Test in Task 6.

---

### Task 1: Route-authority table, lockstep test and goal-7 baseline (no behaviour change)

The issue's "first task". It records today's routes and assigns each its step-1 holder. Nothing is enforced differently yet. The Director reviews this table in the PR.

**Files:**
- Create: `backend/app/api/v1/route_authority.py`
- Create: `backend/tests/users/__init__.py`, `backend/tests/users/test_route_authority_table.py`, `backend/tests/users/test_single_user_unchanged.py`

**Interfaces:**
- Produces:
  ```python
  TargetKind = Literal["preset", "scope", "work_item", "campaign", "design_finding", "workspace", "slot", "pane"]
  @dataclass(frozen=True)
  class Authority:
      holder: Literal["admin", "team_director", "any_user", "agent", "agent_or_team_director", "settings", "open"]
      targets: tuple[tuple[TargetKind, str], ...] = ()   # (kind, path or query parameter); every team-bearing id in the route
      confirm: str | None = None                         # the typed confirmation the route requires today, if any
      reason: str | None = None                          # required for "open", "agent" and "admin"-by-default entries
  ROUTE_AUTHORITY: dict[tuple[str, str], Authority]      # key: (METHOD or "WEBSOCKET", full path)
  def registered_routes() -> list[tuple[str, str]]       # every write APIRoute, every APIWebSocketRoute, and the two GET terminal-ticket routes
  ```
- Holders: `admin`; `team_director` (a Director of every target's team; the operator key counts as a Director of every team; **an admin who is not a Director must first add themselves**, design decision 7); `any_user` (any resolved principal: team creation, `from-agent-mail`, `from-agent-bridge`, `duplicate`); `agent` (only an agent's Mail session calls it; not user authority); `agent_or_team_director` (the seven `require_mail_session_or_operator` routes: the session branch unchanged, the key branch as `team_director`, or `admin` when no target); `settings` (the settings family: admin when a key is configured, open otherwise; this includes `POST /external/agent-mail/actors`, on `require_mail_director` today); `open` (deliberately unauthenticated today, with a reason).
- Param → kind: `preset_id`→`preset`; `scope_id`→`scope`; `item_id`, `work_item_id`→`work_item` (revision, review and approval-request routes under an item resolve through the item); `campaign_id`→`campaign` (including `/campaigns/{campaign_id}/asks/{request_id}`); `finding_id`→`design_finding`; `workspace_id`→`workspace`; `slot_id`→`slot`; `target` (path `{target:path}` or the ticket routes' query parameter)→`pane`.

- [ ] **Step 1: Write the failing tests** in `test_route_authority_table.py`:
  - `test_every_route_has_an_authority`: `set(registered_routes()) - ROUTE_AUTHORITY.keys() == set()`.
  - `test_no_stale_entries`: `ROUTE_AUTHORITY.keys() - set(registered_routes()) == set()`.
  - `test_targets_name_real_parameters`: each target's parameter appears in the path as `{p}` or `{p:path}`, or is a declared query parameter of the endpoint.
  - `test_reasons_present` for `open`, `agent`, and every `admin` entry whose route has no target and is not in the design's admin list.
  - `test_confirm_matches_today`: each entry's `confirm` equals the `confirm` argument of the route's current `require_director_action(...)`.
  Build `registered_routes()` the way `tests/test_settings_write_guard.py:39` does (each module's own `router` plus the prefixes from `app/api/v1/router.py`), over **every** module under `app/api/v1/`, including `agent_bridge` and `cc_bridge`. No router is included twice today; `launch/plan` and `plan-launch` are separate aliases and get identical entries.
- [ ] Also write `test_single_user_unchanged.py::test_operator_key_results_unchanged`: for one route of each existing guard kind and each holder, call it (a) with the operator key, (b) with no key, (c) with a wrong key, (d) on an install with no key configured, and assert status, `detail` code and the audit row's `actor_kind`/`via` against literals. **Leave out** "key plus Mail session" on plain-`require_operator` and settings routes (the intended change). It passes on `master` as written and must stay unchanged through every later task.
- [ ] **Step 2: Run** `cd backend && pytest tests/users/test_route_authority_table.py -v` — expected FAIL (module missing). `pytest tests/users/test_single_user_unchanged.py -v` — expected PASS (baseline).
- [ ] **Step 3: Write `route_authority.py`.** From the design's table:
  - `admin`: factory settings, upgrades and every `factory_maintenance.py` route, the factory-wide dispatch pause, external-actor credentials and management (other than `POST /external/agent-mail/actors`, which is `settings`), deleting a team (`DELETE /presets/{preset_id}`), the subscription pool and harness logins, cc-bridge spawn, kill and **interactive** tickets, user and role management (Task 6).
  - `team_director`: a team's dispatch pause and autonomy, scope settings and test suites, deleting a scope, binding its Supervisor, campaign start, finish, asks, lessons and recompute, approvals and dispositions, the work-item recovery routes, delivery policy per scope or item, killing an agent-bridge pane (`DELETE /agent-bridge/sessions/{target}`), the agent-bridge **interactive** ticket. Agent-bridge **paste** stays `agent_or_team_director` (it is on `require_mail_session_or_operator` today; the agent-session branch is unchanged). The GET previews of campaign start and finish take the **same holder as their POST** (`team_director`).
  - A route with no derivable team that the design does not list as admin gets `admin` with a `reason`; never invent a body-parameter resolver in this step.
  - Every `open` and every reason-bearing `admin` entry is listed in the PR description for the Director.
- [ ] **Step 4: Run** the tests — expected PASS.
- [ ] **Step 4b: Live read-only probe** (v4.5 campaign design §10). Create `scripts/single-user-probe.py` with `python3 scripts/single-user-probe.py --base-url URL [--out FILE]`.
  - It calls every **read** route from `registered_routes()`' read counterpart (GET routes, excluding the WebSocket and terminal-ticket routes) **with no credential**.
  - It calls every **write** route from `ROUTE_AUTHORITY` only in **refusal paths**: (a) with no key, and (b) with the fixed wrong key `probe-wrong-key-not-a-secret`.
  - It records `{method, path, status, detail_code}` sorted as JSON. It never reads a real key and never sends a valid one, so it changes no state.
  - Path parameters use the literal `0`, which no real target has.
  - It refuses a non-loopback URL unless `--allow-remote` is passed.
  - Tests in `backend/tests/users/test_single_user_probe.py`, run against the ASGI app: `test_probe_changes_no_rows` (row counts of every table equal before and after), `test_probe_never_sends_a_valid_key` (a spy on the outgoing headers), `test_probe_output_has_no_secrets`.
  - The Supervisor runs it on the live factory before and after the v4.5 upgrade and diffs the two outputs. With sign-in not configured, the only allowed difference is the documented intended change.
- [ ] **Step 5: Commit** `feat(users): route-authority table for every write and terminal route (#1961)`.

### Task 2: Users and team Directors schema, migration and bootstrap

**Files:**
- Modify: `backend/app/models/database.py` (new models after `MailExternalActor`; one column on `AgentTeamPreset`)
- Modify: `backend/app/database.py` (`_run_sqlite_compat_migrations` and the PostgreSQL branch of `init_db`)
- Create: `backend/app/services/user_bootstrap.py`
- Test: `backend/tests/users/test_user_bootstrap.py`; extend `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- Produces:
  ```python
  class FactoryUser(Base):            # __tablename__ = "factory_users"
      id: int; github_login: str | None (unique, nullable until step 2); display_name: str
      role: str  # "admin" | "member"
      is_bootstrap: bool              # partial unique index: at most one row WHERE is_bootstrap
      created_at: datetime; removed_at: datetime | None
  class TeamDirector(Base):           # __tablename__ = "team_directors"; PK (preset_id, user_id)
      preset_id: int  FK agent_team_presets.id ON DELETE CASCADE
      user_id: int    FK factory_users.id
      added_at: datetime; added_by_user_id: int | None
  AgentTeamPreset.created_by_user_id: int | None  FK factory_users.id ON DELETE SET NULL
  async def ensure_bootstrap_admin(conn) -> tuple[int, bool]   # (bootstrap user id, created_now)
  async def bootstrap_user_id(db: AsyncSession) -> int
  ```
- Bootstrap values: `display_name = "Director"`, `role = "admin"`, `is_bootstrap = True`, `github_login = NULL`.
- **Backfill once:** only when `ensure_bootstrap_admin` creates the user (`created_now`), insert a `team_directors` row for every existing preset, in the same transaction. Later starts never re-add a Director someone removed.

- [ ] **Step 1: Write the failing tests:**
  - `test_fresh_install_creates_one_bootstrap_admin`.
  - `test_upgrade_makes_bootstrap_a_director_of_every_team`: legacy schema built inline as the existing tests in `test_sqlite_compat_migrations.py` do, three presets, run migrations, three `team_directors` rows.
  - `test_restart_does_not_readd_a_removed_director`: migrate, delete one `team_directors` row, migrate again, still deleted.
  - `test_second_bootstrap_row_is_rejected` (partial unique index).
  - `test_deleting_a_team_removes_its_director_rows` (cascade, SQLite FKs on).
  - In `test_sqlite_compat_migrations.py`: the new tables, index and column exist after migrating a pre-step-1 database.
- [ ] **Step 2: Run** `pytest tests/users/test_user_bootstrap.py tests/test_sqlite_compat_migrations.py -v` — FAIL.
- [ ] **Step 3: Implement.** `ALTER TABLE agent_team_presets ADD COLUMN created_by_user_id INTEGER` in the SQLite compat path when absent, `ADD COLUMN IF NOT EXISTS` in the PostgreSQL branch. Bootstrap and backfill run after `create_all`.
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): users and team Directors tables, bootstrap admin on upgrade (#1961)`.

### Task 3: The "who is acting" resolver

**Files:**
- Create: `backend/app/services/principal.py`
- Test: `backend/tests/users/test_principal.py`

**Interfaces:**
- Consumes: `bootstrap_user_id` (Task 2); `require_operator`, `operator_write_context`, `enforce_director_access_path` (`app/api/v1/deps.py`).
- Produces:
  ```python
  @dataclass(frozen=True)
  class Principal:
      user_id: int
      role: Literal["admin", "member"]
      credential: Literal["emergency_key"]     # step 2 adds "session"
      via: str                                  # ui | api | mail_tool, from operator_write_context
  PrincipalSource = Callable[[Request, AsyncSession], Awaitable[Principal | None]]
  PRINCIPAL_SOURCES: list[PrincipalSource]      # step 1: [operator_key_source]
  async def resolve_principal(request: Request, db: AsyncSession, context: dict, *,
                              source: str, preset_id: int | None = None) -> Principal
  ```
- Behaviour, in this order: (1) if `context["via"] == "mail_tool"`, call `enforce_director_access_path(db, context, operator_token=..., source=source, preset_id=preset_id)` (unchanged refusal and audit); (2) try each source, first non-`None` wins; with none, raise exactly what `require_operator` raises (503/401). The operator-key source **always** returns the bootstrap user as `role="admin"`, whatever its row says. A removed non-bootstrap user never resolves (relevant from step 2).

- [ ] **Step 1: Write the failing tests:** valid key → bootstrap admin, `credential="emergency_key"`; missing, wrong and unconfigured key → the three codes; Mail session with a valid key → 403 and an `operator` actor; Mail session with a wrong or empty key → 403 and a `member` actor (not 401/503); an injected member source (via `monkeypatch` on `PRINCIPAL_SOURCES`, the pattern Tasks 4–8 use) is honoured.
- [ ] **Step 2: Run** `pytest tests/users/test_principal.py -v` — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): one resolver for who is acting (#1961)`.

### Task 4: Target-to-team resolution

**Files:**
- Create: `backend/app/services/team_targets.py`
- Test: `backend/tests/users/test_team_targets.py`

**Interfaces:**
- Consumes: `TargetKind`, `Authority.targets` (Task 1).
- Produces:
  ```python
  async def team_for(db: AsyncSession, kind: TargetKind, raw: str) -> int | None
  async def team_for_route(db: AsyncSession, targets: tuple[tuple[TargetKind, str], ...],
                           params: Mapping[str, str]) -> int | None
  ```
  `team_for_route` resolves every target; it returns the team id only when all resolve to the same team, and `None` when any is missing, malformed (not an integer in `1..2**63-1`, except `pane`), teamless, or they disagree.
- Chains:
  - scope → `team_github_scopes.preset_id`;
  - work item → `github_work_items.scope_id` → scope;
  - workspace → `github_workspaces.scope_id` → scope;
  - slot → `agent_team_slots.preset_id`;
  - campaign → the team whose **active** context key (`factory_context_keys`, `key_kind='team'`, `retired_at IS NULL`) equals `campaigns.team_context_key`; `campaigns.preset_id` alone is not trusted (no foreign key; ids can be reused);
  - design finding → `campaign_design_findings.review_id` → `campaign_design_reviews.campaign_id` → campaign;
  - pane → the live pane behind the tmux target: its `(pane_pid, pane_proc_start)` read from tmux and `peer_process` at request time, matched against `agent_pane_bindings` (`uix_pane_binding`) → `preset_id`. No live pane, or no binding for it → `None`. Never match on `tmux_target` text alone.

- [ ] **Step 1: Write the failing tests:** one per kind with a seeded chain; missing id → `None`; `"abc"` and `"9" * 30` → `None`, no exception; Review Focus 1: scope of team A plus workspace of team B → `None`; Review Focus 3: a campaign whose team was deleted and whose preset id was reused → `None`; a binding whose pane process no longer exists, or exists with a different start time → `None`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): resolve a route's targets to one team (#1961)`.

### Task 5: Guards on the resolver, applied by the table

**Files:**
- Modify: `backend/app/api/v1/deps.py` (add guards; `require_director_action` delegates)
- Modify: every route module the table assigns to `admin`, `team_director`, `any_user`, `agent_or_team_director` or `settings`
- Modify: the existing tests that pin the intended change (list them in the PR)
- Test: `backend/tests/users/test_guards.py`; extend `test_route_authority_table.py`

**Interfaces:**
- Consumes: `resolve_principal`, `team_for_route`, `ROUTE_AUTHORITY`.
- Produces (each a dependency factory returning a `Principal`, following the refusal order in Global Constraints; the `source` passed to the resolver is `f"director_action.{route.name}"`, as today):
  ```python
  def require_admin(confirm: str | None = None)
  def require_team_director(targets: tuple[tuple[TargetKind, str], ...], confirm: str | None = None)
  def require_any_user(confirm: str | None = None)
  def require_settings_admin()     # no key configured → open (returns None); else require_admin()
  def require_mail_session_or_team_director(targets: tuple[tuple[TargetKind, str], ...])  # session → MailAgentSession, unchanged; else require_team_director
  def require_director_action(confirm: str | None = None)  # kept as an alias of require_admin(confirm)
  ```
- Refusals: not a Director of the route's team → 403 `{"code": "not_team_director"}`; a member on an admin route → 403 `{"code": "admin_required"}`; `team_for_route` returns `None` → admins pass to the handler (its own 404), members get 403 `not_team_director`. An admin who is not a Director of the route's team gets 403 `not_team_director`, like a member (design decision 7). The operator key is a Director of every team. Only when `team_for_route` returns `None` does an admin reach the handler.

- [ ] **Step 1: Write the failing tests:**
  - `test_route_guard_matches_table` (in the table test): for each entry, the route's dependency tree contains the guard for its holder with the entry's `targets` and `confirm`, and no bare `require_operator`, `require_operator_for_writes`, `require_operator_for_file_access` or `require_mail_director`. `agent` and `open` entries keep their current dependencies.
  - In `test_guards.py`, with an injected member source:
    - a Director of team A reaches A's route and gets 403 `not_team_director` on B's;
    - a member gets 403 `admin_required` on an admin route, and reaches an `any_user` route (team creation);
    - Review Focus 1: a two-id route where the member directs only one team → 403;
    - a member on a missing item → 403, an admin → 404;
    - the refusal order on one `confirm` route (campaign start, `"START"`): Mail beats a bad key, a bad key beats a missing confirm, a member's 403 beats a missing confirm;
    - Review Focus 4: key plus Mail session → 403 `director_action_not_via_mail` on scope delete, one `factory_maintenance.py` route and one settings write;
    - no key configured: a settings write stays open, a `require_operator` route stays 503.
- [ ] **Step 2: Run** `pytest tests/users -v` — FAIL.
- [ ] **Step 3: Implement** the guards, then switch routes module by module following the table.
- [ ] **Step 4: Run** `pytest tests/users -v` and the full backend suite `pytest tests/ -q` — PASS. `test_single_user_unchanged.py` must pass unchanged. Any other existing test that changes result is a regression unless it pins the intended change; update those, and only those, and list them in the PR.
- [ ] **Step 5: Commit** per module group, e.g. `feat(users): team routes require a Director of the team (#1961)`.

### Task 6: Users and Directors API, team creators, last-admin and last-Director guards

**Files:**
- Create: `backend/app/api/v1/users.py` (register in `router.py`)
- Create: `backend/app/services/team_directors_service.py`
- Modify: `backend/app/services/agent_team_service.py` and `backend/app/api/v1/agent_teams.py` (team creation, `duplicate`, `from-agent-mail`, `from-agent-bridge` take the acting `Principal`, and set `created_by_user_id` and the first Director)
- Modify: `backend/app/api/v1/route_authority.py` (entries for the new routes)
- Test: `backend/tests/users/test_users_api.py`, `backend/tests/users/test_team_directors_api.py`

**Interfaces:**
- Produces routes (JSON; ids are integers):
  - `GET /api/v1/users` → `[{id, github_login, display_name, role, is_bootstrap}]` (a read: open in step 1, like other reads)
  - `POST /api/v1/users` (admin) `{github_login, display_name, role}` → 201; duplicate login → 409 `user_exists`
  - `PATCH /api/v1/users/{user_id}` (admin) `{role?, display_name?}`; demoting the last admin → 409 `last_admin`; any change to the bootstrap user's role → 409 `bootstrap_user_fixed`
  - `DELETE /api/v1/users/{user_id}` (admin) sets `removed_at`; the bootstrap user → 409 `bootstrap_user_fixed`; the last admin → 409 `last_admin`; would leave a team with no Director → 409 `last_team_director` with the team ids
  - `GET /api/v1/agent-teams/presets/{preset_id}/directors` → `{created_by_user_id, directors: [{user_id, display_name, added_at, added_by_user_id}]}` (a read: open, design goal 2)
  - `POST .../directors` (team_director) `{user_id}` → 201; an admin may add themselves or anyone to any team
  - `DELETE .../directors/{user_id}` (team_director); last Director → 409 `last_team_director`
- Every user and Director change records a `policy_change` audit event naming the team and the subject user (Task 7 then adds the acting user's id to these too).
- Team creation: the acting principal's user becomes `created_by_user_id` and the first Director. In step 1 that is always the bootstrap user, because the operator key is the only source.
- The last-Director and last-admin guards are single conditional statements (`DELETE ... WHERE (SELECT COUNT(*) ...) > 1`), so a concurrent pair cannot both succeed.

- [ ] **Step 1: Write the failing tests:** each route's success and refusal above; a member cannot add a Director to a team they do not direct; an admin adds themselves to such a team and then passes a `team_director` route on it; a team created by an injected member principal lists that member as creator and only Director; Review Focus 5: two concurrent `DELETE`s of the last two Directors leave one (two sessions on a file-backed temporary database, not in-memory).
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): manage users and team Directors (#1961)`.

### Task 7: Audit records the acting user (additive)

**Files:**
- Modify: `backend/app/models/database.py` (`FactoryAuditEvent.actor_user_id: int | None`, FK `factory_users.id` ON DELETE SET NULL) and `backend/app/database.py` (column in both migration paths)
- Modify: `backend/app/services/factory_audit_service.py` (`derive_actor` accepts `user_id: int | None` for `actor_kind="operator"` and sets `actor_user_id`; `actor_kind`, `actor_reference` and `via` unchanged)
- Modify: `backend/app/api/v1/deps.py` (`operator_audit_actor(context, principal)` passes the principal's `user_id`)
- Test: `backend/tests/users/test_user_audit.py`

**Interfaces:**
- Consumes: `Principal` (Task 3); the audit calls added in Task 6.
- Produces: every resolver-backed write's audit row has `actor_kind="operator"`, `actor_reference="shared-operator-credential"`, today's `via`, and `actor_user_id` = the bootstrap user's id. No reader of `actor_kind` changes.

- [ ] **Step 1: Write the failing tests:** an operator-key write records `actor_user_id` = bootstrap id with every other field as before; a Task 6 Director change records the actor's and subject's ids; an old row without the column's value reads back unchanged; `campaign_finish_service._require_director` still accepts an operator-key actor.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS, plus `pytest tests/ -q`.
- [ ] **Step 5: Commit** `feat(users): audit events record the acting user (#1961)`.

### Task 8: Terminal and bridge authority

**Files:**
- Modify: `backend/app/api/v1/agent_bridge/router.py` (`get_terminal_token`, the paste and kill routes), `backend/app/api/v1/cc_bridge/router.py` (`get_terminal_token`, spawn, kill)
- Test: extend `backend/tests/test_bridge_terminal_authority.py`

**Interfaces:**
- Consumes: `resolve_principal`, `team_for`(`"pane"`, target), `require_admin`, `require_team_director`.
- Behaviour:
  - **Ticket routes** (`GET .../token`, `target` and `purpose` are query parameters): keep the inline check, but when `purpose == "interactive"`, resolve the principal and then require a Director of `team_for("pane", target)` on agent-bridge (admin when `None`), and admin on cc-bridge. Read-only and attachment tickets are unchanged in this step (the read rule is step 2).
  - Agent-bridge paste, agent-bridge kill and cc-bridge spawn and kill are switched in **Task 5** (S1-c2) by the table guard like every other dependency-guarded route. Task 8 covers only the **inline** entries: the two ticket routes and the two WebSockets.
  - The WebSocket still accepts only the ticket.

- [ ] **Step 1: Write the failing tests:** a member Director of the pane's team gets an agent-bridge interactive ticket; a member of another team → 403 `not_team_director`; a pane with no live binding → admin only; a cc-bridge interactive ticket or spawn as a member → 403 `admin_required`; a read-only ticket needs no credential, as today; operator-key behaviour unchanged.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): terminal input needs a Director of the pane's team (#1961)`.

### Task 9: Upgrade proof and documentation

**Files:**
- Modify: `backend/tests/users/test_single_user_unchanged.py`
- Create: `docs/guide/users-and-team-directors.md`; modify `docs/api/agent-teams.md` (Directors routes) and the changelog's Unreleased section

- [ ] **Step 1: Extend** `test_single_user_unchanged.py` with a run on a database built with a pre-step-1 schema (inline legacy tables, as in `test_sqlite_compat_migrations.py`) and then migrated, using the literals from Task 1 unchanged.
- [ ] **Step 1b:** add `test_single_user_unchanged.py::test_on_database_copy`. It is skipped unless `SINGLE_USER_BASELINE_DB` names a SQLite file; it copies that file to `tmp_path` and runs the Task 1 literals against the migrated copy. The Supervisor runs it on the isolated instance with a copy of the live database (never the live file).
- [ ] **Step 2: Run** the full backend suite `cd backend && pytest tests/ -q` — PASS.
- [ ] **Step 3: Write the guide:** what an admin, a member and a team Director can do; that the operator key is the first admin and a Director of every team, and cannot be demoted; that an operator key sent with an agent's Mail session is now refused everywhere; that sign-in arrives in step 2 (#1962); the error codes `admin_required`, `not_team_director`, `last_team_director`, `last_admin`, `user_exists`, `bootstrap_user_fixed`.
- [ ] **Step 4: Commit** `docs(users): users and team Directors (#1961)`.

## Delivery (revised 2026-12-05 for the v4.5 campaign)

The v4.5 pace rule applies: **one work item and PR per item, under 1,500 changed lines**. Every item is labelled **`security`**, so V2 reviews first, then V1, who removes the hold. Each item re-runs `test_single_user_unchanged.py`; any diff from the Task 1 literals blocks.

| Item | Tasks | Ready when | Notes |
|---|---|---|---|
| **S1-a1** | 1: the table (with the `inline` marker), lockstep test, baseline literals, the database-copy baseline (R2) | at launch | The Director also reviews the table (every `open` and reason-bearing `admin` entry). |
| **S1-a2** | 1 Step 4b: the live read-only probe (R1) | after S1-a1 | |
| **S1-b** | 2 and 3: schema, migration, bootstrap (with R4); the resolver | after S1-a1 | Unblocks step 2's sessions item. |
| **S1-c1** | 4 (without panes) and the guard functions with unit tests (R3); nothing switched | after S1-b | |
| **S1-c2** | 5: routers switched to `require_route_authority`, pinned tests updated, `PENDING_SWITCH` emptied | after S1-c1 | |
| **S1-d** | 6: users and Directors API, team creators, last-admin and last-Director guards | after S1-c2 | Unblocks installation-health IH-5a and step 3 (web). |
| **S1-e** | 7 (audit user, R5), 8 (inline ticket and WebSocket authority, pane resolver R6), 9 (upgrade proof, docs) | after S1-d | |

**Not in step 1** (v4.5 campaign design §10 and §11): the bootstrap admin **claiming a GitHub login** is part of step 2. #1292 (external actors) is in v4.6.
