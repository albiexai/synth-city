# S4: Supervisor sessions in tmux — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S4a and S4b are two factory items and two PRs.

**Goal:** A user launches, stops, restarts and resumes their own Supervisor in tmux on the factory host, with exactly-once launch, proven identity, crash cleanup, and credentials that reach the harness only through a pane-checked helper.

**Architecture:** A `supervisor_sessions` table is the reservation and the pane binding (pane id, PID, process start time, boot id). Launch commits the reservation, then spawns through the team launch path (`spawn_session`, provider launch contracts, plain-then-resume). A reconciler re-verifies every session at startup and every 30 s. S4b adds the credential endpoint the harness reaches through a helper (loopback + pane identity, like `/agent-teams/git-credential`), which issues the S3c grant; the Mail shim and a small API CLI use that grant instead of an environment token.

**Tech Stack:** FastAPI, async SQLAlchemy, tmux through the agent-tmux wrapper, Python shim scripts in `backend/mcp_shim/`, pytest.

**Spec:** design §Where the Supervisor runs (How it runs, Lifecycle guarantees), §Connecting (launch, stop, reconnect, resume), §Model account; #1943's L1, L2, L4 as restated in the design.

## Global Constraints

- See the campaign plan.
- Tests never start tmux or harnesses: `spawn_session`, `kill_session`, `read_proc_stat` and pane discovery are injected and faked, as in the existing team-launch tests. A live smoke is campaign Gate B.
- One live session per actor: a partial unique index `uix_supervisor_session_active_actor(actor_id) WHERE ended_at IS NULL`.
- Never pass a token in `extra_env`, argv, the tmux environment, or the first prompt. `extra_env` carries only `SYNTH_CITY_SUPERVISOR_SESSION_ID` (an integer, not a secret) and the helper path.
- Stop and restart act only when the recorded PID, process start time and boot id all match (`supervisor_identity_unproven`, 409, otherwise).

## Review Focus

1. Two browser tabs press Launch at once with different request keys: one session, the other gets 409 `supervisor_session_active`. (S4a Task 2.)
2. The controller restarts while a Supervisor runs: the session stays `running`, re-verified before any attach or grant; a pane that died meanwhile becomes `lost`. (S4a Task 4.)
3. A credential request from a builder's pane (same agent account): refused `supervisor_pane_not_bound`. (S4b Task 1.)
4. An external Supervisor for the same actor checks in while the managed one runs: an operations finding `two_supervisors`, nothing stopped. (S4b Task 3.)
5. Resume after a stop where the harness session record is missing: refused `supervisor_resume_unverified`, with a plain launch offered; never "latest". (S4a Task 3.)

## Revision 2026-12-14 (after an independent review). This section wins over the task text below.

**Splits.** S4a1 = Tasks 1–2; S4a2 = Tasks 3–4; S4b1 = S4b Tasks 1–2; S4b2 = S4b Task 3.

**Spawner (S4a1).** Add `backend/app/services/agent_bridge/spawn.py` to the files:
- `spawn_session(..., session_name: str | None = None)`: when given, it replaces `_session_name_for(directory)` (`spawn.py:125`); validate `^[a-z0-9-]{1,64}$`.
- The `tmux new-session -P -F` format already prints `#{pane_id}`; return it as `pane_id`.
- Claude Code: the launch generates `harness_session_id = str(uuid4())` and passes it as `SpawnCommandOptions.session_id` (becomes `--session-id`, `providers/claude_code.py:79-80`). Codex: `harness_session_id` stays NULL until the resume lookup finds the nonce.
- Process start time and boot id are read by the service after spawn (`read_proc_stat(pane_pid)`), not by `spawn_session`.

**Launch binds the team (S4a1).** After the reservation and before spawn, if `preset_id` has no Supervisor, launch binds the actor to it through `_apply_binding` (S1a revision; owner check passes because the launcher directs the team). If the team is bound to a different actor, launch refuses `team_has_other_supervisor` (409); the owner rebinds explicitly first.

**New actors (S4a1).** Create through `ExternalAgentMailService.create_actor` with a random token that is discarded (never returned or logged), `owner_user_id` set, `was_bound_as_supervisor=False` until the bind.

**Runner coexistence (S4a1).** Launch refuses `managed_run_active` (409) if a `ManagedSupervisorRun` with `ended_at IS NULL` exists for the actor.

**Sign-in (S4a1).** All `/supervisor-sessions` routes refuse `supervisor_sessions_require_signin` (409) when sign-in is not configured.

**User removed (S4a2).** Register a revocation handler: `user_removed` stops every running session the user owns through the identity-checked stop; a stop that cannot prove identity marks the session `lost` and raises an operations finding (`supervisor_stop_unproven`). Test: `test_removed_user_supervisor_stopped`.

**Live binding (S4b1).** Register the `resolve_grant` binding check described in the S3 plan's revision.

**Mail shim (S4b1).** Send the grant only for `agent-mail`, `agent-teams` and `external/agent-mail` calls — **not** `agent-bridge` (the matrix gives a Supervisor no bridge access). On a 401 the shim refetches the grant once.

**Test layout.** New directories `backend/tests/supervisor_sessions/` and `backend/tests/mcp_shim/` each need `__init__.py` and a `conftest.py` with the `db` fixture from `tests/agent_teams/conftest.py:16`.

## Revision 2 — 2026-12-14 (second review). Wins over revision 1 and the task text.

**Pane fence first (S4a1, before launch exists).** `async def supervisor_pane(pane_pid: int, pane_proc_start: str) -> int | None` (active session id) in `supervisor_sessions/store.py`, used by: agent-bridge and cc-bridge discovery (`agent_bridge/discovery.py:108-150`) to mark Supervisor panes; ticket issue, both WebSockets, preview, attachment ticket/upload/list/paste/delete, and session delete (`agent_bridge/router.py:586-591`, cc-bridge equivalents) to refuse them with 403 `supervisor_pane_fenced` except for the emergency key; team launch reuse/adopt (`agent_team_service.py:1181-1207, 1794-1813`) to skip them. Also refuse tmux session names starting `synth-supervisor-` in those routes (covers the window before the pane is recorded). Tests for each route; a test that an existing interactive legacy client cannot `switch-client` to a Supervisor session is out of scope for unit tests and is a Gate B live check.

**Atomic launch (S4a1).** Replace `create_actor` (commits, no owner) with a non-committing `ExternalAgentMailService.stage_owned_actor(db, *, owner_user_id) -> MailExternalActor` (random discarded token). One transaction stages the actor (if new), the reservation and the team binding (`_apply_binding`), then commits; only then spawn. A replayed `request_key` must match owner, actor, scope, provider, model and effort, else 409 `request_key_conflict`. Failed reservations set `ended_at`.

**Scope and provider (S4a1).** The request names `scope_id` (must belong to `preset_id`; a preset can have several scopes, `models/database.py:274-285`), not only `preset_id`. Provider platform settings (subscription or Bedrock) come from the factory's provider configuration, as for team slots; the request cannot override them. The checkout moves into S4a1; on reuse, verify the worktree's remote and repository match the scope, else 409 `supervisor_checkout_mismatch`.

**Reconcile intermediate states (S4a2).** `reserved` older than 60 s: if a tmux session named `synth-supervisor-<actor_id>` exists → `lost` with `end_reason="launch_incomplete_orphan_pane"` and an operations finding to the owner (never killed without proof); else `failed`, `ended_at` set. `stopping`: `kill_session` must return `killed=True` (`agent_bridge/spawn.py:249-264`) **and** the pane must be gone before `stopped`; otherwise stay `stopping` and retry on the next pass. Test: user removed during launch → the launch commits nothing or is stopped by the handler.

**Codex resume (S4a2).** Find the rollout with the nonce using `agent_activity_service.py:278-323`'s rollout reader, persist the exact rollout session id as `harness_session_id` on first discovery, and resume with `codex resume <id>` (`providers/codex_cli.py:125-132`) only for that id.

**Shim contract (S4b1).** In grant mode the shim runs in **actor mode**: it does not register a Mail session or slot (`mcp_shim/agent_mail_server.py:298-354`), uses the external-actor tools, and sends check-ins through the grant (replacing the separate bearer request at `:225-239`). The helper prints one JSON line `{"grant": ..., "expires_at": ...}` read only by the shim or CLI; the shim redacts the grant from every error message and log line (test: an HTTP error path never contains the token). Check-ins through a grant are tagged so S4b2's overlap detection can tell grant check-ins from actor-token check-ins.

**Fixtures.** `issue_session` takes a session factory (`tests/users/test_user_sessions.py:67-72`); use the `read_client` fixture (`tests/users/test_read_authority.py:220-224`) for signed-in grant tests rather than `supervisor_client`.

---

## S4a: Sessions, launch, stop, resume, reconcile

### Task 1: Schema

**Files:**
- Modify: `backend/app/models/database.py` — `SupervisorSession` (table `supervisor_sessions`): `id`, `request_key` (String(36), unique), `actor_id` FK `mail_external_actors.id`, `owner_user_id` FK `factory_users.id`, `preset_id` FK `agent_team_presets.id` (the scope whose repository is checked out), `provider`, `model`, `effort`, `state` (`reserved|running|stopping|stopped|lost|failed`), `tmux_session`, `pane_id`, `pane_pid`, `pane_proc_start`, `boot_id`, `checkout_path`, `harness_session_id`, `launch_mode` (`plain|resume`), `verified_at`, `created_at`, `started_at`, `ended_at`, `end_reason`; the partial unique index above.
- Test: `backend/tests/test_sqlite_compat_migrations.py`, `backend/tests/supervisor_sessions/test_store.py`

- [ ] **Step 1–4:** Test that two active rows for one actor violate the index and that `ended_at` frees it; run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a table for Supervisor sessions`.

### Task 2: Launch exactly once

**Files:**
- Create: `backend/app/services/supervisor_sessions/__init__.py`, `store.py`, `service.py`
- Create: `backend/app/api/v1/supervisor_sessions.py` (mounted at `/supervisor-sessions` with `ROUTE_GUARD`)
- Modify: `route_authority.py`, `read_authority.py`
- Test: `backend/tests/supervisor_sessions/test_launch.py`

**Interfaces:**
- Request `SupervisorLaunch`: `request_key: UUID`; `preset_id: int`; `provider: Literal["claude-code", "codex-cli"]`; `model: str | None`; `effort: str | None`; `confirm_external_stopped: bool = False`.
- `async def launch(db, principal: Principal, request: SupervisorLaunch, *, spawner: Spawner) -> SupervisorSessionView`
  1. The user must be a Director of `preset_id` (`not_team_director`).
  2. The actor is the user's own Supervisor actor: the one owned by the user and bound to `preset_id`, else the user's owned actor bound to any team they direct, else a new actor created with `owner_user_id` = user (key `supervisor-user-<user_id>`). Never a browser actor.
  3. **L1:** if the actor checked in within its grace period (`agent_team_supervisor_service` check-in time) and `confirm_external_stopped` is false → 409 `external_supervisor_recent`.
  4. Reserve: one `INSERT` with `state="reserved"`, committed. A replayed `request_key` returns the existing session; an active session for the actor → 409 `supervisor_session_active`.
  5. Prepare the checkout (Task 3), build `SpawnCommandOptions` with the provider contract (`providers/claude_code.py:63-108`, `providers/codex_cli.py:86-136`; Bedrock through `platform_env.py`), call `spawner.spawn(provider, options, extra_env={"SYNTH_CITY_SUPERVISOR_SESSION_ID": str(id), "SYNTH_CITY_SUPERVISOR_CREDENTIAL_HELPER": <helper path>})` with session name `synth-supervisor-<actor_id>`.
  6. Record `pane_id`, `pane_pid`, `pane_proc_start` (`read_proc_stat`), `boot_id` (`/proc/sys/kernel/random/boot_id`), `harness_session_id`, `state="running"`, `verified_at`. A spawn failure sets `failed`, `ended_at`, `end_reason`; never retries.
- `Spawner` is a Protocol wrapping `spawn_session` / `kill_session` so tests fake it.
- Routes: `POST /supervisor-sessions` (`Authority("any_user")`, service checks); `GET /supervisor-sessions` (read `user`: own sessions; admins all); `GET /supervisor-sessions/{session_id}` (owner, admins, and Directors who may watch per the design; S5 refines watch).
- Audit `source="supervisor_session.launch"` with actor, owner, provider, model; never the prompt.

- [ ] **Step 1: Failing tests:** `test_launch_creates_owned_actor_and_session`; `test_replayed_request_key_returns_same_session` (spawner called once); `test_concurrent_launch_one_wins` (two tasks, different keys → one 200, one 409); `test_external_recent_refused_without_confirmation`; `test_non_director_refused`; `test_spawn_failure_marks_failed_and_frees_actor`; `test_no_token_in_extra_env_or_argv` (inspect the fake spawner's arguments for any value matching a grant/actor token pattern); removal probes for the active-session and L1 refusals.
- [ ] **Step 2–4:** Run `pytest tests/supervisor_sessions -v`, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): launch a Supervisor exactly once`.

### Task 3: Checkout, stop, restart and resume

**Files:**
- Modify: `backend/app/services/supervisor_sessions/service.py`
- Modify: `backend/app/services/github_workspace_service.py` — `async def prepare_supervisor_checkout(self, scope: TeamGithubScope, actor_id: int) -> Path`: a worktree at `<workspace root>/supervisors/<actor_id>` from the scope's clone, on a local branch `supervisor/<actor_id>`, **without** the per-lease credential helper (`configure_dispatch_worktree` minus `_credential_helper_command`); reused if present
- Modify: `api/v1/supervisor_sessions.py` — `POST /{session_id}/stop`, `POST /{session_id}/restart` (body `{"mode": "resume" | "plain"}`)
- Test: `backend/tests/supervisor_sessions/test_stop_restart.py`

Rules:
- Owner only (`supervisor_session_not_owner`, 403); the emergency key may stop (audited `break_glass`).
- **Stop:** state `stopping`; verify PID, start time and boot id; `kill_session(tmux_session)`; state `stopped`, `ended_at`; queue `RevocationEvent("supervisor_stopped", actor_id=…)` with `binding_key=f"supervisor-session:{id}"` (S3c revokes the grant; S5 closes terminals). Identity mismatch → 409 `supervisor_identity_unproven`, nothing killed, state unchanged.
- **Restart:** stop, then launch a new session with a new request key and the same actor, preset and provider.
- **Resume (L2):** Claude Code: `launch_mode="resume"` with the recorded `harness_session_id` only if `<agent home>/.claude/projects/<checkout key>/<id>.jsonl` exists; Codex: only if exactly one rollout under `<agent home>/.codex/sessions/` contains the nonce `synth-supervisor-<session id>` that the plain launch put in the first prompt. Otherwise 409 `supervisor_resume_unverified`. Never `--continue`, `--last` or `use_last`. File checks go through an injected `HarnessRecords` reader.

- [ ] **Step 1: Failing tests:** stop happy path; stop with PID reuse (start time differs) refused; stop raises the revocation event; restart gives a new session and the old is `stopped`; resume with a record → `--resume <id>` in the spawn options; resume without → 409; Codex nonce zero or two matches → 409; non-owner refused; emergency-key stop allowed.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): stop, restart and verified resume`.

### Task 4: The reconciler

**Files:**
- Create: `backend/app/services/supervisor_sessions/reconcile.py` — `async def reconcile_all(db, *, probe: PaneProbe, now: datetime) -> dict[str, int]`
- Modify: `backend/app/main.py` lifespan — run once at startup (before the API serves attach or credential routes for Supervisor sessions; set `verified_at`) and every 30 s
- Test: `backend/tests/supervisor_sessions/test_reconcile.py`

Rules:
- `running` and the pane's PID, start time and boot id match → `verified_at = now`.
- `running` and any mismatch or the pane gone → `lost`, `ended_at`, `end_reason="pane_lost"`, queue `supervisor_stopped`; audit.
- `reserved` older than 60 s with no pane → `failed`, `end_reason="launch_incomplete"`; audit.
- `stopping` older than 60 s → re-run the stop's identity check.
- Every Supervisor-session read used for an attach or credential requires `verified_at` within 60 s (`supervisor_session_unverified`, 409).
- Never kills anything it cannot prove; never touches team panes.

- [ ] **Step 1–4:** Tests for each rule and for "startup before serve" (a session row from a previous boot id becomes `lost`); run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): reconcile Supervisor sessions after restarts and crashes`.

---

## S4b: Credentials, Mail, waiting for input, two Supervisors

### Task 1: The credential endpoint and helper

**Files:**
- Modify: `backend/app/api/v1/supervisor_sessions.py` — `POST /supervisor-sessions/credentials` (`Authority("agent", reason="Loopback and pane identity, like git-credential.", inline=True)`)
- Create: `backend/mcp_shim/supervisor_credential_helper.py`
- Test: `backend/tests/supervisor_sessions/test_credentials.py`, `backend/tests/supervisor_sessions/test_credential_helper.py`

Rules, in order (mirroring `agent_teams.py:1023-1210`): `_is_loopback_request` else 403 `loopback_required`; `resolve_request_pane_detailed(request, max_parent_walk=16)` else 403 `pane_unresolved`; the resolved pane PID and start time must match a `running`, verified `SupervisorSession` else 403 `supervisor_pane_not_bound`; then `issue_grant(db, actor_id, f"supervisor-session:{id}")`. Response `{"grant": <token>, "expires_at": <iso>}` with `Cache-Control: no-store`.

The helper prints the grant to stdout for its caller and nothing else; it takes the controller URL from `SYNTH_CITY_URL` (set by agent-tmux) and has no arguments that carry secrets.

- [ ] **Step 1–4:** Tests: loopback refused; unresolved pane refused; a team member's pane refused; a stopped session's pane refused; happy path issues a grant bound to the session; the helper prints only the token (fake HTTP). Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a pane-checked credential helper for Supervisor sessions`.

### Task 2: Mail and API through the grant

**Files:**
- Modify: `backend/app/api/v1/external_agent_mail.py:69` (`external_actor` dependency) — accept `X-Synth-City-Supervisor-Grant` as the actor's identity (`resolve_grant` → `actor_id`); a request with both a grant and a bearer actor token is refused `supervisor_grant_mixed_credentials`
- Modify: `backend/mcp_shim/agent_mail_server.py:140-165` — when `SYNTH_CITY_SUPERVISOR_CREDENTIAL_HELPER` is set, obtain the grant by running the helper (cached until 60 s before expiry) and send it in the grant header for `agent-mail`, `agent-teams`, `agent-bridge` and `external/agent-mail` calls; `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` is ignored in that mode
- Create: `backend/mcp_shim/supervisor_api.py` — `python3 -I supervisor_api.py <METHOD> <path> [--json <file>]`: calls the controller with the grant; for the Supervisor's own API use (the grant routes from S3c)
- Modify: Supervisor launch (S4a Task 2) installs the Mail MCP for the provider the same way team members get it (`agent_mail_install_service`), with the helper variable instead of a token
- Test: `backend/tests/agent_mail/test_external_api.py` (extend), `backend/tests/mcp_shim/test_agent_mail_server_grant.py`

- [ ] **Step 1–4:** Tests: Mail send with a grant works and is scoped by `lock_actor_send_scope`; mixed credentials refused; the shim never reads the environment token in helper mode; the shim refreshes an expiring grant; `supervisor_api.py` refuses a path outside `/api/v1/`. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): Mail and API calls through the grant`.

### Task 3: Waiting for input and two Supervisors

**Files:**
- Modify: `backend/app/services/agent_activity_service.py:62-108, 168` — run `recognize_native_input_wait` on running Supervisor panes (identity checked before and after capture, as `_capture_native_input_wait` does); store `waiting_input_reason` and `waiting_input_started_at` on `SupervisorSession` (two new columns); never send keys
- Modify: `backend/app/services/agent_team_supervisor_service.py:222` (`supervisor_checkin`) — a check-in through an actor token (not a grant) for an actor with a running managed session raises an operations finding `two_supervisors` (deduplicated per session)
- Modify: `GET /supervisor-sessions/{id}` — `waiting_input: {"reason", "since"} | None`
- Test: `backend/tests/supervisor_sessions/test_waiting_and_overlap.py`

- [ ] **Step 1–4:** Tests: a captured Claude Code question screen → `waiting_input.reason == "question"`; a cleared screen clears it; no `send-keys` call is ever made (fake runner asserts); an actor-token check-in during a managed run → one finding; a grant check-in → none. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): show when a Supervisor waits for its owner, and flag two Supervisors`.
