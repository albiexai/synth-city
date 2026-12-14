# S2: The effective Supervisor and the factory Supervisor — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S2a and S2b are two factory items and two PRs.

**Goal:** One rule decides which Supervisor serves a team — its own, else the factory Supervisor if the factory Supervisor's admin directs the team, else none — and every place that reads a team's Supervisor uses it.

**Architecture:** A one-row `factory_supervisor_binding` table holds the factory Supervisor (an actor owned by the admin who binds it). `app/services/effective_supervisor.py` answers "who serves team T" and "which teams does actor A serve". S2a adds the binding, its routes and the rule, and moves every **authority** site to it. S2b moves every **notice-routing and display** site.

**Tech Stack:** FastAPI, async SQLAlchemy, pytest.

**Spec:** design §The factory Supervisor, decision 11, §Revocation (admin demoted), and the authority matrix.

## Global Constraints

- See the campaign plan.
- A team with its own Supervisor behaves exactly as today in every site. Only teams with no Supervisor change, and only when a factory Supervisor is bound and its admin directs them.
- The factory Supervisor never covers a team its admin does not direct (decision 11). Admins gain no authority.
- Mail sends by the factory Supervisor are scoped by `lock_actor_send_scope` to the teams it serves.

## Review Focus

1. A team that gains its own Supervisor while the factory Supervisor has an open thread with it: new notices go to the team's Supervisor; the old thread stays readable by the factory Supervisor only while it still serves the team (it no longer does). (S2a Task 3.)
2. The factory Supervisor's admin is removed as a Director of a covered team: the team falls back to none, at once. (S2a Task 2.)
3. The factory Supervisor's admin is demoted to member: the binding is cleared and audited. (S2a Task 2.)
4. Activity input-wait routing races a rebind (the existing `same_route` compare-and-set on `supervisor_actor_id`): the compare-and-set must compare the effective actor, not the column. (S2b Task 1.)
5. Sign-in off (single-user factory) with no factory Supervisor bound: every site behaves as today. (Both.)

## Revision 2026-12-14 (after an independent review). This section wins over the task text below.

- **S2a Task 1:** `effective_supervisor` returns `source="factory"` only if the factory actor's owner is not removed, **has `role == "admin"`**, and directs the team; it does not rely on the demotion handler.
- **S2a Task 2:** `bind_factory_supervisor` sets `was_bound_as_supervisor=True` on the actor (otherwise, with sign-in off, a never-bound actor keeps legacy unscoped sends, `agent_mail_service.py:1665-1667`).
- **S2a Task 3** also covers `agent_mail_service.py:1098-1109` (the Supervisor address given to members) and the whole of `send_supervisor_message` and its classifiers (`agent_team_supervisor_service.py:278-443`).
- **S2b1** = S2b Task 1 for `github_verification_service`, `agent_activity_service`, `opencode_input_wait`, `operations_health_service`, `github_dispatch_service` (incl. `:1853`), `provider_refusal_notice_service`. **S2b2** = S2b Task 1 for `github_watcher_service`, `campaign_ask_service`, `campaign_pace_service`, `wake_followup_service`, `github_effort_limit_service`, `github_leader_recovery_service:274,297`, plus S2b Task 2. S2b2's summary test extends `tests/agent_teams/test_agent_team_summary.py`; its installation test is a new `tests/installation/test_scope_supervisor_check.py`.
- **Inventory test (S2a):** `tests/agent_teams/test_supervisor_reader_inventory.py` greps `backend/app` for `supervisor_actor_id` and fails on any file:function not in a classified list (`AUTHORITY`, `NOTICE`, `DISPLAY`, `STORAGE`, `RUNNER`). `supervisor_runner/store.py:43-48` is classified `RUNNER` (left as is: no launch routes are registered). S2b1/S2b2 move entries from a `PENDING` list as they land; the release gate requires `PENDING` empty.

## Revision 2 — 2026-12-14 (second review). Wins over revision 1 and the task text.

- **Splits:** S2a1 = S2a Tasks 1–2 plus the inventory test; S2a2 = S2a Task 3 plus the items below.
- **Served ∩ directed:** add `async def teams_acting(db, actor_id) -> set[int] | None` = `teams_served(actor) ∩ {teams the actor's owner directs}` for owned actors, `None` (legacy behaviour) for unowned actors. `lock_actor_send_scope`, `_scope_shim_read`, `list_team` and every S2a2 site use `teams_acting`, not `teams_served` (the emergency key can bind an owned actor to a team its owner does not direct).
- **Historical access (S2a2):** external thread reads, request status and wait, acknowledgements (`external_agent_mail_service.py:468-480`) and campaign submissions (`campaign_pace_service.py:235-244`, and the campaign-summary route) re-check that the thread's or request's team is in `teams_acting(actor)` now; authorship alone is not enough. Add these files to the inventory test as `AUTHORITY` even though they do not read `supervisor_actor_id`.
- **Status and promises (S2a2):** `observe_supervisor` and the check-in compare-and-set (`agent_team_supervisor_service.py:51-55, 98-106, 145, 236-244`) include the factory binding's `binding_version` when the team's effective Supervisor is the factory one; a factory rebind or a directorship change invalidates the inherited check-in promise (status becomes `absent`).
- **Uncovered escalations (S2b1):** where a notice site returns silently with no Supervisor (`github_verification_service.py:4335-4337` and the others in the inventory), it records an operations finding instead when there is no effective Supervisor.

---

## S2a: The rule, the factory binding, and authority sites

### Task 1: The rule

**Files:**
- Create: `backend/app/services/effective_supervisor.py`
- Create: `backend/app/models/database.py` addition `FactorySupervisorBinding` (table `factory_supervisor_binding`: `id` Integer PK with `CheckConstraint("id = 1")`, `actor_id` FK `mail_external_actors.id` `ON DELETE SET NULL`, `binding_version` Integer default 0, `bound_at`, `bound_by_user_id` FK `factory_users.id`)
- Test: `backend/tests/agent_teams/test_effective_supervisor.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class EffectiveSupervisor: actor_id: int; source: Literal["team", "factory"]`
  - `async def effective_supervisor(db: AsyncSession, preset_id: int, *, for_update: bool = False) -> EffectiveSupervisor | None` — the team's `supervisor_actor_id` if set (`source="team"`); else the factory binding's actor if bound and its owner (`MailExternalActor.owner_user_id`) has a `TeamDirector` row on the preset and is not removed (`source="factory"`); else `None`. `for_update` locks the preset row and the binding row.
  - `async def teams_served(db: AsyncSession, actor_id: int) -> set[int]` — presets bound to the actor, plus, if the actor is the factory Supervisor, presets with no Supervisor that its owner directs.
  - `async def factory_supervisor_actor_id(db: AsyncSession) -> int | None`.

- [ ] **Step 1: Failing tests:** `test_team_supervisor_wins`; `test_factory_fallback_when_admin_directs`; `test_no_fallback_when_admin_does_not_direct`; `test_no_fallback_when_owner_removed`; `test_teams_served_union`; `test_none_without_any_binding`.
- [ ] **Step 2–4:** Run `pytest tests/agent_teams/test_effective_supervisor.py -v`, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): one rule for a team's effective Supervisor`.

### Task 2: The factory binding routes and their revocation

**Files:**
- Create: `backend/app/api/v1/factory_supervisor.py` — `GET /factory/supervisor`, `PUT /factory/supervisor`; mount in `app/api/v1/router.py` with `ROUTE_GUARD`
- Modify: `route_authority.py` — `("PUT", "/factory/supervisor"): Authority("admin", reason="Bind the factory Supervisor, the admin's own delegate.")`; `read_authority.py` — the GET in the admin list
- Modify: `backend/app/services/effective_supervisor.py` — `async def bind_factory_supervisor(db, *, actor_id: int | None, expected_binding_version: int, principal: Principal) -> dict` and a revocation handler registered with `access_revocation.add_handler`
- Test: `backend/tests/agent_teams/test_factory_supervisor_binding.py`

Rules:
- The actor must be owned by the acting admin (`factory_supervisor_not_owned`, 403); the emergency key may bind an actor owned by any admin. Browser actors are refused (`browser_actor_not_assignable`, 409).
- Compare-and-set on `binding_version` (`factory_supervisor_binding_changed`, 409).
- Audit `source="factory_supervisor.registration"`, reasons `factory_supervisor_registered` / `_removed`.
- Revocation: on `user_removed` or `admin_demoted` for the owner, the binding is cleared (reason `owner_lost_admin`). `director_removed` needs no handler: the rule re-reads `TeamDirector`.

- [ ] **Step 1: Failing tests:** `test_admin_binds_own_actor`; `test_member_refused` (`admin_required`); `test_admin_refused_other_admins_actor`; `test_cas_conflict`; `test_demotion_clears_binding`; `test_removal_clears_binding`; removal probes for the owner check and the demotion handler.
- [ ] **Step 2–4:** Run, implement, run (with the authority invariants).
- [ ] **Step 5:** Commit `feat(supervisor): the factory Supervisor binding`.

### Task 3: Authority sites use the rule

Each of these reads `AgentTeamPreset.supervisor_actor_id` to decide **who may act**; each moves to `effective_supervisor` / `teams_served`.

**Files (modify):**
- `backend/app/api/v1/read_authority.py:321` — `_scope_shim_read` allowed teams = `teams_served(actor)`
- `backend/app/services/agent_mail_service.py:1646-1662` — `lock_actor_send_scope`: `bound_teams` = `teams_served(actor_id)` (locked)
- `backend/app/services/agent_mail_service.py:1129` — `list_team(external_actor_id=…)` limited to `teams_served`
- `backend/app/services/agent_mail_service.py:1857, 2153` — reply resolution and `blocking_unread_authority` compare with the effective actor
- `backend/app/services/agent_team_supervisor_service.py:229-233` (check-in), `:294` (member → Supervisor message), `:459` (`require_supervisor_thread`), `:467` (`supervisor_inbox`)
- `backend/app/services/github_issue_difficulty_service.py:75`
- `backend/app/services/github_leader_recovery_service.py:115, 147-151` (`need_supervisor`)
- Test: `backend/tests/agent_teams/test_effective_supervisor_authority.py`

- [ ] **Step 1: Failing tests,** each on a team with no Supervisor whose Director is the factory Supervisor's admin, and the mirror case where the admin does not direct it: `test_factory_supervisor_shim_reads`, `test_factory_supervisor_mail_send_scope`, `test_factory_supervisor_list_team`, `test_factory_supervisor_checkin`, `test_member_message_reaches_factory_supervisor`, `test_factory_supervisor_inbox_and_thread`, `test_factory_supervisor_issue_difficulty`, `test_factory_supervisor_leader_recovery`; plus `test_team_supervisor_unchanged_everywhere` (parametrized over the same sites with a team-bound Supervisor, asserting today's results).
- [ ] **Step 2–4:** Run, implement site by site, run `pytest tests/agent_teams tests/agent_mail -q`.
- [ ] **Step 5:** Commit `feat(supervisor): authority follows the effective Supervisor`.

---

## S2b: Notice routing and display

### Task 1: Notice routing

**Files (modify):** `github_verification_service.py:4336-4358`; `agent_activity_service.py:922-984` (the `same_route` compare-and-set compares the effective actor id read under `for_update=True`); `opencode_input_wait.py:80-141` (`_route`); `operations_health_service.py:179-194`; `github_watcher_service.py:434-439`; `campaign_ask_service.py:98,176,296,329`; `campaign_pace_service.py:67-114`; `wake_followup_service.py:248-257`; `github_effort_limit_service.py:606-622`; `github_dispatch_service.py:1653, 4366, 4468-4477`; `provider_refusal_notice_service.py:74`; `github_leader_recovery_service.py:274, 297`.
**Test:** `backend/tests/agent_teams/test_effective_supervisor_notices.py`

- [ ] **Step 1: Failing tests** (parametrized over the sites, one fixture per site that triggers its notice): on an unbound team directed by the factory Supervisor's admin, the notice's recipient is the factory Supervisor; on an unbound team not directed by it, today's fallback (Leader or operations finding); on a bound team, unchanged. Plus `test_activity_route_cas_uses_effective_actor` (rebind between read and write → no notice to the old actor).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): notices go to the effective Supervisor`.

### Task 2: Display and installation check

**Files (modify):** `agent_team_summary_service.py:226-231, 705` — add `supervisor_source: Literal["team","factory"] | None` to the summary schema (`app/models/schemas.py`) and the frontend type; `installation/checks/scopes.py:88` — warn only when autonomy is on and there is no effective Supervisor; frontend team summary shows "Factory Supervisor" when `supervisor_source == "factory"`.
**Test:** `backend/tests/agent_teams/test_team_summary.py` (extend), `backend/tests/installation/test_scope_checks.py` (extend), a Vitest for the label.

- [ ] **Step 1–4:** Tests (summary source for each case; installation check silent with a factory fallback), run, implement, run (`cd frontend && npm test -- --run`).
- [ ] **Step 5:** Commit `feat(supervisor): show which Supervisor serves a team`.
