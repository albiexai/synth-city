# S4: Supervisor sessions in tmux — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. S4a, S4b and S4c are three factory items and three PRs.

**Goal:** A user launches, stops, restarts and resumes their own Supervisor in tmux on the factory host, with one live session per actor, proven identity, crash cleanup, Supervisor panes fenced off from the old bridges, and Mail and API calls identified by the pane (no token).

**Architecture:** A `supervisor_sessions` table is the reservation and the pane record (pane id, PID, process start time, boot id); a partial unique index allows one live session per actor. S4a fences `synth-supervisor-*` tmux sessions from the legacy bridges and team adoption, then adds launch: one transaction stages the actor, the session row and the team binding; then it spawns through the team launch path. S4b adds stop, restart, verified resume and a reconciler. S4c runs the Mail shim in actor mode (it sends the session id; S3b checks the pane), adds an API tool, shows "waiting for input" and flags two Supervisors.

**Tech Stack:** FastAPI, async SQLAlchemy, tmux through the agent-tmux wrapper, Python shim scripts in `backend/mcp_shim/`, pytest.

**Spec:** design §Where the Supervisor runs (How it runs, Lifecycle guarantees), §Connecting (launch, stop, reconnect, resume), §Model account, decision 14.

## Global Constraints

- See the campaign plan.
- Tests never start tmux or harnesses: `spawn_session`, `kill_session`, `read_proc_stat` and pane discovery are injected and faked. A live smoke is campaign Gate B.
- One live session per actor: partial unique index `uix_supervisor_session_active_actor(actor_id) WHERE ended_at IS NULL`. A second launch is refused, never retried.
- No credential in `extra_env`, argv, the tmux environment or the first prompt. `extra_env` carries only `SYNTH_CITY_SUPERVISOR_SESSION_ID` (an integer, not a secret).
- Every `/supervisor-sessions` route refuses 409 `supervisor_sessions_require_signin` when sign-in is not configured.
- Stop and restart act only when the recorded PID, process start time and boot id all match (409 `supervisor_identity_unproven` otherwise).
- New test directories `backend/tests/supervisor_sessions/` and `backend/tests/mcp_shim/` each get `__init__.py` and a `conftest.py` with the `db` fixture from `tests/agent_teams/conftest.py:16`.
- The runner's `managed_supervisor_runs` table is left alone (it belongs to the 5.0 sandboxed runner).

## Review Focus

1. Two tabs press Launch at once: one session; the other gets 409 `supervisor_session_active`. (S4a Task 3.)
2. The controller restarts while a Supervisor runs: the session is re-verified before anything uses it; a pane that died meanwhile becomes `lost`. (S4b Task 2.)
3. An old interactive bridge connection tries to reach a Supervisor pane: refused `supervisor_pane_fenced`. (S4a Task 1.)
4. Resume where the harness record is missing: refused `supervisor_resume_unverified`; never "latest". (S4b Task 1.)
5. The Mail shim in a Supervisor pane with an old actor token in its environment: the token is ignored. (S4c Task 1.)

---

## S4a: Pane fence, schema, spawner, checkout, launch

### Task 1: Schema and the pane fence (before launch exists)

**Files:**
- Modify: `models/database.py` — `SupervisorSession` (table `supervisor_sessions`): `id`, `actor_id` FK `mail_external_actors.id`, `owner_user_id` FK `factory_users.id`, `preset_id`, `scope_id` FK `team_github_scopes.id`, `provider`, `model`, `effort`, `state` (`starting|running|stopping|stopped|lost|failed`), `tmux_session`, `pane_id`, `pane_pid`, `pane_proc_start`, `boot_id`, `checkout_path`, `harness_session_id`, `launch_mode` (`plain|resume`), `waiting_input_reason`, `waiting_input_since`, `verified_at`, `created_at`, `started_at`, `ended_at`, `end_reason`; the partial unique index; `AgentTeamPreset.supervisor_checkin_via` (`token|pane`, default `token`; S3b sets `pane`); compat migrations
- Create: `backend/app/services/supervisor_sessions/__init__.py`, `store.py`
- Modify: one dependency `refuse_supervisor_pane` on the agent-bridge and cc-bridge routers and both terminal WebSockets: it **resolves the target through tmux** (`display-message -p -t <target> '#{session_name}'` through the agent-tmux wrapper), because tmux accepts unique prefixes, globs and `$`/`@`/`%` ids; a resolved session name starting `synth-supervisor-`, or a target that does not resolve, is refused 403 `supervisor_pane_fenced` unless the emergency key is used. Covered routes include session delete (`agent_bridge/router.py:586-591`), attachment paste (`:456-488`), token, preview and both WebSockets; discovery (`agent_bridge/discovery.py:108-150`) marks such sessions `supervisor: true`; team reuse/adopt (`agent_team_service.py:1181-1207, 1794-1813`) skips them; `spawn_session` refuses the prefix from any other caller
- Test: `backend/tests/supervisor_sessions/test_pane_fence.py`, extend `tests/test_sqlite_compat_migrations.py`

- [ ] **Step 1:** Failing tests: two live rows for one actor violate the index, `ended_at` frees it; each fenced route refuses a Supervisor session named exactly, by unique prefix, by glob, and by `$id`, `@id` and `%id`, refuses an unresolvable target, and allows the emergency key; team adoption skips it; other callers cannot spawn the prefix; ordinary team panes unchanged; a removal probe on the dependency.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): fence Supervisor panes from the bridges`.

### Task 2: Spawner and checkout

**Files:**
- Modify: `backend/app/services/agent_bridge/spawn.py:108-248` — `spawn_session(..., session_name: str | None = None)`: when given, it replaces `_session_name_for(directory)` (`:125`), validated `^[a-z0-9-]{1,64}$` (it already returns `pane_id`, `spawn.py:230`)
- Modify: `backend/app/services/github_workspace_service.py` — `async def prepare_supervisor_checkout(self, scope: TeamGithubScope, actor_id: int) -> Path`: a worktree at `<workspace root>/supervisors/<actor_id>` from the scope's clone, branch `supervisor/<actor_id>`, configured like `configure_dispatch_worktree` but **without** the per-lease credential helper; on reuse, verify its remote and repository match the scope, else 409 `supervisor_checkout_mismatch`
- Test: extend `backend/tests/test_agent_bridge_spawn.py`; `backend/tests/supervisor_sessions/test_checkout.py`

- [ ] **Step 1–4:** Tests: custom session name used and validated; existing callers unchanged; checkout created without a credential helper; reuse verified; mismatch refused. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): named spawns and Supervisor checkouts`.

### Task 3: Launch

**Files:**
- Create: `backend/app/services/supervisor_sessions/service.py`; `backend/app/api/v1/supervisor_sessions.py` (mounted at `/supervisor-sessions` with `ROUTE_GUARD`)
- Modify: `external_agent_mail_service.py` — `async def stage_owned_actor(self, db, *, owner_user_id: int) -> MailExternalActor` (non-committing; a random token that is discarded, never returned or logged)
- Modify: `route_authority.py`, `read_authority.py`
- Test: `backend/tests/supervisor_sessions/test_launch.py`

**Interfaces:**
- Request `SupervisorLaunch`: `preset_id: int`; `scope_id: int` (must belong to the preset); `provider: Literal["claude-code", "codex-cli"]`; `model: str | None`; `effort: str | None`; `confirm_external_stopped: bool = False`. Platform settings come from the factory's provider configuration, as for team slots.
- `Spawner` Protocol wrapping `spawn_session` and `kill_session`.
- `async def launch(db, principal: Principal, request: SupervisorLaunch, *, spawner: Spawner) -> SupervisorSessionView`:
  1. The user directs `preset_id` (`not_team_director`).
  2. The actor: the user's owned actor bound to the preset, else their owned actor bound to another team they direct, else `stage_owned_actor`. Never a browser actor.
  3. Refuse 409 `external_supervisor_recent` if the actor's last check-in on the preset was a token check-in (`supervisor_checkin_via == "token"`) within its grace period and `confirm_external_stopped` is false (a managed Supervisor's own pane check-ins never block a restart); 409 `team_has_other_supervisor` if the preset is bound to a different actor with `source="team"` (a factory binding is replaced).
  4. **One transaction:** the actor (if new), the `starting` row, and the team binding via `apply_binding`. Commit. The unique index refuses a second live session → 409 `supervisor_session_active`.
  5. `prepare_supervisor_checkout`; Claude Code gets a generated `harness_session_id = str(uuid4())` as `SpawnCommandOptions.session_id` (becomes `--session-id`, `app/services/providers/claude_code.py:79-80`); spawn with `session_name=f"synth-supervisor-{actor_id}-{id}"` and `extra_env={"SYNTH_CITY_SUPERVISOR_SESSION_ID": str(id)}`. No Mail MCP is installed until S4c.
  6. Record `pane_id`, `pane_pid`, `pane_proc_start` (`read_proc_stat`), `boot_id` (`/proc/sys/kernel/random/boot_id`), `state="running"`, `verified_at`. A spawn failure sets `failed`, `ended_at`, `end_reason`, unbinds the preset if this launch bound it, and runs `sync_factory_supervisor` (so a replaced factory binding returns), in one transaction.
- Routes: `POST /supervisor-sessions` (`Authority("any_user")`; the service checks); `GET /supervisor-sessions` (`user`: own sessions, admins all); `GET /supervisor-sessions/{session_id}` (owner and admins; S5 adds watchers). Audit `supervisor_session.launch` (actor, owner, provider, model; never the prompt).

- [ ] **Step 1:** Failing tests: creates an owned actor, binding and session in one commit; concurrent launches → one wins, the other `supervisor_session_active` and the spawner is called once; each 409 refusal; a factory binding is replaced; non-Director refused; spawn failure frees the actor and restores the factory binding it replaced; a leftover `lost` session's tmux session does not block a relaunch (names differ); no token-like value in the spawner's arguments; a removal probe for the external-recent refusal.
- [ ] **Step 2–4:** `pytest tests/supervisor_sessions -v` FAIL, implement, PASS.
- [ ] **Step 5:** Commit `feat(supervisor): launch a Supervisor`.

---

## S4b: Stop, restart, resume, reconcile

### Task 1: Stop, restart and verified resume

**Files:** `supervisor_sessions/service.py`; `api/v1/supervisor_sessions.py` — `POST /{session_id}/stop`, `POST /{session_id}/restart` (body `{"mode": "resume" | "plain"}`). **Test:** `backend/tests/supervisor_sessions/test_stop_restart.py`

- Owner only (`supervisor_session_not_owner`, 403); the emergency key may stop (audited `break_glass`).
- **Stop:** `stopping`; verify PID, start time and boot id, else 409 `supervisor_identity_unproven` with state unchanged; `kill_session`; `stopped` only when it returns `killed=True` and the pane is gone (else stays `stopping`); `recheck_after_commit(db)` so live connections to the pane re-check. Its pane identity stops working the moment the state leaves `running` (S3b).
- **Restart:** stop, then launch a new session with the same actor, scope and provider.
- **Resume:** Claude Code only with the recorded `harness_session_id` and only if `<agent home>/.claude/projects/<checkout key>/<id>.jsonl` exists → `--resume <id>`. Codex only with a recorded `harness_session_id` (captured by the reconciler, Task 2) → `codex resume <id>` (`app/services/providers/codex_cli.py:125-132`). Otherwise 409 `supervisor_resume_unverified`. Never `--continue`, `--last` or `use_last`. File access through an injected `HarnessRecords` reader.
- **User removed:** the user-removal route (`DELETE /users/{user_id}`), after its commit, calls `stop_owned_sessions(user_id)`, which stops every running session the user owns through the stop above; unprovable identity → `lost` plus an operations finding `supervisor_stop_unproven`.

- [ ] **Step 1–4:** Tests: stop; stop with PID reuse refused; `killed=False` stays `stopping`; restart after the Supervisor's own check-ins is not refused; resume with and without a record; Codex without a captured id → 409; non-owner refused; emergency-key stop; removed user's Supervisor stopped. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): stop, restart and verified resume`.

### Task 2: The reconciler

**Files:** `supervisor_sessions/reconcile.py` — `async def reconcile_all(db, *, probe: PaneProbe, now: datetime) -> dict[str, int]`; `app/main.py` lifespan — once at startup before serving, then every 30 s (it also runs `sync_factory_supervisor`, S2a, replacing S2a's interim loop). **Test:** `backend/tests/supervisor_sessions/test_reconcile.py`

- `running`, identity matches → `verified_at = now`; for Codex with no `harness_session_id`, read it with `_new_codex_rollout(pid, …)` (`agent_activity_service.py:278`) and store it. Mismatch or pane gone → `lost`, `ended_at`, `end_reason="pane_lost"`, `recheck_after_commit`, audit.
- `starting` older than 60 s: its tmux session `synth-supervisor-<actor_id>-<id>` exists → `lost` with `end_reason="launch_incomplete_orphan_pane"` and an operations finding (never killed without proof); else `failed`, `ended_at`.
- `stopping` → retry the stop's checks.
- Never kills what it cannot prove; never touches team panes.

- [ ] **Step 1–4:** A test per rule, plus a row from a previous boot id becoming `lost` at startup. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): reconcile Supervisor sessions after restarts and crashes`.

---

## S4c: Mail and API by pane; waiting for input; two Supervisors

### Task 1: Actor mode in the Mail shim, and an API tool

**Files:** `backend/mcp_shim/agent_mail_server.py` (`:140-165`, `:225-239`, `:298-354`); create `backend/mcp_shim/supervisor_api.py`; launch (S4a Task 3) now installs the Mail MCP for the provider as for team members (`agent_mail_install_service`), in actor mode. **Tests:** `backend/tests/mcp_shim/test_agent_mail_server_actor_mode.py`

- When `SYNTH_CITY_SUPERVISOR_SESSION_ID` is set the shim runs in **actor mode**: it never registers a Mail session or slot; it uses the external-actor tools; it sends `X-Synth-City-Supervisor-Session: <id>` and no bearer token on `agent-mail`, `agent-teams` and `external/agent-mail` calls (never `agent-bridge`); `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` is ignored.
- `supervisor_api.py <METHOD> <path> [--json <file>]` calls `/api/v1/...` on `SYNTH_CITY_URL` with the same header; refuses other paths.

- [ ] **Step 1–4:** Tests: no session registration in actor mode; a Mail send carries the header and no token; the environment token is ignored; no bridge call carries the header; the API tool refuses a path outside `/api/v1/`. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): Mail and API calls identified by the pane`.

### Task 2: Waiting for input; two Supervisors

**Files:** `agent_activity_service.py:62-108, 168` — run `recognize_native_input_wait` on running Supervisor panes (identity checked before and after capture, as `_capture_native_input_wait` does) and store `waiting_input_reason` / `waiting_input_since`; never send keys. `agent_team_supervisor_service.py:222` (`supervisor_checkin`) — a bearer-token check-in for an actor with a running managed session raises an operations finding `two_supervisors`, once per session. `GET /supervisor-sessions/{id}` returns `waiting_input: {"reason", "since"} | None`. **Test:** `backend/tests/supervisor_sessions/test_waiting_and_overlap.py`

- [ ] **Step 1–4:** Tests: a Claude Code question screen → `question`; cleared screen clears it; no `send-keys` call ever; a token check-in during a managed run → one finding; a pane-identified check-in → none. Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): show when a Supervisor waits, and flag two Supervisors`.
