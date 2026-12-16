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
| `--category STATE` | `watch`, `work list` | `all` | One of `all`, `open`, `attention`, `review`, `active`, `queued`, `waiting`, `split`, `finished`, `unknown` |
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
| `↑`/`↓` or `j`/`k` | Select work item on the board, or scroll detail panel |
| `Enter` | Open details for the selected work item |
| `d` | Hide details or recall the last detail panel |
| `Esc` | Return to the previous view |
| `a` | Jump to the latest attention item |
| `t` | Filter board by team |
| `w` | Switch the selected team between its current campaign and all time |
| `c` | Cycle board category filter |
| `s` | Cycle sort order: `updated` → `status` (attention first) → `priority` (1 first, unreported last) |
| `/` | Search across pages by GitHub issue number within the current team, campaign and category filters |
| `[` / `]` | Previous / next workboard page |
| `n` | Open **Needs you** for the current team filter (`Enter` opens the referenced work item, agent list, or Supervisor panel) |
| `S` (`Shift+s`) | Observe a team's Supervisor check-ins and last report (read-only; requires `SYNTH_CITY_OPERATOR_TOKEN` and HTTPS or loopback) |
| `H` | Open the **Overview**: the controller's counts and each active campaign's progress (see below) |
| `p` | View active campaign progress by team (`r` refreshes) |
| `v` | Hide / show **Observed Changes** (hidden changes are still recorded) |
| `i` | Read the selected item's GitHub issue (`c` toggles comments, `[`/`]` pages comments, `r` refreshes, `o` opens in browser, `y` copies URL, `Esc`/`i` closes) |
| `o` | Open the selected GitHub issue in your default browser |
| `y` | Copy the selected GitHub issue URL to your clipboard |
| `m` | Open the live agent terminal picker |
| `r` | Refresh now |
| `Space` | Freeze / resume automatic polling |
| `?` | Show / hide keyboard help |
| `q` / `Ctrl-C` | Quit |

### Overview (`H`)

The Overview shows the same facts as the Android Overview. It only reads.

- **Freshness:** `Current` means the controller's observation is under one minute old. Otherwise it shows `Stale` and the age. After a failed refresh, the screen keeps the last overview and says so.
- **Counts:** the numbers come from the controller (`GET /api/v1/factory/overview`). The client never counts them again.
- **Active campaigns:** each campaign shows its team, selector and progress, for example `5 of 20 done`. Progress comes from the team's summary. A campaign without a unique team summary shows no progress.
- **Reads:** the Overview reads only `/api/v1/factory/overview`, the live campaign list and one team summary for each team in that list.

| Key | Action |
|---|---|
| `↑`/`↓` or `j`/`k` | Select a count |
| `Enter` | Open the workboard with that count's category (the total opens all work). The counts cover the whole factory, so the board shows all teams and clears the campaign scope. |
| `PgUp`/`PgDn` | Scroll a long screen |
| `r` | Refresh now |
| `Esc` or `H` | Return to the workboard. On the board that a count opened, `Esc` returns to the Overview. |

A controller older than 4.5 has no Overview route. The screen then says `Overview needs 4.5 or later`, and the workboard keeps working.

### Live agent terminal picker (`m`)

- `↑`/`↓` or `j`/`k` selects a discovered pane; `r` refreshes; `Esc` or `m` returns to the previous view.
- `v` opens a read-only pane preview without attaching (`↑`/`↓`, `j`/`k`, `PgUp`/`PgDn`, `g`/`G` scroll; `r` refreshes; `Esc` closes the preview).
- `Enter` attaches to the selected pane **read-only**.
- `w` attaches **interactively** so you can type into the pane (requires `SYNTH_CITY_OPERATOR_TOKEN` and an HTTPS or loopback controller).
- `Ctrl-]` detaches from a live terminal and returns to the agent list.
- Settings labeled **At launch** describe that pane's launch options; **Slot config** shows the current team slot configuration. Neither confirms in-session changes, and unreported subscription plans are not inferred.

## Security and credentials

- **Director key (`SYNTH_CITY_OPERATOR_TOKEN`):** Required only for read-only **Supervisor observation (`S`)** and **interactive terminal attachment (`w`)**. Sent in `X-Synth-City-Operator-Token`. (Note: the backend itself reads `OPERATOR_TOKEN` from `backend/.env`.)
- **HTTPS or loopback guard:** `synth` refuses to send `SYNTH_CITY_OPERATOR_TOKEN` over plain HTTP to any non-loopback host (`operator credentials require HTTPS or a loopback controller`). Use HTTPS or an SSH loopback tunnel (`ssh -L 8000:127.0.0.1:8000 ...` with `--server-name`).
- **Terminal tokens:** For interactive terminal attachment, `SYNTH_CITY_OPERATOR_TOKEN` is sent only to `GET /api/v1/agent-bridge/token`; the WebSocket uses the single-use `Sec-WebSocket-Protocol: deck-terminal.{token}` grant.
- **GitHub issue credentials:** Reading private GitHub issues (`i`) calls `api.github.com` directly using your local `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token --hostname github.com`. Those credentials are never sent to the Synth City controller, and the controller's Director key is never sent to GitHub.
- **Transport hardening:** `synth` does not follow HTTP redirects, caps Factory controller responses at 8 MiB (GitHub API responses at 1 MiB), and neutralizes untrusted terminal control and bidi sequences before rendering TUI views, GitHub issues, and pane previews (live attached terminals stream raw PTY output and reset terminal modes on detach).
