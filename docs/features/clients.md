# Client Previews (TUI and Android)

Alongside the primary React web UI, Albiex Synth City ships two preview clients in `clients/`:

- **`clients/synth`** — a Go terminal UI (TUI) and CLI for watching workboards, checking campaign progress and Supervisor reports, reading GitHub issues, and attaching to live agent terminals.
- **`clients/mobile`** — an Android-first Flutter app for factory monitoring, live terminal viewing and control of your own Supervisor. It signs in with GitHub to factories of v4.6 or later, over HTTPS.

::: info Preview status
Both clients are actively developed previews. They talk to the existing Synth City API without requiring additional backend services. Factory reads require a [signed-in user](/guide/users-and-team-directors). The TUI signs in with GitHub, or with a one-time code on the factory's own computer (`I`; `O` signs out), and then sends your session. The Android preview signs in with the GitHub device flow and keeps one read-only phone session for each factory. It needs Synth City 4.6 or later and HTTPS for a real factory, and it has no Director key field. See the [Roadmap](https://github.com/albiexai/synth-city/blob/master/ROADMAP.md).
:::

## Go TUI and CLI (`clients/synth`)

`synth` is a standalone Go binary (Bubble Tea TUI plus scriptable CLI subcommands) built from `clients/synth/`.

### Prerequisites and build

- **Go 1.26+** (`clients/synth/go.mod` targets `go 1.26.0`)
- A running Synth City controller (default `http://127.0.0.1:8000`)

```bash
cd clients/synth
make build      # outputs static binary at clients/synth/dist/synth
make test       # runs go test ./...
```

`make release` builds `dist/synth-{linux,darwin}-{amd64,arm64}` and `dist/SHA256SUMS` locally.

### Commands

```bash
# Live workboard (interactive terminal required)
./dist/synth [watch] [--team ID] [--category STATE] [--interval 5s]

# Follow a single Factory work item ID (not a GitHub issue number)
./dist/synth watch work ID [--interval 5s]

# Scriptable single-page list or work-item detail (optional raw JSON)
./dist/synth work list [--team ID] [--category STATE | --attention] [--cursor TOKEN] [--json]
./dist/synth work show ID [--json]
```

Key flags:

- `--server URL` — controller HTTP(S) origin only (default `http://127.0.0.1:8000`; rejects URLs containing credentials, paths, queries, or fragments). Note that `synth` uses `--server`, not `SYNTH_CITY_URL`.
- `--server-name NAME` — label shown in the watch header (handy when connecting over an SSH loopback tunnel).
- `--category` — `all`, `open`, `attention`, `review`, `active`, `queued`, `waiting`, `split`, `deferred`, `finished`, or `unknown`.
- `--interval` — polling interval in watch mode (default `5s`, minimum `1s`).

### TUI views and shortcuts

Press `?` inside `synth` for the live keyboard legend:

- **Workboard & detail:** `↑`/`↓` (`j`/`k`) to move the selection or scroll the focused pane, `Enter` or `d` to show/hide the Details pane, `t` to filter by team, `c` to cycle category, `s` to cycle sort (`updated` → `status` → `priority`), `/` to search across pages by GitHub issue number, `[` / `]` to paginate, `a` to jump to latest attention, `v` to toggle **Observed Changes**, `Space` to freeze/resume polling, and `r` to refresh.
- **Needs you (`n`):** Team-scoped action list; `Enter` jumps directly to the referenced work item, agent pane picker, or Supervisor panel.
- **Campaign progress (`p`):** Active campaign progress by team (`r` refreshes).
- **Supervisor (`S` / `Shift+s`):** A team's Supervisor check-ins and last report (`GET /api/v1/agent-teams/presets/{id}/supervisor`), and for its owner the managed controls: Watch, Type, Launch, Stop, Restart and Reconnect. It uses your session. Against a v4.6 controller with sign-in off, it requires `SYNTH_CITY_OPERATOR_TOKEN` and an HTTPS or loopback controller.
- **Setup proposals (Supervisor panel, `P`):** Signed-in admin owners can review their Supervisor’s open proposal. Read every page with `PgDn`. Press `A` on the final page to approve the displayed ID and full hash, or `D` to decline. Resize or reopen resets review coverage. Wait for each page to display. After an unclear decision, `r` reads the original proposal ID without repeating the decision. Press `r` to read setup progress. Start team members separately after setup completes. Proposal keys are unavailable in an attached terminal.
- **Panes (`d`, `i`, `D`, `L`):** Four panes open under the list and follow the selected item: Details (`d` or `Enter`), the Issue (`i`), the pull request's files and diff (`D`), and the newest output of the item's agent (`L`). `Tab` and `Shift+Tab` move focus, `Shift+↑`/`↓` change the item from any pane, `f` fills the screen with the focused pane, `Esc` closes it, and `r` reloads the Issue and PR panes (in the PR pane, `.` and `,` pick a file). In the Agent pane `r` looks for the agent again. In the list and in Details, `r` refreshes the board, and `/`, `c`, `s`, `t`, `w`, `[`, `]` and `Space` act on the board only when the list has focus (the Issue pane uses `c`, `[` and `]` for its comments, and `Space` pages down in the Issue, PR and Agent panes). GitHub answers are kept for 5 minutes. The Agent pane only reads: it shows what the controller's preview returns, and `r` looks for the agent again. Below 100 columns one pane shows at a time. See the [client README](https://github.com/albiexai/synth-city/blob/master/clients/synth/README.md#panes).
- **GitHub issue reader (`i`, `o`, `y`):** Reads the linked GitHub issue directly from `api.github.com` (in the Issue pane, `c` toggles comments, `[`/`]` pages comments, `o` opens in browser, `y` copies URL). Private issues use your local `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token --hostname github.com` — never the controller's Director key.
- **Live agent terminals (`m`):** Lists live agent panes for the current scope. Press `v` for a non-attaching preview (`Esc` returns), `Enter` to attach **read-only**, or `w` to attach **interactively** (an admin session; against a v4.6 controller with sign-in off, `SYNTH_CITY_OPERATOR_TOKEN` and HTTPS or loopback). Press `Ctrl-]` to detach back to the agent list.

### Security boundary (`clients/synth`)

- Authenticated controller calls send the signed-in session in `X-Synth-City-User-Session`. `synth` sends `SYNTH_CITY_OPERATOR_TOKEN` only to a v4.6 controller with sign-in off: as `X-Synth-City-Operator-Token`, and only on protected calls (Supervisor `S` and interactive terminal token issuance `w`).
- **HTTPS or loopback enforcement:** `synth` refuses to transmit `SYNTH_CITY_OPERATOR_TOKEN` over plain HTTP to non-loopback hosts. Use HTTPS or an SSH loopback forward.
- For interactive terminal attachment, a credential is sent only to `/api/v1/agent-bridge/token`; the WebSocket uses the short-lived `Sec-WebSocket-Protocol: deck-terminal.{token}` grant. An interactive ticket requires admin authority. See [Security model](/guide/security#live-terminals-and-attachments-agent-bridge) for read-only and attachment tickets.
- Redirects are disabled (`http.ErrUseLastResponse`), Factory controller responses are capped at 8 MiB (GitHub API responses at 1 MiB), and untrusted control and bidi sequences are neutralized before rendering TUI views, GitHub issues, and pane previews (live attached terminals pass raw PTY output and reset terminal modes on detach).

See [`clients/synth/README.md`](https://github.com/albiexai/synth-city/blob/master/clients/synth/README.md) for the complete reference.

## Android Preview (`clients/mobile`)

`clients/mobile` is an Android-first Flutter app (**iOS is not configured**) for factory observation and for control of your own Supervisor.

::: info Connecting the Android app
The Android app has **no Director key input**. It signs in with the GitHub device flow and keeps a phone session for each factory, encrypted with the Android Keystore. The session is read-only unless you choose **Allow control** at sign-in. Then it can start, stop, restart and type to your own Supervisor, and nothing else. A sign-in from before v4.7 stays read-only until you sign in again. A real factory needs v4.6 or later, HTTPS and GitHub sign-in; add it by scanning the QR code under **Installation → Settings in force**. For development, use a disposable local test controller over `adb reverse`, as below. A v4.7 controller refuses anonymous reads. Never expose a live controller on your LAN or weaken Android's cleartext network policy.
:::

### Prerequisites and quick run

- **Flutter 3.38.5+**, **JDK 17**, **Android SDK**, and an Android emulator
- Repository backend and frontend prerequisites installed (for the disposable test instance)

1. Start a disposable seeded test controller bound to loopback. `E2E_SIGNIN=1` adds sign-in with a fake GitHub:

   ```bash
   E2E_SIGNIN=1 E2E_NO_TMUX=1 E2E_PORT=18765 bash scripts/e2e-instance.sh
   ```

2. Forward the loopback port to the emulator and launch the app from `clients/mobile/`:

   ```bash
   cd clients/mobile
   flutter pub get
   adb -s "$EMULATOR" reverse tcp:18765 tcp:18765
   flutter run -d "$EMULATOR"
   ```

The default controller address is `http://127.0.0.1:18765`.

### Screens and capabilities

The bottom navigation bar switches between four tabs while preserving per-tab scroll and navigation state:

1. **Overview:** Observation age (distinguishing controller observation time from phone refresh time), scheduler/intake state, **Needs you** and **Why it needs you** previews, active campaign progress cards (`N of M done`, excluding issues closed without delivery), and category tiles.
2. **Work:** Defaults to **This campaign** when an unambiguous active campaign exists (or **All time**), with work cards showing repository, issue/PR chips (opening `https://github.com/...` externally without passing controller credentials), status, waiting reason, and owner.
3. **Teams:** Team roster descriptions, autonomy/pause status, cached Supervisor health observations, and **Team members** (role, harness, model, reasoning effort — missing names, roles, and harnesses show **Unknown**; missing models and reasoning efforts show **Not reported**).
4. **Campaigns:** Live and finished campaigns (with snapshot live/frozen provenance) and read-only stored retrospectives (**View retrospective** on finished cards, reading stored pace summaries and final snapshots without triggering recomputation or GitHub reads).

**Live terminal viewer:** From **Teams → Team members** or an assigned work item's details, tap **Watch terminal** to open a read-only `80×24` terminal stream (landscape full-screen supported, toolbar text-size zoom with horizontal/vertical panning and **Fit terminal to width**). Watching never resizes the agent's terminal or sends input. Leaving the screen or backgrounding the app disconnects the stream. Only on your own Supervisor's terminal, with control, can you tap **Type**. Hold the phone upright to type: in landscape, the input line can be below the visible part. The arrow puts your text into the input line, and the **Enter** key sends it.

**Your Supervisor:** With a 4.7 factory and a sign-in that allows control, a team page offers **Launch Supervisor**, **Stop Supervisor** and **Restart Supervisor**.

- The launch form lists only teams that you direct. You choose the repository, harness, model, effort and permission mode. The phone never offers **Full access**: use the web app for it.
- The form says what the phone knows about the team's Supervisor. **Launch** is off while your Supervisor of that team runs, and for a team with another person's Supervisor.
- If no clear answer comes, the form says so and offers **Check again**. It does not send the launch a second time by itself.
- If the factory refuses a restart and a new launch can solve that, the form opens filled in, with the reason.
- You can also [chat with your Supervisor](/features/supervisor-chat) from Slack. Chat does not start a stopped Supervisor: start it here, on the web or with `synth`.

### Security and transport behavior (`clients/mobile`)

- **Cleartext policy:** Release builds forbid all cleartext HTTP (`cleartextTrafficPermitted="false"`). Debug builds allow cleartext HTTP **only** for `127.0.0.1` (`android/app/src/debug/res/xml/network_security_config.xml`); any other host requires HTTPS with a trusted certificate.
- **Screen protection:** From the first live terminal watch until the Android activity is destroyed, the app sets Android `FLAG_SECURE` to block screenshots and Recents previews.
- **Saved factories:** Up to 8 factories are saved locally with their address, identity, sign-in state and timestamps, in storage that Android excludes from backup. Each factory's read-only session is kept apart from the others, encrypted with the Android Keystore on an unlocked Android 9 or later device, and is also excluded from backup. Removing a factory tries to sign out at its address first. Work counts and observations are not stored.
- **Auth and rate limits:** A `401` clears the affected factory's session and the displayed observations, and asks you to sign in again, without retrying. A `429` pauses reads across all screens for that factory for `Retry-After` (defaulting to 1 minute if missing/invalid, capped at 1 hour).

See [`clients/mobile/README.md`](https://github.com/albiexai/synth-city/blob/master/clients/mobile/README.md) for emulator verification and brand/token regeneration scripts.

## See also

- [Live sessions (Agent Bridge)](/features/agent-bridge)
- [Security model](/guide/security)
- [Environment variables and configuration](/reference/environment-variables)
- [Roadmap](https://github.com/albiexai/synth-city/blob/master/ROADMAP.md)
