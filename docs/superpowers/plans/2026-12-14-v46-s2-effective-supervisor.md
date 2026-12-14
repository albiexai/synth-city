# S2: The effective Supervisor and the factory Supervisor — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S2a1, S2a2, S2b1 and S2b2 are four factory items and four PRs.

**Goal:** One rule decides which Supervisor serves a team — its own, else the factory Supervisor if that Supervisor's admin directs the team, else none — and every place that reads a team's Supervisor uses it. An owned actor acts only on teams it serves **and** its owner directs.

**Architecture:** A one-row `factory_supervisor_binding` table holds the factory Supervisor, an actor owned by the admin who binds it. `app/services/effective_supervisor.py` answers "who serves team T" and "on which teams may actor A act". S2a1 adds the binding, the rule and an inventory test of every reader; S2a2 moves the authority sites; S2b1 and S2b2 move notice routing and display.

**Tech Stack:** FastAPI, async SQLAlchemy, pytest.

**Spec:** design §The factory Supervisor, decision 11, §Revocation (admin demoted), the authority matrix.

## Global Constraints

- See the campaign plan.
- A team with its own Supervisor behaves exactly as today at every site. Only teams with no Supervisor change, and only when a factory Supervisor is bound and its admin directs them.
- Unowned actors (legacy, and those left unowned by the S1a upgrade) keep today's Mail behaviour.

## Review Focus

1. The factory Supervisor's admin stops directing a covered team: the team has no effective Supervisor at once. (S2a1 Task 1.)
2. The factory Supervisor's admin is demoted or removed: the binding is cleared and audited. (S2a1 Task 2.)
3. An owned actor bound by the emergency key to a team its owner does not direct: it cannot send, read threads or act there. (S2a2 Task 1.)
4. Activity input-wait routing races a rebind: the compare-and-set compares the effective actor. (S2b1 Task 1.)
5. Sign-in off, no factory Supervisor: every site behaves as today. (All.)

---

## S2a1: The rule, the factory binding, the inventory

### Task 1: The rule

**Files:**
- Modify: `backend/app/models/database.py` — `FactorySupervisorBinding` (table `factory_supervisor_binding`: `id` Integer PK with `CheckConstraint("id = 1")`; `actor_id` FK `mail_external_actors.id` `ON DELETE SET NULL`; `binding_version` Integer default 0; `bound_at`; `bound_by_user_id` FK `factory_users.id`)
- Create: `backend/app/services/effective_supervisor.py`
- Test: `backend/tests/agent_teams/test_effective_supervisor.py`

**Interfaces:**
- `@dataclass(frozen=True) class EffectiveSupervisor: actor_id: int; source: Literal["team", "factory"]; factory_binding_version: int | None`
- `async def effective_supervisor(db, preset_id: int, *, for_update: bool = False) -> EffectiveSupervisor | None` — the team's `supervisor_actor_id` (`source="team"`); else the factory actor if bound and its owner is not removed, has `role == "admin"`, and has a `TeamDirector` row on the preset (`source="factory"`); else `None`. `for_update` locks the preset and binding rows.
- `async def teams_served(db, actor_id: int) -> set[int]` — presets bound to the actor, plus, for the factory actor, the presets for which it is the effective Supervisor.
- `async def teams_acting(db, actor_id: int) -> set[int] | None` — for an owned actor, `teams_served` ∩ teams its owner directs; `None` (legacy behaviour) for an unowned actor.
- `async def factory_supervisor_actor_id(db) -> int | None`.

- [ ] **Step 1:** Failing tests: `test_team_supervisor_wins`, `test_factory_fallback_when_admin_directs`, `test_no_fallback_when_admin_does_not_direct`, `test_no_fallback_when_owner_removed_or_member`, `test_teams_served_union`, `test_teams_acting_excludes_undirected_binding`, `test_teams_acting_none_for_unowned`.
- [ ] **Step 2–4:** `pytest tests/agent_teams/test_effective_supervisor.py -v` FAIL, implement, PASS.
- [ ] **Step 5:** Commit `feat(supervisor): one rule for a team's effective Supervisor`.

### Task 2: The factory binding routes

**Files:**
- Create: `backend/app/api/v1/factory_supervisor.py` — `GET /factory/supervisor`, `PUT /factory/supervisor` (body `{"actor_id": int | null, "expected_binding_version": int}`); mount with `ROUTE_GUARD`
- Modify: `route_authority.py` — `("PUT", "/factory/supervisor"): Authority("admin", reason="Bind the factory Supervisor, the admin's own delegate.")`; `read_authority.py` — the GET in the admin list
- Modify: `effective_supervisor.py` — `async def bind_factory_supervisor(db, *, actor_id: int | None, expected_binding_version: int, principal: Principal) -> dict`, and a revocation handler
- Test: `backend/tests/agent_teams/test_factory_supervisor_binding.py`

Rules: the actor must be owned by the acting admin (`factory_supervisor_not_owned`, 403; the emergency key may bind an actor owned by any admin); browser actors refused (`browser_actor_not_assignable`, 409); compare-and-set on `binding_version` (`factory_supervisor_binding_changed`, 409); set `was_bound_as_supervisor=True` on the actor (otherwise a never-bound actor keeps legacy unscoped sends with sign-in off, `agent_mail_service.py:1665-1667`); audit `source="factory_supervisor.registration"`. A handler clears the binding on `user_removed` or `admin_demoted` for its owner (reason `owner_lost_admin`).

- [ ] **Step 1:** Failing tests: `test_admin_binds_own_actor`, `test_member_refused`, `test_admin_refused_other_admins_actor`, `test_cas_conflict`, `test_demotion_clears_binding`, `test_removal_clears_binding`; removal probes for the owner check and the handler.
- [ ] **Step 2–4:** Run, implement, run with the authority invariants.
- [ ] **Step 5:** Commit `feat(supervisor): the factory Supervisor binding`.

### Task 3: The reader inventory

**Files:**
- Create: `backend/tests/agent_teams/test_supervisor_reader_inventory.py`

The test greps `backend/app` for `supervisor_actor_id` and fails on any `file:function` not in one of: `AUTHORITY`, `NOTICE`, `DISPLAY`, `STORAGE` (models, migrations, audit field lists), `RUNNER` (`supervisor_runner/store.py`, left as is: no launch routes), `PENDING` (sites S2a2, S2b1 or S2b2 will move). It also lists the authority sites that do not read the column but must use `teams_acting` (S2a2 Task 1). The campaign's release gate requires `PENDING` to be empty.

- [ ] **Step 1–4:** Write the test with today's readers classified (it passes with everything not yet moved in `PENDING`); run.
- [ ] **Step 5:** Commit `test(supervisor): inventory every reader of a team's Supervisor`.

---

## S2a2: Authority sites

### Task 1: Who may act

Each site decides **who may act** for a team; each moves to `effective_supervisor` or `teams_acting`.

**Files (modify):**
- `backend/app/api/v1/read_authority.py:321` — `_scope_shim_read`: allowed teams = `teams_acting(actor)` (or today's set for unowned actors)
- `backend/app/services/agent_mail_service.py:1646-1669` (`lock_actor_send_scope`), `:1098-1109` (Supervisor address for members), `:1129` (`list_team`), `:1857` (reply resolution), `:2153` (`blocking_unread_authority`)
- `backend/app/services/agent_team_supervisor_service.py:51-55, 98-106, 145` (observation and check-in compare-and-set: include `factory_binding_version` when the effective source is the factory; a factory rebind or a directorship change resets the inherited status to `absent`), `:222-244` (check-in), `:278-443` (`send_supervisor_message` and its classifiers), `:454-467` (`require_supervisor_thread`, `supervisor_inbox`)
- `backend/app/services/github_issue_difficulty_service.py:75`
- `backend/app/services/github_leader_recovery_service.py:103-151` (`_authorize`, `need_supervisor`)
- Historical access, re-checked against `teams_acting` now (authorship alone is not enough): external thread reads, request status and wait, acknowledgements (`external_agent_mail_service.py:468-480`), campaign submissions (`campaign_pace_service.py:235-244` and the campaign-summary route)
- Inventory: move these from `PENDING` to `AUTHORITY`
- Test: `backend/tests/agent_teams/test_effective_supervisor_authority.py`

- [ ] **Step 1:** Failing tests, each on an unbound team directed by the factory Supervisor's admin and on its mirror (admin does not direct it): `test_factory_supervisor_shim_reads`, `..._mail_send_scope`, `..._list_team`, `..._checkin`, `test_member_message_reaches_factory_supervisor`, `..._inbox_and_thread`, `..._issue_difficulty`, `..._leader_recovery`; `test_owned_actor_refused_on_undirected_bound_team` (send, thread read, acknowledgement, campaign submission); `test_factory_rebind_resets_inherited_status`; `test_team_supervisor_unchanged_everywhere` (parametrized); `test_unowned_actor_unchanged`.
- [ ] **Step 2–4:** Run, implement site by site, `pytest tests/agent_teams tests/agent_mail -q`.
- [ ] **Step 5:** Commit `feat(supervisor): authority follows the effective Supervisor`.

---

## S2b1 and S2b2: Notice routing and display

### Task 1: Notice routing

Each site sends a notice to "the team's Supervisor". It now sends it to the effective Supervisor; where it returned silently with no Supervisor (for example `github_verification_service.py:4335-4337`), it records an operations finding instead.

- **S2b1 files:** `github_verification_service.py:4336-4358`; `agent_activity_service.py:922-984` (the `same_route` compare-and-set compares the effective actor read with `for_update=True`); `opencode_input_wait.py:80-141`; `operations_health_service.py:179-194`; `github_dispatch_service.py:1653, 1853, 4366, 4468-4477`; `provider_refusal_notice_service.py:74`.
- **S2b2 files:** `github_watcher_service.py:434-439`; `campaign_ask_service.py:98, 176, 296, 329`; `campaign_pace_service.py:67-114`; `wake_followup_service.py:248-257`; `github_effort_limit_service.py:606-622`; `github_leader_recovery_service.py:274, 297`.
- **Test:** `backend/tests/agent_teams/test_effective_supervisor_notices.py` (one file; each item adds its sites).

- [ ] **Step 1:** Failing tests, parametrized over the item's sites with one triggering fixture per site: unbound team directed by the factory Supervisor's admin → the factory Supervisor gets the notice; unbound and not directed → an operations finding (or today's Leader fallback where one exists); bound → unchanged. S2b1 adds `test_activity_route_cas_uses_effective_actor`.
- [ ] **Step 2–4:** Run, implement, run; move the sites in the inventory from `PENDING` to `NOTICE`.
- [ ] **Step 5:** Commit `feat(supervisor): notices go to the effective Supervisor`.

### Task 2 (S2b2): Display and the installation check

**Files:** `agent_team_summary_service.py:226-231, 705` — `supervisor_source: Literal["team", "factory"] | None` in the summary schema (`app/models/schemas.py`) and the frontend type; `installation/checks/scopes.py:88` — warn only when autonomy is on and there is no effective Supervisor; the frontend team summary shows "Factory Supervisor" for `source == "factory"`.
**Tests:** extend `backend/tests/agent_teams/test_agent_team_summary.py`; create `backend/tests/installation/test_scope_supervisor_check.py`; a Vitest for the label.

- [ ] **Step 1–4:** Tests, run, implement, run (`cd frontend && npm test -- --run`); move the sites to `DISPLAY`; `PENDING` is now empty.
- [ ] **Step 5:** Commit `feat(supervisor): show which Supervisor serves a team`.
