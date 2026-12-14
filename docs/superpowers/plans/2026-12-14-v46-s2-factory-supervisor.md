# S2: The factory Supervisor (S2a) and uncovered teams (S2b) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S2a and S2b are two factory items and two PRs.

**Goal:** A factory Supervisor, owned by an admin, covers every team that admin directs and that has no Supervisor of its own; an owned actor acts only on teams it is bound to **and** its owner directs; and a team with no Supervisor at all gets operations findings instead of silence.

**Architecture:** The factory Supervisor is stored once (a one-row binding) and **written as ordinary team bindings**, marked `source="factory"`, onto each uncovered team its admin directs. One idempotent `sync_factory_supervisor(db)` keeps those bindings right; it runs inside every transaction that can change the answer, and on the reconcile tick. Because the bindings are ordinary, the ~100 existing readers of `supervisor_actor_id` stay as they are. `teams_acting` closes the one gap bindings leave: an owned actor bound by the emergency key to a team its owner does not direct.

**Tech Stack:** FastAPI, async SQLAlchemy, pytest.

**Spec:** design §The factory Supervisor, decisions 11 and 14, §Revocation (admin demoted), the authority matrix.

## Global Constraints

- See the campaign plan.
- A team bound to its own Supervisor (`source="team"`) is never touched by the sync.
- Unowned actors (legacy, or left unowned by S1a's upgrade) keep today's Mail behaviour.

## Review Focus

1. The factory admin stops directing a covered team: the factory binding on that team is removed in the same transaction. (S2a Task 2.)
2. The factory admin is demoted or removed: every factory-source binding is removed in the same transaction. (S2a Task 2.)
3. A team gets its own Supervisor: the factory binding is replaced, not stacked. (S2a Task 2.)
4. An owned actor bound by the emergency key to a team its owner does not direct: refused for sends, thread reads, acknowledgements and campaign submissions there. (S2a Task 3.)
5. A team with no Supervisor: escalations become operations findings. (S2b Task 1.)

---

## S2a: The factory Supervisor

### Task 1: Storage and the binding route

**Files:**
- Modify: `backend/app/models/database.py` — `FactorySupervisorBinding` (table `factory_supervisor_binding`: `id` Integer PK, `CheckConstraint("id = 1")`; `actor_id` FK `mail_external_actors.id` `ON DELETE SET NULL`; `binding_version` Integer default 0; `bound_at`; `bound_by_user_id`); `AgentTeamPreset.supervisor_binding_source` (String, `team|factory`, nullable; existing bindings migrate as `team`); compat migrations
- Modify: `agent_team_supervisor_service.apply_binding` — a `source: Literal["team", "factory"] = "team"` parameter stored in `supervisor_binding_source`, and a `reason: str` recorded in its audit row
- Create: `backend/app/services/factory_supervisor.py`; `backend/app/api/v1/factory_supervisor.py` — `GET /factory/supervisor`, `PUT /factory/supervisor` (body `{"actor_id": int | null, "expected_binding_version": int}`), mounted with `ROUTE_GUARD`
- Modify: `route_authority.py` (`Authority("admin", reason="Bind the factory Supervisor, the admin's own delegate.")`), `read_authority.py` (the GET in the admin list)
- Test: `backend/tests/agent_teams/test_factory_supervisor.py`

**Interfaces:**
- `async def bind_factory_supervisor(db, *, actor_id: int | None, expected_binding_version: int, principal: Principal) -> dict` — the actor must be owned by the acting admin (403 `factory_supervisor_not_owned`; the emergency key may bind one owned by any admin); browser actors refused (409 `browser_actor_not_assignable`); compare-and-set (409 `factory_supervisor_binding_changed`); sets `was_bound_as_supervisor=True`; audit `factory_supervisor.registration`; then `sync_factory_supervisor(db)`; one commit.

- [ ] **Step 1:** Failing tests: admin binds own actor; member refused; another admin's actor refused; compare-and-set conflict; clearing removes the factory bindings.
- [ ] **Step 2–4:** Run, implement (with Task 2's sync), run with the authority invariants.
- [ ] **Step 5:** Commit `feat(supervisor): the factory Supervisor binding`.

### Task 2: The sync

**Files:** `factory_supervisor.py`; call sites below; the S4b reconcile tick (or, until S4b lands, a 60 s loop in `app/main.py` lifespan). **Test:** `test_factory_supervisor.py`

- `async def sync_factory_supervisor(db, *, recording_actor: dict) -> dict[str, int]` (no commit; callers pass their own actor, the reconcile tick passes `derive_actor(actor_kind="system", …)` so audit rows are never attributed to the shared operator credential; reason `factory_supervisor_sync`): with a factory actor whose owner is not removed and is an admin, the desired set is the presets the owner directs whose binding is empty or `source="factory"`. Bind the actor (`apply_binding(..., source="factory")`) where it is missing; unbind (`actor_id=None`) every `source="factory"` binding outside the set, or all of them when there is no valid factory actor. Never touches `source="team"` bindings. Reads presets with fresh column selects (`apply_binding` updates with `synchronize_session=False`, so loaded objects are stale). In `remove_director`/`remove_user` it runs after S1a's unbind.
- Called before the commit in: `bind_factory_supervisor`; `team_directors_service.add_director`, `remove_director`, `remove_user`, `update_user` (role change); the team bind route when it unbinds a team (`update_supervisor`), so the factory can cover it; team creation. A team bind (`source="team"`) replaces a factory binding.

- [ ] **Step 1:** Failing tests: covers each uncovered team the admin directs; skips teams with their own Supervisor; adding the admin as Director of a team covers it; removing them uncovers it; demotion and removal uncover all; unbinding a team's own Supervisor lets the factory cover it; a team bind replaces the factory binding; idempotent (a second run changes nothing); a removal probe on the role check.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): keep factory Supervisor bindings in sync`.

### Task 3: Owned actors act only where their owner directs

**Files:** `backend/app/services/factory_supervisor.py` (or `supervisor_ownership.py`) — `async def teams_acting(db, actor_id: int) -> set[int] | None`: for an owned actor, teams bound to it ∩ teams its owner directs; `None` (legacy) for unowned. Modify: `agent_mail_service.lock_actor_send_scope` (`:1646-1669`) and `list_team` (`:1129`); `read_authority._scope_shim_read` (`:321`); external thread reads, request status and wait, acknowledgements (`external_agent_mail_service.py:468-480`); campaign submissions (`campaign_pace_service.py:235-244` and the campaign-summary route); `github_issue_difficulty_service.py:75`; `github_leader_recovery_service._authorize` (`:103-151`); `agent_team_supervisor_service.supervisor_checkin` (`:229-233`). **Test:** `backend/tests/agent_teams/test_teams_acting.py`

- [ ] **Step 1:** Failing tests: an owned actor bound (by the emergency key) to a team its owner does not direct is refused at each site; on a directed team it works; an unowned actor is unchanged; a removal probe on `teams_acting`.
- [ ] **Step 2–4:** Run, implement, run `pytest tests/agent_teams tests/agent_mail -q`.
- [ ] **Step 5:** Commit `feat(supervisor): an owned Supervisor acts only on teams its owner directs`.

---

## S2b: Uncovered teams and display

### Task 1: Findings instead of silence

**Files:** the notice sites that return silently when a team has no Supervisor — `github_verification_service.py:4335-4358`, `operations_health_service.py:179-194`, `github_watcher_service.py:434-439`, `campaign_ask_service.py`, `campaign_pace_service.py:67-114`, `wake_followup_service.py:248-257`, `github_effort_limit_service.py:606-622`, `github_dispatch_service.py:4366, 4468-4477`, `provider_refusal_notice_service.py:74`, `github_leader_recovery_service.py:274, 297`. Sites that already fall back to the Leader (`agent_activity_service.py:922-984`, `opencode_input_wait.py:80-141`) are unchanged. **Test:** `backend/tests/agent_teams/test_uncovered_team_findings.py`

- [ ] **Step 1:** Failing test, parametrized over the sites with one triggering fixture each: no Supervisor → one operations finding naming the team and the notice kind; bound → unchanged.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a team with no Supervisor gets findings, not silence`.

### Task 2: Display and the installation check

**Files:** `agent_team_summary_service.py:226-231, 705` and the summary schema — `supervisor_source`; the frontend team summary shows "Factory Supervisor" for `factory`; `installation/checks/scopes.py:88` unchanged (factory bindings are bindings). **Tests:** extend `tests/agent_teams/test_agent_team_summary.py`; a Vitest for the label.

- [ ] **Step 1–4:** Tests, run, implement, run (`cd frontend && npm test -- --run`).
- [ ] **Step 5:** Commit `feat(supervisor): show which Supervisor serves a team`.
