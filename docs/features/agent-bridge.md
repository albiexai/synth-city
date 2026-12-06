# Live sessions (Agent Bridge)

**Live sessions** (`/agent-bridge`, backed by the Agent Bridge API) discovers and manages local agent CLIs running inside `tmux`. It supports mixed Claude Code, Codex, GitHub Copilot CLI, OpenCode, Pi, Muse Code, Antigravity CLI, and isolated `oh-my-pi` sessions in the same view.

## Overview

The bridge performs a provider-aware `tmux` discovery pass and classifies each matching pane as `claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli`, `antigravity-cli`, or `omp-cli` (isolated test instance only). The UI can show all sessions together or filter to one provider.

Session cards include:

- Provider badge
- `tmux` target
- Current working directory
- Live preview
- Attach, fullscreen, image attachment, and kill controls

Agent Bridge also projects redacted Agent Mail state for each discovered pane: its matched member and repository, whether wake participation is enabled, and a wake state/reason. The state distinguishes wakeable, opted-out, stale, ambiguous, and unbound panes. A wake target is shown only after Agent Mail confirms that the pane has one fresh authenticated MCP binding and is actually wakeable. This projection is read-only; listing sessions does not synchronize observations or trigger a wake. Manual sessions are opted out by default, and only an operator can change participation through the Agent Mail API.

The terminal grid is shared across all supported harnesses. Read-only and interactive modes work the same way across every discovered pane.

Provider filters match the UI filter bar:

- **All agents** — mixed sessions across all registered harnesses
- **Claude Code** — Claude Code panes only
- **Codex** — Codex panes only
- **GitHub Copilot CLI** — GitHub Copilot CLI panes only
- **OpenCode** — OpenCode panes only
- **Pi** — Pi panes only
- **Muse Code** — Muse Code panes only
- **oh-my-pi** — `oh-my-pi` panes only *(isolated test instance)*
- **Antigravity CLI** — Antigravity CLI panes only

When Agent Team sessions are running, Live sessions also shows a team filter row. Team filters compose with provider filters, so selecting a team and a provider shows only matching session cards. Selecting a specific team also detaches any open terminal panes that do not belong to that team; it does not auto-attach that team's sessions or kill any `tmux` sessions. New sessions launched from Live sessions remain standalone and are not attached while a specific team filter is active.

The **Team lanes** action opens a fullscreen vertical-lane layout for a team (when **All teams** is active, clicking **Team lanes** opens a **Choose a team** menu first). Lane mode displays a sliding 4-lane window over all live team members ordered by slot position, without changing normal grid attachments. Use the member pill bar, the `‹` / `›` buttons, or `Alt+←` / `Alt+→` to shift the 4-lane window, and use the zoom control (`⤢`) to focus a single lane (press `Esc` once to restore the four lanes and a second time to return to the grid).

## Security and Director key controls

Live terminal streaming runs over a WebSocket PTY relay (`tmux attach-session`) authenticated with single-use 30-second tokens from `/api/v1/agent-bridge/token` (passed via `Sec-WebSocket-Protocol` with same-origin checks when `Origin` is present):

- **Read-only attach and preview** require no Director key.
- **Interactive terminal mode, spawning a session, killing a session, and pasting image attachments** require the Director key (`X-Synth-City-Operator-Token`). Agent Mail session tokens cannot enable interactive mode or kill sessions.

## Image attachments

From any attached terminal bar, open the image attachment dialog to upload an image (up to `BRIDGE_ATTACHMENT_MAX_BYTES`, default 10 MiB; retained `BRIDGE_ATTACHMENT_RETENTION_DAYS`, default 7 days), list or delete session attachments, and paste a prompt pointing the agent at the saved file path. Pasting into a session requires the Director key (or a matching authenticated Mail session for that pane via the `synth_city_attach_image_to_bridge_session` / `synth_city_paste_bridge_attachment` MCP tools). See the [Agent Bridge API](/api/agent-bridge).

## Live sessions in Work context

Work can open read-only session context. A terminal is selected only after a unique current team/slot/member/MCP-session match; ambiguous, offline or failed observations show filtered candidates without selecting a terminal. Navigation sends no input, launches nothing and claims no work. The contextual terminal is locked read-only.

Open manual Live sessions separately for standalone launch and explicit interactive controls. An offline actor's Teams link requires a current authenticated slot launch-plan review; it is not an automatic restart. Session controls, operator protection and provider-specific constraints are separate from factory observation. Native activity is not proof of progress on a particular issue.

See [Work](/features/work) and [Teams](/features/agent-teams).

## Keyboard Controls

Each terminal bar includes a keyboard shortcut chip. Click it to open the in-app shortcut reference; the dialog is available in the normal grid, single fullscreen, and team-lanes layouts.

When a bridge terminal is focused, press `Ctrl+Space` to arm the Agent Bridge leader. The hint overlay lists the available follow-up keys:

- `←` / `→` — focus the previous or next displayed pane, wrapping in on-screen order.
- `1`-`4` — jump to displayed pane 1-4; out-of-range numbers do nothing.
- `r` — toggle the focused pane between read-only and interactive mode.
- `Esc` — cancel the leader.

The displayed order is the grid attachment order, the team-lane slot order, or the single fullscreen pane. If the next key is not a shortcut, Agent Bridge forwards the `Ctrl+Space` terminal input and the following key in interactive mode; read-only panes intentionally drop input. Some OS or input-method configurations reserve `Ctrl+Space` before it reaches the browser.

## New Sessions

The **New Session** dialog starts with a provider choice (requires the Director key when configured) and supports standalone launches across all registered harnesses:

- **Claude Code:** plain session, worktree session, or resume session; Anthropic or Amazon Bedrock platform; optional model, reasoning effort, and skip-permissions.
- **Codex CLI:** new session (`codex --cd <directory>`), resume by session ID or `--last`, fork by session ID or `--last`; OpenAI or Amazon Bedrock platform (passing `model_provider = "amazon-bedrock"` and optional AWS region/profile without collecting AWS secrets); model and profile fields, sandbox, approval policy, web search, prompt seed, and explicit dangerous bypass mode.
- **GitHub Copilot CLI:** new session (`copilot -C <directory>`), resume by session ID or `--continue`; optional model, custom agent, context tier, reasoning effort, plan mode, remote control, prompt seed, and explicit permissive flags.
- **OpenCode CLI 2+:** new session or exact `--session <ses_...>` resume (`--standalone`), optional `provider/model` and skip-permissions (`--auto`).
- **Pi:** new session or exact project-local resume with model and prompt options.
- **Muse Code:** new session or `muse resume <session id>` with model, reasoning effort, and skip-permissions (`--yolo`).
- **Antigravity CLI:** standalone new session or exact `--conversation <id>` resume with optional model, effort, and `--dangerously-skip-permissions`.
- **oh-my-pi (isolated test instance only):** **New session** and **Resume a previous session** in the [isolated test instance](../guide/installation.md#oh-my-pi-isolated-test-setup), using the exact UUIDv7 or absolute session-file path for the same workspace (missing or mismatched files are refused; the stub takes a literal initial prompt and rejects a leading `@`).

## Terminals when agents run as another user

Albiex Synth City can run its controller and the agents as different OS users. Then `tmux` is a wrapper that starts tmux as the agent user, for example with `sudo`. Terminal lanes in Team lanes and Live sessions attach through that wrapper.

### What the relay does

- **Resize.** The relay makes its terminal the controlling terminal of the attach process. When the browser terminal changes size, including full screen and back, the kernel tells the attach process the new size. The relay sends no signal to the attach process.
- **Errors.** What the attach process or the wrapper writes to stderr goes to the backend log, up to a fixed size. It does not go into the terminal and it does not go to the browser. A failed resize is logged once for each terminal connection.
- **A failed attach.** If the attach process ends with a failure before it showed anything, the lane shows one fixed message and the connection closes. The cause is in the backend log. When `sudo` reported that it could not allocate its own pty, the message names the setup rule: "Could not attach to the terminal: sudo needs `!use_pty` for the agent tmux command. See the setup docs and the backend log." Every other failure, and an attach program that cannot be started, shows "Could not attach to the terminal. See the backend log." Neither message contains text from `sudo`.

### What you must set up: a command-scoped `!use_pty`

The attach command must run without a second pty. In the `sudoers` file, turn `use_pty` off for the agent `tmux` command only, and leave it on for everything else:

```text
Defaults!<the agent tmux command> !use_pty
```

Use the full path of the command that the controller runs through `sudo`. Do not turn `use_pty` off for all commands. Albiex Synth City does not change `sudoers`. The operator does.

Why. The relay terminal is the controlling terminal of the attach process. With `use_pty`, `sudo` then allocates its own pty and must hand it to the agent user, which needs the `CAP_CHOWN` capability. A service that runs with a limited capability set (no `CAP_CHOWN` and no `CAP_KILL`) cannot do that. `sudo` stops with `unable to allocate pty: Operation not permitted`, and the lane shows the message that names `!use_pty`. Without `use_pty` there is no second pty. The command runs on the relay terminal directly, and the kernel resize reaches it without a signal that `sudo` would have to relay.

### Checking a setup

To verify a cross-user `sudoers` rule in an isolated environment (never on a live installation), start the attach wrapper with the same capability limits as a hardened controller service:

```bash
setpriv --bounding-set=-all,+dac_override,+dac_read_search,+setgid,+setuid,+sys_ptrace \
  --reuid=<controller uid> --regid=<controller gid> --init-groups <command>
```

Attach through the wrapper with a private `tmux` socket, resize the terminal (fullscreen and back), and confirm that the pane resizes cleanly with no `sudo:` text in the terminal. A failed attach shows the fixed error message, and details appear in the backend log.

## Compatibility

The frontend route `/agent-bridge` is the primary route; `/cc-bridge` remains as a compatibility alias. The backend keeps `/api/v1/cc-bridge/*` for existing callers alongside `/api/v1/agent-bridge/*` for provider-aware clients.
