# S3: Directors' recovery authority (S3a), the recovery merge (S3b), the scoped Supervisor grant (S3c) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S3a, S3b and S3c are three factory items and three PRs.

**Goal:** Directors can recover their own teams (end-stopped, recovery merge, read their Supervisor's status); a managed Supervisor holds a short-lived grant that lets it do exactly those things, on the teams it serves, and never more than its user.

**Architecture:** S3a changes route and read authority. S3b adds a recovery merge route that reuses accepted delivery's checks through an explicit policy object, drops exactly two, and verifies the merge commit afterwards. S3c adds `supervisor_grants`, a principal source for the `X-Synth-City-Supervisor-Grant` header that resolves to the owning user, and a guard that limits grant callers to an allowlist of routes and to the teams the actor serves.

**Tech Stack:** FastAPI, async SQLAlchemy, GitHub REST through `app/services/github_client.py`, pytest.

**Spec:** design §What a Supervisor may do, §The recovery merge and accepted delivery (the check table), §Authority matrix, decisions 8, 11, 12.

## Global Constraints

- See the campaign plan.
- The admin factory-maintenance routes stay: `merge-accepted-delivery` unchanged; `end-stopped` (preset route) stays open to admins without directorship.
- Admins are not Directors (`_is_team_director`, `api/v1/deps.py:328-335`): every new or changed team action requires a `TeamDirector` row unless the entry sets `allow_admin_without_directorship=True`, and only end-stopped does.
- The grant token: `secrets.token_urlsafe(32)`, stored as sha256 only, lifetime **15 minutes**, sent only in `X-Synth-City-Supervisor-Grant`. Never in a query string, log, audit row or Mail.

## Review Focus

1. A grant call to a team the actor served a moment ago (owner just removed as Director): refused, `supervisor_grant_team_not_served`. (S3c Task 3.)
2. A grant call to an admin-only factory route by an admin's Supervisor: refused, `supervisor_grant_route_not_allowed`. (S3c Task 3.)
3. A recovery merge where both sides changed the same path: the merge succeeds, the tree check records `unverified_both_sides`, and an operations finding is raised; it is never silently "verified". (S3b Task 3.)
4. A recovery merge while autonomy is off and dispatch is paused: allowed if every kept check passes. (S3b Task 2.)
5. A member (non-Director) with a valid session calling the recovery merge: 403 `not_team_director`. (S3a/S3b.)

## Revision 2026-12-14 (after an independent review). This section wins over the task text below.

**Splits.** S3c1 = S3c Tasks 1–2 (with the default-deny and audit rules below); S3c2 = S3c Task 3 (with the allowlists below).

**Grants are default-deny (S3c1).**
- `resolve_principal(request, db, *, allow_grant: bool = False)`: the grant source runs only when `allow_grant=True`. A request carrying a grant to any other authenticator — `_authenticate_read`, `authorize_terminal_ticket`, `authorize_attachment_ticket`, `require_operator`, the bridge WebSockets — is refused `supervisor_grant_route_not_allowed` (403). Only `_authorize_user_route` and `_enforce_read_authority` pass `allow_grant=True`, and only after `enforce_grant_scope`.
- `_authenticate_read` (`read_authority.py:286-302`) gains a grant branch: with a grant header and no other credential it returns the grant principal (refused unless the route is in `GRANT_READS`).
- Refusal tests (S3c2): `GET /agent-bridge/token` for `readonly`, `interactive`, `attachment`; `GET /cc-bridge/token`; attachment upload, list, paste, delete; preview routes; both terminal WebSockets — every one refused for a grant.

**Grant reads are a hand-written allowlist (S3c2), replacing `grant_reads()`.** `GRANT_READS: dict[tuple[str, str], tuple[tuple[TargetKind, str], ...] | Literal["filter"]]`:
- with targets: `/agent-teams/presets/{preset_id}`, `.../activity`, `.../directors`, `.../github-scopes`, `.../terminal-revisions`, `.../supervisor` (preset); `/agent-teams/github-scopes/{scope_id}/coordination`, `.../settings`, `/factory/repositories/{scope_id}` (scope); `/agent-teams/github-work-items/{item_id}/progress`, `.../approval-requests`, `/factory/work-items/{item_id}` (work_item); `/agent-teams/campaigns/{campaign_id}/asks`, `.../pace-summary`, `/factory/campaigns/{campaign_id}/snapshot`, `.../health`, `.../bottlenecks` (campaign);
- `"filter"` (the handler filters to `teams_served`; add the filter where missing): `/factory/work-items`, `/factory/campaigns`;
- actor reads, where a grant yields `ActorReadIdentity(actor_id, frozenset(teams_served))` exactly as a bearer actor token does today (`read_authority.py:316-318, 366-369, 379-383` gain the grant branch): `/external/agent-mail/actors/me`, `/members`, `/requests/{message_id}/status`, `/requests/{message_id}/wait`, `/supervisor-inbox`, `/threads/{message_id}`, and the `_SHIM_READ_TARGETS` reads.
- Everything else is refused, including `/agent-bridge/*`, `/cc-bridge/*`, `/factory/audit-events`, `/users`, `/providers*`, `/factory/overview`, `/factory/metrics`. A read the Supervisor later needs is added here with its targets, by a reviewed change.

**Served and directed (S3c2).** `enforce_grant_scope` requires the team to be in `teams_served(actor)` **and** a `TeamDirector(team, owner)` row, and ignores `allow_admin_without_directorship` for grant principals.

**Audit (S3c1).** `factory_audit_service.derive_actor` (`:323`) and `record_event` (`:1072-1073`) record `actor_credential="supervisor_grant"` and `external_actor_id` for grant principals; never `emergency_key`. A test per `GRANT_WRITES` entry asserts the audit row.

**Reissue (S3c1).** `issue_grant` does **not** revoke earlier grants; grants of a `binding_key` are revoked only by `revoke_grants` (stop, credential change, user removal). `test_two_clients_keep_working` (shim and CLI each fetch a grant; both work).

**Live binding (S3c1 + S4b1).** `resolve_grant` takes an optional `binding_check: Callable[[AsyncSession, str], Awaitable[bool]]`; S4b1 registers one that requires the `supervisor-session:<id>` session to be `running` with `verified_at` within 60 s. Until S4b1, grants with any other `binding_key` prefix are refused (tests use `test:`).

**Sign-in off.** Grants are refused when sign-in is not configured (`supervisor_grant_signin_required`, 409).

**Recovery merge verification (S3b Task 3).**
- GitHub's compare endpoint lists at most 300 files: any compare with 300 or more files gives `unverified_too_large`; drop `GithubCompareTooLarge` and the 3,000 threshold.
- Verification runs after the merge commit, outside the route's 45 s timeout, in its own audit event (`recovery_merge_verification`); it never raises; any failure records `unverified_unavailable`.
- It records a plain operations finding (`recovery_merge_unverified` / `recovery_merge_tree_mismatch`); S2b1 routes findings to the effective Supervisor. S3b does not depend on S2a.

**Test paths.** Accepted-delivery coverage lives in `tests/agent_teams/test_merged_item_settlement.py`; extend that file in S3b Task 1.

## Revision 2 — 2026-12-14 (second review). Wins over revision 1 and the task text.

**One grant gate (S3c1), replacing the `allow_grant` design above.**
- `async def grant_gate(request: Request) -> None` in `app/api/v1/supervisor_grant_authority.py`, mounted as an app-level dependency **before** `require_read_authority` (`app/main.py:129`) and therefore before every route guard and inline authenticator.
- With no grant header it does nothing. With a grant header: (1) any other credential header → 400 `supervisor_grant_mixed_credentials`; (2) `resolve_grant` (live checks below) else 401 `supervisor_grant_invalid`; (3) look up the **mounted** route key (method, `path_format`); (4) dispatch: key in `GRANT_WRITES` → resolve targets with `team_for_route`, require team ∈ `teams_acting(actor)`, set `request.state.grant_principal = Principal(owner, role, "supervisor_grant", via="supervisor_grant", supervisor_actor_id=actor)`; key in `GRANT_READS` or `GRANT_MAIL` → set `request.state.grant_actor = ActorReadIdentity(actor, frozenset(teams_acting(actor)))`; otherwise 403 `supervisor_grant_route_not_allowed`.
- Every authenticator (`resolve_principal`, `_authenticate_read`, `authorize_terminal_ticket`, `authorize_attachment_ticket`, `require_operator`, `external_actor`, `mail_session`) refuses a grant header unless the gate set `grant_principal` / `grant_actor`, and then uses exactly that.
- **S3c1 ships the gate with empty `GRANT_WRITES`, `GRANT_READS` and `GRANT_MAIL`**: every grant request is refused. S3c2 fills writes and Mail; S3d fills reads.
- Grant **reads** always use the `ActorReadIdentity`, so `factory_read_visibility` (`api/v1/deps.py:196-208`) partitions their cache by actor and team set, never the shared operator partition. Test: a warm admin cache, then a grant read of the same list sees only its teams; after revocation, the next read is refused.

**Mail permissions (S3c2).** `GRANT_MAIL` lists the external-actor routes a grant may use, each requiring the target team (or the thread's team) ∈ `teams_acting`: send, reply, supervisor inbox, threads, request status and wait, acknowledgements, check-in, issue difficulty, campaign summaries and pace submissions. **Broadcasts are excluded** (factory-wide). Every other `external_agent_mail.py` route is refused for a grant (parametrized test).

**Grant credential generation and live binding (S3c1).**
- `mail_external_actors.credential_generation` (Integer, default 0) increments on revoke, rotate and restore (`external_agent_mail_service.py:235-279`). `supervisor_grants` stores `actor_generation`, `owner_user_id`, and for session grants `pane_pid`, `pane_proc_start`, `boot_id`.
- `resolve_grant` requires: not expired or revoked; actor not revoked, `credential_generation` equal, owner equal and not removed; and a **registered binding validator** for the `binding_key` prefix (no validator → refused). S4b1's validator checks the exact session is `running` and that the recorded pane PID's `/proc` start time and the boot id still match **at resolve time** (not `verified_at`).
- Revocation is in the triggering transaction (see the S1 plan's revision 2).

**S3a Task 2 corrected.** Keep the handler's `require_operator` path when sign-in is off (the read gate returns early, `read_authority.py:392-393`). With sign-in on, the binding read allows **admins** (matrix: yes) and the team's Directors, so the new read kind is `"admin_or_team_director"`.

**S3b corrections.**
- **Caller authority at the lock:** `_merge_flow` takes `authority_check: Callable[[AsyncSession], Awaitable[None]]`, run inside the locked transition after `_check_authority(claim=True)`: for a Director it re-reads the principal's session, role and `TeamDirector` row; for a grant it re-runs `resolve_grant` and `teams_acting`. Tests: Director removed, grant revoked, actor rotated, Supervisor stopped, team rebound — each during the GitHub checks → refused, nothing merged.
- **Head moved:** the expected code is `revision_review_head_changed` (as pinned in `tests/agent_teams/test_merged_item_settlement.py:556-557`), not `accepted_delivery_context_changed`.
- **Tree verification uses full tree entries:** read `get_recursive_tree` for the merge base, base, head and merge commit (as `github_verification_service.py:153-159, 204-224` do), comparing mode, type and sha. Compute `both = changed(mb→base) ∩ changed(mb→head)` independently; any `both` path → `unverified_both_sides`. Otherwise for every path changed on either side: base-only paths must equal base's entry in the merge, head-only paths head's entry; and no other path may differ between head and merge. Pass `token=` to `get_merge_base` (`github_client.py:722-724`). Truncated trees → `unverified_too_large`. This replaces the compare-based algorithm.
- **Storage:** `github_merge_attempts` gains `verification_status` and `verification_detail` (JSON); add `verification_status`, `merge_sha`, `correlation_id` and `recovery_reason` to the audit projection's allowed fields (`factory_audit_service.py:203-222`).
- **Retry audit:** the retry route (`agent_teams.py:3564-3568`) records an audit event for every caller (it records none today); grant-write audit tests live in S3c2.

**S3d: grant reads and projections.** `GRANT_READS` as in revision 1, but the shim reads are enumerated individually (`_SHIM_READ_TARGETS` includes `/agent-bridge/token`, which stays refused). New read-only projections for what the design says the Supervisor reads and no grant-readable route offers today: `GET /agent-teams/presets/{preset_id}/supervisor-view/workspaces` (leases: item, slot, state, no tokens) and `GET /agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance` (exact-head acceptance: head sha, verdict, verifier slot, time). Tests assert a successful response for every `GRANT_READS` entry with a grant, and a refusal on a team not acting.

---

<a id="s3a"></a>
## S3a: Directors' recovery authority and Supervisor reads

### Task 1: End-stopped for Directors

**Files:**
- Modify: `backend/app/api/v1/route_authority.py:470` — `("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/end-stopped"): Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")), allow_admin_without_directorship=True)`
- Modify: `backend/tests/users/test_route_authority_table.py` (`EXPLICIT_ADMIN` if it lists the route)
- Test: `backend/tests/agent_teams/test_director_recovery_authority.py`

- [ ] **Step 1: Failing tests:** `test_director_ends_stopped_item_on_own_team` (200, audit actor is the user); `test_director_refused_on_other_team` (403 `not_team_director`); `test_member_refused`; `test_admin_without_directorship_still_allowed`; removal probe on the holder change.
- [ ] **Step 2–4:** Run `pytest tests/agent_teams/test_director_recovery_authority.py -v`, implement, run with `tests/users -q`.
- [ ] **Step 5:** Commit `feat(recovery): Directors end stopped items on their own teams`.

### Task 2: A team-Director read level; the Supervisor binding read

**Files:**
- Modify: `backend/app/api/v1/read_authority.py` — `ReadAuthority` gains `"team_director"`; `_V1_READS` entries of that kind carry their targets (same `(TargetKind, param)` tuples as `Authority`); `_enforce_read_authority` resolves the team with `team_for_route` (`app/services/team_targets.py:80`) and requires `_is_team_director` (admins only with a `TeamDirector` row; the emergency key passes)
- Move `GET /agent-teams/presets/{preset_id}/supervisor` from the admin list (`:106`) to `team_director`
- Modify: `backend/app/api/v1/agent_teams.py:378` — drop the handler's `require_operator`; the read guard decides
- Test: `backend/tests/users/test_read_authority.py` (extend), `backend/tests/agent_teams/test_agent_team_supervisor.py` (extend)

- [ ] **Step 1: Failing tests:** `test_director_reads_own_team_supervisor`; `test_director_refused_other_team_supervisor` (403 `not_team_director`); `test_admin_without_directorship_refused`; `test_emergency_key_reads`; `test_anonymous_401_with_signin_on`; the existing `test_every_read_route_classified` stays green; removal probe (`monkeypatch` the entry to `"user"` → the refusal test fails).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): Directors read their team's Supervisor status`.

---

<a id="s3b"></a>
## S3b: The recovery merge

### Task 1: An explicit delivery policy

**Files:**
- Modify: `backend/app/services/github_accepted_delivery_service.py:32` — `_check_authority(db, item, scope, *, claim: bool = False, policy: DeliveryPolicy = ACCEPTED_DELIVERY) -> None`
- Test: `backend/tests/agent_teams/test_accepted_delivery.py` (existing file for this service; extend)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class DeliveryPolicy: require_autonomy: bool; require_auto_merge_policy: bool; source: str`
  - `ACCEPTED_DELIVERY = DeliveryPolicy(True, True, "factory_maintenance.merge_accepted_delivery")`
  - `RECOVERY_MERGE_DIRECTOR = DeliveryPolicy(False, False, "recovery_merge.director")`
  - `RECOVERY_MERGE_SUPERVISOR = DeliveryPolicy(False, True, "recovery_merge.supervisor")`
- Refusal codes: autonomy off → `accepted_delivery_policy_blocked` (unchanged for accepted delivery); for recovery policies, `scope.enabled` false → `recovery_merge_scope_disabled`; `merge_policy != "auto"` under the Supervisor policy → `recovery_merge_human_policy_supervisor`.

- [ ] **Step 1: Failing tests:** every existing accepted-delivery test passes unchanged with the default; `test_recovery_policy_ignores_autonomy`; `test_supervisor_policy_refuses_human_merge_policy`; `test_director_policy_allows_human_merge_policy`; `test_all_other_checks_kept_under_recovery` parametrized over: operator hold, ineligible item (each of: not escalated, wrong phase, non-code, missing refs, handoff pending), scope disabled, observation pause, pending approval, approval gate, auto-merge cap.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `refactor(delivery): name the merge policy accepted delivery enforces`.

### Task 2: The route and service

**Files:**
- Create: `backend/app/services/github_recovery_merge_service.py`
- Modify: `backend/app/api/v1/agent_teams.py` — `POST /agent-teams/presets/{preset_id}/work-items/{item_id}/recovery-merge`
- Modify: `route_authority.py` — `Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")))` (no admin override)
- Test: `backend/tests/agent_teams/test_recovery_merge.py`

**Interfaces:**
- Produces:
  - Request `RecoveryMerge(BaseModel)`: `model_config = ConfigDict(extra="forbid")`; `expected_head_sha: str` (`^[0-9a-f]{40}$`); `reason: str` (1–500).
  - `async def recovery_merge(db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, client: GithubClient, *, head: str, reason: str, actor: dict, policy: DeliveryPolicy) -> dict` — the same flow as `merge_accepted_delivery` (`github_accepted_delivery_service.py:89-174`: required checks GitHub-Actions-only, `merge_attempts.begin`, observe checks, re-read candidate, `lock_terminal_transition`, re-check under `claim=True`, `client.merge_pull(..., expected_head_sha=head)`, `_mark_merged_with_fact`, set `item.auto_merged_at` so the cap counts it, `merge_attempts.finish`), audit `event_kind="recovery_merge"` with `reason`, then Task 3's verification. Share the flow by extracting `async def _merge_flow(db, item, scope, client, *, head, actor, policy, audit_kind) -> dict` from `merge_accepted_delivery`; do not copy it.
  - Returns `{"status": "merged", "pr_number", "head_sha", "merge_sha", "verification": {...}}`.
- The route chooses `RECOVERY_MERGE_SUPERVISOR` when the principal's credential is `supervisor_grant` (S3c), else `RECOVERY_MERGE_DIRECTOR`. Until S3c, always the Director policy. Runs under the same 45 s timeout and error mapping as `merge_accepted_delivery_route` (`factory_maintenance.py:258-278`).

- [ ] **Step 1: Failing tests** (fake GitHub client as in the accepted-delivery tests): `test_director_recovery_merge_with_autonomy_off`; `test_refused_under_review_hold`; `test_refused_under_operator_hold`; `test_refused_at_wrong_head` (`current_accepted_review_required`); `test_refused_when_head_moves_before_lock` (`accepted_delivery_context_changed`, no merge call); `test_admin_without_directorship_refused`; `test_counts_against_auto_merge_cap`; `test_audit_records_reason_and_actor`; removal probes for the hold checks.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(recovery): a recovery merge for Directors`.

### Task 3: Verify the merge commit

**Files:**
- Modify: `backend/app/services/github_client.py` — `async def get_commit_parents(self, owner: str, repo: str, sha: str, *, token: str | None = None) -> tuple[str, ...]` and `async def compare_files(self, owner: str, repo: str, base: str, head: str, *, token: str | None = None) -> dict[str, str | None]` (path → blob sha, `None` for removed; GitHub `GET /repos/{o}/{r}/compare/{base}...{head}`, paginated; raise `GithubCompareTooLarge` above 3,000 files)
- Create in `github_recovery_merge_service.py`: `async def verify_merge_commit(client, scope, *, merge_sha: str, head_sha: str) -> MergeVerification`
- Test: `backend/tests/agent_teams/test_recovery_merge_verification.py`

**Interfaces:**
- `@dataclass(frozen=True) class MergeVerification: parents_ok: bool; tree: Literal["verified", "mismatch", "unverified_both_sides", "unverified_too_large", "unverified_unavailable"]; detail: str`

Algorithm:
1. `parents = get_commit_parents(merge_sha)`; `parents_ok = len(parents) == 2 and parents[1] == head_sha`. `base = parents[0]`.
2. `mb = get_merge_base(base, head_sha)` (existing client method used in `github_verification_service.py:189`).
3. `head_side = compare_files(mb, head_sha)`, `base_side = compare_files(mb, base)`, `merged_vs_head = compare_files(head_sha, merge_sha)`.
4. For each path in `merged_vs_head`: if not in `base_side` → `mismatch` (the merge changed something neither side did). If in both `base_side` and `head_side` → remember as both-sides. Else the merged blob must equal `base_side[path]`, else `mismatch`.
5. Any path in `base_side` but not in `head_side` must appear in `merged_vs_head` with the same blob, else `mismatch`.
6. Result: `mismatch` wins; else `unverified_both_sides` if any both-sides path; else `verified`.

Recording: the result goes into the `recovery_merge` audit row and the merge attempt. Anything but `verified` with `parents_ok` raises an operations finding `recovery_merge_unverified` (or `recovery_merge_tree_mismatch`) to the team's effective Supervisor. The merge is never undone automatically.

- [ ] **Step 1: Failing tests,** with fake compare data: `test_clean_merge_verified`; `test_extra_edit_is_mismatch`; `test_missing_base_change_is_mismatch`; `test_both_sides_unverified_and_finding_raised`; `test_wrong_second_parent`; `test_too_large_unverified`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(recovery): verify the merge commit after a recovery merge`.

---

<a id="s3c"></a>
## S3c: The scoped Supervisor grant

### Task 1: Grants table and issuance

**Files:**
- Modify: `backend/app/models/database.py` — `SupervisorGrant` (table `supervisor_grants`: `id`, `token_sha256` unique, `actor_id` FK `mail_external_actors.id` cascade, `binding_key` String(128), `issued_at`, `expires_at`, `revoked_at`, `revoked_reason`)
- Create: `backend/app/services/supervisor_grant.py`
- Test: `backend/tests/agent_teams/test_supervisor_grant.py`

**Interfaces:**
- Produces:
  - `GRANT_HEADER = "X-Synth-City-Supervisor-Grant"`; `GRANT_TTL = timedelta(minutes=15)`
  - `async def issue_grant(db: AsyncSession, actor_id: int, binding_key: str, *, now: datetime | None = None) -> tuple[str, datetime]` — refuses `supervisor_grant_actor_unowned` (403) for an actor with no owner, `supervisor_grant_actor_revoked`; revokes earlier unexpired grants of the same `binding_key`; returns the plaintext once and the expiry.
  - `async def revoke_grants(db: AsyncSession, *, actor_id: int | None = None, owner_user_id: int | None = None, binding_key: str | None = None, reason: str) -> int`
  - `async def resolve_grant(db: AsyncSession, token: str, now: datetime) -> GrantIdentity | None` with `@dataclass(frozen=True) class GrantIdentity: grant_id: int; actor_id: int; owner_user_id: int; binding_key: str` — `None` if unknown, expired, revoked, the actor revoked or unowned, or the owner removed.
  - A revocation handler (via `access_revocation.add_handler`): `actor_credential_changed` → `revoke_grants(actor_id=…)`; `user_removed` → `revoke_grants(owner_user_id=…)`; `supervisor_stopped` → `revoke_grants(binding_key=…)` (S4 sets the key).
- [ ] **Step 1: Failing tests:** issue/resolve round trip; expiry; reissue revokes the previous; each revocation event; the digest is stored, never the token (assert the table has no 43-character token value).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): short-lived Supervisor grants`.

### Task 2: The principal source

**Files:**
- Modify: `backend/app/services/principal.py:17-56` — `Principal.credential: Literal["emergency_key", "session", "supervisor_grant"]`; new field `supervisor_actor_id: int | None = None`; `supervisor_grant_source` appended to `PRINCIPAL_SOURCES` after `user_session_source`
- Test: `backend/tests/users/test_supervisor_grant_principal.py`

Rules: the source reads `GRANT_HEADER`; a request carrying both a grant and a user session or operator key is refused `supervisor_grant_mixed_credentials` (400). The principal is the owner's id and role, `via="supervisor_grant"`.

- [ ] **Step 1–4:** Tests (resolves; mixed refused; expired → 401 `supervisor_grant_invalid`), run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a grant acts as its owner`.

### Task 3: The grant guard — allowlist and served teams

**Files:**
- Create: `backend/app/api/v1/supervisor_grant_authority.py`
- Modify: `backend/app/api/v1/deps.py` — `_authorize_user_route` and `read_authority._enforce_read_authority` call `enforce_grant_scope(request, db, key, targets, principal)` when `principal.credential == "supervisor_grant"`
- Modify: the recovery-merge route to pick `RECOVERY_MERGE_SUPERVISOR` for grant callers
- Test: `backend/tests/users/test_supervisor_grant_authority.py`

**Interfaces:**
- Produces:
  - `GRANT_WRITES: frozenset[tuple[str, str]]` = the `ROUTE_AUTHORITY` keys of: preset end-stopped; `PUT /agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition`; `POST /agent-teams/github-work-items/{work_item_id}/retry`; `PUT /agent-teams/presets/{preset_id}/dispatch-pause`; `POST /agent-teams/campaigns/{campaign_id}/snapshot/recompute`; `POST /agent-teams/presets/{preset_id}/work-items/{item_id}/recovery-merge` (all with the API prefix).
  - `def grant_reads() -> frozenset[tuple[str, str]]` = every `READ_AUTHORITY` entry of kind `user`, `agent_or_user` or `team_director` whose targets resolve to a team. Reads without a team target are refused.
  - `async def enforce_grant_scope(request, db, key: tuple[str, str], targets, principal: Principal) -> None` — refuses `supervisor_grant_route_not_allowed` (403) outside the lists; resolves the team with `team_for_route`; refuses `supervisor_grant_team_not_served` (403) unless the team is in `teams_served(principal.supervisor_actor_id)`; then the normal user checks run (so a Supervisor never exceeds its user).
- [ ] **Step 1: Failing tests:** one allowed and one refused case per `GRANT_WRITES` entry (parametrized); an admin's Supervisor refused on `PUT /agent-teams/presets/{preset_id}` settings, checkpoints, users, actors; a member's Supervisor refused every write (its user is not a Director); team served → allowed, team not served → refused even if the user directs it (actor not bound there); recovery merge on a `human` team → `recovery_merge_human_policy_supervisor`; a test that `GRANT_WRITES ⊆ ROUTE_AUTHORITY.keys()` (catches renamed routes); removal probes for each refusal.
- [ ] **Step 2–4:** Run, implement, run the whole backend suite (`cd backend && pytest -q`).
- [ ] **Step 5:** Commit `feat(supervisor): the grant reaches only its allowlist on the teams it serves`.
