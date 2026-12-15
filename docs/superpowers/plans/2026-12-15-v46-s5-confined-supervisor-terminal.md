# S5: Confined terminal for the Supervisor pane — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. #2160 is split into six factory items and six PRs into `release/v4.6`, in this order: **S5a-1 → S5a-2 → S5b-1 → S5b-2 → S5c → S5d**. S5b-1 may start in parallel with S5a-2 (no shared files). Gate A approved this plan on 2026-12-15, after an independent review.

**Goal:** The owner of a Supervisor types into its pane, and Directors who may watch see it live. The transport reaches that one pane only. One writer at a time across every input path, the emergency key included. Authority is re-checked while connected. The audit never holds console contents, and typed text never reaches a command line or the system log.

**Architecture:** Candidate A from the S0 spike (`docs/superpowers/spikes/2026-12-14-confined-pane-transport.md`, prototype `scripts/spikes/confined-pane/relay_a.py`):
- snapshot with `capture-pane -e`;
- live output through `pipe-pane -O` into a FIFO the controller reads;
- input: **text through stdin** (`load-buffer -` then a conditional `paste-buffer`), and special keys as fixed allowlisted key names (`send-keys <name>`); no keystroke bytes in argv (the spike's `send-keys -H` hex is replaced);
- every pane command wrapped in a server-side `if-shell -F` condition on pane id, pane PID and `pane_dead`, and writes also on `pane_in_mode == 0`.

S5 makes it production code: bound to the S4 `supervisor_sessions` row; **one pane hub per Supervisor session that owns the pane's only pipe** (it closes any existing pipe when it opens) and fans output out; a writer reservation that every input path must hold, checked atomically in the database; a new WebSocket route on today's terminal wire format plus a final `closed` control frame; Supervisor attachments keyed by the session.

**Supervisor tmux server (Director decision, 2026-12-15, #2325 comment 7726078815):** S4a runs managed Supervisor sessions on their own tmux server (a separate socket). Every S5 tmux call (snapshot, `pipe-pane`, input, layout) targets that socket through the agent-tmux wrapper. The legacy fence remains as defence in depth, but isolation comes from the separate server. Tests assert that no S5 call uses the default socket.

**Tech Stack:** FastAPI, async SQLAlchemy, tmux through the agent-tmux wrapper (`scripts/product-factory/agent-tmux` refuses only `kill-server` on the live socket and `execve`s tmux, so stdin passes through), pytest.

**Spec:** design §Connecting to your Supervisor (Who, existing paths, One writer, Confinement, Audit, Screenshots), §Revocation, decision 10; campaign plan "S5 must cover"; the S0 report's Evidence limits; the S0 decision on #2319 (comment 7716398063); the S1b option-A record on #2321 (comment 7715388826).

**Out of scope:** #2160's "behind a setting, off by default" applies to builder panes and stays with that work in 4.7. Supervisor panes get the confined terminal only; the legacy paths are closed to them (S5c Task 2).

**Depends on (merged before S5a-1 is labelled ready):** S0 (#2352, merged), S1b (#2321, PR #2346), S3c (#2328), S4c (#2329). Names below come from #2346's head and the approved S3/S4 plans; the builder confirms each in the merged code before writing a test against it, and stops and reports if one differs:
- S1b (`backend/app/services/access_revocation.py`): `TerminalPrincipal` (union of the user principal, `MailTicketPrincipal`, `ActorTicketPrincipal`; option A), `TicketPrincipal`, `TerminalGrant`, `still_allowed(db, principal, *, target, pane_pid, pane_proc_start, interactive)`, `LiveConnection(connection_id, principal, target, pane_pid, pane_proc_start, interactive, close)`, `connection_allowed(conn)`, `terminal_grant_allowed(grant, pane_pid)`, `register`/`unregister`, `recheck_after_commit`, `recheck`, `drain`, close code 4401.
- S4a/S4b: `SupervisorSession` (`supervisor_sessions`: `pane_id`, `pane_pid`, `pane_proc_start`, `boot_id`, `state`, `owner_user_id`, `actor_id`), `refuse_supervisor_pane` (S4 plan Task 1: refuses Supervisor panes on the agent-bridge and cc-bridge routes "unless the emergency key is used"), the `synth-supervisor-` session prefix, `GET /supervisor-sessions` ("own sessions, admins all"), `GET /supervisor-sessions/{session_id}` ("S5 adds watchers"), the reconciler `reconcile_all`.
- S3b: `resolve_supervisor_caller`, `teams_acting(actor_id)`.

## Global Constraints

- Campaign plan (`docs/superpowers/plans/2026-12-14-v46-campaign.md`): one PR per item, under 1,500 changed lines (these aim at 150–400); `ROUTE_AUTHORITY`/`READ_AUTHORITY` entries for every new route; audit through `factory_audit_service.record_event`; no credential in env, argv, logs, test output, Mail or a tmux environment; schema through `init_db()` and the compat migrations; **a removal probe per guard**; review by both verifiers (security chain).
- **No tmux client, ever.** S5 never runs `attach-session`, `new-session`, `switch-client`, `command-prompt`, `run-shell` or `-C`. Allowed commands: `display-message -p`, `capture-pane -p -e -N`, `pipe-pane` (off, and on with `-O`), `load-buffer -b <name> -` (stdin), `paste-buffer -d -r -b <name>`, `send-keys <allowlisted key name>`, `delete-buffer -b <name>`; pane commands carry `-t <bound pane id>` inside `if-shell -F -t <pane> <condition> <cmd> "display-message -p S5_BOUND_PANE_REFUSED"`. A test parses every tmux call in the S5 modules and fails on any other command.
- **No typed or pasted text in argv.** Text reaches tmux only on stdin. Argv may carry key names, buffer names, pane ids and the FIFO path. A test feeds a marker through the hub and asserts it appears in no recorded argv.
- **Watchers never resize.** `resize` messages are ignored for everyone.
- Tests never start tmux: a `PaneTmux` Protocol wraps the runner; the fake records argv and stdin and evaluates the bound-pane condition against a fake pane table. One opt-in test (`-m tmux_live`, skipped unless `tmux` exists) runs on a private `-L` server, never the factory socket.
- Wire format: today's (`backend/app/services/cc_bridge/pty_relay.py:291-330`, `frontend/src/features/cc-bridge/useTerminal.ts`): subprotocol `deck-terminal.<ticket>` (`TERMINAL_PROTOCOL_PREFIX`, `bridge_terminal_tokens.py:10`); binary or text frames are input; JSON `{"type":"resize"|"mode",...}` are control. **Added:** before any close the server sends `{"type":"closed","code":<4401|4403|4404|1001>,"reason":"<fixed text>"}`, because the Go WebSocket library drops close codes.
- Sign-in must be on for every S5 route (409 `supervisor_sessions_require_signin`, as S4).
- Words in errors and UI: "Supervisor", "Director", "watch", "type".

## Review Focus

1. Input split across frames (an escape sequence or UTF-8 character cut in two) is reassembled, never sent as raw `Escape` + text. (S5b-1.)
2. Two owner tabs press Type at once, or a paste arrives while the owner types, or the emergency key arrives: one writer; nothing interleaves; a holder that lost the reservation cannot write even once. (S5a-2, S5c, S5d.)
3. The controller restarts while the Supervisor is idle (its old `cat` still holds the pipe): the next watcher attaches; the stale pipe and FIFO are cleaned up. (S5b-2.)
4. A Director stops directing one of the Supervisor's teams while watching: the watch closes at once (4401). (S5a-1.)
5. Typed text never appears in the system log or any argv. (S5b-1, Gate B journal check.)

## Evidence limits from S0 — where each is answered

| S0 Evidence limit | Answered in | How |
|---|---|---|
| Adversarial input handling | S5b-1 | stateful decoder, seeded corpus of 10,000 inputs; anything not allowlisted is dropped |
| Input split across frames | S5b-1 | carry-over buffer for partial escape, string and UTF-8 sequences, bounded, with a flush timeout |
| Terminal-renderer behaviour | **Deferred to Gate C** | depends on xterm.js, the Go terminal and the phone renderer; S5 sends the bytes the pane emits; the rehearsal records Claude Code and Codex full-screen redraws in web and TUI |
| Server restarts, reused pane ids | S5b-2 | pane id + PID + start time + boot id from the session row; every command conditional; reconciler `lost` closes all connections; restart case in `tmux_live` |
| Races across inspection and stream setup/teardown | S5b-2 | the hub owns the pipe: conditional `pipe-pane` off, then on, in one `if-shell`; stale FIFOs removed at startup |
| Bound pane ↔ live user and session authority | S5a-1 | `LiveConnection` gains `supervisor_session_id`; `connection_allowed` re-checks the Supervisor role |
| Full-screen redraw fidelity | S5b-2 (snapshot on join), rest **deferred to Gate C** | joiner gets `capture-pane -e` plus cursor state |
| Latency under load | S5b-1 benchmark + **Gate C** budget | input is coalesced (8 ms window); `tmux_live` reports command latency; Gate C budget p95 ≤ 250 ms keystroke-to-echo, a miss blocks release |
| Long-lived streams | S5b-2 | heartbeats; the hub survives watcher churn; closes when the last subscriber leaves |
| Multiple watchers on one output pipe | S5b-2 | one hub per session owns the only pipe and fans out |

## Gate A decisions (approved 2026-12-15)

1. **Pane output across the two system accounts:** a FIFO in a per-session folder under `supervisor_stream_dir`, owned by the controller user, group `shared_group`, mode 2750; opened with `O_NOFOLLOW` and checked with `fstat` (S5b-2). Screen polling is not used.
2. **The emergency key preempts the writer reservation:** it releases the live holder (reason `break_glass`), the takeover is audited, and the old holder is told `writer_lost` (S5a-2, S5c).
3. **Input on stdin:** text through `load-buffer -` and a conditional `paste-buffer`; only key names in argv (S5b-1).
4. **Writer timing:** heartbeat every 15 s; released after 60 s without one (S5a-2).
5. **Splits:** #2160 into S5a-1, S5a-2, S5b-1, S5b-2, S5c and S5d; #2330 into S6a–S6d; #2307 into S7a-1, S7a-2, S7b and S7c.
6. **S7 is built by the clients factory's TUI builder.**

Also in force: managed Supervisor sessions run on their own tmux server (decision on #2325, comment 7726078815).

---

## S5a-1: Who may watch and type (≈250 lines)

**Files:**
- Create: `backend/app/services/supervisor_sessions/terminal_authority.py`
- Modify: `backend/app/services/access_revocation.py` — `LiveConnection` and `TerminalGrant` gain `supervisor_session_id: int | None = None`; `still_allowed` and `connection_allowed` gain the Supervisor branch
- Modify: `backend/app/api/v1/supervisor_sessions.py` — `GET /supervisor-sessions` returns own sessions, plus sessions the caller may watch, plus all for admins; `GET /supervisor-sessions/{session_id}` allows watchers; each row carries `my_role: "type" | "watch"`
- Modify: `backend/app/api/v1/read_authority.py` (`READ_AUTHORITY` entries for both reads)
- Test: `backend/tests/supervisor_sessions/test_terminal_authority.py`

**Interfaces:**
- `TerminalRole = Literal["type", "watch"]`
- `async def supervisor_terminal_role(db, principal: TerminalPrincipal, session: SupervisorSession) -> TerminalRole | None` — `type` for the signed-in, not removed owner; `watch` for an admin (any Supervisor) or a Director of **every** team in `teams_acting(session.actor_id)` (none served → owner and admins only); the emergency key → `type`; any agent principal (`MailTicketPrincipal`, `ActorTicketPrincipal`) → `None`.
- `still_allowed(..., supervisor_session_id=...)`: the session is `running`, its pane identity matches, and the role allows the mode.

- [ ] **Step 1:** Failing tests: owner → type; admin → watch only; Director of both served teams → watch; Director of one of two → `None`; member → `None`; removed owner → `None`; emergency key → type; Mail and actor principals → `None`; stopped or `lost` → false; the list shows a watchable session to that Director with `my_role: "watch"` and hides it from a Director of one served team; `test_watch_closes_when_director_stops_directing_one_served_team` (registered fake `LiveConnection`, `remove_director`, `drain()`, closed 4401); removal probe: `any` instead of `all` fails a test.
- [ ] **Step 2:** `pytest tests/supervisor_sessions/test_terminal_authority.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/supervisor_sessions tests/agent_bridge tests/users -q` → PASS (`tests/agent_bridge/` exists after S1b).
- [ ] **Step 5:** Commit `feat(supervisor): who may watch and type into a Supervisor`.

## S5a-2: The writer reservation and the audit (≈300 lines)

### Task 1: Reservation, checked atomically

**Files:**
- Modify: `backend/app/models/database.py` — `SupervisorWriterReservation` (table `supervisor_writer_reservations`): `id`, `supervisor_session_id` FK, `holder_kind` (`terminal|paste|emergency`), `holder_ref` (connection or request id; never a token), `user_id` FK nullable, `acquired_at`, `heartbeat_at`, `released_at`, `release_reason`; partial unique index `uix_supervisor_writer_live(supervisor_session_id) WHERE released_at IS NULL`; compat migration
- Create: `backend/app/services/supervisor_sessions/writer.py`
- Test: `backend/tests/supervisor_sessions/test_writer_reservation.py`; extend `backend/tests/test_sqlite_compat_migrations.py`

**Interfaces:**
- `WRITER_HEARTBEAT_SECONDS = 15`, `WRITER_TIMEOUT_SECONDS = 60` (Gate A).
- `async def acquire(db, *, session_id, holder_kind, holder_ref, user_id, now) -> SupervisorWriterReservation` — releases expired rows and inserts in one transaction; the unique index refusal → 409 `supervisor_writer_busy` (body: "the owner's terminal", "a paste" or "break-glass"; never an id). The emergency key preempts (Gate A): `holder_kind="emergency"` first releases the live row with reason `break_glass` (one conditional `UPDATE`), then inserts; the takeover is audited and the old holder is told `{"type":"writer_lost"}`.
- `async def hold(db, reservation_id: int, *, holder_ref: str, now) -> bool` — **one statement**: `UPDATE supervisor_writer_reservations SET heartbeat_at=:now WHERE id=:id AND holder_ref=:ref AND released_at IS NULL AND heartbeat_at >= :now - timeout`; returns `rowcount == 1`. Every write path calls it immediately before each send; `False` → `WriterLost`, the input is dropped and the connection told `{"type":"writer_lost"}`.
- `async def release(db, reservation_id, *, holder_ref, reason: Literal["detach","disconnect","revoked","timeout","done","session_ended","break_glass"]) -> None`.
- Session stop/lost (S4b) releases with `session_ended`.

- [ ] **Step 1:** Failing tests: one live row per session; second `acquire` → busy; an expired row is taken over; **`test_old_holder_cannot_write_after_takeover`** (A holds, expires, B acquires, A's `hold` → False and the fake hub records no send); `test_old_holder_cannot_write_after_release`; heartbeat by another holder fails; reasons recorded; stop releases; `test_concurrent_acquire_one_wins` (two sessions, `asyncio.gather`); the emergency key takes over a live holder (old holder `hold` → False, release reason `break_glass`, audited); removal probes on the index, on the `WHERE` clauses of `hold` (drop `holder_ref` → the takeover test fails) and on the `hold` call site.
- [ ] **Step 2–4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** Commit `feat(supervisor): one writer at a time per Supervisor pane`.

### Task 2: Audit

**Files:** `writer.py` and the S5c route (call sites). **Test:** `backend/tests/supervisor_sessions/test_terminal_audit.py`

- Events `supervisor_terminal.attach` (user, session, mode, `break_glass`), `supervisor_terminal.detach` (duration, reason), `supervisor_writer.acquire` / `.release` (holder kind, reason). Never console bytes, keystrokes, attachment names or tickets.
- [ ] **Step 1–4:** Each event recorded with its fields; a marker fed through a fake write appears in no audit row and no log record (`caplog`). This test covers the application log only; the system log is covered by S5b-1's argv test and the Gate B journal check.
- [ ] **Step 5:** Commit `feat(supervisor): audit Supervisor terminal access without its contents`.

---

## S5b-1: Input decoding and the stdin input path (≈300 lines)

**Files:**
- Create: `backend/app/services/supervisor_sessions/pane_input.py` (from `relay_a.py`'s `SEQUENCES`, `SINGLE`, `ALLOWED_KEYS`, `CHUNK_BYTES`; `translate` becomes the decoder)
- Create: `backend/app/services/supervisor_sessions/pane_tmux.py` — `PaneTmux` Protocol and the production runner
- Test: `backend/tests/supervisor_sessions/test_pane_input.py`, `test_pane_tmux.py`

**Interfaces:**
- `class InputDecoder: feed(data: bytes) -> list[tuple[Literal["text","key"], str]]; flush() -> list[...]` — keeps an incomplete trailing escape, OSC/DCS/SOS/PM/APC string or UTF-8 character (at most 4 KiB, else dropped) for the next `feed`; `flush()` (after 50 ms without input) turns a lone ESC into `Escape` and drops any other partial.
- `class PaneTmux(Protocol): async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]`.
- `async def send_input(tmux: PaneTmux, pane: BoundPane, items) -> None` — text: `load-buffer -b s5-<session>-<nonce> -` with the text on stdin, then `if-shell -F -t <pane> <cond and pane_in_mode==0> "paste-buffer -d -r -b <name> -t <pane>" "display-message -p S5_BOUND_PANE_REFUSED"`; on refusal `delete-buffer`. Keys: conditional `send-keys -t <pane> <name>` for names in `ALLOWED_KEYS` only. No `-p` on `paste-buffer` (no bracketed paste for typed text).
- Coalescing: input within an 8 ms window is sent as one buffer. `MAX_INPUT_BYTES_PER_SECOND = 65536` per writer; excess → `{"type":"input_limited"}`.

- [ ] **Step 1:** Failing tests: the spike's cases; every `SEQUENCES` entry split at every byte boundary yields the same key; a UTF-8 character split across frames; lone ESC then 60 ms → `Escape`; OSC split over three frames dropped whole; DCS with BEL inside not ended early; C-\ C-] C-^ C-_ and NUL dropped; seeded corpus of 10,000 inputs (`hypothesis` is not in `backend/uv.lock`) asserting every output is printable non-`Cc` text or a key in `ALLOWED_KEYS`; **`test_typed_text_never_in_argv`** (marker typed and pasted; the fake records it only in stdin); text containing `;`, `#{`, ESC and newline reaches the fake pane byte-for-byte; the rate limit; removal probe (move text into argv → the argv test fails).
- [ ] **Step 2–4:** Run, implement, run. Then in `tmux_live`: text with `;`, `#{pane_id}` and a newline arrives literally on a private `-L` server; record p50/p95 of one `send_input` round trip in the PR.
- [ ] **Step 5:** Commit `feat(supervisor): confined input for the Supervisor terminal`.

## S5b-2: The pane hub (≈350 lines)

**Files:**
- Create: `backend/app/services/supervisor_sessions/pane_hub.py`
- Modify: `backend/app/services/installation/layout.py` — derived `supervisor_stream_dir = state_dir / "supervisor-streams"` (Gate A; no new `layout.toml` key); `backend/app/services/installation/checks/layout_checks.py` — in dedicated mode it exists, is owned by the controller user, group `shared_group`, **mode 2750**
- Modify: `backend/app/services/supervisor_sessions/reconcile.py` — `lost` closes the hub; startup cleanup (below)
- Test: `backend/tests/supervisor_sessions/test_pane_hub.py`, `test_pane_hub_tmux_live.py` (`-m tmux_live`)

**Interfaces:**
- `class PaneHub` — one per `supervisor_session_id` in a module dict (one controller process): `subscribe(conn_id) -> Subscriber`, `unsubscribe(conn_id)`, `write(reservation, items)`, `paste_text(reservation, text, *, submit)`, `close(code, reason)`.
- **Opening (the hub owns the pipe):** create the FIFO (`os.mkfifo`, mode 0620, group `shared_group` in dedicated mode) in a fresh per-session subdirectory (2750); open it with `O_RDONLY | O_NONBLOCK | O_NOFOLLOW` and `fstat` it (FIFO, owned by the controller uid, not a link) before reading; then **one** `if-shell -F -t <pane> <cond> "pipe-pane -t <pane> ; pipe-pane -O -t <pane> 'exec /bin/cat > <fifo>'"` — the first `pipe-pane` with no command closes any existing pipe, so a stale `cat` from before a restart is replaced. Supervisor panes are fenced (S4a), so nothing else may pipe them.
- **Startup cleanup:** at controller start, remove every subdirectory under `supervisor_stream_dir`; for each `running` Supervisor session, a conditional `pipe-pane -t <pane>` (off).
- Snapshot on join: `display-message` for `alternate_on` and cursor, then `capture-pane -p -e -N`, as `Relay.snapshot`.
- Identity before every command: `/proc/<pane_pid>/stat` start time equals `pane_proc_start` and `/proc/sys/kernel/random/boot_id` equals `boot_id`; the tmux condition checks pane id, PID and `pane_dead == 0`. Any refusal closes the hub: subscribers get the `closed` frame then 4404 (`supervisor_pane_gone`); the reservation is released (`session_ended`).
- Fan-out: a bounded queue per subscriber (256 KiB); overflow drops it and resends a snapshot to that subscriber only. Ping every 20 s; no pong in 60 s → 1001.
- Last subscriber leaves → conditional `pipe-pane` off, close and remove the FIFO and its directory.

- [ ] **Step 1:** Failing tests (fake `PaneTmux`, fake `/proc`, temp dir): one pipe for three subscribers; a joiner gets a snapshot first; **a pane whose fake `pane_pipe` is already 1 (stale pipe) is taken over and attaches**; startup cleanup removes stale FIFOs and turns pipes off; a symlink or a non-FIFO at the FIFO path is refused (`O_NOFOLLOW`/`fstat`); last leaver turns the pipe off and removes the FIFO; changed start time, boot id or PID closes every subscriber with 4404 before another frame; the refusal marker closes; overflow → resnapshot for that subscriber only; write without `hold` refused; copy mode → `pane_busy`; reconciler `lost` closes; the tmux-command allowlist test; removal probes on each identity check and on the pipe-off-before-on.
- [ ] **Step 2–4:** Run, implement, run. Then `pytest -m tmux_live tests/supervisor_sessions/test_pane_hub_tmux_live.py` on a private `-L` server: the S0 routing check; resize no-op; kill and recreate the pane with a reused id → refused; **restart case:** open a hub, drop it without cleanup (simulating a controller restart), leave the pane idle, open a new hub → it attaches and receives the next output.
- [ ] **Step 5:** Commit `feat(supervisor): one confined pane hub per Supervisor session`.

---

## S5c: The Supervisor terminal route, and the legacy paths closed (≈300 lines)

### Task 1: Tickets and the WebSocket

**Files:**
- Modify: `backend/app/api/v1/supervisor_sessions.py` — `GET /supervisor-sessions/{session_id}/terminal-ticket?purpose=watch|type` (a GET, so a phone's session may get a watch ticket), `WebSocket /supervisor-sessions/{session_id}/terminal`
- Modify: `backend/app/api/v1/mobile_session_authority.py` — the Supervisor ticket path joins the ticket rule (`purpose` other than `watch` refused for mobile sessions; `_TICKET_PATHS` is a set of fixed paths today, so add a pattern match for `/supervisor-sessions/{id}/terminal-ticket`)
- Modify: `backend/app/services/bridge_terminal_tokens.py` — purposes `supervisor_watch`, `supervisor_type`; the grant records `supervisor_session_id`
- Modify: `backend/app/api/v1/route_authority.py`, `backend/app/api/v1/read_authority.py`
- Test: `backend/tests/supervisor_sessions/test_terminal_route.py`

Behaviour:
1. Ticket: `supervisor_terminal_role` allows the purpose (type needs `type`), else 403 `supervisor_terminal_not_allowed`; single use, 30 s.
2. WebSocket: same-origin check as `backend/app/api/v1/agent_bridge/router.py:378-381`; consume the grant for this session and purpose (4401 if invalid); `still_allowed`; `register(LiveConnection(..., supervisor_session_id=...))`; audit `attach`; `PaneHub.subscribe`.
3. A `type` connection starts read-only; `{"type":"mode","readOnly":false}` calls `acquire` (busy → `{"type":"writer_busy","holder":...}`, stays watching); `readOnly:true` or disconnect releases; every input calls `hold` first; heartbeat every 15 s while typing.
4. Input frames from a connection without a live reservation are dropped; `resize` is ignored.
5. Every close sends `{"type":"closed","code":...,"reason":...}` first, then the close code; unregister, release, audit `detach`.

- [ ] **Step 1:** Failing tests (fake hub): owner types after `mode`; a watch ticket's `mode` refused; input before `mode` dropped; second owner tab → `writer_busy`; takeover by the emergency key, with the old holder told `writer_lost`; disconnect releases; sign-out while typing → `closed` frame then 4401, reservation released; ticket for another session refused; Director of one served team gets no ticket; admin: watch ok, type refused; **mobile session: watch ticket ok, type ticket refused**; emergency key audited `break_glass`; sign-in off → 409; every close preceded by the `closed` frame; removal probes on the ticket role check, on the use-time `still_allowed`, and on the mobile purpose rule.
- [ ] **Step 2–4:** Run, implement, `pytest tests/supervisor_sessions tests/users -q`.
- [ ] **Step 5:** Commit `feat(supervisor): the confined Supervisor terminal`.

### Task 2: Legacy paths refuse Supervisor panes for everyone

**Files:** the S4a `refuse_supervisor_pane` dependency (file as merged); **Test:** `backend/tests/supervisor_sessions/test_legacy_fence.py`

- The legacy agent-bridge and cc-bridge token, WebSocket, preview and paste routes refuse Supervisor panes **for the emergency key too** (403 `supervisor_pane_fenced`, text "Use the Supervisor terminal"). These routes run a full `tmux attach-session` client (`backend/app/services/cc_bridge/pty_relay.py:231`), which no reservation can confine. Break-glass goes through the S5c route. The S4 stop route keeps its emergency exemption.
- [ ] **Step 1–4:** For each legacy route: the emergency key is refused on a Supervisor pane and still allowed on an ordinary team pane; removal probe (restore the exemption → a test fails).
- [ ] **Step 5:** Commit `fix(supervisor): Supervisor panes only through the confined terminal`.

---

## S5d: Attachments and paste for the Supervisor (≈250 lines; after S5c)

### Task 1: Attachments keyed by the session

**Files:**
- Modify: `backend/app/models/database.py` — `BridgeSessionAttachment.supervisor_session_id` nullable FK (compat migration); `backend/app/services/agent_bridge/attachments.py` — `create_attachment`, `list_attachments`, `delete_attachment`, `_require_attachment` take `supervisor_session_id: int | None`; Supervisor rows match by it, never by `target`
- Modify: `backend/app/api/v1/supervisor_sessions.py` — `POST|GET /supervisor-sessions/{session_id}/attachments`, `DELETE .../{attachment_id}`; owner only (403 `supervisor_session_not_owner`), emergency key allowed
- Test: `backend/tests/supervisor_sessions/test_attachments.py`

- [ ] **Step 1:** Failing tests: owner upload/list/delete; admin or watching Director refused; a new session for the same actor sees none of the old session's attachments; the legacy `/agent-bridge/sessions/{target}/attachments` routes stay refused for Supervisor targets; the daily limit counts per session.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): attachments belong to the Supervisor session`.

### Task 2: Paste through the writer reservation

**Files:** `api/v1/supervisor_sessions.py` — `POST /supervisor-sessions/{session_id}/attachments/{attachment_id}/paste`; `pane_hub.py` `paste_text` (stdin path from S5b-1; `submit` sends the `Enter` key). **Test:** `test_attachments.py`

- Paste acquires with `holder_kind="paste"` unless the caller's own S5c connection holds the reservation (then it uses that one through `hold`); busy → 409 `supervisor_writer_busy`; released when done. No agent principal reaches this route.
- [ ] **Step 1:** Failing tests: paste while nobody types; paste while the caller's own connection holds it; paste while another tab holds it → busy; Mail session or external actor refused; prompt text with ESC, `;` and `#{` reaches the pane literally and never in argv; removal probe on the reservation check.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(supervisor): paste a screenshot into your Supervisor`.

---

## Acceptance for S5 as a whole

- Every test passes; `tests/users/test_single_user_probe.py`, `tests/users/test_route_authority_table.py` and `tests/users/test_read_authority.py` stay green.
- The `tmux_live` tests pass on a machine with tmux, with output in the S5b-1 and S5b-2 PRs.
- Gate B (by the Supervisor after S5c merges, live): owner types; admin and Director watch; Director of one served team refused; sign-out closes; restart closes watchers; idle-Supervisor controller restart then attach works; the emergency key is refused on the legacy routes for a Supervisor pane; **journal check: type a marker, then search the system journal and the controller log for it; it must not appear.**
