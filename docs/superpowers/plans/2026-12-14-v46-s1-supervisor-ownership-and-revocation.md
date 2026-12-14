# S1: Supervisor ownership (S1a) and revocation (S1b) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S1a and S1b are two factory items and two PRs.

**Goal:** Every Supervisor actor belongs to a user; the bind route refuses an actor whose owner does not direct the team; and every event that ends a user's authority ends their access at once, including live terminal connections and unused tickets.

**Architecture:** S1a adds `owner_user_id` to `mail_external_actors`, checks it when a binding changes, assigns owners on upgrade only where unambiguous, and unbinds a team when its Supervisor's owner stops directing it. S1b makes every terminal ticket and connection carry the user and session behind it, adds an in-process registry of live connections, and a revocation service that closes connections and cancels unused tickets after the triggering change commits.

**Tech Stack:** FastAPI, async SQLAlchemy, SQLite compat migrations, pytest.

**Spec:** `docs/superpowers/specs/2026-12-13-directors-and-their-supervisors-design.md` §A Supervisor belongs to a user, §Revocation is immediate, anti-goals.

## Global Constraints

- See the campaign plan's Global Constraints.
- Unchanged: the `last_team_director` and `last_admin` refusals (`app/services/team_directors_service.py:287, 351`); the bind route's compare-and-set and audit rows (`app/services/agent_team_supervisor_service.py:163-212`); a factory with sign-in off.
- The emergency key may bind any actor, audited as today.
- Test fixtures: `seed_user`, `seed_directed_team` (the one in `tests/users/test_users_api.py:72-80`), `issue_session` (takes a session factory, `tests/users/test_user_sessions.py:67-72`), `read_client` (`tests/users/test_read_authority.py:220-224`) for signed-in cases; `supervisor_client`, `make_actor`, `make_team` from `tests/agent_teams/test_agent_team_supervisor.py`.
- Register the `removal_probe` marker in `backend/pyproject.toml` (`[tool.pytest.ini_options] markers`). A removal probe is a test marked `removal_probe` and `xfail(strict=True)` that disables one guard with `monkeypatch` and runs the guard's refusal assertion.

## Review Focus

1. An actor bound to two teams whose owner loses one: only that team is unbound. (S1a Task 4.)
2. Upgrade with one actor bound to teams directed by two different users: the actor stays unowned and still works for Mail. (S1a Task 3.)
3. Sign-out on one device while the same user watches from another: only the signed-out session's connections close. (S1b Task 3.)
4. A revocation inside a transaction that rolls back: nothing is closed. (S1b Task 2.)
5. A ticket issued before sign-out and used after it: refused. (S1b Task 3.)

---

<a id="s1a"></a>
## S1a: Supervisor ownership

### Task 1: Schema — `owner_user_id`

**Files:**
- Modify: `backend/app/models/database.py:993-1013` (`MailExternalActor`)
- Modify: `backend/app/database.py` (the `mail_external_actors` compat loop ~985-991; the PostgreSQL `ADD COLUMN IF NOT EXISTS` block ~1649-1708)
- Test: `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- Produces: `MailExternalActor.owner_user_id: Mapped[int | None]` — FK `factory_users.id`, `ON DELETE SET NULL`, index `ix_mail_external_actors_owner`.

- [ ] **Step 1:** Failing test `test_owner_user_id_added_to_existing_db`: an old-schema SQLite file gains the column after `init_db()`; existing rows are `NULL`.
- [ ] **Step 2:** `cd backend && pytest tests/test_sqlite_compat_migrations.py -k owner_user_id -v` — FAIL.
- [ ] **Step 3:** Add the column and both migrations.
- [ ] **Step 4:** Same command — PASS.
- [ ] **Step 5:** Commit `feat(supervisor): actors carry an owning user`.

### Task 2: A non-committing binding step, and the owner check

**Files:**
- Modify: `backend/app/services/agent_team_supervisor_service.py:129-212`
- Create: `backend/app/services/supervisor_ownership.py`
- Modify: `backend/app/api/v1/agent_teams.py:388` (`update_supervisor` passes the principal)
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`

**Interfaces:**
- Produces:
  - `async def apply_binding(db, preset_id: int, *, actor_id: int | None, grace_seconds: int | None, set_grace: bool, recording_actor: dict | None, expected_binding_version: int | None = None, expected_team_context_key: str | None = None, now: datetime | None = None) -> dict` — today's `bind_supervisor` body (compare-and-set update and audit rows) **without** commit or rollback; raises `ValueError("supervisor_binding_changed")` on a miss. `bind_supervisor` keeps its signature and becomes `apply_binding` + commit (rollback on error).
  - `class SupervisorOwnershipError(ValueError)` with `code: str`, `status: int`.
  - `async def check_bind_owner(db, actor_id: int, preset_id: int, principal: Principal) -> None` — raises `supervisor_owner_not_team_director` (403) if the actor's owner is not a Director of the preset; `supervisor_actor_unowned` (403) if the actor has no owner and sign-in is on. No-op for the emergency key and with sign-in off.
- The route calls `check_bind_owner` only when the request **changes** the bound actor to a non-null actor. Internal callers (Task 4, S2, S4) call `apply_binding` directly and do their own checks.

- [ ] **Step 1:** Failing tests: `test_bind_refuses_actor_owned_by_non_director` (403, binding unchanged); `test_bind_accepts_actor_owned_by_director` (200, version +1); `test_bind_refuses_unowned_actor_with_signin_on`; `test_emergency_key_binds_any_actor`; `test_signin_off_unchanged`; `test_grace_edit_on_legacy_unowned_binding_allowed`; `test_bind_supervisor_still_commits` (existing behaviour); a removal probe for `check_bind_owner`.
- [ ] **Step 2:** `pytest tests/agent_teams/test_supervisor_ownership.py -v` — FAIL.
- [ ] **Step 3:** Extract `apply_binding`; add the check.
- [ ] **Step 4:** Same, plus `pytest tests/agent_teams/test_agent_team_supervisor.py tests/users -q` — PASS.
- [ ] **Step 5:** Commit `feat(supervisor): bind only an actor its team's Director owns`.

### Task 3: Assigning owners, and the upgrade

**Files:**
- Modify: `backend/app/api/v1/external_agent_mail.py` — `PUT /actors/{actor_id}/owner` (body `{"user_id": int}`); `GET /actors/unowned-supervisors`
- Modify: `route_authority.py` — `("PUT", "/external/agent-mail/actors/{actor_id}/owner"): Authority("admin", reason="Assign a Supervisor actor to a user.")`; `read_authority.py` — the GET in the admin list
- Modify: `backend/app/services/supervisor_ownership.py`; `backend/app/database.py` (data migration `v46_supervisor_owner_assignment` in `deck_compat_migrations`)
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`, `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- `async def assign_owner(db, actor_id: int, user_id: int) -> None` — refuses `actor_owned_by_other_user` (409), `actor_bound_to_other_users_team` (409: bound to a team the user does not direct), `browser_actor_not_assignable` (409: `browser_user_id` set).
- `async def assign_owners_on_upgrade(conn) -> dict[str, int]` (`{"assigned", "left_unowned"}`), run once:
  1. Exactly one non-removed user → every non-browser actor that is or was bound as a Supervisor becomes that user's.
  2. Otherwise an actor bound only to teams whose Director sets are all exactly `{u}` becomes `u`'s.
  3. Every other actor stays unowned (it keeps working for Mail, without a grant). Nothing defaults to the first admin.

- [ ] **Step 1:** Failing tests: `test_upgrade_single_user_assigns_all`, `test_upgrade_assigns_when_single_director_everywhere`, `test_upgrade_leaves_ambiguous_unowned`, `test_upgrade_ignores_browser_actors`, `test_upgrade_runs_once`, `test_unowned_supervisor_still_sends_mail`, `test_put_owner_admin_only`, the three `assign_owner` refusals.
- [ ] **Step 2–4:** Run (FAIL), implement, run with `tests/users/test_route_authority_table.py tests/users/test_read_authority.py` (PASS).
- [ ] **Step 5:** Commit `feat(supervisor): assign Supervisor owners only where unambiguous`.

### Task 4: Losing the Director role unbinds that team

**Files:**
- Modify: `backend/app/services/team_directors_service.py:265` (`remove_user`), `:334` (`remove_director`)
- Modify: `backend/app/services/supervisor_ownership.py`
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`

**Interfaces:**
- `async def unbind_teams_no_longer_directed(db, user_id: int, *, reason: Literal["director_removed", "user_removed"], recording_actor: dict) -> list[int]` — for each preset bound to an actor owned by `user_id` where `user_id` is no longer a Director, `apply_binding(db, preset_id, actor_id=None, grace_seconds=None, set_grace=False, recording_actor=…)`. `remove_director` and `remove_user` call it before their single commit.

- [ ] **Step 1:** Failing tests: `test_remove_director_unbinds_only_that_team` (bound to T1 and T2; removed from T1 → T1 unbound, T2 bound; audit reason `director_removed`); `test_remove_user_unbinds_everywhere`; `test_last_director_refusal_unbinds_nothing`; `test_remove_user_failure_on_second_team_rolls_back_all` (inject a failure; user not removed, both teams bound); a removal probe.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a team leaves its Supervisor when the owner stops directing it`.

---

<a id="s1b"></a>
## S1b: Revocation and the connection registry

### Task 1: Tickets carry their principal

**Files:**
- Modify: `backend/app/services/bridge_terminal_tokens.py`
- Modify: `backend/app/services/agent_bridge/terminal_access.py:96-109` (`authorize_terminal_ticket`)
- Modify: `backend/app/api/v1/agent_bridge/router.py:323` and `backend/app/api/v1/cc_bridge/router.py:59` (token routes)
- Create: `backend/tests/agent_bridge/__init__.py`, `conftest.py` (the `db` fixture as in `tests/agent_teams/conftest.py:16`)
- Test: `backend/tests/agent_bridge/test_ticket_principal.py`

**Interfaces:**
- `@dataclass(frozen=True) class TicketPrincipal: user_id: int; session_id: int | None; role: Literal["admin", "member"]; emergency_key: bool` — returned by `authorize_terminal_ticket` for **every** allowed caller (today it returns `None` for admins and the emergency key). The emergency key resolves to the bootstrap user with `session_id=None`.
- `TerminalGrant` gains `principal: TicketPrincipal` (keep `member_user_id` for compatibility). `TerminalTokenStore.issue(target, purpose, *, principal: TicketPrincipal)`; `revoke_where(predicate: Callable[[TerminalGrant], bool]) -> int`.

- [ ] **Step 1–4:** Tests that admin, member and emergency-key tickets record the right principal, and that `revoke_where` removes matching unused tickets; run, implement, run.
- [ ] **Step 5:** Commit `feat(bridge): terminal tickets record who asked for them`.

### Task 2: The registry and the revocation service

**Files:**
- Create: `backend/app/services/access_revocation.py`
- Modify: `backend/app/services/cc_bridge/pty_relay.py` (`PtyRelay` registers and unregisters itself) and both terminal WebSocket routes (pass the consumed ticket's principal and pane identity)
- Test: `backend/tests/agent_bridge/test_access_revocation.py`

**Interfaces:**
- `@dataclass(frozen=True) class ConnectionKey: connection_id: str; principal: TicketPrincipal; target: str; pane_id: str | None; pane_pid: int | None; pane_proc_start: str | None; interactive: bool`
- `def register(key: ConnectionKey, close: Callable[[str], Awaitable[None]]) -> None`; `def unregister(connection_id: str) -> None`.
- `@dataclass(frozen=True) class RevocationEvent: kind: Literal["director_removed", "user_removed", "session_revoked", "user_sessions_revoked", "admin_demoted", "supervisor_rebound", "actor_credential_changed", "supervisor_stopped"]; user_id: int | None = None; session_id: int | None = None; preset_id: int | None = None; actor_id: int | None = None; binding_key: str | None = None`
- `def queue(db: AsyncSession, event: RevocationEvent) -> None` — appends to `db.info["revocations"]`; on the first call per session registers SQLAlchemy `after_commit` and `after_rollback` listeners on `db.sync_session`. `after_commit` schedules `asyncio.get_running_loop().create_task(apply(e))` for each event and clears the list; `after_rollback` clears it.
- `async def apply(event: RevocationEvent) -> int` — closes matching connections (close reason = the event kind), cancels matching unused tickets with `revoke_where`, then runs registered handlers; returns the number of connections closed.
- `def add_handler(handler: Callable[[RevocationEvent], Awaitable[None]]) -> None` — later items add Supervisor rules (S4, S5).
- `async def drain() -> None` — test helper that awaits scheduled `apply` tasks.
- Matching (today's terminals; S5 extends it for Supervisor panes):
  - `session_revoked`: `principal.session_id == event.session_id`;
  - `user_removed`, `user_sessions_revoked`: `principal.user_id == event.user_id`;
  - `director_removed`: that user, on panes bound to a slot of `event.preset_id` (`terminal_access._bound_slots(pane_pid, pane_proc_start)`);
  - `admin_demoted`: that user, on panes where `_directs_bound_pane` is now false; also every **interactive** connection of that user where the user may still watch but no longer type (interactive tickets are admin-only today).
  - the Supervisor kinds: handlers only.

- [ ] **Step 1:** Failing tests: `test_rolled_back_event_closes_nothing`; `test_session_revoked_closes_only_that_session`; `test_director_removed_closes_member_terminal_on_that_team_only`; `test_demotion_closes_interactive_keeps_allowed_watch`; `test_unused_tickets_cancelled`; `test_handlers_run_after_commit`; `test_relay_unregisters_on_close`; `test_controller_service_is_single_process` (the product service file's `ExecStart` has no `--workers`).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(security): a registry of live terminal connections and a revocation service`.

### Task 3: Raise events where authority ends; re-check tickets at use

**Files:**
- Modify: `team_directors_service.py` — `remove_director` (`director_removed`), `remove_user` (`user_removed`), `update_user` admin→member (`admin_demoted`), `unclaim_bootstrap` (`user_sessions_revoked`)
- Modify: `app/services/user_sessions.py:120, 129` — `revoke_user_sessions`, `revoke_session`
- Modify: `agent_team_supervisor_service.apply_binding` — actor changed → `supervisor_rebound` (`preset_id`, old `actor_id`)
- Modify: `app/services/external_agent_mail_service.py:235` (`change_actor_credential`) — `revoke`, `rotate` → `actor_credential_changed`
- Modify: ticket consumption — `TerminalTokenStore.consume_grant`, the attachment path (`agent_bridge/router.py:360-369`), both WebSockets (`agent_bridge/router.py:384-401`, `cc_bridge/router.py:118-135`): before use, re-check that the ticket's session is still valid (by session id, not expired, revoked or idle), the user's current role, and for members `_directs_bound_pane`
- Test: `backend/tests/users/test_revocation_triggers.py`

- [ ] **Step 1:** Failing tests, each with a live registered fake connection, asserting it is closed after `drain()`: `test_sign_out_closes_live_terminal` (through `POST /auth/sign-out`), `test_session_delete_closes`, `test_remove_director_closes`, `test_remove_user_closes`, `test_demotion_closes_interactive`, `test_rebind_raises_event`, `test_actor_revoke_and_rotate_raise_event`, `test_last_director_refusal_raises_nothing`; ticket re-checks: `test_unused_ticket_refused_after_sign_out`, `..._after_demotion`, `..._after_director_removed`, `test_attachment_ticket_rechecked_on_use`. One removal probe per trigger (parametrized).
- [ ] **Step 2–4:** Run, implement (each site calls `access_revocation.queue(db, …)` before its commit), run with `tests/users tests/agent_bridge tests/agent_mail -q`.
- [ ] **Step 5:** Commit `feat(security): every loss of authority closes live access`.

### Task 4: Expiry and idle

**Files:**
- Modify: `access_revocation.py` — on `register`, a connection with a session schedules its own close at the session's `expires_at` (`loop.call_at`); `async def sweep(db, now: datetime) -> int` closes connections whose session is revoked or idle beyond `user_session_idle_minutes` / `mobile_session_idle_minutes` (`user_sessions.py:96-98`), calling `apply` directly
- Modify: `backend/app/main.py` lifespan — the sweep every 30 s (skipped on the test instance as the other loops are)
- Test: `backend/tests/users/test_revocation_triggers.py`

- [ ] **Step 1–4:** Tests: `test_connection_closes_at_session_expiry` (fake clock), `test_sweep_closes_idle_session_connection`, `test_sweep_leaves_valid_sessions`; run, implement, run.
- [ ] **Step 5:** Commit `feat(security): close connections when their session expires or idles out`.
