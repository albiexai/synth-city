# Hooks

Configure event-triggered actions that run during the Claude Code lifecycle at **Harnesses → Claude Code → Hooks** (`/harnesses/claude-code/hooks`). This native page is Claude Code only.

## Overview

Hooks execute shell commands, inject prompts, spawn subagents, or call HTTP webhooks in response to Claude Code lifecycle events. They are stored in `settings.json` under the `hooks` key and organized by event type.

## How to Use

### Browsing Hooks

The Hooks page shows hooks organized in tabs across 26 Claude Code event types. Stats cards at the top show **Total Hooks**, **User Hooks**, and **Project Hooks**.

### Creating a Hook

Click **Add Hook** to open the 4-step wizard:

1. **Select Event Type** — choose when the hook triggers
2. **Configure Matcher (Optional)** — optional pattern to filter which tools or inputs trigger the hook
3. **Choose Type and Configure** — choose **Command**, **Prompt**, or **Agent**, or load a starter template:
   - **Command** — shell command to execute
   - **Prompt** — text to inject into the conversation
   - **Agent** — spawn a subagent with a prompt and model selection (`haiku`, `sonnet`, `fable`, `opus`)
4. **Scope & Options** — set `user` or `project` scope and configure **Run Async**, **Run Once**, **Status Message**, and (for `command` hooks) **Timeout**

::: info
- **Event validation in v4.5:** The Hooks UI displays all 26 event tabs and reads any event already present in `settings.json`, but the **Add Hook** wizard and Hooks write API (`POST`/`PUT /api/v1/hooks`) currently validate against the 12 events in `VALID_HOOK_EVENTS` (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `Stop`, `SessionStart`, `SessionEnd`, `UserPromptSubmit`, `PermissionRequest`, `Notification`, `SubagentStart`, `SubagentStop`, `PreCompact`). To create or edit hooks for the other 14 events, use **Configuration → Settings Editor** (`PUT /api/v1/config/settings`) or edit `settings.json` directly.
- **`http` webhook hooks** (and optional `if` permission-rule filters or `shell` selection) are supported in `settings.json`, in **Configuration → Settings Editor**, and via the [Hooks API](/api/hooks) (`url`, optional `headers`, and `allowedEnvVars`). The **Add Hook** wizard creates `command`, `prompt`, and `agent` hooks.
:::

### Hook Events

All 26 Claude Code hook events displayed in Synth City (events marked `*` are accepted by the **Add Hook** wizard and `POST`/`PUT /api/v1/hooks`; the remaining 14 are configured via **Configuration → Settings Editor** or `settings.json`):

| Event | When It Fires |
|-------|---------------|
| `PreToolUse`\* | Before Claude executes a tool |
| `PostToolUse`\* | After Claude executes a tool |
| `PostToolUseFailure`\* | When a tool execution fails |
| `Stop`\* | After Claude responds |
| `StopFailure` | On an API error during a turn |
| `SessionStart`\* | When a session starts |
| `SessionEnd`\* | When a session ends |
| `UserPromptSubmit`\* | When the user submits a prompt |
| `PermissionRequest`\* | When a permission dialog appears |
| `PermissionDenied` | When auto mode denies a tool |
| `Notification`\* | On notifications |
| `SubagentStart`\* | When a subagent starts |
| `SubagentStop`\* | When a subagent finishes |
| `TeammateIdle` | When a team member becomes idle |
| `TaskCreated` | When a task is created via `TaskCreate` |
| `TaskCompleted` | When a task is marked complete |
| `PreCompact`\* | Before context compaction |
| `PostCompact` | After context compaction |
| `InstructionsLoaded` | When `CLAUDE.md` or rules are loaded |
| `ConfigChange` | When a settings file changes |
| `CwdChanged` | When the working directory changes |
| `FileChanged` | When a watched file changes |
| `WorktreeCreate` | When a git worktree is created |
| `WorktreeRemove` | When a git worktree is removed |
| `Elicitation` | On MCP elicitation input |
| `ElicitationResult` | When an MCP elicitation result arrives |

### Hook Types

| Type | Description | Where to configure |
|------|-------------|--------------------|
| **Command** (`command`) | Execute a shell command (e.g., `npm run lint`) | **Add Hook** wizard, Settings Editor, API |
| **Prompt** (`prompt`) | Inject text into the conversation | **Add Hook** wizard, Settings Editor, API |
| **Agent** (`agent`) | Spawn a Claude subagent with a chosen model | **Add Hook** wizard, Settings Editor, API |
| **HTTP** (`http`) | Send an HTTP request (`url`, optional `headers`, `allowedEnvVars`) | Settings Editor, `settings.json`, [Hooks API](/api/hooks) |

### Advanced Options

- **Matcher** — regex/glob pattern to filter specific tools (e.g., `Bash`, `Edit|Write`, `Write(*.py)`)
- **Async** — run in the background without blocking Claude
- **Once** — run only once per session
- **Status Message** — custom spinner text while the hook executes
- **Timeout** — maximum execution time in seconds
- **If / Shell** — available in **Configuration → Settings Editor** (`if` permission-rule filter; `bash` or `powershell` shell)

### Environment Variables

Command hooks in the wizard reference these context variables:

- `$CLAUDE_FILE_PATHS` — file paths involved in the tool use
- `$CLAUDE_TOOL_NAME` — name of the tool being executed
- `$CLAUDE_TOOL_ARGS` — arguments passed to the tool (JSON)
- `$CLAUDE_PROJECT_PATH` — current project directory path
- `$CLAUDE_USER_HOME` — user's home directory

## Configuration and Access

Hooks are stored in `settings.json` under the `hooks` key, organized by event:

| File | Scope |
|------|-------|
| `~/.claude/settings.json` | User hooks |
| `<project>/.claude/settings.json` | Project hooks |

- **Access:** Hooks execute commands. Reading, creating, updating and deleting them need a [signed-in admin](/guide/users-and-team-directors#roles-and-the-first-admin) or the [emergency key](/guide/users-and-team-directors#the-emergency-operator-key).
- **Global scope:** User-scope hooks follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs.

## Tips

- Use **`PreToolUse`** hooks for validation (e.g., linting before writing Python files).
- Use **`PostToolUse`** hooks for logging, formatting, or notifications.
- Use **`Stop`** or **`PreToolUse`** prompt hooks to remind Claude of coding standards or security checks.
- The **Async** flag is useful for long-running checks that should not block Claude.
- Starter templates in the wizard provide quick starting points for common hook patterns.
