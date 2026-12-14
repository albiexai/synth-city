# S4: Supervisor sessions in tmux — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S4a1, S4a2, S4b1 and S4b2 are four factory items and four PRs.

**Goal:** A user launches, stops, restarts and resumes their own Supervisor in tmux on the factory host, with exactly-once launch, proven identity, crash cleanup, Supervisor panes fenced off from the old bridges, and credentials that reach the harness only through a pane-checked helper.

**Architecture:** A `supervisor_sessions` table is the reservation and the pane binding (pane id, PID, process start time, boot id). S4a1 fences Supervisor panes from the legacy bridges and team adoption, then adds launch: one transaction stages the actor, the reservation and the team binding; only then does it spawn through the team launch path. S4a2 adds stop, restart, verified resume and a reconciler. S4b1 adds the credential endpoint (loopback + pane identity, like `/agent-teams/git-credential`) that issues the S3c grant, and runs the Mail shim in actor mode on that grant. S4b2 shows "waiting for input" and flags two Supervisors.

**Tech Stack:** FastAPI, async SQLAlchemy, tmux through the agent-tmux wrapper, Python shim scripts in `backend/mcp_shim/`, pytest.

**Spec:** design §Where the Supervisor runs (How it runs, Lifecycle guarantees), §Connecting (launch, stop, reconnect, resume), §Model account.

## Global Constraints

- See the campaign plan.
- Tests never start tmux or harnesses: `spawn_session`, `kill_session`, `read_proc_stat` and pane discovery are injected and faked. A live smoke is campaign Gate B.
- One live session per actor: partial unique index `uix_supervisor_session_active_actor(actor_id) WHERE ended_at IS NULL`.
- No token in `extra_env`, argv, the tmux environment or the first prompt. `extra_env` carries only `SYNTH_CITY_SUPERVISOR_SESSION_ID` (an integer) and `SYNTH_CITY_SUPERVISOR_CREDENTIAL_HELPER` (a path).
- Every `/supervisor-sessions` route refuses 409 `supervisor_sessions_require_signin` when sign-in is not configured.
- Stop and restart act only when the recorded PID, process start time and boot id all match (409 `supervisor_identity_unproven` otherwise).
- New test directories `backend/tests/supervisor_sessions/` and `backend/tests/mcp_shim/` each get `__init__.py` and a `conftest.py` with the `db` fixture from `tests/agent_teams/conftest.py:16`.

## Review Focus

1. Two tabs press Launch at once with different request keys: one session; the other gets 409 `supervisor_session_active`. (S4a1 Task 3.)
2. The controller restarts while a Supervisor runs: the session is re-verified before any attach or grant; a pane that died meanwhile becomes `lost`. (S4a2 Task 2.)
3. A credential request from a builder's pane on the same account: refused `supervisor_pane_not_bound`. (S4b1 Task 1.)
4. An old interactive bridge connection tries to reach a Supervisor pane: refused `supervisor_pane_fenced`. (S4a1 Task 1.)
5. Resume after a stop where the harness record is missing: refused `supervisor_resume_unverified`; never "latest". (S4a2 Task 1.)

---

## S4a1: Pane fence, schema, spawner, checkout, launch

### Task 1: Schema and the pane fence (before launch exists)

**Files:**
- Modify: `models/database.py` — `SupervisorSession` (table `supervisor_sessions`): `id`, `request_key` (String(36), unique), `actor_id` FK `mail_external_actors.id`, `owner_user_id` FK `factory_users.id`, `preset_id`, `scope_id` FK `team_github_scopes.id`, `provider`, `model`, `effort`, `state` (`reserved|running|stopping|stopped|lost|failed`), `tmux_session`, `pane_id`, `pane_pid`, `pane_proc_start`, `boot_id`, `checkout_path`, `harness_session_id`, `launch_mode` (`plain|resume`), `waiting_input_reason`, `waiting_input_since`, `verified_at`, `created_at`, `started_at`, `ended_at`, `end_reason`; the partial unique index; compat migrations
- Create: `backend/app/services/supervisor_sessions/__init__.py`, `store.py`
- Modify: `agent_bridge/discovery.py:108-150`; agent-bridge and cc-bridge token, WebSocket, preview, attachment (ticket, upload, list, paste, delete) and session-delete routes (`agent_bridge/router.py`, incl. `:586-591`; `cc_bridge/router.py`); team launch reuse/adopt (`agent_team_service.py:1181-1207, 1794-1813`)
- Test: `backend/tests/supervisor_sessions/test_pane_fence.py`, extend `tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- `async def supervisor_pane(db, *, pane_pid: int | None, pane_proc_start: str | None, tmux_session: str | None) -> int | None` — the active session id whose pane matches, or which owns a tmux session named `synth-supervisor-*` (covers the window before the pane is recorded).
- The bridge routes refuse 403 `supervisor_pane_fenced` for such panes, except for the emergency key; discovery marks them `supervisor: true`; team reuse/adopt skips them.

- [ ] **Step 1:** Failing tests: two active rows for one actor violate the index, `ended_at` frees it; each bridge route refuses a Supervisor pane and allows the emergency key; a pane in a `synth-supervisor-*` session with no row yet is refused; team adoption skips it; ordinary team panes unchanged.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): fence Supervisor panes from the bridges`.

### Task 2: Spawner and checkout

**Files:**
- Modify: `backend/app/services/agent_bridge/spawn.py:108-248` — `spawn_session(..., session_name: str | None = None)`: when given, it replaces `_session_name_for(directory)` (`:125`), validated `^[a-z0-9-]{1,64}$`; the return dict gains `pane_id` (the `-P -F` format already prints `#{pane_id}`)
- Modify: `backend/app/services/github_workspace_service.py` — `async def prepare_supervisor_checkout(self, scope: TeamGithubScope, actor_id: int) -> Path`: a worktree at `<workspace root>/supervisors/<actor_id>` from the scope's clone, branch `supervisor/<actor_id>`, configured like `configure_dispatch_worktree` but **without** the per-lease credential helper; on reuse, verify its remote and repository match the scope, else 409 `supervisor_checkout_mismatch`
- Test: extend the spawn tests (`tests/agent_bridge/`), `backend/tests/supervisor_sessions/test_checkout.py`

- [ ] **Step 1–4:** Tests: custom session name used and validated; `pane_id` returned; existing callers unchanged; checkout created without a credential helper; reuse verified; mismatch refused. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): named spawns and Supervisor checkouts`.

### Task 3: Launch exactly once

**Files:**
- Create: `backend/app/services/supervisor_sessions/service.py`; `backend/app/api/v1/supervisor_sessions.py` (mounted at `/supervisor-sessions` with `ROUTE_GUARD`)
- Modify: `external_agent_mail_service.py` — `async def stage_owned_actor(self, db, *, owner_user_id: int) -> MailExternalActor` (non-committing; a random token that is discarded, never returned or logged)
- Modify: `route_authority.py`, `read_authority.py`
- Test: `backend/tests/supervisor_sessions/test_launch.py`

**Interfaces:**
- Request `SupervisorLaunch`: `request_key: UUID`; `preset_id: int`; `scope_id: int` (must belong to the preset); `provider: Literal["claude-code", "codex-cli"]`; `model: str | None`; `effort: str | None`; `confirm_external_stopped: bool = False`. Platform settings (subscription or Bedrock) come from the factory's provider configuration, as for team slots.
- `Spawner` Protocol wrapping `spawn_session` and `kill_session`.
- `async def launch(db, principal: Principal, request: SupervisorLaunch, *, spawner: Spawner) -> SupervisorSessionView`:
  1. The user directs `preset_id` (`not_team_director`).
  2. The actor: the user's owned actor bound to the preset, else their owned actor bound to another team they direct, else `stage_owned_actor`. Never a browser actor.
  3. Refuse 409 `external_supervisor_recent` if the actor checked in within its grace period and `confirm_external_stopped` is false; 409 `managed_run_active` if a `ManagedSupervisorRun` with `ended_at IS NULL` exists for the actor; 409 `team_has_other_supervisor` if the preset is bound to a different actor.
  4. **One transaction:** the actor (if new), the `reserved` row, and the team binding via `apply_binding` (S1a). Commit. A replayed `request_key` returns the existing session if owner, actor, scope, provider, model and effort match, else 409 `request_key_conflict`; another active session → 409 `supervisor_session_active`.
  5. `prepare_supervisor_checkout`; Claude Code gets a generated `harness_session_id = str(uuid4())` as `SpawnCommandOptions.session_id` (becomes `--session-id`, `providers/claude_code.py:79-80`); Codex's first prompt carries the nonce `synth-supervisor-<session id>` and `harness_session_id` stays NULL; spawn with `session_name=f"synth-supervisor-{actor_id}"` and the two `extra_env` values.
  6. Record `pane_id`, `pane_pid`, `pane_proc_start` (`read_proc_stat`), `boot_id` (`/proc/sys/kernel/random/boot_id`), `state="running"`, `verified_at`. A spawn failure sets `failed`, `ended_at`, `end_reason`; never retried.
- Routes: `POST /supervisor-sessions` (`Authority("any_user")`; the service checks); `GET /supervisor-sessions` (`user`: own sessions, admins all); `GET /supervisor-sessions/{session_id}` (owner and admins; S5 adds watchers). Audit `supervisor_session.launch` (actor, owner, provider, model; never the prompt).

- [ ] **Step 1:** Failing tests: creates an owned actor, binding and session in one commit; replay returns the same session (spawner called once); replay with a different spec → `request_key_conflict`; concurrent launches → one wins; each 409 refusal; non-Director refused; spawn failure frees the actor; user removed between reservation and spawn → nothing launched or stopped by the S4a2 handler; no token-like value in the spawner's arguments; removal probes for the active-session and external-recent refusals.
- [ ] **Step 2–4:** `pytest tests/supervisor_sessions -v` FAIL, implement, PASS.
- [ ] **Step 5:** Commit `feat(supervisor): launch a Supervisor exactly once`.

---

## S4a2: Stop, restart, resume, reconcile

### Task 1: Stop, restart and verified resume

**Files:** `supervisor_sessions/service.py`; `api/v1/supervisor_sessions.py` — `POST /{session_id}/stop`, `POST /{session_id}/restart` (body `{"mode": "resume" | "plain"}`). **Test:** `backend/tests/supervisor_sessions/test_stop_restart.py`

- Owner only (`supervisor_session_not_owner`, 403); the emergency key may stop (audited `break_glass`).
- **Stop:** `stopping`; verify PID, start time and boot id, else 409 `supervisor_identity_unproven` with state unchanged; `kill_session`; `stopped` only when it returns `killed=True` and the pane is gone (else stays `stopping`); in the same transaction `revoke_grants(binding_key=f"supervisor-session:{id}")` and queue `RevocationEvent("supervisor_stopped", actor_id=…, binding_key=…)`.
- **Restart:** stop, then launch a new session with a new request key and the same actor, scope and provider.
- **Resume:** Claude Code only with the recorded `harness_session_id` and only if `<agent home>/.claude/projects/<checkout key>/<id>.jsonl` exists → `--resume <id>`. Codex only with a persisted `harness_session_id`: on first resume, find the rollout containing the nonce with the rollout reader in `agent_activity_service.py:278-323`, require exactly one, persist its session id; then `codex resume <id>` (`providers/codex_cli.py:125-132`). Otherwise 409 `supervisor_resume_unverified`. Never `--continue`, `--last` or `use_last`. File access through an injected `HarnessRecords` reader.
- **User removed:** a revocation handler stops every running session the user owns through the stop above; unprovable identity → `lost` plus an operations finding `supervisor_stop_unproven`.

- [ ] **Step 1–4:** Tests: stop; stop with PID reuse refused; `killed=False` stays `stopping`; stop revokes grants in the same transaction; restart; resume with and without a record; Codex zero or two matches → 409; non-owner refused; emergency-key stop; `test_removed_user_supervisor_stopped`. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): stop, restart and verified resume`.

### Task 2: The reconciler

**Files:** `supervisor_sessions/reconcile.py` — `async def reconcile_all(db, *, probe: PaneProbe, now: datetime) -> dict[str, int]`; `app/main.py` lifespan — once at startup before serving, then every 30 s. **Test:** `backend/tests/supervisor_sessions/test_reconcile.py`

- `running`, identity matches → `verified_at = now`. Mismatch or pane gone → `lost`, `ended_at`, `end_reason="pane_lost"`, revoke grants, queue `supervisor_stopped`, audit.
- `reserved` older than 60 s: a tmux session `synth-supervisor-<actor_id>` exists → `lost` with `end_reason="launch_incomplete_orphan_pane"` and an operations finding (never killed without proof); else `failed`, `ended_at`.
- `stopping` → retry the stop's checks.
- Never kills what it cannot prove; never touches team panes.

- [ ] **Step 1–4:** A test per rule, plus a row from a previous boot id becoming `lost` at startup. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): reconcile Supervisor sessions after restarts and crashes`.

---

## S4b1: Credentials, Mail and API through the grant

### Task 1: The credential endpoint and helper

**Files:** `api/v1/supervisor_sessions.py` — `POST /supervisor-sessions/credentials` (`Authority("agent", reason="Loopback and pane identity, like git-credential.", inline=True)`); create `backend/mcp_shim/supervisor_credential_helper.py`; register the grant binding validator. **Tests:** `backend/tests/supervisor_sessions/test_credentials.py`, `backend/tests/mcp_shim/test_credential_helper.py`

- In order (as `agent_teams.py:1023-1210`): `_is_loopback_request` else 403 `loopback_required`; `resolve_request_pane_detailed(request, max_parent_walk=16)` else 403 `pane_unresolved`; the pane's PID and start time match a `running` session else 403 `supervisor_pane_not_bound`; `issue_grant(db, actor_id, f"supervisor-session:{id}")`. Response `{"grant", "expires_at"}`, `Cache-Control: no-store`.
- Validator `"supervisor-session:"`: the session is `running` and, **at resolve time**, its recorded PID's `/proc` start time and the boot id still match.
- The helper reads `SYNTH_CITY_URL` (set by agent-tmux), takes no secret arguments, and prints one JSON line `{"grant", "expires_at"}` for its caller only.

- [ ] **Step 1–4:** Tests: loopback refused; unresolved pane refused; a team member's pane refused; a stopped session's pane refused; happy path; the validator fails after the pane's process changes; the helper prints only the JSON line. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): a pane-checked credential helper`.

### Task 2: Actor mode in the Mail shim, and an API tool

**Files:** `backend/mcp_shim/agent_mail_server.py` (`:140-165`, `:225-239`, `:298-354`); create `backend/mcp_shim/supervisor_api.py`; the S4a1 launch installs the Mail MCP for the provider as for team members (`agent_mail_install_service`) with the helper variable instead of a token. **Tests:** `backend/tests/mcp_shim/test_agent_mail_server_grant.py`

- When `SYNTH_CITY_SUPERVISOR_CREDENTIAL_HELPER` is set the shim runs in **actor mode**: it never registers a Mail session or slot; it uses the external-actor tools; it gets the grant from the helper (cached until 60 s before expiry; one refetch on 401) and sends it for `agent-mail`, `agent-teams` and `external/agent-mail` calls only (never `agent-bridge`); check-ins go through the grant and are tagged as grant check-ins; `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` is ignored; the grant is redacted from every error and log line.
- `supervisor_api.py <METHOD> <path> [--json <file>]` calls `/api/v1/...` with the grant; refuses other paths.

- [ ] **Step 1–4:** Tests: no session registration in actor mode; a Mail send works and is scoped; the environment token is ignored; refresh before expiry and once on 401; no bridge calls carry the grant; an HTTP error path never contains the token; the API tool refuses a path outside `/api/v1/`. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): Mail and API calls through the grant`.

---

## S4b2: Waiting for input; two Supervisors

### Task 1

**Files:** `agent_activity_service.py:62-108, 168` — run `recognize_native_input_wait` on running Supervisor panes (identity checked before and after capture, as `_capture_native_input_wait` does) and store `waiting_input_reason` / `waiting_input_since` on the session; never send keys. `agent_team_supervisor_service.py:222` (`supervisor_checkin`) — an actor-token (not grant) check-in for an actor with a running managed session raises an operations finding `two_supervisors`, once per session. `GET /supervisor-sessions/{id}` returns `waiting_input: {"reason", "since"} | None`. **Test:** `backend/tests/supervisor_sessions/test_waiting_and_overlap.py`

- [ ] **Step 1–4:** Tests: a Claude Code question screen → `question`; cleared screen clears it; no `send-keys` call ever; an actor-token check-in during a managed run → one finding; a grant check-in → none. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): show when a Supervisor waits, and flag two Supervisors`.
