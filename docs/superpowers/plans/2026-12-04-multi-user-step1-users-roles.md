# Multi-user step 1: users, roles and team Directors — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In Synth City this plan is delivered as v4.5 campaign work items, one per task, under verifier review (see "Delivery").

**Goal:** Give the factory users (admin, member), a set of Directors per team, and one "who is acting" resolver that every guard asks — with the operator key as its only source in this step, so a single-user factory behaves exactly as today.

**Architecture:** A declarative route-authority table (`app/api/v1/route_authority.py`) names, for every write route and terminal WebSocket, who may call it and how its target resolves to a team; a test keeps the table and the registered routes in lockstep and checks each route's actual guard matches its entry. A resolver (`app/services/principal.py`) turns request credentials into a `Principal` (today: the operator key → the bootstrap admin). Two guards built on it, `require_admin` and `require_team_director(kind, param)`, replace `require_operator` / `require_director_action` on the routes the table assigns. Users and Directors live in two new tables, created by the existing SQLite compat migration path.

**Tech Stack:** FastAPI, async SQLAlchemy, SQLite (compat migrations in `backend/app/database.py`), pytest + httpx ASGI client.

**Spec:** `docs/superpowers/specs/2026-12-04-multi-user-factory-design.md` (on `master` since `b25b457b`). Issue: #1961.

## Global Constraints

- A single-user factory behaves exactly as today after this step (goal 7): every existing route answers the operator key exactly as before, with the same status codes and `detail` codes (`operator_token_unconfigured` 503, `operator_token_required` 401, `operator_token_invalid` 401, `director_action_not_via_mail` 403, `director_confirmation_required` 400).
- Installs with **no** operator key keep today's behaviour: `require_operator_for_writes`, `require_operator_for_file_access` and `require_mail_director` stay open; `require_operator` routes stay 503. (Design decision 8 was dropped; sign-in later requires a key.)
- The operator key is an admin and counts as a Director of every team (design decision 3). Every use is audited with credential `emergency_key`.
- A Director action never arrives through an agent's Mail session: the resolver refuses a Mail session as a source of **user** authority on every user-authority route (design "Who holds today's Director actions"). Routes where an agent's Mail session is itself the intended caller (`require_mail_session`, the session branch of `require_mail_session_or_operator`) are agent routes, not user-authority routes, and keep working.
- Do not key anything on `agent_team_presets.created_by`: it is client-supplied (`deck-ui`, `mcp`, `agent-mail`, `agent-bridge`).
- Existing `factory_audit_events` rows are never rewritten; they keep `actor_kind = "operator"`.
- No sign-in, sessions, read restrictions or Supervisor changes in this step (steps 2 and 5).
- Never put credentials in environment variables, logs or test output.

## Review Focus

1. **A route mounted under two prefixes.** `app/api/v1/router.py` includes some sub-routers twice (for example `/agent-bridge/...` and the bridge module's own paths); both registrations must be in the table with the same authority. Test: Task 1's lockstep test enumerates registrations, not modules.
2. **A target id that does not exist or is not an integer.** A member calling a team route on a missing item must get a refusal (403 `not_team_director`), an admin must reach the handler's own 404, and neither may get a 500. Tests in Task 4 (resolution returns `None`) and Task 5 (the refusal and the 404).
3. **First start after upgrade, and a second start.** The bootstrap admin and its Director rows are created once; a restart creates nothing new, and a team created after the upgrade gets its creator as Director. Test in Task 2.
4. **Both headers sent at once** (operator key plus a current Mail session token, i.e. `via = mail_tool`). Must be refused with `director_action_not_via_mail` on every user-authority route, including those on plain `require_operator` today (scope delete, `factory_maintenance.py`). Test in Task 5.
5. **Removing the last Director or demoting the last admin under concurrency.** Two concurrent removals of the last two Directors must leave one. Test in Task 6.

---

### Task 1: Route-authority table and lockstep test (no behaviour change)

The issue's "first task". It records today's routes and assigns each its step-1 holder; nothing is enforced differently yet. The Director reviews this table in the PR.

**Files:**
- Create: `backend/app/api/v1/route_authority.py`
- Create: `backend/tests/users/__init__.py`, `backend/tests/users/test_route_authority_table.py`, `backend/tests/users/test_single_user_unchanged.py`

**Interfaces:**
- Produces:
  ```python
  TargetKind = Literal["preset", "scope", "work_item", "campaign", "design_finding", "design_review",
                       "workspace", "slot", "pane", "revision", "approval_request"]
  @dataclass(frozen=True)
  class Authority:
      holder: Literal["admin", "team_director", "agent", "settings", "open"]
      target: TargetKind | None = None      # required when holder == "team_director"
      param: str | None = None              # the path parameter carrying the target id
      reason: str | None = None             # required when holder == "open" or "agent"
  ROUTE_AUTHORITY: dict[tuple[str, str], Authority]   # key: (METHOD, full path as registered)
  def registered_routes(app) -> list[tuple[str, str]]  # every write APIRoute + every APIWebSocketRoute, all registrations
  ```
- Holders: `admin` (factory-wide), `team_director` (a Director of the target's team, or admin), `agent` (an agent's Mail session is the caller; not user authority), `settings` (`require_operator_for_writes` / `require_operator_for_file_access` / `require_mail_director` family: admin when a key is configured, open otherwise), `open` (deliberately unauthenticated today, with a reason).

- [ ] **Step 1: Write the failing tests** in `test_route_authority_table.py`:
  - `test_every_write_route_has_an_authority`: `set(registered_routes(app)) - ROUTE_AUTHORITY.keys() == set()`.
  - `test_no_stale_entries`: `ROUTE_AUTHORITY.keys() - set(registered_routes(app)) == set()`.
  - `test_team_director_entries_name_target_and_param`: each `team_director` entry has `target` and a `param` that appears as `{param}` in its path.
  - `test_open_and_agent_entries_have_reasons`.
  - `test_double_mounted_routes_agree`: registrations that differ only by router prefix carry equal `Authority`.
  Enumerate registrations by walking `app.router.routes` recursively through included routers (FastAPI 0.143 does not flatten `app.routes`; see the note in `tests/test_settings_write_guard.py`).
  Also write `test_single_user_unchanged.py::test_operator_key_results_unchanged`: for one route per `Authority.holder` (and per existing guard kind), call it with the operator key, with no key, and with the key plus a current Mail session, on a seeded database, and assert the status and `detail` code against literals. It passes on `master` as written, and stays unchanged through every later task: it is the goal-7 proof.
- [ ] **Step 2: Run** `cd backend && pytest tests/users/test_route_authority_table.py -v` — expected FAIL (module missing). Run `pytest tests/users/test_single_user_unchanged.py -v` — expected PASS (baseline).
- [ ] **Step 3: Write `route_authority.py`.** Assignment rules, from the design's table:
  - `admin`: factory settings, upgrades and `factory_maintenance.py`, the factory-wide dispatch pause, external actors and their credentials (`external_agent_mail.py` actor routes), deleting a team, the subscription pool and harness logins, cc-bridge spawn and kill, interactive terminal tickets for panes with no team, user and role management (Task 6).
  - `team_director`: a team's dispatch pause and autonomy, scope settings and test suites, binding its Supervisor, campaign start/finish/asks/lessons/recompute, approvals and dispositions, the ~20 work-item recovery routes, delivery policy per scope or item, typing/pasting/killing a pane of the team. Param → target: `preset_id`→`preset`, `scope_id`→`scope`, `item_id`/`work_item_id`→`work_item`, `campaign_id`→`campaign`, `finding_id`→`design_finding`, `review_id`→`design_review`, `workspace_id`→`workspace`, `slot_id`→`slot`, `target`→`pane`, `revision_number`/`revision_id`→`revision` (resolve through `item_id`), `request_id`→`approval_request` (through `item_id` or `campaign_id`).
  - `agent`: routes guarded only by `require_mail_session` today; the session branch of `require_mail_session_or_operator` (record its operator branch as `team_director` or `admin` in a comment and in Task 5).
  - `settings`: routes under `SETTINGS_WRITES` / `SCOPED_SETTINGS` in `router.py`, and `require_operator_for_file_access`, `require_mail_director` routes.
  - `open`: anything unguarded today that is not an agent route, each with a reason. Every `open` entry is listed in the PR description for the Director.
  Where a route's team cannot be derived from its path, use `admin` and say so in `reason`-style comment; never invent a body-parameter resolver in this step.
- [ ] **Step 4: Run** the tests — expected PASS.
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
      is_bootstrap: bool              # exactly one row, the operator key's user
      created_at: datetime; removed_at: datetime | None
  class TeamDirector(Base):           # __tablename__ = "team_directors"; PK (preset_id, user_id)
      preset_id: int  FK agent_team_presets.id ON DELETE CASCADE
      user_id: int    FK factory_users.id
      added_at: datetime; added_by_user_id: int | None
  AgentTeamPreset.created_by_user_id: int | None  FK factory_users.id ON DELETE SET NULL
  async def ensure_bootstrap_admin(conn) -> int   # returns the bootstrap user's id; idempotent
  async def bootstrap_user_id(db: AsyncSession) -> int
  ```
- Bootstrap values: `display_name = "Director"`, `role = "admin"`, `is_bootstrap = True`, `github_login = NULL`.

- [ ] **Step 1: Write the failing tests:**
  - `test_fresh_install_creates_one_bootstrap_admin`: after `init_db`, one `factory_users` row with `is_bootstrap=True, role="admin"`.
  - `test_upgrade_makes_bootstrap_a_director_of_every_team`: seed three presets on a pre-upgrade schema (no `factory_users`), run migrations, assert three `team_directors` rows for the bootstrap user.
  - `test_migration_is_idempotent`: run migrations twice; row counts unchanged.
  - `test_deleting_a_team_removes_its_director_rows` (cascade with SQLite FKs on).
  - In `test_sqlite_compat_migrations.py`: the new tables and column exist after migrating a pre-step-1 database.
- [ ] **Step 2: Run** `pytest tests/users/test_user_bootstrap.py tests/test_sqlite_compat_migrations.py -v` — expected FAIL.
- [ ] **Step 3: Implement** the models; `ALTER TABLE agent_team_presets ADD COLUMN created_by_user_id INTEGER` in the SQLite compat path when absent (and `ADD COLUMN IF NOT EXISTS` in the PostgreSQL branch); call `ensure_bootstrap_admin` then insert missing `team_directors` rows for every preset with `INSERT ... SELECT ... WHERE NOT EXISTS`, in one transaction, after `create_all`.
- [ ] **Step 4: Run** the tests — expected PASS.
- [ ] **Step 5: Commit** `feat(users): users and team Directors tables, bootstrap admin on upgrade (#1961)`.

### Task 3: The "who is acting" resolver

**Files:**
- Create: `backend/app/services/principal.py`
- Test: `backend/tests/users/test_principal.py`

**Interfaces:**
- Consumes: `bootstrap_user_id` (Task 2); `require_operator`, `operator_write_context` (`app/api/v1/deps.py`).
- Produces:
  ```python
  @dataclass(frozen=True)
  class Principal:
      user_id: int
      role: Literal["admin", "member"]
      credential: Literal["emergency_key"]     # step 2 adds "session"
      via: str                                  # from operator_write_context: ui | api | mail_tool
  PrincipalSource = Callable[[Request, AsyncSession], Awaitable[Principal | None]]
  PRINCIPAL_SOURCES: list[PrincipalSource]      # step 1: [operator_key_source]
  async def resolve_principal(request: Request, db: AsyncSession, context: dict) -> Principal
  ```
- Behaviour: each source returns a `Principal` or `None`; the first non-`None` wins. With the operator-key source only, `resolve_principal` raises exactly what `require_operator` raises today (503/401 codes above) when no source matches. If `context["via"] == "mail_tool"` it raises via `enforce_director_access_path` (unchanged refusal and audit). A removed user (`removed_at` set) never resolves.

- [ ] **Step 1: Write the failing tests:** valid key → bootstrap admin with `credential="emergency_key"`; missing/invalid/unconfigured key → the three existing codes; key plus a current Mail session → 403 `director_action_not_via_mail`; an injected test source returning a member principal is honoured (tests use `monkeypatch` on `PRINCIPAL_SOURCES`, which is also how Tasks 4–6 test members).
- [ ] **Step 2: Run** `pytest tests/users/test_principal.py -v` — FAIL.
- [ ] **Step 3: Implement** `principal.py`.
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): one resolver for who is acting (#1961)`.

### Task 4: Target-to-team resolution

**Files:**
- Create: `backend/app/services/team_targets.py`
- Test: `backend/tests/users/test_team_targets.py`

**Interfaces:**
- Consumes: `TargetKind` (Task 1).
- Produces: `async def team_for_target(db: AsyncSession, kind: TargetKind, path_params: dict[str, str]) -> int | None` — the owning `agent_team_presets.id`, or `None` when the target does not exist, the id is not an integer in `1..2**63-1`, or the target has no team.
- Chains (from the models): scope → `team_github_scopes.preset_id`; work item → `github_work_items.scope_id` → scope; campaign → `campaigns.preset_id`; design finding/review → `campaign_id` → campaign; workspace → `github_workspaces.scope_id` → scope; slot → `agent_team_slots.preset_id`; pane (`target`) → `agent_pane_bindings.tmux_target` → `preset_id` (latest binding); revision / approval request → their `item_id` or `campaign_id` in the same path.

- [ ] **Step 1: Write the failing tests:** one per kind with a seeded chain returning the right preset; missing id → `None`; `"abc"` and `"9" * 30` → `None`, no exception.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): resolve a route's target to its team (#1961)`.

### Task 5: Guards on the resolver, applied by the table

**Files:**
- Modify: `backend/app/api/v1/deps.py` (add guards; `require_director_action` delegates)
- Modify: every route module the table assigns to `admin` or `team_director` (replace `require_operator` / `require_director_action()` with the table's guard; keep each route's `confirm` argument)
- Test: `backend/tests/users/test_guards.py`; extend `test_route_authority_table.py`

**Interfaces:**
- Consumes: `resolve_principal`, `team_for_target`, `ROUTE_AUTHORITY`.
- Produces:
  ```python
  def require_admin(confirm: str | None = None) -> Callable           # dependency → Principal
  def require_team_director(kind: TargetKind, param: str, confirm: str | None = None) -> Callable  # → Principal
  def require_director_action(confirm: str | None = None)  # kept: now == require_admin(confirm); used only where the table says admin
  ```
- Refusals: member without Director role → 403 `{"code": "not_team_director"}`; member on an admin route → 403 `{"code": "admin_required"}`; target resolves to `None` → admin passes through to the handler (its own 404), member gets 403 `not_team_director`. Admins pass every `team_director` route.

- [ ] **Step 1: Write the failing tests:**
  - `test_route_guard_matches_table` (in the table test): for each entry, the route's dependency tree contains `require_admin` for `admin`, `require_team_director` with the entry's `(target, param)` for `team_director`, and no `require_operator` for either.
  - In `test_guards.py`, with an injected member source: Director of team A → 2xx/handler result on A's route, 403 `not_team_director` on team B's; member → 403 `admin_required` on an admin route; operator key → same result as before on a sample of each guard kind (scope delete, maintenance, campaign start with `confirm="START"`, recovery route); key plus Mail session → 403 `director_action_not_via_mail` on scope delete and one `factory_maintenance.py` route (Review Focus 4); member on a missing item → 403, admin → 404.
- [ ] **Step 2: Run** `pytest tests/users -v` — FAIL.
- [ ] **Step 3: Implement** the guards, then switch routes module by module, following the table.
- [ ] **Step 4: Run** `pytest tests/users -v` and the full backend suite `pytest tests/ -x -q` — PASS; any existing test that changes result is a goal-7 regression, not a test to update.
- [ ] **Step 5: Commit** per module group, e.g. `feat(users): team routes require a Director of the team (#1961)`.

### Task 6: Users and Directors API, team creators, last-admin and last-Director guards

**Files:**
- Create: `backend/app/api/v1/users.py` (register in `router.py`)
- Create: `backend/app/services/team_directors_service.py`
- Modify: `backend/app/services/agent_team_service.py` (team creation, `duplicate`, `from-agent-mail`, `from-agent-bridge` set `created_by_user_id` and the first Director)
- Modify: `backend/app/api/v1/route_authority.py` (entries for the new routes)
- Test: `backend/tests/users/test_users_api.py`, `backend/tests/users/test_team_directors_api.py`

**Interfaces:**
- Produces routes (JSON; ids are integers):
  - `GET /api/v1/users` (admin) → `[{id, github_login, display_name, role, is_bootstrap}]`
  - `POST /api/v1/users` (admin) `{github_login, display_name, role}` → 201 user; duplicate login → 409 `user_exists`
  - `PATCH /api/v1/users/{user_id}` (admin) `{role?, display_name?}`; demoting the last admin → 409 `last_admin`
  - `DELETE /api/v1/users/{user_id}` (admin) sets `removed_at`; removing the last admin → 409 `last_admin`; removing a user drops their Director rows unless that would leave a team with none → 409 `last_team_director` with the team ids
  - `GET /api/v1/agent-teams/presets/{preset_id}/directors` (team_director) → `{created_by_user_id, directors: [{user_id, display_name, added_at, added_by_user_id}]}`
  - `POST .../directors` (team_director) `{user_id}` → 201; an admin may add themselves to any team
  - `DELETE .../directors/{user_id}` (team_director); last Director → 409 `last_team_director`
- Team creation: the acting principal's user becomes `created_by_user_id` and the first Director. Agent-made teams (`from-agent-mail`, `from-agent-bridge`) have no user principal in step 1: they get the bootstrap admin, with a code comment pointing to step 2.
- The guards use one statement each (conditional `DELETE ... WHERE (SELECT COUNT(*) ...) > 1`), so a concurrent pair cannot both succeed.

- [ ] **Step 1: Write the failing tests:** each route's success and refusal above; a member cannot add a Director to a team they do not direct; an admin adds themselves to such a team, then passes a `team_director` route on it; Review Focus 5: two concurrent `DELETE` of the last two Directors leave exactly one (`asyncio.gather` on two sessions).
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): manage users and team Directors (#1961)`.

### Task 7: Audit records the acting user

**Files:**
- Modify: `backend/app/services/factory_audit_service.py` (`derive_actor`, `ACCESS_PATHS` unchanged)
- Modify: `backend/app/api/v1/deps.py` (`operator_audit_actor` takes a `Principal`)
- Test: `backend/tests/users/test_user_audit.py`

**Interfaces:**
- Produces: `derive_actor(actor_kind="user", user_id=..., credential="emergency_key", via=...)` → `{"actor_kind": "user", "actor_reference": "user:<id>:emergency_key", "via": ...}`. Old `operator` rows are untouched; `"operator"` stays a valid kind for reading history.
- Every Director and user change in Task 6 records a `policy_change` event with the acting user and the team.

- [ ] **Step 1: Write the failing tests:** a write with the operator key records `actor_kind="user"`, the bootstrap id and `emergency_key`; adding and removing a Director records an event naming actor, team and subject user; a pre-existing `operator` row reads back unchanged.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): audit events name the acting user (#1961)`.

### Task 8: Terminal and bridge authority

**Files:**
- Modify: `backend/app/api/v1/agent_bridge/router.py` (`get_terminal_token`), `backend/app/api/v1/cc_bridge/router.py` (spawn, kill, token)
- Test: extend `backend/tests/test_bridge_terminal_authority.py`

**Interfaces:**
- Consumes: `require_team_director("pane", "target")`, `require_admin()`.
- Behaviour: `purpose=interactive` → Director of the pane's team (admin when the pane has no team); cc-bridge spawn and kill → admin. Read-only and attachment tickets are unchanged in this step (the read rule arrives in step 2). The WebSocket still accepts only the ticket.

- [ ] **Step 1: Write the failing tests:** member Director of the pane's team gets an interactive ticket; member of another team → 403 `not_team_director`; pane with no binding → admin only; cc-bridge spawn as member → 403 `admin_required`; operator key behaviour unchanged.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(users): terminal input needs a Director of the pane's team (#1961)`.

### Task 9: Upgrade proof and documentation

**Files:**
- Modify: `backend/tests/users/test_single_user_unchanged.py`
- Create: `docs/guide/users-and-team-directors.md`; modify `docs/api/agent-teams.md` (Directors routes) and the changelog's Unreleased section

- [ ] **Step 1: Extend** `test_single_user_unchanged.py` with a run on a database migrated from a v4.4.2-shaped seed (the fixture used by `test_sqlite_compat_migrations.py`), with the literals from Task 1 unchanged.
- [ ] **Step 2: Run** the full backend suite `cd backend && pytest tests/ -q` — PASS.
- [ ] **Step 3: Write the guide:** what an admin, a member and a team Director can do; that the operator key is the first admin and a Director of every team; that sign-in arrives in step 2 (#1962); the error codes `admin_required`, `not_team_director`, `last_team_director`, `last_admin`, `user_exists`.
- [ ] **Step 4: Commit** `docs(users): users and team Directors (#1961)`.

## Delivery

Nine work items for the v4.5 campaign, in this order: 1 → 2 → (3, 4 in parallel) → 5 → (6, 7, 8 in parallel) → 9. Task 1's PR is reviewed by the Director as well as the verifier (it is the authority decision for every route). Task 5 is the largest; if its diff exceeds ~400 lines, split it by module group, one work item each, all depending on Tasks 3 and 4.
