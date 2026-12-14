# S1: Supervisor ownership (S1a) and revocation (S1b) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S1a and S1b are two factory items and two PRs.

**Goal:** Every Supervisor actor belongs to a user; the bind route refuses an actor whose owner does not direct the team; and every event that ends a user's authority ends their access at once, including live terminal connections.

**Architecture:** S1a adds `owner_user_id` to `mail_external_actors`, checks it in `bind_supervisor`, assigns owners on upgrade only where unambiguous, and unbinds a team from its Supervisor when the owner stops directing it. S1b adds a **revocation service** with typed events, called from each place that ends authority, and an in-process **connection registry** that records the user and session behind every terminal connection and ticket, so the service can close them.

**Tech Stack:** FastAPI, async SQLAlchemy, SQLite compat migrations, pytest.

**Spec:** `docs/superpowers/specs/2026-12-13-directors-and-their-supervisors-design.md` §A Supervisor belongs to a user, §Revocation is immediate, anti-goals.

## Global Constraints

- See the campaign plan's Global Constraints.
- Existing behaviour that must not change: `last_team_director` and `last_admin` refusals (`team_directors_service.py:287, 351`); the bind route's compare-and-set and audit rows (`agent_team_supervisor_service.py:163-212`); a factory with sign-in off.
- **The emergency key** keeps today's bind behaviour (it may bind any actor), audited as today.

## Review Focus

1. An actor bound to two teams whose owner loses one: only that team's `supervisor_actor_id` is cleared. (S1a Task 4.)
2. Upgrade on a factory where one actor is bound to teams directed by two different users: the actor stays unowned and still works for Mail. (S1a Task 3.)
3. Sign-out on one device while the same user is watching from another: only the signed-out session's connections close. (S1b Task 3.)
4. A revocation event raised inside a transaction that later rolls back: connections are closed only after commit. (S1b Task 2.)
5. Browser actors (`browser_user_id` set) are not Supervisor-owned actors and are unaffected by ownership rules. (S1a Task 1.)

## Revision 2026-12-14 (after an independent review). This section wins over the task text below.

- **S1a Task 2:** `check_bind_owner(db, actor_id, preset_id, principal)` runs only when the bound actor **changes**; editing grace seconds on an existing binding is unaffected. `principal=None` means an internal caller (S1a Task 4, S2a): no owner check.
- **S1a Task 4:** `bind_supervisor` commits and rolls back by itself (`agent_team_supervisor_service.py:129-136, 204-206`). Extract `async def _apply_binding(db, preset_id, *, actor_id, grace_seconds, set_grace, recording_actor, expected_binding_version=None, expected_team_context_key=None, now=None) -> dict` that stages the update and the audit row **without committing**; `bind_supervisor` becomes `_apply_binding` + commit. `unbind_teams_no_longer_directed` uses `_apply_binding`; `remove_director` and `remove_user` commit once at the end. Add `test_remove_user_two_teams_failure_rolls_back_all` (inject a failure on the second team; the user is not removed and both teams stay bound).
- **S1a tests:** use `seed_directed_team` from `tests/users/test_users_api.py:80`. Register the `removal_probe` marker in `backend/pyproject.toml` (`[tool.pytest.ini_options] markers`).
- **S1b Task 1:** `terminal_access.authorize_terminal_ticket` (`agent_bridge/terminal_access.py:96-109`) returns `None` for admins and the emergency key; change it to return `TicketPrincipal(user_id: int | None, session_id: int | None, role: str)` for every caller, and add `terminal_access.py` to the files.
- **S1b Task 2:**
  - `ConnectionKey` gains `pane_id: str | None`. Matching for `director_removed` and `admin_demoted` uses `terminal_access._bound_slots(pane_pid, pane_proc_start)` and `_directs_bound_pane`, not `authorize_terminal_ticket` (it needs a `Request`).
  - `queue` registers SQLAlchemy `after_commit` and `after_rollback` listeners on the session's `sync_session`; `after_commit` schedules `asyncio.get_running_loop().create_task(apply(event))` per event and clears `db.info["revocations"]`; `after_rollback` clears it. Tests await the scheduled tasks (`await access_revocation.drain()`, a test helper that awaits pending tasks).
- **S1b Task 3:** drop the "expired session on read" trigger (`resolve_session_identity` filters expired rows out, `user_sessions.py:80-87`, and its caller never commits). Remove `test_expired_session_closes_on_next_read`.
- **S1b Task 4:** the sweep closes connections whose session is revoked, past `expires_at`, **or idle** beyond `user_session_idle_minutes` / `mobile_session_idle_minutes` (`user_sessions.py:96-98`), calling `apply` directly (no transaction). Tests: one per case.
- New test directory `backend/tests/agent_bridge/` needs an `__init__.py` and a `conftest.py` with the `db` fixture copied from `tests/agent_teams/conftest.py:16`.

## Revision 2 — 2026-12-14 (second review). Wins over revision 1 and the task text.

- **Unused tickets (S1b Task 1).** `TerminalTokenStore` gains `revoke_where(predicate: Callable[[TerminalGrant], bool]) -> int`; `apply` calls it with the same matching rules as for connections. At **consumption** (`consume_grant`, the attachment path in `agent_bridge/router.py:360-369`, and both WebSockets `agent_bridge/router.py:384-401`, `cc_bridge/router.py:118-135`) the route re-validates: the ticket's session is still valid (`resolve_session_identity` by session id), the user's role, and for members `_directs_bound_pane`; admin and emergency-key tickets included. Tests: `test_unused_ticket_refused_after_sign_out`, `..._after_demotion`, `..._after_director_removed`, `test_attachment_ticket_revalidated_on_use`.
- **Demotion (S1b Task 2):** `admin_demoted` closes the user's **interactive** connections on every pane they no longer may type into, even where read-only watch remains allowed; read-only connections close only where watch is no longer allowed.
- **Expiry (S1b Task 4):** each registered connection with a session schedules its own close at the session's `expires_at` (`loop.call_at`), so expiry closes on time; the 30 s sweep stays as the backstop for revocations and idle timeouts.
- **Fixtures:** `issue_session` takes a session factory (`tests/users/test_user_sessions.py:67-72`), not the single session that `supervisor_client` uses; build signed-in cases with `read_client` (`tests/users/test_read_authority.py:220-224`).
- **Grant revocation is transactional, not a handler (with S3c1):** the events that revoke grants (`actor_credential_changed`, `user_removed`, `supervisor_stopped`) revoke them in the **same transaction** as the triggering change, by calling `supervisor_grant.revoke_grants` directly at the call site; the post-commit handler only closes connections.

---

<a id="s1a"></a>
## S1a: Supervisor ownership

### Task 1: Schema — `owner_user_id`

**Files:**
- Modify: `backend/app/models/database.py:993-1013` (`MailExternalActor`)
- Modify: `backend/app/database.py` (the `mail_external_actors` compat loop, ~985-991; the PostgreSQL `ADD COLUMN IF NOT EXISTS` block ~1649-1708)
- Test: `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- Produces: `MailExternalActor.owner_user_id: Mapped[int | None]` — FK `factory_users.id`, `ON DELETE SET NULL`, indexed (`ix_mail_external_actors_owner`).

- [ ] **Step 1: Failing test** `test_owner_user_id_added_to_existing_db`: an old-schema SQLite file without the column gains it after `init_db()`, existing rows have `NULL`.
- [ ] **Step 2:** Run `cd backend && pytest tests/test_sqlite_compat_migrations.py -k owner_user_id -v` — Expected: FAIL.
- [ ] **Step 3:** Add the column and both migrations.
- [ ] **Step 4:** Run the test — Expected: PASS.
- [ ] **Step 5:** Commit `feat(supervisor): actors carry an owning user`.

### Task 2: Ownership service and the bind check

**Files:**
- Create: `backend/app/services/supervisor_ownership.py`
- Modify: `backend/app/services/agent_team_supervisor_service.py:163` (`bind_supervisor`)
- Modify: `backend/app/api/v1/agent_teams.py:388` (`update_supervisor`) to pass the principal
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`

**Interfaces:**
- Produces:
  - `class SupervisorOwnershipError(ValueError)` with `.code: str` and `.status: int`.
  - `async def assign_owner(db: AsyncSession, actor_id: int, user_id: int, *, acting: Principal) -> None` — admin only; refuses `actor_owned_by_other_user` (409) if owned by someone else, `actor_bound_to_other_users_team` (409) if bound to a team the user does not direct, `browser_actor_not_assignable` (409) if `browser_user_id` is set.
  - `async def check_bind_owner(db: AsyncSession, actor_id: int, preset_id: int, principal: Principal | None) -> None` — raises `supervisor_owner_not_team_director` (403) when the actor's owner is not a Director of the preset; `supervisor_actor_unowned` (403) when the actor has no owner and sign-in is on; no-op for the emergency key (`principal.credential == "emergency_key"`) and when sign-in is off.
- Consumes: `TeamDirector`, `signin_enabled()` (`app/services/user_sessions.py`).

- [ ] **Step 1: Failing tests** (use `supervisor_client`, `make_actor`, `make_team` from `tests/agent_teams/test_agent_team_supervisor.py` and `seed_user`, `seed_directed_team`, `issue_session` from `tests/users/`):
  - `test_bind_refuses_actor_owned_by_non_director` → 403 `supervisor_owner_not_team_director`, binding unchanged, a refusal audit row.
  - `test_bind_accepts_actor_owned_by_director` → 200, `supervisor_binding_version` +1.
  - `test_bind_refuses_unowned_actor_with_signin_on` → 403 `supervisor_actor_unowned`.
  - `test_emergency_key_binds_any_actor` → 200.
  - `test_signin_off_unchanged` → today's behaviour for an unowned actor.
  - `test_assign_owner_refuses_browser_actor`, `test_assign_owner_refuses_owned_by_other`.
  - Removal probe: `test_removal_probe_bind_owner_check` monkeypatches `check_bind_owner` to a no-op and asserts the first test then fails (mark with `@pytest.mark.removal_probe` and `xfail(strict=True)`).
- [ ] **Step 2:** Run `pytest tests/agent_teams/test_supervisor_ownership.py -v` — Expected: FAIL.
- [ ] **Step 3:** Implement; call `check_bind_owner` inside `bind_supervisor` before the compare-and-set, under the same transaction, when `actor_id is not None`.
- [ ] **Step 4:** Run — Expected: PASS; also `pytest tests/agent_teams/test_agent_team_supervisor.py tests/users -q` stays green.
- [ ] **Step 5:** Commit `feat(supervisor): bind only an actor its team's Director owns`.

### Task 3: Owner routes and the upgrade assignment

**Files:**
- Modify: `backend/app/api/v1/external_agent_mail.py` — add `PUT /actors/{actor_id}/owner` (body `{"user_id": int}`) and `GET /actors/unowned-supervisors`
- Modify: `backend/app/api/v1/route_authority.py` — `("PUT", "/external/agent-mail/actors/{actor_id}/owner"): Authority("admin", reason="Assign a Supervisor actor to a user.")`
- Modify: `backend/app/api/v1/read_authority.py` — `GET /external/agent-mail/actors/unowned-supervisors` in the admin list
- Modify: `backend/app/database.py` — data migration `v46_supervisor_owner_assignment` recorded in `deck_compat_migrations`
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`, `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- Produces: `async def assign_owners_on_upgrade(conn) -> dict[str, int]` in `supervisor_ownership.py` returning counts `{"assigned": n, "left_unowned": m}`.

Rule (design §Upgrade), applied once:
1. Exactly one non-removed `FactoryUser` → every actor with `was_bound_as_supervisor` or a current binding, and `browser_user_id IS NULL`, becomes that user's.
2. Otherwise an actor currently bound only to teams whose `TeamDirector` sets are all exactly `{u}` for the same `u` becomes `u`'s.
3. Every other actor stays unowned. Nothing goes to the first admin by default.

- [ ] **Step 1: Failing tests:** `test_upgrade_single_user_assigns_all`, `test_upgrade_assigns_when_single_director_everywhere`, `test_upgrade_leaves_ambiguous_unowned` (two teams, different Directors), `test_upgrade_ignores_browser_actors`, `test_upgrade_runs_once` (second `init_db()` changes nothing), `test_unowned_supervisor_still_sends_mail`, `test_put_owner_admin_only` (member → 403 `admin_required`).
- [ ] **Step 2:** Run — Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `pytest tests/users/test_route_authority_table.py tests/users/test_read_authority.py -q` — Expected: PASS.
- [ ] **Step 5:** Commit `feat(supervisor): assign Supervisor owners on upgrade only where unambiguous`.

### Task 4: Losing the Director role unbinds that team

**Files:**
- Modify: `backend/app/services/team_directors_service.py:334` (`remove_director`) and `:265` (`remove_user`)
- Modify: `backend/app/services/supervisor_ownership.py`
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`

**Interfaces:**
- Produces: `async def unbind_teams_no_longer_directed(db: AsyncSession, user_id: int, *, reason: str, recording_actor: dict) -> list[int]` — for each preset whose `supervisor_actor_id` is an actor owned by `user_id` and where `user_id` is no longer a Director, calls `bind_supervisor(db, preset_id, actor_id=None, set_grace=False, grace_seconds=None, recording_actor=recording_actor)` in the same transaction; returns the preset ids. Reason codes: `director_removed`, `user_removed`.

- [ ] **Step 1: Failing tests:** `test_remove_director_unbinds_only_that_team` (actor bound to T1 and T2, owner removed from T1 → T1 unbound, T2 bound, audit `supervisor_removed` with reason `director_removed`); `test_remove_user_unbinds_everywhere`; `test_last_director_refusal_unchanged` (refused, nothing unbound); removal probe.
- [ ] **Step 2–4:** Run, implement, run — Expected: FAIL then PASS.
- [ ] **Step 5:** Commit `feat(supervisor): a team leaves its Supervisor when the owner stops directing it`.

---

<a id="s1b"></a>
## S1b: Revocation and the connection registry

### Task 1: Tickets record their principal

**Files:**
- Modify: `backend/app/services/bridge_terminal_tokens.py` (`TerminalGrant`, `TerminalTokenStore.issue`)
- Modify: `backend/app/api/v1/agent_bridge/router.py:323` and `backend/app/api/v1/cc_bridge/router.py:59` (token routes)
- Test: `backend/tests/agent_bridge/test_terminal_ticket_principal.py`

**Interfaces:**
- Produces: `TerminalGrant` gains `user_id: int | None` and `session_id: int | None` (keep `member_user_id` for compatibility, equal to `user_id` for members). `issue(target, purpose, *, user_id: int | None, session_id: int | None, member_user_id: int | None = None)`. Emergency-key tickets carry the bootstrap user's id and `session_id=None`.

- [ ] **Step 1: Failing tests:** admin, member and emergency-key tickets each record the right `user_id`/`session_id`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(bridge): terminal tickets record who asked for them`.

### Task 2: The connection registry and the revocation service

**Files:**
- Create: `backend/app/services/access_revocation.py`
- Modify: `backend/app/services/cc_bridge/pty_relay.py` (`PtyRelay.__init__`, `run`, `close`)
- Modify: both terminal WebSocket routes to pass the consumed grant's principal to the relay
- Test: `backend/tests/agent_bridge/test_access_revocation.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ConnectionKey: connection_id: str; user_id: int | None; session_id: int | None; target: str; pane_pid: int | None; pane_proc_start: str | None; purpose: Literal["readonly", "interactive", "attachment"]; supervisor_actor_id: int | None = None`
  - `def register(key: ConnectionKey, close: Callable[[str], Awaitable[None]]) -> None`; `def unregister(connection_id: str) -> None`.
  - `@dataclass(frozen=True) class RevocationEvent: kind: Literal["director_removed", "user_removed", "session_revoked", "user_sessions_revoked", "admin_demoted", "supervisor_rebound", "actor_credential_changed", "supervisor_stopped"]; user_id: int | None = None; session_id: int | None = None; preset_id: int | None = None; actor_id: int | None = None; binding_key: str | None = None`
  - `def queue(db: AsyncSession, event: RevocationEvent) -> None` — stores the event on the session (`db.info["revocations"]`) and registers an `after_commit` handler once per session; events of a rolled-back transaction are dropped.
  - `RevocationHandler = Callable[[RevocationEvent], Awaitable[None]]`; `def add_handler(handler: RevocationHandler) -> None` — S3c adds grant revocation here; S5 adds Supervisor-terminal rules.
  - `async def apply(event: RevocationEvent) -> int` — closes matching connections (the close reason sent to the client is the event kind) and runs the handlers; returns the number closed.
- Matching in `apply` (S1b covers today's terminals; S5 extends for Supervisor panes):
  - `session_revoked`: `key.session_id == event.session_id`.
  - `user_removed`, `user_sessions_revoked`: `key.user_id == event.user_id`.
  - `director_removed`: `key.user_id == event.user_id` and the pane is bound to a slot of `event.preset_id` (look up via `terminal_access.pane_slot_binding`).
  - `admin_demoted`: `key.user_id == event.user_id` and the user no longer passes `authorize_terminal_ticket` for that pane.
  - `supervisor_rebound`, `actor_credential_changed`, `supervisor_stopped`: handlers only in S1b.

- [ ] **Step 1: Failing tests:** `test_rolled_back_event_closes_nothing`; `test_session_revoked_closes_only_that_session` (two connections, two sessions, one user); `test_director_removed_closes_member_terminal_on_that_team`; `test_handlers_run_after_commit`; `test_relay_unregisters_on_close`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(security): a registry of live terminal connections and a revocation service`.

### Task 3: Raise events where authority ends

**Files:**
- Modify: `backend/app/services/team_directors_service.py` — `remove_director` (`director_removed`), `remove_user` (`user_removed`), `update_user` when `role` goes admin→member (`admin_demoted`), `unclaim_bootstrap` (`user_sessions_revoked`)
- Modify: `backend/app/services/user_sessions.py:120,129` — `revoke_user_sessions` (`user_sessions_revoked`), `revoke_session` (`session_revoked`)
- Modify: `backend/app/services/agent_team_supervisor_service.py:163` — `bind_supervisor` when the actor changes (`supervisor_rebound`, with `preset_id` and the old `actor_id`)
- Modify: `backend/app/services/external_agent_mail_service.py:235` — `change_actor_credential` for `revoke` and `rotate` (`actor_credential_changed`)
- Modify: `backend/app/services/user_sessions.py` `resolve_session_identity` — when it finds a session expired or idle, queue `session_revoked`
- Test: `backend/tests/users/test_revocation_triggers.py`

- [ ] **Step 1: Failing tests,** one per trigger, each with a live registered fake connection and asserting it closed within the request (no polling): `test_sign_out_closes_live_terminal` (through `POST /auth/sign-out`), `test_session_delete_closes_live_terminal`, `test_expired_session_closes_on_next_read`, `test_remove_director_closes`, `test_remove_user_closes`, `test_demotion_closes_admin_terminal_on_undirected_team`, `test_rebind_raises_event`, `test_actor_revoke_and_rotate_raise_event`; and `test_last_director_refusal_raises_nothing`. One removal probe per trigger (parametrized), `xfail(strict=True)`.
- [ ] **Step 2:** Run `pytest tests/users/test_revocation_triggers.py -v` — Expected: FAIL.
- [ ] **Step 3:** Implement: each call site calls `access_revocation.queue(db, RevocationEvent(...))` before its commit.
- [ ] **Step 4:** Run the file and `pytest tests/users tests/agent_bridge tests/agent_mail -q` — Expected: PASS.
- [ ] **Step 5:** Commit `feat(security): every loss of authority closes live access`.

### Task 4: A periodic expiry sweep

Expiry is checked only when a session is read, so an idle socket would outlive its session.

**Files:**
- Modify: `backend/app/services/access_revocation.py` — `async def sweep_expired(db: AsyncSession, now: datetime) -> int`
- Modify: `backend/app/main.py` lifespan — run it every 30 s (skip on the test instance as other loops do)
- Test: `backend/tests/users/test_revocation_triggers.py::test_sweep_closes_expired_session_connection`

- [ ] **Step 1–4:** Test (a session past `expires_at` with a live connection → closed by one sweep), run, implement, run.
- [ ] **Step 5:** Commit `feat(security): close connections of sessions that expire while idle`.
