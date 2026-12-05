# oh-my-pi (omp) harness support: spike and design

Date: 2026-12-05. Issue: #2021 (part 1 of 3). Parts 2 and 3: #2022 (provider) and #2023 (Agent Mail and unattended safety).
Target: release/v4.4.4. Status: design for review. No product code changes in this item.

## Goal

Synth City runs oh-my-pi (`omp`, <https://github.com/can1357/oh-my-pi>, MIT) as a team member, under the new provider id
`omp-cli`, with the same supervision as Pi (`pi-cli`). omp is a fork of Pi. This spike answers the eight questions in
#2021 with evidence, and decides the launch command, the session and process identity rules, the Agent Mail route, the
unattended-safety controls, the activity signal, the auth route, and how much Pi code to share.

## Evidence classes

| Label | Meaning |
|---|---|
| **observed** | Seen in this spike's isolated run of omp 19.4.4 on Bun 1.4.5 (see [Spike environment](#spike-environment)). Probe ids P1–P8 refer to the runs in the [evidence record](#appendix-evidence-record). A stub model shows harness mechanics only, not real-model behaviour. |
| **source** | Read in the TypeScript source shipped in the npm packages `@oh-my-pi/pi-coding-agent`, `@oh-my-pi/pi-agent-core` and `@oh-my-pi/pi-ai` 19.4.4. Paths are relative to the package's `src/`. Not run. |
| **unknown** | Neither observed nor found in source. Must not be relied on. |

The omp README claims in #2021 were checked against 19.4.4. Two were out of date: omp **does** have a flag to skip
approvals (`--approval-mode yolo`, `--auto-approve`, `--yolo`), and the session base directory is defined in source
(below).

## Spike environment

- omp 19.4.4 (`npm pack @oh-my-pi/pi-coding-agent@19.4.4`, installed with `--ignore-scripts`; its native module ships
  as the platform package `@oh-my-pi/pi-natives-linux-x64` with no install script). `omp --version` prints `omp/19.4.4`.
- Bun 1.4.5 from `@oven/bun-linux-x64@1.4.5`. The package declares `"engines": {"bun": ">=1.4.4"}`; Node is not used.
- Every omp run happened inside an unprivileged user, network, PID and mount namespace (`unshare -r -n -p -f
  --mount-proc`), entered through `nsenter` and an inner `unshare --map-user/--map-group` back to the agent uid. The only
  link was `lo`; an outbound TCP connect failed with "Network is unreachable". The environment was `env -i` with `PATH`,
  a scratch `HOME`, `TERM` and `LANG` only. tmux ran as a private server on its own socket.
- The model was `scripts/runtime-kit/stub_provider.py` on `127.0.0.1`, declared to omp as a custom provider. A scratch
  wrapper also logged the **names** of the tools in each request, never prompt or argument text. Scripted turns served a
  fixed tool call (`ask`, `bash`, a Mail tool) followed by a text reply.
- Agent Mail ran the repository's real `backend/mcp_shim/agent_mail_server.py`, against a loopback recorder standing in
  for the Synth City API. The recorder logged method, path, payload keys and the `pid`, `provider` and `cwd` fields,
  never headers or tokens.
- Nobody signed in, no real model was called, and nothing touched the live factory. P1–P6 ran in one namespace and
  P7–P8 (review corrections) in a second one with the same manifest. Each teardown killed the namespace's PID 1
  after re-checking its command line, parent and start time; afterwards no process remained in the namespace.

Scratch configuration (the stub provider and the settings that keep the first-run wizard off):

```yaml
# <agentDir>/models.yml
providers:
  kitstub:
    baseUrl: http://127.0.0.1:18781/v1
    api: openai-completions
    auth: none
    models: [{id: stub, contextWindow: 32000, maxTokens: 1024}]
# <agentDir>/config.yml
setupVersion: 3
startup: {setupWizard: false, checkUpdate: false}
update: {auto: false}
telemetry: {otlpExportEnabled: false}
```

## Q1: the unattended launch command

**Decision:**

```text
omp --config <member overlay.yml>
    --trusted-extension <Synth City omp Agent Mail extension>
    --model <provider>/<model> [--thinking <level>]
    --approval-mode yolo
    --session-dir <pinned session dir>
    ( --session-id <uuid minted by Synth City> | --resume <absolute session file path> )
    -- <prompt>
```

run in the slot's working directory, in a tmux pane, with the member's `HOME` (no `--cwd` needed when the pane starts
in the directory; see Q2 for why resume must be validated first). The member environment adds `OMP_SKIP_SETUP=1`,
`OMP_AUTH_BROKER_URL`, `OMP_AUTH_BROKER_TOKEN` and `OMP_AUTH_BROKER_SNAPSHOT_TTL_MS=0` (Q7), and no provider key
variables. Real-provider launches are refused until the Q7 subscription-only gate holds; until then only the
isolated stub provider launches.

| Item | Finding | Class |
|---|---|---|
| Model | `--model provider/id` selects exactly; `provider/id:level` also sets thinking; `--provider` is "legacy" (`main.ts:1570-1628`). Every TUI probe used a stub provider (`--model kitstub/stub`, or a per-probe `kit…/stub` with a scripted turn). | source, observed |
| Effort | `--thinking off\|minimal\|low\|medium\|high\|xhigh\|max\|auto` (`thinking/cli-levels.ts:10`). The set matches Pi's `PI_THINKING_LEVELS` plus `auto`. | source |
| Approvals | `--approval-mode always-ask\|always-ask-cached\|write\|yolo`; `--auto-approve` and `--yolo` mean `yolo` (`cli/flag-tables.ts:114-115, 175, 237`; `main.ts:1875-1876`). The setting `tools.approvalMode` defaults to `yolo`, but the flag is explicit and does not depend on the member's settings. Under `yolo`, a `bash` tool call ran with no prompt (P6). | source, observed |
| Tool set | `--tools a,b` sets the active built-ins but **keeps MCP and extension tools**; `--no-tools --tools a,b` is strict and also disables MCP, extensions and LSP (`main.ts:1705-1712`; `sdk.ts:3112-3113, 4935-4947`). The launch does not pin `--tools`: the strict form would remove the Agent Mail extension, and `ask` is removed by setting instead (Q5). | source |
| Per-run settings | `--config <file>` loads "an extra config.yml-style overlay for this run (repeatable)" (`commands/launch-help.ts:63-64`; `main.ts:1860`). P4b–P6 applied `ask.enabled: false`, `mcp.shared: false` and `tools.commands: false` this way without touching the agent dir's `config.yml`. Synth City writes the member overlay; the Director's global omp config is never changed. | source, observed |
| First-run wizard | Shown in the TUI when the stored `setupVersion` is below 3, unless `OMP_SKIP_SETUP=1`, `startup.setupWizard: false`, a resume, or no TTY (`modes/view-model/setup/wizard.ts:20-29`). With the scratch `config.yml` above, no wizard, login or model-picker screen appeared in any TUI run (P1–P7b). Suppression through the overlay alone was **not** observed; the launch also sets `OMP_SKIP_SETUP=1`. | source, observed |
| Update check | Interactive runs fetch the latest version (5 s timeout) unless `startup.checkUpdate: false` (`main.ts:295-316, 2627`). | source |
| Home directory | A launch in `$HOME` without `--cwd`/`--allow-home` silently moves to `~/tmp`, `/tmp` or `/var/tmp` (`cli/startup-cwd.ts:6-46`). Team workspaces are never `$HOME`; the provider refuses that case. | source |
| Prompt | Positional arguments are prompts; `@file` arguments are file inputs (`cli/args.ts:253-260`). omp skips leading options and **dispatches the first positional that names a subcommand**, so `omp --model x login now` runs `omp login` (`cli-commands.ts:151-159, 211-235`). After `--`, everything is a prompt (`cli/args.ts:195-202`). The launch therefore always puts `--` before the prompt, and, as for Pi, refuses a prompt starting with `@`. | source |

Member overlay (decided; every key is from source. P4b–P7 applied `ask.enabled`, `mcp.shared` and `tools.commands`
through `--config`; the other keys were not applied through an overlay in the spike):

```yaml
ask: {enabled: false}          # Q5
mcp: {shared: false, enableProjectConfig: false}   # Q4
tools: {commands: false}
tui: {titleState: true}        # Q6 (#2022 activity signal)
startup: {setupWizard: false, checkUpdate: false}
update: {auto: false}
telemetry: {otlpExportEnabled: false}
```

`mcp.enableProjectConfig: false` matters for safety: omp reads MCP servers from project `.omp/mcp.json`,
`.claude/.mcp.json`, `.codex/config.toml`, `opencode.json` and `.mcp.json` with **no trust prompt**, and passes the
**full parent environment** to stdio servers (`discovery/*.ts`; `subprocess/worker-client.ts:233-247`;
`extensibility/extensions/types.ts:969-975`). A repository under work could otherwise start a server that inherits the
member's Synth City environment.

## Q2: session store and exact resume

| Item | Finding | Class |
|---|---|---|
| Agent dir | `~/<PI_CONFIG_DIR or .omp>/agent`; `PI_CODING_AGENT_DIR` replaces it; a profile (`OMP_PROFILE`) moves it under `profiles/` (bundled `pi-utils`). | source |
| Session dir | `<agentDir>/sessions/<bucket>/`, or `--session-dir` / `PI_CODING_AGENT_SESSION_DIR`. Bucket: a cwd under `$HOME` becomes `-<relative path with / \ : → ->`; under the OS temp dir `-tmp-<rel>`; otherwise `--<abs path>--` (`session/session-paths.ts:94-172`). P1's cwd under `/tmp` produced `-tmp-…-proj`. **This differs from Pi's encoding**; Synth City always passes `--session-dir`, as it does for Pi. | source, observed |
| File name | `<ISO time with : and . as ->_<session id>.jsonl`, for example `2026-12-05T18-00-39-024Z_01a2475d-7d70-762c-8e03-f0f8eb59bfd4.jsonl`. Ids are UUIDv7 (`session/session-manager.ts:177-198`). | source, observed |
| Line 1 | **Not the header.** A 256-byte, space-padded title slot: `{"type":"title","v":1,"title":…,"source":"auto","updatedAt":…,"pad":"   …"}`. | source, observed |
| Line 2 | The header: `{"type":"session","version":3,"id":"<uuid>","timestamp":"…","cwd":"<abs cwd>"}`. Optional fields include `parentSession` (forks). | source, observed |
| Entries | P1 wrote `model_change`, `thinking_level_change`, `custom`, `message` (user, assistant), `model_usage` and `title_change`. A new file is written only once an assistant message exists (`session-manager.ts:1894-1896`). | observed, source |
| Resume by id | `--resume <full id>` with a new prompt appended to the **same file** with the earlier turns in context (P2a: 2 user messages, then 4). | observed |
| Resume by path | `--resume <absolute .jsonl path>` with `--session-dir` pinned to its folder appended to the same file (P2d). Values containing `/` or ending in `.jsonl` are paths; others are case-insensitive id or file-name **prefixes** (`session/session-listing.ts:1989-2008`). | observed, source |
| Unknown id | `Error: Session "<id>" not found.` and exit code 1; no new session, no picker (P2b). A bare `--resume` opens the picker. | observed |
| Other cwd | Resuming from another directory **silently switches into the recorded cwd** (the process cwd became the session's directory in P2c) and left an empty bucket for the launch directory. If the recorded directory no longer exists, a TTY run asks "Move (re-root) it into the current directory? [Y/n]" (`main.ts:919-933`). | observed, source |
| Exact new id | `--session-id <lowercase uuid>` creates a new session with exactly that id when no file has it, and resumes when one exists in the pinned dir (`main.ts:1012-1034, 1377-1383`). | source |

**Decision (resume-identity rule):** Synth City never passes an id prefix and never lets omp search. Before a resume it
resolves the slot's stored id to exactly one `*_<id>.jsonl` in the pinned session dir, reads line 2 (not line 1), and
requires `type == "session"`, `id == <stored id>` and `cwd` equal to the slot directory after `realpath`. It then
passes the **absolute path**. Anything else is refused with a block code, as `resolve_pi_session` does. For a plain
launch, Synth City mints a UUIDv7 and passes `--session-id`, so the slot knows its session before the first turn. That
path is source-only and #2022 verifies it before relying on it.

## Q3: process identity

| Process | argv | `comm` | Session and group | Class |
|---|---|---|---|---|
| Member | `bun <prefix>/node_modules/.bin/omp --model … <prompt>` (argv[0] is `bun`, argv[1] the `omp` launcher path; argv is **not** rewritten) | `omp` (process title) | own process group; session of the pane shell | observed (P1, P4) |
| Daemon | `<bun path> <prefix>/node_modules/@oh-my-pi/pi-coding-agent/dist/cli.js __omp_worker_daemon` | `omp daemon` | its own session (`sid == pid`); reparented to PID 1; **outlives the member** (P1 exit); one per agent dir, shared by every omp process; later launches replaced it | observed |

`/proc/<pid>/exe` resolves to the Bun binary (read from the parent namespace). The member holds
`<configRoot>/run/session-owners/<session id>.lock` and writes `<session id>.draft.json` (`{"id","cwd","directories"}`)
next to it; `<agentDir>/terminal-sessions/pts-<n>` records the terminal's cwd and session file (observed).

**`comm` and the launcher shape do not identify a member.** `cli.ts:79` sets `process.title = "omp"` before any
command is dispatched, so every omp subcommand has `comm == "omp"`. `cli-commands.ts` lists about 40 subcommands,
including long-running ones (`auth-broker`, `auth-gateway`, `acp`, `join`, `collab`, `browser-relay`). P8 ran
`omp auth-broker serve --bind 127.0.0.1:<port>` from a pane: `comm` was `omp`, argv was
`bun <prefix>/node_modules/.bin/omp auth-broker serve --bind 127.0.0.1:<port>`, and it was in the pane shell's session,
exactly like a member (observed).

**Decision.** Two separate rules, as for the other harnesses:
- **Audit classification** (`classify_agent_argv`, `factory_audit_service`): an omp process is classified `omp-cli`
  only when its launcher argv (argv[0] basename `omp`, or argv[0] basename `bun` with argv[1] basename `omp` or ending
  in `/@oh-my-pi/pi-coding-agent/dist/cli.js`) is followed by options only up to `--`, and those options include
  `--session-dir` and one of `--session-id` or `--resume`, which only Synth City's launch passes together. This
  mirrors omp's own dispatch (`cli-commands.ts:151-159, 211-235`): any positional before `--` that names a
  subcommand or alias (about 60 names in `cli-commands.ts:29-341`, including `launch`, which Synth City never
  emits), `__omp_worker_daemon`, and `comm == "omp daemon"` are never a member. Classification is an audit label; it proves nothing about ownership.
- **Ownership proof** (`is_process_match` for a bound slot, native owner contact, observation pause): the process is
  the bound pane's descendant, classifies as above, its argv names the slot's pinned session dir and the slot's
  session id or exact session path, and that session file's header passes the Q2 check. A process that fails any part
  is not the slot's member, whatever its `comm`.
- **Negative controls for #2022's tests:** the P8 broker argv, `omp login`, `omp ps`, `omp acp`, the P1 daemon argv,
  and a member argv for another slot's session dir. Each must not classify as, or prove ownership for, the slot.
- Other installers (Homebrew, the `omp.sh` script, Nix, mise) were not observed; #2022 adds their argv only after
  observing them.
- The daemon is never treated as a member's process, never signalled by member teardown, and never used for pane
  binding. A Pi-style descendant check stops at the member process.

## Q4: Agent Mail route

Both routes were run with the real shim.

| Need | MCP route (project `.mcp.json`) | Extension route (`integrations/pi-agent-mail` in omp) |
|---|---|---|
| Loads | Yes: "Connected to MCP server: albiex-synth-city-mail." (P4a) | Yes, **unchanged**: `--trusted-extension <copy>/extension.ts` loaded; omp aliases the `@earendil-works/pi-coding-agent` import (`extensibility/legacy-pi-coding-agent-shim.ts`) (P4e) |
| Tool names | `mcp__albiex_synth_city_mail_<tool>`, capped at 64 characters: **7 of 56 names were truncated with a hash suffix**, for example `mcp__albiex_synth_city_mail_synth_city_request_work_ite_5x8mb7ra` (P4b). By default (`tools.commands: true`) MCP tools are not model tools at all but `bash` commands (P4a). | The catalog's exact names, `synth_city_*`, as top-level tools (P4e: 73 tools offered, all 56 Mail tools by name) |
| Tool parity | 56 of 56 (P4b) | The extension's own schema check (`listTools` against `manifest.ts` plus the private close tool) passed before registration (P4e) |
| Who registers | Default `mcp.shared: true`: the shim is a child of the shared **daemon**, and registration sent the daemon's pid (P4a). With `mcp.shared: false` it is a child of the member and sent the member's pid (P4c). | The member's pid, from the extension's child shim (P4e) |
| When | **Lazily**: tool lists come from omp's store "so a known server answers without its process running" (`mcp/client.ts:1-8`); P4b offered all 56 tools with no shim process and no registration, and P4c registered only when the first Mail tool ran. | **Eagerly** on `session_start`, before any tool call (P4e) |
| Pane binding | None in the shim beyond the parent pid | `TMUX_PANE` → pane pid → ancestor walk, plus a pane fence file (P4e wrote `<pane pid>-<start>.json` under `XDG_RUNTIME_DIR`) |
| Close | No `/agent/close` on exit; the shim's close tool exists only for `pi-cli` (`agent_mail_server.py:358-378`). Shim gone within 6–8 s of exit in both modes (P4a, P4c). | `session_shutdown` closes the generation (source: `extension.ts`); needs the shim's close tool, which is gated to `pi-cli` today |
| Heartbeat | The shim's own heartbeat thread (non-Pi providers, `agent_mail_server.py:1945-1947`) | The Pi path (`PROVIDER == "pi-cli"` branch) |

A real "ready" generation was not observed: the loopback recorder's reply is not a real registration, so the extension
reported "Agent Mail is unavailable or fenced" after its registration request. Authentication against a real backend was
therefore not exercised on either route.

**Decision: the extension route.** It registers eagerly with the member's pid, binds the pane, keeps the catalog's
tool names, closes its generation on shutdown, and is the code Synth City already maintains for Pi. The MCP route needs
three omp settings to be correct (`mcp.shared: false`, `tools.commands: false`, a server name of at most 15 characters to
avoid hashed names) and still registers only on the first Mail call. #2023 builds:
- an omp entry for the existing extension (shared files, provider value `omp-cli`), loaded with `--trusted-extension`
  so no other extension is discovered;
- the shim's provider gates (`PROVIDER == "pi-cli"`) widened to `omp-cli` for the close tool and heartbeat path, with
  the tool-catalog tests;
- a readiness probe that pins the supported omp version, as Pi's does.

## Q5: unattended safety

| Item | Finding | Class |
|---|---|---|
| `ask` in the TUI | A scripted `ask` call opened a form and **waited indefinitely**: after 51 s it still showed the form, and the pane title read `π !` (P5a). `ask.timeout` defaults to 0 (off); plan mode ignores it (`tools/ask.ts:622-624`). | observed, source |
| Removing `ask` | `ask.enabled: false` in the overlay removed `ask` from the offered tools; a forced `ask` call returned "Tool ask not found" and the turn continued (P5b). `ask` is registered only when the session can prompt a user (`tools/ask.ts:515-516`). | observed, source |
| Approvals | `--approval-mode always-ask` with a `bash` call showed the approval box and waited (P5c). `yolo` ran `bash` with no prompt (P6). Per-tool `tools.approval.<tool>: prompt` and `tools.restrictedFolders` still prompt under `yolo` (`tools/approval.ts:480-497`); the overlay sets neither. | observed, source |
| Other prompts | No project-trust or extension-trust prompt exists (`isProjectTrusted` returns true). A missing recorded directory on resume asks on a TTY (Q2), which Synth City's pre-launch check prevents. Plan-mode review prompts only when plan mode is on. | source |
| Defence in depth | An extension `tool_call` handler can return `{block: true, reason}` (`extensibility/shared-events.ts:453-466`). #2023 adds a block for `ask` in the omp extension, in case a setting is overridden. | source |
| Nudges | Typing a message while `ask` waits **interrupts** it ("Ask interrupted by message", P5a); the approval box says "type to deny and steer" (P5c). | observed |

Pane text for `recognize_native_input_wait` (observed):

```text
╭─ Ask ──────────────────────────
│ P5 pick A or B?
│ ❯ ○ A
│   ○ B
│   ○ Other: type your own
│   Submit
 ❓ 40s > …

╭─ Allow tool: bash ──────────────
│ Command: echo P5-bash-ran > p5-bash.txt
│ ❯ Approve
│   Approve bash for this session
│   Deny
│ ↑/↓ choose · ⏎ select · Ctrl+⏎/Ctrl+Q approve · ⎋ deny · Ctrl+O details · type to deny and steer
```

**Decision:** block, then detect. The overlay sets `ask.enabled: false`, the launch passes `--approval-mode yolo`, and
the extension blocks `ask` as a second layer. Detection still recognises `─ Ask ─`, `Allow tool:` and the `π !` title
and escalates as for Muse.

## Q6: activity observation

| Signal | Finding | Class |
|---|---|---|
| Pane title | `π <spinner>` while a turn ran (`π ⣄`, `π ⡆`), `π >` once idle, `π !` while waiting for input (P5a, P5c, P6). Controlled by `tui.titleState` (default on) (`utils/title-generator.ts`). | observed, source |
| OSC 7501 | omp emits `state=idle\|working\|blocked\|done\|error` program status (`utils/run-status.ts`, setting `terminal.programStatus`). | source |
| Session file | **Not written during a running tool call**: across an 8 s `bash` call the file's mtime and line count did not change, then grew at the end of the turn (P6). | observed |
| RPC mode | `--mode rpc` streams `agent_start`, `turn_start`, `turn_end`, `agent_end`, `session_settled` and tool events as JSON lines, but replaces the TUI, so it does not fit a tmux member. | source |
| Daemon mesh | The daemon keeps per-agent `status: running\|idle\|parked\|aborted`, reached over its socket only. | source |
| Extension hooks | omp has Pi's events: `agent_start`, `turn_start`, `message_*`, `tool_execution_*`, `agent_end`, `session_stop` (`extensibility/extensions/types.ts:2062-2140`). | source |

**Title under WSL (P7).** `utils/title-generator.ts:841-845` keeps the working title static on WSL
(`WSL_DISTRO_NAME`/`WSL_INTEROP`) and in VS Code. P6 ran with those variables stripped. P7 set dummy values: the title
was `π :` for the whole 8 s tool call and `π >` afterwards, and an approval box showed `π !` (P7b). So the working
mark is a spinner glyph **or** `:`; idle is `>`; waiting is `!` (observed).

**Decision, split so that #2022 does not depend on #2023:**
- **#2022 (no Mail, no extension):** the activity signal is the bound pane's title read through tmux
  (`#{pane_title}`): `π ` followed by `>` is idle, `!` is waiting for input, `:` or a braille spinner glyph is
  working, anything else is unknown. The member overlay pins `tui.titleState: true`. #2022's check: in the isolated
  runtime, with no extension loaded, a member running a long tool call reads working, then idle after the turn, and
  waiting while an approval box is open, both with and without the WSL variables.
- **#2023 (Mail extension):** adds the extension-written activity file, as `integrations/pi-agent-mail/activity.ts`
  does for Pi, read by an `omp` reader mirroring `pi_activity_service.py`. Pi's `agent_settled`, `ui_prompt_start`
  and `ui_prompt_end` were not found under those names in omp; #2023 maps them to `agent_end`/`session_stop` and
  `tool_approval_requested`/`resolved`. #2023's check: the file's working, idle and waiting states agree with the
  #2022 title signal on the same turns, and the title signal still works when Mail startup fails (the extension
  starts activity only after a successful Mail start, `extension.ts:27`).
- Session-file mtime alone is never used for working or idle.

## Q7: auth on the controller host

Not observed with a login: nobody signed in. P8 started a broker with no logins. Everything else is source
(`pi-ai` 19.4.4 unless noted).

**What omp does:**
- Logins live in the SQLite store `<agentDir>/agent.db`, table `auth_credentials` with a `credential_type` column
  (`auth/sqlite-credential-store.ts`). Refresh is fenced by a per-credential lease table (`auth/store.ts:122-140`).
- The **auth broker** (`omp auth-broker serve [--bind host:port]`, default `127.0.0.1:8765`) serves what is in its
  host's `agent.db`. It loads credentials only through `login`, `import` (OAuth only) and `POST /v1/credential`;
  `migrate` is a separate command that needs `--from-local`, and captures env keys only with `--include-env`
  (coding-agent `cli/auth-broker-cli.ts:143-163, 585-588, 663`). P8: `serve` wrote its bearer token to
  `<configRoot>/auth-broker.token` with mode `0600`.
- Clients read `GET /v1/snapshot` with `Authorization: Bearer <token>`. An empty token list disables auth
  (`auth-broker/server.ts:110-118, 858`). Each entry carries `provider` and `credential.type`, `api_key` or `oauth`
  (`auth/types.ts:290-308`).
- **What crosses the wire** (`auth/pool.ts:37-41`): an `api_key` credential is returned **unchanged, key included**.
  An `oauth` credential keeps its access token, expiry and account fields; its refresh token becomes the sentinel
  `__remote__`, and clients refresh through `POST /v1/credential/:id/refresh` (`server.ts:940-958`).
- **No OAuth-only mode exists** (`server.ts:61-88`; the upload schema accepts both types). No command lists stored
  credentials with their types (`auth-broker list` lists loginable providers).
- **Client cache:** the snapshot is cached at `<configRoot>/cache/auth-broker-snapshot.enc` (override
  `OMP_AUTH_BROKER_SNAPSHOT_CACHE`), AES-GCM with key `SHA-256(bearer token)`, mode `0600`, TTL 60 min
  (`auth-broker/snapshot-cache.ts:116, 339-350`; `types.ts:197`). `OMP_AUTH_BROKER_SNAPSHOT_TTL_MS=0` disables reading
  and writing it (`discover.ts:580-593`).
- **The broker is not exclusive.** With a broker configured, the client store is hybrid: broker plus the local
  `<agentDir>/agent.db` (`discover.ts:631-641`; `hybrid-store.ts:1-11`). The lookup order is "runtime → config → OAuth →
  login key → env → stored key" (`auth/cascade.ts:173, 291-360`). `getEnvApiKey` "Checks Bun.env, then cwd/.env, then
  ~/.env" (`env-api-key.ts:51-58`), so the **workspace's** `.env` is a credential source. Variable names come from each
  catalog provider's `envVars` (some providers list several names, picked in order) and from registry `envKeys`, which
  can be **computed resolvers** (Foundry, Vertex ADC and Bedrock probes) that read sources other than named variables
  (`env-api-key.ts:25-45`). `listProvidersWithEnvKey()` returns provider ids, not variable names (`:74-79`).
  `--api-key` and a `models.yml` `apiKey` rank above all of them. No setting turns env or `.env` lookup off.
- **The broker keeps serving after launch.** Connected clients receive later credential generations through the
  snapshot stream (`auth-broker/server.ts` `SnapshotStreamHub`, around `:645-650`), and the serializer keeps
  `api_key` entries unchanged. A check made at launch therefore says nothing about what a running member receives later.

**Decision: the subscription-only boundary is an implementation gate, and real-provider launches stay disabled until
it holds.** omp 19.4.4 cannot keep a member subscription-only by itself, and a check at launch cannot guarantee it for
a session's lifetime. So:

1. **Gate (owned by #2022).** `omp-cli` launches a member against a real provider only when both of these hold for
   the member's **whole session**. Until then #2022 ships the provider with real-provider launches refused (a block
   code); only the isolated stub provider can launch, and the capability matrix says so.
   - **(a) OAuth-only delivery.** Nothing the member can reach serves an `api_key` credential at any time. omp has no
     such rule, so this needs either an upstream omp option or a Synth City component in front of the broker that
     passes only `oauth` entries on every snapshot, stream frame and refresh reply, with tests for each path. Choosing
     and building that component is #2022's decision, under its own plan.
   - **(b) No static-key source.** Every credential source omp enables for the member passes a value-free exclusion
     check (names and types only, never values): the process environment, `<cwd>/.env` in the workspace, `~/.env`, the
     member's `models.yml`, its `agent.db` (`auth_credentials` type count) and the `--api-key` flag. The name set is the
     **union of every catalog provider's `envVars` and every registry `envKeys` name**, multi-name providers included,
     not `listProvidersWithEnvKey()`. Providers whose env fallback is a computed resolver (Foundry, Vertex ADC, Bedrock)
     are refused, because a name check cannot cover them. Because the workspace `.env` can change during a session,
     (b) also needs either proof from source that omp reads it only at startup, or a re-check before each model call;
     until one exists, (b) is not met.
2. **Launch check (necessary, not sufficient).** When the gate is met, every launch still reads the broker snapshot's
   `provider` and `credential.type` only, discards the rest without logging it, runs the (b) check, and refuses on any
   `api_key` entry, a missing `oauth` entry for the slot's provider, an unreadable broker, or any (b) failure. This
   check alone does **not** establish the boundary.
3. **Member boundary when the gate holds.** A member receives the broker URL and bearer token (launch secrets, never
   in argv, logs or published artifacts) and, through the filtered broker, OAuth **access tokens** and account metadata,
   never refresh tokens. The member environment sets `OMP_AUTH_BROKER_SNAPSHOT_TTL_MS=0`, so no snapshot is cached on
   disk. Any process holding the bearer token can read the same snapshot.
4. **Separate gate.** Whether each provider's subscription terms permit use from omp was **not reviewed** here (compare
   the Antigravity terms in [2026-11-15-antigravity-cli-harness-design.md](2026-11-15-antigravity-cli-harness-design.md)).
   That Director decision is independent of the gate above: both must be met before any real-provider omp member.

## Q8: what to share with Pi

| Area | Decision |
|---|---|
| Provider class | **Duplicate** as `providers/omp_cli.py` (`omp-cli`, "oh-my-pi", binary `omp`). The command, flags, session encoding, header line, daemon exclusion and argv shape all differ from Pi. |
| Session resolution | **Duplicate the shape** of `resolve_pi_session` with omp's rules: header on line 2, absolute path only, pinned `--session-dir`. |
| Launch contract and options | **Duplicate** in `launch_contract.py`, `launch_options.py` and `capabilities.py`: model `provider/id`, thinking levels as Q1, no Pi `platform=openrouter` requirement. |
| Agent Mail extension | **Share** `integrations/pi-agent-mail` (it loads unchanged, P4e). Add an omp entry and the provider value; keep one manifest generated from the real tool list. |
| Shim | **Share**; widen the `pi-cli` gates to `omp-cli` (#2023). |
| Activity reader | #2022: a **new** pane-title reader (Q6), with no Pi equivalent. #2023: **duplicate** `pi_activity_service.py` for the extension activity file, sharing Pi's file format. |
| Readiness and operations | **Duplicate** the Pi entries in `provider_readiness_service`, `provider_operations_service` and `pi_mail_readiness.py`, with a pinned omp version. |
| Frontend and TUI | New `omp-cli` entries alongside `pi-cli`, as #2022 lists. |

## Limits

- One omp version (19.4.4), one Bun version (1.4.5), one install method (npm into a prefix), Linux x86-64 only.
- A stub model only: no real-model behaviour, cost or rate limits. omp made extra model requests beyond the scripted
  turns: two tool-less requests per first turn (the auto-generated title, recorded as `title_change`), and in P5b two
  more requests carrying the full tool list after the scripted turn ended. Their cause was not identified. #2022 finds
  and disables any speculative or background turns before a real-model trial.
- Agent Mail ran against a loopback recorder, not a Synth City backend. Authentication, a ready generation, the
  activity file and `/agent/close` were not observed end to end.
- Not observed: `--session-id` for a new session, OSC 7501, the auth broker serving any credential (P8 only started
  it with no logins), sign-in, other installers' argv, and a `Move (re-root)` prompt.
- P4e first failed with "unavailable or fenced" because the spike's tmux used a relative socket path that the pane
  could not reach from the project directory (a harness artifact, not omp behaviour); the run above is after that fix.
- omp invoked `gh` during startup (it created `gh`'s device-id file in the scratch `HOME`); the purpose was not traced.

## Appendix: evidence record

Every run used omp 19.4.4 on Bun 1.4.5 (`omp --version` → `omp/19.4.4`; `bun --version` → `1.4.5`). Paths are
sanitized: `$SPIKE` is the scratch root, `$PREFIX` the npm prefix, `$REPO` this repository. Output is quoted, not
paraphrased, where it is shown.

### Setup

```text
npm pack @oh-my-pi/pi-coding-agent@19.4.4 @oh-my-pi/pi-agent-core@19.4.4 @oh-my-pi/pi-ai@19.4.4 --ignore-scripts
npm pack @oven/bun-linux-x64@1.4.5                      # bin/bun → "1.4.5"
npm install --ignore-scripts @oh-my-pi/pi-coding-agent@19.4.4   # in $PREFIX; "added 62 packages"
unshare -r -n -p -f --mount-proc --kill-child -- /bin/sh -c 'ip link set lo up && while :; do sleep 3600; done' <marker>
nsenter -t <anchor> -U -n -m -p --preserve-credentials --wd=<dir> -- \
  unshare --user --map-user=<uid> --map-group=<gid> -- \
  env -i PATH=<bun>:<$PREFIX/node_modules/.bin>:/usr/bin:/bin HOME=$SPIKE/home TERM=xterm-256color LANG=C.UTF-8 <command>
ip -o link                                   # "1: lo: <LOOPBACK,UP,LOWER_UP> …" only
bash -c 'exec 3<>/dev/tcp/1.1.1.1/443'       # "Network is unreachable"
python3 -I <wrapper> $REPO/scripts/runtime-kit/stub_provider.py --port <p> --log <log> [--script <turns.json>]
```

### Probes

| Probe | Answers | Command (in the namespace, in the private tmux pane) | Result |
|---|---|---|---|
| P1 | Q1, Q2, Q3 | `omp --model kitstub/stub --thinking off --approval-mode yolo 'P1 hello'` | Reply "stub reply from the isolated runtime kit"; no wizard. Tools offered: `ask, bash, edit, eval, glob, grep, read, task, todo, wait, web_search, write`. File `…/sessions/-tmp-…-proj/2026-12-05T18-00-39-024Z_01a2475d-7d70-762c-8e03-f0f8eb59bfd4.jsonl`; line 1 `{"type":"title","v":1,…,"pad":"   …"}`; line 2 `{"type":"session","version":3,"id":"01a2475d-…","timestamp":"2026-12-05T18:00:39.024Z","cwd":"$SPIKE/proj"}`. On `/exit`: "omp --resume 01a2475d-7d70-762c-8e03-f0f8eb59bfd4". |
| P2a | Q2 | `omp … --resume 01a2475d-7d70-762c-8e03-f0f8eb59bfd4 'P2 resumed by id'` | Same file; earlier turn shown; the stub's next request carried 4 messages. |
| P2b | Q2 | `omp … --resume 01a2475d-0000-7000-8000-000000000000 'P2 unknown'; echo EXIT=$?` | `Error: Session "01a2475d-0000-7000-8000-000000000000" not found.` / `EXIT=1` |
| P2c | Q2 | `cd $SPIKE/other && omp … --resume 01a2475d-… 'P2 from other dir'` | Status bar and `/proc/<pid>/cwd` showed `$SPIKE/proj`; an empty `-tmp-…-other` bucket was created. |
| P2d | Q2 | `omp … --session-dir <proj bucket> --resume <absolute .jsonl path> 'P2 by path'` | Same file; 4 user messages. |
| P3 | Q3 | `/proc/<pid>/{cmdline,comm,exe,stat}` for the member and daemon (P1, P4) | Member `bun\|$PREFIX/node_modules/.bin/omp\|--model\|…`, comm `omp`, exe → Bun, pgid = pid, sid = pane shell. Daemon `$BUN\|$PREFIX/…/pi-coding-agent/dist/cli.js\|__omp_worker_daemon`, comm `omp daemon`, sid = pid, ppid 1 after the member exited. |
| P4a | Q4 | Project `.mcp.json`: `{"mcpServers":{"albiex-synth-city-mail":{"command":"$REPO/backend/venv/bin/python","args":["$REPO/backend/mcp_shim/agent_mail_server.py"],"env":{"SYNTH_CITY_URL":"http://127.0.0.1:<recorder>","SYNTH_CITY_PROVIDER":"omp-cli"}}}}`; `omp --config <ask off> …` | "Connected to MCP server: albiex-synth-city-mail."; shim parent = daemon; recorder `POST /api/v1/agent-mail/agent/register` with `pid` = daemon; no `mcp__` tools offered. After `/exit`: shim gone within 8 s, no `/agent/close`. |
| P4b | Q4 | `omp --config <ask.enabled:false, mcp.shared:false, tools.commands:false> …` | 56 `mcp__albiex_synth_city_mail_*` tools, 7 hashed (e.g. `…_request_work_ite_5x8mb7ra`); no shim process; no registration. |
| P4c | Q4 | Same overlay; stub scripted to call `mcp__albiex_synth_city_mail_synth_city_whoami` | Shim parent = member; two `register` posts with `pid` = member; tool error from the recorder's reply shape. After `/exit`: shim gone within 6 s, no `/agent/close`. |
| P4e | Q4 | `SYNTH_CITY_MAIL_OPT_IN=1 SYNTH_CITY_MAIL_PYTHON=<venv python> SYNTH_CITY_MAIL_SHIM=<shim> SYNTH_CITY_URL=http://127.0.0.1:<recorder> SYNTH_CITY_PROVIDER=pi-cli XDG_RUNTIME_DIR=<scratch> omp --config <overlay> --trusted-extension <copy>/extension.ts …` | 73 tools including the 56 `synth_city_*`; one `register` with `pid` = member, `provider` `pi-cli`; fence file `<pane pid>-<pane start>.json`; then "Albiex Synth City Agent Mail is unavailable or fenced" (the recorder's reply is not a registration). |
| P5a | Q5 | Stub scripted `ask` with `questions:[{id:"q1",question:"P5 pick A or B?",options:[A,B]}]`; `--approval-mode yolo` | `╭─ Ask ─` form still open at 51 s; title `π !`. |
| P5b | Q5 | `omp --config <ask.enabled:false> …`; same scripted `ask` | `ask` absent from the offered tools; "Tool ask not found"; the turn continued. |
| P5c | Q5 | `--approval-mode always-ask`; stub scripted `bash` `echo P5-bash-ran > p5-bash.txt` | `╭─ Allow tool: bash` box (text in Q5); title `π !`; denied with Esc; the file was not created. |
| P6 | Q6 | `--approval-mode yolo`; stub scripted `bash` `sleep 8`; WSL variables absent | Title `π ⣄`/`π ⡆` for 8 s, then `π >`; session file mtime and line count unchanged during the call. |
| P7 | Q6 | P6 with `WSL_DISTRO_NAME=SpikeDistro WSL_INTEROP=/run/WSL/spike` | Title `π :` for the call, then `π >`. |
| P7b | Q6 | P7 variables, `--approval-mode always-ask`, scripted `bash` `sleep 8` | Title `π !` with the `Allow tool: bash` box. |
| P8 | Q3, Q7 | `omp auth-broker serve --bind 127.0.0.1:<port>` with no logins | "auth-broker listening" and "auth-broker bearer token loaded" (token file mode `0600` under the config root); comm `omp`, argv `bun\|$PREFIX/node_modules/.bin/omp\|auth-broker\|serve\|--bind\|127.0.0.1:<port>`, in the pane shell's session. Stopped by its recorded PID. |

### Source checks

Each source claim cites a file and line in the 19.4.4 packages. To reproduce: `npm pack` the package at 19.4.4,
extract it, and read `package/src/<file>` at the cited line (for example `sed -n 79p package/src/cli.ts` shows
`process.title = APP_NAME;`). Claims about `pi-utils` (agent dir, `isWsl`) were read in the bundled
`package/dist/cli.js` of the coding-agent package, because `pi-utils` ships only inside that bundle.

### Integration gates left open

| Gate | Owner |
|---|---|
| Ready Mail generation against a real Synth City backend: capability token, heartbeat cadence, `/agent/close` from `session_shutdown` | #2023 |
| Pi → omp activity event mapping and the extension activity file, agreeing with the title signal | #2023 |
| `ask` block in the extension `tool_call` handler | #2023 |
| `--session-id` creating a new session with the minted id | #2022 |
| Title signal read by the product (Q6 #2022 check) | #2022 |
| Process classification and ownership negative controls (Q3) | #2022 |
| Other installers' argv; the cause of the extra model requests | #2022 |
| Subscription-only boundary gate (Q7 (a) OAuth-only delivery for the session, (b) value-free exclusion of every credential source); real-provider launches refused until it holds | #2022 |
| Launch check and member boundary (Q7) against a broker holding a real login | #2022, after the gate and the Director's terms decision |
