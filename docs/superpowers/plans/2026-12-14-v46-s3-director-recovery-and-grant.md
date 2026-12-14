# S3: Directors' recovery authority (S3a), the recovery merge (S3b), the Supervisor grant (S3c1, S3c2, S3d) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S3a, S3b, S3c1, S3c2 and S3d are five factory items and five PRs.

**Goal:** Directors can recover their own teams (end-stopped, recovery merge, read their Supervisor's status); a managed Supervisor holds a short-lived grant that lets it do exactly those things and its Mail duties, on teams it serves and its owner directs, never more than its owner.

**Architecture:** S3a changes route and read authority. S3b adds a recovery merge that shares accepted delivery's flow through an explicit policy, drops exactly two checks, re-checks the caller at the final lock, and verifies the merge commit afterwards. S3c1 adds grants and **one grant gate**, an app-level dependency that is the only place a grant is accepted; it ships with empty allowlists (deny everything). S3c2 fills the write and Mail allowlists; S3d fills the read allowlist and adds two read projections.

**Tech Stack:** FastAPI, async SQLAlchemy, GitHub REST through `app/services/github_client.py`, pytest.

**Spec:** design §What a Supervisor may do, §The recovery merge and accepted delivery, §Authority matrix, decisions 8, 11, 12.

## Global Constraints

- See the campaign plan.
- The admin factory-maintenance routes stay: `merge-accepted-delivery` unchanged; the preset `end-stopped` route stays open to admins without directorship.
- Admins are not Directors (`_is_team_director`, `api/v1/deps.py:328-335`): every new or changed team action needs a `TeamDirector` row unless its entry sets `allow_admin_without_directorship=True`; only end-stopped does, and grants never use that override.
- Grant token: `secrets.token_urlsafe(32)`, stored as sha256 only, lifetime **15 minutes**, sent only in the header `X-Synth-City-Supervisor-Grant`. Never in a query string, log, audit row or Mail. Grants are refused when sign-in is not configured (409 `supervisor_grant_signin_required`).
- `teams_acting(actor_id)` is S2a1's served ∩ directed set.

## Review Focus

1. A grant call to a team whose Director the owner just stopped being: refused. (S3c2 Task 1.)
2. An admin's Supervisor calling an admin-only factory route: refused `supervisor_grant_route_not_allowed`. (S3c2 Task 1.)
3. A recovery merge where both sides changed a path: merged, recorded `unverified_both_sides`, finding raised; never "verified". (S3b Task 3.)
4. A recovery merge with autonomy off and dispatch paused: allowed if every kept check passes. (S3b Task 2.)
5. A grant read of a list an admin read a moment earlier: only the grant's teams, never the admin's cached result. (S3d Task 1.)

---

<a id="s3a"></a>
## S3a: Directors' recovery authority and Supervisor reads

### Task 1: End-stopped for Directors

**Files:**
- Modify: `backend/app/api/v1/route_authority.py:470` — `Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")), allow_admin_without_directorship=True)`; `tests/users/test_route_authority_table.py` (`EXPLICIT_ADMIN` if it lists the route)
- Test: `backend/tests/agent_teams/test_director_recovery_authority.py`

- [ ] **Step 1:** Failing tests: `test_director_ends_stopped_item_on_own_team` (200, audit actor is the user), `test_director_refused_on_other_team` (403 `not_team_director`), `test_member_refused`, `test_admin_without_directorship_allowed`; a removal probe.
- [ ] **Step 2–4:** Run, implement, run with `tests/users -q`.
- [ ] **Step 5:** Commit `feat(recovery): Directors end stopped items on their own teams`.

### Task 2: Directors read their Supervisor's status

**Files:**
- Modify: `backend/app/api/v1/read_authority.py` — `ReadAuthority` gains `"admin_or_team_director"`; entries of that kind carry targets (`(TargetKind, param)` as in `Authority`); `_enforce_read_authority` allows an admin, the emergency key, or a Director of the team resolved by `team_for_route` (`app/services/team_targets.py:80`). Move `GET /agent-teams/presets/{preset_id}/supervisor` (`:106`) to it.
- Modify: `backend/app/api/v1/agent_teams.py:378` — keep `require_operator` when sign-in is off (the read gate returns early then, `read_authority.py:392-393`); with sign-in on the read gate decides.
- Test: extend `tests/users/test_read_authority.py` and `tests/agent_teams/test_agent_team_supervisor.py`

- [ ] **Step 1:** Failing tests: `test_director_reads_own_team_supervisor`, `test_director_refused_other_team`, `test_admin_reads`, `test_signin_off_still_needs_operator_key`, `test_anonymous_401_with_signin_on`; `test_every_read_route_classified` stays green; a removal probe.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): Directors read their team's Supervisor status`.

---

<a id="s3b"></a>
## S3b: The recovery merge

### Task 1: An explicit delivery policy

**Files:**
- Modify: `backend/app/services/github_accepted_delivery_service.py:32` — `_check_authority(db, item, scope, *, claim: bool = False, policy: DeliveryPolicy = ACCEPTED_DELIVERY)`
- Test: extend `backend/tests/agent_teams/test_merged_item_settlement.py`

**Interfaces:**
- `@dataclass(frozen=True) class DeliveryPolicy: require_autonomy: bool; require_auto_merge_policy: bool; source: str`
- `ACCEPTED_DELIVERY = DeliveryPolicy(True, True, "factory_maintenance.merge_accepted_delivery")`; `RECOVERY_MERGE_DIRECTOR = DeliveryPolicy(False, False, "recovery_merge.director")`; `RECOVERY_MERGE_SUPERVISOR = DeliveryPolicy(False, True, "recovery_merge.supervisor")`
- Refusals under the recovery policies: scope disabled → `recovery_merge_scope_disabled`; Supervisor policy with `merge_policy != "auto"` → `recovery_merge_human_policy_supervisor`. Accepted delivery's codes are unchanged.

- [ ] **Step 1:** Failing tests: existing accepted-delivery tests pass unchanged; `test_recovery_policy_ignores_autonomy`; `test_supervisor_policy_refuses_human_merge_policy`; `test_director_policy_allows_human_merge_policy`; `test_other_checks_kept_under_recovery`, parametrized over operator hold, each ineligibility (not escalated, wrong phase, non-code, missing refs, handoff pending), scope disabled, observation pause, pending approval, approval gate, auto-merge cap.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `refactor(delivery): name the merge policy accepted delivery enforces`.

### Task 2: The route, with the caller re-checked at the lock

**Files:**
- Modify: `github_accepted_delivery_service.py` — extract `async def _merge_flow(db, item, scope, client, *, head: str, actor: dict, policy: DeliveryPolicy, audit_kind: str, authority_check: Callable[[AsyncSession], Awaitable[None]]) -> dict` from `merge_accepted_delivery` (`:89-174`); `merge_accepted_delivery` calls it with a no-op `authority_check`
- Create: `backend/app/services/github_recovery_merge_service.py` — `async def recovery_merge(db, item, scope, client, *, head: str, reason: str, actor: dict, policy: DeliveryPolicy, authority_check) -> dict`
- Modify: `agent_teams.py` — `POST /agent-teams/presets/{preset_id}/work-items/{item_id}/recovery-merge`; `route_authority.py` — `Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")))`
- Modify: the retry route (`agent_teams.py:3564-3568`) records an audit event for every caller (it records none today)
- Test: `backend/tests/agent_teams/test_recovery_merge.py`

Body `RecoveryMerge`: `extra="forbid"`; `expected_head_sha` (`^[0-9a-f]{40}$`); `reason` (1–500). The flow is accepted delivery's: required checks non-empty and GitHub-Actions-only, `merge_attempts.begin`, observe checks, re-read the candidate, `lock_terminal_transition`, `_check_authority(claim=True, policy)`, `_check_acceptance`, **then `authority_check(db)`**, `merge_pull(expected_head_sha=head)`, `_mark_merged_with_fact`, `item.auto_merged_at` (so the cap counts it), audit `recovery_merge` with `reason`, `merge_attempts.finish`. Then Task 3 runs. Same 45 s timeout and error mapping as `factory_maintenance.py:258-278`.

`authority_check` for a Director re-reads the session, role and `TeamDirector` row. Until S3c2 the route always uses `RECOVERY_MERGE_DIRECTOR`.

- [ ] **Step 1:** Failing tests (fake GitHub client as in the settlement tests): `test_director_recovery_merge_with_autonomy_off`; refused under the review hold, under the operator hold, at a wrong head (`current_accepted_review_required`); head moved before the lock → `revision_review_head_changed`, no merge call (as pinned in `test_merged_item_settlement.py:556-557`); Director removed during the GitHub checks → refused, no merge; `test_admin_without_directorship_refused`; `test_counts_against_auto_merge_cap`; `test_audit_records_reason`; `test_retry_is_audited`; removal probes for the holds and the lock re-check.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(recovery): a recovery merge for Directors`.

### Task 3: Verify the merge commit

**Files:**
- Modify: `github_client.py` — `async def get_commit_parents(self, owner, repo, sha, *, token=None) -> tuple[str, ...]`
- Modify: `github_recovery_merge_service.py` — `async def verify_merge_commit(client, scope, *, merge_sha: str, head_sha: str, token: str) -> MergeVerification`
- Modify: `models/database.py` (`GithubMergeAttempt`, `:682-693`) — `verification_status`, `verification_detail` (JSON); `factory_audit_service.py:203-222` — allow `verification_status`, `merge_sha`, `recovery_reason` in the audit projection
- Test: `backend/tests/agent_teams/test_recovery_merge_verification.py`

**Interfaces:** `@dataclass(frozen=True) class MergeVerification: status: Literal["verified", "mismatch", "unverified_both_sides", "unverified_too_large", "unverified_unavailable"]; detail: str`

Algorithm, on full tree entries (mode, type, sha), read with `get_recursive_tree` as `github_verification_service.py:153-159, 204-224` do:
1. `parents = get_commit_parents(merge_sha)`; second parent must be `head_sha`, else `mismatch`. `base = parents[0]`; `mb = get_merge_base(base, head_sha, token=token)` (`github_client.py:722-724`).
2. Trees of `mb`, `base`, `head`, `merge`. Any truncated → `unverified_too_large`.
3. `B` = paths whose entry differs between `mb` and `base`; `H` = between `mb` and `head`. `B ∩ H` non-empty → `unverified_both_sides`.
4. Otherwise every path must satisfy: in `B` → merge entry equals base's; in `H` → equals head's; in neither → equals `mb`'s. Any difference → `mismatch`; else `verified`.

Runs after the merge commit, outside the 45 s timeout, never raises (any error → `unverified_unavailable`), stores the result on the merge attempt and in its own audit event (`recovery_merge_verification`). Anything but `verified` records an operations finding (`recovery_merge_unverified` or `recovery_merge_tree_mismatch`); S2b1 routes findings. The merge is never undone automatically.

- [ ] **Step 1:** Failing tests with fake trees: clean merge verified; extra edit → mismatch; dropped base change → mismatch; head-side kept on a both-sides path → `unverified_both_sides`; mode change detected; wrong second parent; truncated tree; client error → `unverified_unavailable`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(recovery): verify the merge commit after a recovery merge`.

---

<a id="s3c"></a>
## S3c1: Grants and the grant gate (deny-all)

### Task 1: The grants table

**Files:**
- Modify: `models/database.py` — `MailExternalActor.credential_generation` (Integer, default 0); `SupervisorGrant` (table `supervisor_grants`: `id`, `token_sha256` unique, `actor_id` FK cascade, `actor_generation`, `owner_user_id`, `binding_key` String(128), `issued_at`, `expires_at`, `revoked_at`, `revoked_reason`); compat migrations
- Modify: `external_agent_mail_service.py:235-279` — revoke, rotate and restore increment `credential_generation` and call `revoke_grants(actor_id=…)` in the same transaction
- Modify: `team_directors_service.remove_user` — `revoke_grants(owner_user_id=…)` in the same transaction
- Create: `backend/app/services/supervisor_grant.py`
- Test: `backend/tests/agent_teams/test_supervisor_grant.py`

**Interfaces:**
- `GRANT_HEADER = "X-Synth-City-Supervisor-Grant"`; `GRANT_TTL = timedelta(minutes=15)`
- `def add_binding_validator(prefix: str, validator: Callable[[AsyncSession, str], Awaitable[bool]]) -> None` — S4b1 registers `"supervisor-session:"`; tests register `"test:"`.
- `async def issue_grant(db, actor_id: int, binding_key: str, *, now=None) -> tuple[str, datetime]` — refuses `supervisor_grant_actor_unowned`, `supervisor_grant_actor_revoked`, and a `binding_key` with no registered validator. Does **not** revoke earlier grants (the Mail shim and the API tool each hold one).
- `async def revoke_grants(db, *, actor_id=None, owner_user_id=None, binding_key=None, reason: str) -> int` — called inside the triggering transaction.
- `async def resolve_grant(db, token: str, now: datetime) -> GrantIdentity | None`, `@dataclass(frozen=True) class GrantIdentity: grant_id: int; actor_id: int; owner_user_id: int; binding_key: str` — `None` unless: not expired or revoked; actor not revoked, `credential_generation == actor_generation`, owner unchanged and not removed; and the binding validator returns true **now**.

- [ ] **Step 1:** Failing tests: round trip; expiry; two grants for one binding both work; rotate and revoke invalidate (generation); user removal invalidates; a failing validator invalidates; no validator → issue refused; only the digest is stored.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): short-lived Supervisor grants`.

### Task 2: The grant gate

**Files:**
- Create: `backend/app/api/v1/supervisor_grant_authority.py`
- Modify: `backend/app/main.py:129` — mount `grant_gate` as an app-level dependency **before** `require_read_authority`
- Modify: `app/services/principal.py` — `Principal.credential` gains `"supervisor_grant"`; new field `supervisor_actor_id: int | None = None`
- Modify: every authenticator — `resolve_principal`, `_authenticate_read`, `authorize_terminal_ticket`, `authorize_attachment_ticket`, `require_operator`, `external_actor`, `mail_session` — to refuse a request carrying `GRANT_HEADER` unless the gate set `request.state.grant_principal` or `request.state.grant_actor`, and then to use exactly that
- Modify: `factory_audit_service.derive_actor` (`:323`) and `record_event` (`:1072-1073`) — grant principals are recorded as `actor_credential="supervisor_grant"` with `external_actor_id`, never `emergency_key`
- Test: `backend/tests/users/test_grant_gate.py`

**Interfaces:**
- `GRANT_WRITES: frozenset[tuple[str, str]]`, `GRANT_MAIL: frozenset[tuple[str, str]]`, `GRANT_READS: dict[tuple[str, str], tuple[tuple[TargetKind, str], ...] | Literal["filter", "actor"]]` — **all empty in S3c1**.
- `async def grant_gate(request: Request) -> None`: no grant header → nothing. Otherwise: any other credential header → 400 `supervisor_grant_mixed_credentials`; sign-in off → 409 `supervisor_grant_signin_required`; `resolve_grant` → else 401 `supervisor_grant_invalid`; the **mounted** route key `(method, path_format)`; then:
  - in `GRANT_WRITES` → targets via `team_for_route`; team ∈ `teams_acting(actor)` else 403 `supervisor_grant_team_not_acting`; set `grant_principal = Principal(owner, owner_role, "supervisor_grant", via="supervisor_grant", supervisor_actor_id=actor)`;
  - in `GRANT_MAIL` or `GRANT_READS` → set `grant_actor = ActorReadIdentity(actor, frozenset(teams_acting(actor)))` (targeted reads also check the target team ∈ that set);
  - else 403 `supervisor_grant_route_not_allowed`.
- Grant reads use `ActorReadIdentity`, so `factory_read_visibility` (`api/v1/deps.py:196-208`) caches them per actor and team set, never in the shared operator partition.

- [ ] **Step 1:** Failing tests: with empty lists every route refuses a valid grant (parametrize over all mounted routes); mixed credentials refused; sign-in off refused; every listed authenticator refuses a grant header that bypassed the gate (call it directly); the audit rule for a grant principal (with a test route added to `GRANT_WRITES` by `monkeypatch`).
- [ ] **Step 2–4:** Run, implement, run the whole backend suite.
- [ ] **Step 5:** Commit `feat(supervisor): one gate for Supervisor grants, denying everything`.

---

## S3c2: Grant writes and Mail

### Task 1: The write and Mail allowlists

**Files:** `supervisor_grant_authority.py`; the recovery-merge route picks `RECOVERY_MERGE_SUPERVISOR` and a grant `authority_check` (re-runs `resolve_grant` and `teams_acting`) for grant callers. **Test:** `backend/tests/users/test_grant_writes_and_mail.py`

- `GRANT_WRITES` = preset `end-stopped`; `PUT /agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition`; `POST /agent-teams/github-work-items/{work_item_id}/retry`; `PUT /agent-teams/presets/{preset_id}/dispatch-pause`; `POST /agent-teams/campaigns/{campaign_id}/snapshot/recompute`; the recovery merge (all with the API prefix).
- `GRANT_MAIL` = the external-actor routes for: send, reply, Supervisor inbox, threads, request status and wait, acknowledgements, check-in, issue difficulty, campaign summaries and pace submissions. Each checks the target (or thread, or request) team ∈ `teams_acting`. **Broadcasts are excluded.**
- After the gate, the normal user checks still run, so a Supervisor never exceeds its owner.

- [ ] **Step 1:** Failing tests: per `GRANT_WRITES` entry, allowed on an acting team and refused on a served-but-undirected team and on an unserved team; an admin's Supervisor refused on preset settings, checkpoints, users, actors; a member's Supervisor refused every write (its owner is no Director); recovery merge on a `human` team → `recovery_merge_human_policy_supervisor`; grant revoked during the merge's GitHub checks → refused; per `GRANT_MAIL` route, allowed and refused; every other `external_agent_mail.py` route (incl. broadcasts) refused; the audit row of each write; `GRANT_WRITES ⊆ ROUTE_AUTHORITY.keys()`; removal probes for each refusal.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): what a grant may write and send`.

---

## S3d: Grant reads

### Task 1: The read allowlist and two projections

**Files:** `supervisor_grant_authority.py`; `api/v1/factory.py` (the `"filter"` reads filter to the grant's team set before pagination and caching); `agent_teams.py` (two projections). **Test:** `backend/tests/users/test_grant_reads.py`

`GRANT_READS`:
- targeted: `/agent-teams/presets/{preset_id}`, `.../activity`, `.../directors`, `.../github-scopes`, `.../terminal-revisions`, `.../supervisor` (preset); `/agent-teams/github-scopes/{scope_id}/coordination`, `.../settings`, `/factory/repositories/{scope_id}` (scope); `/agent-teams/github-work-items/{item_id}/progress`, `.../approval-requests`, `/factory/work-items/{item_id}` (work_item); `/agent-teams/campaigns/{campaign_id}/asks`, `.../pace-summary`, `/factory/campaigns/{campaign_id}/snapshot`, `.../health`, `.../bottlenecks` (campaign);
- `"filter"`: `/factory/work-items`, `/factory/campaigns`;
- `"actor"`: `/external/agent-mail/actors/me`, `/members`, `/requests/{message_id}/status`, `/requests/{message_id}/wait`, `/supervisor-inbox`, `/threads/{message_id}`, and each `_SHIM_READ_TARGETS` read listed individually **except** `/agent-bridge/token`;
- new projections: `GET /agent-teams/presets/{preset_id}/supervisor-view/workspaces` (leases: item, slot, state; no tokens) and `GET /agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance` (exact-head acceptance: head sha, verdict, verifier slot, time), both `admin_or_team_director` reads.
- Everything else is refused, including `/agent-bridge/*`, `/cc-bridge/*`, `/factory/audit-events`, `/users`, `/providers*`, `/factory/overview`, `/factory/metrics`.

- [ ] **Step 1:** Failing tests: a successful response for every `GRANT_READS` entry with a grant on an acting team; refusal on a non-acting team; filtered lists contain only acting teams; `test_warm_admin_cache_not_served_to_grant`; after revocation the next read is refused; refusals for the bridge token, attachment and preview routes and both terminal WebSockets.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): what a grant may read`.
