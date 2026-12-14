# S1: Supervisor ownership (S1a) and revocation (S1b) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S1a and S1b are two factory items and two PRs.

**Goal:** Every Supervisor actor belongs to a user; the bind route refuses an actor whose owner does not direct the team; and when a user's authority ends, their live terminal connections close and their unused tickets stop working.

**Architecture:** S1a adds `owner_user_id` to `mail_external_actors`, checks it when a binding changes, assigns owners on upgrade only where unambiguous, and unbinds a team when its Supervisor's owner stops directing it. S1b makes tickets and connections carry the user and session behind them, keeps an in-process registry of live connections, and after any change that may end authority, re-runs one "still allowed?" check over the affected connections. Tickets are re-checked when used.

**Tech Stack:** FastAPI, async SQLAlchemy, SQLite compat migrations, pytest.

**Spec:** `docs/superpowers/specs/2026-12-13-directors-and-their-supervisors-design.md` §A Supervisor belongs to a user, §Revocation is immediate, anti-goals.

## Global Constraints

- See the campaign plan.
- Unchanged: the `last_team_director` and `last_admin` refusals (`app/services/team_directors_service.py:287, 351`); the bind route's compare-and-set and audit rows (`app/services/agent_team_supervisor_service.py:163-212`); a factory with sign-in off.
- The emergency key may bind any actor, audited as today.
- Fixtures: `seed_user`, `seed_directed_team` (`tests/users/test_users_api.py:72-80`), `issue_session` (takes a session factory, `tests/users/test_user_sessions.py:67-72`), `read_client` (`tests/users/test_read_authority.py:220-224`); `supervisor_client`, `make_actor`, `make_team` (`tests/agent_teams/test_agent_team_supervisor.py`).
- Register the `removal_probe` marker in `backend/pyproject.toml`. A removal probe is a test marked `removal_probe` and `xfail(strict=True)` that disables one guard with `monkeypatch` and runs that guard's refusal assertion. One per guard.

## Review Focus

1. An actor bound to two teams whose owner loses one: only that team is unbound. (S1a Task 3.)
2. Upgrade with one actor bound to teams of two different Directors: it stays unowned and still works for Mail. (S1a Task 2.)
3. Sign-out on one device while the same user watches from another: only the signed-out session's connection closes. (S1b Task 2.)
4. A change that rolls back: nothing is closed. (S1b Task 1.)
5. A ticket issued before sign-out and used after it: refused. (S1b Task 2.)

---

<a id="s1a"></a>
## S1a: Supervisor ownership

### Task 1: `owner_user_id`, a non-committing binding step, and the owner check

**Files:**
- Modify: `backend/app/models/database.py:993-1013` (`MailExternalActor.owner_user_id`: FK `factory_users.id`, `ON DELETE SET NULL`, indexed); `backend/app/database.py` (compat loop ~985-991 and the PostgreSQL block ~1649-1708)
- Modify: `backend/app/services/agent_team_supervisor_service.py:129-212`
- Create: `backend/app/services/supervisor_ownership.py`
- Modify: `backend/app/api/v1/agent_teams.py:388` (`update_supervisor` passes the principal)
- Test: `backend/tests/agent_teams/test_supervisor_ownership.py`, extend `tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- `async def apply_binding(db, preset_id: int, *, actor_id: int | None, grace_seconds: int | None, set_grace: bool, recording_actor: dict | None, expected_binding_version: int | None = None, expected_team_context_key: str | None = None, now: datetime | None = None) -> dict` — today's `bind_supervisor` body (compare-and-set and audit rows) **without** commit, rollback or `observe_supervisor`; raises `ValueError("supervisor_binding_changed")` on a miss and writes nothing. `bind_supervisor` keeps its signature and becomes `apply_binding` + commit + `observe_supervisor` (which commits, `:148`), as today. Internal callers (S1a Task 3, the S2a sync, S4a launch) re-read the preset with `populate_existing` and retry up to three times on a miss, because `_current_binding` (`:98-104`) includes `supervisor_checked_at` and a concurrent check-in changes it; after three misses they raise 409 `supervisor_binding_changed` and the whole transaction rolls back.
- `class SupervisorOwnershipError(ValueError)` with `code`, `status`.
- `async def check_bind_owner(db, actor_id: int, preset_id: int, principal: Principal) -> None` — 403 `supervisor_owner_not_team_director` if the owner does not direct the preset; 403 `supervisor_actor_unowned` if unowned and sign-in is on; no-op for the emergency key and with sign-in off. The route calls it only when the request **changes** the bound actor to a non-null actor.

- [ ] **Step 1:** Failing tests: the migration adds the column (`NULL` on old rows); `test_bind_refuses_actor_owned_by_non_director`; `test_bind_accepts_actor_owned_by_director`; `test_bind_refuses_unowned_actor_with_signin_on`; `test_emergency_key_binds_any_actor`; `test_signin_off_unchanged`; `test_grace_edit_on_legacy_binding_allowed`; a removal probe.
- [ ] **Step 2:** `cd backend && pytest tests/agent_teams/test_supervisor_ownership.py tests/test_sqlite_compat_migrations.py -v` — FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same, plus `pytest tests/agent_teams/test_agent_team_supervisor.py tests/users -q` — PASS.
- [ ] **Step 5:** Commit `feat(supervisor): actors have owners; bind only an actor the team's Director owns`.

### Task 2: Assigning owners, and the upgrade

**Files:**
- Modify: `backend/app/api/v1/external_agent_mail.py` — `PUT /actors/{actor_id}/owner` (body `{"user_id": int}`), `GET /actors/unowned-supervisors`; `route_authority.py` (`Authority("admin", reason="Assign a Supervisor actor to a user.")`); `read_authority.py` (the GET in the admin list)
- Modify: `supervisor_ownership.py`; `backend/app/database.py` (data migration `v46_supervisor_owner_assignment` in `deck_compat_migrations`)
- Test: `test_supervisor_ownership.py`, `tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- `async def assign_owner(db, actor_id: int, user_id: int) -> None` — 409 `actor_owned_by_other_user`, `actor_bound_to_other_users_team`, `browser_actor_not_assignable`.
- `async def assign_owners_on_upgrade(conn) -> dict[str, int]`, run once: (1) exactly one non-removed user → every non-browser actor that is or was bound as a Supervisor becomes that user's; (2) otherwise an actor bound only to teams whose Directors are all exactly `{u}` becomes `u`'s; (3) all others stay unowned (Mail still works). Nothing defaults to the first admin.

- [ ] **Step 1:** Failing tests: single user assigns all; single Director everywhere assigns; ambiguous stays unowned; browser actors ignored; runs once; unowned Supervisor still sends Mail; the PUT is admin-only; the three refusals.
- [ ] **Step 2–4:** Run (FAIL), implement, run with the authority invariants (PASS).
- [ ] **Step 5:** Commit `feat(supervisor): assign Supervisor owners only where unambiguous`.

### Task 3: Losing the Director role unbinds that team

**Files:** `team_directors_service.py:265` (`remove_user`), `:334` (`remove_director`); `supervisor_ownership.py`. **Test:** `test_supervisor_ownership.py`

- `async def unbind_teams_no_longer_directed(db, user_id: int, *, reason: Literal["director_removed", "user_removed"], recording_actor: dict) -> list[int]` — `apply_binding(..., actor_id=None)` for each preset bound to an actor the user owns where the user no longer directs it; called before the caller's single commit.

- [ ] **Step 1:** Failing tests: removed from T1 of T1+T2 → only T1 unbound, audit reason `director_removed`; user removal unbinds everywhere; the last-Director refusal unbinds nothing; an injected failure on the second team rolls everything back; a removal probe.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a team leaves its Supervisor when the owner stops directing it`.

---

<a id="s1b"></a>
## S1b: Revocation

### Task 1: Who is behind a ticket and a connection; the registry and the re-check

**Files:**
- Modify: `backend/app/services/bridge_terminal_tokens.py`; `backend/app/services/agent_bridge/terminal_access.py:96-135`; token routes (`agent_bridge/router.py:323`, `cc_bridge/router.py:59`); `cc_bridge/pty_relay.py` (`PtyRelay` registers and unregisters itself); both terminal WebSocket routes
- Create: `backend/app/services/access_revocation.py`; `backend/tests/agent_bridge/__init__.py` and `conftest.py` (the `db` fixture as in `tests/agent_teams/conftest.py:16`)
- Test: `backend/tests/agent_bridge/test_access_revocation.py`

**Interfaces:**
- `@dataclass(frozen=True) class TicketPrincipal: user_id: int; session_id: int | None; emergency_key: bool` — with sign-in on, `authorize_terminal_ticket` returns it for **every** allowed caller (today `None` for admins and the emergency key; the emergency key resolves to the bootstrap user, `session_id=None`). With sign-in off tickets carry no identity, as today (`agent_bridge/router.py:332-340`): `TerminalGrant.principal: TicketPrincipal | None`, and `None` skips `still_allowed`. `issue(target, purpose, *, principal)`.
- `async def still_allowed(db, principal: TicketPrincipal, *, target: str, pane_pid: int | None, pane_proc_start: str | None, interactive: bool) -> bool` — the issue-time authorization run again: the emergency key is always allowed; otherwise the session is valid (not revoked or expired; idle counts as valid while the connection itself carries traffic), the user is not removed, and either the user is an admin, or (`not interactive` and the user directs the pane's team via `_directs_bound_pane`). S5 extends it for Supervisor panes.
- `@dataclass(frozen=True) class LiveConnection: connection_id: str; principal: TicketPrincipal; target: str; pane_pid: int | None; pane_proc_start: str | None; interactive: bool; close: Callable[[str], Awaitable[None]]`
- `def register(conn: LiveConnection) -> None` — also schedules a close at the session's `expires_at` (`loop.call_at`), so expiry ends access at once as the design says; `def unregister(connection_id: str) -> None` cancels it. A connection's frames update the session's `last_used_at` at most once a minute, so a WebSocket-only watcher is not idle. Every close for ended authority (revocation, expiry, idle, the sweep) uses WebSocket close code **4401**, the code an expired ticket gets today (`agent_bridge/router.py:386`, `cc_bridge/router.py:120`). Clients already answer 4401 by asking for a new ticket once (`clients/mobile/lib/terminal_watch.dart:294`); that request is refused, so the user sees "Sign in needed" or "Not allowed", not a relay failure.
- `def recheck_after_commit(db: AsyncSession, *, user_id: int | None = None) -> None` — on commit, schedules `recheck(user_id)` as a task (an SQLAlchemy `after_commit` listener on `db.sync_session`, registered once per session; nothing on rollback). `user_id=None` means every connection.
- `async def recheck(user_id: int | None = None) -> int` — for each matching connection, `still_allowed` in a fresh session; closes those that fail (reason `access_ended`); returns the count.
- `async def drain() -> None` — test helper awaiting scheduled rechecks.

- [ ] **Step 1:** Failing tests: admin, member and emergency-key tickets record their principal; `test_rolled_back_change_closes_nothing`; `test_recheck_closes_only_failing_connections`; `test_member_watch_closes_when_director_removed`; `test_admin_interactive_closes_on_demotion_but_allowed_watch_stays`; `test_relay_unregisters_on_close`; `test_controller_service_is_single_process` (the product service file's `ExecStart` has no `--workers`).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(security): live terminal connections are re-checked when authority may have ended`.

### Task 2: Where authority ends; tickets checked at use; the sweep

**Files:**
- Modify (each calls `recheck_after_commit(db, user_id=…)` before its commit): `team_directors_service.py` (`remove_director`, `remove_user`, `update_user` on a role change, `unclaim_bootstrap`); `user_sessions.py:120, 129` (`revoke_user_sessions`, `revoke_session`); `agent_team_supervisor_service.apply_binding` when the actor changes (`user_id=None`); `external_agent_mail_service.py:235` (`change_actor_credential`, `user_id=None`)
- Modify ticket consumption — `TerminalTokenStore.consume_grant`, the attachment path (`agent_bridge/router.py:360-369`), both WebSockets (`agent_bridge/router.py:384-401`, `cc_bridge/router.py:118-135`): call `still_allowed` before use
- Modify `backend/app/main.py` lifespan: `recheck()` every 10 s (idle and team deletion; skipped on the test instance like the other loops)
- Test: `backend/tests/users/test_revocation_triggers.py`

- [ ] **Step 1:** Failing tests, each with a live registered fake connection, closed after `drain()`: sign-out (through `POST /auth/sign-out`), session delete, remove Director, remove user, demotion, rebind, actor revoke; the last-Director refusal closes nothing; a ticket used after sign-out, demotion or Director removal is refused; an attachment ticket is re-checked; a connection closes at its session's expiry; the sweep closes an idle session's connection but not one whose connection carries traffic; a sign-in-off ticket still works. Every authority-ended close uses code 4401 (`test_authority_close_uses_4401`). One removal probe on `recheck_after_commit` and one on the use-time check.
- [ ] **Step 2–4:** Run, implement, run `pytest tests/users tests/agent_bridge tests/agent_mail -q`.
- [ ] **Step 5:** Commit `feat(security): every loss of authority closes live access`.
