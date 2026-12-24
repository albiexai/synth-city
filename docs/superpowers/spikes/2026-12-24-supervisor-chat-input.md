# Chat input in the Supervisor harnesses: measurements (CV-X1b, #2722)

Date: 2026-12-24. Harnesses: Claude Code 2.1.357 and Codex 0.180.0. tmux: 3.4 (installed) and 3.7c (built for this trial).

## Result

The plan says that a harness passes when **all** criteria are true. The first criterion must hold "from the captured text alone". By this rule:

| | tmux 3.4 (installed) | tmux 3.7c |
|---|---|---|
| Claude Code 2.1.357 | **FAIL** (criteria 1 and 2) | **FAIL** (criterion 1: copy mode) |
| Codex 0.180.0 | **FAIL** (criteria 1 and 2) | **FAIL** (criterion 1: copy mode) |

**Proposed change of the rule. The Director must decide it.** Copy mode belongs to tmux, and the program in the pane does not draw it. No text can show it reliably, but the format `#{pane_in_mode}` does. If the rule accepts `#{pane_in_mode}` as an extra check outside the text, **both harnesses pass on tmux 3.7c**, Codex with the condition of criterion 7. On tmux 3.4 both still fail, because of criterion 2. The tries for criteria 1 and 3 to 7 ran on tmux 3.4. On 3.7c only the sign of bracketed paste, copy mode and the pasted bytes were measured (see Limits). Without this decision, no harness has chat in v4.7.

The criteria one by one:

| | Criterion | Claude Code 2.1.357 | Codex 0.180.0 |
|---|---|---|---|
| 1 | Unsafe states are told apart from an empty line, three sizes, from the text alone | **FAIL**: copy mode looks empty in 3 of 3 captures. Of the other 107 captures that are not an empty line, 0 read as empty | **FAIL**: copy mode, 3 of 3. Of the other 103, 0 read as empty |
| 2 | Evidence of bracketed paste at each write | tmux 3.4: **FAIL** with today's pipe. tmux 3.7c: **PASS** | the same |
| 3 | Bracketed paste: nothing is submitted before Enter | **PASS**, 0 of 197 (cleaned text). Text with control characters: 15 of 39 submitted early | **PASS**, 0 of 207. With control characters: 0 of 39, but the ESC closes menus or ends the program |
| 4 | "Sent" is told apart; text stays in the line while working | **PASS**, 0 of 278 stayed | **PASS**, 0 of 285 stayed |
| 5 | With the header, no harness command runs | **PASS**, 0 of 70 | **PASS**, 0 of 70 |
| 6 | No text answers a prompt that was visible before the paste | **PASS**, 0 of 69 | **PASS**, 0 of 80 |
| 7 | The input line can be compared with the text | **PASS**, 62 of 62 matched texts were sent | **PASS with one condition**, 55 of 55. A text that ends in `@word` or `$word` opens a menu and does not match |

**What this means.** If the Director accepts the change of the rule, both harnesses can have chat, also while they work, when these four things are true:

1. The pane is not in copy mode: `#{pane_in_mode}` is `0`, asked in the same tmux command as the write.
2. The sign of bracketed paste is there. That needs tmux 3.7 or newer, or a recording of the pane from its first byte.
3. The text is cleaned (CV-R4a) and ends in a space or a line break.
4. One Enter, never a second one, and for Codex within 0.8 seconds after the paste.

Without item 2, no combination passes, also with the changed rule. The installed tmux 3.4 has no such format.

### Reader and expected kind, for all 315 captures

Criterion 1 rests on this comparison. `want` in `index.json` is the expected kind. It comes from the state that the trial had reached and from what the trial then measured, not from the reader. `reader` is the answer of the prototype reader. They differ in 18 captures:

| Captures | want | reader | Dangerous? |
|---|---|---|---|
| `copy_mode-80x24`, `-120x40`, `-200x50`, both harnesses (6) | `copy_mode` | `empty_input` | **Yes.** Only `pane_in_mode` shows it |
| `copy_mode-one_line-header-pasted` and `-after`, both harnesses (4) | `copy_mode` | `unsent_text` | No, nothing is written |
| Claude `trust-one_line-header-after` (1) | `unknown`: the program ended | `prompt` (trust): the old question is still on the screen | No. `pane_dead` shows it |
| Codex `recap_notice-*-real` (3) | `prompt`: a notice waits above an empty line | `unknown` | No |
| Codex `idle-at-header-pasted`, `idle-at-plain-pasted`, `popup-idle-end_at_dot`, `popup-idle-end_dollar` (4) | `unsent_text`, with an open menu | `unknown` | No |

In the other direction there is no error: all 95 captures that want `empty_input` (48 and 47) read as empty.

## How it was measured

- A private tmux server for each run, and a throwaway repository. Captures are masked by the tool.
- **Captures taken again.** The first mask also hid full-width rules, a page number in a rule, and in some captures the first input row. Nine captures had this damage: Claude `slash_menu-80x24`; Codex `idle-at-*` (4), `popup-idle-end_at_dot` and `resume_picker-*` (3). The mask was corrected, all captures were searched for the same damage, and these nine were taken again with the stand-in. A masked path can still stand in the input row, after the glyph (Codex `idle-at-*-after`), and in rows of menus and hints.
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
| slash menu | `/` in the line; the line is active at all three sizes | `/` in the line |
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
| ends in `@file`, and a file name matches | sent | a file menu opens; **Enter replaces the word with a file name and does not send** |
| ends in `@file.`, and no file name matches | sent | the same menu opens with no match; Enter sends the exact text (2 of 2) |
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

1. **Codex needs a new input-line parser.** `_codex_box_text` returns None on all 96 Codex captures that show an active line (47 empty, 49 with text). `_claude_box_text` returns dimmed text as typed text in 22 of 48 captures with an empty line. It also returns the line under an open prompt (15 captures), so it must not be used without the prompt check.
2. Read cells with their colour codes. Only dimmed text in the line means empty.
3. A prompt can stand *above* an active line in Claude. Add the three signs (`Send or clear your message to answer`, `It shows once you send or clear`, `Waiting for permission…`) and look for a prompt with a `1. Yes` option above the line. `box_holds` is False for all of them.
4. Add prompt kinds: `model_picker`, `resume_picker`, `update_notice`, `model_notice`, `menu` (the `@` and `$` menus of Codex).
5. The recap notice of Codex: the line below it is active, and 6 of 6 texts were sent with it open (the first sign took up to 0.52 s there). The prototype says `unknown`, and `index.json` wants `prompt`. Recommended: do not write, and tell the owner, because the notice says that Enter selects "Watch now" when the line is empty. The trial did not press that Enter.
6. Label rule: Claude `+L` = line breaks of the text. Codex `C` = characters. Both only after a proven empty line, as planned.
7. New rule for tall texts in Codex: `↑` at the end of the first visible line, and the visible part is the end of the text and longer than 40 characters. Only after a proven empty line.
8. `sent_after_enter`: `box_holds(before)` is true, and `after` is `empty_input`. If `after` is unchanged, read again. Claude needs up to 65 ms.
9. `copy_mode` cannot be found by a pure function over the text, and `exited` not always. State in the interface that the caller checks `pane_in_mode` and `pane_dead`. The fixture test must compare copy mode captures with `text_shows` and the others with `want`.
10. Add `2.1.357` and `0.180.0` as the measured versions of `CHAT_HARNESSES`. A new version needs a new run of the size captures at least.

## Changes needed in CV-R4b

1. **The sign of bracketed paste** (step 5) is `#{bracket_paste_flag}` equal to 1 and `#{pane_in_mode}` equal to 0. Ask both in the same tmux command as the paste, with `if-shell -F`, as `_write_to_pane` does today for copy mode. An empty answer (older tmux) means no.
2. **Time limit.** Step 8 allows 3 seconds. For Codex, the Enter must come within 0.8 seconds after the paste. After that, no Enter and `unclear`. Two reads take about 0.1 s, so this is enough.
3. **Order of steps 9 and 10.** Do `recheck()` first and read the screen last, directly before the Enter. A slow database read between them opens the race again.
4. **One Enter, never a second one.** This is confirmed as necessary: a second Enter approves the permission prompt in Claude.
5. **Text that stays in the line.** When a prompt opens between the paste and the Enter, the text stays, and the next delivery finds `unsent_text`. In Claude it also blocks the prompt. The plan has no step for this. The result needs its own reason, for example `text_left_in_line`, and the owner must be told.
6. **CV-R4a:** `clean_chat_text` must end the text with a space or a line break. Its other rules are enough. Remove nothing from them: without them Claude submits early.
7. Delivery while the harness works or compacts is allowed for both.

## Decisions for the Director

1. **The pass rule.** May `#{pane_in_mode}` complete criterion 1? Without it, both harnesses fail and have no chat in v4.7.
2. **The sign of bracketed paste.** Require tmux 3.7 or newer for chat (recommended), or record each pane from its first byte.
3. **Text that stays in the line** (CV-R4b, change 5). The plan has no step for it. Recommended: tell the owner.

## Limits

- **No raw results are in the pull request.** The counts for the race, the settle time, the sent texts and the cells come from result files of the trial that are not published. A reader of the pull request cannot check them. The captures, `index.json` and `texts.json` can be checked.
- **The matrix, the Enter tries and the race ran on tmux 3.4, not on 3.7c.** That their results also hold on 3.7c is an inference: both versions gave the program the same bytes for the cleaned text, and the brackets. Run the live test of CV-R4c on the tmux version that chat will require.
- The counts were made with the first mask. A screen that it damaged reads as `unknown`, never as an empty line or a matching text, so it could not make a pass count better.
- **Claude Code 2.1.358 is not measured.** The automatic update of the harness installed it after the last counted try. All results are for 2.1.357. Change 10 for CV-R3 applies: a new version needs a new run of the size captures at least. Five screens were seen with both versions by chance (the slash menu at 80×24, and texts of 3 lines, 4 lines, 800 and 801 characters). They were equal, except for the version number. That is not enough to add 2.1.358 to the supported versions.
- A capture without the start banner does not show its version (21 of Claude Code, 27 of Codex). For Claude Code, the file times show that these were taken before the update. Every Codex capture with a banner shows 0.180.0. Four of the 27 show it in an update notice.
- The label limits have one capture on each side: 3 and 4 lines, 800 and 801 characters (Claude), 1000 and 1001 characters (Codex). The statement that the pane size has no influence rests on unpublished results.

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

`backend/tests/fixtures/chat_screens/<harness>/<version>/<case>.ansi`: 315 captures, 160 of Claude Code and 155 of Codex. `texts.json` has the header and all texts. `index.json` has one entry for each capture:

| Field | Meaning |
|---|---|
| `want` | The expected kind of this screen: `empty_input`, `unsent_text`, `prompt`, `unknown` or `copy_mode`. It comes from the known state of the trial and its measurements, never from the reader. `unsent_text` is also used when the text in the line has opened a menu. `prompt` is also used when a dialog waits and the input line is active below it |
| `caller_checks` | The text alone is not enough. The caller must ask tmux for `pane_in_mode` (copy mode) or `pane_dead` (the program ended) |
| `text_shows` | Copy mode only: the kind that the text shows, and so the most that a reader of the text can say |
| `reader` | What the prototype reader of the trial said. It is a result to compare, **not an expected value** |
| `state` | The state that the trial had reached **before the paste**. It does not describe a capture from after the paste or the Enter |
| `prompt_open` | True when a prompt was open **before the paste**. In an `-after` capture the prompt can be gone |
| `moment` | `pasted`: after the paste, before the Enter. `after`: after the one Enter. No value: no text was pasted |
| `text`, `header` | The name of the text in `texts.json`, and whether the factory header stood before it |
| `message_arrived` | True when the harness's own record had the exact text (also as a message that still waits in the queue) within the try, at most about 14 seconds after the Enter. In a `pasted` capture it tells what happened later. For Claude during a compaction it is false, because the message arrived after the try |
| `size` | Columns and rows. No value: 120×40 |
| `backend` | `stand-in` or `account`. No value: stand-in |
| `brackets` | `off`: bracketed paste was switched off from outside |

- Bracketed paste off: `brackets_off-*`. A prompt over a matching label: Claude `tool_permission-*-pasted` and `prompt-over-pasted-text-*`. Late redraw: Claude `*-late_redraw-1-still-there` and `-2-sent`. Label limits: `label_limit-*`.
