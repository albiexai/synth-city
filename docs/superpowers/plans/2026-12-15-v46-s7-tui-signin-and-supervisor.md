# S7: TUI sign-in, authenticated requests, and the Supervisor screen — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. #2307 is split into four items and four PRs into `release/v4.6`: **S7a-1 → S7a-2 → S7b → S7c**. All code is under `clients/synth/`. Gate A approved this plan on 2026-12-15, after an independent review.

**Goal:** The Go TUI signs in with the GitHub device flow, sends the user session on every request, and its Supervisor screen gains Watch, Type, Launch, Stop, Restart and Reconnect for the user's own Supervisor through the S5 confined terminal.

**Architecture:** Today the client only sends GETs (`client.go:145`, `http.MethodGet`) with the operator token from `SYNTH_CITY_OPERATOR_TOKEN` (`internal/factory/credential.go`), and its `http.Client` already refuses redirects (`client.go:111`). S7a-1 adds a JSON POST path and a credential source chosen at start: a stored device session when sign-in is on, else the operator token as today. S7a-2 adds the device flow. S7b adds a **new stream type** for the Supervisor terminal, because today's `relayStream` (`internal/factory/agent_terminal.go`) rejects text control frames other than errors, always sends `resize`, and `golang.org/x/net/websocket` does not report the close status. S7c adds Launch, Stop and Restart. `internal/agentterm/terminal.go` (Ctrl-] detach) is reused unchanged.

**Tech Stack:** Go (module `clients/synth`), Bubble Tea, `internal/factory`, `internal/agentterm`, goldens under `internal/tui/testdata/`.

**Spec:** design §Connecting to your Supervisor (Clients: TUI; TUI sign-in), §Launch, stop, reconnect, resume; #2307. S7a-1 and S7a-2 depend only on merged code (device routes `POST /api/v1/auth/github/device/start` and `/poll`, `DeviceClient = Literal["device", "mobile"]` in `backend/app/services/user_sessions.py`). S7b and S7c depend on S5c (and S5a-1 for `my_role`).

## Global Constraints

- Campaign plan: one PR per item, under 1,500 changed lines (aim 150–400).
- **Who builds it (Gate A):** the clients factory's TUI builder, reviewed by its verifier, with the Supervisor's merge check, as for #2343, #2347 and #2348.
- Sign-in off: behaviour byte-for-byte unchanged; existing goldens unchanged.
- **Sign-in on: the operator token is never sent**, even if `SYNTH_CITY_OPERATOR_TOKEN` is set. The TUI says once that the variable is ignored.
- The device session is never printed, logged, put in argv or an environment variable, or written to a golden. Stored at `$XDG_CONFIG_HOME/synth/sessions.json` (default `~/.config/synth/sessions.json`), mode 0600, keyed by origin (scheme, host, port with defaults explicit); a file with wider permissions is refused with a message.
- The session header (`x-synth-city-user-session`, `USER_SESSION_HEADER`) is sent only to the origin that issued it. Redirects stay refused (`client.go:111`). Plain HTTP to a non-loopback host refuses the session, as the operator-token check in `client.go` does today.
- The device page shown is always `https://github.com/login/device`; `verification_uri` is ignored (Android M17b rule, PR #2345).
- After sign-in, `GET /api/v1/auth/me` is read before saving; its `instance_id` must equal the one `GET /api/v1/auth/status` reported before the flow, otherwise the session is signed out (best effort) and discarded (#2350's rule).
- Terminal: Ctrl-] detaches (`agentterm/terminal.go`); the Supervisor stream never sends `resize`.

## Review Focus

1. `401` in the middle of a list refresh: "Sign in needed" and an offer to sign in, no loop. (S7a-2.)
2. Two factories in one config: a session for one is never sent to the other. (S7a-1.)
3. Ctrl-] while typing: detaches; the server releases the writer on disconnect. (S7b.)
4. A watcher presses `t`: nothing is sent; the screen says why. (S7b.)
5. The terminal closes with 4401 while typing: back to the Supervisor screen with "Sign in needed", read from the `closed` control frame. (S7b.)

---

## S7a-1: POST support, session store and credential source (≈300 lines)

**Files:**
- Create: `clients/synth/internal/factory/session_store.go`
- Modify: `client.go` — a `postJSON(ctx, path, body, authenticated) (json.RawMessage, int, error)` beside `getJSON`; header per origin; `credential.go` — the credential source chosen in `New`
- Test: `session_store_test.go`, `credential_test.go`, `client_test.go`

**Interfaces:** `type SessionStore interface { Load(origin string) (string, bool, error); Save(origin, session string) error; Delete(origin string) error }`; `func FileSessionStore(path string) SessionStore`; `func originOf(u *url.URL) string`.

- [ ] **Step 1:** Failing tests: save/load/delete per origin; 0600 on create; a 0644 file refused; two origins never mix; a redirect is not followed and the header is not sent to its target (httptest); **with sign-in on and a stored session, no request carries the operator token even when the variable is set**; with sign-in off and no session, the operator token is used as today; `postJSON` sends JSON with the same header rules; plain HTTP to a non-loopback host refuses the session.
- [ ] **Step 2–4:** `cd clients/synth && go test ./internal/factory/ -run 'Session|Credential|Post'` FAIL; implement; `go test ./... && go vet ./...` PASS.
- [ ] **Step 5:** Commit `feat(tui): per-factory user sessions and authenticated POSTs`.

## S7a-2: Sign in, sign out, and refusals (≈350 lines)

**Files:** Create `clients/synth/internal/factory/device_signin.go`, `clients/synth/internal/tui/signin.go`; the TUI header shows the signed-in user and role; `synth signin` / `synth signout` in `cmd/synth/main.go` if it has a command table (the builder confirms). **Test:** `device_signin_test.go`, `internal/tui/signin_test.go`, goldens `signin_code.golden`, `signin_waiting.golden`, `signed_in_header.golden`.

- Flow: `GET /auth/status` (sign-in on, device flow on, `instance_id`) → `POST /auth/github/device/start {"client":"device"}` → show the code and the fixed GitHub URL → poll at the given interval. A 202 with `interval_seconds` sets the new interval; a 429 `slow_down` adds 5 s. 5xx and network errors keep polling until expiry (#2351's rule); 410, 403 and 400 `github_state_invalid` stop. Then `GET /auth/me` with the new session → instance check → save.
- `401` on any read → delete this origin's session, show "Sign in needed", offer sign-in. `403 not_team_director` → "Read only: you do not direct this team", no retry.
- Sign-out: `POST /auth/sign-out`, then delete locally even if the request fails.

- [ ] **Step 1:** Failing tests (httptest fake controller): the full flow; 202 `interval_seconds`; 429 `slow_down`; transient 502 and a network error keep the code; expiry ends; instance mismatch signs out and saves nothing; 401 deletes only this origin's session; 403 text; sign-out deletes locally on network error; goldens hold the fake user code but no session value.
- [ ] **Step 2–4:** Run, implement, `go test ./... && go vet ./...`.
- [ ] **Step 5:** Commit `feat(tui): sign in with the GitHub device flow`.

## S7b: Supervisor Watch and Type (≈400 lines)

### Task 1: The Supervisor stream

**Files:** Modify `clients/synth/internal/factory/supervisor.go` — `SupervisorSessions(ctx)` (`GET /api/v1/supervisor-sessions`, rows with `my_role`), `SupervisorSession(ctx, id)`, `SupervisorTicket(ctx, id int64, purpose string)` (`GET /api/v1/supervisor-sessions/{id}/terminal-ticket?purpose=`). Create `clients/synth/internal/factory/supervisor_terminal.go` — `type supervisorStream` implementing `agentterm.Stream`: binary frames are output; text frames parse as control messages (`closed`, `writer_busy`, `writer_lost`, `pane_busy`, `input_limited`) and never reach the terminal; `Resize` is a no-op; `WriteInput` requires typing mode; `func (c *Client) OpenSupervisorTerminal(ctx, id int64, typing bool) (agentterm.Stream, error)` dials `/api/v1/supervisor-sessions/{id}/terminal` with subprotocol `deck-terminal.<ticket>` and, when typing, sends `{"type":"mode","readOnly":false}`. **Test:** `supervisor_terminal_test.go` with an httptest WebSocket server.

- The `closed` control frame sets the error the stream returns: 4401 → `ErrSignInNeeded`, 4403 → `ErrNotAllowed`, 4404 → `ErrPaneGone`; with no `closed` frame, `ErrDisconnected`.
- [ ] **Step 1–4:** Failing tests: ticket then dial with the subprotocol; mode message only when typing; `writer_busy` and `writer_lost` surface as typed errors; each `closed` code maps; a text control frame is never written to output; `Resize` sends nothing; `relayStream` is unchanged and its tests stay green. Implement, run.
- [ ] **Step 5:** Commit `feat(tui): connect to a Supervisor's confined terminal`.

### Task 2: Watch and Type on the Supervisor screen

**Files:** Modify `clients/synth/internal/tui/supervisor.go` (`w` watch, `t` type; existing keys unchanged); help line. **Test:** `internal/tui/supervisor_test.go`, goldens `supervisor_own_running.golden`, `supervisor_watch_only.golden`, `supervisor_waiting_input.golden`, `supervisor_writer_busy.golden`.

- The own Supervisor first, then those with `my_role: "watch"`. "No managed console" stays for teams whose Supervisor is external.
- `w` read-only; `t` (owner only) typing; Ctrl-] returns to the screen; `writer_busy` → "Someone else is typing (another window or a paste)"; `writer_lost` → "Someone else took over typing".
- "Waiting for input" from the session view.
- [ ] **Step 1–4:** Failing tests and goldens; a watcher's `t` dials nothing. Implement, run.
- [ ] **Step 5:** Commit `feat(tui): watch and type into your Supervisor`.

## S7c: Launch, Stop, Restart, Reconnect (≈250 lines)

**Files:** `internal/factory/supervisor.go` — `LaunchSupervisor(ctx, req)`, `StopSupervisor(ctx, id)`, `RestartSupervisor(ctx, id, mode)` on `postJSON`; `internal/tui/supervisor.go` — `L` launch (team, repository, harness, model, effort; choices from the provider list the TUI already reads, route confirmed by the builder), `X` stop (confirm), `R` restart (resume or plain), `c` reconnect. **Test:** `supervisor_test.go`, goldens `supervisor_launch_form.golden`, `supervisor_external_recent.golden`, `supervisor_stopped.golden`, `supervisor_lost.golden`.

- Error codes and texts as S6; `external_supervisor_recent` asks "Did you stop the other Supervisor? (y/N)" and resends with `confirm_external_stopped`.
- [ ] **Step 1–4:** Failing tests: each action calls its route once; double `L` sends one launch; every error code has text; no `L`/`X`/`R` on someone else's Supervisor. Implement, `go test ./... && go vet ./...`.
- [ ] **Step 5:** Commit `feat(tui): launch, stop and restart your Supervisor`.

## Acceptance for S7

- All Go tests and goldens pass; sign-in-off goldens unchanged.
- A recorded terminal session (asciinema or a text capture) in the S7b PR against a test controller: sign in, watch, type, Ctrl-], sign out elsewhere → "Sign in needed".
- The two-user rehearsal's TUI bullets (Gate C) run from the TUI.
