# Config

The Configuration page lets you view, edit, and inspect native harness configuration under **Harnesses → Claude Code → Configuration** (`/harnesses/claude-code/config`) and **Harnesses → Codex CLI → Configuration** (`/harnesses/codex-cli/config`). Claude Code uses JSON settings across multiple scopes; Codex CLI uses TOML files under `$CODEX_HOME`. The other six registered harnesses do not have native Configuration pages.

## Overview

Claude Code stores settings in multiple files at different scopes. The Claude Code Configuration page provides three tabs:

- **Settings Editor** — form-based editor for common settings
- **Scope Resolver** — shows how settings merge across scopes
- **Raw Viewer** — displays the underlying configuration files

Codex CLI provides two tabs (**Overview** and **Raw Viewer**); Codex profile resolution is displayed inside **Overview** rather than a separate Scope Resolver tab.

## How to Use (Claude Code)

### Settings Editor

The **Settings Editor** tab provides form controls for common Claude Code settings:

| Setting | Type | Description |
|---------|------|-------------|
| Model | Dropdown | Claude model selection, including current Opus, Sonnet, Haiku, and Fable aliases |
| Advisor Model | Text input | Optional model alias or full model ID for Claude Code's advisor tool |
| Fallback Models | List | Ordered model chain to try when the primary model is overloaded or unavailable |
| Permission Mode | Dropdown | `default`, `acceptEdits`, `auto`, `dontAsk`, `plan`, `bypassPermissions`, `delegate` |
| Update Channel | Dropdown | `stable` or `latest` |
| Teammate Mode | Dropdown | `auto`, `in-process`, or `tmux` |
| Remote Control & Notifications | Toggles/dropdowns | Remote Control startup, mobile push notifications, and terminal notification channel |
| Safety & Privacy | Toggles | Artifact publishing, Claude.ai connectors, bundled skills, WebFetch preflight, hooks, and workflow behavior |
| Plugins | Map/JSON editors | Plugin enablement and marketplace settings using Claude Code's documented JSON shapes |
| Worktrees & Sandbox | Lists/toggles | Worktree base refs, symlink directories, sparse paths, sandbox filesystem/network controls, and macOS service allowlists |
| Timeouts & Limits | Number inputs | Cleanup, feedback survey, file suggestion, and sandbox proxy settings |

The editor also includes a **Permission Rules** section where you can add allow/ask/deny patterns using glob syntax, and a **Hooks** section for editing hook handlers (including `http` hooks).

### Scope Resolver

The **Scope Resolver** tab shows how Claude Code merges settings from four sources, ordered from **highest to lowest priority**:

1. **Managed** — enterprise-enforced settings (`/etc/claude-code/managed-settings.json` on Linux, `/Library/Application Support/ClaudeCode/managed-settings.json` on macOS, `C:\ProgramData\ClaudeCode\managed-settings.json` on Windows; read-only and cannot be overridden)
2. **Local** — `<project>/.claude/settings.local.json` (project-local overrides, not committed)
3. **Project** — `<project>/.claude/settings.json` (project-specific)
4. **User** — `~/.claude/settings.json` (user-wide)

For each setting, you can see which scope provides the effective value and copy an overridable setting into the active project's local scope (`<project>/.claude/settings.local.json`).

### Raw Viewer

The **Raw Viewer** tab shows a file list on the left and file content on the right:

- `~/.claude.json` — user config and MCP servers
- `~/.claude/settings.json` — user settings and permissions
- `~/.claude/settings.local.json` — user local settings
- `<project>/.claude/settings.json` — project settings
- `<project>/.claude/settings.local.json` — project local overrides
- `<project>/.mcp.json` — project MCP servers
- `<project>/CLAUDE.md` — project instructions
- Command files from `~/.claude/commands/` and `<project>/.claude/commands/`

::: tip
Sensitive values (tokens, secrets, passwords, API keys) are automatically masked in the merged settings view.
:::

## Access and Scope

- **Director key:** When `OPERATOR_TOKEN` is configured in `backend/.env`, saving configuration changes requires the Director key (`X-Synth-City-Operator-Token`). Reading raw file contents in **Raw Viewer** (`GET /api/v1/config/raw`, `GET /api/v1/codex-config/file`, `GET /api/v1/codex-config/raw`) also requires the Director key whenever one is configured. With sign-in on, a signed-in admin or the emergency key can save changes and read raw files.
- **Global scope on two-user installs:** Claude Code Configuration follows the **Global scope of** selector (`X-Harness-Scope-User`, defaulting to `HARNESS_AGENT_USER` when set). Codex Configuration always reads and writes the controller user's `$CODEX_HOME`.

## Codex CLI

At `/harnesses/codex-cli/config`, the **Overview** tab shows Codex-specific cards:

- General settings such as model, reasoning effort, and profile
- Runtime settings such as sandbox, approval policy, search, strict config, and alternate screen behavior
- Feature flags reported by `codex features list`
- Profile resolution (active/default profiles, inherited and overridden settings, and profile files)
- Diagnostics from `codex doctor`
- MCP and plugin inventory

Codex `config.toml`, profile config files, and `rules/*.rules` files can be inspected in **Raw Viewer**. Codex config writes are intentionally narrower than Claude Code settings. Synth City only updates allowlisted TOML keys, creates a backup before saving, and refuses unsafe paths. Auth, history, model cache, and log files are not shown in the raw viewer.

### Codex Settings Editor

The Codex editor uses text inputs for open-ended fields and dropdowns where Codex has fixed values:

| Setting | Control | Notes |
|---------|---------|-------|
| Model | Text input | Helper text lists model IDs already detected in the loaded config/profile data; enter any Codex-supported model ID. |
| Reasoning Effort | Dropdown | Default, low, medium, high, or extra high. Existing custom values remain selectable. |
| Profile | Text input | Helper text lists named profiles detected in config/profile data; enter any Codex profile name. |
| Sandbox Mode | Dropdown | Default, read-only, workspace-write, or danger-full-access. |
| Approval Policy | Dropdown | Default, untrusted, on-request, never, or deprecated on-failure. |
| Search | Toggle | Enables live web search for Codex. |
| Strict Config | Toggle | Makes Codex reject unrecognized config fields. |
| No Alt Screen | Toggle | Runs the Codex TUI inline so terminal scrollback is preserved. |

Settings and feature labels include help icons. When an official description is known, the tooltip explains the setting. When a Codex feature flag has no public description, Synth City says so and still shows the stage and current effective state reported by the installed CLI.

### Codex Feature Flags

The Features card lists active, non-deprecated flags from `codex features list`. The value shown is the effective value from Codex unless you explicitly override it in `config.toml`.

Common documented flags include:

- `goals`
- `memories`
- `hooks`
- `multi_agent`
- `network_proxy`
- `shell_tool`
- `shell_snapshot`
- `unified_exec`
- `prevent_idle_sleep`

Use the reset button next to a configured flag to remove the explicit override and return to the Codex default.

Profile diagnostics resolve default and active profiles, profile files, inherited and overridden settings, and missing or malformed profile files. Summaries redact secret-like values and avoid exposing auth, history, or cache data.

History and model-cache diagnostics are privacy-bounded. They may report file existence, size, parse state, root keys, row counts, and metric-like key names, but they do not return prompt text, session IDs, raw history rows, model IDs, raw model cache payloads, or SQLite contents.

Usage and context parity are not supported for Codex. Claude Code Usage and Context pages remain Claude-specific until Codex exposes a stable metric source that can be read without sensitive prompt or cache data.

Codex backups are export-only via the Backup API (no Codex Backup UI exists in this version). They include redacted config, profile files, rules, and provider inventory metadata, and automatic restore is disabled.

## Tips

- Use the **Scope Resolver** to see which scope provides an effective Claude Code value.
- **Managed settings** take highest priority and cannot be overridden; below Managed, **Local overrides** (`<project>/.claude/settings.local.json`) override Project and User settings without being committed to version control.
- Permission patterns support glob syntax. The editor validates patterns and suggests fixes for deprecated syntax.
