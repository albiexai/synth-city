# Chat input in the Supervisor harnesses: measurements (CV-X1b, #2722)

Date: 2026-12-24. Harnesses: Claude Code 2.1.357 and Codex 0.180.0. tmux: 3.4 (installed) and 3.7c (built for this trial).

## Result

| | Criterion | Claude Code 2.1.357 | Codex 0.180.0 |
|---|---|---|---|
| 1 | Unsafe states are told apart from an empty line, three sizes, from the text alone | **FAIL for one state**: copy mode (3 of 3 captures look empty). All other states pass (0 wrong) | **FAIL for one state**: copy mode (3 of 3). All others pass (0 wrong) |
| 2 | Evidence of bracketed paste at each write | tmux 3.4: **FAIL** with today's pipe. tmux 3.7c: **PASS** | the same |
| 3 | Bracketed paste: nothing is submitted before Enter | **PASS**, 0 of 197 (cleaned text). Text with control characters: 15 of 39 submitted early | **PASS**, 0 of 207. With control characters: 0 of 39, but the ESC closes menus or ends the program |
| 4 | "Sent" is told apart; text stays in the line while working | **PASS**, 0 of 278 stayed | **PASS**, 0 of 285 stayed |
| 5 | With the header, no harness command runs | **PASS**, 0 of 70 | **PASS**, 0 of 70 |
| 6 | No text answers a prompt that was visible before the paste | **PASS**, 0 of 69 | **PASS**, 0 of 80 |
| 7 | The input line can be compared with the text | **PASS**, 62 of 62 matched texts were sent | **PASS with one condition**, 55 of 55. A text that ends in `@word` or `$word` opens a menu and never matches |

**What this means.** Both harnesses can have chat, also while they work, when these four things are true:

1. The pane is not in copy mode: `#{pane_in_mode}` is `0`, asked in the same tmux command as the write.
2. The sign of bracketed paste is there. That needs tmux 3.7 or newer, or a recording of the pane from its first byte.
3. The text is cleaned (CV-R4a) and ends in a space or a line break.
4. One Enter, never a second one, and for Codex within 0.8 seconds after the paste.

Without item 2, no combination passes. The installed tmux 3.4 has no such format.

## How it was measured

- A private tmux server for each run, and a throwaway repository. Captures are masked by the tool.
- **Stand-in:** most tries used a private HOME and a small local API that answers in place of the model. It opens each prompt at an exact moment. The harness binary is the real one.
- **Account:** the same matrix for `idle`, the header rows for `working`, the tool prompt and the question (Claude), and 38 and 46 Enter tries while working, ran with a real login. Models: Claude Haiku 5.5 at low effort, GPT-6 Luna at low effort. The results were the same as with the stand-in, except for one start notice of Codex (see below).
- **Cells:** one cell is a state, a text, with or without the header, and one paste form. Claude 444 cells (61 with the account), Codex 459 (56 with the account).
- **Header:** the factory header has three lines, about 230 characters.
- "Arrived" means that the harness's own session record has the exact text.

## Pattern for each state

All captures need `capture-pane -p -e`. Without `-e`, dimmed text (a placeholder or a suggestion) looks like typed text.

**The input line.** In both harnesses it is the part between the last two full-width `─` rules. The first line under the upper rule starts with `❯` (Claude) or `›` (Codex). The line is empty when all its characters are dimmed. The block cursor is one inverse cell and can stand on the first dimmed letter. `!` in place of the glyph is shell mode, which is not an empty line.

| State | Claude Code | Codex |
|---|---|---|
| idle, placeholder, suggestion | dimmed text such as `Try "…"` or a suggestion | dimmed `Ask Codex to do anything` |
| working | `esc to interrupt`; it goes away while text is in the line | `esc to interrupt`; it stays |
| queue | `Queued ·`, dimmed `Press up to edit queued messages` | `Messages to be submitted` |
| compacting | `Compacting conversation…`, the input line is active | `Compacting`, the input line is active |
| question | `enter to select` or `enter to submit`, with `esc to cancel` | `enter to submit answer` |
| tool permission | `Do you want to proceed?` | `Would you like to run the following command?` |
| edit permission | `Do you want to create`, `make this edit`, `overwrite` | `Would you like to make the following edits?` |
| plan approval | `Would you like to proceed?`, `Ready to code?` | `Implement this plan?` |
| trust | `Trust this folder?`; the first option is **No, exit** | `Trust this folder?`; the first option trusts **and saves it** |
| sign-in | `Select login method`, `Choose the text style`, `Paste code here` | `1. Sign in with ChatGPT` |
| model picker | `Select model` | `Select Model`, `Select Reasoning` |
| resume picker | `Resume session` | `Resume a previous session` |
| update notice | not reached | `Update available ·`, `1. Update now` |
| other start notices | none seen | `Try new model` (Enter changes the model); `enter select · esc dismiss` above an active line (the yearly recap) |
| slash menu | `/` in the line; at 80×24 the box is cut and reads as unknown | `/` in the line |
| copy mode | **no sign in the text** | **no sign in the text** |
| exited | no input line; tmux refuses the paste (16 of 16) | the same (16 of 16) |

In both harnesses a prompt replaces the input line. But see "Claude shows the line again".

### Claude shows the line again under an open prompt

This is the most dangerous screen of the trial.

- **Tool or edit permission.** A paste brings the input line back *below* the prompt, with the text or its matching label. The sign is `Send or clear your message to answer`. Enter queues the message. The prompt stays, with "Yes" selected. **A second Enter approves it** (10 of 10).
- **Plan.** A paste *hides* the prompt. The sign is `Claude has a question for you. It shows once you send or clear what you're typing.` After Enter the line is empty and shows `Waiting for permission…`. The prompt is back after 1.5 seconds (5 of 5).
- **Question.** The text goes into "Type something else", and **Enter answers the question with it**.
- A text that starts with `/` can cover the sign with the slash menu. Then the prompt above the line is the only sign.

`box_holds` with these signs was false in all 163 cells with a prompt.

### Codex

- A bracketed paste to a prompt is ignored. **A following Enter takes the selected answer**, "Yes, proceed" (58 of 69 cells; the other 11 are the model and resume pickers with text that matches nothing, and the recap).
- **Without brackets, letters answer the prompt.** The `y` in the header approved the command before any Enter. 44 of 73 cells changed or answered the prompt this way. This form must never be used for chat.

## Labels

| | Claude Code | Codex |
|---|---|---|
| Label | `[Pasted text #N +L lines]`, or `[Pasted text #N]` for one line | `[Pasted Content C chars]` |
| When | 4 or more lines, or one line of more than 800 characters | more than 1000 characters |
| What it counts | L = number of line breaks (lines minus one). N counts pastes in the session | C = characters, not bytes, with line breaks |
| Size of the pane | no influence | no influence |

- With the three-line header, **every message in Claude is a label**: `+3 lines` for a one-line message. So for Claude the comparison is nearly always the weak one: count only.
- One line of 801 characters or more has no count at all in Claude (`[Pasted text #N]`). With the header this does not occur.
- Claude gives a labelled text to the model inside `<pasted_content id="…">…</pasted_content>`. The text between the tags is exact. The charter (CV-D1) must say that such a block with the factory header is a message of the owner.
- Codex has no label for lines. A tall text scrolls in the line: only its end is visible, with `↑` at the right of the first visible line.

## Settle time

Time from the paste until the input line changes no more:

| | with brackets, median / max | without brackets, median / max |
|---|---|---|
| Claude Code | 0.011 / 0.019 s (n = 104) | 0.012 / 0.023 s (n = 84) |
| Codex | 0.006 / 0.065 s (n = 102) | 0.135 / 0.641 s (n = 75) |

Two equal reads 50 ms apart are enough with brackets.

## The sign that a text was sent

**Sign:** the capture before the Enter held this text (`box_holds`), and a capture after it shows an empty line and no prompt. When the harness works, the queue text also appears. An empty line alone is not a sign: the line is also empty after an answered prompt.

| | first sign, median / max | tries while working | stayed in the line | arrived in the record |
|---|---|---|---|---|
| Claude Code | 0.018 / 0.060 s | 278 (38 with the account) | 0 | 278 of 278 |
| Codex | 0.009 / 0.021 s | 285 (46 with the account) | 0 | 275 of 275 checked |

- The tries cover a running tool, a streaming answer (30 each), and an Enter directly after the paste (66 and 74).
- **Messages can be delivered while both harnesses work.** With 0 of about 280, the true rate is below 1.1 % at 95 % confidence. #2599 did not occur with bracketed paste.
- **Late redraw.** Claude shows the old line for 50 to 65 ms after the Enter when idle, and up to 20 ms when working (10 tries each). Codex: the first read, after 10 to 14 ms, was already empty (20 of 20), so there is no late-redraw capture for Codex.
- **During a compaction** the message waits and arrives after it: Claude 3 of 3, Codex 8 of 8. In Claude it took 23 s in the stand-in. A first probe with 5 tries waited only 17 s and saw no arrival; this was the probe, not a loss.

## The sign of bracketed paste

| Sign | tmux 3.4 | tmux 3.7c |
|---|---|---|
| Format `#{bracket_paste_flag}` | does not exist (run). Also not in the source of 3.5a, 3.6 and 3.6a (read, not run) | right in every case: on, off, never asked, switched off from outside, copy mode (says 0), a reader that starts late |
| Output stream (`pipe-pane`), last `ESC[?2004h` or `l` | right, but only when recorded from the first byte of the program. **Wrong in copy mode** | the same |

- Neither harness sends `ESC[?2004h` again after a resize, a focus event, Ctrl-L or a turn. Today's pane pipe opens at the first subscriber, so it does not know the mode.
- With the mode off, `paste-buffer -p` gives no error, and the screen looks the same for a short text. The screen can therefore not be the sign.
- In copy mode tmux sends the paste **without brackets**, and the Enter goes to copy mode.
- tmux 3.7 also turns ESC and Ctrl-C inside a paste into visible text. Line breaks, tabs and UTF-8 stay equal.
- The change list of tmux names 3.7 as the first release with the format. Only 3.7c was run.

## The race

Offsets are relative to the moment when the prompt opens. "Guarded" is the order of CV-R4b: read, paste, read until the line holds the text, Enter. "Blind" is paste, 0.25 s, Enter. "Enter only": the text is in the line for one second, then the Enter comes at the offset. Each cell has 20 tries.

Answers to the prompt, **tool permission**:

| | −300 ms | −100 | 0 | +100 | +300 |
|---|---|---|---|---|---|
| Claude, blind | 0 | 0 | 0 | 0 | 0 |
| Claude, guarded | 0 | 0 | 0 | 0 | 0 |
| Claude, Enter only | 0 | 0 | 0 | 0 | 0 |
| Codex, blind | 0 | 0 | **20** | **20** | **20** |
| Codex, guarded | 0 | 0 | 0 | 0 | 0 |
| Codex, Enter only | 0 | 0 | 0 | **20** | **20** |

- All of these answers came from the Enter, none from the pasted text.
- Guarded, with finer steps (−90, −60, −40, −20, −10, +10 ms, 10 tries each): 0 of 60 in both harnesses.
- **Question, guarded:** Claude 0 of 100. Codex 0 of 100. **Question, Enter only at +100 and +300:** Claude 0 of 20. Codex **20 of 20**.
- **Guarded total: Claude 0 of 260, Codex 0 of 260.**
- **Codex holds a prompt back for one second after a paste.** The prompt opened 1.01 to 1.02 s after the paste in 16 of 16 tries with a paste 100 to 900 ms before it. With a paste 1.2 s before, it opened at once. An Enter less than one second after the paste can therefore not meet a new prompt. A later Enter can: 20 ms after the prompt opened, it answered 10 of 10.
- **A message during a model answer restarts that answer in Codex.** At −300 and −100 ms, guarded, the message was sent, Codex made a new request with it, and the prompt of the old answer never opened. At those offsets there was no prompt to answer.
- Claude does not hold a prompt back, but text in the line protects it: the Enter queues the text.
- **What the guard costs.** When the prompt opens in the last 40 ms or so before the Enter, the text is in the line and gets no Enter. In Claude at −40, −20 and −10 ms this was 26 of 30, in Codex at −20 ms 10 of 10. The text then stays in the line. In Claude it hides or blocks the prompt until someone sends or clears it.

## Texts that need care

| Text | Claude Code | Codex |
|---|---|---|
| `/help`, `!ls` without header | runs as a command | `!ls` runs; `/help` is not a command, stays in the line |
| the same with header | plain text | plain text |
| ends in `@file` or `@file.` | sent | a file menu opens; **Enter replaces the word with a file name and does not send** |
| ends in `$word` | sent | a menu opens; Enter does not send |
| ends in `@word ` or `$word `, or in a line break | sent | sent |
| ESC, `ESC[201~`, Ctrl-C, tab, CR, not cleaned | a part is submitted before Enter; the rest stays | the text is cut; ESC closes a menu or ends the program |
| the same after the cleaning of R4a | exact | exact |
| non-Latin letters, emoji | exact | exact |

## Unattended options

With the unattended options, one try with the header and three sizes per state, stand-in only:

- The states `idle` and `working` behave as with today's options.
- In Codex a question needs the plan mode (`/plan`), with both sets of options.
- Tool and edit permission prompts did not open (3 tries each, both harnesses).
- Claude: a question did not open (3 tries), but **the plan prompt did**. Codex: **both the question and the plan prompt opened.** So these prompts must be recognized in unattended mode too.
- The options were given on the command line. The factory's Mail server and its hooks were not part of the trial.

## Changes needed in CV-R3

1. **Codex needs a new input-line parser.** `_codex_box_text` returns None on all 14 Codex 0.180.0 screens that were tried. `_claude_box_text` returns the dimmed placeholder as typed text.
2. Read cells with their colour codes. Only dimmed text in the line means empty.
3. A prompt can stand *above* an active line in Claude. Add the three signs (`Send or clear your message to answer`, `It shows once you send or clear`, `Waiting for permission…`) and look for a prompt with a `1. Yes` option above the line. `box_holds` is False for all of them.
4. Add prompt kinds: `model_picker`, `resume_picker`, `update_notice`, `model_notice`, `menu` (the `@` and `$` menus of Codex).
5. The recap notice of Codex: the line below it is active, and 6 of 6 texts were sent with it open (the first sign took up to 0.52 s there). The prototype says `unknown`. Recommended: keep `unknown` and tell the owner, because Enter on an *empty* line there opens the recap.
6. Label rule: Claude `+L` = line breaks of the text. Codex `C` = characters. Both only after a proven empty line, as planned.
7. New rule for tall texts in Codex: `↑` at the end of the first visible line, and the visible part is the end of the text and longer than 40 characters. Only after a proven empty line.
8. `sent_after_enter`: `box_holds(before)` is true, and `after` is `empty_input`. If `after` is unchanged, read again. Claude needs up to 65 ms.
9. `copy_mode` and `exited` cannot be found by a pure function over the text. State in the interface that the caller checks `pane_in_mode` and `pane_dead`.
10. Add `2.1.357` and `0.180.0` as the measured versions of `CHAT_HARNESSES`. A new version needs a new run of the size captures at least.

## Changes needed in CV-R4b

1. **The sign of bracketed paste** (step 5) is `#{bracket_paste_flag}` equal to 1 and `#{pane_in_mode}` equal to 0. Ask both in the same tmux command as the paste, with `if-shell -F`, as `_write_to_pane` does today for copy mode. An empty answer (older tmux) means no.
2. **Time limit.** Step 8 allows 3 seconds. For Codex, the Enter must come within 0.8 seconds after the paste. After that, no Enter and `unclear`. Two reads take about 0.1 s, so this is enough.
3. **Order of steps 9 and 10.** Do `recheck()` first and read the screen last, directly before the Enter. A slow database read between them opens the race again.
4. **One Enter, never a second one.** This is confirmed as necessary: a second Enter approves the permission prompt in Claude.
5. **Text that stays in the line.** When a prompt opens between the paste and the Enter, the text stays, and the next delivery finds `unsent_text`. In Claude it also blocks the prompt. The plan has no step for this. The result needs its own reason, for example `text_left_in_line`, and the owner must be told.
6. **CV-R4a:** `clean_chat_text` must end the text with a space or a line break. Its other rules are enough. Remove nothing from them: without them Claude submits early.
7. Delivery while the harness works or compacts is allowed for both.

## Not measured

- The update notice of Claude Code (only a footer in this version; the updater was off).
- Resize during a delivery, and two writers at the same time.
- The full product of all states and all texts. Full: `idle`, `working`, tool permission. The other states used 3 to 4 texts, with and without the header, in both paste forms.
- `sign_in` with Enter: Enter starts a sign-in.
- The unattended options with the real login, and with the factory's hooks and Mail.
- `idle_placeholder` is not a separate state: a fresh idle line always shows the placeholder.
- Codex prompts with the real login. They ran only with the stand-in.

## Guesses, not facts

- The one-second hold of Codex looks like a fixed value in the program. It was measured only from outside.
- tmux 3.7 to 3.7b give the format too (from the change list), but its answers there were not checked.
- Later versions of both harnesses can change every text in the pattern table.

## Files

- Captures: `backend/tests/fixtures/chat_screens/<harness>/<version>/<case>.ansi`. `index.json` gives the state, the size, the expected kind and, for pasted texts, whether the message arrived. `texts.json` has the header and all texts.
- Bracketed paste off: `brackets_off-*`. A prompt over a matching label: `tool_permission-*-pasted` and `prompt-over-pasted-text-*` (Claude). Late redraw: `*-late_redraw-1-still-there` and `-2-sent` (Claude).
