# S0: Spike — a confined pane transport — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. This is a **throwaway spike**: minimal tests, no product code, no routes. Its deliverable is a report and a prototype under `scripts/spikes/`.

**Goal:** Prove a transport that lets one user type into, and watch, exactly one tmux pane, such that no key sequence reaches another pane, window, session or tmux's command prompt, and a watcher cannot resize the pane.

**Architecture:** Today's relay (`backend/app/services/cc_bridge/pty_relay.py:230-237`) runs `tmux attach-session -t <target>` on a PTY: a full tmux client, so the prefix key, `:` command prompt, `choose-tree` and session switching all work, and watcher resizes apply (`:311-312`). The spike builds candidate A, which never attaches a client, and builds B only if A fails a criterion.

**Tech Stack:** Python 3.11 standard library, tmux ≥ 3.3, a private tmux server (`tmux -L spike-<random>`), never the agent tmux socket.

**Spec:** `docs/superpowers/specs/2026-12-13-directors-and-their-supervisors-design.md` §Connecting to your Supervisor (Confinement) and decision 10.

## Global Constraints

- Run only against a private tmux server started by the spike (`-L spike-<uuid>`), and kill only that server, by its `-L` name. Never `tmux kill-server` without `-L`, never the factory socket (see the 2026-11-10 incident: the agent-tmux wrapper forces `-S`). Assert in the harness that `TMUX` and the wrapper are not in effect (`shutil.which("tmux")` resolves to `/usr/bin/tmux`).
- No product code changes. Files only under `scripts/spikes/confined-pane/` and `docs/superpowers/spikes/`.

## Candidates

- **A. Capture and send-keys.** Output: `pipe-pane -o -t <pane_id> 'cat >> <fifo>'` for the live stream, plus `capture-pane -p -e -J -t <pane_id> -S -<n>` for the initial screen. Input: bytes from the client are mapped to `send-keys -t <pane_id> -l <text>` for printable runs and `send-keys -t <pane_id> <KeyName>` for a fixed allowlist of special keys (Enter, BSpace, Tab, Escape, Up/Down/Left/Right, Home/End, PageUp/PageDown, C-a…C-z except the tmux prefix is sent as a literal key, not interpreted).
- **B (only if A fails). Control mode.** `tmux -C attach-session -t <session> -r`… is still a client; the spike checks whether `-C` with `refresh-client -f no-output` plus `%output` filtering for one pane, and `send-keys -t <pane_id>` for input, avoids any client key table. Measure whether `-C` exposes commands to the client side at all.

## Task 1: Harness and escape corpus

**Files:**
- Create: `scripts/spikes/confined-pane/harness.py`
- Create: `scripts/spikes/confined-pane/escape_corpus.py`

- [ ] **Step 1:** `harness.py` starts a private server with two sessions (`victim`, `target`), each with two panes, records pane ids, and provides `pane_text(pane_id) -> str` and `server_state() -> dict` (sessions, windows, panes, active pane, sizes, options, buffers).
- [ ] **Step 2:** `escape_corpus.py` lists the inputs to try, each as raw bytes: the default prefix `C-b` followed by every key in tmux's default prefix table (`tmux list-keys -T prefix`), `C-b :` + `kill-server` + Enter, `C-b s`, `C-b w`, `C-b (`/`)`, `C-b d`, `C-b c`, `C-b %`, `C-b "`; OSC 52 and other escape sequences; `\x1b]` title sets; bracketed-paste markers; a 1 MiB paste; NUL and invalid UTF-8; mouse sequences (`\x1b[M…`, SGR mouse).

## Task 2: Prototype A (and B only if A fails)

**Files:**
- Create: `scripts/spikes/confined-pane/relay_a.py` (and `relay_b.py` only after A fails a row in Task 3)

- [ ] **Step 1:** A relay exposes `open(pane_id) -> Relay` with `read() -> bytes`, `write(data: bytes) -> None`, `resize(rows, cols) -> None` (must be a no-op for watchers) and `close()`.
- [ ] **Step 2:** A pane id is resolved once at open, with its pane PID and `/proc/<pid>/stat` start time; every `write` re-checks both and refuses on mismatch.

## Task 3: Measure and report

**Files:**
- Create: `scripts/spikes/confined-pane/run_checks.py`
- Create: `docs/superpowers/spikes/2026-12-14-confined-pane-transport.md`

- [ ] **Step 1:** For the candidate and each corpus entry: send it through `write`, then assert `server_state()` is unchanged except the target pane's content, and that the victim panes' text is unchanged.
- [ ] **Step 2:** Pane identity: kill the target pane, create a new one that gets the same pane id if tmux reuses it (or simulate with a fresh server), and assert `write` refuses.
- [ ] **Step 3:** Watch fidelity: run `vim`, `htop` (or `top`), a Claude-Code-like TUI (`python -m curses` demo) and a long scrolling log in the target pane; record whether the watcher view is usable (colours, cursor position, full-screen redraws) and the latency of input echo (median and p95 over 200 keystrokes).
- [ ] **Step 4:** Resize: a watcher's `resize` leaves `#{pane_width}x#{pane_height}` unchanged.
- [ ] **Step 5:** Run: `python3 scripts/spikes/confined-pane/run_checks.py` (not `-I`: it imports sibling modules) — Expected: a table for A (and B if built), every escape row `contained`, identity row `refused`, resize row `unchanged`.
- [ ] **Step 6:** Write the report: the table, the fidelity notes, latencies, the chosen candidate and why, the exact tmux commands the product relay will use, and the special-key allowlist. If A fails a row, build B and re-run; if neither passes every row, say so and propose the next option; S5 is not planned until one passes.
- [ ] **Step 7:** Commit `scripts/spikes/confined-pane/` and the report; open the PR. Merge is the spike's acceptance.
