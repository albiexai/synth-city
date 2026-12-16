# TUI panes and emphasis: see a work item's details, issue, PR and agent at once, and read every screen at a glance

**Status:** draft for the Director's approval (2026-12-16)
**Client:** `synth`, the Go TUI in `clients/synth`
**Colour audit:** every golden screen rendered in colour, dark and light, on 2026-12-16 (findings in Step 2).
**Mockups:** layout B with the PR pane and full screen, in `docs/superpowers/specs/2026-12-16-tui-panes-mockup/layout-b.html` (open it in a browser). The essential parts are reproduced as text sketches below. Where the mockup and this document differ, this document wins: the mockup predates the key choices, and its Details rows (Checks, Effort) are illustrative, not data the client has.

## Why

The Director uses the TUI to follow the factory's work. Today they lose information whenever they look at something:
- the GitHub issue reader (`i`) replaces the whole screen;
- while the details pane has focus, ↑/↓ scrolls it instead of moving to another item;
- seeing a PR means leaving for the browser (`P`).

So comparing items, or reading an issue next to its status, means going back and forth. They want a modern multi-panel TUI, in the spirit of `asheshgoplani/agent-deck`. The work list stays in view, and the panels they open follow the selected item.

The Director also finds the screens hard to take in: the footer shows each key and its description in the same font and colour, and this problem was to be assessed across every screen.

**Success:** with the details, issue and PR panes open, the Director moves through the work list with ↑/↓, and every open pane shows the newly selected item, without pressing any other key.

## Goals

1. **A panel layout (layout B).** The work list fills the top of the screen at full width. The open panes sit side by side underneath and share the width.
2. **Four panes, each shown or hidden on its own key:**
   - **Details:** today's details content;
   - **Issue:** the GitHub issue, reusing today's issue reader content;
   - **PR:** the changed files with their line counts, then a readable diff of the selected file;
   - **Agent:** the owning agent's live terminal output, reusing today's agent preview.
3. **Panes follow the selection.** Changing the selected work item refreshes every open pane for that item. Focus stays where it was.
4. **Focus:** `Tab` and `Shift+Tab` move focus between the list and the open panes, and the focused pane has a highlighted border.
   - With the list focused, ↑/↓ and `j`/`k` move the selection.
   - With a pane focused, they scroll that pane.
   - From any pane, `Shift+↑/↓` changes the selected item without moving focus.
5. **Full screen:** `f` makes the focused pane, the list included, fill the terminal below the header. `f` or `Esc` brings the layout back. In full screen, `Shift+↑/↓` still changes the item, and the pane shows which item it is on (for example "#2509 · 1 of 2").
6. **Emphasis everywhere:** keys stand out from their descriptions, labels from values, and states that need attention are coloured by meaning, consistently on every screen (Step 2).
7. **Upgrade first:** move to Bubble Tea v2 and Lip Gloss v2 (`charm.land/bubbletea/v2` 2.4.1, `charm.land/lipgloss/v2` 2.1.1, current on 2026-12-16), with no visible change, before any pane work.

## Non-goals

- **Reviewing code in the TUI.** No review comments, no approving, no side-by-side view, no syntax highlighting. The PR pane is for seeing what changed. Open on GitHub (`P`) stays the way to review.
- **Saved layouts, resizable splits or mouse dragging.** The split is automatic.
- **New layouts for the other screens** (Overview, Campaigns, Teams, Supervisor and so on). They keep working as full screens; they get only the emphasis pass of Step 2.
- **Any factory (backend) change.** All the data already exists.

## Anti-goals: failure even if it works

- **The list loses its place.** Opening, closing or full-screening a pane, or a refresh, must never move the selection or reset its scroll.
- **A stale pane.** A pane showing one item while the list selects another. After a selection change, a pane that is still loading must say so ("Reading #2476…") and not show the old item's content.
- **Fast scrolling floods GitHub.** Moving quickly through the list must not fetch the issue and PR for every item passed.
- **A large diff freezes the TUI.**
- **Breaking small terminals.** A narrow or short terminal must still be usable.

## Constraints

- **Go client:** `synth`, released in lockstep with the controller. The TUI binaries are attached to each GitHub release, and the client supports the current controller and the one before it.
- **GitHub data comes straight from GitHub, as today.** `internal/githubissue` calls `api.github.com` with the user's `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token`, and works unauthenticated for public repositories. The PR pane uses the same token path:
  - the file list from `GET /repos/{o}/{r}/pulls/{n}/files`;
  - the diff text from the `patch` field of each file.
  No factory data is needed beyond the PR number the work item already carries.
- **Snapshot tests:** about 60 golden files in `clients/synth/internal/tui/testdata` pin every screen. The upgrade regenerates them once, and each pane step adds its own.
- **Colour:** keep `theme.go`'s rule. Leave the background and body text to the terminal, give every tone light and dark values, and keep the layout usable on 16-colour terminals. The focus border must not rely on colour alone, so it also changes the border style (for example thick versus thin).
- **Keys:** must not collide with today's bindings:
  - `a` attention, `p` campaigns, `m` agents picker, `[`/`]` pages;
  - `c` category, `s` sort, `v` changes, `n` needs you;
  - `o` browser, `y` copy, `P` open PR, `r` refresh, Space freeze, `/` find;
  - `H`, `S`, `C`, `T`, `t`, `w`, `F`, `I`, `O`.

## Approaches considered

1. **Upgrade to Bubble Tea v2 and Lip Gloss v2, then build the panes. Chosen by the Director.**
   - Version 2's renderer redraws only the cells that changed, so four live panes refreshing every few seconds don't flicker.
   - Its colour handling and layering help the borders, full screen and future overlays.
   - Upgrading first means the snapshots are regenerated once.
2. **Build the panes on version 1, and upgrade later.** Quicker to start, but it brings back the redraw problems version 1 has with several live regions, and regenerates every snapshot twice.
3. **Another framework,** such as `tview` or `ratatui`. Ruled out: it would discard the existing screens and tests, `tview` looks dated, and `ratatui` means a change of language.

## Design

### Step 1: the version 2 upgrade, with no visible change

- Move `clients/synth` to `charm.land/bubbletea/v2` and `charm.land/lipgloss/v2`, and to the version of Glamour and `charmbracelet/x/ansi` that goes with them.
- Follow the version 2 upgrade guides: key messages, `View`'s return type, and the adaptive-colour API. `theme.go`'s `tone(light, dark)` keeps its meaning.
- Regenerate every golden file and review the regenerations. Any difference other than escape sequences or whitespace is a defect.
- Ship on its own, as a separate pull request.

### Step 2: the emphasis pass across every screen

The audit rendered all 45 golden screens in colour, on a dark and a light terminal. Findings:

1. **Keys don't stand out.** `keycap` is `command` plus bold: the same colour on the same bar background as the description. So `d hide  i issue  m agents` reads as one run of text. This is true of every shared footer.
2. **Some footers skip the shared bar.** The Factories screen writes `↑/↓ select  Enter open  a add …` as plain text, with no bar and no key emphasis.
3. **Warnings in plain grey.** On the Teams screen, `Check-in: Late`, `Supervisor check-in overdue`, `Work owner stalled` and `Backlog observation is stale` all use the quiet tone, the same as harmless lines. On the Supervisor screen, `Actor: not bound` uses the heading tone.
4. **Labels and values look alike.** `Role: builder`, `Model: sonnet` and the Supervisor's `Grace period: 0 s` are one tone throughout. Only the work Details uses a label column.
5. **Headings compete with content.** Section headings (`Needs you`, `Team members`) and item names (`CB1`, `Console #7 …`) share the same bold blue, so the hierarchy is flat.
6. **Inconsistent progress bars:** teal on the Overview, pale blue on Campaigns.

**The rules, applied to every screen:**

- **The footer and help:** keys use `accent` bold on the bar, and descriptions use `quiet` without bold, with two spaces between hints. A key never shares the description's style. Every screen uses `commandBar`, including Factories.
- **Labels and values:** a label (`Role`, `Model`, `Check-in`) is `quiet`, and its value is the body text or a state colour. Where a screen lists fields, they are aligned in a label column, as in the work Details.
- **States by meaning:** one mapping from meaning to tone, shared by every screen:
  - needs action, late, overdue, stalled or stale: `alert`;
  - failed or refused: `danger`;
  - healthy or done: `ready`;
  - running: `accent`;
  - in review: `review`.
  Each keeps its words, so the meaning never depends on colour alone (NO_COLOR and 16-colour terminals).
- **Three heading levels:** the screen title, section headings and item names, each with a distinct style. The selected row keeps today's reverse highlight.
- **One progress bar style.**

**Proof:**
- the colour goldens: a test renders a representative set of screens with a TrueColor profile (dark and light), and pins the escape sequences;
- a test that fails if any footer hint's key and description render with the same style.

### Step 3: the pane layout, with Details and Issue

```
SYNTH CITY · main factory · v4.6                        2 active · observed 4 s ago
┌ Work · open · 2 ───────────────────────────────────────────────────────────────┐
│› #2509  PR #2510  active   B3   Supervisor Stop never completes when it ends…   │
│  #2476  PR #2505  active   B1   Record the review kind on head reviews, so a…   │
└────────────────────────────────────────────────────────────────────────────────┘
┌ Details  d ─────────┐┌ Issue #2509  i ──────────┐┌ PR #2510 · +86 −12  D ─────────┐
│State   verifying    ││Supervisor Stop never     ││▸ pane_hub.py          +31 −9   │
│Owner   B3           ││completes when it ends…   ││  test_pane_hub.py     +55 −3   │
│PR      #2510        ││## What happens           ││@@ -212,9 +212,14 @@           │
│Effort  42/240       ││The stale socket file…    ││-    return socket_path.exists()│
└─────────────────────┘└──────────────────────────┘└────────────────────────────────┘
↑↓ item  Tab pane  d details  i issue  D PR  L agent  f full screen  ? help
```

- **The list:**
  - it keeps today's columns, filters, pages and header;
  - with no pane open, it fills the screen as today;
  - with panes open, it gets the top part, at least 5 rows. The rest goes to the panes.
- **The panes:** they share the bottom width in a fixed order: Details, Issue, PR, Agent. Details is narrower because its content is short. Each pane has a border with its title, the item it shows and its toggle key.
- **What becomes a pane:**
  - **Details:** today's right-hand details column. `Enter`/`d` toggles it, as `d` does today.
  - **Issue:** today's full-screen issue reader becomes a pane on `i`, scrollable, with its comment pages.
  - **Observed changes** (`v`): stays a strip under the list, hidden while the panes need the room.
- **Following the selection:**
  - A selection change cancels the open panes' reads for the previous item.
  - It waits about 250 ms for the selection to settle, then starts the new reads. That way, holding ↓ fetches only the item the user stops on.
  - Results are cached per item for the session, with the refresh interval, so going back to an item shows it instantly.
  - The pane title always names the item its content belongs to.
- **Full screen (`f`):** the focused pane takes the whole area below the header, and the footer shows its keys.

### Step 4: the PR pane (`D`)

- **When it appears:** only when the selected item has a PR. For an item without one, the pane says "No pull request yet" and stays open.
- **The file list:** each file shows its path, shortened from the left when narrow, plus the added and removed line counts. `,` and `.` select the previous or next file. `[`/`]` stay page keys.
- **The diff:** the selected file's `patch`, coloured with the `ready` tone for additions and `danger` for removals. Hunk headers use `review`, and every line keeps its `+`/`-` sign, so it reads without colour too.
- **Missing diffs:** binary, very large or missing patches say so and link to GitHub (`o`).
- **Limits:**
  - one request, `per_page=100`: GitHub's maximum per page. Beyond 100 files, the pane says so and offers `o`.
  - If the response exceeds the client's 1 MiB read cap, the pane shows "Too large to show here" with `o`.
  - The diff renders lazily, only what's visible.

### Step 5: the Agent pane (`L`)

- It shows the owning agent's terminal output for the selected item, reusing `agent_preview.go`'s snapshot read path: read-only, with the same Director permission checks.
- "Live" means the snapshot is refreshed at the board interval, not the streaming watch, so no terminal emulator is built into the pane.
- It shows the tail of the capture. If the preview cap would cut the end, keep the newest lines instead.
- If the owner match isn't unique, it says "Several agents match; press `m` to choose".
- `m` still opens the agents picker to attach.
- With no owning agent, it says so.

### Small terminals

- Below 100 columns, only one pane shows at a time, the focused or last-opened one, under the list. The others count as open, and their titles show in a tab strip (`Details · Issue · PR`). `Tab` cycles through them.
- Below 20 rows, opening a pane goes to full screen.

### Help and footer

- `?` lists the pane keys.
- The footer shows only the keys that make sense for what has focus.

## Behaviour the builder asked about (Supervisor's calls)

- **Details replaces inspect mode.**
  - The Details pane follows the selection. The old pinned `inspection` (a single polled item with list keys disabled) is removed from the board.
  - **The jumps:** `a`, Enter in Needs you, and Enter in find select their item when it is on the current page. Otherwise the panes show it with "not in this list", and `Shift+↑/↓` returns to the list's order. (Paging is by opaque cursor, so loading "the page containing an item" would need a factory change; dropped during planning.)
  - **The Esc-back stack** survives for those jumps, and `d` recall is replaced by the Details toggle.
  - **`synth watch work ID`** stays as it is: details only, no list. Its `i`, `P` and `m` keep working.
- **Refresh:**
  - **The Details pane** refreshes with the board.
  - **The Issue and PR panes** read GitHub once per item, and are cached for the session for 5 minutes. Revisiting an item within those 5 minutes shows the cache instantly. After that it reloads, with "refreshing" in the title while it reads.
  - **`r`** reloads the focused pane. Space (freeze) pauses every pane.
  - **Keeping GitHub calls low:** the panes never poll GitHub at the board interval, which keeps them within GitHub's limit of 60 requests an hour without a token.
- **Keys:**
  - **The focused pane owns its keys.** The Issue pane keeps `c` comments, `[`/`]` comment pages and Space page down.
  - **The list's keys** (`c`, `s`, `t`, `w`, `/`, `[`, `]`, Space) act only while the list has focus.
  - **Always active:** `Tab`, `Shift+Tab`, `Shift+↑/↓`, `f`, `Esc`, the pane toggles (`d`, `i`, `D`, `L`), `?` and `q`.
  - The footer shows the focused pane's keys, then these global keys.
- **Branch and order:**
  - The work goes to the clients factory, on `release/v4.6` (the Director moved it into v4.6 on 2026-12-16). Five steps, in order, each as one or more pull requests: upgrade, emphasis, panes, PR pane, agent pane.
  - Step 1 is dispatched only when no other `clients/synth` item is in flight, and nothing touching `clients/synth` starts until it merges.
  - It raises `go.mod`'s Go version to whatever Bubble Tea 2.4.1 requires, along with the CI setup and release build.

## Left to the builder

- How the pane state is structured inside `model`, today a single struct with one field per panel.
- The exact split ratios and minimum widths, within the rules above.
- The pull request boundaries inside each step, as long as step 1 merges before any pane work.
- The snapshot test names, plus one golden for each:
  - the layout with 1, 2, 3 and 4 panes;
  - full screen;
  - the narrow tab strip;
  - a stale pane while loading;
  - a PR without a patch.

## Decisions the brainstorm made (for the Director to check)

- Layout B, with independent toggles and full screen on `f`: **the Director**.
- The PR pane is read-only, with a file list and a readable diff: **the Director**.
- Bubble Tea and Lip Gloss version 2 first: **the Director**.
- **My calls:**
  - the key letters `D` (PR) and `L` (live agent output), avoiding today's `p` and `a`;
  - `,` and `.` for files;
  - `Shift+↑/↓` to change the item from any pane;
  - the 250 ms settle delay;
  - the narrow-terminal tab strip;
  - the release: the clients factory, in v4.6 (Director, 2026-12-16);
  - the emphasis rules and the state-to-tone mapping in Step 2;
  - the builder-question answers above: inspect mode, refresh and caching, key ownership, the 100-file limit, the Agent pane's snapshot, and the branch and order.
