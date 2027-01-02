# `synth` — Synth City Terminal Client (Preview)

`synth` is a preview Go CLI and terminal UI (Bubble Tea) for observing an Albiex Synth City controller, inspecting work items and campaign progress, reading linked GitHub issues, and attaching to live agent `tmux` terminals via Agent Bridge.

## Prerequisites

- **Go 1.26+** (`go.mod` targets `go 1.26.0`)
- A running Albiex Synth City controller (defaults to `http://127.0.0.1:8000`)
- Optional: local GitHub credentials (`GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth login`) if you want `i` to read private GitHub issues

## Install a release build

Each GitHub release attaches static binaries, so you do not need Go. The assets are `synth-linux-amd64`, `synth-linux-arm64`, `synth-darwin-amd64`, `synth-darwin-arm64` and one checksum file, `synth-SHA256SUMS`.

Download the binary for your system and `synth-SHA256SUMS` from the release page, then check the binary before you run it:

```bash
# Linux (use your binary's name)
grep synth-linux-amd64 synth-SHA256SUMS | sha256sum -c -
# macOS (use your binary's name)
grep synth-darwin-arm64 synth-SHA256SUMS | shasum -a 256 -c -

chmod +x synth-linux-amd64    # use your binary's name
./synth-linux-amd64 --version
```

The `grep` keeps only the line for your own binary, so the check does not ask for the files you did not download. The check command ends with a failure status, and prints `FAILED`, if the binary does not match. Run the binary only when it prints `OK`.

`--version` prints `synth` and the release version on its first line, for example `synth 4.6.0`.

## Build and test

From `clients/synth/`:

```bash
make build      # builds static binary (CGO_ENABLED=0) at dist/synth
make test       # runs go test ./...
```

Optional overrides and local release artifacts:

```bash
make build OUT=/usr/local/bin VERSION=4.4.4
make release    # builds dist/synth-{linux,darwin}-{amd64,arm64} and dist/SHA256SUMS locally
```

`make release` writes binaries and `SHA256SUMS` locally; it does not tag or publish releases.

## Usage

```bash
# Open the live workboard (requires an interactive terminal)
synth [watch] [--team ID] [--category STATE] [--interval 5s]

# Follow a single Factory work item ID (not a GitHub issue number)
synth watch work ID [--interval 5s]

# Print one page of work items as a table or raw versioned Factory JSON
synth work list [--team ID] [--category STATE | --attention] [--cursor TOKEN] [--json]

# Print a single work item summary or raw versioned Factory JSON
synth work show ID [--json]
```

Flags may appear before or after the subcommand (for example `synth --server http://127.0.0.1:8000 work list --json`).

### Sign in

`synth` uses its own session for each factory.

1. Run `synth sign in`, or press `I` on the workboard.
2. Open the address it prints and enter the code it shows.
3. Approve with an admitted GitHub account.

On the factory's own computer you can use a local code instead. The server address must be `localhost` or a loopback address.

1. Run `synth-city sign-in` there. The code works once.
2. Run `synth sign in`, or press `I` on the workboard.
3. Type or paste the code, then press Enter. `synth sign in` shows nothing. The workboard shows one dot for each character.

With both ways, press Enter with no code for GitHub. A local code is never a flag, an argument or an environment variable. Ctrl+Z and Ctrl+W do nothing at the `synth sign in` prompt.

If you quit the workboard while it checks a code, it first waits for the answer and signs the new session out.

The session is kept in `$XDG_CONFIG_HOME/synth/sessions.json` (default `~/.config/synth/sessions.json`) with permissions `0600`, for that controller only. With a session, the client never sends `SYNTH_CITY_OPERATOR_TOKEN`, and says once that it ignores it. Without a session, it sends the token only to a v4.6 controller with sign-in off. `synth sign out`, or `O`, signs out.

### Remember and switch factories

With saved factories, `synth` and `synth watch` start in **Factories**.
With an empty list, they open the default workboard.
Use `--server URL` to open a workboard directly.
Other commands keep their existing server selection.

1. Press `F` on the workboard to open **Factories**.
2. Press `a` to add a factory.
3. Enter an HTTPS address with an optional port. HTTP is available only on loopback.
4. Press Enter to check the address. The client reads only public `GET /api/v1/auth/status` at this step.
5. Check the full origin (scheme, host and port).
6. Press `y` to save it. Press Esc to cancel.

Use the arrow keys to select a factory. Press Enter to open its workboard.
**Signed in** means the client has a local session for that origin.
The list uses the host name until the client verifies a factory name after sign-in.

If two addresses report the same instance, the client offers to add the new address separately.
Confirmation clears any local session at the new address. The client never transfers a session.
The next prompt lets you keep or remove the old address.

Press `r` to remove the selected factory. Press `y` to confirm.
Press `n` to cancel.
If you have a saved session, the client tries to sign out on that controller first.
The client then removes the local entry and session for that address.
This also applies when you remove an old address.
If sign-out fails or the controller is unreachable, local removal continues.
The client warns you that the controller session stays valid until it expires.

The client saves the list in `factories.json` beside `sessions.json`. Both files use permissions `0600`.

### Flags

| Flag | Commands | Default | Description |
|---|---|---|---|
| `--server URL` | all | `http://127.0.0.1:8000` | Controller HTTP(S) origin only (no userinfo, path, query, or fragment) |
| `--server-name NAME` | `watch`, `watch work` | controller host / local hostname | Display name shown in the watch header (useful over SSH port forwards) |
| `--team ID` | `watch`, `work list` | all teams | Filter by positive team preset ID |
| `--category STATE` | `watch`, `work list` | `all` | One of `all`, `open`, `attention`, `review`, `active`, `queued`, `waiting`, `split`, `deferred`, `finished`, `unknown` |
| `--attention` | `watch`, `work list` | `false` | Shorthand for `--category attention` (conflicts with other `--category` values) |
| `--cursor TOKEN` | `work list` | none | Pagination cursor from the previous page (pass with the same filters) |
| `--interval DURATION` | `watch`, `watch work` | `5s` | Polling interval (minimum `1s`) |
| `--json` | `work list`, `work show` | `false` | Write raw versioned Factory JSON to stdout (errors go to stderr) |
| `--version` | all | — | Print the TUI version, the last known controller version and the supported range offline |
| `--help`, `-h` | all | — | Show usage and keybindings |

### Controller versions

Press `?` in watch to see both versions. A release supports its own minor version and the previous minor version within the same major version. For example, TUI 4.6 supports controllers 4.5 and 4.6. A warning tells you which component to update. With a `dev` build, the check is advisory only.

Watch checks `/health` at startup. Work list and show also check after a successful read or a schema error. With a stored session, the client can also read `controller_version` from `/api/v1/auth/me` if needed. If the controller omits its version, watch shows **Unknown** and makes no compatibility claim.

`synth --server URL --version` reads the last known version for that server from the user cache. The cache keeps only the version label per server. Live warnings never use cached versions.

## Interactive keyboard shortcuts

### Workboard and detail view

When you select a team, the board shows work for its active or finishing campaign. The header names the campaign. Press `w` to switch between **This campaign** and **All time**. The switch keeps the category and sort order and returns to the first page.

With no active campaign, the board shows all time and explains why. If the board cannot confirm the campaign, it keeps the last page with a disconnected status. Without a previous page, it shows that the scope is unavailable. Press `w` to request all time. **All teams** and `synth work list` keep their existing filters.

| Key | Action |
|---|---|
| `↑`/`↓` or `j`/`k` | Select work item on the board, or scroll the focused pane |
| `Enter` | Show or hide the Details pane for the selected work item (see [Panes](#panes)) |
| `d` | Show or hide the Details pane |
| `Esc` | Return to the previous view |
| `a` | Jump to the latest attention item |
| `t` | Filter board by team |
| `w` | Switch the selected team between its current campaign and all time |
| `c` | Cycle board category filter |
| `s` | Cycle sort order: `updated` → `status` (attention first) → `priority` (1 first, unreported last) |
| `/` | Search across pages by GitHub issue number within the current team, campaign and category filters |
| `[` / `]` | Previous / next workboard page |
| `n` | Open **Needs you** for the current team filter (`Enter` opens the referenced work item, agent list, or Supervisor panel) |
| `S` (`Shift+s`) | Open the team's **Supervisor**: check-ins and last report, and for its owner Watch, Type, Launch, Stop, Restart and Reconnect (uses your session; a v4.6 controller with sign-in off requires `SYNTH_CITY_OPERATOR_TOKEN` instead; HTTPS or loopback). With a v4.7 controller, Launch also asks for a permission mode, and `R` also restarts your last failed or lost Supervisor when the controller offers it. With a v4.8 controller, Launch and Restart show its warning about a critical host problem; you can still go on |
| `H` | Open the **Overview**: the controller's counts and each active campaign's progress (see below) |
| `p` | View active campaign progress: a page with Needs you, Progress, Under way, Next, Longest chain left, Just delivered and Not started for one campaign. Several campaigns add a line of tabs, and `←/→` changes the campaign. `Tab` moves between Needs you, Under way, Next and Longest chain left, and `↑/↓` or `j/k` selects a row. `Enter`, `i`, `D`, `L` and `o` open the row’s details, issue, pull request, agent or browser page, and `Esc` returns (`r` refreshes) |
| `v` | Hide / show **Observed Changes** (hidden changes are still recorded) |
| `i` | Show or hide the Issue pane: the selected item's GitHub issue (`c` toggles comments, `[`/`]` pages comments, `r` reloads, `o` opens in browser, `y` copies URL). In `synth watch`, `i` opens the issue full screen (`Esc`/`i` closes) |
| `D` | Show or hide the PR pane: the pull request's files and diff (`.`/`,` select a file, `o` opens the files page) |
| `L` | Show or hide the Agent pane: the newest output of the item's agent (read-only; `r` looks for the agent again) |
| `Tab` / `Shift+Tab` | Move focus through the list and the open panes |
| `Shift+↑`/`↓` | Select another item from any pane |
| `f` | Make the focused pane fill the screen; `f` or `Esc` returns |
| `o` | Open the selected GitHub issue in your default browser |
| `y` | Copy the selected GitHub issue URL to your clipboard |
| `m` | Open the live agent terminal picker |
| `r` | Refresh now |
| `Space` | Freeze / resume automatic polling |
| `?` | Show / hide keyboard help (`↑`/`↓`, `PgUp`/`PgDn`, `Home`/`End` scroll it when it is longer than the screen) |
| `q` / `Ctrl-C` | Quit |

### Panes

Press `d`, `i`, `D` or `L` on the board to open a pane under the list. Each pane shows one thing for the selected item, and follows the selection as you move.

| Pane | Key | Shows |
|---|---|---|
| Details | `d` or `Enter` | The item's facts, as before |
| Issue | `i` | The linked GitHub issue, and its comments with `c` |
| PR | `D` | The pull request's files, and the diff of the selected file |
| Agent | `L` | The newest output of the agent that owns the item |

Opening a pane from the list leaves focus on the list. Opening it from another pane moves focus to the new pane.

- **Layout.** The list takes the top of the screen, and the open panes sit side by side below it. Below 100 columns, one pane shows at a time, with a tab strip above it. Below 20 rows, one pane fills the whole body.
- **Focus.** `Tab` and `Shift+Tab` move focus through the list and the open panes. `Shift+↑`/`↓` select another item from any pane, and focus stays where it is. The pane with focus has a thick border and a `▶` before its title, so it is clear without colour.
- **Full screen.** `f` makes the focused pane, or the list, fill the screen. `f` or `Esc` returns. Below 20 rows a pane already fills the screen, so `f` does nothing there.
- **Close.** `Esc` closes the focused pane. With the list focused, it closes the first open pane in the order Details, Issue, PR, Agent. After a jump (`a`, **Needs you** or find), `Esc` goes back to the earlier selection, focus and full screen.
- **Scroll.** `↑`/`↓` (`j`/`k`), `PgUp`/`PgDn`, `Home`/`End` (`g`/`G`) scroll the focused pane. A pane that is cut off says `▲ more above` or `▼ more below`.
- **Reads.** A pane waits 250 ms for the selection to stop, so holding `↓` reads only the item where you stop. GitHub answers for the Issue and PR panes are kept for 5 minutes, and an old entry shows with `refreshing` in the title. `r` reloads the Issue and PR panes. In the Agent pane it looks for the agent again and reads its output. In the list and in Details, `r` refreshes the board. A GitHub rate limit stays on screen until the 5 minutes pass or you press `r`. Freezing the board (`Space`) holds the reads.
- **PR pane.** `.` selects the next file and `,` the previous one. `o` opens the pull request's files page in your browser. The pane reads up to 100 files and says `Showing 100 of N files` for a larger pull request. A file with no diff, or a pull request that is too large, says so. Added and removed lines keep their `+` and `-`, so they read without colour.
- **Agent pane.** The pane only reads: it never types into the agent. It shows what the controller's preview returns, the newest 512 lines at most, and says `[earlier output omitted]` when it cut. It finds the agent by the item's team and owner slot, and says `No agent terminal for this item` or `Several agents match; press m to choose` when it cannot. `r` looks for the agent again and then reads its output, so it finds an agent that was relaunched or started later. `m` opens the agent picker. The pane refreshes when the board refreshes.
- **List keys.** `/`, `c`, `s`, `t`, `w`, `[`, `]` and `Space` act on the board only when the list has focus. With a pane focused, they do not act on the board. The Issue pane uses `c`, `[` and `]` for its comments, and `Space` pages down in the Issue, PR and Agent panes.
- **Follow mode.** `synth watch work ID` has no panes. Its `i` still opens the issue full screen.

Colour is a second signal and never the only one. Failures are red, healthy and done states are green, running states are teal, and the words stay on screen. With `NO_COLOR` set, the screen has no colour and the focus marks, `+` and `-` still work. In a 256-colour terminal, such as tmux, error text is red in the dark and the light theme.

### Overview (`H`)

The Overview shows the same facts as the Android Overview. It only reads.

- **Freshness:** `Current` means the controller's observation is under one minute old. Otherwise it shows `Stale` and the age. After a failed refresh, the screen keeps the last overview and says so.
- **Counts:** the numbers come from the controller (`GET /api/v1/factory/overview`). The client never counts them again.
- **Active campaigns:** each campaign shows its team, selector and progress, for example `5 of 20 done`. Progress comes from the team's summary. A campaign without a unique team summary shows no progress.
- **Host (admins, controller 4.8):** `Host healthy`, or one line for each host problem, the last time away and the teams that are not started. A member sees no Host section; every user reads on a work item why it waits.
- **Reads:** the Overview reads `/api/v1/factory/overview`, the live campaign list and one team summary for each team in that list. For a signed-in admin it also reads `/api/v1/health/host`, and the team list when a team is not started. It reads the host again at most once a minute.

| Key | Action |
|---|---|
| `↑`/`↓` or `j`/`k` | Select a count |
| `Enter` | Open the workboard with that count's category (the total opens all work). The counts cover the whole factory, so the board shows all teams and clears the campaign scope. |
| `PgUp`/`PgDn` | Scroll a long screen |
| `r` | Refresh now |
| `Esc` or `H` | Return to the workboard. On the board that a count opened, `Esc` returns to the Overview. |

A controller older than 4.5 has no Overview route. The screen then says `Overview needs 4.5 or later`, and the workboard keeps working. A controller older than 4.8 has no host report: an admin then reads `This controller does not report the host. Update it to v4.8.`

### Live agent terminal picker (`m`)

- `↑`/`↓` or `j`/`k` selects a discovered pane; `r` refreshes; `Esc` or `m` returns to the previous view.
- `v` opens a read-only pane preview without attaching (`↑`/`↓`, `j`/`k`, `PgUp`/`PgDn`, `g`/`G` scroll; `r` refreshes; `Esc` closes the preview).
- `Enter` attaches to the selected pane **read-only**.
- `w` attaches **interactively** so you can type into the pane (requires your session, or `SYNTH_CITY_OPERATOR_TOKEN` with a v4.6 controller that has sign-in off, and an HTTPS or loopback controller).
- `Ctrl-]` detaches from a live terminal and returns to the agent list.
- Settings labeled **At launch** describe that pane's launch options; **Slot config** shows the current team slot configuration. Neither confirms in-session changes, and unreported subscription plans are not inferred.

### Supervisor terminal (`S`, then `w` or `t`)

- **Size.** The terminal keeps the size of the Supervisor's pane, not the size of your window. It never changes the pane.
- **Small window.** You see the part of the pane around the cursor. Make the window larger to see more. Rows never wrap.
- **Mouse wheel.** Some terminals send the wheel as arrow keys on this screen. `synth` asks your terminal for this setting (mode 1007). When it is on, `synth` turns it off while the view is open. A terminal that does not report it stays as it is: in `kitty`, the wheel still sends arrow keys.
- **Limits.** Your terminal keeps no scrollback of this view. Mouse reports, the window title, clipboard writes and extended keyboard modes of the pane do not reach your terminal.
- **Older controllers.** A controller that does not tell the size, such as v4.6, works as before: the output goes to your window as it is.
- `Ctrl-]` returns to the Supervisor screen.

## Security and credentials

- **Sign-in session:** A v4.7 controller requires sign-in. Authenticated controller HTTP requests carry your session in `X-Synth-City-User-Session`, and the Director key is ignored. Public reads before sign-in, such as `GET /api/v1/auth/status`, carry no credential. See [Sign in](#sign-in).
- **Director key (`SYNTH_CITY_OPERATOR_TOKEN`):** For a v4.6 controller with sign-in off only. There, it is required only for **Supervisor observation (`S`)** and **interactive terminal attachment (`w`)**. Sent in `X-Synth-City-Operator-Token`. Before each such request, `synth` reads `/health` and needs a 4.6 version there; otherwise it asks for sign-in. A development web server that does not forward `/health` does not pass this check. (Note: the backend itself reads `OPERATOR_TOKEN` from `backend/.env`.)
- **HTTPS or loopback guard:** `synth` refuses to send `SYNTH_CITY_OPERATOR_TOKEN` over plain HTTP to any non-loopback host (`operator credentials require HTTPS or a loopback controller`). Use HTTPS or an SSH loopback tunnel (`ssh -L 8000:127.0.0.1:8000 ...` with `--server-name`).
- **Legacy agent terminals:** For interactive attachment to an agent terminal (`m`, then `w`), the credential (your session, or `SYNTH_CITY_OPERATOR_TOKEN` with a v4.6 controller that has sign-in off) is sent only to `GET /api/v1/agent-bridge/token`; the WebSocket uses the single-use `Sec-WebSocket-Protocol: deck-terminal.{token}` grant. Watching and typing into an owned Supervisor (`S`) use the dedicated Supervisor terminal instead.
- **GitHub issue credentials:** Reading private GitHub issues and pull request files (`i`, `D`) calls `api.github.com` directly using your local `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token --hostname github.com`. Those credentials are never sent to the Synth City controller, and the controller's Director key is never sent to GitHub.
- **Transport hardening:** `synth` does not follow HTTP redirects, caps Factory controller responses at 8 MiB (GitHub API responses at 1 MiB), and neutralizes untrusted terminal control and bidi sequences before rendering TUI views, GitHub issues, and pane previews (live agent terminals, and a Supervisor terminal with no pane size, stream raw PTY output; all reset terminal modes on detach).
