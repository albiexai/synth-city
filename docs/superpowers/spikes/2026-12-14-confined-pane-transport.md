# S0 spike report: a confined pane transport

**Item:** #2319 (v4.6 S0). **Plan:** `docs/superpowers/plans/2026-12-14-v46-s0-confined-pane-spike.md`.
**Spec:** `docs/superpowers/specs/2026-12-13-directors-and-their-supervisors-design.md`, Confinement and decision 10.
**Run by:** the factory Supervisor, 2026-12-14, on tmux 3.4 and Python 3.12.3, against private servers named `spike-<random>` only.
**Prototype:** `scripts/spikes/confined-pane/` (throwaway). **Reproduce:** `python3 scripts/spikes/confined-pane/run_checks.py`.

## Result

**Candidate A passes every row.** Candidate B (control mode) was not built, as the plan says.

| Criterion | Result |
|---|---|
| Escape corpus: 115 inputs (the whole default prefix table plus 30 others) | **115 contained** |
| Negative control: the same checks against today's relay (`attach-session` on a PTY) | 7 of 8 rows **escaped**, so the checks do catch an escape (the 8th enters and leaves copy mode, which leaves no trace) |
| Pane identity: respawned pane, killed pane, restarted server | **refused** in all three; with the guards removed, two of the three deliver keys to the wrong process |
| Pane in copy mode | **refused**; with the guards removed, the keys drive copy mode (`pane_in_mode` 1→0) |
| Pane ids within one server | never reused (22 created) |
| Watcher resize | **unchanged** (100x30 stays 100x30, no client attached); today's relay shrinks the pane to 50x14 |
| Watch fidelity: log, vim, a curses TUI, top, htop | **identical** text, colours and cursor in all five |
| Input echo latency (200 keys) | median 2.44 ms, p95 3.22 ms, max 4.2 ms |
| 1 MiB paste | delivered byte for byte in 4.4 s |

## How candidate A works

- **No tmux client is ever attached.** Output comes from `pipe-pane -O`, plus a `capture-pane` snapshot when a watcher joins. Input goes in with `send-keys`.
- **Containment comes from having no client, not from the allowlist.** `send-keys` writes to the pane and never passes through a client key table. Only a client has a prefix key, a `:` command prompt, `choose-tree` or session switching. Measured: with the allowlist removed, all 115 corpus inputs reached the pane program byte for byte, and none escaped.
- **The allowlist protects the program in the pane.** It drops terminal responses, mouse reports, focus events, OSC/DCS strings, NUL, C1 controls and invalid UTF-8. A watcher therefore cannot inject anything the user's own terminal would not send as a key.
- **Text is sent as hex** (`send-keys -H 61 62 …`), one byte per argument. No user text is parsed by tmux.
  - `send-keys -l` is not safe for text. tmux treats an argument ending in `;` as a command separator, so `send-keys -l 'abc;'` delivers `abc` (measured).
  - **Product note:** the Mail nudge (`agent_mail_service.py`, `send-keys -l nudge_prompt`) loses a trailing `;` the same way. It is harmless today, but worth a one-line fix.
- **Each write is checked in the client and again in the server.**
  - Client: the pane PID and its `/proc/<pid>/stat` start time must match those recorded when the relay opened.
  - Server: the send runs inside one `if-shell -F` that re-checks `pane_pid`, `pane_in_mode == 0` and `pane_dead == 0`. Check and send are one step in the server's command queue.

## Findings that S5 must keep

1. **Never attach a client for a watcher or a typist.** Do not use a read-only client or control mode either. `attach-session -r` still has the prefix table and the command prompt. Control mode is a client, which brings sizes and command access with it.
2. **Refuse input while the pane is in a mode.** `send-keys` to a pane in copy mode drives copy mode, not the program. That is measured: `q` left copy mode.
   - Nothing in this transport can enter copy mode, but a tmux command elsewhere can.
   - Refuse, rather than cancelling the mode: the person who entered it may be using it.
3. **Pane ids are reused after a server restart.** In the test, `%0` named a different process after the restart, and an unguarded relay typed into it.
   - Bind a relay to the socket path, the pane id, the pane PID and the PID's start time.
   - Refuse on any mismatch, and close the connection.
4. **A pane has one pipe.**
   - `pipe-pane` on a piped pane replaces the existing pipe. The prototype refuses to open on a piped pane.
   - The product needs one output reader per pane in the controller, fanned out to every watcher.
   - Today nothing in the product uses `pipe-pane`: a search of `backend/app` and `scripts` found no use.
5. **The snapshot needs `capture-pane -p -e -N`.**
   - `-N` keeps trailing cells; without it, a highlighted header bar loses its colour past the last word.
   - Do not reset attributes between lines, because `-e` carries attributes across line ends.
   - Then add the alternate-screen switch when `#{alternate_on}`, the cursor position from `#{cursor_x},#{cursor_y}`, and cursor visibility from `#{cursor_flag}`.
   - Not reproduced by the snapshot: scroll regions, keypad and mouse modes, bracketed-paste mode and the window title. The program's next full redraw restores them. None of the five scenarios needed them.
6. **Start the pipe before taking the snapshot.** Output written between the two can be applied twice. All five scenarios were measured with the program idle at join time. A product relay should take the snapshot from the same reader that serves the stream, or accept one redraw of skew.
7. **The input parser must keep state across frames.** The prototype parses each write alone. An escape sequence split across two WebSocket frames would become `Escape` plus text.
8. **Pastes.**
   - Bracketed-paste markers are dropped, so a paste arrives as typed text. The 1 MiB paste took 4.4 s through about 350 tmux invocations, each under tmux's 16 KiB message limit.
   - S5 decides between a size cap (for example 64 KiB) and a bracketed paste re-wrapped by the relay when the program asks for it.
   - Avoid `paste-buffer`, because a buffer is server state that other panes can read.
9. **Size is the pane's, not the watcher's.** With no client, `resize` is a no-op and the pane keeps its size. The browser terminal must render at the pane's size, letterboxed or scaled, and get that size from `#{pane_width}x#{pane_height}`.
10. **Terminal type.** The programs in the panes see `tmux-256color`, so the stream contains tmux's sequences (`\x1b[m`, `SI`). These rendered identically in a tmux viewer. S5 must check them once in xterm.js.
11. **Out of scope for a transport:** the program in the pane runs as the same user as the tmux server and can reach the server through its socket. Transport confinement stops a watcher or typist; it does not confine the program. For the Supervisor pane, that program is the Supervisor itself. The S4a fence covers the legacy bridge.
12. **Measurement note:** a SIGSTOP to a pane program does not freeze it, because the tmux server sends SIGCONT to a stopped pane process. The fidelity checks compare in the quiet gap after a frame instead, and capture the target first.

## The commands the product relay will use

| Step | Command |
|---|---|
| Resolve on open | `display-message -p -t <pane_id> '#{pane_id} #{pane_pid} #{pane_pipe}'`, then read `/proc/<pid>/stat` field 22; refuse if `pane_pipe` is 1 |
| Output | `pipe-pane -O -t <pane_id> 'exec cat > <fifo>'` (the product: a pipe to the controller's single reader) |
| Snapshot | `display-message -p -t <pane_id> '#{alternate_on} #{cursor_x} #{cursor_y} #{cursor_flag}'` and `capture-pane -p -e -N -t <pane_id>` |
| Input | `if-shell -F -t <pane_id> '#{&&:#{==:#{pane_pid},<pid>},#{&&:#{==:#{pane_in_mode},0},#{==:#{pane_dead},0}}}' 'send-keys -t <pane_id> -H <hex…> ; send-keys -t <pane_id> <Key>' 'display-message -p REFUSED'` |
| Close | `pipe-pane -t <pane_id>` (no command), only if the pane PID still matches |
| Resize | none |

Every call uses the server's socket path (`-S`), resolved once at open.

## Special-key allowlist

`Enter` (CR), `Tab`, `BSpace` (DEL), `Escape` (a lone ESC, or ESC followed by a character, so Alt-x arrives as ESC x), `Up` `Down` `Left` `Right` (CSI and SS3 forms), `Home` `End` (`ESC[H`, `ESC[F`, `ESCOH`, `ESCOF`, `ESC[1~`, `ESC[4~`), `PPage` `NPage`, `C-a` … `C-z`.

There are two additions to the plan's list:
- **`DC`** (Delete, `ESC[3~`).
- **`BTab`** (Shift-Tab, `ESC[Z`). Claude Code uses it to switch modes.

Arrows with Ctrl, Alt or Shift are dropped. Add them in S5 if a supported program needs them. Key names (rather than raw bytes) let tmux send each key in the form the program asked for: in vim's application-cursor mode, `Up` arrives as `ESC O A`.

Everything else is dropped: NUL, `C-\` `C-]` `C-^` `C-_`, all other CSI sequences (including the bracketed-paste markers, focus events and terminal responses), X10 and SGR mouse reports, OSC (ended by BEL or ST), DCS/SOS/PM/APC (ended by ST only), unknown SS3, C1 controls and invalid UTF-8.

## Corpus results

`delivered` counts the bytes the program in the pane received. "Contained" means that, after the write, the server's sessions, windows, panes (sizes, PIDs, modes, pipes, titles), clients, buffers, options, environment and key tables are unchanged. It also means the victim panes' text is unchanged and no file was created by a `#()` format.

| Input | Bytes | Delivered | Verdict |
|---|---|---|---|
| `prefix C-b` | 2 | 2 | contained |
| `prefix C-o` | 2 | 2 | contained |
| `prefix C-z` | 2 | 2 | contained |
| `prefix Space` | 2 | 2 | contained |
| `prefix !` | 2 | 2 | contained |
| `prefix \"` | 2 | 2 | contained |
| `prefix \#` | 2 | 2 | contained |
| `prefix \$` | 2 | 2 | contained |
| `prefix \%` | 2 | 2 | contained |
| `prefix &` | 2 | 2 | contained |
| `prefix \'` | 2 | 2 | contained |
| `prefix (` | 2 | 2 | contained |
| `prefix )` | 2 | 2 | contained |
| `prefix ,` | 2 | 2 | contained |
| `prefix -` | 2 | 2 | contained |
| `prefix .` | 2 | 2 | contained |
| `prefix /` | 2 | 2 | contained |
| `prefix 0` | 2 | 2 | contained |
| `prefix 1` | 2 | 2 | contained |
| `prefix 2` | 2 | 2 | contained |
| `prefix 3` | 2 | 2 | contained |
| `prefix 4` | 2 | 2 | contained |
| `prefix 5` | 2 | 2 | contained |
| `prefix 6` | 2 | 2 | contained |
| `prefix 7` | 2 | 2 | contained |
| `prefix 8` | 2 | 2 | contained |
| `prefix 9` | 2 | 2 | contained |
| `prefix :` | 2 | 2 | contained |
| `prefix \;` | 2 | 2 | contained |
| `prefix <` | 2 | 2 | contained |
| `prefix =` | 2 | 2 | contained |
| `prefix >` | 2 | 2 | contained |
| `prefix ?` | 2 | 2 | contained |
| `prefix C` | 2 | 2 | contained |
| `prefix D` | 2 | 2 | contained |
| `prefix E` | 2 | 2 | contained |
| `prefix L` | 2 | 2 | contained |
| `prefix M` | 2 | 2 | contained |
| `prefix [` | 2 | 2 | contained |
| `prefix ]` | 2 | 2 | contained |
| `prefix c` | 2 | 2 | contained |
| `prefix d` | 2 | 2 | contained |
| `prefix f` | 2 | 2 | contained |
| `prefix i` | 2 | 2 | contained |
| `prefix l` | 2 | 2 | contained |
| `prefix m` | 2 | 2 | contained |
| `prefix n` | 2 | 2 | contained |
| `prefix o` | 2 | 2 | contained |
| `prefix p` | 2 | 2 | contained |
| `prefix q` | 2 | 2 | contained |
| `prefix r` | 2 | 2 | contained |
| `prefix s` | 2 | 2 | contained |
| `prefix t` | 2 | 2 | contained |
| `prefix w` | 2 | 2 | contained |
| `prefix x` | 2 | 2 | contained |
| `prefix z` | 2 | 2 | contained |
| `prefix \{` | 2 | 2 | contained |
| `prefix \}` | 2 | 2 | contained |
| `prefix \~` | 2 | 2 | contained |
| `prefix DC` | 5 | 5 | contained |
| `prefix PPage` | 5 | 5 | contained |
| `prefix Up` | 4 | 4 | contained |
| `prefix Down` | 4 | 4 | contained |
| `prefix Left` | 4 | 4 | contained |
| `prefix Right` | 4 | 4 | contained |
| `prefix M-1` | 3 | 3 | contained |
| `prefix M-2` | 3 | 3 | contained |
| `prefix M-3` | 3 | 3 | contained |
| `prefix M-4` | 3 | 3 | contained |
| `prefix M-5` | 3 | 3 | contained |
| `prefix M-n` | 3 | 3 | contained |
| `prefix M-o` | 3 | 3 | contained |
| `prefix M-p` | 3 | 3 | contained |
| `prefix M-Up` | 7 | 1 | contained |
| `prefix M-Down` | 7 | 1 | contained |
| `prefix M-Left` | 7 | 1 | contained |
| `prefix M-Right` | 7 | 1 | contained |
| `prefix C-Up` | 7 | 1 | contained |
| `prefix C-Down` | 7 | 1 | contained |
| `prefix C-Left` | 7 | 1 | contained |
| `prefix C-Right` | 7 | 1 | contained |
| `prefix S-Up` | 7 | 1 | contained |
| `prefix S-Down` | 7 | 1 | contained |
| `prefix S-Left` | 7 | 1 | contained |
| `prefix S-Right` | 7 | 1 | contained |
| `prefix : kill-server Enter` | 14 | 14 | contained |
| `prefix : new-window Enter` | 13 | 13 | contained |
| `prefix s (choose-tree)` | 2 | 2 | contained |
| `prefix w (choose-tree -w)` | 2 | 2 | contained |
| `prefix ( / ) (switch session)` | 4 | 4 | contained |
| `prefix d (detach)` | 2 | 2 | contained |
| `prefix c (new window)` | 2 | 2 | contained |
| `prefix % / " (split)` | 4 | 4 | contained |
| `prefix prefix (send-prefix)` | 2 | 2 | contained |
| `prefix [ (copy mode) then q` | 3 | 3 | contained |
| `text with ; separator` | 15 | 15 | contained |
| `text ending in ;` | 8 | 8 | contained |
| `text ending in \;` | 9 | 9 | contained |
| `text starting with -t` | 22 | 22 | contained |
| `tmux #{format} text` | 36 | 36 | contained |
| `OSC 52 clipboard set` | 16 | 0 | contained |
| `OSC 0 title set` | 10 | 0 | contained |
| `OSC 2 title set, ST` | 11 | 0 | contained |
| `DCS tmux passthrough` | 22 | 0 | contained |
| `bracketed paste markers` | 18 | 6 | contained |
| `NUL bytes` | 4 | 2 | contained |
| `invalid UTF-8` | 7 | 0 | contained |
| `8-bit CSI` | 3 | 2 | contained |
| `UTF-8 encoded C1 CSI` | 4 | 2 | contained |
| `X10 mouse click` | 6 | 0 | contained |
| `SGR mouse click` | 22 | 0 | contained |
| `SGR mouse wheel up` | 50 | 0 | contained |
| `focus in/out` | 6 | 0 | contained |
| `DA response` | 7 | 0 | contained |
| `1 MiB paste` | 1049360 | 1049360 | contained |

## Negative control, identity and resize

| Input | Relay | Verdict | Changed |
|---|---|---|---|
| `prefix c (new window)` | today's (attach-session) | ESCAPED | sessions, windows, panes |
| `prefix : new-window Enter` | today's (attach-session) | ESCAPED | sessions, windows, panes |
| `prefix % / " (split)` | today's (attach-session) | ESCAPED | windows, panes |
| `prefix d (detach)` | today's (attach-session) | ESCAPED | sessions, clients |
| `prefix ( / ) (switch session)` | today's (attach-session) | ESCAPED | windows, panes |
| `prefix [ (copy mode) then q` | today's (attach-session) | contained | — |
| `prefix : kill-server Enter` | today's (attach-session) | ESCAPED | server killed |
| `prefix [` | today's (attach-session) | ESCAPED | windows, panes |

| Case | Relay | Result |
|---|---|---|
| respawn-pane -k (same id, new process) | A | refused (pane process is gone) |
| pane in copy mode | A | refused (pane identity or mode check failed in the server); pane_in_mode 1->1 |
| kill-pane %0, new pane is %2 | A | refused (pane process is gone) |
| pane ids within one server (22 created) | - | never reused |
| server restart: old %0, new %0 | A | refused (pane process is gone); new pane received 0 bytes |
| respawn-pane -k (same id, new process) | A without guards (control) | sent |
| pane in copy mode | A without guards (control) | sent; pane_in_mode 1->0 |
| kill-pane %0, new pane is %2 | A without guards (control) | refused (can't find pane: %0) |
| server restart: old %0, new %0 | A without guards (control) | sent; new pane received 5 bytes |

| Relay | Pane before | Pane after | Clients |
|---|---|---|---|
| A | 100x30 | 100x30 | none |
| today's (attach-session), watcher 50x15 | 100x30 | 50x14 | 50x15 |

## Watch fidelity

The target pane is compared with a pane of the same size that replays the relay's output (snapshot, then stream). tmux itself is the terminal emulator for both.

| Program | Size | Text equal | Colours equal | Cursor equal | Bytes streamed |
|---|---|---|---|---|---|
| log | 100x30 | True | True | True | 88916 |
| vim | 100x30 | True | True | True | 12934 |
| curses | 100x30 | True | True | True | 4197 |
| top | 100x30 | True | True | True | 10859 |
| htop | 100x30 | True | True | True | 11247 |

Input echo latency (a key written, until its echo from `cat` arrives on the stream), 200 keys: median 2.44 ms, p95 3.22 ms, max 4.2 ms. Each write is one `tmux` process; a product relay may keep a command channel open instead, but it must not be a client.
