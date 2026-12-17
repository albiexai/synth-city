# S3: Directors' recovery (S3a) and what a Supervisor may do (S3b, S3c) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S3a, S3b and S3c are three factory items and three PRs.

**Goal:** Directors can recover their own teams (end-stopped, a recovery merge, their Supervisor's status). A managed Supervisor, identified on every request by its pane, can do exactly those things and its Mail duties, on teams it acts for, and never more than its owner.

**Architecture:** S3a changes route and read authority and adds the recovery merge, which shares accepted delivery's flow through an explicit policy, drops exactly two checks, re-checks the caller under the final lock, and checks the merge commit's parent. S3b adds **Supervisor caller identity** (decision 14): a loopback request that names a Supervisor session and whose calling process belongs to that session's recorded pane. There is no token. One app-level gate refuses the header on every route outside the Supervisor lists; behind it, the external Mail actor dependency, the read gate's actor branch and the user route check accept it. S3c adds the read allowlist and two read projections.

**Tech Stack:** FastAPI, async SQLAlchemy, GitHub REST through `app/services/github_client.py`, pytest.

**Spec:** design §What a Supervisor may do, §The recovery merge and accepted delivery, §Authority matrix, decisions 8, 11, 12, 13, 14.

## Global Constraints

- See the campaign plan.
- Unchanged: the admin `merge-accepted-delivery` route; the preset `end-stopped` route stays open to admins without directorship.
- Admins are not Directors (`_is_team_director`, `api/v1/deps.py:328-335`). Every changed team action needs a `TeamDirector` row unless its entry sets `allow_admin_without_directorship=True`; only end-stopped does, and Supervisor callers never use that override.
- Supervisor caller identity is refused when sign-in is not configured (409 `supervisor_identity_signin_required`) and from any non-loopback request (403 `loopback_required`).
- `teams_acting(actor_id)` is S2a's bound ∩ directed set.

## Review Focus

1. A Supervisor call to a team whose Director its owner just stopped being: refused. (S3b Task 2.)
2. An admin's Supervisor calling an admin-only factory route: refused `supervisor_route_not_allowed`. (S3b Task 2.)
3. A builder's pane on the same account sending the Supervisor session header: refused `supervisor_pane_not_bound`. A page in a browser the Supervisor started, calling the API with the header: refused `supervisor_request_not_direct`. (S3b Task 1.)
4. A recovery merge with autonomy off and dispatch paused: allowed if every kept check passes. (S3a Task 3.)
5. A Supervisor read of a list an admin read a moment earlier: only the Supervisor's teams, never the admin's cached result. (S3c Task 1.)

---

<a id="s3a"></a>
## S3a: Directors' recovery authority and the recovery merge

### Task 1: End-stopped for Directors; Directors read their Supervisor's status

**Files:**
- Modify: `backend/app/api/v1/route_authority.py:470` — `Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")), allow_admin_without_directorship=True)`; `tests/users/test_route_authority_table.py` (`EXPLICIT_ADMIN` if it lists the route)
- Modify: `backend/app/api/v1/read_authority.py` — `ReadAuthority` gains `"admin_or_team_director"` with targets (`(TargetKind, param)` as in `Authority`); `_enforce_read_authority` allows an admin, the emergency key, or a Director of the team from `team_for_route` (`app/services/team_targets.py:80`). Move `GET /agent-teams/presets/{preset_id}/supervisor` (`:106`) to it.
- Modify: `backend/app/api/v1/agent_teams.py:378` — keep `require_operator` when sign-in is off (the read gate returns early then, `read_authority.py:392-393`)
- Test: `backend/tests/agent_teams/test_director_recovery_authority.py`; extend `tests/users/test_read_authority.py`

- [ ] **Step 1:** Failing tests: a Director ends a stopped item on their team (200, audit actor is the user); refused on another team (403 `not_team_director`); member refused; admin without directorship allowed; a Director reads their team's Supervisor status, not another team's; sign-in off still needs the operator key; anonymous 401 with sign-in on; `test_every_read_route_classified` green; a removal probe per guard.
- [ ] **Step 2–4:** Run, implement, run with `tests/users -q`.
- [ ] **Step 5:** Commit `feat(recovery): Directors end stopped items and read their Supervisor's status`.

### Task 2: An explicit delivery policy

**Files:** `backend/app/services/github_accepted_delivery_service.py:32` — `_check_authority(db, item, scope, *, claim: bool = False, policy: DeliveryPolicy = ACCEPTED_DELIVERY)`. **Test:** extend `backend/tests/agent_teams/test_merged_item_settlement.py`

**Interfaces:**
- `@dataclass(frozen=True) class DeliveryPolicy: require_autonomy: bool; require_auto_merge_policy: bool; source: str`
- `ACCEPTED_DELIVERY = DeliveryPolicy(True, True, "factory_maintenance.merge_accepted_delivery")`; `RECOVERY_MERGE_DIRECTOR = DeliveryPolicy(False, False, "recovery_merge.director")`; `RECOVERY_MERGE_SUPERVISOR = DeliveryPolicy(False, True, "recovery_merge.supervisor")`
- Under the recovery policies: scope disabled → `recovery_merge_scope_disabled`; Supervisor policy with `merge_policy != "auto"` → `recovery_merge_human_policy_supervisor`. Accepted delivery's codes are unchanged.

- [ ] **Step 1:** Failing tests: existing accepted-delivery tests unchanged; the recovery policy ignores autonomy; the Supervisor policy refuses `human`; the Director policy allows it; every other check kept (parametrize: operator hold, each ineligibility, scope disabled, observation pause, pending approval, approval gate, auto-merge cap).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `refactor(delivery): name the merge policy accepted delivery enforces`.

### Task 3: The recovery merge

**Files:**
- Modify: `github_accepted_delivery_service.py` — extract `async def _merge_flow(db, item, scope, client, *, head: str, actor: dict, policy: DeliveryPolicy, audit_kind: str, authority_check: Callable[[AsyncSession], Awaitable[None]]) -> dict` from `merge_accepted_delivery` (`:89-174`); accepted delivery passes a no-op check
- Modify: `github_client.py` — `async def get_commit_parents(self, owner, repo, sha, *, token=None) -> tuple[str, ...]`
- Create: `backend/app/services/github_recovery_merge_service.py` — `async def recovery_merge(db, item, scope, client, *, head: str, reason: str, actor: dict, policy: DeliveryPolicy, authority_check) -> dict`
- Modify: `agent_teams.py` — `POST /agent-teams/presets/{preset_id}/work-items/{item_id}/recovery-merge`; `route_authority.py` — `Authority("team_director", (("preset", "preset_id"), ("work_item", "item_id")))`; the retry route (`agent_teams.py:3564-3568`) records an audit event for every caller
- Test: `backend/tests/agent_teams/test_recovery_merge.py`

Body `RecoveryMerge`: `extra="forbid"`; `expected_head_sha` (`^[0-9a-f]{40}$`); `reason` (1–500). The flow is accepted delivery's: required checks non-empty and GitHub-Actions-only, `merge_attempts.begin`, observe checks, re-read the candidate, `lock_terminal_transition`, `_check_authority(claim=True, policy)`, `_check_acceptance`, **then `authority_check(db)`**, `merge_pull(expected_head_sha=head)`, `_mark_merged_with_fact`, `item.auto_merged_at` (the cap counts it), audit `recovery_merge` with `reason` and the merge sha (captured from the merge response, which `merge_accepted_delivery` discards today, `:142-148`), `merge_attempts.finish`. Same 45 s timeout and error mapping as `factory_maintenance.py:258-278`.

**After the merge** (decision 13): `get_commit_parents(merge_sha)`; the second parent must be `head`. Recorded in the audit event as `parent_check: "ok" | "mismatch" | "unavailable"`; anything but `ok` records an operations finding `recovery_merge_parent_mismatch`. Runs after the merge commit, never raises, never undoes the merge.

`authority_check` for a Director re-reads the session, role and `TeamDirector` row; S3b adds the Supervisor's.

- [ ] **Step 1:** Failing tests (fake GitHub client as in the settlement tests): Director merge with autonomy off; refused under the review hold, the operator hold, at a wrong head (`current_accepted_review_required`); head moved before the lock → `revision_review_head_changed`, no merge call (as in `test_merged_item_settlement.py:556-557`); Director removed during the GitHub checks → refused, no merge; admin without directorship refused; counts against the cap; audit has the reason; retry is audited; parent ok, mismatch and client error; removal probes for the holds and the lock re-check.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(recovery): a recovery merge for Directors`.

---

<a id="s3b"></a>
## S3b: Supervisor caller identity; writes and Mail

### Task 1: Who is calling

**Files:**
- Create: `backend/app/services/supervisor_caller.py`
- Modify: `app/main.py:129` — mount `supervisor_header_gate` beside `require_read_authority`
- Modify: `app/api/v1/deps.py` (`external_actor`; `resolve_principal`; `_authorize_user_route` `:375-381`); `app/api/v1/read_authority.py` (the external-actor branch `:361-369`, `actor_only` `:374-378` and `_scope_shim_read` `:316-318` accept the header as an alternative to `Authorization`); `app/api/v1/external_agent_mail.py:215` (`_checkin_credential` accepts it); `app/services/principal.py` — `Principal.credential` gains `"supervisor_pane"` and a field `supervisor_actor_id: int | None = None`
- Modify: `factory_audit_service.derive_actor` (`:323`) and `record_event` (`:1072-1073`) — such principals are recorded as `actor_credential="supervisor_pane"` with `external_actor_id`
- Test: `backend/tests/users/test_supervisor_caller.py`

**Interfaces:**
- `SESSION_HEADER = "X-Synth-City-Supervisor-Session"` — the session id; not a secret.
- `@dataclass(frozen=True) class SupervisorCaller: session_id: int; actor_id: int; owner_user_id: int; teams: frozenset[int]`
- `async def resolve_supervisor_caller(request: Request, db, *, fresh: bool = False) -> SupervisorCaller | None` — `None` without the header. Otherwise, in order: sign-in configured (409 `supervisor_identity_signin_required`); `_is_loopback_request` from `agent_teams.py:419` (the `ipaddress` one, not `external_agent_mail.py:64`) (403 `loopback_required`); **a direct request** — no `Origin`, `Referer`, `Cookie`, `Sec-Fetch-*`, `Forwarded`, `X-Forwarded-*` or `Via` header, and `Host` is a loopback literal with the server's port (403 `supervisor_request_not_direct`; this keeps out browsers the Supervisor starts, DNS rebinding and forwarding proxies); no other credential header (`Authorization`, operator key, user-session or Mail-session header; 400 `supervisor_mixed_credentials`); `resolve_request_pane_detailed(request, max_parent_walk=16)` (403 `pane_unresolved`); the session is `running`, its recorded pane PID, process start time and boot id match the resolved pane **now**, the owner is not removed, the actor not revoked (403 `supervisor_pane_not_bound`). `teams = teams_acting(actor_id)`. Cached on `request.state` for the request unless `fresh=True` (the recovery merge's under-lock check).
- `external_actor`: with the header, returns the session's actor (no bearer token) and marks `request.state.supervisor_caller`.
- `async def supervisor_header_gate(request: Request) -> None` (app-level, before `require_read_authority`): with the header, the mounted route key must be in `SUPERVISOR_WRITES`, `SUPERVISOR_READS` (S3c; empty until then), the shim reads (`_SHIM_READ_TARGETS` minus `/agent-bridge/token`) or the external-actor routes, else 403 `supervisor_route_not_allowed`. This covers routes whose holder is `inline`, `agent` or `open` and routers without `ROUTE_GUARD` (`api/v1/router.py`), which never reach `resolve_principal`.
- `resolve_principal`: with the header on a `SUPERVISOR_WRITES` route, returns `Principal(owner, owner_role, "supervisor_pane", via="supervisor_pane", supervisor_actor_id=actor)`. `_authorize_user_route`, after `team_for_route`, requires the team ∈ `caller.teams` (403 `supervisor_team_not_acting`) and never applies `admin_override` (`:379`) to such a principal.
- A pane-identified check-in sets `AgentTeamPreset.supervisor_checkin_via = "pane"` (S4a adds the column, default `"token"`).

- [ ] **Step 1:** Failing tests (fake pane resolver; seeded session rows): resolves for the recorded pane; refuses a builder's pane, a stopped session, a changed process start time, a different boot id, a removed owner, a revoked actor, a remote request, each browser or forwarding header, a non-loopback `Host`, sign-in off, each mixed credential; with empty allowlists every route outside the Mail and shim lists refuses the header (parametrize over **all** mounted routes, incl. `inline`/`agent`/`open` holders and unguarded routers); Mail inbox, threads, request status and wait, members, `actors/me` and check-in work with the header alone; `/agent-bridge/token` refused; audit rule; a removal probe per refusal kind (pane match, session state, owner, loopback, direct-request, header gate).
- [ ] **Step 2–4:** Run, implement, run the whole backend suite.
- [ ] **Step 5:** Commit `feat(supervisor): identify a Supervisor by its pane on every request`.

### Task 2: What it may write and send

**Files:** `supervisor_caller.py` (`SUPERVISOR_WRITES`); `external_agent_mail.py` (broadcasts refuse a Supervisor caller); the recovery merge picks `RECOVERY_MERGE_SUPERVISOR` and an `authority_check` that re-runs `resolve_supervisor_caller(fresh=True)`. **Test:** `backend/tests/users/test_supervisor_writes_and_mail.py`

- `SUPERVISOR_WRITES: frozenset[tuple[str, str]]` (defined in S3b Task 1, filled here) = preset `end-stopped`; `PUT /agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition`; `POST /agent-teams/github-work-items/{work_item_id}/retry`; `PUT /agent-teams/presets/{preset_id}/dispatch-pause`; `POST /agent-teams/campaigns/{campaign_id}/snapshot/recompute`; the recovery merge (all with the API prefix). The team check is Task 1's; the normal user checks then run, so a Supervisor never exceeds its owner.
- Mail: the external actor routes already scope by actor and, after S2a, by `teams_acting`. Broadcasts refuse a Supervisor caller (403 `supervisor_route_not_allowed`).

- [ ] **Step 1:** Failing tests: each write allowed on an acting team, refused on a bound-but-undirected team and an unbound team; an admin's Supervisor refused on preset settings, checkpoints, users, actors; a member's Supervisor refused every write; recovery merge on a `human` team → `recovery_merge_human_policy_supervisor`; session stopped during the merge's GitHub checks → refused; Mail send, reply, inbox, threads, acknowledgements, check-in, difficulty, campaign summaries and pace work on acting teams and are refused on others; broadcasts refused; `SUPERVISOR_WRITES ⊆ ROUTE_AUTHORITY.keys()`; two removal probes (allowlist membership, team check).
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): what a Supervisor may write and send`.

---

<a id="s3c"></a>
## S3c: Supervisor reads

### Task 1: The read allowlist and two projections

**Files:** `read_authority.py` — `SUPERVISOR_READS` beside `_SHIM_READ_TARGETS`, consumed by `_scope_shim_read` (`:321`) to build `ActorReadIdentity(actor, caller.teams)` so `factory_read_visibility` (`deps.py:196-208`) caches per actor and team set; `api/v1/factory.py` (the `"filter"` reads filter to `caller.teams` before pagination and caching); `agent_teams.py` (two projections). **Test:** `backend/tests/users/test_supervisor_reads.py`

`SUPERVISOR_READS: dict[tuple[str, str], tuple[tuple[TargetKind, str], ...] | Literal["filter"]]`:
- targeted: `/agent-teams/presets/{preset_id}`, `.../activity`, `.../directors`, `.../github-scopes`, `.../terminal-revisions`, `.../supervisor` (preset); `/agent-teams/github-scopes/{scope_id}/coordination`, `.../settings`, `/factory/repositories/{scope_id}` (scope); `/agent-teams/github-work-items/{item_id}/progress`, `.../approval-requests`, `/factory/work-items/{item_id}` (work_item); `/agent-teams/campaigns/{campaign_id}/asks`, `.../pace-summary`, `/factory/campaigns/{campaign_id}/snapshot`, `.../health`, `.../bottlenecks` (campaign);
- `"filter"`: `/factory/work-items`, `/factory/campaigns`;
- new projections: `GET /agent-teams/presets/{preset_id}/supervisor-view/workspaces` (leases: item, slot, state; no tokens) and `GET /agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance` (head sha, verdict, verifier slot, time), both `admin_or_team_director` reads.
- Everything else is refused, including `/agent-bridge/*`, `/cc-bridge/*`, `/factory/audit-events`, `/users`, `/providers*`, `/factory/overview`, `/factory/metrics`.

- [ ] **Step 1:** Failing tests: a successful response for every entry on an acting team; refusal on a non-acting team; filtered lists contain only acting teams; `test_warm_admin_cache_not_served_to_supervisor`; after stop the next read is refused; refusals for the bridge token, attachment and preview routes and both terminal WebSockets.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): what a Supervisor may read`.
